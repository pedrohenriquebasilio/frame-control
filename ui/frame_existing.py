"""Discover and reference-import externally sideloaded apps on the Steam Frame.

Read-only headset discovery of apps installed outside Frame Control before or
alongside it:
  - External Android / Lepton apps (Steam shortcuts, unmanaged ~/Applications/Android
    folders, and third-party APKs inside Lepton compatdata)
  - Non-Steam shortcuts and native Linux / Windows shortcuts in Steam
  - External Devkit games (e.g. uploaded by Valve's SteamOS Devkit Client)
  - Installed Flatpak apps and user .desktop entries

Reference-only contract:
  - Discovery and import NEVER modify, move, take over, reinstall, or delete any
    files, saves, launchers, or Steam shortcuts on the Frame.
  - Imported references are stored locally in frame_host.data_dir("imported-apps.json"),
    scoped per headset target and Steam account.
  - Safe open uses ONLY verified trusted launcher identities (active-account Steam
    shortcut `steam://rungameid/<game_id>` or verified Devkit `gameid`). Frame
    Control NEVER executes raw discovered commands or arbitrary shell paths.
  - Removing an imported entry deletes ONLY the local Frame Control reference.

Python stdlib only.
"""
import hashlib
import json
import os
import posixpath
import re
import secrets
import shlex
import tempfile
import threading
import time
from pathlib import Path

import frame_android
import frame_host
import frame_titles
from frame_android import FrameError

STORE_VERSION = 1


class ConflictError(FrameError):
    """State changed or entry is ineligible (HTTP 409)."""


class NotFoundError(FrameError):
    """Referenced import does not exist for this target (HTTP 404)."""
STORE_FILE = "imported-apps.json"
MAX_STORE_BYTES = 4 * 1024 * 1024
MAX_TARGET_LEN = 4096
SCAN_TTL = 600
MAX_SCANS = 16
SHORTCUT_BIT = 0x80000000
MAX_UINT32 = 0xFFFFFFFF

HEADSET_ID_RE = re.compile(r"^[0-9a-f]{16}$")
STEAM_ACCOUNT_RE = re.compile(r"^[1-9][0-9]{0,11}$")
FLATPAK_ID_RE = re.compile(r"^[A-Za-z_][\w-]*(?:\.[A-Za-z_][\w-]*){2,}$", re.ASCII)
IMPORT_ID_RE = re.compile(r"^imp_[0-9a-f]{16}$")
SAFE_DEVICE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

_store_lock = threading.RLock()
_scans_lock = threading.Lock()
_scans = {}

_LEPTON_HINT_RE = re.compile(
    r"(?:lepton|lepton-steamlaunch|\.apk\b|applications/android/|steam_compat_install_path)",
    re.I,
)
_FLATPAK_RUN_RE = re.compile(
    r"(?:^|\s)run(?:\s+[^\n]*?)?\s+([A-Za-z_][\w-]*(?:\.[A-Za-z_][\w-]*){2,})(?:\s|$)"
)
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")


def _clean_text(value, max_len=200):
    if not isinstance(value, str):
        return ""
    s = value.strip()
    if len(s) > max_len:
        s = s[:max_len].rstrip()
    return s


def _has_control_chars(value):
    return isinstance(value, str) and bool(_CONTROL_CHARS_RE.search(value))


def _valid_shortcut_appid(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, str) and value.isascii() and value.isdigit():
        value = int(value)
    if type(value) is not int:
        return None
    if SHORTCUT_BIT <= value <= MAX_UINT32:
        return value
    return None


def _shortcut_game_id(appid):
    return str((int(appid) << 32) | 0x02000000)


def _valid_steam_account(value):
    return value if isinstance(value, str) and STEAM_ACCOUNT_RE.fullmatch(value) else None


def _valid_headset_id(value):
    return value if isinstance(value, str) and HEADSET_ID_RE.fullmatch(value) else None


def _import_id(kind, identity_key):
    digest = hashlib.sha256(f"fc-import-v1:{kind}:{identity_key}".encode("utf-8")).hexdigest()[:16]
    return f"imp_{digest}"


def target_key_for(headset_id=None, device_id=None):
    hid = _valid_headset_id(headset_id)
    if hid:
        return f"headset:{hid}"
    if isinstance(device_id, str) and SAFE_DEVICE_ID_RE.fullmatch(device_id):
        return f"device:{device_id}"
    alias = getattr(frame_android, "FRAME", None) or "frame"
    if isinstance(alias, str) and SAFE_DEVICE_ID_RE.fullmatch(alias):
        return f"device:{alias}"
    return "device:frame"


def _store_path():
    return frame_host.data_dir(STORE_FILE)


def _empty_store():
    return {"version": STORE_VERSION, "targets": {}}


def _load_store():
    path = _store_path()
    try:
        st = path.stat()
        if st.st_size > MAX_STORE_BYTES:
            return _empty_store()
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return _empty_store()
    if not isinstance(raw, dict) or raw.get("version") != STORE_VERSION:
        return _empty_store()
    targets = raw.get("targets")
    if not isinstance(targets, dict):
        return _empty_store()
    cleaned = {}
    for tkey, bucket in targets.items():
        if not isinstance(tkey, str) or not (tkey.startswith("headset:") or tkey.startswith("device:")):
            continue
        if not isinstance(bucket, dict):
            continue
        raw_items = bucket.get("items")
        if not isinstance(raw_items, list):
            raw_items = []
        items = []
        seen = set()
        for item in raw_items:
            norm = _normalize_saved_item(item)
            if norm and norm["id"] not in seen:
                seen.add(norm["id"])
                items.append(norm)
        cleaned[tkey] = {
            "headset_id": _valid_headset_id(bucket.get("headset_id")),
            "device_id": bucket.get("device_id") if isinstance(bucket.get("device_id"), str) and SAFE_DEVICE_ID_RE.fullmatch(bucket["device_id"]) else None,
            "updated_at": int(bucket["updated_at"]) if isinstance(bucket.get("updated_at"), (int, float)) else 0,
            "items": items,
        }
    return {"version": STORE_VERSION, "targets": cleaned}


def _save_store(data):
    path = _store_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, indent=1, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".imported-apps-", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _normalize_launcher_target(raw_target):
    if not isinstance(raw_target, str) or not raw_target or len(raw_target) > MAX_TARGET_LEN:
        return None
    if _has_control_chars(raw_target):
        return None
    if raw_target.endswith("/") or not (raw_target.startswith("/") or raw_target.startswith("~/")):
        return None
    norm = posixpath.normpath(raw_target)
    if norm in ("/", ".", "..", "~") or norm.endswith("/"):
        return None
    if not (norm.startswith("/") or norm.startswith("~/")):
        return None
    return norm


def _normalize_launcher(raw):
    if not isinstance(raw, dict):
        return {"method": "none"}
    method = raw.get("method")
    if method == "steam_shortcut":
        appid = _valid_shortcut_appid(raw.get("appid"))
        acct = _valid_steam_account(raw.get("steam_account"))
        has_target = "target" in raw and raw.get("target") is not None
        target = _normalize_launcher_target(raw.get("target")) if has_target else None
        if appid is None or (has_target and target is None):
            return {"method": "none"}
        out = {"method": "steam_shortcut", "appid": appid, "game_id": _shortcut_game_id(appid)}
        if acct:
            out["steam_account"] = acct
        if target:
            out["target"] = target
        return out
    if method == "devkit":
        did = raw.get("devkit_id")
        if isinstance(did, str) and frame_titles.ID_RE.fullmatch(did) and did.lower() not in frame_titles.RESERVED_IDS:
            has_target = "target" in raw and raw.get("target") is not None
            target = _normalize_launcher_target(raw.get("target")) if has_target else None
            if has_target and target is None:
                return {"method": "none"}
            out = {"method": "devkit", "devkit_id": did}
            appid = _valid_shortcut_appid(raw.get("appid"))
            if appid is not None:
                out["appid"] = appid
                out["game_id"] = _shortcut_game_id(appid)
            acct = _valid_steam_account(raw.get("steam_account"))
            if acct:
                out["steam_account"] = acct
            if target:
                out["target"] = target
            return out
        return {"method": "none"}
    return {"method": "none"}


def _normalize_saved_item(raw):
    if not isinstance(raw, dict):
        return None
    item_id = raw.get("id")
    if not isinstance(item_id, str) or not IMPORT_ID_RE.fullmatch(item_id):
        return None
    kind = raw.get("kind")
    if kind not in (
        "android_shortcut", "android_unlinked", "android_lepton",
        "shortcut", "devkit", "flatpak", "native_desktop",
    ):
        return None
    category = raw.get("category")
    if category not in ("android", "shortcut", "devkit", "flatpak", "native"):
        return None
    name = _clean_text(raw.get("name"), 160)
    if not name or _has_control_chars(name):
        return None
    pkg = raw.get("package")
    if not (isinstance(pkg, str) and frame_android.PKG_RE.fullmatch(pkg)):
        pkg = None
    flatpak_id = raw.get("flatpak_id")
    if not (isinstance(flatpak_id, str) and FLATPAK_ID_RE.fullmatch(flatpak_id)):
        flatpak_id = None
    devkit_id = raw.get("devkit_id")
    if not (isinstance(devkit_id, str) and frame_titles.ID_RE.fullmatch(devkit_id) and devkit_id.lower() not in frame_titles.RESERVED_IDS):
        devkit_id = None
    compat_id = raw.get("compat_id")
    if not (isinstance(compat_id, str) and compat_id.isascii() and compat_id.isdigit() and len(compat_id) <= 12):
        compat_id = None
    desktop_file = raw.get("desktop_file")
    if not (isinstance(desktop_file, str) and desktop_file.endswith(".desktop") and "/" not in desktop_file and not _has_control_chars(desktop_file)):
        desktop_file = None
    android_folder = raw.get("android_folder")
    if not (isinstance(android_folder, str) and android_folder and "/" not in android_folder and android_folder not in (".", "..") and not _has_control_chars(android_folder)):
        android_folder = None
    vr = raw.get("vr") if isinstance(raw.get("vr"), bool) else None
    location = _clean_text(raw.get("location"), 260)
    if _has_control_chars(location):
        location = ""
    launcher = _normalize_launcher(raw.get("launcher"))
    steam_account = _valid_steam_account(raw.get("steam_account")) or launcher.get("steam_account")
    notes = [
        _clean_text(n, 240)
        for n in (raw.get("notes") if isinstance(raw.get("notes"), list) else [])
        if isinstance(n, str) and n.strip() and not _has_control_chars(n)
    ][:6]
    return {
        "id": item_id,
        "kind": kind,
        "category": category,
        "name": name,
        "source_label": _clean_text(raw.get("source_label"), 80) or "External app",
        "package": pkg,
        "flatpak_id": flatpak_id,
        "devkit_id": devkit_id,
        "compat_id": compat_id,
        "desktop_file": desktop_file,
        "android_folder": android_folder,
        "version": _clean_text(raw.get("version"), 64),
        "vr": vr,
        "launcher": launcher,
        "steam_account": steam_account,
        "location": location,
        "notes": notes,
        "imported_at": int(raw["imported_at"]) if isinstance(raw.get("imported_at"), (int, float)) else 0,
    }


def has_any_saved():
    """True when at least one reference import is persisted for any target."""
    with _store_lock:
        store = _load_store()
        return any(bool(b.get("items")) for b in store["targets"].values())


def has_saved_for_device(device_id=None):
    """True when the local store already associates saved imports with this device_id."""
    dev_key = target_key_for(device_id=device_id)
    with _store_lock:
        store = _load_store()
        for tkey, bucket in store["targets"].items():
            if not bucket.get("items"):
                continue
            if tkey == dev_key:
                return True
            if device_id is not None and bucket.get("device_id") == device_id:
                return True
            if device_id is None and bucket.get("device_id") is None:
                return True
        return False


def has_any_headset_saved():
    """True when at least one headset-scoped (machine-id) bucket has saved imports."""
    with _store_lock:
        store = _load_store()
        return any(
            tkey.startswith("headset:") and bool(b.get("items"))
            for tkey, b in store["targets"].items()
        )


def needs_headset_lookup(device_id=None):
    """True when listing imports for device_id needs any contact with the Frame."""
    return has_saved_for_device(device_id=device_id) or has_any_headset_saved()


def saved_items_for(headset_id=None, device_id=None):
    """Read persisted reference imports for one target without touching the headset."""
    tkey = target_key_for(headset_id=headset_id, device_id=device_id)
    with _store_lock:
        store = _load_store()
        bucket = store["targets"].get(tkey)
        return list(bucket["items"]) if bucket else []


# ---- Frame-side read-only discovery script ----------------------------------

REMOTE_HEADSET_ID_SCRIPT = (
    'import hashlib, json\n'
    'try:\n'
    '    with open("/etc/machine-id", "r", encoding="utf-8", errors="replace") as f:\n'
    '        mid = f.read(256).strip()\n'
    'except OSError:\n'
    '    mid = ""\n'
    'hid = hashlib.sha256(("frame-control-headset:" + mid).encode("utf-8")).hexdigest()[:16] if mid else None\n'
    'print(json.dumps({"headset_id": hid}))\n'
)

