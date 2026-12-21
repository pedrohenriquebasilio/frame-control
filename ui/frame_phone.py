"""Phone notifications in the headset. Frame Control's server runs this ON the Frame.

An Android phone running the KDE Connect app pairs with the kdeconnectd that
Frame Control already ships for the keyboard and trackpad (frame_input_agent.py).
A detached worker (--watch) follows KDE Connect's D-Bus signals and shows the
phone's notifications, incoming and missed calls, and pairing requests with
SteamVR's `vrcmd --notify`. Off unless turned on; see docs/phone-notifications.md.

Nothing a phone sends (notification text, numbers, contact names) is written to
disk or logged: the state file holds only counts and an error.

D-Bus names below were read from KDE Connect 24.02.2 on a real Frame (19 Dec 2026),
including the telephony object's misspelt path (/telepony) in that release.

CLI: frame_phone.py '<json>' (see validate); prints one JSON object, or
{"error": ...} and exits 1. frame_phone.py --watch runs the worker.
Standard library only: this runs on the Frame's own Python.
"""
import contextlib
import json
import os
import re
import selectors
import signal
import struct
import subprocess
import sys
import time
from pathlib import Path

try:
    import frame_input_agent as agent
except ImportError:  # no fcntl: the desktop server on Windows imports this only for validate()
    agent = None

CONFIG = Path.home() / ".config/frame-control/phone.json"
STATE = Path.home() / ".local/state/frame-control/phone"
VRCMD = "/opt/steamvr/bin/linuxarm64/vrcmd"
MONITOR = ["dbus-monitor", "--session", "type='signal',path_namespace='/modules/kdeconnect'"]

ACTIONS = ("status", "enable", "disable", "options", "accept", "reject", "unpair", "ring", "test")
PRIVACY = ("full", "app")
DEVICE_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
# What a paired phone may do on the Frame. Everything else it supports (mousepad, clipboard,
# share, contacts, runcommand, sftp, remotekeyboard, ...) is switched off for it.
ALLOWED_PLUGINS = frozenset({
    "kdeconnect_notifications", "kdeconnect_telephony", "kdeconnect_findmyphone",
    "kdeconnect_ping", "kdeconnect_battery", "kdeconnect_connectivity_report"})

DAEMON = "/modules/kdeconnect"
D = "org.kde.kdeconnect.daemon"
DEV = "org.kde.kdeconnect.device"
NOTIFICATIONS = "org.kde.kdeconnect.device.notifications"
NOTIFICATION = "org.kde.kdeconnect.device.notifications.notification"
TELEPHONY = "org.kde.kdeconnect.device.telephony"
DEVICE_PATH = re.compile(r"/modules/kdeconnect/devices/([A-Za-z0-9_-]{1,64})(?:/.*)?")

TICK = 5  # seconds between checks that it's still on and KDE Connect still runs
BEAT = 30  # seconds between heartbeats in the state file
STALE = 90  # a heartbeat older than this: the worker is stuck


# ---- requests -------------------------------------------------------------------

def validate(body):
    """The request as this file acts on it; ValueError for anything else."""
    if not isinstance(body, dict) or body.get("action") not in ACTIONS:
        raise ValueError("Choose status, enable, disable, options, accept, reject, unpair, ring or test")
    action = body["action"]
    out = {"action": action}
    if action in ("enable", "options"):
        if body.get("privacy") not in PRIVACY:
            raise ValueError('privacy must be "full" or "app"')
        out["privacy"] = body["privacy"]
    if action in ("accept", "reject", "unpair", "ring"):
        device = body.get("device")
        if not isinstance(device, str) or not DEVICE_ID.fullmatch(device):
            raise ValueError("Choose a phone")
        out["device"] = device
    if action == "accept":
        shown = body.get("key")
        if not isinstance(shown, str) or not re.fullmatch(r"[0-9a-fA-F]{8}", shown):
            raise ValueError("Wait for the pairing key and compare it with your phone.")
        out["key"] = shown
    if action == "enable":
        folder, packages = body.get("folder", ""), body.get("packages", [])
        if not isinstance(folder, str) or not isinstance(packages, list) or not all(
                isinstance(p, (list, tuple)) and len(p) == 2 and all(isinstance(x, str) for x in p) for p in packages):
            raise ValueError("folder and packages are the server's to set")
        out.update(folder=folder, packages=[tuple(p) for p in packages])
    return out


