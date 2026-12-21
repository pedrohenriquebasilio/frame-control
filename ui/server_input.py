"""Remote keyboard, trackpad, touch, KDE Connect input queue, and clipboard helpers for ui/server.py.

Stdlib only; binds to `server` when imported by `ui/server.py` so existing
monkeypatches on `server.<attr>` continue to apply seamlessly, while also
supporting direct standalone imports.
"""
import base64
import hashlib
import json
import math
import os
import re
import secrets
import shlex
import subprocess
import sys
import tempfile
import threading
import time
import zlib
from pathlib import Path
from urllib.parse import parse_qs

_HERE_DIR = str(Path(__file__).resolve().parent)
if _HERE_DIR not in sys.path:
    sys.path.insert(0, _HERE_DIR)

import frame_host  # noqa: E402
import frame_touch  # noqa: E402
import server_ssh  # noqa: E402
from server_ssh import Failure, _Binding  # noqa: E402

_binding = _Binding(globals(), fallback=server_ssh)
_get = _binding.get
_set = _binding.set


def bind(module):
    """Bind this module's dynamic hook lookups to the `server` facade module."""
    _binding.bind(module)


def __getattr__(name):
    if name == "HERE":
        return server_ssh.HERE
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


# ---- Headset desktop clipboard (Klipper over D-Bus) ------------------------

# The headset desktop's session bus. Verified 2026-09-25 (SteamOS 0.3.0 vr, build
# 20260922): the headset desktop is a nested Plasma Wayland session inside
# gamescope with its own D-Bus bus, and wl-copy/xclip are not installed. Klipper
# (org.kde.klipper, served by plasmashell) is reachable with qdbus6, so borrow
# plasmashell's bus address. Same as scripts/paste-to-frame.sh.
DESKTOP_BUS = r"""pid=$(pgrep -u "$(id -u)" -x plasmashell | head -n 1)
if [ -z "$pid" ]; then
  echo "The headset's desktop isn't open (plasmashell is not running). Open the desktop in the headset, then try again." >&2
  exit 2
fi
bus=$(tr '\0' '\n' < "/proc/$pid/environ" | sed -n 's/^DBUS_SESSION_BUS_ADDRESS=//p')
"""
# Runs on the Frame, clipboard text on stdin.
PASTE = r"""set -u
text=$(cat; printf x); text=${text%x}
""" + DESKTOP_BUS + r"""if DBUS_SESSION_BUS_ADDRESS=$bus qdbus6 org.kde.klipper /klipper \
     org.kde.klipper.klipper.setClipboardContents "$text" >/dev/null; then
  echo "copied via Klipper (${#text} chars)"
else
  echo "Klipper call failed (bus: ${bus:-none})" >&2
  exit 2
fi
"""
DESKTOP_CLOSED = "plasmashell is not running"  # what PASTE and COPY say when the headset's desktop isn't open
# base64 keeps the script intact through every local shell's quoting rules.
PASTE_CMD = 'bash -c "$(echo %s | base64 -d)"' % base64.b64encode(PASTE.encode()).decode()

# The other way: Klipper's getClipboardContents, printed by qdbus6 with a newline
# after it, sent back as base64 so no shell or console encoding touches it.
# Not tested on a headset: the method is Klipper's, the same interface PASTE uses.
CLIPBOARD_LIMIT = 1_000_000  # bytes of UTF-8, about a 500-page book
CLIPBOARD_TOO_BIG = "too much to copy"
COPY = r"""set -u
""" + DESKTOP_BUS + r"""out=$(mktemp) || exit 2
trap 'rm -f "$out"' EXIT
if ! DBUS_SESSION_BUS_ADDRESS=$bus qdbus6 org.kde.klipper /klipper \
     org.kde.klipper.klipper.getClipboardContents >"$out"; then
  echo "Klipper call failed (bus: ${bus:-none})" >&2
  exit 2
fi
if [ "$(wc -c <"$out")" -gt %d ]; then
  echo "The headset's clipboard holds %s (over 1 MB). Copy less, or send it as a file." >&2
  exit 3
fi
base64 -w 0 <"$out"
""" % (CLIPBOARD_LIMIT + 1, CLIPBOARD_TOO_BIG)
COPY_CMD = 'bash -c "$(echo %s | base64 -d)"' % base64.b64encode(COPY.encode()).decode()
# Klipper's text for an image it holds, e.g. "▨ 640x480 32bpp" (HistoryImageItem::text in
# Klipper's source; not seen on a headset).
KLIPPER_IMAGE = re.compile(r"▨ \d+x\d+ \d+bpp")
CLIPBOARD_EMPTY = "The headset's clipboard is empty"


def desktop_failure(e):
    """The headset's desktop being closed is the person's to change, not a fault: a 409 isn't reported as one."""
    if _get("DESKTOP_CLOSED") in str(e):
        return Failure(str(e), 409)
    if _get("CLIPBOARD_TOO_BIG") in str(e):
        return Failure(str(e), 413)
    return None