REMOTE_PROBE_BODY = r'''
import base64, glob, hashlib, json, os, posixpath, re, shlex, shutil, socket, struct, subprocess, urllib.request, zlib

RAW_HOME = os.path.normpath(os.path.expanduser("~"))
HOME = os.path.realpath(RAW_HOME)
HOME_ALIASES = tuple(dict.fromkeys(p for p in (HOME, RAW_HOME) if p))
STEAM = os.path.join(HOME, ".local", "share", "Steam")
USERDATA = os.path.join(STEAM, "userdata")
COMPATDATA = os.path.join(STEAM, "steamapps", "compatdata")
ANDROID_DIR = os.path.join(HOME, "Applications", "Android")
DEVKIT_DIR = os.path.join(HOME, "devkit-game")
DESKTOP_DIR = os.path.join(HOME, ".local", "share", "applications")

PKG_RE = re.compile(r"^[A-Za-z][\w]*(\.[A-Za-z_][\w]*)+$", re.ASCII)
ACCT_RE = re.compile(r"^[1-9][0-9]{0,11}$")
DEVKIT_ID_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_-]{0,63}$")
RESERVED_DEVKIT = frozenset(("steam", "steamdeckard", "steamvr", "steamvrdeckard", "devkit-steam"))
MAX_VDF_BYTES = 8 * 1024 * 1024
MAX_VDF_DEPTH = 16
MAX_VDF_ENTRIES = 2000
MAX_SCRIPT_BYTES = 16384
MAX_DESKTOP_FILES = 200
MAX_DESKTOP_BYTES = 65536


def _read_text(path, limit=65536):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return f.read(limit)
    except OSError:
        return None


def _path_within(path, root):
    if not path or not root:
        return False
    if path == root:
        return True
    prefix = root if root.endswith(os.sep) else root + os.sep
    return path.startswith(prefix)


def _inside_home(path):
    try:
        real = os.path.realpath(path)
    except OSError:
        return False
    return _path_within(real, HOME)


def _declared_in_home(path):
    if not path:
        return False
    norm = os.path.normpath(path)
    if any(_path_within(norm, root) or _path_within(path, root) for root in HOME_ALIASES):
        return True
    cur = os.path.dirname(norm)
    while cur:
        if _inside_home(cur):
            return True
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    return False


def _display_path(path):
    if not path:
        return ""
    norm = os.path.normpath(path)
    for root in HOME_ALIASES:
        if norm == root:
            return "~"
        prefix = root if root.endswith(os.sep) else root + os.sep
        if norm.startswith(prefix):
            return "~/" + norm[len(prefix):]
    return path


def _headset_id():
    mid = (_read_text("/etc/machine-id", 256) or "").strip()
    if not mid:
        return None
    return hashlib.sha256(("frame-control-headset:" + mid).encode("utf-8")).hexdigest()[:16]


def _run_ro(cmd, timeout=3):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=timeout)
        return r.stdout if r.returncode == 0 else ""
    except (OSError, subprocess.TimeoutExpired):
        return ""


def _parse_vdf(data):
    """Bounded pure-stdlib parser for Valve binary shortcuts.vdf."""
    if len(data) > MAX_VDF_BYTES:
        raise ValueError("shortcuts.vdf exceeds size limit")
    pos = [0]
    n = len(data)

    def read_cstr():
        end = data.find(b"\x00", pos[0])
        if end < 0 or end - pos[0] > 65536:
            raise ValueError("unterminated string in shortcuts.vdf")
        s = data[pos[0]:end].decode("utf-8", errors="replace")
        pos[0] = end + 1
        return s

    def read_map(depth):
        if depth > MAX_VDF_DEPTH:
            raise ValueError("shortcuts.vdf nesting too deep")
        out = {}
        count = 0
        while pos[0] < n:
            t = data[pos[0]]
            pos[0] += 1
            if t == 0x08:
                return out
            count += 1
            if count > MAX_VDF_ENTRIES:
                raise ValueError("shortcuts.vdf has too many entries")
            key = read_cstr()
            if t == 0x00:
                val = read_map(depth + 1)
            elif t == 0x01:
                val = read_cstr()
            elif t == 0x02:
                if pos[0] + 4 > n:
                    raise ValueError("truncated int32 in shortcuts.vdf")
                val = struct.unpack_from("<I", data, pos[0])[0]
                pos[0] += 4
            elif t == 0x03:
                if pos[0] + 4 > n:
                    raise ValueError("truncated float32 in shortcuts.vdf")
                val = struct.unpack_from("<f", data, pos[0])[0]
                pos[0] += 4
            elif t in (0x07, 0x0A):
                if pos[0] + 8 > n:
                    raise ValueError("truncated int64 in shortcuts.vdf")
                val = struct.unpack_from("<Q", data, pos[0])[0]
                pos[0] += 8
            else:
                raise ValueError(f"unsupported VDF type 0x{t:02x}")
            out[key] = val
        return out

    return read_map(0)


def _normalize_vdf_shortcut(entry):
    if not isinstance(entry, dict):
        return None
    low = {str(k).lower(): v for k, v in entry.items()}
    name = low.get("appname") if isinstance(low.get("appname"), str) else ""
    exe = low.get("exe") if isinstance(low.get("exe"), str) else ""
    start_dir = low.get("startdir") if isinstance(low.get("startdir"), str) else ""
    launch_options = low.get("launchoptions") if isinstance(low.get("launchoptions"), str) else ""
    devkit_gameid = low.get("devkitgameid") if isinstance(low.get("devkitgameid"), str) else ""
    raw_appid = low.get("appid")
    appid = None
    if isinstance(raw_appid, int) and not isinstance(raw_appid, bool):
        appid = raw_appid & 0xFFFFFFFF
    elif name and exe:
        appid = (zlib.crc32((exe + name).encode("utf-8")) | 0x80000000) & 0xFFFFFFFF
    openvr = bool(low.get("openvr"))
    tags = []
    if isinstance(low.get("tags"), dict):
        tags = [str(v) for v in low["tags"].values() if isinstance(v, str)]
    return {
        "appid": appid,
        "name": name,
        "exe": exe,
        "start_dir": start_dir,
        "launch_options": launch_options,
        "devkit_gameid": devkit_gameid,
        "vr": openvr,
        "tags": tags[:16],
        "source": "vdf",
    }


def _read_vdf_accounts():
    accounts = []
    by_account = {}
    errors = {}
    if not os.path.isdir(USERDATA) or os.path.islink(USERDATA):
        return accounts, by_account, errors
    try:
        entries = sorted(os.listdir(USERDATA))
    except OSError:
        return accounts, by_account, errors
    for acct in entries:
        if not ACCT_RE.fullmatch(acct):
            continue
        acct_dir = os.path.join(USERDATA, acct)
        if os.path.islink(acct_dir) or not os.path.isdir(acct_dir) or not _inside_home(acct_dir):
            continue
        accounts.append(acct)
        vdf_path = os.path.join(acct_dir, "config", "shortcuts.vdf")
        if os.path.islink(vdf_path) or not os.path.isfile(vdf_path):
            continue
        if not _inside_home(vdf_path):
            errors[acct] = "shortcuts.vdf resolves outside home directory"
            continue
        try:
            st = os.stat(vdf_path)
            if st.st_size > MAX_VDF_BYTES:
                errors[acct] = "shortcuts.vdf exceeds 8 MiB safety limit"
                continue
            with open(vdf_path, "rb") as f:
                raw = f.read(MAX_VDF_BYTES + 1)
            parsed = _parse_vdf(raw)
            shortcuts_map = None
            for k, v in parsed.items():
                if str(k).lower() == "shortcuts" and isinstance(v, dict):
                    shortcuts_map = v
                    break
            items = []
            if isinstance(shortcuts_map, dict):
                for _, entry in sorted(shortcuts_map.items(), key=lambda kv: str(kv[0])):
                    norm = _normalize_vdf_shortcut(entry)
                    if norm is not None:
                        items.append(norm)
            by_account[acct] = items
        except (OSError, ValueError) as exc:
            errors[acct] = str(exc)
    return accounts, by_account, errors


def _cef_probe():
    """Read active Steam account, non-Steam shortcuts, and running appids via CEF (read-only)."""
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open("http://127.0.0.1:8080/json", timeout=2.5) as resp:
            targets = json.load(resp)
    except Exception:
        return {"running": False}
    ws_url = None
    if isinstance(targets, list):
        for t in targets:
            if isinstance(t, dict) and t.get("title") == "SharedJSContext":
                u = t.get("webSocketDebuggerUrl")
                if isinstance(u, str) and u.startswith("ws://"):
                    ws_url = u
                    break
    if not ws_url:
        return {"running": False}
    try:
        host_port, path = ws_url[len("ws://"):].split("/", 1)
        host, port = host_port.split(":", 1)
        sock = socket.create_connection((host, int(port)), timeout=4)
        try:
            key = base64.b64encode(os.urandom(16)).decode("ascii")
            sock.sendall((
                f"GET /{path} HTTP/1.1\r\nHost: {host_port}\r\nUpgrade: websocket\r\n"
                f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
            ).encode("ascii"))
            buf = b""
            while b"\r\n\r\n" not in buf:
                chunk = sock.recv(4096)
                if not chunk:
                    raise EOFError
                buf += chunk
                if len(buf) > 65536:
                    raise ValueError
            if b" 101 " not in buf.split(b"\r\n", 1)[0]:
                return {"running": False}
            rest = [buf.split(b"\r\n\r\n", 1)[1]]

            def take(num):
                while len(rest[0]) < num:
                    chunk = sock.recv(65536)
                    if not chunk:
                        raise EOFError
                    rest[0] += chunk
                out, rest[0] = rest[0][:num], rest[0][num:]
                return out

            def send_frame(opcode, payload):
                mask = os.urandom(4)
                ln = len(payload)
                head = bytes([0x80 | opcode]) + (
                    bytes([0x80 | ln]) if ln < 126 else
                    bytes([0x80 | 126]) + struct.pack(">H", ln) if ln < 65536 else
                    bytes([0x80 | 127]) + struct.pack(">Q", ln)
                )
                sock.sendall(head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))

            js = r"""(async () => {
              const rawSid = (typeof App !== "undefined" && App?.m_strSteamID)
                || (typeof g_steamID === "string" && g_steamID)
                || (typeof loginStore !== "undefined" && loginStore?.accountID != null ? String(loginStore.accountID) : "")
                || "";
              const running = Array.isArray(globalThis.SteamUIStore?.RunningApps)
                ? globalThis.SteamUIStore.RunningApps.map(a => a.appid).filter(Number.isInteger)
                : [];
              const apps = Array.isArray(globalThis.appStore?.allApps)
                ? globalThis.appStore.allApps.filter(a => a.app_type === 1073741824)
                : [];
              const shortcuts = await Promise.all(apps.map(async a => {
                let d = typeof appDetailsStore !== "undefined" && appDetailsStore.GetAppDetails(a.appid);
                if (!d && typeof SteamClient !== "undefined" && typeof SteamClient.Apps?.RegisterForAppDetails === "function") {
                  d = await new Promise(ok => {
                    let reg;
                    const timer = setTimeout(() => { if (reg) reg.unregister(); ok(null); }, 1500);
                    reg = SteamClient.Apps.RegisterForAppDetails(a.appid, x => {
                      clearTimeout(timer); setTimeout(() => reg && reg.unregister()); ok(x);
                    });
                  });
                }
                return {
                  appid: a.appid,
                  name: a.display_name || "",
                  devkit_gameid: a.devkit_gameid || "",
                  vr: !!(a.vr_supported || a.vr_only),
                  exe: d ? (d.strShortcutExe || "") : "",
                  start_dir: d ? (d.strShortcutStartDir || "") : "",
                  launch_options: d ? (d.strLaunchOptions || "") : "",
                  source: "cef"
                };
              }));
              return { steam_id: rawSid, running_appids: running, shortcuts };
            })()"""
            send_frame(0x1, json.dumps({
                "id": 1, "method": "Runtime.evaluate",
                "params": {"expression": js, "awaitPromise": True, "returnByValue": True},
            }).encode("utf-8"))
            while True:
                msg = b""
                while True:
                    b0, b1 = take(2)
                    opcode = b0 & 0x0F
                    masked = bool(b1 & 0x80)
                    ln = b1 & 0x7F
                    if ln == 126:
                        ln = struct.unpack(">H", take(2))[0]
                    elif ln == 127:
                        ln = struct.unpack(">Q", take(8))[0]
                    mask = take(4) if masked else None
                    pl = take(ln)
                    if mask is not None:
                        pl = bytes(b ^ mask[i % 4] for i, b in enumerate(pl))
                    if opcode == 0x8:
                        raise EOFError
                    if opcode == 0x9:
                        send_frame(0xA, pl)
                        continue
                    if opcode == 0xA:
                        continue
                    msg += pl
                    if b0 & 0x80:
                        break
                parsed = json.loads(msg.decode("utf-8", errors="replace"))
                if isinstance(parsed, dict) and parsed.get("id") == 1:
                    val = parsed.get("result", {}).get("result", {}).get("value")
                    if isinstance(val, dict):
                        acct = None
                        raw_sid = str(val.get("steam_id") or "").strip()
                        if raw_sid.isascii() and raw_sid.isdigit():
                            sid_int = int(raw_sid)
                            if sid_int >= 76561197960265728:
                                acct_int = sid_int - 76561197960265728
                                if acct_int > 0:
                                    acct = str(acct_int)
                            elif sid_int > 0:
                                acct = str(sid_int)
                        return {
                            "running": True,
                            "active_account": acct,
                            "running_appids": val.get("running_appids") or [],
                            "shortcuts": val.get("shortcuts") or [],
                        }
                    return {"running": True, "active_account": None, "running_appids": [], "shortcuts": []}
        finally:
            try:
                sock.close()
            except OSError:
                pass
    except Exception:
        return {"running": False}


def _list_apk_entries(folder):
    """Return sorted paths of all .apk files/symlinks directly inside folder (no filename short-circuit)."""
    if not folder or not os.path.isdir(folder) or os.path.islink(folder) or not _inside_home(folder):
        return []
    try:
        names = sorted(os.listdir(folder))
    except OSError:
        return []
    out = []
    for fn in names:
        if not fn.lower().endswith(".apk"):
            continue
        p = os.path.join(folder, fn)
        if os.path.islink(p) or os.path.isfile(p):
            out.append(p)
    return out


def _apk_meta(apk_path):
    try:
        if os.path.islink(apk_path) or not os.path.isfile(apk_path) or not _inside_home(apk_path):
            return None
        info = sys.modules["frame_apk"].apk_info(apk_path)
        return {
            "package": info.get("package"),
            "label": info.get("label"),
            "version": info.get("version"),
            "vr": bool(info.get("vr")),
        }
    except Exception:
        return None


def _scan_android_dirs():
    managed = []
    unmanaged = []
    if not os.path.isdir(ANDROID_DIR) or os.path.islink(ANDROID_DIR):
        return managed, unmanaged
    try:
        names = sorted(os.listdir(ANDROID_DIR))
    except OSError:
        return managed, unmanaged
    for name in names:
        if name.startswith("."):
            continue
        full = os.path.join(ANDROID_DIR, name)
        is_link = os.path.islink(full)
        escapes = not _inside_home(full)
        if not os.path.isdir(full):
            continue
        meta_path = os.path.join(full, "meta.json")
        meta = None
        if not is_link and not escapes and os.path.isfile(meta_path) and not os.path.islink(meta_path):
            try:
                raw = json.loads(_read_text(meta_path, 65536) or "null")
                if (isinstance(raw, dict)
                        and isinstance(raw.get("package"), str)
                        and PKG_RE.fullmatch(raw["package"])
                        and raw["package"] == name):
                    inst = raw.get("instance")
                    if (type(inst) is int and inst > 0) or (isinstance(inst, str) and inst.isascii() and inst.isdigit() and int(inst) > 0):
                        meta = raw
            except ValueError:
                meta = None
        if meta is not None:
            sc = meta.get("shortcut")
            managed.append({
                "folder": name,
                "package": meta["package"],
                "label": str(meta.get("label") or meta["package"]),
                "instance": int(meta["instance"]),
                "shortcut": int(sc) if isinstance(sc, int) and sc > 0 else None,
                "path": full,
            })
            continue
        apk_candidates = _list_apk_entries(full) if (not is_link and not escapes) else []
        apk_info = _apk_meta(apk_candidates[0]) if len(apk_candidates) == 1 else None
        inst_text = (_read_text(os.path.join(full, "instance.id"), 64) or "").strip() if not escapes else ""
        inst = int(inst_text) if inst_text.isascii() and inst_text.isdigit() and int(inst_text) > 0 else None
        unmanaged.append({
            "folder": name,
            "path": full,
            "display_path": _display_path(full),
            "is_symlink": is_link,
            "escapes_home": escapes,
            "apk_count": len(apk_candidates),
            "apk": apk_info,
            "instance": inst,
            "has_launch_sh": (not escapes) and os.path.isfile(os.path.join(full, "launch.sh")),
            "has_flatscreen_marker": (not escapes) and os.path.exists(os.path.join(full, "lepton-show-flatscreen")),
            "has_invalid_meta": (not escapes) and os.path.exists(meta_path),
        })
    return managed, unmanaged


def _scan_lepton_compat():
    found = []
    if not os.path.isdir(COMPATDATA) or os.path.islink(COMPATDATA):
        return found
    try:
        entries = sorted(os.listdir(COMPATDATA))
    except OSError:
        return found
    for cid in entries[:120]:
        if not (cid.isascii() and cid.isdigit()):
            continue
        cdir = os.path.join(COMPATDATA, cid)
        if os.path.islink(cdir) or not os.path.isdir(cdir) or not _inside_home(cdir):
            continue
        for rel in ("internal/data/app", "data/app", "var/lib/waydroid/data/app", "android/data/app"):
            app_root = os.path.join(cdir, rel)
            if os.path.islink(app_root) or not os.path.isdir(app_root) or not _inside_home(app_root):
                continue
            try:
                level1 = sorted(os.listdir(app_root))
            except OSError:
                continue
            for item in level1[:100]:
                p1 = os.path.join(app_root, item)
                if os.path.islink(p1) or not os.path.isdir(p1):
                    continue
                pkg_dirs = []
                if item.startswith("~~"):
                    try:
                        for sub in sorted(os.listdir(p1))[:40]:
                            p2 = os.path.join(p1, sub)
                            if not os.path.islink(p2) and os.path.isdir(p2):
                                pkg_dirs.append((sub, p2))
                    except OSError:
                        pass
                else:
                    pkg_dirs.append((item, p1))
                for dirname, dpath in pkg_dirs:
                    apks = _list_apk_entries(dpath)
                    if not apks:
                        continue
                    pkg_guess = dirname.split("-", 1)[0]
                    infos = []
                    bad_apk = False
                    for apk_p in apks:
                        meta = _apk_meta(apk_p)
                        mpkg = (meta or {}).get("package")
                        if not mpkg or not PKG_RE.fullmatch(mpkg):
                            bad_apk = True
                            break
                        infos.append((apk_p, meta, mpkg))
                    if bad_apk:
                        continue
                    pkgs = {mpkg for _, _, mpkg in infos}
                    if len(pkgs) != 1:
                        continue
                    pkg = next(iter(pkgs))
                    if PKG_RE.fullmatch(pkg_guess) and pkg != pkg_guess:
                        continue
                    info = next((m for p, m, _ in infos if os.path.basename(p) == "base.apk"), infos[0][1])
                    found.append({
                        "compat_id": cid,
                        "package": pkg,
                        "label": (info or {}).get("label") or pkg,
                        "version": (info or {}).get("version") or "",
                        "vr": (info or {}).get("vr"),
                        "display_path": _display_path(dpath),
                        "lepton_dev": cid == "3056000",
                    })
    return found


def _check_devkit_target(game_dir, raw_target):
    if not isinstance(raw_target, str) or not raw_target.strip():
        return {
            "token": "",
            "exists": False,
            "resolved": "",
            "display_resolved": "",
            "is_symlink": False,
            "escapes_home": False,
        }
    if any(ord(c) < 32 or ord(c) == 127 for c in raw_target):
        return {
            "token": "",
            "exists": False,
            "resolved": "",
            "display_resolved": "",
            "is_symlink": False,
            "escapes_home": False,
        }
    s = raw_target.strip()

    def to_candidate(tok):
        expanded = os.path.expanduser(tok)
        return expanded if os.path.isabs(expanded) else os.path.join(game_dir, expanded)

    token = ""
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"' and '"' not in s[1:-1]:
        inner = s[1:-1]
        for opt in (inner, inner.replace("\\", "/")):
            if opt:
                try:
                    if os.path.isfile(to_candidate(opt)):
                        token = opt
                        break
                except (OSError, ValueError):
                    pass
        if not token:
            token = inner.replace("\\", "/") if "\\" in inner and "/" not in inner else inner
    else:
        for opt in (s, s.replace("\\", "/")):
            if opt:
                try:
                    if os.path.isfile(to_candidate(opt)):
                        token = opt
                        break
                except (OSError, ValueError):
                    pass
        if not token:
            if not any(ch.isspace() for ch in s) and '"' not in s and "'" not in s:
                token = s.replace("\\", "/") if "\\" in s and "/" not in s else s
            else:
                try:
                    tokens = shlex.split(s)
                except ValueError:
                    tokens = s.split()
                for idx, tok in enumerate(tokens):
                    if idx + 1 < len(tokens) and "=" in tok and not tok.startswith(("/", ".", "~")):
                        continue
                    token = tok
                    break
    if token and "\\" in token and "/" not in token:
        try:
            if not os.path.isfile(to_candidate(token)) and os.path.isfile(to_candidate(token.replace("\\", "/"))):
                token = token.replace("\\", "/")
        except (OSError, ValueError):
            pass
    if not token:
        return {
            "token": "",
            "exists": False,
            "resolved": "",
            "display_resolved": "",
            "is_symlink": False,
            "escapes_home": False,
        }
    candidate = to_candidate(token)
    try:
        is_link = os.path.islink(candidate)
        exists = os.path.isfile(candidate)
    except (OSError, ValueError):
        return {
            "token": token,
            "exists": False,
            "resolved": "",
            "display_resolved": "",
            "is_symlink": False,
            "escapes_home": False,
        }
    resolved = ""
    escapes = False
    if exists:
        try:
            resolved = os.path.realpath(candidate)
            escapes = (
                not _inside_home(candidate)
                and not resolved.startswith(("/usr/", "/bin/", "/opt/", "/app/"))
            )
        except OSError:
            resolved = candidate
    return {
        "token": token,
        "exists": exists,
        "resolved": resolved,
        "display_resolved": _display_path(resolved) if resolved else _display_path(candidate),
        "is_symlink": is_link,
        "escapes_home": escapes,
    }


def _scan_devkit():
    out = []
    if not os.path.isdir(DEVKIT_DIR) or os.path.islink(DEVKIT_DIR):
        return out
    try:
        entries = sorted(os.listdir(DEVKIT_DIR))
    except OSError:
        return out
    for d in entries:
        if d.startswith("."):
            continue
        full = os.path.join(DEVKIT_DIR, d)
        if not os.path.isdir(full):
            continue
        reserved = d.lower() in RESERVED_DEVKIT
        valid_id = bool(DEVKIT_ID_RE.fullmatch(d))
        is_link = os.path.islink(full)
        escapes = not _inside_home(full)
        meta = settings = argv = None
        if valid_id and not reserved and not escapes:
            for key, suffix in (("meta", "-framecontrol.json"), ("settings", "-settings.json"), ("argv", "-argv.json")):
                raw = _read_text(os.path.join(DEVKIT_DIR, d + suffix), 65536)
                if raw:
                    try:
                        val = json.loads(raw)
                        if key == "meta":
                            meta = val if isinstance(val, dict) else None
                        elif key == "settings":
                            settings = val if isinstance(val, dict) else None
                        else:
                            argv = val if isinstance(val, list) else None
                    except ValueError:
                        pass
        target_str = ""
        if isinstance(meta, dict) and isinstance(meta.get("target"), str):
            target_str = meta["target"]
        elif isinstance(argv, list) and argv and isinstance(argv[0], str):
            target_str = argv[0]
        target_check = _check_devkit_target(full, target_str) if (valid_id and not reserved and not escapes) else None
        out.append({
            "id": d,
            "path": full,
            "display_path": _display_path(full),
            "reserved": reserved,
            "valid_id": valid_id,
            "is_symlink": is_link,
            "escapes_home": escapes,
            "frame_control": bool(meta),
            "shortcut": meta.get("shortcut") if isinstance(meta, dict) else None,
            "name": str((meta or {}).get("name") or d),
            "registered": isinstance(settings, dict),
            "runtime": str((settings or {}).get("compat_tool") or ""),
            "target": target_str,
            "target_exists": bool(target_check["exists"]) if target_check else False,
            "target_escapes_home": bool(target_check["escapes_home"]) if target_check else False,
            "target_resolved": target_check["resolved"] if target_check else "",
            "target_display": target_check["display_resolved"] if target_check else "",
        })
    return out


def _scan_flatpaks():
    out = []
    for line in _run_ro(["flatpak", "list", "--app", "--columns=application,name,version,installation"], timeout=4).splitlines():
        parts = line.split("\t")
        if len(parts) == 4:
            out.append({"id": parts[0], "name": parts[1], "version": parts[2], "installation": parts[3]})
    return out


def _parse_exec_token(raw_exec, start_dir=""):
    if not isinstance(raw_exec, str) or not raw_exec.strip():
        return ""

    def _candidate_exists(tok):
        if not tok or ("/" not in tok and not tok.startswith("~")):
            return False
        exp = os.path.expanduser(tok)
        cand = exp if os.path.isabs(exp) else os.path.join(os.path.expanduser(start_dir) if start_dir else HOME, exp)
        try:
            return os.path.isfile(cand)
        except (OSError, ValueError):
            return False

    if _candidate_exists(raw_exec):
        return raw_exec
    s = raw_exec.strip()
    if len(s) >= 2 and s[0] in ('"', "'") and s[-1] == s[0] and s[0] not in s[1:-1]:
        inner = s[1:-1]
        if _candidate_exists(inner):
            return inner
    if _candidate_exists(s):
        return s
    try:
        tokens = shlex.split(s)
    except ValueError:
        tokens = s.split()
    for tok in tokens:
        if "=" in tok and not tok.startswith(("/", ".", "~")):
            continue
        return tok
    return ""


def _unquote_steam_field(raw_val):
    if not isinstance(raw_val, str) or not raw_val.strip():
        return ""
    trimmed = raw_val.strip()
    if len(trimmed) >= 2 and trimmed[0] in ('"', "'") and trimmed[-1] == trimmed[0] and trimmed[0] not in trimmed[1:-1]:
        return trimmed[1:-1]
    return raw_val


def _normalize_shortcut_exe(raw_exe):
    return _unquote_steam_field(raw_exe)


def _normalize_shortcut_start_dir(raw_start_dir):
    s = _unquote_steam_field(raw_start_dir)
    return posixpath.normpath(s) if s else ""


def _shortcut_check_key(exe, start_dir=""):
    return f"{_normalize_shortcut_exe(exe)}\x00{_normalize_shortcut_start_dir(start_dir)}"


def _inspect_apk_dir(folder):
    if not folder or not os.path.isdir(folder) or os.path.islink(folder) or not _inside_home(folder):
        return None, 0, None, False, []
    apks = _list_apk_entries(folder)
    apk_count = len(apks)
    apk_info = _apk_meta(apks[0]) if apk_count == 1 else None
    inst_text = (_read_text(os.path.join(folder, "instance.id"), 64) or "").strip()
    inst = int(inst_text) if inst_text.isascii() and inst_text.isdigit() and int(inst_text) > 0 else None
    flat_marker = os.path.exists(os.path.join(folder, "lepton-show-flatscreen"))
    return apk_info, apk_count, inst, flat_marker, apks


def _resolve_exec_check(raw_exe, start_dir=""):
    token = _parse_exec_token(raw_exe, start_dir)
    if not token:
        return {
            "token": "",
            "exists": False,
            "resolved": "",
            "resolved_start_dir": "",
            "escapes_home": False,
            "script_hint": None,
        }
    expanded = os.path.expanduser(token)
    expanded_start_dir = os.path.expanduser(start_dir) if start_dir else ""
    if "/" not in expanded:
        found = shutil.which(expanded)
        found_file = bool(found and os.path.isfile(found))
        real_found = ""
        if found_file:
            try:
                real_found = os.path.realpath(found)
            except OSError:
                real_found = found
        return {
            "token": expanded,
            "exists": found_file,
            "resolved": real_found,
            "resolved_start_dir": "",
            "display_resolved": _display_path(real_found) if real_found else "",
            "escapes_home": False,
            "script_hint": None,
        }
    candidate = expanded if os.path.isabs(expanded) else os.path.join(expanded_start_dir or HOME, expanded)
    exists = os.path.isfile(candidate)
    resolved = ""
    resolved_start_dir = ""
    if expanded_start_dir and os.path.isdir(expanded_start_dir):
        try:
            resolved_start_dir = os.path.realpath(expanded_start_dir)
        except OSError:
            resolved_start_dir = ""
    is_link = os.path.islink(candidate)
    escapes = False
    if exists or os.path.exists(candidate):
        try:
            real = os.path.realpath(candidate)
            if exists:
                resolved = real
            escapes = (
                (is_link or _declared_in_home(candidate))
                and not _inside_home(candidate)
                and not real.startswith(("/usr/", "/bin/", "/opt/", "/app/"))
            )
        except OSError:
            if exists:
                resolved = candidate
    hint = None
    if exists and os.path.isfile(candidate) and _inside_home(candidate) and not escapes:
        try:
            st = os.stat(candidate)
            if 0 < st.st_size <= MAX_SCRIPT_BYTES:
                with open(candidate, "rb") as f:
                    head = f.read(MAX_SCRIPT_BYTES)
                if not head.startswith((b"\x7fELF", b"MZ", b"PK\x03\x04")):
                    text = head.decode("utf-8", errors="replace")
                    if re.search(r"(?:lepton|lepton-steamlaunch|\.apk\b|applications/android/|steam_compat_install_path)", text, re.I):
                        parent = os.path.dirname(resolved or candidate)
                        apk_info, apk_count, inst, flat_marker, apks = _inspect_apk_dir(parent)
                        if expanded_start_dir and os.path.isdir(expanded_start_dir) and _inside_home(expanded_start_dir):
                            try:
                                real_parent = os.path.realpath(parent)
                                real_start = os.path.realpath(expanded_start_dir)
                            except OSError:
                                real_parent, real_start = parent, expanded_start_dir
                            if real_start != real_parent:
                                apk_info2, apk_count2, inst2, flat2, apks2 = _inspect_apk_dir(real_start)
                                combined = []
                                seen_apks = set()
                                for p in apks + apks2:
                                    try:
                                        key = os.path.realpath(p) if not os.path.islink(p) else p
                                    except OSError:
                                        key = p
                                    if key not in seen_apks:
                                        seen_apks.add(key)
                                        combined.append(p)
                                apk_count = len(combined)
                                if apk_count == 1:
                                    apk_info = apk_info if len(apks) == 1 else apk_info2
                                else:
                                    apk_info = None
                                if apk_count2 > 0 or len(apks) == 0:
                                    inst = inst or inst2
                                    flat_marker = flat_marker or flat2
                        hint = {
                            "lepton": True,
                            "parent": parent,
                            "display_parent": _display_path(parent),
                            "has_flatscreen_marker": flat_marker,
                            "instance": inst,
                            "apk_count": apk_count,
                            "apk": apk_info,
                        }
        except OSError:
            pass
    return {
        "token": token,
        "exists": exists,
        "resolved": resolved,
        "resolved_start_dir": resolved_start_dir,
        "display_resolved": _display_path(resolved) if resolved else _display_path(candidate),
        "is_symlink": is_link,
        "escapes_home": escapes,
        "script_hint": hint,
    }


def _scan_desktop_entries():
    out = []
    if not os.path.isdir(DESKTOP_DIR) or os.path.islink(DESKTOP_DIR):
        return out
    try:
        files = sorted(f for f in os.listdir(DESKTOP_DIR) if f.endswith(".desktop"))
    except OSError:
        return out
    for fn in files[:MAX_DESKTOP_FILES]:
        full = os.path.join(DESKTOP_DIR, fn)
        is_link = os.path.islink(full)
        if not os.path.isfile(full):
            continue
        if not _inside_home(full):
            out.append({"file": fn, "name": fn[:-8], "escapes_home": True, "is_symlink": is_link})
            continue
        raw = _read_text(full, MAX_DESKTOP_BYTES)
        if not raw:
            continue
        in_section = False
        fields = {}
        for line in raw.splitlines():
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            if s.startswith("["):
                in_section = (s == "[Desktop Entry]")
                continue
            if in_section and "=" in s:
                k, v = s.split("=", 1)
                fields.setdefault(k.strip(), v.strip())
        if fields.get("Type") != "Application":
            continue
        if fields.get("NoDisplay", "").lower() == "true" or fields.get("Hidden", "").lower() == "true":
            continue
        exec_line = fields.get("Exec", "")
        if "steam://" in exec_line:
            continue
        try_exec = fields.get("TryExec", "")
        check = _resolve_exec_check(try_exec or exec_line)
        fp_id = fields.get("X-Flatpak") or ""
        if not fp_id and os.path.basename(check["token"]) == "flatpak":
            m = re.search(r"(?:^|\s)run(?:\s+[^\n]*?)?\s+([A-Za-z_][\w-]*(?:\.[A-Za-z_][\w-]*){2,})(?:\s|$)", exec_line)
            if m:
                fp_id = m.group(1)
        out.append({
            "file": fn,
            "name": fields.get("Name") or fn[:-8],
            "comment": fields.get("Comment") or "",
            "flatpak_id": fp_id,
            "exec_token": check["token"],
            "exe_exists": check["exists"],
            "resolved_exe": check["resolved"],
            "display_path": _display_path(full),
            "escapes_home": check["escapes_home"],
            "is_symlink": is_link,
        })
    return out


def _inspect_shortcuts(cef, vdf_by_account):
    inspected = {}
    all_rows = list(cef.get("shortcuts") or [])
    for rows in vdf_by_account.values():
        all_rows.extend(rows)
    for row in all_rows:
        exe = row.get("exe") or ""
        sdir = _normalize_shortcut_start_dir(row.get("start_dir"))
        key = f"{_normalize_shortcut_exe(exe)}\x00{sdir}"
        if key not in inspected:
            inspected[key] = _resolve_exec_check(exe, sdir)
    return inspected


def main():
    cef = _cef_probe()
    accounts, vdf_by_account, vdf_errors = _read_vdf_accounts()
    managed_android, unmanaged_android = _scan_android_dirs()
    lepton_compat = _scan_lepton_compat()
    devkit = _scan_devkit()
    flatpaks = _scan_flatpaks()
    desktop_entries = _scan_desktop_entries()
    running_containers = _run_ro(["podman", "ps", "--format", "{{.Names}}"], timeout=3).split()
    shortcut_checks = _inspect_shortcuts(cef, vdf_by_account)
    print(json.dumps({
        "headset_id": _headset_id(),
        "home": HOME,
        "home_aliases": list(HOME_ALIASES),
        "cef": cef,
        "steam_accounts": accounts,
        "vdf_shortcuts": vdf_by_account,
        "vdf_errors": vdf_errors,
        "managed_android": managed_android,
        "unmanaged_android": unmanaged_android,
        "lepton_compat": lepton_compat,
        "devkit": devkit,
        "flatpaks": flatpaks,
        "desktop_entries": desktop_entries,
        "running_containers": running_containers,
        "shortcut_checks": shortcut_checks,
    }))


main()
'''