# ---- KDE Connect over D-Bus ----------------------------------------------------
# `call(path, member, *args)` is frame_input_agent.dbus on the Frame and a fake in tests:
# the output as text (QStringLists one per line), or None if KDE Connect didn't answer.

def lines(out):
    return [line.strip() for line in (out or "").splitlines() if line.strip()]


def is_bridge(device):
    """Frame Control's own keyboard-and-trackpad identities, which also say they're phones."""
    return device.startswith("framecontrol_")


def device_path(device):
    return f"{DAEMON}/devices/{device}"


def prop(call, device, name):
    return call(device_path(device), f"{DEV}.{name}")


def answered(out):
    if out is None:
        raise RuntimeError("KDE Connect on the Frame didn't answer")
    return out


def requests(call):
    """Phones asking to pair right now."""
    return [d for d in lines(call(DAEMON, f"{D}.pairingRequests")) if DEVICE_ID.fullmatch(d) and not is_bridge(d)]


def paired(call):
    return [d for d in lines(call(DAEMON, f"{D}.devices", False, True)) if DEVICE_ID.fullmatch(d) and not is_bridge(d)]


def key(call, device):
    """What KDE's own pairing dialog shows of the verification key: its first 8 characters."""
    return (call(device_path(device), f"{DEV}.verificationKey") or "")[:8]


def snapshot(call):
    name = call(DAEMON, f"{D}.announcedName")
    if name is None:
        return {"daemon": False, "name": None, "pairingRequests": [], "phones": []}
    return {
        "daemon": True, "name": name,
        "pairingRequests": [{"id": d, "name": prop(call, d, "name") or d, "type": prop(call, d, "type") or "",
                             "key": key(call, d)} for d in requests(call)],
        "phones": [{"id": d, "name": prop(call, d, "name") or d, "reachable": prop(call, d, "isReachable") == "true",
                    "paired": prop(call, d, "pairStateAsInt") == "3"} for d in paired(call)],
    }


def _one_of(device, among, gone):
    if not isinstance(device, str) or not DEVICE_ID.fullmatch(device) or is_bridge(device) or device not in among:
        raise ValueError(gone)


def accept(call, device, shown=None):
    _one_of(device, requests(call), "That pairing request has gone. Ask the phone to pair again.")
    if not shown or key(call, device) != shown:
        raise ValueError("The pairing key changed. Compare the new key with your phone.")
    # Recorded before pairing (which loads the plugins), so the phone never gets the others.
    settings_off(call, device, [p for p in lines(call(device_path(device), f"{DEV}.supportedPlugins"))
                                if p not in ALLOWED_PLUGINS])
    answered(call(device_path(device), f"{DEV}.acceptPairing"))
    restrict_plugins(call, device)


def reject(call, device):
    _one_of(device, requests(call), "That pairing request has gone.")
    answered(call(device_path(device), f"{DEV}.cancelPairing"))


def unpair(call, device):
    _one_of(device, paired(call), "That phone isn't paired.")
    # KDE Connect 24.02 can hang or crash unpairing a device that's offline (docs/streaming.md).
    if prop(call, device, "isReachable") != "true":
        raise ValueError("Connect the phone first: KDE Connect on the Frame can hang unpairing a phone that's away."
                         " Or remove the Frame in the phone's KDE Connect app.")
    answered(call(device_path(device), f"{DEV}.unpair"))


def ring(call, device):
    _one_of(device, paired(call), "That phone isn't paired.")
    answered(call(f"{device_path(device)}/findmyphone", "org.kde.kdeconnect.device.findmyphone.ring"))