def headset_clipboard():
    """The text on the headset desktop's clipboard. Never logged: it can hold anything."""
    try:
        out = _get("ssh")(_get("COPY_CMD"), timeout=30)
    except Failure as e:
        raise _get("desktop_failure")(e) or e from None
    try:
        text = base64.b64decode(out.strip(), validate=True).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        raise Failure("The headset's clipboard couldn't be read as text", 502) from None
    text = text[:-1] if text.endswith("\n") else text  # qdbus6's newline, not the clipboard's
    if _get("KLIPPER_IMAGE").fullmatch(text):
        raise Failure("The headset's clipboard holds an image. Only text can be copied.", 400)
    if not text:
        raise Failure(_get("CLIPBOARD_EMPTY") + " (or holds something other than text)", 400)
    return text


def clipboard(body):
    fh = _get("frame_host")
    if body.get("read") is True:
        # The page puts it on the clipboard where it runs (the app, or the iPhone).
        text = _get("headset_clipboard")()
        return {"text": text, "message": f"Copied {len(text):,} characters from the headset's clipboard"}
    if body.get("toComputer") is True:
        if _get("LOCAL"):
            raise Failure("This server runs on the headset: copy from the Frame Control app instead", 400)
        text = _get("headset_clipboard")()
        try:
            fh.set_clipboard_text(text)
        except fh.HostError as e:
            raise Failure(str(e), 500)
        return {"message": f"Copied {len(text):,} characters from the headset to this computer's clipboard"}
    if body.get("fromMac") or body.get("fromComputer"):
        try:
            text = fh.clipboard_text()
        except fh.HostError as e:
            raise Failure(str(e), 500)
        if not text:
            raise Failure("The clipboard is empty (or holds something other than text)", 400)
    else:
        text = body.get("text")
        if not isinstance(text, str) or not text:
            raise Failure("nothing to send", 400)
    try:
        return {"message": _get("ssh")(_get("PASTE_CMD"), stdin=text, timeout=30).strip()}
    except Failure as e:
        raise _get("desktop_failure")(e) or e from None


# Keep both helper sources and the request off the command line. Only the
# bundled sources are code, even if the text looks like shell or Python.
_TEXT_COMMAND = "python3 -c " + shlex.quote("""
import json, sys, types
source, helper, request = json.load(sys.stdin)
touch = sys.modules["frame_touch"] = types.ModuleType("frame_touch")
exec(source, vars(touch))
exec(helper)
try:
    print(json.dumps(run(request)))
except Exception:
    print('{"state":"interrupted"}')
""")
_focus_lock = threading.Lock()
_focused_typing = threading.Event()
_preview = None


def _typing_conflict(touch, slow=()):
    # Called under _pad_send_lock. Only pure releases may pass, so a key
    # or button held by a different client can still be let go.
    if _focused_typing.is_set() and (slow or any(
            event.get("down") is not False or set(event) not in ({"key", "down"}, {"button", "down"})
            for event in touch)):
        return {"state": "error", "sent": False, "focusBusy": True,
                "message": "Focused typing in progress. Input discarded."}
    return None


def focused_text(body):
    """One preview authorizes one explicit send, only on this headset."""
    global _preview
    action = body.get("action")
    if action not in ("check", "test", "type"):
        raise Failure("Choose a focus check, a test or typing", 400)
    request = {"action": action}
    if action != "check":
        text = "x" if action == "test" else body.get("text")
        if not isinstance(text, str) or not re.fullmatch(r"[ -~]{1,500}", text):
            raise Failure("Use one line of up to 500 printable US keyboard characters", 400)
        if body.get("safeField") is not True:
            raise Failure("Confirm a safe text field first", 400)
        request["text"] = text
    if not _focus_lock.acquire(blocking=False):
        raise Failure("A focus check or typing is already in progress", 409)
    try:
        preview, _preview = _preview, None
        route = _get("_kde_route")
        if action != "check":
            if (not preview or preview[0] is not route or preview[1] < time.monotonic()
                    or preview[2] != body.get("preview")):
                raise Failure("Check focus again before typing", 409)
            # Admit atomically with pad and Live Control batches. Never hold
            # the shared input locks over the SSH round trip.
            with _get("_pad_send_lock"):
                if _get("typed_in_kde")([]) or time.time() < _get("_typed_until"):
                    raise Failure("Wait for earlier typing to finish, then check focus again", 409)
                _focused_typing.set()
            request["target"] = preview[3]
        here = _get("HERE")
        payload = [(here / name).read_text(encoding="utf-8") for name in ("frame_touch.py", "frame_text.py")]
        try:
            result = json.loads(_get("ssh")(_TEXT_COMMAND, stdin=json.dumps([*payload, request]), timeout=35))
        except (Failure, OSError, ValueError):
            # No transport detail, captured output or retry for a possible partial send.
            raise Failure("Could not confirm input. Check the field before trying again.", 409) from None
        if not isinstance(result, dict):
            raise Failure("Could not confirm input. Check the field before trying again.", 409)
        if action == "check" and result.get("target"):
            token = secrets.token_hex(16)
            _preview = route, time.monotonic() + 60, token, result.pop("target")
            result["preview"] = token
        return result
    finally:
        _focused_typing.clear()
        _focus_lock.release()


# ---- keyboard and pointer (KDE Connect on the Frame, see frame_input_agent.py) ----

INPUT_FLAGS = ("singleclick", "doubleclick", "middleclick", "rightclick", "singlehold", "singlerelease",
               "scroll", "ctrl", "alt", "shift", "super")