def _build_probe_script():
    return frame_android._apk_parser_script() + "\n" + REMOTE_PROBE_BODY


def probe_headset_id(timeout=10):
    """Cheap read-only lookup of the connected Frame's one-way headset ID (no full discovery)."""
    raw = frame_android.ssh("python3 -", input=REMOTE_HEADSET_ID_SCRIPT, timeout=timeout)
    lines = [line for line in raw.splitlines() if line.strip()]
    if not lines:
        raise FrameError("Could not identify the connected Frame: empty response")
    try:
        data = json.loads(lines[-1])
    except ValueError as exc:
        raise FrameError(f"Could not identify the connected Frame: {exc}") from None
    if not isinstance(data, dict):
        raise FrameError("Could not identify the connected Frame: unexpected response")
    return _valid_headset_id(data.get("headset_id"))


def probe_frame(timeout=45):
    """Run the read-only discovery probe on the connected Frame over SSH."""
    raw = frame_android.ssh("python3 -", input=_build_probe_script(), timeout=timeout)
    lines = [line for line in raw.splitlines() if line.strip()]
    if not lines:
        raise FrameError("Could not inspect existing apps on the Frame: empty response")
    try:
        data = json.loads(lines[-1])
    except ValueError as exc:
        raise FrameError(f"Could not inspect existing apps on the Frame: {exc}") from None
    if not isinstance(data, dict):
        raise FrameError("Could not inspect existing apps on the Frame: unexpected response")
    return data


# ---- Host-side classification, deduplication & reconciliation ---------------

def _determine_steam_account(probe):
    cef = probe.get("cef") if isinstance(probe.get("cef"), dict) else {}
    steam_running = bool(cef.get("running"))
    accounts = [a for a in (probe.get("steam_accounts") or []) if _valid_steam_account(a)]
    cef_acct = _valid_steam_account(cef.get("active_account"))
    if cef_acct:
        if cef_acct not in accounts:
            accounts = sorted([*accounts, cef_acct])
        return cef_acct, "active", accounts, steam_running
    if len(accounts) == 1:
        return accounts[0], "inferred_single", accounts, steam_running
    if len(accounts) > 1:
        return None, "ambiguous", accounts, steam_running
    return None, "none", accounts, steam_running


def _extract_flatpak_id_from_shortcut(exe, launch_options, check=None):
    check_dict = check if isinstance(check, dict) else {}
    tokens = []
    probe_token = check_dict.get("token")
    if isinstance(probe_token, str) and probe_token:
        tokens.append(probe_token)
    probe_resolved = check_dict.get("resolved")
    if isinstance(probe_resolved, str) and probe_resolved:
        tokens.append(probe_resolved)
    if not tokens:
        parsed = _parse_shortcut_exec_token(exe)
        if parsed:
            tokens.append(parsed)
    if not any(posixpath.basename(tok) == "flatpak" for tok in tokens):
        return None
    m = _FLATPAK_RUN_RE.search(str(launch_options or ""))
    if m and FLATPAK_ID_RE.fullmatch(m.group(1)):
        return m.group(1)
    return None


def _normalize_probe_path(path_val, home=None, home_aliases=()):
    if not isinstance(path_val, str) or not path_val or _has_control_chars(path_val):
        return ""
    p = path_val
    if home:
        norm_home = posixpath.normpath(home)
        if p == "~":
            return norm_home
        if p.startswith("~/"):
            return posixpath.normpath(posixpath.join(norm_home, p[2:]))
        norm_p = posixpath.normpath(p)
        for alias in home_aliases:
            if not isinstance(alias, str) or not alias:
                continue
            norm_alias = posixpath.normpath(alias)
            if norm_p == norm_alias:
                return norm_home
            alias_prefix = norm_alias if norm_alias.endswith("/") else norm_alias + "/"
            if norm_p.startswith(alias_prefix):
                return posixpath.normpath(posixpath.join(norm_home, norm_p[len(alias_prefix):]))
        return norm_p
    return posixpath.normpath(p)