def restrict_plugins(call, device):
    """Switch off every plugin a phone supports outside ALLOWED_PLUGINS (it applies at once
    and KDE Connect keeps it). Never touches Frame Control's own identities. Returns what it
    switched off.

    Each setPluginEnabled reloads all of the phone's plugins, and each reload asks the phone
    to send every notification again, icons included: 22 times in a second for a new Android
    phone (measured on a real Frame, 21 Dec 2026). So, as KDE's own settings page does, the
    choices go into the device's settings file and one reloadPlugins applies them. Any it
    didn't (the file couldn't be written) are switched off one at a time."""
    if is_bridge(device):
        return []
    path = device_path(device)
    off = [p for p in lines(call(path, f"{DEV}.supportedPlugins"))
           if p not in ALLOWED_PLUGINS and call(path, f"{DEV}.isPluginEnabled", p) == "true"]
    if off and settings_off(call, device, off):
        answered(call(path, f"{DEV}.reloadPlugins"))
    for plugin in off:
        if call(path, f"{DEV}.isPluginEnabled", plugin) == "true":
            answered(call(path, f"{DEV}.setPluginEnabled", plugin, False))
    return off


def settings_off(call, device, plugins):
    """Record `plugins` as off in the [Plugins] group of KDE Connect's settings file for
    `device` (pluginsConfigFile), keeping everything else. KDE Connect rereads it whenever it
    loads the device's plugins. True if written."""
    name = call(device_path(device), f"{DEV}.pluginsConfigFile") or ""
    path = Path(name)
    if not plugins or not path.is_absolute() or ".." in path.parts or path.parts[-2:] != (device, "config"):
        return False
    keys = {f"{p}Enabled" for p in plugins}
    try:
        old = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    except (OSError, UnicodeDecodeError):
        return False
    out, group, end = [], None, None
    for line in old:
        if line.startswith("["):
            group = line.strip()
        elif group == "[Plugins]" and line.partition("=")[0].strip() in keys:
            continue  # rewritten below
        out.append(line)
        if group == "[Plugins]" and line.strip():
            end = len(out)
    ours = [f"{k}=false" for k in sorted(keys)]
    out = out + ["[Plugins]", *ours] if end is None else out[:end] + ours + out[end:]
    tmp = path.with_name(f"{path.name}.{os.getpid()}")
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp.write_text("\n".join(out) + "\n", encoding="utf-8")
        tmp.replace(path)
    except OSError:
        return False
    finally:
        tmp.unlink(missing_ok=True)
    return True


# ---- signals into headset messages ----------------------------------------------

_HEADER = re.compile(r"signal .* path=([^;]*); interface=([^;]*); member=(\S+)")
_ARG = re.compile(r"   (string|object path|boolean|double|byte|u?int(?:16|32|64)) (.*)")


def _closed(quoted):
    """A dbus-monitor string ends here: a closing quote that isn't escaped."""
    body = quoted[1:]
    return body.endswith('"') and (len(body) - len(body[:-1].rstrip("\\")) - 1) % 2 == 0


def _unquote(quoted):
    return re.sub(r"\\(.)", r"\1", quoted[1:-1], flags=re.S)


def parse_monitor(lines_):
    """(path, interface, member, args) for each signal in dbus-monitor's text output.

    Only top-level basic arguments are kept (strings, numbers, bools); containers are skipped.
    """
    msg, pending = None, None
    for line in lines_:
        line = line.rstrip("\r\n")
        if pending is not None:  # a string with a newline in it
            pending += "\n" + line
            if _closed(pending):
                msg[3].append(_unquote(pending))
                pending = None
            continue
        if line and not line[0].isspace():
            if msg:
                yield msg[0], msg[1], msg[2], tuple(msg[3])
            m = _HEADER.fullmatch(line)
            msg = [m[1], m[2], m[3], []] if m else None
            continue
        arg = _ARG.fullmatch(line)
        if msg is None or not arg:
            continue
        kind, value = arg.groups()
        if kind in ("string", "object path"):
            if _closed(value):
                msg[3].append(_unquote(value))
            else:
                pending = value
        elif kind == "boolean":
            msg[3].append(value == "true")
        elif kind == "double":
            msg[3].append(float(value))
        else:
            msg[3].append(int(value))
    if msg:
        yield msg[0], msg[1], msg[2], tuple(msg[3])