INPUT_MOVE_LIMIT = 2000  # pixels per event
INPUT_TEXT_LIMIT = 500  # characters per event
INPUT_BATCH_LIMIT = 200  # events per request


def input_event(event):
    """Validate text/tap input and physical Linux key press/release events."""
    if not isinstance(event, dict):
        raise Failure("each input event must be an object", 400)
    move_limit = _get("INPUT_MOVE_LIMIT")
    text_limit = _get("INPUT_TEXT_LIMIT")
    out = {}
    for name in ("dx", "dy"):
        value = event.get(name)
        if value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise Failure(f"{name} must be a number", 400)
        out[name] = max(-move_limit, min(move_limit, round(float(value), 2)))
    for name in _get("INPUT_FLAGS"):
        if event.get(name) is True:
            out[name] = True
    key = event.get("key")
    if key is not None:
        if not isinstance(key, str) or not 0 < len(key) <= text_limit:
            raise Failure(f"key must be text of 1 to {text_limit} characters", 400)
        out["key"] = key
    special = event.get("specialKey")
    if special is not None:
        # KDE Connect's numbering: 1 Backspace … 14 Escape, 21-32 F1-F12.
        if isinstance(special, bool) or not isinstance(special, int) or not 1 <= special <= 32:
            raise Failure("specialKey must be a whole number from 1 to 32", 400)
        out["specialKey"] = special
    if "keyCode" in event:
        code = event["keyCode"]
        if isinstance(code, bool) or not isinstance(code, int) or not 0 < code < 768:
            raise Failure("keyCode must be a Linux key code", 400)
        if not isinstance(event.get("down"), bool):
            raise Failure("keyCode needs a boolean down state", 400)
        if "key" in out or "specialKey" in out or any(out.get(m) for m in ("ctrl", "alt", "shift", "super")):
            raise Failure("keyCode cannot also contain text, specialKey or modifier flags", 400)
        out.update(keyCode=code, down=event["down"])
    if not set(out) - {"ctrl", "alt", "shift", "super"}:
        raise Failure("input event has nothing to do", 400)
    return out


def input_client():
    """A stable id for this device, so KDE Connect on the Frame keeps its pairing apart.

    The iPhone app passes one (FRAME_CLIENT). A computer makes one the first time
    and keeps it: host names alone can clash (desk.home and desk.office).
    """
    env = _get("os").environ
    if env.get("FRAME_CLIENT"):
        return env["FRAME_CLIENT"]
    if _get("LOCAL"):
        return _get("DEVICE")
    path = _get("frame_host").data_dir("input-client-id")
    try:
        saved = path.read_text(encoding="utf-8", errors="replace").strip()
        if re.fullmatch(r"[A-Za-z0-9_-]{4,64}", saved):
            return saved
    except OSError:
        pass
    made = (re.sub(r"[^A-Za-z0-9-]", "", _get("INPUT_NAME"))[:24] or "computer") + "-" + secrets.token_hex(4)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(made, encoding="utf-8")
    except OSError:
        pass  # still works this time; it pairs again next time
    return made


# KDE Connect for the Frame, as Frame Control ships it (frame/kdeconnect/NOTICE.md).
KDECONNECT = server_ssh.HERE.parent / "frame" / "kdeconnect"
KDECONNECT_HOME = ".local/share/frame-control/kdeconnect"


def kdeconnect_packages():
    """[(file, sha256), ...] from frame/kdeconnect/packages.json; [] if it's missing."""
    try:
        manifest = json.loads((_get("KDECONNECT") / "packages.json").read_text(encoding="utf-8"))
        if not isinstance(manifest, dict) or not isinstance(manifest.get("packages"), list):
            return []
        out = []
        for p in manifest["packages"]:
            if not isinstance(p, dict):
                return []
            name, sha = p.get("file"), p.get("sha256")
            if not isinstance(name, str) or not name or "/" in name or "\\" in name or name in (".", ".."):
                return []
            if not isinstance(sha, str) or not sha:
                return []
            out.append((name, sha))
        return out
    except (OSError, ValueError, KeyError, TypeError):
        return []


def kdeconnect_stamp(packages):
    """What the agent writes once these are unpacked (frame_input_agent.stamp)."""
    return "".join(f"{sha}  {name}\n" for name, sha in packages)


def file_sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