def _shortcut_is_inside(path_val, folder_path, *, home=None, home_aliases=(), resolved_path=None):
    if not folder_path:
        return False
    norm_f = _normalize_probe_path(folder_path, home=home, home_aliases=home_aliases)
    if not norm_f:
        return False
    prefix = norm_f if norm_f.endswith("/") else norm_f + "/"
    # When resolved_path is available, it is the authoritative real target on disk;
    # never allow an un-resolved symlink path inside folder_path to authorize a target outside it.
    candidates = (resolved_path,) if (isinstance(resolved_path, str) and resolved_path) else (path_val,)
    for candidate in candidates:
        norm_p = _normalize_probe_path(candidate, home=home, home_aliases=home_aliases)
        if norm_p and norm_p.startswith(prefix):
            return True
    return False


def _unquote_steam_field(raw_val):
    if not isinstance(raw_val, str) or not raw_val.strip():
        return ""
    trimmed = raw_val.strip()
    if len(trimmed) >= 2 and trimmed[0] in ('"', "'") and trimmed[-1] == trimmed[0] and trimmed[0] not in trimmed[1:-1]:
        return trimmed[1:-1]
    return raw_val


def _normalize_shortcut_exe(raw_exe):
    return _unquote_steam_field(raw_exe)


def _normalize_shortcut_start_dir(raw_start_dir):
    s = _unquote_steam_field(raw_start_dir)
    return posixpath.normpath(s) if s else ""


def _parse_shortcut_exec_token(raw_exe):
    if not isinstance(raw_exe, str) or not raw_exe.strip():
        return ""
    s = raw_exe.strip()
    if len(s) >= 2 and s[0] in ('"', "'") and s[-1] == s[0] and s[0] not in s[1:-1]:
        return s[1:-1]
    if not any(ch.isspace() for ch in s) and '"' not in s and "'" not in s:
        return s
    try:
        tokens = shlex.split(s)
    except ValueError:
        tokens = s.split()
    for tok in tokens:
        if "=" in tok and not tok.startswith(("/", ".", "~")):
            continue
        return tok
    return ""


def _probe_target_value(check, *, home=None, home_aliases=()):
    """Canonical literal executable path from a verified shortcut probe check."""
    if not isinstance(check, dict):
        return ""
    resolved = check.get("resolved")
    if isinstance(resolved, str) and resolved:
        norm_r = _normalize_probe_path(resolved, home=home, home_aliases=home_aliases)
        if norm_r:
            if home:
                norm_home = posixpath.normpath(home)
                prefix = norm_home if norm_home.endswith("/") else norm_home + "/"
                if norm_r.startswith(prefix):
                    return _normalize_launcher_target("~/" + norm_r[len(prefix):]) or ""
            return _normalize_launcher_target(norm_r) or ""
    return ""


def _shortcut_resolved_exe_path(sc, check, *, home=None, home_aliases=()):
    """Resolve the shortcut's executable path without ever letting start_dir alone substitute for exe."""
    check_dict = check if isinstance(check, dict) else {}
    if isinstance(check_dict.get("resolved"), str) and check_dict["resolved"]:
        return _normalize_probe_path(check_dict["resolved"], home=home, home_aliases=home_aliases)
    if isinstance(check_dict.get("display_resolved"), str) and check_dict["display_resolved"]:
        return _normalize_probe_path(check_dict["display_resolved"], home=home, home_aliases=home_aliases)
    tok = (check_dict.get("token") if isinstance(check_dict.get("token"), str) else "") or _parse_shortcut_exec_token(sc.get("exe"))
    if not tok or ("/" not in tok and not tok.startswith("~")):
        return ""
    if tok.startswith("/") or tok == "~" or tok.startswith("~/"):
        return _normalize_probe_path(tok, home=home, home_aliases=home_aliases)
    base = (
        (check_dict.get("resolved_start_dir") if isinstance(check_dict.get("resolved_start_dir"), str) else "")
        or _normalize_shortcut_start_dir(sc.get("start_dir"))
        or (home or "")
    )
    if not base:
        return ""
    norm_base = _normalize_probe_path(base, home=home, home_aliases=home_aliases)
    return _normalize_probe_path(posixpath.join(norm_base, tok), home=home, home_aliases=home_aliases)


def _shortcut_check_key(exe, start_dir=""):
    return f"{_normalize_shortcut_exe(exe)}\x00{_normalize_shortcut_start_dir(start_dir)}"


def _shortcut_check_lookup(shortcut_checks, sc):
    if not isinstance(shortcut_checks, dict) or not shortcut_checks:
        return {}
    exe = sc.get("exe") or ""
    raw_start_dir = _normalize_shortcut_start_dir(sc.get("start_dir"))
    norm_key = _shortcut_check_key(exe, sc.get("start_dir"))
    if norm_key in shortcut_checks and isinstance(shortcut_checks[norm_key], dict):
        return shortcut_checks[norm_key]
    raw_key = f"{exe}\x00{raw_start_dir}"
    if raw_key in shortcut_checks and isinstance(shortcut_checks[raw_key], dict):
        return shortcut_checks[raw_key]
    matched = []
    for k, val in shortcut_checks.items():
        if not isinstance(k, str) or not isinstance(val, dict):
            continue
        k_exe, sep, k_sdir = k.partition("\x00")
        if sep and _shortcut_check_key(k_exe, k_sdir) == norm_key:
            matched.append(val)
    if len(matched) == 1:
        return matched[0]
    if len(matched) > 1:
        sigs = {(bool(v.get("exists")), bool(v.get("escapes_home")), v.get("resolved") or "") for v in matched}
        if len(sigs) == 1:
            return matched[0]
    return {}


def _devkit_target_validation(d, sc_check=None):
    """Validate that a launchable Devkit entry has an allowed, verified target executable.

    Returns (state, reason) where state is "ok", "unsupported", or "stale".
    """
    has_sc = sc_check is not None
    sc_dict = sc_check if isinstance(sc_check, dict) else {}
    if sc_dict.get("escapes_home") or d.get("target_escapes_home"):
        return "unsupported", "Devkit launcher or target resolves outside allowed locations; launch disabled."

    raw_target = d.get("target")
    has_devkit_target = isinstance(raw_target, str) and bool(raw_target.strip())
    devkit_target_exists = d.get("target_exists") is True
    devkit_target_missing = d.get("target_exists") is False

    if has_sc:
        if not sc_dict.get("exists", False):
            if "exists" in sc_dict:
                return "stale", "The Steam shortcut still exists, but its target launcher file is missing on the Frame."
            return "stale", "The Devkit Steam shortcut target could not be verified on the Frame."
        if has_devkit_target and not devkit_target_exists:
            if devkit_target_missing:
                return "stale", "The Devkit game folder exists, but its target executable is missing on the Frame."
            return "stale", "The Devkit game folder exists, but its target executable could not be verified on the Frame."
        return "ok", ""

    # No matched active Steam shortcut: must verify target via Devkit metadata (-argv.json).
    if has_devkit_target and devkit_target_exists:
        return "ok", ""
    if has_devkit_target and devkit_target_missing:
        return "stale", "The Devkit game folder exists, but its target executable is missing on the Frame."
    return "stale", "The Devkit game folder exists, but its target executable could not be verified on the Frame."


def _shortcut_in_dir(sc, check, folder_path, *, home=None, home_aliases=()):
    """True when the shortcut's resolved executable resides strictly inside folder_path.

    Working directory (Start In / start_dir) alone cannot establish executable identity.
    """
    if not folder_path:
        return False
    check_dict = check if isinstance(check, dict) else {}
    resolved_exe = _shortcut_resolved_exe_path(sc, check_dict, home=home, home_aliases=home_aliases)
    if not resolved_exe:
        return False
    return _shortcut_is_inside(
        resolved_exe,
        folder_path,
        home=home,
        home_aliases=home_aliases,
        resolved_path=check_dict.get("resolved"),
    )


def _shortcut_matches_devkit(sc, check, d, *, home=None, home_aliases=()):
    gid = d.get("id")
    if not isinstance(gid, str) or not gid:
        return False
    if sc.get("devkit_gameid") and sc["devkit_gameid"] == gid:
        return True
    return _shortcut_in_dir(sc, check, d.get("path"), home=home, home_aliases=home_aliases)


def _validate_unmanaged_android_folder(u, managed_android_pkgs, *, expected_package=None):
    """Validate an unmanaged ~/Applications/Android/<folder> entry.

    Returns (state, status_label, detail, pkg, apk) where state is
    'ok', 'unsupported', or 'ambiguous'. Shared by discovery and reconciliation.
    """
    folder = u.get("folder") or ""
    if u.get("is_symlink") or u.get("escapes_home"):
        return (
            "unsupported",
            "Unsupported launcher",
            "Symlinked Android app directory is not supported for import.",
            None,
            None,
        )
    apk = u.get("apk") if isinstance(u.get("apk"), dict) else None
    apk_pkg = (
        apk.get("package")
        if apk and isinstance(apk.get("package"), str) and frame_android.PKG_RE.fullmatch(apk["package"])
        else None
    )
    folder_is_pkg = bool(frame_android.PKG_RE.fullmatch(folder))
    apk_count = u.get("apk_count", 0)
    if apk_count > 1:
        return (
            "ambiguous",
            "Ambiguous Android app",
            f"Folder contains {apk_count} APK files; package identity is ambiguous.",
            None,
            apk,
        )
    if apk_count == 1 and apk_pkg is None:
        return (
            "ambiguous",
            "Ambiguous Android app",
            "APK in Android app folder could not be verified; launch disabled.",
            None,
            apk,
        )
    if apk_pkg and folder_is_pkg and apk_pkg != folder:
        return (
            "ambiguous",
            "Ambiguous Android app",
            f"APK package ({apk_pkg}) does not match folder name ({folder}).",
            None,
            apk,
        )
    pkg = apk_pkg or (folder if folder_is_pkg else None)
    if expected_package and apk_pkg and apk_pkg != expected_package:
        return (
            "ambiguous",
            "App identity changed",
            f"APK package ({apk_pkg}) does not match saved package ({expected_package}).",
            None,
            apk,
        )
    if expected_package and pkg and pkg != expected_package:
        return (
            "ambiguous",
            "App identity changed",
            f"Android package ({pkg}) does not match saved package ({expected_package}).",
            None,
            apk,
        )
    if pkg and pkg in managed_android_pkgs:
        return (
            "ambiguous",
            "Managed in Frame Control",
            f"Package {pkg} is already managed by Frame Control in another entry.",
            pkg,
            apk,
        )
    return ("ok", "", "", pkg, apk)


def _same_probe_target(saved_target, check, *, home=None, home_aliases=()):
    """Verify a saved shortcut target path still matches the live resolved path (fails closed if unverifiable)."""
    if not isinstance(saved_target, str) or not saved_target or _has_control_chars(saved_target):
        return False
    check_dict = check if isinstance(check, dict) else {}
    live_resolved = check_dict.get("resolved")
    if not isinstance(live_resolved, str) or not live_resolved or _has_control_chars(live_resolved):
        return False
    if saved_target.startswith("~") and not home:
        return False
    norm_saved = _normalize_probe_path(saved_target, home=home, home_aliases=home_aliases)
    norm_live = _normalize_probe_path(live_resolved, home=home, home_aliases=home_aliases)
    return bool(norm_saved and norm_live and norm_saved == norm_live)


def _saved_account_of(item):
    if not isinstance(item, dict):
        return None
    launcher = item.get("launcher") if isinstance(item.get("launcher"), dict) else {}
    return _valid_steam_account(item.get("steam_account")) or _valid_steam_account(launcher.get("steam_account"))


def _already_imported_match(cand, saved_items):
    """True when saved_items already contains this candidate (including legacy unscoped IDs for the same account)."""
    cand_id = cand.get("id")
    cand_kind = cand.get("kind")
    cand_acct = _saved_account_of(cand)
    for item in saved_items:
        if not isinstance(item, dict):
            continue
        if cand_id and item.get("id") == cand_id:
            return True
        if cand_kind == "flatpak" and cand_acct and cand.get("flatpak_id"):
            if (
                item.get("kind") == "flatpak"
                and item.get("flatpak_id") == cand["flatpak_id"]
                and _saved_account_of(item) == cand_acct
            ):
                return True
        elif cand_kind == "devkit" and cand_acct and cand.get("devkit_id"):
            if (
                item.get("kind") == "devkit"
                and item.get("devkit_id") == cand["devkit_id"]
                and _saved_account_of(item) == cand_acct
            ):
                return True
    return False


def _candidate_identity_matches(scanned_cand, live_cand):
    """True when a live candidate still represents the same app and launcher that was scanned."""
    if not isinstance(scanned_cand, dict) or not isinstance(live_cand, dict):
        return False
    for key in (
        "kind", "category", "package", "flatpak_id", "devkit_id",
        "compat_id", "desktop_file", "android_folder", "steam_account", "location",
    ):
        if scanned_cand.get(key) != live_cand.get(key):
            return False
    raw_scanned = scanned_cand.get("launcher")
    raw_live = live_cand.get("launcher")
    norm_scanned = _normalize_launcher(raw_scanned)
    norm_live = _normalize_launcher(raw_live)
    if isinstance(raw_scanned, dict) and raw_scanned.get("method", "none") != norm_scanned.get("method"):
        return False
    if isinstance(raw_live, dict) and raw_live.get("method", "none") != norm_live.get("method"):
        return False
    return norm_scanned == norm_live


def _collect_live_shortcuts(probe, active_account, account_state):
    """Build normalized per-account shortcut list + duplicate/invalid diagnostics.

    Returns (active_shortcuts, other_account_shortcuts, invalid_shortcuts, duplicate_appids).
    """
    cef = probe.get("cef") if isinstance(probe.get("cef"), dict) else {}
    vdf_map = probe.get("vdf_shortcuts") if isinstance(probe.get("vdf_shortcuts"), dict) else {}
    active_list = []
    other_list = []
    invalid_list = []
    duplicate_appids = set()

    # Track per-account appids seen in VDF / CEF.
    seen_active = {}

    def ingest(raw_rows, account_id, is_active, source_name):
        local_seen = set()
        for row in raw_rows:
            if not isinstance(row, dict):
                continue
            name = _clean_text(row.get("name"), 160)
            appid = _valid_shortcut_appid(row.get("appid"))
            exe = str(row.get("exe") or "")
            start_dir = str(row.get("start_dir") or "")
            launch_options = str(row.get("launch_options") or "")
            devkit_gameid = str(row.get("devkit_gameid") or "").strip()
            if _has_control_chars(name) or _has_control_chars(exe) or _has_control_chars(start_dir):
                invalid_list.append({
                    "name": name or "Unnamed shortcut",
                    "source_label": "Steam shortcut",
                    "category": "shortcut",
                    "status": "unsupported",
                    "reason": "Shortcut contains unsafe control characters.",
                    "location": "",
                })
                continue
            if not name or appid is None:
                invalid_list.append({
                    "name": name or f"Shortcut {row.get('appid') or '(missing ID)'}",
                    "source_label": "Steam shortcut",
                    "category": "shortcut",
                    "status": "unsupported",
                    "reason": "Shortcut is missing a valid Steam non-Steam app ID or display name.",
                    "location": "",
                })
                continue
            entry = {
                "appid": appid,
                "game_id": _shortcut_game_id(appid),
                "name": name,
                "exe": exe,
                "start_dir": start_dir,
                "launch_options": launch_options,
                "devkit_gameid": devkit_gameid,
                "vr": bool(row.get("vr")),
                "steam_account": account_id,
                "source": source_name,
            }
            if appid in local_seen:
                duplicate_appids.add((account_id, appid))
                continue
            local_seen.add(appid)
            if is_active:
                if appid in seen_active:
                    # Merge missing fields from VDF into CEF only when exe matches (after normalization) or is empty.
                    prev = seen_active[appid]
                    prev_exe_norm = _normalize_shortcut_exe(prev["exe"])
                    new_exe_norm = _normalize_shortcut_exe(exe)
                    same_or_missing_exe = (not prev_exe_norm) or (not new_exe_norm) or (prev_exe_norm == new_exe_norm)
                    if not prev["exe"] and exe:
                        prev["exe"] = exe
                    if same_or_missing_exe and not prev["start_dir"] and start_dir:
                        prev["start_dir"] = start_dir
                    if same_or_missing_exe and not prev["launch_options"] and launch_options:
                        prev["launch_options"] = launch_options
                    if same_or_missing_exe and not prev["devkit_gameid"] and devkit_gameid:
                        prev["devkit_gameid"] = devkit_gameid
                    prev["vr"] = prev["vr"] or entry["vr"]
                else:
                    seen_active[appid] = entry
                    active_list.append(entry)
            else:
                other_list.append(entry)

    if cef.get("running") and isinstance(cef.get("shortcuts"), list):
        if active_account and account_state != "ambiguous":
            ingest(cef["shortcuts"], active_account, True, "cef")
        else:
            ingest(cef["shortcuts"], None, False, "cef")

    for acct, rows in sorted(vdf_map.items()):
        if not isinstance(rows, list):
            continue
        is_active = bool(active_account and acct == active_account and account_state != "ambiguous")
        ingest(rows, acct, is_active, "vdf")

    return active_list, other_list, invalid_list, duplicate_appids