def clip(text, limit):
    text = " ".join(str(text).split())  # one line: no newlines or tabs into SteamVR
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


class Forwarder:
    """Turns KDE Connect's D-Bus signals into (urgent, message) pairs to show in the headset.

    Only for paired phones, never Frame Control's own identities. Calls and pairing
    requests are urgent. How many show is up to the Display. What it remembers to
    drop repeats stays in memory.
    """
    REPEAT = 20  # seconds: the same call or pairing request again is a repeat
    MEMORY = 600  # seconds: the same notification with the same content again is a repeat

    def __init__(self, call, privacy="full", clock=time.monotonic):
        self.call, self.privacy, self.clock = call, privacy, clock
        self.seen, self.asking = {}, set()

    def handle(self, path, interface, member, args):
        # KDE Connect 24.02 sends pairingRequestsChanged as a phone connects, before it asks;
        # the request itself is the device's pairStateChanged(2) (measured on a real Frame).
        if path == DAEMON and interface == D and member == "pairingRequestsChanged":
            return self._pairing()
        m = DEVICE_PATH.fullmatch(path or "")
        if not m or is_bridge(m[1]):
            return []
        device = m[1]
        if path == device_path(device) and interface == DEV and member == "pairStateChanged" and args == (2,):
            return self._pairing()
        if interface == NOTIFICATIONS and member in ("notificationPosted", "notificationUpdated") \
                and args and isinstance(args[0], str) and DEVICE_ID.fullmatch(args[0]):
            return self._notification(device, args[0])
        if interface == TELEPHONY and member == "callReceived" and len(args) >= 3:
            return self._call(device, *(str(a) for a in args[:3]))
        return []

    def _paired(self, device):
        return prop(self.call, device, "pairStateAsInt") == "3"

    def forget_notifications(self, device=None):
        # KDE Connect numbers notifications from 1 again when it reloads the plugin.
        self.seen = {k: t for k, t in self.seen.items()
                     if k[0] != "notification" or (device is not None and k[1] != device)}

    def _repeat(self, key, window):
        now = self.clock()
        self.seen = {k: t for k, t in self.seen.items() if now - t < self.MEMORY}
        if key in self.seen and now - self.seen[key] < window:
            return True
        self.seen[key] = now
        return False

    def _notification(self, device, public_id):
        if not self._paired(device):
            return []
        path = f"{device_path(device)}/notifications/{public_id}"

        def read(name):
            return self.call(path, f"{NOTIFICATION}.{name}")
        silent = read("silent")
        if silent != "false":  # "true": re-sent as the phone reconnects; None: already gone
            return []
        app, title, text = read("appName") or "", read("title") or "", read("text") or ""
        if self._repeat(("notification", device, public_id, hash((app, title, text))), self.MEMORY):
            return []
        if self.privacy == "app":
            return [(False, f"Notification from {app}" if app else "Notification")]
        body = " — ".join(x for x in (title, text) if x)
        return [(False, f"{app}: {body}" if app and body else app or body or "Notification")]

    def _call(self, device, event, number, contact):
        kind = {"callReceived": "Incoming call", "ringing": "Incoming call", "missedCall": "Missed call"}.get(event)
        if not kind or not self._paired(device):
            return []
        who = (contact or number).strip() if self.privacy == "full" else ""
        if self._repeat(("call", device, kind, hash(who)), self.REPEAT):
            return []
        return [(True, f"{kind}: {who}" if who else kind)]

    def _pairing(self):
        now = set(requests(self.call))
        new, self.asking = now - self.asking, now
        out = []
        for device in sorted(new):
            if self._repeat(("pairing", device), self.REPEAT):
                continue
            name = prop(self.call, device, "name") or "a phone"
            out.append((True, f"Phone pairing request from {name} (key {key(self.call, device)}). "
                              "Approve it in Frame Control."))
        return out