class InputAgent:
    """frame_input_agent.py running on the Frame, fed events over one long-lived ssh.

    Before starting it, copies KDE Connect to the Frame if it isn't there yet. The
    agent unpacks it, pairs, and reports its state ({"state": "off" | "installing" |
    "starting" | "pairing" | "ready" | "error"}).
    """

    def __init__(self, source=None, packages=None):
        resolved_source = (_get("HERE") / "frame_input_agent.py") if source is None else source
        self.source, self.proc, self.lock, self.write_lock = resolved_source, None, threading.Lock(), threading.Lock()
        self.packages = _get("kdeconnect_packages")() if packages is None else packages
        # generation counts stop()s; launching is the generation a launch is under way for.
        self.status, self.launching, self.generation = {"state": "off"}, None, 0
        # Each launch thread retains its owner through delivery, retry and late
        # cleanup, even when a new generation starts concurrently.
        self._launch_local = threading.local()

    def delivery_ssh(self, command, **kwargs):
        context = getattr(self._launch_local, "context", None)
        if context:
            with self.lock:
                if self.generation != context[0]:
                    raise Failure("stopped")
            return _get("ssh")(command, route=context[1], **kwargs)
        return _get("ssh")(command, **kwargs)

    def command(self, folder=""):
        # Raw base64 for the touch helper exceeds Windows' command-line limit.
        # Keep stdin available for the long-lived stream of input events.
        code = base64.b64encode(zlib.compress(self.source.read_bytes())).decode()
        client = _get("input_client")()
        input_name = _get("INPUT_NAME")
        return ("python3 -u -c " + shlex.quote(
            f"import base64,zlib;exec(compile(zlib.decompress(base64.b64decode('{code}')),'frame_input_agent','exec'))")
            + f" {shlex.quote(client)} {shlex.quote(input_name)} {shlex.quote(folder)}"
            + f" {shlex.quote(json.dumps(self.packages, separators=(',', ':')))}")

    def deliver(self, report, force=False):
        """Where the agent finds the packages on the Frame, copying them there first if needed.

        On the Frame itself (the iPhone app) they came with the bundle. Otherwise they
        go over the SSH connection, unless the Frame already has them unpacked (`force`:
        the agent found it didn't after all).
        """
        kdeconnect = _get("KDECONNECT")
        kdeconnect_home = _get("KDECONNECT_HOME")
        if _get("LOCAL"):
            return str(kdeconnect / "packages")
        if not self.packages:
            return ""  # nothing to copy (the agent says so if it needed them)
        if not force:
            # Bytes, so Windows doesn't turn the stamp's line ends into CRLF.
            have = self.delivery_ssh(f"{{ test -x /usr/lib/kdeconnectd || cmp -s - {kdeconnect_home}/root/.frame-control-packages; }}"
                       " && echo yes || true", stdin=_get("kdeconnect_stamp")(self.packages).encode(), text=False, timeout=20)
            if have.strip() == b"yes":
                return ""
        # A folder of its own: a cancelled start's agent may still be cleaning up another.
        folder = f"{kdeconnect_home}/incoming/{secrets.token_hex(8)}"
        try:
            self.delivery_ssh(f"mkdir -p {folder}", timeout=20)
            for name, sha in self.packages:
                path = kdeconnect / "packages" / name
                if not path.is_file() or _get("file_sha256")(path) != sha:
                    raise Failure(f"{name} is missing or damaged in this copy of Frame Control"
                                  " (a build runs app/build/fetch-deps.js to add it)", 500)
                report(f"Copying KDE Connect to the Frame ({name.rsplit('-', 3)[0]})")
                quoted = shlex.quote(name)
                self.delivery_ssh(f"cd {folder} && cat > {quoted}.part && mv {quoted}.part {quoted}",
                    stdin=path.read_bytes(), text=False, timeout=600)
        except (Failure, OSError):
            self.discard(folder)  # a partial copy is no use to anyone
            raise
        return f"~/{folder}"

    def discard(self, folder):
        """Remove a copy no agent will take over (best effort; agents tidy up old ones too)."""
        kdeconnect_home = _get("KDECONNECT_HOME")
        folder = folder.removeprefix("~/")
        if re.fullmatch(rf"{re.escape(kdeconnect_home)}/incoming/[0-9a-f]+", folder) and not _get("LOCAL"):
            try:
                context = getattr(self._launch_local, "context", None)
                _get("ssh")(f"rm -rf {shlex.quote(folder)}", timeout=20, **({"route": context[1]} if context else {}))
            except (Failure, OSError):
                pass  # never let tidying up get in the way of reporting and retrying

    def start(self):
        with _get("_route_lock"), self.lock:
            if self.launching == self.generation or (self.proc and self.proc.poll() is None):
                return
            # (A launch from before a stop() may still be finishing; it ends itself.)
            self.launching, self.status = self.generation, {"state": "starting"}
            generation = self.generation
            route = tuple([*_get("SSH"), _get("FRAME")])

        def run():
            self._launch_local.context = (generation, route)
            try:
                self._launch(generation)
            finally:
                del self._launch_local.context
        try:
            _get("threading").Thread(target=run, daemon=True).start()
        except Exception:
            with self.lock:
                if self.launching == generation:
                    self.launching = None
                if self.generation == generation:
                    self.status = {"state": "error", "message": "Couldn't start the input worker"}
            raise

    def _launch(self, generation, force=False):
        try:
            self._launch_once(generation, force)
        except Exception as e:  # whatever went wrong, never leave it stuck "starting"
            with self.lock:
                if self.launching == generation:
                    self.launching = None
                if self.generation == generation and self.status.get("state") in ("starting", "installing"):
                    self.status = {"state": "error", "message": f"Couldn't start the keyboard and trackpad: {e}"}

    def _launch_once(self, generation, force):
        previous = getattr(self._launch_local, "context", None)
        if previous is None:  # direct synchronous callers, including offline probes
            with _get("_route_lock"), self.lock:
                self._launch_local.context = (generation, tuple([*_get("SSH"), _get("FRAME")]))
        try:
            self._launch_routed(generation, force, self._launch_local.context[1])
        finally:
            if previous is None:
                del self._launch_local.context

    def _launch_routed(self, generation, force, route):
        sub = _get("subprocess")
        tunnels = _get("_live_tunnels")

        def report(message):
            with self.lock:
                if self.generation == generation:
                    self.status = {"state": "installing", "message": message}
        folder = ""
        errors = None
        try:
            errors = _get("tempfile").TemporaryFile()
            with self.lock:
                if self.generation != generation:
                    raise Failure("stopped")
            _get("ensure_master")()
            with self.lock:
                if self.generation != generation:
                    raise Failure("stopped")
            folder = self.deliver(report, force)
            with self.lock:
                stopped = self.generation != generation
                command = [*route, self.command(folder)] if not stopped else None
            if stopped:  # turned off while copying
                raise Failure("stopped")
            proc = sub.Popen(command, stdin=sub.PIPE,
                             stdout=sub.PIPE, stderr=errors)
        except (Failure, OSError) as e:
            if errors is not None:
                errors.close()
            self.discard(folder)  # no agent will take the copy over
            message = str(e)
            friendly = _get("unreachable")(message)
            with self.lock:
                if self.launching == generation:
                    self.launching = None
                if self.generation == generation:
                    self.status = {"state": "error", "message": friendly or message,
                                   **({"offline": True} if friendly else {})}
            return
        tunnels.add(proc)
        with self.lock:
            if self.launching == generation:
                self.launching = None
            stale = self.generation != generation
            if not stale:
                self.proc = proc
        if stale:  # turned off meanwhile
            self.close(proc)
        try:
            wanted, heard = self._watch(proc, errors, retry=not force)
        finally:
            errors.close()
        if not heard:
            # The agent never started (or was stopped first), so it can't tidy the copy up.
            self.discard(folder)
        if wanted and not force:
            # It needed the packages after all (another device changed what's
            # installed after we looked): copy them and start once more.
            with self.lock:
                # Unless a start() already took over (it launches, and copies if still needed).
                if self.proc is not proc or self.generation != generation or self.launching is not None:
                    return
                self.proc, self.launching, self.status = None, generation, {"state": "starting"}
            self._launch(generation, force=True)

    def _watch(self, proc, errors, retry=False):
        """Follow the agent's status until it exits. Returns whether it asked for the
        packages (`retry`: the caller will send them, so that isn't an error yet), and
        whether it said anything at all (then it holds its copy and tidies it up)."""
        wanted = heard = False
        for line in proc.stdout:
            try:
                status = json.loads(line)
            except ValueError:
                continue
            if isinstance(status, dict) and isinstance(status.get("state"), str):
                heard = True
                if status["state"] == "need-packages":
                    wanted = True
                    continue
                with self.lock:
                    if self.proc is proc:
                        self.status = status
        proc.wait()
        _get("_live_tunnels").discard(proc)
        try:
            errors.seek(0)
            detail = _get("strip_ansi")(errors.read().decode(errors="replace")).strip()
        except OSError:
            detail = ""
        with self.lock:
            if self.proc is proc and self.status.get("state") != "error" and not (wanted and retry):
                message = detail.splitlines()[-1] if detail else "The connection to the Frame ended"
                if wanted:
                    message = "KDE Connect didn't reach the Frame"
                friendly = _get("unreachable")(message)
                self.status = {"state": "error", "message": friendly or message, **({"offline": True} if friendly else {})}
        return wanted, heard

    def send(self, events):
        """Forward events if the agent is ready; start it if it isn't running.

        Returns the state, with "sent" saying whether the events went; if not,
        the page keeps them and sends them again once the state is "ready".
        """
        with self.write_lock:
            with self.lock:
                proc, ready = self.proc, self.status.get("state") == "ready"
            sent = False
            start = not (proc and proc.poll() is None)
            if not start and ready and events:
                try:
                    proc.stdin.write((json.dumps(events) + "\n").encode())
                    proc.stdin.flush()
                    sent = True
                except (BrokenPipeError, OSError, ValueError):
                    pass  # _watch reports how it ended
        # start() captures the route under _route_lock. Never acquire that lock
        # under write_lock: route() takes them in the opposite order to stop us.
        if start:
            self.start()
        with self.lock:
            return {**self.status, "sent": sent}

    def stop(self):
        with self.write_lock:
            with self.lock:
                proc, self.proc, self.status = self.proc, None, {"state": "off"}
                self.generation += 1
            if proc and proc.poll() is None:
                self.close(proc)

    def close(self, proc):
        try:
            proc.terminate()
        except OSError:
            pass