def analyze_probe(probe, saved_items=(), device_id=None):
    """Classify all discovered existing installs on a Frame into structured candidates."""
    headset_id = _valid_headset_id(probe.get("headset_id"))
    tkey = target_key_for(headset_id=headset_id, device_id=device_id)
    active_account, account_state, steam_accounts, steam_running = _determine_steam_account(probe)
    shortcut_checks = probe.get("shortcut_checks") if isinstance(probe.get("shortcut_checks"), dict) else {}

    warnings = []
    vdf_errors = probe.get("vdf_errors") if isinstance(probe.get("vdf_errors"), dict) else {}
    for acct, err in sorted(vdf_errors.items()):
        warnings.append(f"Could not read Steam shortcuts.vdf for account #{acct}: {err}")
    if account_state == "ambiguous":
        if steam_running:
            warnings.append(
                "Multiple Steam accounts exist on this Frame and Steam did not report the active account; "
                "sign in to Steam on the Frame to confirm the active account and import Steam shortcuts."
            )
        else:
            warnings.append(
                "Multiple Steam accounts exist on this Frame and Steam is not answering; "
                "start Steam on the Frame to confirm the active account and import Steam shortcuts."
            )

    managed_android = [m for m in (probe.get("managed_android") or []) if isinstance(m, dict)]
    unmanaged_android = [u for u in (probe.get("unmanaged_android") or []) if isinstance(u, dict)]
    lepton_compat = [c for c in (probe.get("lepton_compat") or []) if isinstance(c, dict)]
    devkit_list = [d for d in (probe.get("devkit") or []) if isinstance(d, dict)]
    flatpak_list = [f for f in (probe.get("flatpaks") or []) if isinstance(f, dict)]
    desktop_list = [d for d in (probe.get("desktop_entries") or []) if isinstance(d, dict)]

    managed_android_pkgs = {m.get("package") for m in managed_android if m.get("package")}
    managed_android_shortcuts = {m.get("shortcut") for m in managed_android if m.get("shortcut")}
    managed_android_paths = {m.get("path") for m in managed_android if m.get("path")}
    managed_devkit_ids = {d["id"] for d in devkit_list if d.get("frame_control") and d.get("id")}
    managed_devkit_shortcuts = {d.get("shortcut") for d in devkit_list if d.get("frame_control") and d.get("shortcut")}
    devkit_by_id = {d["id"]: d for d in devkit_list if isinstance(d.get("id"), str)}
    flatpak_by_id = {f["id"]: f for f in flatpak_list if isinstance(f.get("id"), str) and FLATPAK_ID_RE.fullmatch(f["id"])}

    active_shortcuts, other_shortcuts, invalid_shortcuts, dup_appids = _collect_live_shortcuts(
        probe, active_account, account_state
    )

    candidates = []
    already_managed = []
    skipped = list(invalid_shortcuts)

    # Track which unmanaged Android folders, packages, Devkit IDs, Flatpaks, and resolved exes
    # were already claimed by a higher-confidence Steam shortcut so we never duplicate.
    matched_unmanaged_folders = {}  # folder -> [shortcut, ...]
    matched_devkit_shortcuts = {}   # devkit_id -> [shortcut, ...]
    matched_flatpak_shortcuts = {}  # flatpak_id -> [shortcut, ...]
    claimed_android_pkgs = set(managed_android_pkgs)
    claimed_resolved_exes = set()

    # Pre-match shortcuts to unmanaged Android folders, Devkit games, and Flatpaks
    # so we can detect multi-shortcut ambiguity cleanly.
    unmanaged_by_folder = {u["folder"]: u for u in unmanaged_android if isinstance(u.get("folder"), str)}

    probe_home = probe.get("home") if isinstance(probe.get("home"), str) and probe.get("home") else None
    home_aliases = tuple(a for a in (probe.get("home_aliases") or []) if isinstance(a, str) and a)

    def get_check(sc):
        return _shortcut_check_lookup(shortcut_checks, sc)

    def shortcut_in_dir(sc, check, folder_path):
        return _shortcut_in_dir(sc, check, folder_path, home=probe_home, home_aliases=home_aliases)

    # First pass: detect FC-managed shortcuts and group external shortcuts by target
    remaining_active_shortcuts = []
    for sc in active_shortcuts:
        check = get_check(sc)
        if (sc["steam_account"], sc["appid"]) in dup_appids:
            skipped.append({
                "name": sc["name"],
                "source_label": "Steam shortcut",
                "category": "shortcut",
                "status": "ambiguous",
                "reason": f"Duplicate Steam shortcut ID ({sc['appid']}) found in shortcuts.vdf.",
                "location": check.get("display_resolved") or "",
            })
            continue
        if check.get("escapes_home"):
            skipped.append({
                "name": sc["name"],
                "source_label": "Steam shortcut",
                "category": "shortcut",
                "status": "unsupported",
                "reason": "Shortcut launcher is a symlink pointing outside allowed locations.",
                "location": check.get("display_resolved") or "",
            })
            continue

        # Already managed by Frame Control (Android)?
        fc_android = next(
            (m for m in managed_android
             if sc["appid"] == m.get("shortcut")
             or shortcut_in_dir(sc, check, m.get("path"))),
            None,
        )
        if fc_android:
            already_managed.append({
                "name": fc_android.get("label") or sc["name"],
                "source_label": "Frame Control Android",
                "category": "android",
                "status": "already_managed",
                "reason": "Already managed in Apps → Installed.",
            })
            continue

        # Already managed by Frame Control (Devkit)?
        fc_devkit = None
        if sc["devkit_gameid"] and sc["devkit_gameid"] in managed_devkit_ids:
            fc_devkit = devkit_by_id.get(sc["devkit_gameid"])
        elif sc["appid"] in managed_devkit_shortcuts:
            fc_devkit = next((d for d in devkit_list if d.get("frame_control") and d.get("shortcut") == sc["appid"]), None)
        else:
            fc_devkit = next(
                (d for d in devkit_list
                 if d.get("frame_control")
                 and shortcut_in_dir(sc, check, d.get("path"))),
                None,
            )
        if fc_devkit:
            already_managed.append({
                "name": fc_devkit.get("name") or sc["name"],
                "source_label": "Frame Control Sideloaded",
                "category": "devkit",
                "status": "already_managed",
                "reason": "Already managed in Games → Sideloaded.",
            })
            continue

        # External Devkit game?
        ext_devkit = None
        if sc["devkit_gameid"] and sc["devkit_gameid"] in devkit_by_id:
            ext_devkit = devkit_by_id[sc["devkit_gameid"]]
        else:
            ext_devkit = next(
                (d for d in devkit_list
                 if not d.get("frame_control")
                 and shortcut_in_dir(sc, check, d.get("path"))),
                None,
            )
        if ext_devkit:
            matched_devkit_shortcuts.setdefault(ext_devkit["id"], []).append((sc, check))
            continue

        # Unmanaged ~/Applications/Android/<folder> shortcut?
        ext_android_dir = next(
            (u for u in unmanaged_android
             if shortcut_in_dir(sc, check, u.get("path"))),
            None,
        )
        if ext_android_dir:
            matched_unmanaged_folders.setdefault(ext_android_dir["folder"], []).append((sc, check))
            continue

        # Flatpak-backed Steam shortcut?
        fp_id = _extract_flatpak_id_from_shortcut(sc["exe"], sc["launch_options"], check=check)
        if fp_id:
            if fp_id in flatpak_by_id:
                matched_flatpak_shortcuts.setdefault(fp_id, []).append((sc, check))
            else:
                skipped.append({
                    "name": sc["name"],
                    "source_label": "Steam shortcut",
                    "category": "flatpak",
                    "status": "stale",
                    "reason": f"Steam shortcut invokes Flatpak {fp_id}, which is not installed on this Frame.",
                    "location": fp_id,
                })
            continue

        remaining_active_shortcuts.append((sc, check))

    # Add FC-managed apps that weren't matched by any shortcut (e.g. Steam offline)
    seen_managed_names = {(m["category"], m["name"]) for m in already_managed}
    for m in managed_android:
        key = ("android", m.get("label") or m.get("package"))
        if key not in seen_managed_names:
            seen_managed_names.add(key)
            already_managed.append({
                "name": key[1],
                "source_label": "Frame Control Android",
                "category": "android",
                "status": "already_managed",
                "reason": "Already managed in Apps → Installed.",
            })
    for d in devkit_list:
        if d.get("frame_control"):
            key = ("devkit", d.get("name") or d.get("id"))
            if key not in seen_managed_names:
                seen_managed_names.add(key)
                already_managed.append({
                    "name": key[1],
                    "source_label": "Frame Control Sideloaded",
                    "category": "devkit",
                    "status": "already_managed",
                    "reason": "Already managed in Games → Sideloaded.",
                })

    def add_candidate(cand):
        if _already_imported_match(cand, saved_items):
            skipped.append({
                "id": cand["id"],
                "name": cand["name"],
                "source_label": cand["source_label"],
                "category": cand["category"],
                "status": "already_imported",
                "reason": "Already imported into Frame Control.",
                "location": cand.get("location") or "",
            })
            return
        candidates.append(cand)

    # 1. Process unmatched active Steam shortcuts (external Android/Lepton shortcuts + general non-Steam shortcuts)
    for sc, check in remaining_active_shortcuts:
        resolved_exe = check.get("resolved") or ""
        if resolved_exe:
            claimed_resolved_exes.add(resolved_exe)
        resolved_target = _probe_target_value(check, home=probe_home, home_aliases=home_aliases)
        if not check.get("exists", False) or not resolved_target:
            skipped.append({
                "name": sc["name"],
                "source_label": "Steam shortcut",
                "category": "shortcut",
                "status": "stale",
                "reason": "Steam shortcut points to a launcher file that no longer exists on the Frame.",
                "location": check.get("display_resolved") or _clean_text(sc["exe"], 200),
            })
            continue
        script_hint = check.get("script_hint") if isinstance(check.get("script_hint"), dict) else None
        if script_hint and script_hint.get("apk_count", 0) > 1:
            skipped.append({
                "name": sc["name"],
                "source_label": "Android / Lepton shortcut",
                "category": "android",
                "status": "ambiguous",
                "reason": f"Launcher folder contains {script_hint['apk_count']} APK files; package identity is ambiguous.",
                "location": check.get("display_resolved") or "",
            })
            continue
        is_lepton = bool(
            (script_hint and script_hint.get("lepton"))
            or _LEPTON_HINT_RE.search(sc["exe"])
            or _LEPTON_HINT_RE.search(sc["launch_options"])
        )
        apk = script_hint.get("apk") if isinstance(script_hint, dict) and isinstance(script_hint.get("apk"), dict) else None
        pkg = apk.get("package") if apk and isinstance(apk.get("package"), str) and frame_android.PKG_RE.fullmatch(apk["package"]) else None
        if script_hint and script_hint.get("apk_count", 0) == 1 and not pkg:
            skipped.append({
                "name": sc["name"],
                "source_label": "Android / Lepton shortcut",
                "category": "android",
                "status": "ambiguous",
                "reason": "APK in launcher folder could not be verified; package identity is ambiguous.",
                "location": check.get("display_resolved") or "",
            })
            continue
        if pkg:
            claimed_android_pkgs.add(pkg)
        kind = "android_shortcut" if is_lepton else "shortcut"
        category = "android" if is_lepton else "shortcut"
        vr = sc["vr"]
        if is_lepton and script_hint:
            if script_hint.get("has_flatscreen_marker"):
                vr = False
            elif apk and apk.get("vr"):
                vr = True
        identity_key = f"{sc['steam_account'] or 'active'}:{sc['appid']}"
        add_candidate({
            "id": _import_id(kind, identity_key),
            "kind": kind,
            "category": category,
            "name": sc["name"],
            "source_label": "Android / Lepton shortcut" if is_lepton else "Steam non-Steam shortcut",
            "package": pkg,
            "flatpak_id": None,
            "devkit_id": None,
            "compat_id": str(script_hint["instance"]) if isinstance(script_hint, dict) and script_hint.get("instance") else None,
            "desktop_file": None,
            "android_folder": None,
            "version": _clean_text((apk or {}).get("version"), 64),
            "vr": vr,
            "launcher": {
                "method": "steam_shortcut",
                "appid": sc["appid"],
                "game_id": sc["game_id"],
                "target": resolved_target,
                **({"steam_account": sc["steam_account"]} if sc["steam_account"] else {}),
            },
            "launch_supported": True,
            "launch_note": "Safe open via existing Steam shortcut",
            "steam_account": sc["steam_account"],
            "location": check.get("display_resolved") or "",
            "recommended": True,
            "already_visible_in": None,
            "notes": ["Reference only — original Steam shortcut, launcher and saves stay untouched."],
            "status": "importable",
        })

    # 2. Process unmanaged ~/Applications/Android/<folder> entries (with or without Steam shortcuts)
    for u in unmanaged_android:
        folder = u.get("folder") or ""
        if not folder or _has_control_chars(folder):
            continue
        state, _, reason, pkg, apk = _validate_unmanaged_android_folder(u, managed_android_pkgs)
        if state != "ok":
            skipped.append({
                "name": (apk or {}).get("label") or folder,
                "source_label": "Android / Lepton folder",
                "category": "android",
                "status": state,
                "reason": reason,
                "location": u.get("display_path") or "",
            })
            continue
        linked = matched_unmanaged_folders.get(folder, [])
        if len(linked) > 1:
            skipped.append({
                "name": (apk or {}).get("label") or folder,
                "source_label": "Android / Lepton folder",
                "category": "android",
                "status": "ambiguous",
                "reason": f"Multiple Steam shortcuts ({len(linked)}) point to this Android folder.",
                "location": u.get("display_path") or "",
            })
            continue
        if pkg:
            claimed_android_pkgs.add(pkg)
        if linked:
            sc, check = linked[0]
            if check.get("resolved"):
                claimed_resolved_exes.add(check["resolved"])
            resolved_target = _probe_target_value(check, home=probe_home, home_aliases=home_aliases)
            if not check.get("exists", False) or not resolved_target:
                skipped.append({
                    "name": sc["name"],
                    "source_label": "Android / Lepton shortcut",
                    "category": "android",
                    "status": "stale",
                    "reason": "Steam shortcut points to a launcher file that no longer exists.",
                    "location": u.get("display_path") or "",
                })
                continue
            script_hint = check.get("script_hint") if isinstance(check.get("script_hint"), dict) else None
            if script_hint and script_hint.get("apk_count", 0) > 1:
                skipped.append({
                    "name": sc["name"] or (apk or {}).get("label") or folder,
                    "source_label": "Android / Lepton shortcut",
                    "category": "android",
                    "status": "ambiguous",
                    "reason": f"Launcher folder contains {script_hint['apk_count']} APK files; package identity is ambiguous.",
                    "location": u.get("display_path") or "",
                })
                continue
            vr = False if u.get("has_flatscreen_marker") else (True if (apk and apk.get("vr")) or sc["vr"] else False)
            identity_key = f"{sc['steam_account'] or 'active'}:{sc['appid']}"
            add_candidate({
                "id": _import_id("android_shortcut", identity_key),
                "kind": "android_shortcut",
                "category": "android",
                "name": sc["name"] or (apk or {}).get("label") or folder,
                "source_label": "Android / Lepton shortcut",
                "package": pkg,
                "flatpak_id": None,
                "devkit_id": None,
                "compat_id": str(u["instance"]) if u.get("instance") else None,
                "desktop_file": None,
                "android_folder": folder,
                "version": _clean_text((apk or {}).get("version"), 64),
                "vr": vr,
                "launcher": {
                    "method": "steam_shortcut",
                    "appid": sc["appid"],
                    "game_id": sc["game_id"],
                    "target": resolved_target,
                    **({"steam_account": sc["steam_account"]} if sc["steam_account"] else {}),
                },
                "launch_supported": True,
                "launch_note": "Safe open via existing Steam shortcut",
                "steam_account": sc["steam_account"],
                "location": u.get("display_path") or "",
                "recommended": True,
                "already_visible_in": None,
                "notes": ["Reference only — existing launcher script, APK and Lepton data stay untouched."],
                "status": "importable",
            })
        elif apk or u.get("has_launch_sh"):
            vr = False if u.get("has_flatscreen_marker") else (bool(apk.get("vr")) if apk else None)
            add_candidate({
                "id": _import_id("android_unlinked", folder),
                "kind": "android_unlinked",
                "category": "android",
                "name": (apk or {}).get("label") or folder,
                "source_label": "Android / Lepton folder",
                "package": pkg,
                "flatpak_id": None,
                "devkit_id": None,
                "compat_id": str(u["instance"]) if u.get("instance") else None,
                "desktop_file": None,
                "android_folder": folder,
                "version": _clean_text((apk or {}).get("version"), 64),
                "vr": vr,
                "launcher": {"method": "none"},
                "launch_supported": False,
                "launch_note": "Reference only — no Steam shortcut on this account",
                "steam_account": None,
                "location": u.get("display_path") or "",
                "recommended": True,
                "already_visible_in": None,
                "notes": [
                    "Found in ~/Applications/Android without Frame Control metadata or a Steam shortcut.",
                    "Imported as a read-only reference; open it from its original sideloader or add a Steam shortcut.",
                ],
                "status": "importable",
            })
        else:
            skipped.append({
                "name": folder,
                "source_label": "Android / Lepton folder",
                "category": "android",
                "status": "unsupported",
                "reason": "Folder has no readable APK or launcher script.",
                "location": u.get("display_path") or "",
            })

    # 3. External Android packages inside Lepton compatdata (e.g. ADB / SideQuest / Lepton Dev)
    seen_lepton_pkgs = set()
    for c in lepton_compat:
        pkg = c.get("package")
        if not pkg or not frame_android.PKG_RE.fullmatch(pkg):
            continue
        if pkg in claimed_android_pkgs or pkg in seen_lepton_pkgs:
            continue
        seen_lepton_pkgs.add(pkg)
        cid = str(c.get("compat_id") or "")
        notes = [
            "Detected inside an existing Lepton container; imported as a read-only reference (original data untouched)."
        ]
        if c.get("lepton_dev"):
            notes.append(
                "Installed in Lepton Development (compatdata/3056000), which clears ADB apps on exit unless LEPTON_NO_CLEANUP=1 is set."
            )
        add_candidate({
            "id": _import_id("android_lepton", f"{cid}:{pkg}"),
            "kind": "android_lepton",
            "category": "android",
            "name": _clean_text(c.get("label"), 160) or pkg,
            "source_label": "Lepton Development" if c.get("lepton_dev") else "Lepton container",
            "package": pkg,
            "flatpak_id": None,
            "devkit_id": None,
            "compat_id": cid or None,
            "desktop_file": None,
            "android_folder": None,
            "version": _clean_text(c.get("version"), 64),
            "vr": c.get("vr") if isinstance(c.get("vr"), bool) else None,
            "launcher": {"method": "none"},
            "launch_supported": False,
            "launch_note": "Reference only — open from Lepton or its original sideloader",
            "steam_account": None,
            "location": c.get("display_path") or "",
            "recommended": True,
            "already_visible_in": None,
            "notes": notes,
            "status": "importable",
        })

    # 4. External Devkit games (installed outside Frame Control, e.g. Valve SteamOS Devkit Client)
    matched_other_devkit_shortcuts = {}  # devkit_id -> [(other_idx, sc, check), ...]
    claimed_other_shortcut_indices = set()
    valid_ext_devkits = [
        d for d in devkit_list
        if not d.get("frame_control")
        and d.get("valid_id")
        and not d.get("reserved")
        and not d.get("is_symlink")
        and not d.get("escapes_home")
    ]
    valid_ext_devkit_by_id = {d["id"]: d for d in valid_ext_devkits if isinstance(d.get("id"), str)}
    for idx, sc in enumerate(other_shortcuts):
        check = get_check(sc)
        ext_devkit = None
        if sc["devkit_gameid"] and sc["devkit_gameid"] in valid_ext_devkit_by_id:
            ext_devkit = valid_ext_devkit_by_id[sc["devkit_gameid"]]
        else:
            ext_devkit = next(
                (d for d in valid_ext_devkits if _shortcut_matches_devkit(
                    sc, check, d, home=probe_home, home_aliases=home_aliases,
                )),
                None,
            )
        if ext_devkit:
            matched_other_devkit_shortcuts.setdefault(ext_devkit["id"], []).append((idx, sc, check))

    for d in devkit_list:
        if d.get("frame_control"):
            continue
        gid = d.get("id") or ""
        if d.get("reserved") or not d.get("valid_id") or d.get("is_symlink") or d.get("escapes_home"):
            skipped.append({
                "name": gid or "Devkit entry",
                "source_label": "External Devkit game",
                "category": "devkit",
                "status": "unsupported",
                "reason": "Reserved, symlinked, or invalid Devkit game folder name.",
                "location": d.get("display_path") or "",
            })
            continue
        linked = matched_devkit_shortcuts.get(gid, [])
        other_linked = matched_other_devkit_shortcuts.get(gid, [])
        for idx, _, _ in other_linked:
            claimed_other_shortcut_indices.add(idx)
        if len(linked) > 1:
            skipped.append({
                "name": d.get("name") or gid,
                "source_label": "External Devkit game",
                "category": "devkit",
                "status": "ambiguous",
                "reason": f"Multiple Steam shortcuts ({len(linked)}) match this Devkit game.",
                "location": d.get("display_path") or "",
            })
            continue
        sc = linked[0][0] if linked else None
        if linked and linked[0][1].get("resolved"):
            claimed_resolved_exes.add(linked[0][1]["resolved"])

        if sc:
            sc_check = linked[0][1]
            target_state, target_reason = _devkit_target_validation(d, sc_check=sc_check)
            if target_state != "ok":
                skipped.append({
                    "name": (sc["name"] if sc.get("name") else None) or d.get("name") or gid,
                    "source_label": "External Devkit game",
                    "category": "devkit",
                    "status": target_state,
                    "reason": target_reason,
                    "location": d.get("display_path") or "",
                })
                continue
            acct = sc["steam_account"] or active_account
            resolved_target = _probe_target_value(sc_check, home=probe_home, home_aliases=home_aliases)
            if not resolved_target:
                skipped.append({
                    "name": (sc["name"] if sc.get("name") else None) or d.get("name") or gid,
                    "source_label": "External Devkit game",
                    "category": "devkit",
                    "status": "stale",
                    "reason": "The Devkit Steam shortcut target could not be verified on the Frame.",
                    "location": d.get("display_path") or "",
                })
                continue
            launcher = {
                "method": "devkit",
                "devkit_id": gid,
                "appid": sc["appid"],
                "game_id": sc["game_id"],
                "target": resolved_target,
                **({"steam_account": acct} if acct else {}),
            }
            launch_supported = True
            launch_note = "Safe open via existing Steam Devkit game ID"
            owner_account = acct
        elif other_linked:
            other_accts = sorted({osc["steam_account"] for _, osc, _ in other_linked if osc.get("steam_account")})
            disp_name = next((osc["name"] for _, osc, _ in other_linked if osc.get("name")), None) or d.get("name") or gid
            if account_state == "ambiguous" or not active_account or not other_accts:
                acct_label = f"account #{other_accts[0]}" if len(other_accts) == 1 else "unconfirmed account"
                skipped.append({
                    "name": disp_name,
                    "source_label": f"External Devkit game ({acct_label})",
                    "category": "devkit",
                    "status": "ambiguous",
                    "reason": (
                        "Multiple Steam accounts exist on this Frame and Steam is not running; start Steam to confirm the active account."
                        if account_state == "ambiguous" and not steam_running
                        else "Steam did not confirm the active account; sign in to Steam on the Frame to import this Devkit game."
                    ),
                    "location": d.get("display_path") or "",
                })
            else:
                acct_desc = f"account #{other_accts[0]}" if len(other_accts) == 1 else "another Steam account"
                reason = (
                    f"Belongs to Steam account #{other_accts[0]}; switch to that Steam account on the Frame to import and open it."
                    if len(other_accts) == 1
                    else f"Belongs to Steam accounts {', '.join('#' + a for a in other_accts)}; switch to an owning account on the Frame to import and open it."
                )
                skipped.append({
                    "name": disp_name,
                    "source_label": f"External Devkit game ({acct_desc})",
                    "category": "devkit",
                    "status": "other_account",
                    "reason": reason,
                    "location": d.get("display_path") or "",
                })
            continue
        elif d.get("registered"):
            if account_state == "ambiguous":
                skipped.append({
                    "name": d.get("name") or gid,
                    "source_label": "External Devkit game",
                    "category": "devkit",
                    "status": "ambiguous",
                    "reason": (
                        "Multiple Steam accounts exist on this Frame and Steam is not running; start Steam to confirm the active account."
                        if not steam_running
                        else "Steam did not confirm the active account; sign in to Steam on the Frame to import this Devkit game."
                    ),
                    "location": d.get("display_path") or "",
                })
                continue
            if len(steam_accounts) > 1:
                skipped.append({
                    "name": d.get("name") or gid,
                    "source_label": "External Devkit game",
                    "category": "devkit",
                    "status": "ambiguous",
                    "reason": "Multiple Steam accounts exist on this Frame and this Devkit game is not linked to the active Steam account.",
                    "location": d.get("display_path") or "",
                })
                continue
            if d.get("target_escapes_home"):
                skipped.append({
                    "name": d.get("name") or gid,
                    "source_label": "External Devkit game",
                    "category": "devkit",
                    "status": "unsupported",
                    "reason": "Devkit launcher or target resolves outside allowed locations; launch disabled.",
                    "location": d.get("display_path") or "",
                })
                continue
            if active_account:
                target_state, target_reason = _devkit_target_validation(d, sc_check=None)
                if target_state != "ok":
                    skipped.append({
                        "name": d.get("name") or gid,
                        "source_label": "External Devkit game",
                        "category": "devkit",
                        "status": target_state,
                        "reason": target_reason,
                        "location": d.get("display_path") or "",
                    })
                    continue
                launcher = {"method": "devkit", "devkit_id": gid, "steam_account": active_account}
                launch_supported = True
                launch_note = "Safe open via existing Steam Devkit game ID"
                owner_account = active_account
            else:
                if isinstance(d.get("target"), str) and d["target"].strip() and d.get("target_exists") is False:
                    skipped.append({
                        "name": d.get("name") or gid,
                        "source_label": "External Devkit game",
                        "category": "devkit",
                        "status": "stale",
                        "reason": "The Devkit game folder exists, but its target executable is missing on the Frame.",
                        "location": d.get("display_path") or "",
                    })
                    continue
                launcher = {"method": "none"}
                launch_supported = False
                launch_note = "Reference only — no Steam account confirmed on this Frame"
                owner_account = None
        else:
            if d.get("target_escapes_home"):
                skipped.append({
                    "name": d.get("name") or gid,
                    "source_label": "External Devkit game",
                    "category": "devkit",
                    "status": "unsupported",
                    "reason": "Devkit launcher or target resolves outside allowed locations; launch disabled.",
                    "location": d.get("display_path") or "",
                })
                continue
            if isinstance(d.get("target"), str) and d["target"].strip() and d.get("target_exists") is False:
                skipped.append({
                    "name": d.get("name") or gid,
                    "source_label": "External Devkit game",
                    "category": "devkit",
                    "status": "stale",
                    "reason": "The Devkit game folder exists, but its target executable is missing on the Frame.",
                    "location": d.get("display_path") or "",
                })
                continue
            launcher = {"method": "none"}
            launch_supported = False
            launch_note = "Reference only — Devkit folder is not registered with Steam"
            owner_account = None
        devkit_identity = f"{owner_account}:{gid}" if owner_account else gid
        add_candidate({
            "id": _import_id("devkit", devkit_identity),
            "kind": "devkit",
            "category": "devkit",
            "name": (sc["name"] if sc and sc.get("name") else None) or d.get("name") or gid,
            "source_label": "External Devkit game",
            "package": None,
            "flatpak_id": None,
            "devkit_id": gid,
            "compat_id": None,
            "desktop_file": None,
            "android_folder": None,
            "version": "",
            "vr": bool(sc["vr"]) if sc else None,
            "launcher": launcher,
            "launch_supported": launch_supported,
            "launch_note": launch_note,
            "steam_account": owner_account,
            "location": d.get("display_path") or "",
            "recommended": False,
            "already_visible_in": "Games → Sideloaded",
            "notes": [
                "Also visible under Games → Installed → Sideloaded. Importing adds a reference in Apps → Installed without modifying its files."
            ],
            "status": "importable",
        })

    # 5. Installed Flatpak apps (with optional Steam shortcut upgrade for safe open)
    for fp in flatpak_list:
        fp_id = fp.get("id") or ""
        if not FLATPAK_ID_RE.fullmatch(fp_id):
            continue
        linked = matched_flatpak_shortcuts.get(fp_id, [])
        if len(linked) > 1:
            skipped.append({
                "name": fp.get("name") or fp_id,
                "source_label": "Flatpak",
                "category": "flatpak",
                "status": "ambiguous",
                "reason": f"Multiple Steam shortcuts ({len(linked)}) invoke this Flatpak.",
                "location": fp_id,
            })
            continue
        sc, sc_check = linked[0] if linked else (None, {})
        resolved_fp_target = _probe_target_value(sc_check, home=probe_home, home_aliases=home_aliases) if sc else ""
        if sc and sc_check.get("exists", False) and resolved_fp_target:
            launcher = {
                "method": "steam_shortcut",
                "appid": sc["appid"],
                "game_id": sc["game_id"],
                "target": resolved_fp_target,
                **({"steam_account": sc["steam_account"]} if sc["steam_account"] else {}),
            }
            launch_supported = True
            launch_note = "Safe open via existing Steam shortcut"
            fp_account = sc["steam_account"]
        else:
            launcher = {"method": "none"}
            launch_supported = False
            launch_note = "Reference only — no Steam shortcut (also listed in Linux apps)"
            fp_account = None
        inst_scope = _clean_text(fp.get("installation"), 24) or "user"
        fp_identity = f"{fp_account}:{fp_id}" if fp_account else fp_id
        add_candidate({
            "id": _import_id("flatpak", fp_identity),
            "kind": "flatpak",
            "category": "flatpak",
            "name": _clean_text(fp.get("name"), 160) or fp_id,
            "source_label": f"Flatpak ({inst_scope})",
            "package": None,
            "flatpak_id": fp_id,
            "devkit_id": None,
            "compat_id": None,
            "desktop_file": None,
            "android_folder": None,
            "version": _clean_text(fp.get("version"), 64),
            "vr": False,
            "launcher": launcher,
            "launch_supported": launch_supported,
            "launch_note": launch_note,
            "steam_account": fp_account,
            "location": fp_id,
            "recommended": bool(launch_supported),
            "already_visible_in": "Apps → Linux apps",
            "notes": ["Also listed under Apps → Linux apps. Importing keeps a reference without altering the Flatpak."],
            "status": "importable",
        })

    # 6. Standalone user .desktop entries (reference only; never executes raw Exec=)
    for de in desktop_list:
        fn = de.get("file") or ""
        if not fn or _has_control_chars(fn):
            continue
        if de.get("escapes_home"):
            skipped.append({
                "name": _clean_text(de.get("name"), 160) or fn,
                "source_label": "Desktop entry",
                "category": "native",
                "status": "unsupported",
                "reason": "Desktop entry or target resolves outside allowed locations.",
                "location": de.get("display_path") or "",
            })
            continue
        if de.get("flatpak_id") and de["flatpak_id"] in flatpak_by_id:
            continue
        resolved_exe = de.get("resolved_exe") or ""
        if resolved_exe and resolved_exe in claimed_resolved_exes:
            continue
        if not de.get("exe_exists"):
            skipped.append({
                "name": _clean_text(de.get("name"), 160) or fn,
                "source_label": "Desktop entry",
                "category": "native",
                "status": "stale",
                "reason": "Desktop entry target executable is missing on the Frame.",
                "location": de.get("display_path") or "",
            })
            continue
        add_candidate({
            "id": _import_id("native_desktop", fn),
            "kind": "native_desktop",
            "category": "native",
            "name": _clean_text(de.get("name"), 160) or fn[:-8],
            "source_label": "Native desktop entry",
            "package": None,
            "flatpak_id": None,
            "devkit_id": None,
            "compat_id": None,
            "desktop_file": fn,
            "android_folder": None,
            "version": "",
            "vr": False,
            "launcher": {"method": "none"},
            "launch_supported": False,
            "launch_note": "Reference only — Frame Control does not execute raw desktop commands",
            "steam_account": None,
            "location": de.get("display_path") or "",
            "recommended": False,
            "already_visible_in": None,
            "notes": ["Imported as a read-only reference; add it as a Steam shortcut or open from Desktop Mode to launch."],
            "status": "importable",
        })

    # 7. Shortcuts belonging to OTHER Steam accounts (or unconfirmed when account_state == ambiguous)
    for idx, sc in enumerate(other_shortcuts):
        if idx in claimed_other_shortcut_indices:
            continue
        check = get_check(sc)
        acct_label = f"account #{sc['steam_account']}" if sc.get("steam_account") else "unconfirmed account"
        if account_state == "ambiguous" or not sc.get("steam_account"):
            skipped.append({
                "name": sc["name"],
                "source_label": f"Steam shortcut ({acct_label})",
                "category": "shortcut",
                "status": "ambiguous",
                "reason": (
                    "Multiple Steam accounts exist on this Frame and Steam is not running; start Steam to confirm the active account."
                    if account_state == "ambiguous" and not steam_running
                    else "Steam did not confirm the active account; sign in to Steam on the Frame to import Steam shortcuts."
                ),
                "location": check.get("display_resolved") or "",
            })
        else:
            skipped.append({
                "name": sc["name"],
                "source_label": f"Steam shortcut (account #{sc['steam_account']})",
                "category": "shortcut",
                "status": "other_account",
                "reason": f"Belongs to Steam account #{sc['steam_account']}; switch to that Steam account on the Frame to import and open it.",
                "location": check.get("display_resolved") or "",
            })

    # Stable, helpful sort: recommended + safe-open first, then Android -> shortcuts -> Devkit -> Flatpak -> native, then name
    cat_order = {"android": 0, "shortcut": 1, "devkit": 2, "flatpak": 3, "native": 4}
    candidates.sort(key=lambda c: (not c["recommended"], not c["launch_supported"], cat_order.get(c["category"], 9), c["name"].lower()))
    already_managed.sort(key=lambda c: (cat_order.get(c["category"], 9), c["name"].lower()))
    skipped.sort(key=lambda c: (c.get("status", ""), c.get("name", "").lower()))

    return {
        "target": {"key": tkey, "headset_id": headset_id, "device_id": device_id},
        "steam_account": active_account,
        "steam_account_state": account_state,
        "steam_accounts": steam_accounts,
        "steam_running": steam_running,
        "warnings": warnings,
        "candidates": candidates,
        "already_managed": already_managed,
        "skipped": skipped,
        "counts": {
            "importable": len(candidates),
            "recommended": sum(1 for c in candidates if c["recommended"]),
            "already_managed": len(already_managed),
            "skipped": len(skipped),
        },
    }