class Display:
    """SteamVR's notification slot, which holds one message at a time.

    Measured on a real Frame (19 Dec 2026): `vrcmd --notify` keeps its message up
    for 10 s and exits then; another started meanwhile fails at once with
    VROverlayError_KeyInUse (and exit status 0). So messages take turns. Urgent ones
    (calls, pairing requests) go first. While one shows, ordinary notifications
    collapse into the latest, which then says "(+N more)"; the others count as
    skipped. When the slot is someone else's (a Family & comfort reminder), the
    message waits and tries again.
    """
    LIMIT = 200  # characters per message
    RETRY = 2  # seconds before trying a busy slot again

    def __init__(self, start=None, clock=time.monotonic):
        self.start, self.clock = start or start_vrcmd, clock
        self.urgent, self.latest, self.more = [], None, 0
        self.proc, self.message, self.wait_until = None, None, 0.0
        self.shown = self.skipped = 0

    def add(self, urgent, message, source=None):
        if urgent:
            self.urgent.append((message, source))
            return
        if self.latest is not None:
            self.more += 1
            self.skipped += 1
        self.latest = (message, source)

    def dismiss(self, device, public_id=None):
        """Withdraw queued notifications, including retries. Leave visible overlays alone."""
        def matches(item):
            if not item or not item[1]:
                return False
            sender, number = item[1]
            return sender == device and (public_id is None or public_id == number)

        if matches(self.latest):
            self.latest, self.more = None, 0
        if matches(self.message):
            self.message = None  # don't retry if the slot was busy
        self.urgent = [item for item in self.urgent if not matches(item)]

    def busy(self):
        return self.proc is not None or bool(self.urgent) or self.latest is not None

    def discard_pending(self):
        """Queued strings have already been formatted with the old privacy setting."""
        self.skipped += len(self.urgent) + int(self.latest is not None)
        self.urgent.clear()
        self.more, self.latest = 0, None
        # An in-flight command may report KeyInUse. Don't retry its old text.
        self.message = None

    def stop(self):
        self.discard_pending()
        if self.proc is not None:
            try:
                self.proc.wait(timeout=.5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
            self.poll()

    def poll(self):
        """Reap the message showing, start the next. The error to report, or None."""
        error = None
        if self.proc is not None:
            if self.proc.poll() is None:
                return None
            result = vrcmd_result(self.proc)
            message = self.message
            self.proc, self.message = None, None
            if result == "busy" and message is None:
                self.skipped += 1
            elif result == "busy":
                self.urgent.insert(0, message)  # taken by another message: same turn, next time
                self.wait_until = self.clock() + self.RETRY
            elif result == "failed":
                error = "SteamVR couldn't show a notification. Is SteamVR running?"
            else:
                self.shown += 1
        if self.clock() < self.wait_until:
            return error
        if self.urgent:
            message, source = self.urgent.pop(0)
        elif self.latest is not None:
            suffix = f" (+{self.more} more)" if self.more else ""
            message, source = self.latest
            message = clip(message, self.LIMIT - len(suffix)) + suffix
            self.latest, self.more = None, 0
        else:
            return error
        message = clip(message, self.LIMIT)
        try:
            self.proc, self.message = self.start(message), (message, source)
        except OSError:
            error = "SteamVR couldn't show a notification. Is SteamVR running?"
        return error


# ---- on the Frame: config, state, headset ------------------------------------------

def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(f"{path.name}.{os.getpid()}")
    try:
        tmp.write_text(json.dumps(data), encoding="utf-8")
        tmp.chmod(0o600)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def read_json(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def read_config():
    c = read_json(CONFIG)
    return {"enabled": c.get("enabled") is True, "privacy": c.get("privacy") if c.get("privacy") in PRIVACY else "full"}


def start_vrcmd(message):
    """Show one message in the headset; vrcmd exits once it has gone (see Display)."""
    return subprocess.Popen([VRCMD, "--notify", message], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace")


def vrcmd_result(proc):
    """"shown", "busy" (another message holds SteamVR's notification slot) or "failed"."""
    out = proc.communicate()[0] or ""
    if "KeyInUse" in out:
        return "busy"
    return "shown" if proc.returncode == 0 and "succeeded" in out else "failed"


def show(message, tries=8):
    """One message in the headset, waiting for the slot if another holds it. Errors never
    repeat the message (it may be private)."""
    for _ in range(tries):
        try:
            result = vrcmd_result(start_vrcmd(message))
        except OSError:
            result = "failed"
        if result != "busy":
            break
        time.sleep(Display.RETRY)
    if result != "shown":
        raise RuntimeError("SteamVR couldn't show a notification. Is SteamVR running?")


def worker_running():
    import fcntl  # the Frame's Linux only, like the rest of the worker
    try:
        f = open(STATE / "worker.lock")
    except FileNotFoundError:
        return False  # never turned on
    with f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        return False


def spawn_worker():
    subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "--watch"], cwd=str(Path.home()),
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True, close_fds=True)


def start_kdeconnect():
    with contextlib.redirect_stdout(sys.stderr), agent.daemon_lock():  # stdout is our one JSON answer
        agent.start_daemon()


def watch(call=None, start=None, monitor=None):
    """The worker: one per user, holding KDE Connect in use until phone notifications are off."""
    import fcntl
    STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(STATE / "worker.lock", "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return  # already running
        with agent.holding_daemon():
            forward(call or agent.dbus, Display(start), monitor or MONITOR)


def icon_folder():
    """Where KDE Connect 24.02 keeps phone notification icons: QDir::temp()/kdeconnect_$USER."""
    return Path(os.environ.get("TMPDIR") or "/tmp") / f"kdeconnect_{os.environ.get('USER', '')}"


class IconKeeper:
    """Puts back, empty, each icon file KDE Connect deletes, so it can't crash on it.

    KDE Connect 24.02 downloads a notification's icon to a file named after the icon's hash,
    remembering the download in a list until the notification waiting for it hears that it
    finished. If no notification is waiting any more (the phone dropped off Wi-Fi or cancelled
    it meanwhile), the finished download is freed but stays in the list. If it failed, its
    file is deleted, and the next notification with that icon (the phone sends them all again
    when it reconnects) uses the freed download and kdeconnectd crashes (SIGSEGV, reproduced on
    a real Frame on 21 Dec 2026). KDE Connect checks the list only when the file is missing,
    so keeping the file there avoids it. The icon then shows as blank in KDE's own popups,
    which the headset doesn't use. Fixed upstream after 24.02 (kdeconnect-kde 5d8bbef4).
    """
    IN_DELETE = 0x200

    def __init__(self, folder):
        import ctypes  # Linux only, like the rest of the worker
        self.folder = folder
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        libc = ctypes.CDLL(None, use_errno=True)
        self.fd = libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
        if self.fd < 0 or libc.inotify_add_watch(self.fd, os.fsencode(folder), self.IN_DELETE) < 0:
            error = ctypes.get_errno()
            if self.fd >= 0:
                os.close(self.fd)
            raise OSError(error, f"can't watch {folder}: {os.strerror(error)}")

    def fileno(self):
        return self.fd

    def close(self):
        os.close(self.fd)

    def read(self):
        """Put back what was deleted since the last call. Returns the names put back."""
        try:
            data = os.read(self.fd, 65536)
        except BlockingIOError:
            return []
        back, at = [], 0
        while at + 16 <= len(data):
            mask, size = struct.unpack_from("=4xI4xI", data, at)
            name = os.fsdecode(data[at + 16:at + 16 + size].rstrip(b"\0"))
            at += 16 + size
            if mask & self.IN_DELETE and name and not name.startswith("."):
                try:
                    os.close(os.open(self.folder / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
                except FileExistsError:
                    continue
                back.append(name)
        return back


def forward(call, display, monitor):
    fwd = Forwarder(call)
    state, written, restarts = {"shown": 0, "skipped": 0, "restarts": 0, "error": None}, [0.0], [0]
    try:
        icons = IconKeeper(icon_folder())
    except (OSError, AttributeError):  # AttributeError: a libc without inotify (not the Frame's)
        icons = None

    def save(error=..., force=False):
        """Counts and the last error (never content); written when they change, else every BEAT."""
        new = {"shown": display.shown, "skipped": display.skipped, "restarts": restarts[0],
               "error": state["error"] if error is ... else error}
        now = time.time()
        if force or new != state or now - written[0] >= BEAT:
            write_json(STATE / "state.json", {"heartbeat": now, **new})
            written[0] = now
        state.update(new)

    save(None, force=True)
    running = False  # KDE Connect was up: if it's down now, it stopped under us (crashed)
    try:
        while True:
            config = read_config()
            if not config["enabled"]:
                display.stop()
                save(force=True)
                return
            if config["privacy"] != fwd.privacy:
                display.discard_pending()
            fwd.privacy = config["privacy"]
            try:
                if running and not agent.listening():
                    restarts[0] += 1
                    display.discard_pending()
                    fwd.forget_notifications()
                running = False
                start_kdeconnect()
                running = True
                for device in paired(call):
                    restrict_plugins(call, device)
                proc = subprocess.Popen(monitor, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                        stderr=subprocess.DEVNULL, env=agent.bus_env())
            except (OSError, RuntimeError, subprocess.SubprocessError) as e:
                save(str(e))
                time.sleep(TICK)
                continue
            save(None)
            try:
                ended = pump(proc, fwd, display, call, save, icons)
            finally:
                proc.kill()
                proc.wait()
                proc.stdout.close()
            if ended:
                time.sleep(1)  # dbus-monitor exited: start it again, not in a tight loop
    finally:
        if icons:
            icons.close()


def pump(proc, fwd, display, call, save, icons=None):
    """Feed dbus-monitor's output to the Forwarder and its messages to the Display, and keep
    the IconKeeper going. True if dbus-monitor ended; False to restart KDE Connect or stop
    (checked every TICK seconds)."""
    sel = selectors.DefaultSelector()
    sel.register(proc.stdout, selectors.EVENT_READ)
    if icons:
        sel.register(icons, selectors.EVENT_READ)
    buf, held, checked = b"", [], time.monotonic()
    try:
        while True:
            # A message is complete once the next starts, or output pauses.
            ended, events = False, sel.select(0.2 if held or display.busy() else TICK)
            awaiting_argument = False
            if icons and any(key.fileobj is icons for key, _ in events):
                icons.read()
            if any(key.fileobj is proc.stdout for key, _ in events):
                chunk = os.read(proc.stdout.fileno(), 65536)
                ended = not chunk
                *done, buf = (buf + chunk).split(b"\n")
                held += [line.decode("utf-8", "replace") for line in done]
                starts = [i for i, line in enumerate(held) if line and not line[0].isspace()]
                cut = len(held) if ended else (starts[-1] if starts else 0)
            else:
                cut = 0
            # A withdrawal must take effect before a newly free overlay slot is
            # reused. These signals have fixed arity, even without a next header.
            header = _HEADER.fullmatch(held[cut]) if cut < len(held) else None
            if header and header[3] in ("notificationRemoved", "reachableChanged", "allNotificationsRemoved"):
                awaiting_argument = header[3] != "allNotificationsRemoved" and cut + 1 == len(held)
                if not awaiting_argument:
                    cut = len(held)
            elif not events and not buf:
                cut = len(held)
            ready, held = held[:cut], held[cut:]
            # An action can change the setting while we're waiting on D-Bus
            # or while a previous SteamVR overlay owns the notification slot.
            if ready or display.busy():
                config = read_config()
                if not config["enabled"]:
                    return False
                if config["privacy"] != fwd.privacy:
                    display.discard_pending()
                    fwd.privacy = config["privacy"]
                    save()
            for sig in parse_monitor(ready):
                deliver(sig, fwd, display, call, save)
            shown = display.shown
            error = None if awaiting_argument or buf else display.poll()
            if error or display.shown != shown:
                save(error)
            if ended:
                return True
            if time.monotonic() - checked >= TICK:
                checked = time.monotonic()
                config = read_config()
                if not config["enabled"] or not agent.listening():
                    return False
                save()
    finally:
        sel.close()


def deliver(sig, fwd, display, call, save):
    path, interface, member, args = sig
    try:
        m = DEVICE_PATH.fullmatch(path)
        if m and interface == DEV and member == "pairStateChanged" and args == (3,):
            restrict_plugins(call, m[1])  # paired just now, perhaps from the phone's side
        if m and interface == DEV and member == "reachableChanged" and args == (False,):
            display.dismiss(m[1])
            fwd.forget_notifications(m[1])
        if m and interface == NOTIFICATIONS:
            if member == "notificationRemoved" and len(args) == 1 and isinstance(args[0], str):
                display.dismiss(m[1], args[0])
            elif member == "allNotificationsRemoved":
                display.dismiss(m[1])
        for urgent, message in fwd.handle(*sig):
            source = (m[1], args[0]) if interface == NOTIFICATIONS else None
            display.add(urgent, message, source)
    except (OSError, RuntimeError, subprocess.SubprocessError) as e:
        save(str(e))


# ---- the CLI ----------------------------------------------------------------------

def status(call=None):
    config, running = read_config(), worker_running()
    # A worker we are about to start has no counters or error yet.
    state = read_json(STATE / "state.json") if running or not config["enabled"] else {}
    out = {**config, "worker": running, "daemon": False, "name": None, "pairingRequests": [], "phones": [],
           "shown": state.get("shown", 0), "skipped": state.get("skipped", 0),
           "restarts": state.get("restarts", 0), "error": state.get("error")}
    if not config["enabled"]:
        return out  # nothing about phones runs while it's off
    if not out["worker"]:
        spawn_worker()  # re-arm after a headset restart
        out["worker"] = True
    else:
        beat = state.get("heartbeat")
        if not isinstance(beat, (int, float)) or time.time() - beat > STALE:
            out["error"] = "The phone notifications worker isn't responding. Turn it off and on again."
    out.update(snapshot(call or agent.dbus))
    return out


def command(body, call=None):
    body = validate(body)
    call = call or agent.dbus
    action, config = body["action"], read_config()
    if action == "status":
        return status(call)
    if action == "enable":
        agent.BASE.mkdir(parents=True, exist_ok=True)
        try:
            with contextlib.redirect_stdout(sys.stderr), agent.daemon_lock():
                agent.ensure_daemon(body["folder"], body["packages"])
        except agent.NeedPackages:
            raise RuntimeError("KDE Connect isn't on the Frame yet. Try again.") from None
        finally:
            agent.tidy_incoming(body["folder"])
        write_json(CONFIG, {"enabled": True, "privacy": body["privacy"]})
        return status(call)  # starts the worker
    if action in ("disable", "options"):
        write_json(CONFIG, {"enabled": action == "options" and config["enabled"],
                            "privacy": body.get("privacy", config["privacy"])})
        return status(call)
    if action == "test":
        show("Frame Control headset test alert")
        return status(call)
    if not config["enabled"]:
        raise ValueError("Turn on phone notifications first")
    if action == "accept":
        accept(call, body["device"], body["key"])
    else:
        {"reject": reject, "unpair": unpair, "ring": ring}[action](call, body["device"])
    return status(call)


if __name__ == "__main__":
    os.umask(0o077)
    if sys.argv[1:] == ["--watch"]:
        for sig in (signal.SIGHUP, signal.SIGTERM):
            signal.signal(sig, lambda *_: sys.exit(0))
        watch()
    else:
        try:
            print(json.dumps(command(json.loads(sys.argv[1]))))
        except Exception as e:
            print(json.dumps({"error": str(e)}))
            sys.exit(1)