_input = InputAgent()


# KDE Connect's specialKey numbers -> Linux key codes (KEY_BACKSPACE, KEY_TAB, ...).
PAD_KEYS = {1: 14, 2: 15, 4: 105, 5: 103, 6: 106, 7: 108, 8: 104, 9: 109, 10: 102, 11: 107, 12: 28, 13: 111, 14: 1,
            **{21 + i: code for i, code in enumerate([59, 60, 61, 62, 63, 64, 65, 66, 67, 68, 87, 88])}}
PAD_MODS = (("ctrl", 29), ("alt", 56), ("shift", 42), ("super", 125))
PAD_CLICKS = {"singleclick": "left", "rightclick": "right", "middleclick": "middle"}
PAD_NOTCH = 15  # scroll units for one wheel notch


def typed_in_kde(events):
    """Whether these events must go the KDE Connect way: they hold an accent or emoji, or
    earlier ones are queued, being sent or still being typed there (typing must stay in
    order, so it can't be split between the two ways)."""
    with _get("_kde_lock"):
        waiting = bool(_get("_kde_queue")) or _get("time").time() < _get("_kde_until")
    ascii_keys = _get("frame_touch").ASCII
    return waiting or any(ch not in ascii_keys for e in events for ch in e.get("key", ""))


def pad_events(events, kde=False):
    """The trackpad's and key row's events as (gamescope events, KDE Connect events).

    Gamescope's own input reaches every panel and needs nothing installed, but types only
    US-keyboard characters. With kde, the keyboard goes to KDE Connect as it was sent, so
    text stays in order; the pointer always goes through gamescope.
    """
    ascii_keys = _get("frame_touch").ASCII
    out, slow = [], []

    def tap(code, mods):
        down = [{"key": c, "down": True} for c in mods]
        out.extend(down + [{"key": code, "down": True}, {"key": code, "down": False}]
                   + [{"key": c, "down": False} for c in reversed(mods)])
    for e in events:
        mods = [code for name, code in PAD_MODS if e.get(name)]
        if "keyCode" in e:
            # Physical keys have their own ordered press/release stream. Never
            # hand these stateful events to KDE Connect's text-only tap route.
            out.append({"key": e["keyCode"], "down": e["down"]})
        if "dx" in e or "dy" in e:
            if not e.get("scroll"):
                out.append({k: e[k] for k in ("dx", "dy") if k in e})
        if e.get("scroll"):
            out.append({"scroll": [0, -(e.get("dy") or 0) * PAD_NOTCH]})
        for flag, button in PAD_CLICKS.items():
            if e.get(flag):
                out += [{"button": button, "down": True}, {"button": button, "down": False}]
        if e.get("doubleclick"):
            out += [{"button": "left", "down": d} for d in (True, False, True, False)]
        if e.get("singlehold"):
            out.append({"button": "left", "down": True})
        if e.get("singlerelease"):
            out.append({"button": "left", "down": False})
        if kde and ("key" in e or "specialKey" in e):
            slow.append({k: e[k] for k in ("key", "specialKey", "ctrl", "alt", "shift", "super") if k in e})
            continue
        if "specialKey" in e and e["specialKey"] in PAD_KEYS:
            tap(PAD_KEYS[e["specialKey"]], mods)
        if "key" in e:
            for ch in e["key"]:
                if ch not in ascii_keys:
                    continue  # only reached when kde is wrong; the caller checks typed_in_kde first
                elif mods:
                    code, shifted = ascii_keys[ch]
                    tap(code, mods + ([42] if shifted and 42 not in mods else []))
                else:
                    if out and "text" in out[-1] and len(out[-1]["text"]) < 100:
                        out[-1]["text"] += ch
                    else:
                        out.append({"text": ch})
    return out, slow