_SHORTCUT_TARGET_CHANGED_DETAIL = (
    "Steam shortcut target changed on the Frame. Restore the original target and click "
    "Refresh status, or choose Remove reference… and run Import existing… to track the new target."
)
_SHORTCUT_TARGET_UNVERIFIED_DETAIL = (
    "Steam shortcut launcher target could not be verified. Restore the original target and click "
    "Refresh status, or choose Remove reference… and run Import existing… to replace this reference."
)


def _revalidate_steam_shortcut_identity(
    item, sc, check, *,
    probe_home=None,
    home_aliases=(),
    flatpak_ids=(),
    active_flatpak_shortcuts=None,
    devkit_by_id=None,
    managed_android=(),
    managed_android_folders=(),
    managed_pkgs=(),
    unmanaged_by_folder=None,
    active_unmanaged_shortcuts=None,
):
    """Revalidate that a live Steam shortcut still belongs to the saved app identity.

    Returns None when valid, or (status, status_label, status_detail) to fail closed.
    """
    active_flatpak_shortcuts = active_flatpak_shortcuts or {}
    devkit_by_id = devkit_by_id or {}
    unmanaged_by_folder = unmanaged_by_folder or {}
    active_unmanaged_shortcuts = active_unmanaged_shortcuts or {}
    kind = item.get("kind")

    # Reject if the live shortcut now points to a Frame Control managed Android or Devkit app.
    for m in managed_android:
        if sc["appid"] == m.get("shortcut") or _shortcut_in_dir(
            sc, check, m.get("path"), home=probe_home, home_aliases=home_aliases,
        ):
            return (
                "already_managed",
                "Managed in Frame Control",
                "This app is now managed directly by Frame Control.",
            )
    for d in devkit_by_id.values():
        if d.get("frame_control") and (
            sc["appid"] == d.get("shortcut")
            or _shortcut_matches_devkit(sc, check, d, home=probe_home, home_aliases=home_aliases)
        ):
            return (
                "already_managed",
                "Managed in Frame Control",
                "This app is now managed directly by Frame Control.",
            )

    live_fp_id = _extract_flatpak_id_from_shortcut(sc["exe"], sc["launch_options"], check=check)
    live_devkit = None
    if sc.get("devkit_gameid") and sc["devkit_gameid"] in devkit_by_id:
        live_devkit = devkit_by_id[sc["devkit_gameid"]]
    else:
        live_devkit = next(
            (d for d in devkit_by_id.values() if _shortcut_matches_devkit(
                sc, check, d, home=probe_home, home_aliases=home_aliases,
            )),
            None,
        )

    if kind == "flatpak":
        expected_fp = item.get("flatpak_id")
        if not expected_fp or expected_fp not in flatpak_ids:
            return (
                "missing",
                "Missing on Frame",
                "Flatpak app is no longer installed on this Frame. Refresh or remove this reference.",
            )
        if live_fp_id != expected_fp:
            detail = (
                f"Steam shortcut #{sc['appid']} now invokes Flatpak {live_fp_id} instead of {expected_fp}; launch disabled."
                if live_fp_id
                else f"Steam shortcut #{sc['appid']} no longer invokes Flatpak {expected_fp}; launch disabled."
            )
            return ("stale", "Shortcut changed", detail)
        launcher = item.get("launcher") if isinstance(item.get("launcher"), dict) else {}
        has_saved_target = "target" in launcher and launcher.get("target") is not None
        if has_saved_target and not _same_probe_target(launcher.get("target"), check, home=probe_home, home_aliases=home_aliases):
            return (
                "stale",
                "Shortcut changed",
                _SHORTCUT_TARGET_CHANGED_DETAIL,
            )
        if len(active_flatpak_shortcuts.get(expected_fp, [])) > 1:
            return (
                "ambiguous",
                "Ambiguous shortcut",
                f"Multiple Steam shortcuts invoke Flatpak {expected_fp}; launch disabled for safety.",
            )
        return None

    if kind == "android_shortcut":
        if live_fp_id:
            return (
                "stale",
                "Shortcut changed",
                f"Steam shortcut #{sc['appid']} now invokes Flatpak {live_fp_id} instead of this Android app; launch disabled.",
            )
        if live_devkit is not None:
            return (
                "stale",
                "Shortcut changed",
                "Steam shortcut now points to a Devkit game instead of this Android app; launch disabled.",
            )
        folder = item.get("android_folder")
        if folder:
            u = unmanaged_by_folder.get(folder)
            if u is None:
                if folder in managed_android_folders or (item.get("package") and item["package"] in managed_pkgs):
                    return (
                        "already_managed",
                        "Managed in Frame Control",
                        "This Android app is now managed directly by Frame Control.",
                    )
                return (
                    "missing",
                    "Missing on Frame",
                    "Original Android app folder is no longer present on this Frame.",
                )
            if not _shortcut_in_dir(sc, check, u.get("path"), home=probe_home, home_aliases=home_aliases):
                return (
                    "stale",
                    "Shortcut changed",
                    "Steam shortcut no longer points to this Android app folder; launch disabled.",
                )
            launcher = item.get("launcher") if isinstance(item.get("launcher"), dict) else {}
            has_saved_target = "target" in launcher and launcher.get("target") is not None
            saved_target = launcher.get("target") if has_saved_target else ""
            if not has_saved_target:
                saved_loc = item.get("location") or ""
                if saved_loc and _shortcut_is_inside(saved_loc, u.get("path"), home=probe_home, home_aliases=home_aliases):
                    saved_target = saved_loc
            script_hint = check.get("script_hint") if isinstance(check.get("script_hint"), dict) else None
            if has_saved_target or saved_target:
                if not _same_probe_target(saved_target, check, home=probe_home, home_aliases=home_aliases):
                    return (
                        "stale",
                        "Shortcut changed",
                        _SHORTCUT_TARGET_CHANGED_DETAIL,
                    )
            else:
                # Fail-safe legacy behavior: older records lacked launcher.target and only saved the folder.
                # Require a verified resolved Lepton launcher inside the folder (never accept non-Lepton/ELF swaps).
                if not (check.get("resolved") and script_hint and script_hint.get("lepton")):
                    return (
                        "stale",
                        "Shortcut changed",
                        _SHORTCUT_TARGET_UNVERIFIED_DETAIL,
                    )
            if script_hint and script_hint.get("apk_count", 0) > 1:
                return (
                    "ambiguous",
                    "Ambiguous Android app",
                    f"Launcher folder contains {script_hint['apk_count']} APK files; package identity is ambiguous.",
                )
            state, label, detail, _, _ = _validate_unmanaged_android_folder(
                u, managed_pkgs, expected_package=item.get("package"),
            )
            if state != "ok":
                return (state, label, detail)
            if len(active_unmanaged_shortcuts.get(folder, [])) > 1:
                return (
                    "ambiguous",
                    "Ambiguous Android app",
                    "Multiple Steam shortcuts point to this Android folder; launch disabled for safety.",
                )
            return None

        script_hint = check.get("script_hint") if isinstance(check.get("script_hint"), dict) else None
        is_lepton = bool(
            (script_hint and script_hint.get("lepton"))
            or _LEPTON_HINT_RE.search(sc["exe"])
            or _LEPTON_HINT_RE.search(sc["launch_options"])
        )
        if not is_lepton:
            return (
                "stale",
                "Shortcut changed",
                "Steam shortcut no longer points to an Android / Lepton launcher; launch disabled.",
            )
        launcher = item.get("launcher") if isinstance(item.get("launcher"), dict) else {}
        has_saved_target = "target" in launcher and launcher.get("target") is not None
        saved_target = launcher.get("target") if has_saved_target else (item.get("location") or "")
        if (has_saved_target or saved_target) and not _same_probe_target(saved_target, check, home=probe_home, home_aliases=home_aliases):
            return (
                "stale",
                "Shortcut changed",
                _SHORTCUT_TARGET_CHANGED_DETAIL,
            )
        if script_hint:
            apk_count = script_hint.get("apk_count", 0)
            if apk_count > 1:
                return (
                    "ambiguous",
                    "Ambiguous Android app",
                    f"Launcher folder contains {apk_count} APK files; package identity is ambiguous.",
                )
            live_apk = script_hint.get("apk") if isinstance(script_hint.get("apk"), dict) else None
            live_pkg = (
                live_apk.get("package")
                if live_apk and isinstance(live_apk.get("package"), str) and frame_android.PKG_RE.fullmatch(live_apk["package"])
                else None
            )
            if apk_count == 1 and not live_pkg:
                return (
                    "ambiguous",
                    "Ambiguous Android app",
                    "APK in launcher folder could not be verified; launch disabled.",
                )
            expected_pkg = item.get("package")
            if expected_pkg:
                if live_pkg and live_pkg != expected_pkg:
                    return (
                        "ambiguous",
                        "App identity changed",
                        f"APK package ({live_pkg}) does not match saved package ({expected_pkg}); launch disabled.",
                    )
                if "apk_count" in script_hint and apk_count == 0 and not live_pkg:
                    return (
                        "stale",
                        "Target missing",
                        f"Expected Android APK ({expected_pkg}) is no longer present in the launcher folder; launch disabled.",
                    )
            if live_pkg and live_pkg in managed_pkgs:
                return (
                    "already_managed",
                    "Managed in Frame Control",
                    "This Android app is now managed directly by Frame Control.",
                )
        return None

    if kind == "shortcut":
        if live_fp_id:
            return (
                "stale",
                "Shortcut changed",
                f"Steam shortcut #{sc['appid']} now invokes Flatpak {live_fp_id} instead of the saved launcher; launch disabled.",
            )
        if live_devkit is not None:
            return (
                "stale",
                "Shortcut changed",
                "Steam shortcut now points to a Devkit game instead of the saved launcher; launch disabled.",
            )
        script_hint = check.get("script_hint") if isinstance(check.get("script_hint"), dict) else None
        is_lepton = bool(
            (script_hint and script_hint.get("lepton"))
            or _LEPTON_HINT_RE.search(sc["exe"])
            or _LEPTON_HINT_RE.search(sc["launch_options"])
        )
        if is_lepton or any(
            _shortcut_in_dir(sc, check, u.get("path"), home=probe_home, home_aliases=home_aliases)
            for u in unmanaged_by_folder.values()
        ):
            return (
                "stale",
                "Shortcut changed",
                "Steam shortcut now points to an Android / Lepton app instead of the saved launcher; launch disabled.",
            )
        launcher = item.get("launcher") if isinstance(item.get("launcher"), dict) else {}
        has_saved_target = "target" in launcher and launcher.get("target") is not None
        saved_target = launcher.get("target") if has_saved_target else (item.get("location") or "")
        if (has_saved_target or saved_target) and not _same_probe_target(saved_target, check, home=probe_home, home_aliases=home_aliases):
            return (
                "stale",
                "Shortcut changed",
                _SHORTCUT_TARGET_CHANGED_DETAIL,
            )
        return None

    return None