def remote_input(body):
    """{"events": [...]} sends keyboard and pointer events; {} (or none yet) just starts the agent.

    "sent" in the answer means the whole batch is taken (the page keeps it and tries again
    if not), so the keyboard's share is queued only once that's so.
    """
    batch_limit = _get("INPUT_BATCH_LIMIT")
    events = body.get("events", [])
    if not isinstance(events, list) or len(events) > batch_limit:
        raise Failure(f"events must be a list of at most {batch_limit}", 400)
    validate = _get("input_event")
    events = [validate(e) for e in events]
    # Serialize admission with other requests and the sender. Keep route -> pad
    # order: either agent may synchronously capture its route during send().
    with _get("_route_lock"), _get("_pad_send_lock"):
        touch, slow = _get("pad_events")(events, _get("typed_in_kde")(events))
        conflict = _typing_conflict(touch, slow)
        if conflict:
            return conflict
        with _get("_kde_lock"):
            blocked = slow and (_get("_kde_error") or len(_get("_kde_queue")) + len(slow) > _get("KDE_QUEUE_LIMIT"))
        if blocked:
            # Refuse the WHOLE batch before sending its clicks/moves. The page
            # retains it and polls, so a retry cannot duplicate pointer events.
            return _get("pad_status")({"state": "waiting", "sent": False})
        status = _get("_touch").send(touch)
        if touch and not status.get("sent"):
            return status
        if touch:
            _get("_note_typed")(touch)
        if slow:
            _get("_queue_for_kde")(slow)
        # Poll at least once after accepting text, even if its worker finished
        # already, so an asynchronous error is visible without another keypress.
        return _get("pad_status")({**status, "sent": True}, pending=bool(slow))


# Typing KDE Connect is to do: it starts the first time it's needed, so this waits for it.
# Nothing on the Frame says when typed text has landed, so each way holds the other back
# for as long as what it was given should take (a short margin on a time estimate).
_kde_queue = []
_kde_lock = threading.Lock()
_pad_send_lock = threading.Lock()
_kde_worker = [None]
_kde_error = None
_kde_until = 0.0     # keys typed through KDE Connect should have landed by then
_typed_until = 0.0   # when gamescope's agent will have typed everything it's been given
_kde_route = object()
_kde_cancel = threading.Event()
KDE_QUEUE_LIMIT = 200
KDE_WAIT = 90  # seconds to wait before pausing queued text for an explicit retry
TYPING_SETTLE = 0.6  # seconds past the estimate, once


def reset_pad_route():
    """Discard input for the headset being left, including batches waiting for an agent."""
    with _get("_route_lock"), _get("_pad_send_lock"), _get("_kde_lock"):
        _get("_kde_cancel").set()
        _set("_kde_cancel", _get("threading").Event())
        _set("_kde_route", object())
        _get("_kde_queue").clear()
        _get("_kde_worker")[0] = None
        _set("_kde_error", None)
        _set("_kde_until", 0.0)
        _set("_typed_until", 0.0)
        _get("_input").stop()
        _get("_touch").stop()


def typing_seconds(touch):
    """How long gamescope's agent takes over these: it sleeps 8 ms after every key transition."""
    ascii_keys = _get("frame_touch").ASCII
    transitions = 0
    for e in touch:
        if "text" in e:
            transitions += sum(2 + 2 * ascii_keys[ch][1] for ch in e["text"] if ch in ascii_keys)
        elif "key" in e:
            transitions += 1
    return transitions * 0.008


def _note_typed(touch):
    seconds = _get("typing_seconds")(touch)
    if seconds:
        with _get("_kde_lock"):  # the end of the work, which queues up; the margin is added once, where it's checked
            _set("_typed_until", max(_get("_typed_until"), _get("time").time()) + seconds)


def pad_status(status, pending=False):
    with _get("_kde_lock"):
        err = _get("_kde_error")
        if err:
            return {**status, "state": "error", "message": err}
        # Accepted Unicode may still be landing after its sender queue empties.
        # Keep the page polling (and physical modifier capture blocked) until
        # the existing typing estimate settles.
        q = _get("_kde_queue")
        if (q or pending or _get("time").time() < _get("_kde_until")) and status.get("state") != "error":
            return {**status, "queued": len(q) or 1}
    return status


def start_pad():
    with _get("_route_lock"), _get("_pad_send_lock"):
        status = _get("_touch").send([])
        with _get("_kde_lock"):
            if _get("_kde_queue") and _get("_kde_worker")[0] is None:
                _get("_start_kde_locked")()  # explicit Try again retries retained text
        return _get("pad_status")(status)


def _start_kde_locked():
    _set("_kde_error", None)
    worker_slot = _get("_kde_worker")
    try:
        worker = _get("threading").Thread(target=_get("_drain_kde"), args=(_get("_kde_route"), _get("_kde_cancel")), daemon=True)
        worker_slot[0] = worker
        worker.start()
    except Exception:
        worker_slot[0] = None
        _set("_kde_error", "Couldn't start queued typing. Text is retained; try again.")


def _queue_for_kde(events):
    with _get("_kde_lock"):
        q = _get("_kde_queue")
        if len(q) + len(events) > _get("KDE_QUEUE_LIMIT"):
            return False
        q.extend(events)
        if _get("_kde_worker")[0] is None and not _get("_kde_error"):
            _get("_start_kde_locked")()
        return True


def _drain_kde(route, cancel):
    """One sender, in order. In-flight text stays in the bounded queue until sent.
    Errors retain it for an explicit retry; only a headset switch cancels it."""
    tm = _get("time")
    kde_lock = _get("_kde_lock")
    kde_queue = _get("_kde_queue")
    kde_worker = _get("_kde_worker")
    deadline = tm.time() + _get("KDE_WAIT")
    try:
        while True:
            with kde_lock:
                if route is not _get("_kde_route"):
                    return
                batch = kde_queue[:_get("INPUT_BATCH_LIMIT")]
                if not batch:
                    kde_worker[0] = None
                    return
                wait = _get("_typed_until") + _get("TYPING_SETTLE") - tm.time()
                _set("_kde_until", tm.time() + 3600)  # held while in flight
            if wait > 0 and cancel.wait(wait):
                return
            # Match route()/reset_pad_route()'s lock order. send() may start an
            # agent and take _route_lock again to capture its immutable route.
            with _get("_route_lock"), _get("_pad_send_lock"):
                with kde_lock:
                    if route is not _get("_kde_route"):
                        return
                status = _get("_input").send(batch)
            with kde_lock:
                if route is not _get("_kde_route"):
                    return
                if status.get("sent"):
                    del kde_queue[:len(batch)]
                    _set("_kde_until", tm.time() + len(batch) * 0.03 + _get("TYPING_SETTLE"))
                    deadline = tm.time() + _get("KDE_WAIT")
                    continue
                _set("_kde_until", 0.0)
                if status.get("state") == "error" or tm.time() > deadline:
                    _set("_kde_error", "Queued typing didn't reach the input service. Text is retained; try again.")
                    kde_worker[0] = None
                    return
            if cancel.wait(0.4):
                return
    except Exception:
        # A stale worker must never retire the new route's worker or alter its
        # queue/timing. Retain unsent text and let the page report/retry failure.
        with kde_lock:
            if route is _get("_kde_route"):
                _set("_kde_until", 0.0)
                kde_worker[0] = None
                _set("_kde_error", "Queued typing failed. Text is retained; try again.")


# ---- touch: the headset's panels, through gamescope's own input (frame_touch.py) ----

PANEL_WINDOW = re.compile(r"^[0-9]{1,10}$")
PANEL_DISPLAY = re.compile(r"^:[0-9]{1,2}$")
TOUCH_BUTTONS = ("left", "right", "middle")