def reconcile_items(saved_items, probe):
    """Attach live status and safe-open eligibility to persisted reference imports."""
    active_account, account_state, steam_accounts, steam_running = _determine_steam_account(probe)
    cef = probe.get("cef") if isinstance(probe.get("cef"), dict) else {}
    running_appids = set(cef.get("running_appids") or [])
    running_containers = set(probe.get("running_containers") or [])
    shortcut_checks = probe.get("shortcut_checks") if isinstance(probe.get("shortcut_checks"), dict) else {}

    active_shortcuts, other_shortcuts, _, dup_appids = _collect_live_shortcuts(probe, active_account, account_state)
    active_by_appid = {s["appid"]: s for s in active_shortcuts}
    other_by_appid = {}
    for s in other_shortcuts:
        other_by_appid.setdefault(s["appid"], []).append(s)

    devkit_by_id = {
        d["id"]: d for d in (probe.get("devkit") or [])
        if isinstance(d, dict) and d.get("valid_id") and not d.get("reserved") and not d.get("is_symlink") and not d.get("escapes_home")
    }
    managed_android = [m for m in (probe.get("managed_android") or []) if isinstance(m, dict)]
    managed_android_folders = {m["folder"] for m in managed_android if m.get("folder")}
    unmanaged_android = [u for u in (probe.get("unmanaged_android") or []) if isinstance(u, dict)]
    unmanaged_by_folder = {u["folder"]: u for u in unmanaged_android if isinstance(u.get("folder"), str)}
    probe_home = probe.get("home") if isinstance(probe.get("home"), str) and probe.get("home") else None
    home_aliases = tuple(a for a in (probe.get("home_aliases") or []) if isinstance(a, str) and a)
    active_devkit_shortcuts = {}
    other_devkit_shortcuts = {}
    active_flatpak_shortcuts = {}
    active_unmanaged_shortcuts = {}
    for sc in active_shortcuts:
        check = _shortcut_check_lookup(shortcut_checks, sc)
        matched_d = devkit_by_id.get(sc["devkit_gameid"]) if sc.get("devkit_gameid") else None
        if matched_d is None:
            matched_d = next(
                (d for d in devkit_by_id.values() if _shortcut_matches_devkit(
                    sc, check, d, home=probe_home, home_aliases=home_aliases,
                )),
                None,
            )
        if matched_d is not None:
            active_devkit_shortcuts.setdefault(matched_d["id"], []).append((sc, check))
        matched_u = next(
            (u for u in unmanaged_android if _shortcut_in_dir(
                sc, check, u.get("path"), home=probe_home, home_aliases=home_aliases,
            )),
            None,
        )
        if matched_u is not None and isinstance(matched_u.get("folder"), str):
            active_unmanaged_shortcuts.setdefault(matched_u["folder"], []).append((sc, check))
        fp_id = _extract_flatpak_id_from_shortcut(sc["exe"], sc["launch_options"], check=check)
        if fp_id:
            active_flatpak_shortcuts.setdefault(fp_id, []).append((sc, check))
    for sc in other_shortcuts:
        check = _shortcut_check_lookup(shortcut_checks, sc)
        matched_d = devkit_by_id.get(sc["devkit_gameid"]) if sc.get("devkit_gameid") else None
        if matched_d is None:
            matched_d = next(
                (d for d in devkit_by_id.values() if _shortcut_matches_devkit(
                    sc, check, d, home=probe_home, home_aliases=home_aliases,
                )),
                None,
            )
        if matched_d is not None:
            other_devkit_shortcuts.setdefault(matched_d["id"], []).append((sc, check))
    flatpak_ids = {f["id"] for f in (probe.get("flatpaks") or []) if isinstance(f, dict) and f.get("id")}
    managed_pkgs = {m["package"] for m in managed_android if m.get("package")}
    lepton_keys = {
        (str(c.get("compat_id") or ""), c.get("package"))
        for c in (probe.get("lepton_compat") or [])
        if isinstance(c, dict) and c.get("package")
    }
    desktop_by_file = {
        d["file"]: d for d in (probe.get("desktop_entries") or [])
        if isinstance(d, dict) and d.get("file") and not d.get("escapes_home")
    }

    reconciled = []
    for raw in saved_items:
        item = dict(raw)
        launcher = item.get("launcher") or {"method": "none"}
        method = launcher.get("method", "none")
        running = False
        status = "reference_only"
        status_label = "Reference only"
        status_detail = "Imported as a reference only. Open it from its original launcher on the Frame."
        launch_supported = False

        if method == "steam_shortcut":
            appid = launcher.get("appid")
            expected_acct = item.get("steam_account") or launcher.get("steam_account")
            if account_state == "ambiguous" or not active_account or (not expected_acct and len(steam_accounts) > 1):
                status = "account_unconfirmed"
                status_label = "Steam account unconfirmed"
                status_detail = (
                    "Multiple Steam accounts exist on this Frame and Steam did not confirm the active account. Start or sign in to Steam to confirm the active account."
                    if account_state == "ambiguous" or len(steam_accounts) > 1
                    else "Active Steam account could not be confirmed on this Frame. Sign in to Steam before opening."
                )
            elif expected_acct and expected_acct != active_account:
                status = "wrong_account"
                status_label = "Different Steam account"
                status_detail = f"This shortcut belongs to Steam account #{expected_acct}, but account #{active_account} is active on the Frame."
            elif (active_account, appid) in dup_appids:
                status = "ambiguous"
                status_label = "Ambiguous shortcut"
                status_detail = f"Duplicate Steam shortcut ID ({appid}) detected; launch disabled for safety."
            elif appid in active_by_appid:
                sc = active_by_appid[appid]
                check = _shortcut_check_lookup(shortcut_checks, sc)
                if check.get("escapes_home"):
                    status = "unsupported"
                    status_label = "Unsupported launcher"
                    status_detail = "Shortcut launcher resolves outside allowed locations; launch disabled."
                elif item.get("kind") == "flatpak" and (not item.get("flatpak_id") or item["flatpak_id"] not in flatpak_ids):
                    status = "missing"
                    status_label = "Missing on Frame"
                    status_detail = "Flatpak app is no longer installed on this Frame. Refresh or remove this reference."
                elif not check.get("exists", False) or not _probe_target_value(check, home=probe_home, home_aliases=home_aliases):
                    status = "stale"
                    status_label = "Target missing"
                    status_detail = "The Steam shortcut still exists, but its target launcher file is missing on the Frame."
                else:
                    drift = _revalidate_steam_shortcut_identity(
                        item, sc, check,
                        probe_home=probe_home,
                        home_aliases=home_aliases,
                        flatpak_ids=flatpak_ids,
                        active_flatpak_shortcuts=active_flatpak_shortcuts,
                        devkit_by_id=devkit_by_id,
                        managed_android=managed_android,
                        managed_android_folders=managed_android_folders,
                        managed_pkgs=managed_pkgs,
                        unmanaged_by_folder=unmanaged_by_folder,
                        active_unmanaged_shortcuts=active_unmanaged_shortcuts,
                    )
                    if drift is not None:
                        status, status_label, status_detail = drift
                    else:
                        if appid in running_appids:
                            running = True
                        if item.get("compat_id") and f"lepton-steamlaunch-{item['compat_id']}" in running_containers:
                            running = True
                        status = "ready"
                        status_label = "Running" if running else "Ready to open"
                        status_detail = "Opens via existing Steam shortcut without altering files."
                        launch_supported = True
            elif appid in other_by_appid:
                other_acct = other_by_appid[appid][0].get("steam_account")
                status = "wrong_account"
                status_label = "Different Steam account"
                status_detail = f"This shortcut belongs to Steam account #{other_acct} on this Frame."
            else:
                status = "missing"
                status_label = "Missing on Frame"
                status_detail = "Original Steam shortcut is no longer present on this Frame. Refresh or remove this reference."

        elif method == "devkit":
            did = launcher.get("devkit_id")
            expected_acct = item.get("steam_account") or launcher.get("steam_account")
            d = devkit_by_id.get(did) if did else None
            active_matches = active_devkit_shortcuts.get(did, []) if did else []
            other_matches = other_devkit_shortcuts.get(did, []) if did else []
            saved_appid = launcher.get("appid")
            if account_state == "ambiguous" or not active_account:
                status = "account_unconfirmed"
                status_label = "Steam account unconfirmed"
                status_detail = (
                    "Multiple Steam accounts exist on this Frame and Steam did not confirm the active account. Start or sign in to Steam before opening."
                    if account_state == "ambiguous" or len(steam_accounts) > 1
                    else "Active Steam account could not be confirmed on this Frame. Start or sign in to Steam before opening."
                )
            elif expected_acct and expected_acct != active_account:
                status = "wrong_account"
                status_label = "Different Steam account"
                status_detail = f"This Devkit game belongs to Steam account #{expected_acct}, but account #{active_account} is active on the Frame."
            elif not d:
                status = "missing"
                status_label = "Missing on Frame"
                status_detail = "Original Devkit game folder is no longer present on this Frame."
            elif (
                len(active_matches) > 1
                or (saved_appid and (active_account, saved_appid) in dup_appids)
                or any((active_account, sc["appid"]) in dup_appids for sc, _ in active_matches)
            ):
                status = "ambiguous"
                status_label = "Ambiguous Devkit shortcut"
                status_detail = "Multiple or duplicate Steam shortcuts match this Devkit game; launch disabled for safety."
            elif saved_appid and saved_appid in active_by_appid and all(sc["appid"] != saved_appid for sc, _ in active_matches):
                status = "stale"
                status_label = "Shortcut changed"
                status_detail = f"Steam shortcut #{saved_appid} no longer points to Devkit game {did}; launch disabled."
            elif not active_matches and other_matches:
                other_accts = sorted({sc["steam_account"] for sc, _ in other_matches if sc.get("steam_account")})
                if other_accts:
                    status = "wrong_account"
                    status_label = "Different Steam account"
                    status_detail = f"This Devkit game belongs to Steam account #{other_accts[0]}, but account #{active_account} is active on the Frame."
                else:
                    status = "account_unconfirmed"
                    status_label = "Steam account unconfirmed"
                    status_detail = "Could not confirm ownership of this Devkit game for the active Steam account."
            elif not active_matches and len(steam_accounts) > 1:
                if expected_acct and saved_appid in other_by_appid:
                    other_acct = other_by_appid[saved_appid][0].get("steam_account")
                    status = "wrong_account"
                    status_label = "Different Steam account"
                    status_detail = f"This Devkit game belongs to Steam account #{other_acct}, but account #{active_account} is active on the Frame."
                elif expected_acct:
                    status = "stale"
                    status_label = "Not registered on active account"
                    status_detail = f"The Devkit game folder exists, but no Steam shortcut for it was found on active account #{active_account}."
                else:
                    status = "account_unconfirmed"
                    status_label = "Steam account unconfirmed"
                    status_detail = "Multiple Steam accounts exist on this Frame and this Devkit game is not linked to the active Steam account; launch disabled for safety."
            elif (active_matches and active_matches[0][1].get("escapes_home")) or d.get("target_escapes_home"):
                status = "unsupported"
                status_label = "Unsupported launcher"
                status_detail = "Devkit launcher or target resolves outside allowed locations; launch disabled."
            elif not (active_matches or (len(steam_accounts) == 1 and d.get("registered"))):
                status = "stale"
                status_label = "Not registered in Steam"
                status_detail = "The Devkit game folder exists, but it is no longer registered with Steam."
            else:
                sc_check = active_matches[0][1] if active_matches else None
                target_state, target_reason = _devkit_target_validation(d, sc_check=sc_check)
                has_saved_target = "target" in launcher and launcher.get("target") is not None
                if target_state == "unsupported":
                    status = "unsupported"
                    status_label = "Unsupported launcher"
                    status_detail = target_reason
                elif target_state == "stale":
                    status = "stale"
                    status_label = "Target missing"
                    status_detail = target_reason
                elif sc_check is not None and has_saved_target and not _same_probe_target(launcher.get("target"), sc_check, home=probe_home, home_aliases=home_aliases):
                    status = "stale"
                    status_label = "Shortcut changed"
                    status_detail = _SHORTCUT_TARGET_CHANGED_DETAIL
                else:
                    matched_appid = active_matches[0][0]["appid"] if active_matches else saved_appid
                    if matched_appid in running_appids or saved_appid in running_appids:
                        running = True
                    status = "ready"
                    status_label = "Running" if running else "Ready to open"
                    status_detail = "Opens via existing Steam Devkit game ID."
                    launch_supported = True

        else:
            kind = item.get("kind")
            present = False
            if kind == "android_unlinked":
                folder = item.get("android_folder")
                if item.get("package") in managed_pkgs or folder in managed_android_folders:
                    status = "already_managed"
                    status_label = "Managed in Frame Control"
                    status_detail = "This Android app is now managed directly by Frame Control."
                    present = True
                else:
                    u = unmanaged_by_folder.get(folder) if folder else None
                    if u is not None:
                        present = True
                        state, label, detail, _, _ = _validate_unmanaged_android_folder(
                            u, managed_pkgs, expected_package=item.get("package"),
                        )
                        if state != "ok":
                            status = state
                            status_label = label
                            status_detail = detail
            elif kind == "android_lepton":
                present = (item.get("compat_id") or "", item.get("package")) in lepton_keys
            elif kind == "devkit":
                d = devkit_by_id.get(item.get("devkit_id"))
                if d:
                    present = True
                    if d.get("target_escapes_home"):
                        status = "unsupported"
                        status_label = "Unsupported launcher"
                        status_detail = "Devkit launcher or target resolves outside allowed locations; launch disabled."
                    elif isinstance(d.get("target"), str) and d["target"].strip() and d.get("target_exists") is False:
                        status = "stale"
                        status_label = "Target missing"
                        status_detail = "The Devkit game folder exists, but its target executable is missing on the Frame."
            elif kind == "flatpak":
                present = bool(item.get("flatpak_id") in flatpak_ids)
            elif kind == "native_desktop":
                de = desktop_by_file.get(item.get("desktop_file"))
                if de and de.get("exe_exists"):
                    present = True
                elif de:
                    status = "stale"
                    status_label = "Target missing"
                    status_detail = "Desktop entry exists, but its target executable is missing on the Frame."
                    present = True
            if not present:
                status = "missing"
                status_label = "Missing on Frame"
                status_detail = "Original app is no longer detected on this Frame. Refresh or remove this reference."

        item.update(
            imported=True,
            running=running,
            status=status,
            status_label=status_label,
            status_detail=status_detail,
            launch_supported=launch_supported,
            steam_running=steam_running,
        )
        reconciled.append(item)

    reconciled.sort(key=lambda x: (x["name"].lower(), x.get("status") != "ready", x.get("steam_account") or "", x["id"]))
    return reconciled