def panels():
    """The headset's app panels (window, display, name, size) and which has focus."""
    try:
        data = json.loads(_get("ssh")("python3 - panels", stdin=(_get("HERE") / "frame_touch.py").read_text(encoding="utf-8"), timeout=20))
    except ValueError:
        raise Failure("Unexpected response from Frame", 502) from None
    if not isinstance(data, dict):
        raise Failure("Unexpected response from Frame", 502)
    return data


def panel_target(q):
    window, display = (q.get("window") or [""])[0], (q.get("display") or [""])[0]
    if not PANEL_WINDOW.fullmatch(window) or not PANEL_DISPLAY.fullmatch(display):
        raise Failure("window must be a window id and display an X display such as :1", 400)
    return window, display


def panel_capture(query):
    """One frame of a panel's own window, as PNG (its pixels, without the room around it)."""
    window, display = _get("panel_target")(parse_qs(query))
    return _get("ssh")(
        f"DISPLAY={display} timeout 10 ffmpeg -hide_banner -loglevel error -nostdin -f x11grab "
        f"-window_id {window} -i {display} -frames:v 1 -f image2pipe -c:v png -",
        timeout=20, text=False,
    )


def touch_event(event):
    """A frame_touch.py event with only the fields it knows, in range."""
    if not isinstance(event, dict):
        raise Failure("each touch event must be an object", 400)

    def num(name, limit):
        value = event.get(name)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise Failure(f"{name} must be a number", 400)
        return max(-limit, min(limit, round(float(value), 4)))
    out = {}
    if "fx" in event or "fy" in event:
        if "window" not in event:
            raise Failure("a position needs the panel's window and display", 400)
        out.update(fx=num("fx", 1), fy=num("fy", 1))
    # Any event can name the panel it's meant for; the Frame drops it if another has focus.
    if "window" in event:
        window, display = event.get("window"), event.get("display")
        if isinstance(window, bool) or not isinstance(window, int) or window <= 0:
            raise Failure("window must be the panel's window id", 400)
        if not isinstance(display, str) or not PANEL_DISPLAY.fullmatch(display):
            raise Failure("display must be an X display such as :1", 400)
        out.update(window=window, display=display)
    move_limit = _get("INPUT_MOVE_LIMIT")
    for name in ("dx", "dy"):
        if name in event:
            out[name] = num(name, move_limit)
    if "button" in event:
        if event["button"] not in TOUCH_BUTTONS:
            raise Failure(f"button must be one of {', '.join(TOUCH_BUTTONS)}", 400)
        out["button"], out["down"] = event["button"], event.get("down") is not False
    if "scroll" in event:
        sc = event["scroll"]
        if not isinstance(sc, list) or len(sc) != 2:
            raise Failure("scroll must be [dx, dy]", 400)
        out["scroll"] = [num_value(v, 5000) for v in sc]
    if "key" in event:
        key = event["key"]
        if isinstance(key, bool) or not isinstance(key, int) or not 0 < key < 768:
            raise Failure("key must be a Linux key code", 400)
        out["key"], out["down"] = key, event.get("down") is not False
    text_limit = _get("INPUT_TEXT_LIMIT")
    if "text" in event:
        text = event["text"]
        if not isinstance(text, str) or not 0 < len(text) <= text_limit:
            raise Failure(f"text must be 1 to {text_limit} characters", 400)
        out["text"] = text
    if not set(out) - {"window", "display"}:
        raise Failure("touch event has nothing to do", 400)
    return out


def num_value(value, limit):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise Failure("scroll values must be numbers", 400)
    return max(-limit, min(limit, round(float(value), 2)))


class TouchAgent(InputAgent):
    """frame_touch.py on the Frame, fed events over one long-lived ssh. Nothing to install:
    it uses gamescope's own input socket and the libei that's on the image."""

    def __init__(self):
        super().__init__(source=_get("HERE") / "frame_touch.py", packages=[])

    def close(self, proc):
        # EOF lets the helper release held keys/buttons in finally, including
        # when a start was invalidated while Popen was still returning.
        try:
            proc.stdin.close()
        except (BrokenPipeError, OSError, ValueError):
            try:
                proc.terminate()
            except OSError:
                pass

    def deliver(self, report, force=False):
        return ""

    def command(self, folder=""):
        code = base64.b64encode(zlib.compress(self.source.read_bytes())).decode()
        return "python3 -u -c " + shlex.quote(
            f"import base64,zlib;exec(compile(zlib.decompress(base64.b64decode('{code}')),'frame_touch','exec'))")


_touch = TouchAgent()


def remote_touch(body):
    """{"events": [...]} points, clicks, scrolls and types into the focused panel."""
    batch_limit = _get("INPUT_BATCH_LIMIT")
    events = body.get("events", [])
    if not isinstance(events, list) or len(events) > batch_limit:
        raise Failure(f"events must be a list of at most {batch_limit}", 400)
    validate = _get("touch_event")
    touch = [validate(e) for e in events]
    with _get("_route_lock"), _get("_pad_send_lock"):
        conflict = _typing_conflict(touch)
        if conflict:
            return conflict
        status = _get("_touch").send(touch)
        if status.get("sent"):
            _get("_note_typed")(touch)
        return status


def _on_route_change():
    _get("reset_pad_route")()


server_ssh.register_route_hook(_on_route_change)