# ---- Public stateful operations (used by ui/server.py) ----------------------

def _purge_scans(now=None):
    now = time.monotonic() if now is None else now
    expired = [tok for tok, entry in _scans.items() if now - entry["created"] > SCAN_TTL]
    for tok in expired:
        _scans.pop(tok, None)
    while len(_scans) > MAX_SCANS:
        oldest = min(_scans, key=lambda k: _scans[k]["created"])
        _scans.pop(oldest, None)


def clear_scans():
    with _scans_lock:
        _scans.clear()


def scan(device_id=None):
    """Discover externally sideloaded apps on the connected Frame (strictly read-only)."""
    probe = probe_frame()
    headset_id = _valid_headset_id(probe.get("headset_id"))
    saved = saved_items_for(headset_id=headset_id, device_id=device_id)
    report = analyze_probe(probe, saved_items=saved, device_id=device_id)
    token = secrets.token_urlsafe(18)
    with _scans_lock:
        _purge_scans()
        _scans[token] = {
            "created": time.monotonic(),
            "target_key": report["target"]["key"],
            "headset_id": headset_id,
            "device_id": device_id,
            "steam_account": report["steam_account"],
            "steam_account_state": report["steam_account_state"],
            "candidates": {c["id"]: c for c in report["candidates"]},
            "probe": probe,
        }
    return {**report, "scan_token": token}


def list_imported(device_id=None, force_probe=False):
    """Return reconciled reference imports for the active headset target."""
    if not force_probe:
        if not has_any_saved():
            tkey = target_key_for(device_id=device_id)
            return {
                "target": {"key": tkey, "headset_id": None, "device_id": device_id},
                "steam_account": None,
                "steam_account_state": "none",
                "steam_running": None,
                "items": [],
            }
        if not has_saved_for_device(device_id=device_id):
            if not has_any_headset_saved():
                tkey = target_key_for(device_id=device_id)
                return {
                    "target": {"key": tkey, "headset_id": None, "device_id": device_id},
                    "steam_account": None,
                    "steam_account_state": "none",
                    "steam_running": None,
                    "items": [],
                }
            live_hid = probe_headset_id()
            if not saved_items_for(headset_id=live_hid, device_id=device_id):
                tkey = target_key_for(headset_id=live_hid, device_id=device_id)
                return {
                    "target": {"key": tkey, "headset_id": live_hid, "device_id": device_id},
                    "steam_account": None,
                    "steam_account_state": "none",
                    "steam_running": None,
                    "items": [],
                }
    probe = probe_frame()
    headset_id = _valid_headset_id(probe.get("headset_id"))
    tkey = target_key_for(headset_id=headset_id, device_id=device_id)
    saved = saved_items_for(headset_id=headset_id, device_id=device_id)
    active_account, account_state, _, steam_running = _determine_steam_account(probe)
    items = reconcile_items(saved, probe)
    return {
        "target": {"key": tkey, "headset_id": headset_id, "device_id": device_id},
        "steam_account": active_account,
        "steam_account_state": account_state,
        "steam_running": steam_running,
        "items": items,
    }


def import_selected(scan_token, ids, device_id=None):
    """Persist selected candidates from a server-issued scan token (zero headset writes)."""
    if not isinstance(scan_token, str) or not scan_token.strip():
        raise FrameError("Scan expired or missing. Scan this Frame again before importing.")
    if not isinstance(ids, list) or not ids:
        raise FrameError("Select at least one app to import.")
    if len(ids) > 200 or not all(isinstance(i, str) and IMPORT_ID_RE.fullmatch(i) for i in ids):
        raise FrameError("Invalid selection of apps to import.")
    wanted = list(dict.fromkeys(ids))

    with _scans_lock:
        _purge_scans()
        entry = _scans.get(scan_token)
    if not entry:
        raise ConflictError("That scan expired or belongs to another session. Scan this Frame again.")
    if (device_id or None) != (entry.get("device_id") or None):
        raise ConflictError("Switched headsets since scanning. Scan this Frame again before importing.")

    # Verify live headset target, Steam account, and candidate validity still match before writing local refs.
    probe = probe_frame()
    live_hid = _valid_headset_id(probe.get("headset_id"))
    live_tkey = target_key_for(headset_id=live_hid, device_id=device_id)
    if live_tkey != entry["target_key"]:
        raise ConflictError("Connected Frame changed since scanning. Scan this Frame again before importing.")
    live_account, live_account_state, _, _ = _determine_steam_account(probe)
    if (
        entry["steam_account"] != live_account
        or (entry.get("steam_account_state") == "ambiguous") != (live_account_state == "ambiguous")
    ):
        raise ConflictError("Active Steam account changed since scanning. Scan again before importing.")

    now = int(time.time())
    imported = []
    skipped = []
    with _store_lock:
        store = _load_store()
        bucket = store["targets"].setdefault(live_tkey, {
            "headset_id": live_hid,
            "device_id": device_id if isinstance(device_id, str) and SAFE_DEVICE_ID_RE.fullmatch(device_id) else None,
            "updated_at": now,
            "items": [],
        })
        existing_ids = {item["id"] for item in bucket["items"]}
        live_report = analyze_probe(probe, saved_items=bucket["items"], device_id=device_id)
        live_candidates = {c["id"]: c for c in live_report["candidates"]}
        for item_id in wanted:
            cand = entry["candidates"].get(item_id)
            if not cand:
                skipped.append({"id": item_id, "reason": "Not an importable item in this scan."})
                continue
            if item_id in existing_ids or _already_imported_match(cand, bucket["items"]):
                skipped.append({"id": item_id, "name": cand["name"], "reason": "Already imported."})
                continue
            live_cand = live_candidates.get(item_id)
            if not live_cand or not _candidate_identity_matches(cand, live_cand):
                skipped.append({"id": item_id, "name": cand["name"], "reason": "App or launcher changed since scanning. Scan again before importing."})
                continue
            record = _normalize_saved_item({**live_cand, "imported_at": now})
            live_method = live_cand.get("launcher", {}).get("method", "none") if isinstance(live_cand.get("launcher"), dict) else "none"
            if not record or (live_method != "none" and record["launcher"].get("method") == "none"):
                skipped.append({"id": item_id, "name": live_cand.get("name"), "reason": "Unsupported entry."})
                continue
            bucket["items"].append(record)
            existing_ids.add(item_id)
            imported.append(record)
        bucket["headset_id"] = live_hid or bucket.get("headset_id")
        if isinstance(device_id, str) and SAFE_DEVICE_ID_RE.fullmatch(device_id):
            bucket["device_id"] = device_id
        bucket["updated_at"] = now
        if imported:
            _save_store(store)
        saved = list(bucket["items"])

    items = reconcile_items(saved, probe)
    n = len(imported)
    if n == 0 and skipped:
        msg = "No new apps were imported (already imported or no longer available)."
    else:
        msg = f"Imported {n} existing app{'s' if n != 1 else ''} by reference. Original launchers and saves are unchanged."
    return {
        "message": msg,
        "imported": imported,
        "skipped": skipped,
        "items": items,
        "target": {"key": live_tkey, "headset_id": live_hid, "device_id": device_id},
    }


def remove_reference(item_id, device_id=None):
    """Remove ONLY the local Frame Control reference for the live headset. Never touches the Frame."""
    if not isinstance(item_id, str) or not IMPORT_ID_RE.fullmatch(item_id):
        raise FrameError("Invalid imported app ID.")
    probe = probe_frame()
    resolved_key = target_key_for(headset_id=probe.get("headset_id"), device_id=device_id)

    with _store_lock:
        store = _load_store()
        bucket = store["targets"].get(resolved_key)
        if not bucket:
            raise NotFoundError("That imported reference was not found for this Frame.")
        before = len(bucket["items"])
        removed = next((item for item in bucket["items"] if item["id"] == item_id), None)
        if not removed:
            raise NotFoundError("That imported reference was not found for this Frame.")
        bucket["items"] = [item for item in bucket["items"] if item["id"] != item_id]
        bucket["updated_at"] = int(time.time())
        if len(bucket["items"]) != before:
            _save_store(store)

    return {
        "message": f"Removed {removed['name']} from Frame Control. The app, launcher and saves remain on the Frame.",
        "removed": removed,
    }


def launch_imported(item_id, device_id=None):
    """Safely open an imported reference using ONLY its verified trusted launcher identity."""
    if not isinstance(item_id, str) or not IMPORT_ID_RE.fullmatch(item_id):
        raise FrameError("Invalid imported app ID.")
    probe = probe_frame()
    headset_id = _valid_headset_id(probe.get("headset_id"))
    tkey = target_key_for(headset_id=headset_id, device_id=device_id)
    saved = saved_items_for(headset_id=headset_id, device_id=device_id)
    reconciled = reconcile_items(saved, probe)
    item = next((x for x in reconciled if x["id"] == item_id), None)
    if not item:
        raise NotFoundError("That imported app is not registered for this Frame.")
    if not item.get("launch_supported") or item.get("status") != "ready":
        raise ConflictError(item.get("status_detail") or f"Cannot safely open {item['name']} right now.")

    launcher = item.get("launcher") or {}
    method = launcher.get("method")
    if method == "steam_shortcut":
        appid = _valid_shortcut_appid(launcher.get("appid"))
        if appid is None:
            raise FrameError(f"{item['name']} has no valid Steam shortcut ID.")
        gid = _shortcut_game_id(appid)
        frame_android.ssh(f"steam steam://rungameid/{gid} >/dev/null 2>&1 &")
        return {"message": f"Opening {item['name']} via Steam", "item": item}
    if method == "devkit":
        did = launcher.get("devkit_id")
        if not isinstance(did, str) or not frame_titles.ID_RE.fullmatch(did) or did.lower() in frame_titles.RESERVED_IDS:
            raise FrameError(f"{item['name']} has no valid Devkit game ID.")
        frame_titles.launch(did)
        return {"message": f"Opening {item['name']} via Steam Devkit", "item": item}

    raise FrameError(f"{item['name']} was imported as a reference only and cannot be opened directly.")
