#!/usr/bin/env python3
"""Frame Control: a small local web UI for managing the Steam Frame from a computer.

Stdlib only; runs on macOS, Linux and Windows (differences live in frame_host.py).
Listens on 127.0.0.1 and talks to the headset through the `frame` SSH alias set
up by scripts/connect.sh or ui/frame_connect.py, or another headset picked on the
Devices tab: frame_link.py finds it at one of its addresses (frame_devices.py).

Usage: ui/server.py [--port 47810] [--exit-on-eof]   (normally started by the app)
Env:   FRAME_ALIAS (default frame)
       FRAME_LOCAL=1   run on the Frame itself (the iPhone app starts it there over SSH)
       FRAME_UI_KEY    required X-Frame-UI value (the iPhone app passes a fresh one)
       FRAME_DEVICE    what to call the device the page runs on (e.g. iPhone)
       FRAME_CLIENT    a stable id for that device (keyboard-and-trackpad pairing is kept per id)
"""
import argparse
import base64
import contextlib
import hashlib
import http.client
import json
import math
import os
import queue
import re
import secrets
import shlex
import shutil
import signal
import socket
import socketserver
import stat
import subprocess
import sys
import tempfile
import threading
import time
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

# The app runs Python with -I, which leaves the script's own folder off
# sys.path, so add it for the sibling modules below.
sys.path.insert(0, str(Path(__file__).resolve().parent))

import frame_agent  # noqa: E402
import frame_assistant  # noqa: E402
import frame_android  # noqa: E402
import frame_android_import  # noqa: E402
import frame_nxnative  # noqa: E402
import frame_backup  # noqa: E402
from apk_sources import search as apk_search, SourceError  # noqa: E402
from apk_sources import fdroid as apk_fdroid  # noqa: E402
import frame_apk_versions  # noqa: E402
import frame_catalog  # noqa: E402
import frame_clips  # noqa: E402
import frame_autosync  # noqa: E402
import frame_devices  # noqa: E402
import frame_artwork  # noqa: E402
import frame_steamgriddb
import frame_comfort  # noqa: E402
import frame_phone  # noqa: E402
import frame_travel  # noqa: E402
import frame_contact  # noqa: E402
import frame_host  # noqa: E402
import frame_link  # noqa: E402
import frame_macview  # noqa: E402
import frame_pcview  # noqa: E402
import frame_steam_pipewire  # noqa: E402
import frame_media  # noqa: E402
import frame_panels  # noqa: E402
import frame_quest  # noqa: E402
import frame_meta  # noqa: E402
import frame_power  # noqa: E402
import frame_report  # noqa: E402
import frame_setup  # noqa: E402
import frame_store  # noqa: E402
import frame_telemetry  # noqa: E402
import frame_update_health  # noqa: E402
import frame_titles  # noqa: E402
import frame_existing  # noqa: E402
import frame_touch  # noqa: E402
import frame_voice  # noqa: E402
import frame_webinstall  # noqa: E402
import frame_wireless  # noqa: E402
import frame_vr  # noqa: E402
import frame_utilities  # noqa: E402
import frame_wireless_doctor  # noqa: E402
import frame_wireless_traffic  # noqa: E402
import frame_wired_doctor  # noqa: E402
import frame_compat_db  # noqa: E402
import frame_extensions  # noqa: E402
import frame_decky  # noqa: E402
import frame_decky_store  # noqa: E402
import framey_panel  # noqa: E402
import frame_headset  # noqa: E402

frame_host.trust_bundled_cas()

import server_ssh  # noqa: E402
from server_ssh import (  # noqa: E402
    CONTROL,
    DEVICE,
    FRAME,
    FRAME_FROM_ENV,
    HEADSET_RUNTIME,
    HERE,
    HOST_OPTS,
    INPUT_NAME,
    JOB_TTL,
    LINK,
    LOCAL,
    MUX,
    MUX_BASE,
    NOT_HEADSET_WORK,
    PRIVATE,
    SSH,
    SSH_TAIL,
    UNREACHABLE,
    Failure,
    JobCancelled,
    _CancelHandle,
    _PUSH_STREAM_CHUNK,
    _RSYNC_PROGRESS,
    _STOP_KILL_GRACE,
    _WINDOWS_SSH_DROPPED,
    _cleanup_remote_part,
    _config_repaired,
    _drain_queue,
    _force_kill_if_alive,
    _human_bytes,
    _jobs,
    _jobs_lock,
    _kill_proc,
    _live_tunnels,
    _new_job_locked,
    _next_chunk,
    _pipe_reader,
    _progress_emitter,
    _prune_jobs_locked,
    _push_file_rsync,
    _push_file_ssh_stream,
    _push_timeout,
    _queue,
    _queue_state,
    _restage_locked,
    _retryable_windows_ssh,
    _route_lock,
    _rsync_progress2_cache,
    _rsync_supports_progress2,
    _run_job,
    _run_retryable_ssh,
    _stop_proc,
    _validate_local_file,
    _work,
    _work_lock,
    agent_target,
    busy_thread,
    cancel_job,
    connection_route,
    connection_state,
    devices_get,
    devices_post,
    ensure_master,
    error_body,
    fetch_file,
    install_queue,
    job_status,
    open_setup,
    openssh_failure,
    push_file,
    queue_action,
    queue_job,
    repair_ssh_config,
    route,
    ssh,
    start_job,
    strip_ansi,
    terminal,
    transfer_local,
    unreachable,
    working,
)
import server_android_adb  # noqa: E402
from server_android_adb import (  # noqa: E402
    ADB_PORTS,
    DENSITY_RANGE,
    DISPLAY_READ,
    FONT_RANGE,
    HEIGHT_RANGE,
    KNOWN_LABELS,
    SIZE_RE,
    WIDTH_RANGE,
    AdbTunnel,
    PodmanShell,
    _adb_lock,
    adb,
    adb_path,
    android_display,
    android_displays,
    android_shell,
    free_local_port,
    lepton_ports,
    parse_display,
)
import server_input  # noqa: E402
from server_input import (  # noqa: E402
    CLIPBOARD_EMPTY,
    CLIPBOARD_LIMIT,
    CLIPBOARD_TOO_BIG,
    COPY,
    COPY_CMD,
    DESKTOP_BUS,
    DESKTOP_CLOSED,
    INPUT_BATCH_LIMIT,
    INPUT_FLAGS,
    INPUT_MOVE_LIMIT,
    INPUT_TEXT_LIMIT,
    KDECONNECT,
    KDECONNECT_HOME,
    KDE_QUEUE_LIMIT,
    KDE_WAIT,
    KLIPPER_IMAGE,
    PAD_CLICKS,
    PAD_KEYS,
    PAD_MODS,
    PAD_NOTCH,
    PANEL_DISPLAY,
    PANEL_WINDOW,
    PASTE,
    PASTE_CMD,
    TOUCH_BUTTONS,
    TYPING_SETTLE,
    InputAgent,
    TouchAgent,
    _drain_kde,
    _input,
    _kde_cancel,
    _kde_error,
    _kde_lock,
    _kde_queue,
    _kde_route,
    _kde_until,
    _kde_worker,
    _note_typed,
    _pad_send_lock,
    _queue_for_kde,
    _start_kde_locked,
    _touch,
    _typed_until,
    clipboard,
    desktop_failure,
    file_sha256,
    headset_clipboard,
    input_client,
    input_event,
    kdeconnect_packages,
    kdeconnect_stamp,
    num_value,
    pad_events,
    pad_status,
    panel_capture,
    panel_target,
    panels,
    remote_input,
    remote_touch,
    reset_pad_route,
    start_pad,
    touch_event,
    typed_in_kde,
    typing_seconds,
)

UI_KEY = os.environ.get("FRAME_UI_KEY") or "1"
# Voice input (ui/voice-input.js): the bundled speech-to-text code, and the model the
# first use downloads (ui/frame_voice.py), served only once every file is verified.
VOICE_VENDOR = {"/vendor/transformers/transformers.min.js": ("transformers.min.js", "text/javascript; charset=utf-8"),
                "/vendor/transformers/ort-wasm-simd-threaded.mjs": ("ort-wasm-simd-threaded.mjs", "text/javascript; charset=utf-8"),
                "/vendor/transformers/ort-wasm-simd-threaded.wasm": ("ort-wasm-simd-threaded.wasm", "application/wasm")}
VOICE_MODEL_PREFIX = "/voice-model/onnx-community/whisper-tiny/"
FRAMEY_CHECK_LOCK = threading.Lock()
_power = frame_power.Observation()

APPID = re.compile(r"^\d{1,10}$", re.ASCII)
FLATPAK_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*(\.[A-Za-z0-9_-]+){2,}$", re.ASCII)
MAX_UPLOAD = 8 * 1024**3
MAX_JSON = 1024**2
MAX_ARTWORK_JSON = 17 * 1024**2  # 12 MiB image as base64 + JSON envelope

# gamescope writes the PNG asynchronously; wait until its size stops changing.
SCREENSHOT = r"""
set -eu
f=$(mktemp /tmp/frame-ui-XXXXXX.png)
trap 'rm -f "$f"' EXIT
XDG_RUNTIME_DIR=/run/user/$(id -u) WAYLAND_DISPLAY=gamescope-0 gamescopectl screenshot "$f" >/dev/null 2>&1
last=-1
for i in $(seq 1 50); do
  sleep 0.1
  size=$(stat -c %s "$f" 2>/dev/null || echo 0)
  if [ "$size" -gt 0 ] && [ "$size" = "$last" ]; then cat "$f"; exit 0; fi
  last=$size
done
echo "gamescope did not write a screenshot" >&2
exit 1
"""


_backfill = {"running": False, "last": 0.0}
_backfill_lock = threading.Lock()


def backfill_art(apps=(), titles=(), meant=None):
    """Apply art Frame Control couldn't at install time (Steam wasn't running), once Steam is up.

    Only entries marked art_pending at install; it fills empty Steam slots and never replaces art or
    names the user may have customised. Runs in the background, at most once every five minutes."""
    pkgs = [a["package"] for a in apps if a.get("art_pending")]
    gids = [t["id"] for t in titles if t.get("art_pending")]
    def run():
        try:
            frame_android.shortcut_tool("list")  # Steam isn't up: try again on a later listing
            for refresh, key in [(frame_android.refresh_art, p) for p in pkgs] + \
                                [(frame_titles.refresh_art, g) for g in gids]:
                try:
                    refresh(key, fill_only=True)
                except Exception as e:
                    print(f"artwork backfill for {key}: {e}", file=sys.stderr)
        except Exception:
            pass
        finally:
            with _backfill_lock:
                _backfill["running"] = False
    # Listing callers hold working() until this counted worker is registered.
    # Other callers may supply the identity captured with their listing.
    with working(meant):
        with _backfill_lock:
            if not (pkgs or gids) or _backfill["running"] or time.time() - _backfill["last"] < 300:
                return False
            previous = dict(_backfill)
            _backfill.update(running=True, last=time.time())
        try:
            busy_thread(run).start()
        except Exception:
            with _backfill_lock:
                _backfill.update(previous)
            raise
    return True


# ---- actions ---------------------------------------------------------------

def _parse_remote_dict(raw, what="headset"):
    try:
        parsed = json.loads(raw)
    except ValueError as e:
        raise Failure(f"Unexpected answer from the {what}") from e
    if not isinstance(parsed, dict):
        raise Failure(f"Unexpected answer from the {what}")
    return parsed


def _read_status(**options):
    return _parse_remote_dict(ssh("python3 -", stdin=(HERE / "frame_status.py").read_text(encoding="utf-8"),
                                  timeout=20, **options))


def _public_status(sample):
    osr = sample.get("os")
    if isinstance(osr, dict):
        # The headset's hash is for usage statistics only; the page and MCP clients don't get it.
        frame_telemetry.frame_seen(osr.get("build"), osr.get("version"), osr.pop("headset", None),
                                   len(LINK.reg.devices()) if LINK else None)
        frame_report.frame.update(build=osr.get("build"), version=osr.get("version"))
    return sample


def status(_body):
    return _public_status(_read_status())


def attempt_status(device_id, status_id):
    """Read on the requested attempt without borrowing a later attempt's SSH master."""
    link = LINK
    route = link.status_route(device_id, status_id) if link else None
    if not route:
        return {"stale": True}
    alias, opts = route
    command = (*MUX_BASE, "-o", "ControlPath=none", *opts, *SSH_TAIL, alias)
    try:
        sample = _read_status(route=command)
    except Failure:
        if link is LINK and link.status_route(device_id, status_id) == route:
            raise
        return {"stale": True}
    if link is not LINK or link.status_route(device_id, status_id) != route:
        return {"stale": True}
    return {"status_id": status_id, "sample": _public_status(sample)}


def decky(body):
    action = body.get("action")
    if action not in ("install", "update", "remove"):
        raise Failure("Choose install, update, or remove", 400)
    if body.get("acknowledged") is not True:
        raise Failure("Confirm that Decky support on the Frame is experimental", 400)
    return start_job("Decky Loader " + action, lambda: frame_decky.change(ssh, action))


def decky_plugin(body):
    action = body.get('action')
    plugin_id = body.get('id')
    if action not in ('install', 'update', 'remove') or type(plugin_id) is not int or plugin_id <= 0:
        raise Failure('Choose an official store plugin and action', 400)
    if body.get('acknowledged') is not True:
        raise Failure('Confirm that store plugins run code as your Frame user', 400)
    reviewed_hash = body.get('sha256')
    installed_hash = body.get('installedSha256')
    if reviewed_hash is not None and (action == 'remove' or not isinstance(reviewed_hash, str)
                                      or not frame_decky_store.SHA.fullmatch(reviewed_hash)):
        raise Failure('Invalid reviewed store version', 400)
    if installed_hash is not None and (action == 'install' or not isinstance(installed_hash, str)
                                       or not frame_decky_store.SHA.fullmatch(installed_hash)):
        raise Failure('Invalid reviewed installed version', 400)
    request_id = body.get('requestId')
    if request_id is not None and (not isinstance(request_id, str) or
                                   not re.fullmatch(r'[0-9a-f]{32}', request_id)):
        raise Failure('Invalid plugin request ID', 400)
    device = LINK.active_device()['id'] if LINK else FRAME
    return start_job('Decky plugin ' + action,
                     lambda report: frame_decky_store.change(ssh, action, plugin_id, report,
                                                            reviewed_hash=reviewed_hash,
                                                            installed_hash=installed_hash), progress=True,
                     request_id=request_id, request=(device, action, plugin_id, reviewed_hash, installed_hash))


def framey_method_action(body):
    if not HEADSET_RUNTIME and os.environ.get('FRAME_E2E_CONTAINER') != '1':
        raise Failure('Decky plugin panels run in the headset service', 400)
    try:
        return framey_panel.call_method(ssh, body.get('id'), body.get('method'), body.get('args'),
                                        body.get('legacy', False), body.get('receipt'))
    except framey_panel.PanelError as exc:
        raise Failure(str(exc), 400) from exc


def framey_steam_action(body):
    if not HEADSET_RUNTIME and os.environ.get('FRAME_E2E_CONTAINER') != '1':
        raise Failure('Decky plugin panels run in the headset service', 400)
    try:
        return framey_panel.read_steam(ssh, body.get('id'), body.get('method'), body.get('receipt'))
    except framey_panel.PanelError as exc:
        raise Failure(str(exc), 400) from exc


def framey_events_action(body):
    if not HEADSET_RUNTIME and os.environ.get('FRAME_E2E_CONTAINER') != '1':
        raise Failure('Decky plugin panels run in the headset service', 400)
    try:
        return framey_panel.poll_events(ssh, body.get('id'), body.get('session'),
                                       body.get('events'), body.get('cursor', 0), body.get('receipt'))
    except framey_panel.PanelError as exc:
        raise Failure(str(exc), 400) from exc


def framey_running_action(body):
    if not HEADSET_RUNTIME and os.environ.get('FRAME_E2E_CONTAINER') != '1':
        raise Failure('Decky plugin panels run in the headset service', 400)
    try:
        return framey_panel.poll_running(ssh, body.get('id'), body.get('session'),
                                        body.get('active'), body.get('cursor', 0), body.get('receipt'))
    except framey_panel.PanelError as exc:
        raise Failure(str(exc), 400) from exc


def framey_downloads_action(body):
    if not HEADSET_RUNTIME and os.environ.get('FRAME_E2E_CONTAINER') != '1':
        raise Failure('Decky plugin panels run in the headset service', 400)
    try:
        return framey_panel.downloads(ssh, body.get('id'), body.get('session'), body.get('action'),
                                     body.get('appids'), body.get('revision'), body.get('receipt'))
    except framey_panel.PanelError as exc:
        raise Failure(str(exc), 400) from exc


def framey_check_action(body):
    """Record only a live, explicitly started worn-headset check."""
    if not HEADSET_RUNTIME or body.get('kind') not in ('input', 'panel'):
        raise Failure('No headset interaction check is active', 400)
    path = Path.home()/'.local/share/frame-control/headset/worn-check.json'
    with FRAMEY_CHECK_LOCK:
        try:
            state = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            raise Failure('No headset interaction check is active', 409)
        if not isinstance(state, dict):
            raise Failure('No headset interaction check is active', 409)
        started = state.get('started')
        if (not isinstance(state.get('nonce'), str) or isinstance(started, bool)
                or not isinstance(started, (int, float)) or not math.isfinite(started)
                or not 0 <= time.time() - started <= 90):
            raise Failure('The headset interaction check expired', 409)
        state[body['kind']] = {'at':time.time(), 'pluginId':body.get('pluginId') if body['kind']=='panel' else None}
        next_path = path.with_name('worn-check-' + secrets.token_hex(4) + '.next')
        try:
            next_path.write_text(json.dumps(state)+'\n', encoding='utf-8')
            next_path.replace(path)
        finally:
            next_path.unlink(missing_ok=True)
    return {'recorded':True}


def headset_action(body):
    if LOCAL:
        raise Failure("Manage the headset panel from Frame Control on your computer", 400)
    action = body.get("action")
    if action not in ("install", "update", "open", "close", "remove"):
        raise Failure("Choose install, update, open, close, or remove", 400)
    if action in ("install", "update", "remove") and body.get("acknowledged") is not True:
        raise Failure("Confirm the opt-in headset installation or removal", 400)
    return start_job("Headset panel " + action, lambda: frame_headset.change(ssh, action))


HELPER_MISSING = {"helper": "missing"}  # what HELPER_RUN prints when the cached copy isn't complete
# Runs the first of `files` from ~/.cache/frame-control/<name>/<version> with the request,
# first writing any of `files` that aren't there (none: just check they all are). Private,
# and each file written whole or not at all, so a copy cut short is finished by the next call.
HELPER_RUN = """import json, os, pathlib, subprocess, sys
os.umask(0o077)
files = %r
root = pathlib.Path.home() / '.cache/frame-control' / %r / %r
if files:
    root.mkdir(parents=True, exist_ok=True)
for name, source in files.items():
    path = root / name
    if not path.exists():
        tmp = root / (name + '.' + str(os.getpid()))
        tmp.write_text(source)
        tmp.replace(path)
if not all((root / name).is_file() for name in %r):
    print('{"helper": "missing"}')
    sys.exit()
r = subprocess.run([sys.executable, str(root / %r), %r], capture_output=True, text=True)
print(r.stdout, end='')
"""


def run_helper(name, files, body, timeout=65):
    """Run files[0] from a content-addressed, user-only helper bundle on the headset.

    Pages poll some helpers every few seconds, so this runs the copy already on the
    headset and sends the sources only when that version isn't there yet. Only a
    status read is retried after a dropped connection.
    """
    sources = {f: (HERE / f).read_text(encoding="utf-8") for f in files}
    version = hashlib.sha256(json.dumps(sources, sort_keys=True).encode()).hexdigest()[:16]
    retry = body.get("action") == "status"
    for send in ({}, sources):
        out = _parse_remote_dict(ssh("python3 -", stdin=HELPER_RUN % (send, name, version, files, files[0], json.dumps(body)),
                                     timeout=timeout, retry=retry))
        if out != HELPER_MISSING:
            return out
    raise Failure(f"Couldn't copy Frame Control's {name} helper to the headset")


COMFORT_FILES = ("frame_comfort.py", "frame_status.py", "frame_steam.py")
TRAVEL_FILES = ("frame_travel.py", "frame_steam.py")


def comfort(body):
    try:
        frame_comfort.validate(body)
    except ValueError as e:
        raise Failure(str(e), 400)
    # Desktop and phone use the same on-headset state/lock; no listener, service
    # registration or third-party app.
    out = run_helper("comfort", COMFORT_FILES, body)
    if out.get("error") and "active" not in out:
        raise Failure(out["error"], 409)
    return out


PHONE_FILES = ("frame_phone.py", "frame_input_agent.py")


def phone(body):
    """Phone notifications in the headset (frame_phone.py on the Frame). Off until enabled."""
    try:
        body = frame_phone.validate(body)
    except ValueError as e:
        raise Failure(str(e), 400)
    if body["action"] == "enable":
        # The KDE Connect the keyboard and trackpad use: copied over only if the Frame lacks it.
        body["folder"] = InputAgent().deliver(lambda _message: None)
        body["packages"] = [list(p) for p in kdeconnect_packages()]
    out = run_helper("phone", PHONE_FILES, body, timeout=300 if body["action"] == "enable" else 65)
    if out.get("error") and "enabled" not in out:
        raise Failure(out["error"], 409)
    return out


def travel(body):
    """SteamVR's own travel-mode tracking, kept on by one opt-in worker (docs/travel-mode.md)."""
    try:
        frame_travel.validate(body)
    except ValueError as e:
        raise Failure(str(e), 400)
    out = run_helper("travel", TRAVEL_FILES, body)
    if out.get("error") and "on" not in out:
        raise Failure(out["error"], 409)
    return out


def headset_view():
    """Both eyes as SteamVR composites them (see frame_vrshot.py); PNG bytes."""
    # Counts as work: the copy and clean-up must reach the headset that took the capture.
    with working():
        return _headset_view()


def _headset_view():
    # `timeout`: VR_Init can block if SteamVR is restarting.
    out = ssh("timeout 15 python3 -", stdin=(HERE / "frame_vrshot.py").read_text(encoding="utf-8"), timeout=30)
    # SteamVR prints its own notices (e.g. about vrwebhelper) on stdout too, so
    # take the last line that is our result object.
    result = {"error": out.strip() or "no output"}
    for line in out.splitlines():
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict) and ("path" in obj or "error" in obj):
            result = obj
    if "error" in result:
        raise Failure(str(result["error"]))
    path = str(result["path"])
    if not re.fullmatch(r"/tmp/frame-vrcap/shot-\d+-vr\.png", path, re.ASCII):
        raise Failure(f"unexpected capture path {path!r}")
    # Captures show whatever was on screen, so delete even if the copy fails.
    try:
        return ssh(f"cat {path}; rc=$?; rm -f {path}; exit $rc", timeout=20, text=False)
    finally:
        try:
            ssh(f"rm -f {path}", timeout=10)
        except Failure:
            pass  # frame_vrshot.py sweeps leftovers on the next capture


# Screenshots taken in the headset with Steam's shortcut. Steam files each under the app
# it was taken in: userdata/<account>/760/remote/<appid>/screenshots/<file>,
# with a smaller copy in screenshots/thumbnails/. A shot's id is
# "<account>/<appid>/<file>", checked here before it goes near a shell.
SHOT_ROOT = ".local/share/Steam/userdata"
SHOT_ID = re.compile(r"(\d{1,12})/(\d{1,20})/(\d{14}_\d{1,4}\.(?:jpg|png))", re.ASCII)
SHOTS_DIR = Path.home() / "Pictures" / "SteamFrame"
_shots_copy_lock = threading.Lock()
LIST_SHOTS = f"""cd ~/{SHOT_ROOT} 2>/dev/null || exit 0
find . -mindepth 6 -maxdepth 6 -path './*/760/remote/*/screenshots/*' -type f \\
  \\( -name '*.jpg' -o -name '*.png' \\) -printf '%P\\t%s\\t%T@\\n'"""


def shot_path(shot_id, thumb=False):
    m = SHOT_ID.fullmatch(shot_id) if isinstance(shot_id, str) else None
    if not m:
        raise Failure("bad screenshot id", 400)
    return f"{SHOT_ROOT}/{m[1]}/760/remote/{m[2]}/screenshots/{'thumbnails/' if thumb else ''}{m[3]}"


def shot_local_path(shot_id, device_id=None):
    """Keep equal Steam filenames from different headsets/accounts/games separate."""
    m = SHOT_ID.fullmatch(shot_id) if isinstance(shot_id, str) else None
    if not m:
        raise Failure("bad screenshot id", 400)
    identity = device_id if device_id is not None else agent_target()["id"]
    headset = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:12]
    return SHOTS_DIR / f"headset-{headset}" / m[1] / m[2] / m[3]


def list_shots():
    shots = []
    device_id = agent_target()["id"]
    for line in ssh(LIST_SHOTS, timeout=20).splitlines():
        rel, _, rest = line.partition("\t")
        parts = rel.split("/")  # account/760/remote/appid/screenshots/file
        size, _, mtime = rest.partition("\t")
        shot_id = f"{parts[0]}/{parts[3]}/{parts[-1]}" if len(parts) == 6 else ""
        if not SHOT_ID.fullmatch(shot_id) or not (size.isascii() and size.isdigit()):
            continue
        try:
            when = float(mtime)
        except ValueError:
            continue
        if not math.isfinite(when):
            continue
        size_int = int(size)
        local = shot_local_path(shot_id, device_id)
        try:
            saved = local.stat().st_size == size_int
        except OSError:
            saved = False
        shots.append({"id": shot_id, "appid": parts[3], "file": parts[-1], "size": size_int, "time": when,
                      "saved": saved})
    shots.sort(key=lambda s: s["time"], reverse=True)
    return {"shots": shots, "folder": str(SHOTS_DIR)}


def shot_image(query):
    q = parse_qs(query)
    shot_id = (q.get("id") or [""])[0]
    full = shot_path(shot_id)
    if q.get("thumb") == ["1"]:
        # Steam writes the thumbnail a moment after the shot; fall back to the full image.
        thumb = shot_path(shot_id, thumb=True)
        remote = f"if [ -s {thumb} ]; then cat {thumb}; else cat {full}; fi"
    else:
        remote = f"cat {full}"
    ctype = "image/png" if shot_id.endswith(".png") else "image/jpeg"
    return ssh(remote, timeout=30, text=False), ctype


def save_shots(body):
    """Copy screenshots to per-headset/account/game folders without name collisions."""
    ids = body.get("ids")
    if not isinstance(ids, list) or not 0 < len(ids) <= 1000:
        raise Failure("ids must be a list of 1-1000 screenshot ids", 400)
    device_id = agent_target()["id"]
    items = [(shot_path(i), shot_local_path(i, device_id)) for i in ids]
    n = 0
    with _shots_copy_lock:
        todo = [(remote, local) for remote, local in items if not local.exists()]
        if todo:
            SHOTS_DIR.mkdir(parents=True, exist_ok=True)
            ensure_master()
        # scp flattens source paths into one destination directory. Split equal
        # basenames into separate transfers before assigning each file its ID path.
        while todo:
            names, group, rest = set(), [], []
            for item in todo:
                if item[1].name in names:
                    rest.append(item)
                else:
                    names.add(item[1].name)
                    group.append(item)
            todo = rest
            # Stage under the destination filesystem, then move complete files in.
            # -p keeps Steam's screenshot timestamp.
            incoming = Path(tempfile.mkdtemp(prefix=".incoming-", dir=SHOTS_DIR))
            try:
                try:
                    r = _run_retryable_ssh(lambda: ["scp", "-p", *SSH[1:],
                                                    *(f"{FRAME}:{remote}" for remote, _ in group), str(incoming)],
                                           capture_output=True, stdin=subprocess.DEVNULL, text=True,
                                           encoding="utf-8", errors="replace", timeout=300)
                except subprocess.TimeoutExpired:
                    raise Failure("Copying screenshots timed out")
                if r.returncode != 0:
                    raise openssh_failure("scp", r)
                if any(not (incoming / local.name).is_file() for _, local in group):
                    raise Failure("Screenshot copy did not contain every requested file")
                for _, local in group:
                    local.parent.mkdir(parents=True, exist_ok=True)
                    if not local.exists():
                        os.replace(incoming / local.name, local)
                        n += 1
            finally:
                shutil.rmtree(incoming, ignore_errors=True)
    skipped = len(ids) - n
    msg = f"Saved {n} screenshot{'s' * (n != 1)} to ~/Pictures/SteamFrame"
    return {"message": msg + (f" ({skipped} already there)" if skipped else ""), "saved": n}


# Live video of the headset view. SteamVR's steamvr-v4l2cam.service copies the
# headset view (one undistorted 1920x1080 image) into the v4l2loopback device
# /dev/video99. ffmpeg encodes it with x264 (the hardware encoder crashes
# ffmpeg) and the raw H.264 comes back over SSH for the page to decode with
# WebCodecs. An access unit delimiter starts every frame so the page can split
# the stream, and repeated SPS/PPS let it start at any keyframe. ffmpeg runs in
# the background while the shell waits for our stdin to close: when the local
# ssh goes, the channel closes and the shell kills ffmpeg, even one that has
# stopped writing (and so would never get SIGPIPE).
STREAM_DEVICE = "/dev/video99"
STREAM_HEIGHTS = (720, 1080)
STREAM_FPS = (30, 60)
STREAM_STALL = 10  # seconds without video before the stream is dropped
_stream_lock = threading.Lock()
_stream_proc = None


def stream_command(query):
    """The ffmpeg that streams H.264: the headset view, or one panel's own window (src=panel)."""
    q = parse_qs(query)
    try:
        height = int((q.get("h") or ["720"])[0])
        fps = int((q.get("fps") or ["30"])[0])
    except ValueError:
        raise Failure("h and fps must be integers", 400)
    if height not in STREAM_HEIGHTS or fps not in STREAM_FPS:
        raise Failure(f"h must be one of {STREAM_HEIGHTS} and fps one of {STREAM_FPS}", 400)
    rate = 3 if height == 720 else 6  # Mbit/s
    if q.get("src") == ["panel"]:
        # The panel's own pixels (x11grab of its window: gamescope keeps them), fitted
        # to the height asked for. It stays still however the wearer moves their head.
        window, display = panel_target(q)
        return (f"DISPLAY={display} ffmpeg -hide_banner -loglevel error -nostdin -f x11grab -framerate {fps} "
                f"-window_id {window} -i {display} "
                f"-vf \"scale=-2:'trunc(min({height},ih)/2)*2',format=yuv420p\" -c:v libx264 -preset ultrafast "
                f"-tune zerolatency -g {fps * 2} -bf 0 -b:v {rate}M -maxrate {rate}M -bufsize {rate // 2 or 1}M "
                f"-x264-params aud=1:repeat-headers=1 -f h264 - & p=$!; "
                f"exec >&-; cat >/dev/null; kill $p 2>/dev/null; wait $p")
    return (f"[ -e {STREAM_DEVICE} ] || {{ echo 'No headset view device ({STREAM_DEVICE}). Is SteamVR running?' >&2; exit 3; }}; "
            f"ffmpeg -hide_banner -loglevel error -nostdin -f v4l2 -video_size 1920x1080 -i {STREAM_DEVICE} "
            f"-vf fps={fps},scale=-2:{height},format=yuv420p -c:v libx264 -preset ultrafast -tune zerolatency "
            f"-g {fps * 2} -bf 0 -b:v {rate}M -maxrate {rate}M -bufsize {rate // 2 or 1}M "
            f"-x264-params aud=1:repeat-headers=1 -f h264 - & p=$!; "
            f"exec >&-; cat >/dev/null; kill $p 2>/dev/null; wait $p")


# Recordings of the headset view with its sound, and Steam's own clips, saved as .mp4
# in ~/Videos/SteamFrame (frame_clips.py has the commands and the Frame-side half).


def _record_channel(command, stderr):
    ensure_master()
    proc = subprocess.Popen([*SSH, FRAME, command], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr)
    _live_tunnels.add(proc)  # killed if the server stops: the Frame then finishes the file
    return proc


recorder = frame_clips.Recorder(_record_channel, lambda cmd, timeout: ssh(cmd, timeout=timeout), fetch_file,
                                lambda fn: busy_thread(fn).start(), release=lambda proc: _live_tunnels.discard(proc))


def _headset_record_run(command, timeout):
    try:
        result = subprocess.run(['bash', '-c', command], capture_output=True, text=True,
                                encoding='utf-8', errors='replace',
                                stdin=subprocess.DEVNULL, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise frame_clips.ClipError(f'Recording command failed: {exc}') from exc
    if result.returncode:
        raise frame_clips.ClipError((result.stderr or result.stdout).strip()[-600:] or 'Recording command failed')
    return result.stdout


def _headset_record_channel(command, stderr):
    return subprocess.Popen(['bash', '-c', command], stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=stderr, start_new_session=True)


def _headset_record_fetch(relative, target):
    source = Path.home() / relative
    if source.parent != Path.home() / '.cache/frame-control/headset-video' or not source.is_file() or source.is_symlink():
        raise frame_clips.ClipError('The headset recording file is missing')
    shutil.copyfile(source, target)


headset_recorder = frame_clips.Recorder(
    _headset_record_channel, _headset_record_run, _headset_record_fetch,
    lambda fn: busy_thread(fn).start(), folder=Path.home() / 'Videos/FrameControl',
    work='.cache/frame-control/headset-video', destination_label='~/Videos/FrameControl') if HEADSET_RUNTIME else None


def _clips_here():
    if LOCAL:
        raise Failure("Recordings are saved to a computer: use Frame Control on your computer", 400)


def record(body):
    """{"action": "start"|"stop"}: record what the headset shows, with its sound."""
    if not HEADSET_RUNTIME:
        _clips_here()
    action = body.get("action")
    if action not in ("start", "stop"):
        raise Failure("action must be start or stop", 400)
    try:
        owned_recorder = headset_recorder if HEADSET_RUNTIME else recorder
        return owned_recorder.start() if action == "start" else owned_recorder.stop()
    except frame_clips.ClipError as e:
        raise Failure(str(e), e.status)


_phone_screen = None
_phone_lock = threading.Lock()


def headset_phone_screen(body):
    global _phone_screen
    if not HEADSET_RUNTIME or UI_KEY == '1':
        raise Failure('Phone screen is available only in the local VR panel.', 403)
    with _phone_lock:
        if _phone_screen is None:
            import frame_phone_screen
            _phone_screen = frame_phone_screen.Receiver()
    try:
        return _phone_screen.action(body)
    except ValueError as exc:
        raise Failure(str(exc), 400) from None


_cast = None
_cast_lock = threading.Lock()


def headset_cast(body):
    global _cast
    if not HEADSET_RUNTIME:
        raise Failure("Wireless display is available only in the local VR panel.", 403)
    with _cast_lock:
        if _cast is None:
            # The panel checks this at cold start alongside Decky and games.
            # No session can exist in this server before the first Start.
            if body.get("action") in ("status", "stop"):
                return {"state": "off"}
            import frame_miracast_headset
            _cast = frame_miracast_headset.Receiver()
    try:
        return _cast.action(body)
    except ValueError as exc:
        raise Failure(str(exc), 400) from exc
    except (OSError, frame_macview.MacViewError, subprocess.SubprocessError) as exc:
        raise Failure("Could not reach the wireless display helper. Stop and try again.", 409) from exc


def headset_calls(body):
    if not HEADSET_RUNTIME:
        raise Failure("Phone calls require the local VR panel.", 403)
    from frame_phone_calls import controller
    return controller.action(body)


def headset_quick(body):
    """Narrow actions for the local SteamVR panel, never exposed to the phone server."""
    if not HEADSET_RUNTIME:
        raise Failure('Headset quick actions require the local VR panel', 400)
    action = body.get('action')
    if action == 'game-mode':
        try:
            frame_panels.focus('valve.steam.gamepadui.main')
        except frame_panels.PanelError as error:
            raise Failure(str(error), 502) from error
        return {'message':'Asked SteamVR to show the Game Mode dashboard.'}
    if action == 'screenshot':
        data = headset_view()
        folder = Path.home() / 'Pictures/FrameControl'
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        name = time.strftime('frame-%Y%m%d-%H%M%S-') + secrets.token_hex(3) + '.png'
        path = folder / name
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'wb') as file:
            file.write(data)
        return {'message': f'Saved ~/Pictures/FrameControl/{name}. A sleeping headset may capture a dark frame.',
                'file': str(path)}
    raise Failure('Choose Game Mode or screenshot', 400)


def _clips_frame(args, timeout):
    return steam_frame(*args, timeout=timeout, script="frame_clips.py")


def list_clips():
    _clips_here()
    try:
        device = agent_target()["id"]
        with working(device):
            return frame_clips.list_clips(_clips_frame, device_id=device)
    except frame_clips.ClipError as e:
        raise Failure(str(e), e.status)


def export_clip(body):
    """{"id"}: stitch one of Steam's recordings on the Frame and copy the .mp4 here (a job)."""
    _clips_here()
    clip_id = body.get("id")
    name = frame_clips.export_name(clip_id)  # ValueError, so 400, for a bad id
    device = agent_target()["id"]

    def work():
        try:
            with working(device):
                return frame_clips.export_clip(clip_id, _clips_frame, lambda cmd, timeout: ssh(cmd, timeout=timeout),
                                               fetch_file, device_id=device)
        except frame_clips.ClipError as e:
            raise Failure(str(e), e.status)
    return start_job(f"Export {name}", work)


# Copying new screenshots and clips here on their own (frame_autosync.py). Each copy
# counts as work on the headset it was listed on, so a switch can't send it elsewhere.

def _sync_device():
    if not LINK or LINK.snapshot().get("phase") != "connected":
        return None
    return LINK.active_device().get("id")


def _sync_shots(device, ids):
    with working(device):
        return save_shots({"ids": ids})


def _sync_clip(device, clip_id):
    with working(device):
        return frame_clips.export_clip(clip_id, _clips_frame, lambda cmd, timeout: ssh(cmd, timeout=timeout),
                                       fetch_file, device_id=device)


def _sync_list(listing):
    def run(device):
        with working(device):
            return listing()
    return run


_stop_sync = threading.Event()
autosync = frame_autosync.AutoSync(_sync_list(list_shots), _sync_shots, _sync_list(list_clips), _sync_clip,
                                   _sync_device, lambda: _work[0] > 0, offline=lambda e: unreachable(str(e)),
                                   shots_folder=SHOTS_DIR, clips_folder=frame_clips.VIDEOS_DIR)


def auto_sync(body):
    """{"action": "settings", "screenshots", "clips"} | {"action": "now"} | {"action": "resume"}."""
    _clips_here()
    action = body.get("action")
    if action == "settings":
        return autosync.update({k: body[k] for k in ("screenshots", "clips") if isinstance(body.get(k), bool)})
    if action == "now":
        if not _sync_device():
            raise Failure("Connect a headset first", 409)
        return dict(autosync.copy_all(), message="Copying everything that isn't on this computer yet…")
    if action == "resume":
        return dict(autosync.resume(), message="Copying again")
    raise Failure("action must be settings, now or resume", 400)


def launch(body):
    appid = str(body.get("appid", ""))
    if not APPID.fullmatch(appid):
        raise Failure("bad appid", 400)
    ssh(f"steam steam://rungameid/{appid} >/dev/null 2>&1 &")
    return {"message": f"Launching {appid}"}


def steam_frame(*args, timeout=40, script="frame_steam.py", source=None):
    """Run frame_steam.py (it drives the Steam client), or another on-Frame
    helper with the same JSON contract, on the Frame and return its JSON."""
    try:
        out = ssh("python3 - " + " ".join(map(shlex.quote, args)),
                  stdin=source or (HERE / script).read_text(encoding="utf-8"), timeout=timeout)
    except Failure as e:
        # The helper prints {"error": ...} on stdout when it fails, but ssh()
        # reports stderr instead if there was any, so look in both.
        for line in [*reversed(getattr(e, "stdout", "").splitlines()), *reversed(str(e).splitlines())]:
            try:
                parsed = json.loads(line)
                if isinstance(parsed, dict) and isinstance(parsed.get("error"), str) and parsed["error"]:
                    raise Failure(parsed["error"]) from None
            except (ValueError, KeyError, TypeError):
                continue
        raise
    try:
        data = json.loads(out)
    except ValueError:
        raise Failure("Unexpected response from Frame", 502) from None
    if not isinstance(data, dict):
        raise Failure("Unexpected response from Frame", 502)
    return data


def running_frame(*args, timeout=40):
    """frame_running.py on the Frame, with frame_steam.py (its DevTools client) as a module."""
    source = ("import sys, types\nm = types.ModuleType('frame_steam'); sys.modules['frame_steam'] = m\n"
              f"exec({(HERE / 'frame_steam.py').read_text(encoding='utf-8')!r}, m.__dict__)\n"
              + (HERE / "frame_running.py").read_text(encoding="utf-8"))
    return steam_frame(*args, timeout=timeout, source=source)


def running_games():
    games = running_frame("list")["running"]
    return {"running": games, "message": None if games else "Nothing is running on the Frame"}


def force_quit(body):
    """Quit a running game: Steam's own terminate, then its processes (frame_running.py).
    An Android app's Lepton container is stopped the way the Apps tab's Stop does."""
    appid = str(body.get("appid", ""))
    if body.get("action") != "quit":
        raise Failure("action must be quit", 400)
    if not APPID.fullmatch(appid):
        raise Failure("bad appid", 400)
    app = next((a for a in running_frame("list")["running"] if str(a.get("appid")) == appid), None)
    if not app:
        raise Failure("That game isn't running any more", 409)
    stopped = False
    if app.get("kind") == "android" and app.get("package"):
        ensure_master()
        try:
            frame_android.stop(app["package"])
            stopped = True
        except frame_android.FrameError:
            pass  # the process fallback below still runs
    res = running_frame("quit", appid, timeout=60)
    if res.get("method") == "gone":
        res["message"] = f"{'Stopped' if stopped else 'Quit'} {app['name']}"
    return dict(res, appid=int(appid), name=app["name"])


def steam(body):
    """Steam games: install an owned game, or open its store page in the headset."""
    appid, action = str(body.get("appid", "")), body.get("action")
    if not APPID.fullmatch(appid):
        raise Failure("bad appid", 400)
    if action not in ("install", "store"):
        raise Failure("action must be install or store", 400)
    if action == "store":
        return steam_frame(action, appid)
    # Starts Steam's download; Steam reports the rest in the headset.
    try:
        res = steam_frame(action, appid)
    except Failure as e:
        frame_telemetry.install_finished("steam", False, error=e, steam_appid=appid)
        raise
    frame_telemetry.install_finished("steam", True, steam_appid=appid)
    return res


def vr(body):
    try:
        action = frame_vr.validate(body)
    except ValueError as e:
        raise Failure(str(e), 400)
    sources = {name: (HERE / (name + '.py')).read_text(encoding='utf-8') for name in ('frame_status', 'frame_vr')}
    script = "import sys, types, json, os\n"
    for name, source in sources.items():
        script += f"m = types.ModuleType({name!r}); sys.modules[{name!r}] = m\nexec({source!r}, m.__dict__)\n"
    # Only the optional HUD needs files: its terminal child survives this SSH call.
    if action == 'hud-start':
        script += "m.ROOT.mkdir(parents=True, exist_ok=True, mode=0o700)\n"
        for name, source in sources.items():
            script += f"p = m.ROOT / {name + '.py'!r}; t = p.with_suffix('.' + str(os.getpid()) + '.tmp')\nt.write_text({source!r}, encoding='utf-8'); os.replace(t, p)\n"
    script += f"try:\n print(json.dumps(m.dispatch({body!r})))\nexcept Exception as e:\n print(json.dumps({{'error': str(e)}}))\n"
    try:
        result = json.loads(ssh('python3 -', stdin=script, timeout=20))
    except ValueError:
        raise Failure('Unexpected response from Frame', 502) from None
    if not isinstance(result, dict):
        raise Failure('Unexpected response from Frame', 502)
    if result.get('error'):
        raise Failure(str(result['error']))
    return result


# Downloads are about 20 MB; starting waits for the game, the injection and SteamVR.
MOD_TIMEOUT = {"status": 40, "install": 600, "start": 900, "uninstall": 60}


def mods(body):
    """UEVR for one installed Unreal game: status, install, start (inject) or uninstall."""
    appid, action = str(body.get("appid", "")), body.get("action")
    if not APPID.fullmatch(appid):
        raise Failure("bad appid", 400)
    if action not in MOD_TIMEOUT:
        raise Failure("action must be " + ", ".join(MOD_TIMEOUT), 400)
    return steam_frame(action, appid, timeout=MOD_TIMEOUT[action], script="frame_mods.py")


def steam_search(query, view="search"):
    q = parse_qs(query, keep_blank_values=True)
    cc = (q.get("cc") or [""])[0].upper()
    if not re.fullmatch(r"[A-Z]{2}", cc):
        raise Failure("cc must be a two-letter country code", 400)
    appid = (q.get("appid") or [""])[0]
    if view == "details" and not APPID.fullmatch(appid):
        raise Failure("bad appid", 400)
    try:
        if view == "details":
            return {"game": frame_store.details(int(appid), cc)}
        if view == "browse":
            return {"results": frame_store.browse(cc)}
        start = (q.get("start") or ["0"])[0]
        item_type = (q.get("type") or ["all"])[0]
        sort = (q.get("sort") or ["relevance"])[0]
        vr = (q.get("vr") or ["all"])[0]
        price = (q.get("price") or ["any"])[0]
        discount = (q.get("discount") or ["0"])[0]
        tags = (q.get("tags") or [""])[0]
        hidef2p = (q.get("hidef2p") or ["0"])[0]
        if (not start.isascii() or not start.isdigit() or len(start) > 7 or int(start) > 1000000
                or item_type not in frame_store.SEARCH_TYPES or sort not in frame_store.SEARCH_SORTS
                or vr not in frame_store.SEARCH_VR or price not in frame_store.SEARCH_PRICES
                or discount not in ("0", "1") or not frame_store.valid_search_tags(tags) or hidef2p not in ("0", "1")
                or set(q) - {"q", "cc", "start", "type", "sort", "vr", "price", "discount", "tags", "hidef2p"}
                or any(len(values) != 1 for values in q.values())):
            raise Failure("Invalid Steam search options", 400)
        return frame_store.search((q.get("q") or [""])[0], cc, int(start), item_type, sort, vr, price, discount == "1", tags, hidef2p == "1")
    except (OSError, ValueError, TypeError, AttributeError, http.client.HTTPException) as e:
        raise Failure(f"Steam store request failed: {e}")


def set_volume(body):
    # Validate everything before touching the headset.
    level = None
    if "level" in body:
        value = body["level"]
        if type(value) not in (int, float) or not 0 <= value <= 1:
            raise Failure("level must be 0..1", 400)
        level = float(value)
    if not body or set(body) - {"level", "muted"}:
        raise Failure("Provide level or muted", 400)
    if "muted" in body and type(body["muted"]) is not bool:
        raise Failure("muted must be true or false", 400)
    if "muted" in body:
        ssh(f"wpctl set-mute @DEFAULT_AUDIO_SINK@ {1 if body['muted'] else 0}")
    if level is not None:
        ssh(f"wpctl set-volume @DEFAULT_AUDIO_SINK@ {level:.2f}")
    return {"message": "Volume updated"}


def licenses():
    """The notices and licence texts for what Frame Control ships (the About dialog)."""
    found = [("Third-party notices", HERE.parent / "THIRD_PARTY_NOTICES.md"), ("KDE Connect for the Frame", KDECONNECT / "NOTICE.md"),
             ("Frame Control (MIT)", HERE.parent / "LICENSE")]
    found += [(f"{p.parent.name}: {p.stem}", p) for p in sorted((KDECONNECT / "LICENSES").glob("*/*.txt"))]
    notices = []
    for title, path in found:
        try:
            notices.append({"title": title, "text": path.read_text(encoding="utf-8", errors="replace")})
        except OSError:
            pass
    return notices


FLATHUB_REPO_URL = "https://dl.flathub.org/repo/flathub.flatpakrepo"
FLATPAK_NO_MATCH = re.compile(r"(?i)Nothing matches .+ in remote|No remote refs found")
FLATPAK_ALTERNATIVES = {
    "com.discordapp.Discord": "Try Vesktop (dev.vencord.Vesktop), Discord in Chromium/Firefox, or the Discord Android APK.",
    "tv.plex.PlexHTPC": "Try Plex in Chromium/Firefox, the Plex Android APK, Jellyfin Desktop (org.jellyfin.JellyfinDesktop), or FramePlayerX.",
    "tv.plex.PlexDesktop": "Try Plex in Chromium/Firefox, the Plex Android APK, Jellyfin Desktop (org.jellyfin.JellyfinDesktop), or FramePlayerX.",
    "com.spotify.Client": "Try Spotify in Chromium/Firefox (open.spotify.com) or the Spotify Android APK.",
    "com.google.Chrome": "Try Chromium (org.chromium.Chromium) or Firefox (org.mozilla.firefox).",
    "com.microsoft.Edge": "Try Chromium (org.chromium.Chromium) or Firefox (org.mozilla.firefox).",
    "com.obsproject.Studio": "Try Steam's built-in Game Recording or Frame Control's capture tools.",
    "com.slack.Slack": "Try Slack in Chromium/Firefox or the Slack Android APK.",
    "us.zoom.Zoom": "Try Zoom in Chromium/Firefox or the Zoom Android APK.",
    "com.valvesoftware.Steam": "Steam is already built into SteamOS on the Frame.",
}
# Verified x86_64-only on Flathub; used only as a fallback classifier when remote-info is inconclusive
# and `flatpak install` subsequently fails with a missing-ref error.
FLATPAK_KNOWN_X86_64_ONLY = frozenset((
    "com.discordapp.Discord",
    "tv.plex.PlexHTPC",
    "tv.plex.PlexDesktop",
    "com.spotify.Client",
    "com.microsoft.Edge",
    "com.obsproject.Studio",
    "com.slack.Slack",
    "us.zoom.Zoom",
    "com.valvesoftware.Steam",
))


def flatpak_arm64_unsupported_message(app):
    """Plain-language guidance when a Flathub app only publishes x86_64 builds."""
    alt = FLATPAK_ALTERNATIVES.get(
        app,
        "Try an ARM64 Flatpak, web app in Chromium/Firefox, or Android APK instead.",
    )
    return (
        f"{app} has no ARM64 (aarch64) Linux build on Flathub (x86_64 only), "
        f"so it can't be installed on the Steam Frame. {alt}"
    )


def _flatpak_check_arm64(app):
    """Check Flathub on the headset for an aarch64 build.

    Returns 'aarch64', 'x86_64_only', or 'unknown'. Raises Failure if the headset is unreachable
    or ensuring the user Flathub remote fails.
    """
    if not FLATPAK_ID.fullmatch(app):
        raise Failure("bad Flatpak app ID", 400)
    q = shlex.quote(app)
    # Per-user, so it survives SteamOS updates and needs no sudo (as install-apps.sh).
    # Bound each remote-info probe on the headset so slow Flathub metadata never looks like an SSH timeout.
    cmd = (
        f"flatpak remote-add --user --if-not-exists flathub {shlex.quote(FLATHUB_REPO_URL)} && "
        f"if timeout 15 flatpak remote-info --user --arch=aarch64 flathub {q} >/dev/null 2>&1; then "
        "printf 'FRAME_FLATPAK_CHECK=aarch64\\n'; "
        f"elif timeout 15 flatpak remote-info --user --arch=x86_64 flathub {q} >/dev/null 2>&1; then "
        "printf 'FRAME_FLATPAK_CHECK=x86_64_only\\n'; "
        "else "
        "printf 'FRAME_FLATPAK_CHECK=unknown\\n'; "
        "fi"
    )
    out = ssh(cmd, timeout=45)
    for line in out.splitlines():
        token = line.strip()
        if token == "FRAME_FLATPAK_CHECK=aarch64":
            return "aarch64"
        if token == "FRAME_FLATPAK_CHECK=x86_64_only":
            return "x86_64_only"
    return "unknown"


def flatpak(body):
    app, action = str(body.get("id", "")), body.get("action")
    if not FLATPAK_ID.fullmatch(app):
        raise Failure("bad Flatpak app ID", 400)
    if action == "install":
        def work():
            start = time.time()
            try:
                arch_status = _flatpak_check_arm64(app)
                if arch_status == "x86_64_only":
                    raise Failure(flatpak_arm64_unsupported_message(app), 400)
                try:
                    ssh(f"flatpak install --user -y --noninteractive flathub {shlex.quote(app)}", timeout=1800)
                except Failure as install_err:
                    if (arch_status == "unknown"
                            and app in FLATPAK_KNOWN_X86_64_ONLY
                            and FLATPAK_NO_MATCH.search(str(install_err))):
                        raise Failure(flatpak_arm64_unsupported_message(app), 400) from None
                    raise
            except Failure as e:
                frame_telemetry.install_finished("flatpak", False, time.time() - start, e, flatpak_id=app)
                raise
            frame_telemetry.install_finished("flatpak", True, time.time() - start, flatpak_id=app)
            return {"message": f"Installed {app}"}
        return start_job(f"Install {app}", work)
    if action == "uninstall":
        out = ssh(f"flatpak uninstall --user -y -- {shlex.quote(app)}", timeout=300)
        return {"message": strip_ansi(out).strip() or f"Removed {app}"}
    raise Failure("action must be install or uninstall", 400)


def power(what, password):
    """Sleep, restart or shut down from the Frame itself: sudo takes the Developer Mode password on stdin."""
    if not isinstance(password, str) or not password or "\n" in password or "\r" in password:
        raise Failure("enter the Developer Mode password", 400)
    try:
        r = subprocess.run(["sudo", "-S", "-k", "-p", "", "systemctl", what], input=password + "\n",
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
    except subprocess.TimeoutExpired:
        raise Failure(f"systemctl {what} didn't answer")
    except OSError as exc:
        raise Failure(f"systemctl {what} failed: {exc}") from exc
    if r.returncode != 0:
        err = r.stderr.strip()
        raise Failure("that password wasn't accepted" if "incorrect password" in err or "Sorry" in err
                      else err or f"systemctl {what} failed", 400)
    return {"message": {"suspend": "Going to sleep", "reboot": "Restarting", "poweroff": "Shutting down"}[what]}


def open_thing(body):
    what = body.get("what")
    if LOCAL:
        # Terminals, Steam Link and remote desktop open on the phone (its app does
        # that); what's left here is power, with the password the page asked for.
        if what in ("reboot", "poweroff", "suspend"):
            return power(what, body.get("password"))
        raise Failure("open that from the app", 400)
    # The headset and address in use, as every other command gets them (one snapshot).
    with _route_lock:
        alias, opts = LINK.named_route() if LINK else (FRAME, list(HOST_OPTS))
    host = next((o.split("=", 1)[1].replace("%%", "%") for o in opts if o.startswith("HostName=")), None)
    if what in ("terminal", "reboot", "poweroff", "suspend", "rdp", "sftp") and host and host.endswith(".invalid"):
        raise Failure("No headset address to use: add one on the Devices tab", 400)
    try:
        if what == "terminal":
            return {"message": f"Opened an SSH session in {terminal(['ssh', *opts, alias])}"}
        if what in ("reboot", "poweroff", "suspend"):
            # logind answers "challenge" over SSH, so sudo (and the password) is needed.
            where = terminal(["ssh", "-t", *opts, alias, "sudo", "systemctl", what])
            return {"message": f"Confirm with the Developer Mode password in {where} to {what}"}
        if what == "steamlink":
            return {"message": frame_host.open_steam_link()}
        if what == "rdp":
            return {"message": frame_host.open_rdp(alias, host)}
        if what == "sftp":
            return {"message": f"Opened an SFTP session in {terminal(['sftp', *opts, alias])}"}
        if what == "shots":
            SHOTS_DIR.mkdir(parents=True, exist_ok=True)
            frame_host.open_path(SHOTS_DIR)
            return {"message": f"Opened {SHOTS_DIR} in {frame_host.FILE_MANAGER}"}
        if what == "videos":
            frame_clips.VIDEOS_DIR.mkdir(parents=True, exist_ok=True)
            frame_host.open_path(frame_clips.VIDEOS_DIR)
            return {"message": f"Opened {frame_clips.VIDEOS_DIR} in {frame_host.FILE_MANAGER}"}
        if what == "shot":
            saved = shot_local_path(body.get("id"))
            if not saved.exists():
                raise Failure("That screenshot isn't saved on this computer yet", 404)
            frame_host.reveal_path(saved)
            return {"message": f"Showed {saved.name} in {frame_host.FILE_MANAGER}"}
    except (frame_host.Unreachable, frame_host.MissingRdpClient) as e:
        raise Failure(str(e), 400)  # a prerequisite to fix, not an unexpected failure
    except frame_host.HostError as e:
        raise Failure(str(e), 500)
    raise Failure("unknown target", 400)


def apk_versions(query):
    args = parse_qs(query, keep_blank_values=True)
    packages, codes = args.get('package', []), args.get('code', [])
    if len(packages) != 1 or not frame_android.PKG_RE.fullmatch(packages[0]):
        raise Failure('invalid Android package id', 400)
    if codes and (len(codes) != 1 or not re.fullmatch(r'[0-9]{1,19}', codes[0])):
        raise Failure('invalid version code', 400)
    return frame_apk_versions.alternatives(packages[0], int(codes[0]) if codes else None)


def android(body):
    """Android apps, each in its own persistent Lepton instance (frame_android.py)."""
    action, pkg = body.get("action"), str(body.get("package", ""))
    ensure_master()
    try:
        if action == "install":
            url = body.get("url")
            if not url:
                frame_catalog.app(pkg)  # an unknown package fails now, not in the background

            def work():
                m = frame_apk_versions.install(pkg, url) if url else frame_catalog.install(pkg)
                message = f"Installed {m['label']}. It's in the Steam library; launching it opens its own panel."
                return {"message": f"{message} {frame_android.layer_note(m)}".strip(), "app": m}
            return queue_job(f"Install {pkg}", work)
        if action == "refresh-art":
            if not pkg and not body.get("all"):
                raise Failure('choose a package or all apps', 400)
            if not body.get('all'):
                return start_job('Refresh Steam artwork', lambda: {'apps': [frame_android.refresh_art(pkg)]})
            # Everything Frame Control sideloaded: Android apps and devkit titles.
            return start_job('Refresh Steam artwork', lambda: {
                'apps': frame_android.refresh_art(), 'titles': frame_titles.refresh_art()})
        if action in ("launch", "stop"):
            m = getattr(frame_android, action)(pkg)
            return {"message": f"{'Launching' if action == 'launch' else 'Stopped'} {m['label']}"}
        if action == "remove":
            m = frame_android.remove(pkg, keep_data=bool(body.get("keepData")))
            return {"message": f"Removed {m['label']}"}
        if action == "probe":
            r = frame_catalog.probe_and_report(pkg)
            word = {"runs": "runs", "crashes": "crashed", "instance_failed": "didn't start"}.get(r["result"], r["result"])
            return {"message": f"{pkg} {word}" + (f": {r['detail']}" if r.get("detail") else ""), "probe": r}
        if action == "report":
            # Any APK, not only catalogue or installed ones: package, did it work, how it was run.
            r = frame_catalog.add_report(pkg, body.get("version"), rating=body.get("rating"),
                                         notes=str(body.get("notes") or ""),
                                         runtime=body.get("runtime") or "instance",
                                         label=body.get("label"), source=body.get("source"))
            name = r.get("label") or pkg
            where = ("" if frame_catalog.compat_db.shared() else
                     " and shared it" if frame_telemetry.enabled("compat") else " on this computer")
            return {"message": f"Saved your report for {name}{where}", "report": r}
    except frame_android.FrameError as e:
        raise Failure(str(e)) from e  # from e: keeps frame_host.link_failure's mark for diagnostics
    raise Failure("unknown action", 400)


# ---- Universal reference import for externally sideloaded apps --------------

server_ssh.register_route_hook(frame_existing.clear_scans)


def _active_device_id():
    if LINK:
        dev = LINK.active_device()
        if isinstance(dev, dict) and dev.get("id"):
            return dev["id"]
    return FRAME


def imported_list(query=""):
    refresh = parse_qs(query).get("refresh") == ["1"]
    dev_id = _active_device_id()
    if refresh or frame_existing.needs_headset_lookup(device_id=dev_id):
        ensure_master()
    try:
        return frame_existing.list_imported(device_id=dev_id, force_probe=refresh)
    except frame_existing.ConflictError as e:
        raise Failure(str(e), 409) from e
    except frame_existing.NotFoundError as e:
        raise Failure(str(e), 404) from e
    except frame_android.FrameError as e:
        raise Failure(str(e)) from e


def imported_action(body):
    """Discover, reference-import, refresh, safely open, or forget externally sideloaded apps."""
    action = body.get("action")
    if action not in ("scan", "import", "refresh", "launch", "remove"):
        raise Failure("action must be scan, import, refresh, launch or remove", 400)
    if action == "import":
        scan_token = body.get("scan_token")
        ids = body.get("ids")
        if not isinstance(scan_token, str) or not scan_token.strip():
            raise Failure("Scan this Frame first before importing.", 400)
        if not isinstance(ids, list) or not ids:
            raise Failure("Select at least one app to import.", 400)
        if len(ids) > 200 or not all(isinstance(i, str) and frame_existing.IMPORT_ID_RE.fullmatch(i) for i in ids):
            raise Failure("Invalid imported app selection.", 400)
    elif action in ("launch", "remove"):
        item_id = body.get("id")
        if not isinstance(item_id, str) or not frame_existing.IMPORT_ID_RE.fullmatch(item_id):
            raise Failure("Invalid imported app ID.", 400)

    ensure_master()
    dev_id = _active_device_id()
    try:
        if action == "scan":
            return frame_existing.scan(device_id=dev_id)
        if action == "import":
            return frame_existing.import_selected(body["scan_token"], body["ids"], device_id=dev_id)
        if action == "refresh":
            return frame_existing.list_imported(device_id=dev_id, force_probe=True)
        if action == "launch":
            return frame_existing.launch_imported(body["id"], device_id=dev_id)
        return frame_existing.remove_reference(body["id"], device_id=dev_id)
    except frame_existing.ConflictError as e:
        raise Failure(str(e), 409) from e
    except frame_existing.NotFoundError as e:
        raise Failure(str(e), 404) from e
    except frame_android.FrameError as e:
        raise Failure(str(e)) from e


# ---- Import from my Quest (frame_quest.py, docs/quest-import.md) --------------

QUEST_ON_FRAME = "Import from my Quest runs on your computer, with the Quest plugged into it by USB."
QUEST_SERIAL = re.compile(r"^[A-Za-z0-9._:\[\]-]{1,128}$")


def quest_serial(value):
    if value in (None, ""):
        return None
    if not isinstance(value, str) or not QUEST_SERIAL.fullmatch(value):
        raise Failure("invalid Quest serial", 400)
    return value


def quest_status(query):
    """The Quest on this computer's USB (or what to do), and the apps on it."""
    if LOCAL:
        return {"quest": None, "devices": [], "guidance": QUEST_ON_FRAME, "apps": []}
    try:
        return frame_quest.status(quest_serial((parse_qs(query).get("serial") or [None])[0]))
    except frame_android.FrameError as e:
        raise Failure(str(e)) from e


def quest(body):
    """{"action": "import", "package", "serial"?, "data"?}: a background job with progress."""
    if LOCAL:
        raise Failure(QUEST_ON_FRAME, 400)
    if body.get("action") != "import":
        raise Failure("unknown action", 400)
    pkg = str(body.get("package", ""))
    if not frame_android.PKG_RE.fullmatch(pkg):
        raise Failure("invalid Android package id", 400)
    serial, data, older = quest_serial(body.get("serial")), body.get("data", False), body.get("allowDowngrade", False)
    if type(data) is not bool or type(older) is not bool:
        raise Failure("data and allowDowngrade must be true or false", 400)
    ensure_master()
    return queue_job(f"Import {pkg} from Quest",
                     lambda report: frame_quest.import_game(pkg, serial, data=data, progress=report,
                                                            allow_downgrade=older), progress=True)


# ---- My Meta library, Experimental (frame_meta.py, docs/meta-library.md) ------
#
# Never echoes the token: answers come from frame_meta.status() and _public(), and every
# error passes through frame_meta.redact().

META_APP_ID = re.compile(r"^[0-9]{1,25}$")


def _meta_failure(e):
    if isinstance(e, frame_meta.SignInCancelled):
        return Failure(frame_meta.redact(e, 600), 409)
    status = 400 if isinstance(e, frame_meta.TokenRejected) or "token" in str(e).lower() else 502
    return Failure(frame_meta.redact(e, 600), status)


def meta_sharing():
    """Whether test results reach the shared compatibility database (Privacy settings)."""
    blocked = frame_telemetry.blocked()
    return {"shared": bool(frame_catalog.compat_db.shared() or frame_telemetry.enabled("compat")),
            "blocked": blocked or None}


def meta_status(query):
    """The connected account (never its token) and, with library=1, the Quest games it owns
    with any community verdicts."""
    q = parse_qs(query)
    out = dict(frame_meta.status(), sharing=meta_sharing())
    if out["connected"] and q.get("library") == ["1"]:
        try:
            apps = frame_meta.with_verdicts(frame_meta.library(refresh=q.get("refresh") == ["1"]))
            out["apps"] = [frame_meta._public(a) for a in apps]
        except frame_android.FrameError as e:
            raise _meta_failure(e) from None
    return out


def meta(body):
    """{"action": "connect", "token", "acknowledged": true, "attempt"?} | {"action": "disconnect"} |
    {"action": "cancel-signin", "attempt"} |
    {"action": "install", "app", "test"?, "allowDowngrade"?} | {"action": "test", "package"}."""
    action = body.get("action")
    try:
        if action == "connect":
            if body.get("acknowledged") is not True:
                raise Failure("My Meta library is experimental: tick that you understand the warning first", 400)
            if not isinstance(body.get("token"), str):
                raise Failure("paste your Meta access token", 400)
            attempt = body.get("attempt")
            if attempt is not None and not (isinstance(attempt, str) and frame_meta.SIGNIN_ATTEMPT.fullmatch(attempt)):
                raise Failure("invalid sign-in attempt id", 400)
            return dict(frame_meta.connect(body["token"], attempt=attempt), sharing=meta_sharing(),
                        message="Connected your Meta account (Experimental)")
        if action == "cancel-signin":
            attempt = body.get("attempt")
            if not (isinstance(attempt, str) and frame_meta.SIGNIN_ATTEMPT.fullmatch(attempt)):
                raise Failure("invalid sign-in attempt id", 400)
            return dict(frame_meta.cancel_signin(attempt), sharing=meta_sharing(),
                        message="Cancelled that Sign in with Meta; it won't be saved")
        if action == "disconnect":
            return dict(frame_meta.disconnect(), sharing=meta_sharing(),
                        message="Disconnected your Meta account; its token was deleted from this computer")
        if action == "install":
            app_id, test, older = str(body.get("app", "")), body.get("test", False), body.get("allowDowngrade", False)
            if not META_APP_ID.fullmatch(app_id):
                raise Failure("invalid Meta app id", 400)
            if type(test) is not bool or type(older) is not bool:
                raise Failure("test and allowDowngrade must be true or false", 400)
            ensure_master()

            def work(report):
                try:
                    return frame_meta.install(app_id, test=test, progress=report, allow_downgrade=older)
                except frame_android.FrameError as e:
                    raise frame_meta.MetaError(frame_meta.redact(e, 1200)) from None
                except Exception as e:  # never let an unexpected error's text carry the token
                    raise frame_meta.MetaError(frame_meta.redact(f"{type(e).__name__}: {e}", 600)) from None
            return queue_job(f"{'Install and test' if test else 'Install'} {app_id} from Meta", work, progress=True)
        if action == "test":
            pkg = str(body.get("package", ""))
            if not frame_android.PKG_RE.fullmatch(pkg):
                raise Failure("invalid Android package id", 400)
            ensure_master()

            def test():
                # run_test's own errors are fixed texts; anything else could carry the game's
                # log (an ssh error is its output), so it is never shown, not even redacted.
                try:
                    return frame_meta.run_test(pkg)
                except frame_meta.MetaError:
                    raise
                except frame_android.FrameError:
                    raise frame_meta.MetaError(frame_meta.LOG_UNREADABLE) from None
                except Exception as e:
                    raise frame_meta.MetaError(f"The test stopped unexpectedly ({type(e).__name__}); "
                                               "try again.") from None
            return start_job(f"Test {pkg}", test)
    except frame_meta.MetaError as e:
        raise _meta_failure(e) from None
    raise Failure("unknown action", 400)


# Errors that are the APK's own fault, so they belong in the compatibility
# database as install_failed. Connection trouble and the like don't.
APK_FAULTS = {"android_installer", "apk_needs_newer_android", "apk_wrong_abi"}


def apk_installed(info, meta, error, seconds):
    """Every APK install (catalogue, dropped file, web link): usage analytics, and an
    install_failed report when the APK itself wouldn't install."""
    pkg = (info or {}).get("package")
    by_pkg = frame_catalog._cache.get("by_pkg") or {}
    in_catalog = bool(pkg) and pkg in by_pkg
    # Package names only for catalogue apps, which are public; a private APK's name stays here.
    # No version: a local rebuild can share a catalogue app's package name but carry anything in its version.
    # frame_android.install re-raises anything that isn't a FrameError, and whoever
    # catches it (a job, a request) reports it with its traceback: once is enough.
    frame_telemetry.install_finished("apk", error is None, seconds, error, catalog=in_catalog,
                                     diagnose=error is None or isinstance(error, frame_android.FrameError),
                                     package=pkg if in_catalog else None,
                                     xr_layer_missing=True if (info or {}).get("xr_layer_missing") else None)
    if error is not None and pkg and frame_telemetry.categorize(error)[0] in APK_FAULTS:
        frame_catalog.add_report(pkg, info.get("version"), result="install_failed", notes=str(error)[:300],
                                 via="install", label=info.get("label"))


frame_android.install_hooks.append(apk_installed)


# ---- Local Android backups (one APK and its OBB game data) ---------------

_android_backups = {}
_android_backups_lock = threading.Lock()
ANDROID_BACKUP_TMP = 'frame-android-backup-'


def _discard_android_backup(entry):
    for folder in entry['dirs']:
        shutil.rmtree(folder, ignore_errors=True)


def _android_backup(token=None):
    now = time.time()
    with _android_backups_lock:
        stale = [_android_backups.pop(t) for t, e in list(_android_backups.items())
                 if now - e['time'] > 3600]
        entry = _android_backups.get(token)
    for old in stale:
        _discard_android_backup(old)
    if not entry:
        raise Failure('This import expired. Choose the backup files again.', 400)
    device = LINK.active_device()['id'] if LINK else None
    if entry['device'] != device:
        raise Failure('The headset changed. Choose the backup files again for this Frame.', 409)
    entry['time'] = now
    return entry


def android_backup(body):
    action = body.get('action')
    if action == 'begin' or (action == 'inspect' and 'paths' in body):
        paths = body.get('paths', [])
        if not isinstance(paths, list) or len(paths) > 100 or any(
                not isinstance(p, str) or '\x00' in p or not os.path.isabs(p) for p in paths):
            raise Failure('Choose local Android backup files.', 400)
        # A dropped PC-game folder or PC .zip continues through the existing title importer.
        if body.get('probe') and len(paths) == 1:
            single = Path(paths[0])
            if single.is_dir():
                try:
                    has_android = frame_android_import.folder_has_android(single)
                except OSError as exc:
                    raise Failure(f'Could not read that folder: {exc}', 400) from exc
                if not has_android:
                    return {'android': False}
            elif single.suffix.lower() == '.zip' and not frame_android_import.is_android_zip(single):
                return {'android': False}
        token = secrets.token_hex(12)
        entry = {'paths': paths, 'dirs': [], 'plan': None, 'time': time.time(),
                 'device': LINK.active_device()['id'] if LINK else None}
        with _android_backups_lock:
            _android_backups[token] = entry
        _android_backup(token)  # also expire abandoned imports
        if action == 'begin':
            return {'token': token}
    else:
        token = str(body.get('token') or '')
        entry = _android_backup(token)
    if action == 'inspect':
        try:
            paths = entry['paths']
            bundles = [p for p in paths if Path(p).suffix.lower() in frame_android_import.BUNDLE_EXTENSIONS]
            if bundles:
                if len(paths) != 1:
                    raise frame_android.FrameError('Choose one complete Android bundle, or loose APK/OBB files together.')
                if Path(bundles[0]).suffix.lower() == '.zip' and not frame_android_import.is_android_zip(bundles[0]):
                    raise frame_android.FrameError(
                        f'{Path(bundles[0]).name} is not an Android APK/OBB bundle. '
                        'Choose an Android .apk/.xapk/.apks/.apkm/.zip backup, or sideload PC .zip games as a title.'
                    )
                folder = tempfile.mkdtemp(prefix=f'{ANDROID_BACKUP_TMP}{os.getpid()}-')
                entry['dirs'].append(folder)
                paths = frame_android_import.unpack_bundle(bundles[0], folder)
            entry['plan'] = frame_android_import.inspect(paths, discover=not entry['dirs'])
        except (frame_android.FrameError, OSError) as error:
            with _android_backups_lock:
                _android_backups.pop(token, None)
            _discard_android_backup(entry)
            raise Failure(str(error), 400, getattr(error, 'apk', None))
        return {'android': True, 'token': token, 'plan': frame_android_import.public(entry['plan'])}
    if action not in ('install', 'discard'):
        raise Failure('Unknown Android backup action.', 400)
    if action == 'install' and not entry['plan']:
        raise Failure('Read the backup before importing it.', 400)
    display = body.get('display', 'auto')
    if display not in ('auto', 'flat', 'vr'):
        raise Failure('Invalid Android display mode.', 400)
    with _android_backups_lock:
        if _android_backups.pop(token, None) is not entry:
            raise Failure('This import was already started or cancelled. Choose the files again.', 409)
    if action == 'discard':
        _discard_android_backup(entry)
        return {'message': 'Import cancelled'}

    def work(report):
        try:
            return frame_android_import.install(entry['plan'], display, report)
        finally:
            _discard_android_backup(entry)
    try:
        ensure_master()
        return start_job('Import ' + entry['plan']['checked']['label'], work, progress=True)
    except BaseException:
        _discard_android_backup(entry)
        raise


# ---- Sideloaded titles (Linux/Windows builds as Steam Devkit Games) --------
#
# Installing is two steps: inspect (a dropped file is uploaded and a zip
# unpacked here, once) returns a token and the detected target and runtime for
# the page to confirm; install then runs in the background with progress the
# page polls. Unconfirmed uploads are dropped after STAGE_TTL.

STAGE_TTL = 3600
_titles_lock = threading.Lock()
_staged = {}  # token -> {"plan", "dir" (an upload's temp dir or None), "time"}
_title_jobs = {}  # token -> {"stage", "fraction", "done", "error", "title", "time"}


def _drop_staged(entry):
    frame_titles.discard(entry["plan"])
    if entry.get("dir"):
        shutil.rmtree(entry["dir"], ignore_errors=True)


def _purge_titles(now=None):
    now = now or time.time()
    with _titles_lock:
        stale = [_staged.pop(t) for t in [t for t, e in _staged.items() if now - e["time"] > STAGE_TTL]]
        for t in [t for t, j in _title_jobs.items() if j["done"] and now - j["time"] > STAGE_TTL]:
            del _title_jobs[t]
    for e in stale:
        _drop_staged(e)


def stage_title(path, temp_dir=None, name=None):
    """Inspect a .zip, folder or program and keep it for install; returns the plan and a token."""
    _purge_titles()
    try:
        plan = frame_titles.inspect(path, name)
    except BaseException as e:
        # Whatever went wrong, nothing will ever claim this upload.
        if temp_dir:
            shutil.rmtree(temp_dir, ignore_errors=True)
        if isinstance(e, frame_android.FrameError):
            raise Failure(str(e), 400)
        raise
    token = secrets.token_hex(12)
    with _titles_lock:
        _staged[token] = {"plan": plan, "dir": temp_dir, "time": time.time(),
                          "device": LINK.active_device()["id"] if LINK else None}
    return {"message": f"Read {plan['source']}: {plan['target']} with {plan['runtime_label']}",
            "token": token, "plan": frame_titles.public(plan)}


def _run_title_install(token, entry, name, exe, runtime):
    def update(**fields):  # the page reads jobs from other threads; change them under the lock
        with _titles_lock:
            _title_jobs[token].update(fields)

    start = time.time()
    try:
        m = frame_titles.install_plan(entry["plan"], name=name, exe=exe, runtime=runtime,
                                      progress=lambda stage, fraction: update(stage=stage, fraction=fraction))
        update(title=m, message=f"Installed {m['id']} in the Steam library ({m['runtime_label']})")
        frame_telemetry.install_finished("title", True, time.time() - start, runtime=m.get("runtime"))
    except frame_android.FrameError as e:
        update(error=str(e))
        frame_telemetry.install_finished("title", False, time.time() - start, e)
    except Exception as e:
        update(error=f"{type(e).__name__}: {e}")
        frame_telemetry.install_finished("title", False, time.time() - start, e)
    finally:
        _drop_staged(entry)
        update(done=True, time=time.time())


def titles(body):
    """Sideloaded titles (frame_titles.py): inspect a local path, install, discard, launch, remove."""
    action = body.get("action")
    if action == "inspect":
        # The app's page passes a dropped folder's path (Electron knows it); browsers upload instead.
        path = str(body.get("path") or "")
        if "\x00" in path or not os.path.isabs(path) or not os.path.exists(path):
            raise Failure("inspect needs the absolute path of a .zip, folder or program", 400)
        return stage_title(path, name=body.get("name") or None)
    if action in ("install", "discard"):
        token = str(body.get("token") or "")
        with _titles_lock:
            entry = _staged.pop(token, None)
        if not entry:
            raise Failure("that upload has expired; drop the file again", 400)
        if action == "discard":
            _drop_staged(entry)
            return {"message": "Discarded"}
        if LINK and entry.get("device") != LINK.active_device()["id"]:
            _drop_staged(entry)  # it was checked against the other headset's titles
            raise Failure("Frame Control switched headsets since this was read; drop the file again", 409)
        with _titles_lock:
            _title_jobs[token] = {"stage": "Starting", "fraction": 0, "done": False, "error": None,
                                  "message": None, "title": None, "time": time.time()}
        try:
            ensure_master()
            opt = lambda k: str(body.get(k) or "") or None  # noqa: E731
            busy_thread(_run_title_install, token, entry, opt("name"), opt("exe"), opt("runtime")).start()
        except BaseException:
            with _titles_lock:
                _title_jobs.pop(token, None)
            _drop_staged(entry)
            raise
        return {"message": f"Installing {entry['plan']['source']}", "job": token}
    if action not in ("launch", "remove", "refresh-art"):
        raise Failure("unknown action", 400)
    gid = str(body.get("id", ""))
    if not frame_titles.ID_RE.fullmatch(gid):
        raise Failure("bad title id", 400)
    ensure_master()
    if action == "refresh-art":
        return start_job(f"Steam artwork for {gid}", lambda: {"titles": [frame_titles.refresh_art(gid)]})
    try:
        m = getattr(frame_titles, action)(gid)
    except frame_android.FrameError as e:
        raise Failure(str(e)) from e  # from e: keeps frame_host.link_failure's mark for diagnostics
    return {"message": f"{'Launching' if action == 'launch' else 'Removed'} {m['id']}"}


def title_job(query):
    with _titles_lock:
        job = _title_jobs.get((parse_qs(query).get("token") or [""])[0])
        snapshot = job and {k: v for k, v in job.items() if k != "time"}
    if not snapshot:
        raise Failure("no such install", 404)
    return snapshot


# ---- Custom Steam artwork for sideloaded titles & installed Android apps ----

def _custom_artwork_target(kind, item_id):
    if kind not in ("title", "android"):
        raise Failure("artwork kind must be 'title' or 'android'", 400)
    if not isinstance(item_id, str) or not item_id:
        raise Failure("missing title or app id", 400)
    if kind == "title":
        if not frame_titles.ID_RE.fullmatch(item_id) or item_id.lower() in frame_titles.RESERVED_IDS:
            raise Failure("bad title id", 400)
        return frame_titles, item_id
    if not frame_android._valid_pkg(item_id):
        raise Failure("bad package name", 400)
    return frame_android, item_id


def custom_artwork_status(query):
    args = parse_qs(query)
    kind = (args.get("kind") or [""])[0]
    item_id = (args.get("id") or [""])[0]
    mod, target = _custom_artwork_target(kind, item_id)
    ensure_master()
    try:
        return mod.artwork_status(target)
    except frame_android.FrameError as e:
        raise Failure(str(e)) from e


def custom_artwork_image(query):
    args = parse_qs(query)
    kind = (args.get("kind") or [""])[0]
    item_id = (args.get("id") or [""])[0]
    slot = (args.get("slot") or [""])[0]
    mod, target = _custom_artwork_target(kind, item_id)
    try:
        frame_artwork.validate_slot(slot)
    except ValueError as e:
        raise Failure(str(e), 400) from e
    ensure_master()
    try:
        found = mod.artwork_image(target, slot)
    except frame_android.FrameError as e:
        raise Failure(str(e)) from e
    if not found:
        raise Failure("No artwork image for this slot yet", 404)
    return found


def custom_artwork_upload(kind, item_id, slot, raw):
    mod, target = _custom_artwork_target(kind, item_id)
    try:
        slot = frame_artwork.validate_slot(slot)
    except ValueError as e:
        raise Failure(str(e), 400) from e
    if len(raw) > frame_artwork.MAX_IMAGE:
        mib = len(raw) / (1024 * 1024)
        raise Failure(f"Image is too large ({mib:.1f} MiB). Maximum file size is 12 MiB.", 413)
    try:
        frame_artwork.validate_custom_image(raw)
    except ValueError as e:
        raise Failure(str(e), 400) from e
    ensure_master()
    try:
        result = mod.set_custom_artwork(target, slot, raw)
    except ValueError as e:
        raise Failure(str(e), 400) from e
    except frame_android.FrameError as e:
        raise Failure(str(e)) from e
    label = frame_artwork.SLOT_INFO[slot]["label"]
    result["message"] = f"Updated {label} for {result['name']}"
    return result


def custom_artwork_post(body):
    action = body.get("action")
    kind = body.get("kind")
    item_id = body.get("id")
    if action in ("upload", "set"):
        slot = body.get("slot")
        encoded = body.get("data")
        if not isinstance(encoded, str) or not encoded.strip():
            raise Failure("Image data is required", 400)
        encoded = encoded.strip()
        if encoded.startswith("data:") and "," in encoded:
            encoded = encoded.split(",", 1)[1]
        if len(encoded) > (frame_artwork.MAX_IMAGE * 4) // 3 + 16:
            raise Failure("Image is too large. Maximum file size is 12 MiB.", 413)
        try:
            raw = base64.b64decode(encoded, validate=True)
        except ValueError as e:
            raise Failure("Invalid base64 image data", 400) from e
        return custom_artwork_upload(kind, item_id, slot, raw)
    if action == "reset":
        mod, target = _custom_artwork_target(kind, item_id)
        reset_all = bool(body.get("all")) or body.get("slot") == "all"
        slot = None
        if not reset_all:
            try:
                slot = frame_artwork.validate_slot(body.get("slot"))
            except ValueError as e:
                raise Failure(str(e), 400) from e
        ensure_master()
        try:
            result = mod.reset_custom_artwork(target, slot)
        except ValueError as e:
            raise Failure(str(e), 400) from e
        except frame_android.FrameError as e:
            raise Failure(str(e)) from e
        if slot is None:
            result["message"] = f"Reset all artwork slots to Auto for {result['name']}"
        else:
            label = frame_artwork.SLOT_INFO[slot]["label"]
            result["message"] = f"Reset {label} to Auto for {result['name']}"
        return result
    raise Failure("unknown action", 400)


# ---- install links from websites (frame-control://install, docs/web-install.md) ----
# The app hands the link to the page, which asks /check (fetches the manifest,
# downloads nothing), shows what it found and waits for the user's click before
# /start. A website can't call these itself: like all of /api/* they need the
# Host and X-Frame-UI checks in Handler.local_request.
_web_lock = threading.Lock()
_web_plans = {}   # id -> checked plan waiting for the user to confirm
_web_jobs = {}    # id -> progress of the confirmed install (only the latest is kept)
_web_workers = set()  # threads running an install, joined on shutdown
_web_closing = False  # set on shutdown; no new installs after that
MAX_WEB_PLANS = 8
WEB_TMP_PREFIX = "frame-webinstall-"  # then the server's PID, for sweep_tmp


def _webinstall_frame_status():
    """Current headset readiness for web-link installs, without blocking."""
    if LOCAL or LINK is None:
        return {"ready": True, "state": "connected", "message": "", "action": None}
    snap = LINK.snapshot()
    phase = snap.get("phase")
    dev = snap.get("device") or {}
    name = dev.get("name") or "the Frame"
    if phase == "connected":
        return {"ready": True, "state": "connected", "device": name, "message": "", "action": None}
    if phase == "connecting":
        return {
            "ready": False,
            "state": "connecting",
            "device": name,
            "message": f"Connecting to {name}… Wait a moment, or choose Install when connected.",
            "action": "wait",
        }
    err = snap.get("error") or {}
    raw_msg = err.get("message") or ""
    raw = err.get("raw") or ""
    cat = frame_link.failure_category(raw_msg, raw)
    if err.get("hostkey"):
        return {
            "ready": False,
            "state": "hostkey",
            "device": name,
            "deviceId": dev.get("id"),
            "message": raw_msg or f"{name}'s SSH identity needs to be checked before installing.",
            "action": "trust",
        }
    if err.get("auth") == "denied" or cat == "frame_auth":
        return {
            "ready": False,
            "state": "auth",
            "device": name,
            "message": raw_msg or f"{name} didn't accept this computer's SSH key. Run Set Up Connection to pair again.",
            "action": "setup",
        }
    if (dev.get("id") == "none" or cat == "frame_not_set_up"
            or "no headset is set up" in raw_msg.lower()
            or "has no addresses" in raw_msg.lower()):
        return {
            "ready": False,
            "state": "not_set_up",
            "device": name,
            "message": raw_msg or "No Steam Frame is set up on this computer yet. Run Set Up Connection first.",
            "action": "setup",
        }
    return {
        "ready": False,
        "state": "unreachable",
        "device": name,
        "message": raw_msg or f"Can't reach {name}. It may be asleep or switched off — wake the headset, then retry.",
        "action": "wake",
    }


def _webinstall_error_recovery(err):
    """Structured recovery guidance when a web-link install fails because the Frame can't be reached."""
    text = str(err)
    friendly = unreachable(text)
    cat = frame_telemetry.categorize(err)[0]
    fs = _webinstall_frame_status()
    if not fs["ready"]:
        return {
            "state": fs["state"],
            "action": fs["action"],
            "message": friendly or fs["message"],
            "retryable": True,
            **({"deviceId": fs["deviceId"]} if fs.get("deviceId") else {}),
        }
    if friendly or cat in frame_telemetry.EXPECTED_CATEGORIES:
        if cat == "frame_not_set_up":
            state, action = "not_set_up", "setup"
        elif cat == "frame_auth":
            if re.search(r"host key|REMOTE HOST IDENTIFICATION", text, re.I):
                state, action = "hostkey", "trust"
            else:
                state, action = "auth", "setup"
        else:
            state, action = "unreachable", "wake"
        return {
            "state": state,
            "action": action,
            "message": friendly or text,
            "retryable": True,
        }
    return None


def webinstall_check(body):
    manifest, url = body.get("manifest"), body.get("url")
    for v in (manifest, url):
        if v is not None and not isinstance(v, str):
            raise Failure("manifest and url must be strings", 400)
    try:
        plan = frame_webinstall.plan(manifest=manifest, url=url)
    except frame_webinstall.WebInstallError as e:
        raise Failure(str(e), 400)
    pid = secrets.token_urlsafe(16)
    with _web_lock:
        while len(_web_plans) >= MAX_WEB_PLANS:
            _web_plans.pop(next(iter(_web_plans)))
        _web_plans[pid] = plan
    shown = ("name", "file", "kind", "kindLabel", "host", "linkHost", "size", "source")
    return {"id": pid, **{k: plan[k] for k in shown}, "sha256": bool(plan["sha256"]),
            "frame": _webinstall_frame_status()}


def webinstall_start(body):
    pid = body.get("id")
    with _web_lock:
        if any(j["phase"] in ("download", "install") for j in _web_jobs.values()):
            raise Failure("another install from a link is still running", 409)
        if not isinstance(pid, str) or pid not in _web_plans:
            raise Failure("unknown or already used install id; open the link again", 400)
        if _web_closing:
            _web_plans.pop(pid, None)
            raise Failure("Frame Control is quitting", 503)
        frame_status = _webinstall_frame_status()
        if not frame_status["ready"]:
            # Keep the checked plan intact so the user can retry once the Frame is awake or paired.
            raise Failure(frame_status["message"], 409,
                          extra={"offline": True, "retryable": True, "frame": frame_status})
        # One use per check: the page can only install what it showed.
        plan = _web_plans.pop(pid)
        job = {"phase": "download", "done": 0, "total": plan["size"], "detail": "", "message": None,
               "error": None, "recovery": None, "cancel": False}
        _web_jobs.clear()
        _web_jobs[pid] = job
        # Started under the lock, so shutdown never sees a thread it can't join.
        worker = busy_thread(_webinstall_run, plan, job, pid)
        _web_workers.add(worker)
        try:
            worker.start()
        except BaseException:
            _web_workers.discard(worker)
            _web_jobs.pop(pid, None)
            raise
    return {"job": pid}


def _webinstall_run(plan, job, pid=None):
    tmp = None
    try:
        tmp = tempfile.mkdtemp(prefix=f"{WEB_TMP_PREFIX}{os.getpid()}-")

        def progress(done, total):
            job["done"], job["total"] = done, total

        def detail(*args, **_kw):  # frame_titles may report its steps as text
            texts = [a for a in args if isinstance(a, str)]
            if texts:
                job["detail"] = texts[0][:200]

        def connected(conn):
            with _web_lock:
                job["_conn"] = conn
                stop = job["cancel"]  # cancelled before this connection existed
            if stop:
                frame_webinstall.abort(conn)

        path = frame_webinstall.download(plan, tmp, progress=progress, cancelled=lambda: job["cancel"],
                                         connected=connected)
        # Under the lock cancel uses, so a cancel it acknowledged is never followed by an install.
        with _web_lock:
            if job["cancel"]:
                raise frame_webinstall.Cancelled("download cancelled")
            job["phase"] = "install"
            job.pop("_conn", None)
        ensure_master()
        if not LOCAL and LINK is not None:
            fs = _webinstall_frame_status()
            if not fs["ready"]:
                raise frame_host.link_failure(Failure(fs["message"], 503))
        res = frame_webinstall.dispatch(path, name=plan["name"], exe=plan["exe"], progress=detail, source=plan["url"])
        job["message"], job["phase"] = res["message"], "done"
        if res.get("kind") != "apk":  # APKs are counted by apk_installed
            frame_telemetry.install_finished("web", True, kind_detail=res.get("kind"))
    except Exception as e:
        stage = job.get("phase")  # download or install, before it becomes "error"
        known = (frame_webinstall.WebInstallError, Failure, frame_android.FrameError)
        recovery = _webinstall_error_recovery(e) if stage == "install" and not isinstance(e, frame_webinstall.WebInstallError) else None
        if recovery:
            job["error"] = recovery["message"]
            job["recovery"] = recovery
            if pid is not None:
                with _web_lock:
                    if not _web_closing:
                        while len(_web_plans) >= MAX_WEB_PLANS:
                            _web_plans.pop(next(iter(_web_plans)))
                        _web_plans[pid] = plan
        else:
            job["error"] = str(e) if isinstance(e, known) else f"{type(e).__name__}: {e}"
        job["phase"] = "error"
        # An APK that failed to install was counted by apk_installed.
        apk_install = stage == "install" and plan.get("kind") == "apk"
        if not isinstance(e, frame_webinstall.Cancelled) and not apk_install:
            frame_telemetry.install_finished("web", False, error=e, stage=stage, kind_detail=plan.get("kind"))
        elif apk_install and not isinstance(e, known):
            # Not a FrameError, so apk_installed left its diagnostic to whoever caught it: here.
            frame_telemetry.diagnostic("web install", e)
    finally:
        with _web_lock:
            job.pop("_conn", None)
        if tmp:
            shutil.rmtree(tmp, ignore_errors=True)
        with _web_lock:
            _web_workers.discard(threading.current_thread())


def webinstall_job(query):
    jid = (parse_qs(query).get("id") or [""])[0]
    with _web_lock:  # the worker adds and drops _conn meanwhile
        job = _web_jobs.get(jid)
        if not job:
            raise Failure("unknown install job", 404)
        return {k: v for k, v in job.items() if k != "cancel" and not k.startswith("_")}


def webinstall_cancel(body):
    jid = body.get("job")
    with _web_lock:
        job = _web_jobs.get(jid) if isinstance(jid, str) else None
        if not job:
            raise Failure("unknown install job", 404)
        if job["phase"] != "download":
            raise Failure("only the download can be cancelled", 409)
        job["cancel"] = True
        conn = job.get("_conn")
    if conn:
        frame_webinstall.abort(conn)
    return {"message": "Cancelling the download"}


def webinstall_shutdown():
    """Stop downloads and give workers a moment to delete their temporary files.

    An install already copying to the Frame may outlive this; sweep_tmp
    removes what it leaves on a later start.
    """
    global _web_closing
    with _web_lock:
        _web_closing = True
        conns = []
        for job in _web_jobs.values():
            job["cancel"] = True
            conns.append(job.get("_conn"))  # once: the worker may drop it any time
        workers = list(_web_workers)
    for conn in conns:
        if conn:
            frame_webinstall.abort(conn)
    deadline = time.time() + 4  # the app kills the server 5 s after asking it to stop
    for worker in workers:
        worker.join(max(0, deadline - time.time()))


def _pid_alive(pid):
    if frame_host.WINDOWS:
        # os.kill(pid, 0) would terminate the process there; ask the kernel instead.
        import ctypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return ctypes.get_last_error() == 5  # access denied: it exists
        try:
            code = ctypes.c_ulong()
            return not k32.GetExitCodeProcess(handle, ctypes.byref(code)) or code.value == 259  # STILL_ACTIVE
        finally:
            k32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True  # exists, owned by someone else
    return True


def _tmp_places():
    """Where each kind of staging folder goes, and its name before the server's PID."""
    tmp = Path(tempfile.gettempdir())
    return [(tmp, WEB_TMP_PREFIX), (tmp, ANDROID_BACKUP_TMP), (tmp, frame_titles.TMP_PREFIX), (tmp, frame_android.TMP_PREFIX),
            (tmp, frame_agent.TMP_PREFIX), (frame_host.cache_dir("apk-sources"), apk_fdroid.TMP_PREFIX),
            (frame_host.cache_dir(), server_ssh.LOCAL_BIN_PREFIX)]


def sweep_tmp(own=False):
    """Delete staging folders (downloads, unzipped titles, patched APKs, staged files,
    app-index downloads) left by a server that stopped mid-way.

    Folders carry the server's PID, so only a dead server's are taken; own=True (on
    the way out, see main) takes this server's too.
    """
    for folder, prefix in _tmp_places():
        try:
            found = list(folder.glob(f"{prefix}*"))
        except OSError:
            continue
        for d in found:
            _sweep_one(prefix, d, own)


def _sweep_one(prefix, d, own=False):
    m = re.fullmatch(re.escape(prefix) + r"([0-9]+)-.*", d.name)
    if not m:
        return
    pid = int(m[1])
    try:
        if (own if pid == os.getpid() else not _pid_alive(pid)) and d.is_dir():
            shutil.rmtree(d, ignore_errors=True)
    except OSError:
        pass


# ---- Panel switcher (same helper on the companion and in the headset) ----

def panels_action(body):
    action = body.get("action", "list")
    script = (HERE / "frame_panels.py").read_text(encoding="utf-8")
    if action == "open":
        # Installed in the user account so the page can outlive this SSH call.
        remote = ('umask 077; mkdir -p ~/.local/share/frame-control/panels && '
                  'tmp=$(mktemp ~/.local/share/frame-control/panels/install.XXXXXX) && '
                  'cat > "$tmp" && mv "$tmp" ~/.local/share/frame-control/panels/switcher.py && '
                  'python3 ~/.local/share/frame-control/panels/switcher.py --open')
    elif action == "list":
        remote = "python3 -"
    elif action == "focus":
        key = body.get("key")
        if not isinstance(key, str) or not frame_panels.KEY.fullmatch(key):
            raise Failure("Choose an open panel.", 400)
        remote = "python3 - --focus " + shlex.quote(key)
    else:
        raise Failure("Unknown panel action", 400)
    try:
        out = ssh(remote, stdin=script, timeout=45, retry=action == "list")
    except Failure as e:
        # The helper prints its error as JSON and exits 1, so ssh() raises with that line as the
        # message: read it back. ssh's own failures (the link dropped, even after the helper spoke)
        # are raised as they are, with their mark.
        said = None if frame_telemetry.link_failed(e) else _panel_error(getattr(e, "stdout", ""))
        if said is None:
            raise
        raise said from None
    try:
        result = json.loads(out)
    except ValueError:
        raise Failure("Unexpected response from Frame", 502) from None
    if not isinstance(result, dict):
        raise Failure("Unexpected response from Frame", 502)
    if "error" in result:
        raise _panel_error(out)
    return result


def _panel_error(stdout):
    """The Failure for the panel helper's {"error": ...} line, or None if it printed none. A
    missing prerequisite (no Chromium on the headset) is something to install, not a fault: 409,
    so it isn't sent as an error report."""
    lines = [line for line in (stdout or "").splitlines() if line.strip()]
    try:
        said = json.loads(lines[-1]) if lines else None
    except (ValueError, RecursionError):
        return None
    if not isinstance(said, dict) or "error" not in said:
        return None
    return Failure(str(said["error"]), 409 if said.get("needs") in frame_panels.MissingPrerequisite.NEEDS else 502)


# ---- Backup and recovery kit (frame_backup.py) ------------------------------
#
# Backups are folders on this computer, so they run from the computer app only. One backup
# or restore at a time: both are long jobs the page follows through /api/job.

_backup_lock = threading.Lock()
_review_lock = threading.Lock()
_restore_reviews = {}  # One entry per open review, including reviews in other tabs.
_REVIEW_AGAIN = "The connection or selection changed. Check the headset and review again."


def _backup_connected(device, attempt):
    return bool(LINK and LINK.status_route(device, attempt) and agent_target()["id"] == device)


def _review_restore(body):
    name = body.get("name")
    device = agent_target()["id"]
    attempt = body.get("attempt")
    if "attempt" not in body and LINK:
        attempt = LINK.snapshot().get("status_id")
    if not _backup_connected(device, attempt):
        raise Failure(_REVIEW_AGAIN, 409)
    files = {}
    plan = frame_backup.restore_plan(name, review=files)
    if not _backup_connected(device, attempt):
        raise Failure(_REVIEW_AGAIN, 409)
    token = secrets.token_hex(16)
    with _review_lock:
        # Bound abandoned reviews. A new review never retargets an existing one.
        if len(_restore_reviews) >= 64:
            _restore_reviews.pop(next(iter(_restore_reviews)))
        _restore_reviews[token] = (name, device, attempt, files)
    return dict(plan, review=token)


def backup_action(body):
    action = body.get("action")
    if LOCAL:
        raise Failure("Backups are made from Frame Control on your computer", 400)
    if action in ("verify", "plan", "restore") or (action == "open" and body.get("name") is not None):
        try:
            frame_backup.backup_path(body.get("name"))  # refused before anything reads or runs
        except frame_backup.BackupError as e:
            raise Failure(str(e), 400)
    if action in ("gamemode", "restore", "desktop-preview", "desktop-revert") and body.get("confirm") is not True:
        raise Failure("Confirm first: this changes the headset", 400)
    if action == "list":
        return frame_backup.list_backups()
    if action == "verify":
        return frame_backup.verify(body.get("name"))
    if action == "plan":
        return _review_restore(body)
    if action == "session":
        return frame_backup.session_status()
    if action in ("backup", "gamemode"):
        device = agent_target().get("id")

        def check_target():
            if "attempt" in body and not _backup_connected(device, body["attempt"]):
                raise Failure("The connection changed. Check the selected headset and try again.", 409)

    if action in ("gamemode", "desktop-preview", "desktop-revert"):
        if not _backup_lock.acquire(blocking=False):
            raise Failure("Wait for the backup or restore to finish.", 409)
        try:
            if action == "gamemode":
                check_target()
                return frame_backup.return_to_game_mode(confirmed=True, check_target=check_target)
            args = []
            if action == "desktop-revert":
                token = body.get("preview")
                if not isinstance(token, str) or not re.fullmatch("[0-9a-f]{32}", token):
                    raise Failure("Check the desktop preview again.", 400)
                args.append(token)
            route = LINK.status_route(agent_target()["id"], body.get("attempt")) if LINK else None
            if not route:
                raise Failure("The connection changed. Check the selected headset again.", 409)
            alias, opts = route
            command = (*MUX_BASE, "-o", "ControlPath=none", *opts, *SSH_TAIL, alias)
            return _parse_remote_dict(ssh(frame_backup.remote_command(action, *args, via_stdin=True),
                                          stdin=frame_backup.REMOTE.read_text(encoding="utf-8"),
                                          route=command, timeout=60))
        finally:
            _backup_lock.release()
    if action == "open":
        folder = frame_backup.backup_root()
        if body.get("name") is not None:
            folder = frame_backup.backup_path(body.get("name"))
        folder.mkdir(parents=True, exist_ok=True)
        try:
            frame_host.open_path(folder)
        except frame_host.HostError as e:
            raise Failure(str(e), 500)
        return {"message": f"Opened {folder} in {frame_host.FILE_MANAGER}"}
    if action in ("backup", "preview"):
        kinds = body.get("kinds", list(frame_backup.DEFAULT_KINDS))
        if not isinstance(kinds, list) or not kinds or any(not isinstance(k, str) or k not in frame_backup.KINDS for k in kinds):
            raise Failure("Choose what to back up", 400)
        if action == "preview":
            return frame_backup.preview(kinds)
        if "android" in kinds and body.get("includePrivateAndroid") is not True:
            raise Failure("Confirm private Android data first. Backups are unencrypted and may contain sign-ins.", 400)
        check_target()
        name = agent_target()["name"]

        def work(report):
            check_target()
            return frame_backup.backup(report, kinds, headset=name)

        label = "Back up the Frame"
    elif action == "restore":
        name, ids = body.get("name"), body.get("parts")
        if not isinstance(ids, list) or not ids or not all(
                isinstance(i, str) and frame_backup.PART.fullmatch(i) for i in ids):
            raise Failure("Choose what to restore", 400)
        private = [part for part in ids if part.startswith("android:")]
        if len(ids) != len(set(ids)):
            raise Failure("Choose each restore item only once.", 400)
        if body.get("privateParts", []) != private:
            raise Failure("Confirm private data for each selected Android app.", 400)
        token = body.get("review")
        with _review_lock:
            review = _restore_reviews.pop(token, None) if isinstance(token, str) else None
        if not review:
            raise Failure(_REVIEW_AGAIN, 409)
        source, device, attempt, files = review

        def connected():
            return _backup_connected(device, attempt)

        if source != name or any(key not in files for key in ids) or not connected():
            raise Failure(_REVIEW_AGAIN, 409)

        def work(report):
            if not connected():
                raise Failure(_REVIEW_AGAIN, 409)
            return frame_backup.restore(name, ids, True, report, reviewed=files, connected=connected)

        label = "Restore from backup"
    else:
        raise Failure("Unknown backup action", 400)

    def exclusive(report):
        if not _backup_lock.acquire(blocking=False):
            raise Failure("A backup or restore is already running", 409)
        try:
            return work(report)
        finally:
            _backup_lock.release()
    ensure_master()
    return start_job(label, exclusive, progress=True)


# ---- Our Frame-side media player -----------------------------------------

_MEDIA_LOCK = threading.Lock()


def _validate_media_name(name):
    # Validate the format, but leave layout selection until playback (ffprobe
    # can then read metadata on the Frame, where it is installed).
    frame_media.plan(name, "mono")
    if name.startswith(".") or "\\" in name:
        raise Failure("Rename the file: media names can't start with a dot or contain a backslash", 400)


def media(body):
    action = body.get("action")
    if action == "copy-local":
        path = _validate_local_file(body)
        _validate_media_name(path.name)

        def work(report, cancel):
            ensure_master()
            return push_media(path, report=report, cancel=cancel)

        return start_job(f"Send {path.name}", work, progress=True, cancellable=True)
    if action not in ("list", "status", "play", "stop"):
        raise Failure("Media action must be list, status, play, stop or copy-local", 400)
    if action == "play":
        identity = body.get("id")
        if not isinstance(identity, str) or not re.fullmatch(r"[0-9a-f]{32}/[^/\\\x00]+", identity):
            raise Failure("Invalid media id", 400)
        layout = body.get("layout", "auto")
        if not isinstance(layout, str) or layout not in frame_media.LAYOUTS:
            raise Failure("Invalid media layout", 400)
        if type(body.get("theatre", False)) is not bool:
            raise Failure("theatre must be true or false", 400)
    with _MEDIA_LOCK:
        # Ship only our small stdlib modules, atomically, to the user account.
        sources = {name: (HERE / name).read_text(encoding="utf-8") for name in (
            "frame_media.py", "frame_media_player.py", "frame_media_remote.py", "frame_splat.py")}
        installer = """import json, os, pathlib, sys, tempfile
root = pathlib.Path.home()/'.local/share/frame-control/media'
root.mkdir(parents=True, exist_ok=True)
for name, source in json.load(sys.stdin).items():
    path = root/name
    fd, temp = tempfile.mkstemp(dir=root, prefix=name+'.')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            f.write(source)
        os.replace(temp, path)
    except BaseException:
        try: os.unlink(temp)
        except OSError: pass
        raise
"""
        ssh("python3 -c " + shlex.quote(installer), stdin=json.dumps(sources))
        try:
            out = ssh("python3 ~/.local/share/frame-control/media/frame_media_remote.py",
                      stdin=json.dumps(body), timeout=75)  # remote worst case: ffprobe 30 + reset-failed 10 + systemd-run 15 s
        except Failure as e:
            for line in reversed(getattr(e, "stdout", "").splitlines()):
                try:
                    parsed = json.loads(line)
                    detail = parsed.get("error") if isinstance(parsed, dict) else None
                except (ValueError, AttributeError):
                    continue
                if detail:
                    raise Failure(str(detail)) from None
            raise
        try:
            data = json.loads(out)
        except ValueError:
            raise Failure("Unexpected response from Frame", 502) from None
        if not isinstance(data, dict):
            raise Failure("Unexpected response from Frame", 502)
        return data


def push_media(path, *, report=None, cancel=None):
    name = Path(path).name
    _validate_media_name(name)
    token = secrets.token_hex(16)
    dest = "Videos/FrameControl/" + token + "/"
    ssh("mkdir -p ~/" + dest)
    try:
        if report is None and cancel is None:
            push_file(path, dest)
        else:
            push_file(path, dest, report=report, cancel=cancel)
    except BaseException:
        try:
            ssh("rm -rf ~/" + dest, timeout=15)
        except Exception:
            pass  # keep the copy/cancel error; an empty folder isn't listed as media
        raise
    return {"message": "Media sent. Choose its layout and press Play.",
            "id": token + "/" + name}


# Local Steam helper: no headset route, SSH, or PC capture helper.
def steam_pipewire_state():
    if LOCAL or PRIVATE:
        return {"available": False, "reason": "Open this helper in Frame Control on your Linux PC."}
    return frame_steam_pipewire.status()


def steam_pipewire_action(body):
    if LOCAL or PRIVATE:
        raise Failure("Open this helper in Frame Control on your Linux PC.", 403)
    try:
        return frame_steam_pipewire.action(body)
    except frame_steam_pipewire.HelperError as exc:
        raise Failure(str(exc), 400) from exc


# ---- Mac in the headset (frame_macview.py), PC in the headset (frame_pcview.py) ----

# The tunnel gets its own connection: the shared master's options would win
# over anything added after them.
macview = frame_pcview.host_view(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8"],
                                lambda remote, stdin=None, timeout=30: ssh(remote, stdin=stdin.encode("utf-8") if stdin is not None else None,
                                                                           timeout=timeout, text=False).decode("utf-8", errors="replace"),
                                FRAME, track=_live_tunnels.add)


def macview_state(query=None):
    if LOCAL:
        return {"available": False, "reason": "Runs on your computer, not the headset."}
    try:
        # Refresh restarts the helper, which picks up a permission just granted.
        if (query or {}).get("restart") == ["1"]:
            macview.restart_agent()
        return macview.state()
    except frame_macview.MacViewError as e:
        raise Failure(str(e), 500)


def macview_action(body):
    """{action: show|stop|permissions, src, quality, w, h} | {action: enable, on}.
    enable turns PC in the headset (Experimental, Windows only) on or off."""
    if LOCAL:
        raise Failure("Runs on your computer, not the headset.", 400)
    action = body.get("action")
    try:
        if action == "show":
            def opt_int(val):
                if val is None or val == "":
                    return None
                if isinstance(val, bool):
                    raise Failure("w and h must be integers", 400)
                if isinstance(val, int):
                    return val or None
                if isinstance(val, str) and val.strip().isascii() and val.strip().isdigit():
                    return int(val.strip()) or None
                raise Failure("w and h must be integers", 400)
            w, h = opt_int(body.get("w")), opt_int(body.get("h"))
            return macview.show(str(body.get("src") or ""), str(body.get("quality") or "balanced"), w, h)
        if action == "stop":
            return macview.stop(body.get("src") or None)
        if action == "permissions":
            return macview.request_permissions()
        if action == "enable":
            if not isinstance(macview, frame_pcview.PCView):
                raise Failure("PC in the headset is only available on Windows.", 400)
            return macview.set_enabled(body.get("on") is True)
    except frame_macview.MacViewError as e:
        raise Failure(str(e), 502)
    raise Failure("unknown action", 400)


# ---- Report a problem (frame_report.py) --------------------------------------

def report_preview(body):
    """Exactly the diagnostics a report would include, for the dialog to show first."""
    return {"text": frame_report.diagnostics(body.get("activity") or (), include_logs=bool(body.get("includeLogs")))}


def report_send(body):
    try:
        return frame_report.send(body)
    except frame_report.ReportError as e:
        raise Failure(str(e))


def agent_call(body):
    return frame_agent.call(sys.modules[__name__], body)


def assistant_chat(body):
    return frame_assistant.chat(body, headset_view)


def agent_approval(body):
    return frame_agent.approvals.decide(body.get("confirmation"), body.get("accept"))


def source_text(body, key, optional=False):
    value = body.get(key)
    if optional and value in (None, ''):
        return None
    if not isinstance(value, str) or not value.strip() or len(value) > 2000:
        raise Failure('Provide a valid ' + key, 400)
    return value.strip()


def login_text(body, key):
    """A username, password or token: kept exactly (no stripping) and never echoed back."""
    value = body.get(key)
    if value in (None, ''):
        return None
    if not isinstance(value, str) or len(value) > 4096:
        raise Failure('Provide a valid ' + key, 400)
    return value


def source_search(query):
    args = parse_qs(query)
    q = args.get('q', [''])[0]
    vr = args.get('vr', [''])[0]
    installable = args.get('installable', [''])[0]
    category, phone = args.get('category', [''])[0], args.get('phone', [''])[0]
    if (len(q) > 500 or vr not in ('', 'true', 'false', '1', '0') or installable not in ('', 'true', 'false', '1', '0')
            or phone not in ('', 'true', 'false', '1', '0') or len(category) > 40):
        raise Failure('Invalid search filters', 400)
    try:
        return apk_search.search(q, vr=None if not vr else vr in ('true', '1'),
                                 source=args.get('source', [None])[0], installable=installable in ('true', '1'),
                                 category=category or None, phone=phone in ('true', '1'))
    except SourceError as e:
        raise Failure(str(e), 400)


def source_install(body):
    source, entry = source_text(body, 'source'), source_text(body, 'id')
    version = body.get('version_code')
    if version is not None and (type(version) is not int or version < 0):
        raise Failure('version_code must be a non-negative integer', 400)
    try:
        _, selected = apk_search.resolve(source)
        if not selected['enabled']:
            raise SourceError('This source is disabled')
    except SourceError as e:
        raise Failure(str(e), 400)
    return queue_job('Install ' + entry, lambda report: apk_search.install(source, entry, version, report), progress=True)


def source_manage(body):
    action = body.get('action')
    try:
        if action == 'enable':
            if type(body.get('enabled')) is not bool:
                raise Failure('enabled must be true or false', 400)
            return apk_search.set_enabled(source_text(body, 'source'), body['enabled'])
        if action == 'add':
            url = source_text(body, 'url')
            fingerprint, name = source_text(body, 'fingerprint', True), source_text(body, 'name', True)
            username, password = login_text(body, 'username'), login_text(body, 'password')
            try:
                parts = urlparse(url)
                parts.port
            except ValueError:
                raise Failure('Use an HTTPS or fdroidrepos:// repository URL', 400) from None
            if parts.scheme not in ('https', 'fdroidrepos') or not parts.hostname:
                raise Failure('Use an HTTPS or fdroidrepos:// repository URL', 400)
            apk_search.repo_module()  # fail now if this build can't manage repositories

            def add():  # downloads and verifies the whole index: a job, not a request
                # A login (here or in the URL) is stored apart and never comes back in a response.
                login = {'username': username, 'password': password} if username or password else {}
                source = apk_search.manage_repo('add_repo', url=url, fingerprint=fingerprint, name=name, **login)
                message = 'Added ' + source['name']
                if source.get('trust_on_first_use'):
                    message += '. Trusted on first use: ' + source['fingerprint'].upper()
                return {'message': message, 'source': {k: source.get(k) for k in
                                                       ('id', 'name', 'fingerprint', 'trust_on_first_use')}}
            return start_job('Add repository', add)
        if action in ('set-token', 'clear-token'):
            token = login_text(body, 'token') if action == 'set-token' else None
            if action == 'set-token' and not token:
                raise Failure('Paste a token', 400)
            return apk_search.set_token(source_text(body, 'source'), token)
        if action == 'game-data':
            package = source_text(body, 'package')
            return start_job('Add game data', lambda: apk_search.add_game_data(package))
        if action == 'remove':
            apk_search.manage_repo('remove_repo', source_id=source_text(body, 'source'))
            return {'message': 'Repository removed'}
        raise Failure('Unknown source action', 400)
    except SourceError as e:
        raise Failure(str(e), 400)


def nxnative_action(body):
    """Private user game sources; prepared installs share the Android install queue."""
    def text(key, optional=False, maximum=4096):
        value = body.get(key, '')
        if not isinstance(value, str) or len(value) > maximum or ('\x00' in value):
            raise Failure('Invalid ' + key, 400)
        value = value.strip()
        if not value and not optional:
            raise Failure('Choose a ' + key, 400)
        return value

    def call(fn, *args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except ValueError as exc:
            raise Failure(str(exc), 400) from exc

    action = body.get('action')
    if action == 'add':
        location, name = text('location'), text('name', optional=True, maximum=200)
        return start_job('Add game source', lambda: call(frame_nxnative.add_source, location, name))
    if action == 'refresh':
        source = text('source', optional=True, maximum=128)
        return start_job('Refresh game sources', lambda: call(frame_nxnative.refresh, source or None))
    if action == 'remove':
        result = call(frame_nxnative.remove_source, text('source', maximum=128))
        return dict(result, message='Game source removed. Installed games were kept.')
    if action == 'install':
        source, entry = text('source', maximum=128), text('id', maximum=256)
        ensure_master()
        return queue_job('Install NxNative game',
                         lambda report: call(frame_nxnative.install, source, entry, report=report), progress=True)
    raise Failure('Unknown NxNative action', 400)


def power_action(body):
    action = body.get('action')
    if LOCAL:
        raise Failure('Power observations are available on the desktop app', 400)
    if action == 'stop':
        # ID prevents an old page stopping a replacement observation.
        with _power.lock:
            if body.get('id') != _power.id:
                raise Failure('This observation was replaced; refresh', 409)
            return _power.stop()
    if action != 'start':
        raise Failure('Unknown observation action', 400)
    with _route_lock:
        headset = {'alias': FRAME, 'deviceId': LINK.active_device()['id'] if LINK else None}
        try:
            return _power.start(body.get('preset'), tuple([*SSH, FRAME]), headset)
        except ValueError as exc:
            raise Failure(str(exc), 409) from exc


POST = {
    "/api/nxnative": nxnative_action,
    "/api/steam-pipewire": steam_pipewire_action,
    "/api/transfer": transfer_local,
    "/api/job/cancel": cancel_job,
    "/api/power": power_action,
    "/api/android/backup": android_backup, "/api/backup": backup_action,
    "/api/decky": decky,
    "/api/decky/plugin": decky_plugin,
    "/api/framey/method": framey_method_action,
    "/api/framey/steam": framey_steam_action,
    "/api/framey/downloads": framey_downloads_action,
    "/api/framey/events": framey_events_action,
    "/api/framey/running": framey_running_action,
    "/api/framey/check": framey_check_action,
    "/api/headset": headset_action,
    "/api/headset/quick": headset_quick,
    "/api/headset/calls": headset_calls,
    "/api/headset/cast": headset_cast,
    "/api/headset/phone-screen": headset_phone_screen,
    "/api/vr": vr,
    "/api/comfort": comfort, "/api/phone": phone, "/api/travel": travel, "/api/media": media, "/api/agent/call": agent_call,
    "/api/agent/approval": agent_approval, "/api/assistant/chat": assistant_chat,
    "/api/input": remote_input, "/api/touch": remote_touch,
    "/api/settings/artwork": frame_steamgriddb.save_settings,
    "/api/artwork/custom": custom_artwork_post,
    "/api/sources": source_manage, "/api/sources/install": source_install, "/api/android/display": android_display, "/api/android": android, "/api/imported": imported_action, "/api/quest": quest, "/api/meta": meta, "/api/queue": queue_action, "/api/titles": titles, "/api/launch": launch, "/api/running": force_quit, "/api/steam": steam, "/api/mods": mods, "/api/volume": set_volume, "/api/clipboard": clipboard,
        "/api/flatpak": flatpak, "/api/open": open_thing, "/api/shots/save": save_shots,
        "/api/record": record, "/api/clips/export": export_clip, "/api/autosync": auto_sync,
        "/api/webinstall/check": webinstall_check, "/api/webinstall/start": webinstall_start,
        "/api/webinstall/cancel": webinstall_cancel,
        "/api/telemetry": frame_telemetry.update_settings, "/api/telemetry/event": frame_telemetry.page_event,
        "/api/contact": frame_contact.save, "/api/contact/prompt": frame_contact.prompt,
        "/api/voice": frame_voice.download,
        "/api/report/preview": report_preview, "/api/report": report_send, "/api/macview": macview_action, "/api/panels": panels_action,
        "/api/devices": lambda body: devices_post(body),
        "/api/setup/discover": lambda body: setup_discover(body),
        "/api/setup/terminal-target": lambda body: setup_terminal_target(body),
        "/api/setup/pair-devkit": lambda body: setup_pair_devkit(body)}




# ---- headsets and setup (frame_setup.py) ------------------------------------

def setup_status():
    if LOCAL:
        return {
            "local": True, "needs_setup": False, "ssh_available": False, "ssh_keygen_available": False,
            "keys": {"ed25519": False, "devkit_rsa": False}, "managed_aliases": [], "configured_devices": [],
            "has_managed_config": False, "has_saved_headset": True, "default_alias_configured": False,
            "emptied": False, "active_alias": FRAME, "next_alias": FRAME, "mdns_tool": False, "os": "SteamOS",
        }
    status = frame_setup.setup_status(link=LINK, default_alias=FRAME)
    if PRIVATE:
        status["needs_setup"] = False
    return status


def setup_discover(body):
    if LOCAL:
        raise Failure("Connection setup runs on your computer, not on the headset", 400)
    if PRIVATE:
        raise Failure("Headsets are managed in the Frame Control app", 403)
    extra = body.get("hosts")
    if extra is None and body.get("host"):
        extra = [body.get("host")]
    try:
        return frame_setup.discover_headsets(
            extra_hosts=extra or (),
            port=body.get("port", 22),
            devkit_port=frame_setup.DEVKIT_PORT,
            link=LINK,
        )
    except frame_setup.SetupError as e:
        raise Failure(str(e), 400) from None


def setup_terminal_target(body):
    if LOCAL:
        raise Failure("Connection setup runs on your computer, not on the headset", 400)
    if PRIVATE:
        raise Failure("Headsets are managed in the Frame Control app", 403)
    try:
        return frame_setup.terminal_target(body.get("host"), body.get("alias"))
    except frame_setup.SetupError as e:
        raise Failure(str(e), 400) from None


def setup_pair_devkit(body):
    if LOCAL:
        raise Failure("Connection setup runs on your computer, not on the headset", 400)
    if PRIVATE:
        raise Failure("Headsets are managed in the Frame Control app", 403)
    wait_mode = body.get("wait_for_pairing_mode") is True
    pairing_wait = body.get("pairing_wait", frame_setup.MAX_PAIRING_WAIT if wait_mode else 0)
    try:
        if "approval" in body:
            return frame_setup.activate_pairing(body["approval"], LINK, _work_lock, busy=lambda: _work[0])
        return frame_setup.pair_devkit(
            host=body.get("host"),
            alias=body.get("alias"),
            port=body.get("port"),
            user=body.get("user"),
            devkit_port=frame_setup.DEVKIT_PORT,
            wait_for_pairing_mode=wait_mode,
            defer_activation=body.get("defer_activation") is True,
            pairing_wait=pairing_wait,
            link=LINK,
            busy=lambda: _work[0],
            work_lock=_work_lock,
        )
    except frame_setup.SetupError as e:
        raise Failure(str(e), 400) from None


# ---- HTTP ------------------------------------------------------------------

# POST reads the page repeats on a timer, as (path, action).
POLLS = {("/api/comfort", "status"), ("/api/phone", "status"), ("/api/travel", "status")}


def action_of(body):
    """The action a request asked for, for diagnostics: a short word, never user data."""
    a = body.get("action") if isinstance(body, dict) else None
    return a if isinstance(a, str) and re.fullmatch(r"[a-z]{1,20}", a) else ""


class ClientGone(Exception):
    """The page went away (a reload, the app quitting) before its reply was written:
    nobody to answer, and nothing went wrong here."""


class Handler(BaseHTTPRequestHandler):
    server_version = "FrameControl/1"
    timeout = 60  # per socket operation, so a stalled client can't hold a thread

    def log_message(self, fmt, *args):
        if getattr(self, 'path', '').partition('?')[0] == '/api/headset/phone-screen':
            return
        sys.stderr.write("%s %s\n" % (self.command, fmt % args))

    def discard_body(self):
        """Read a refused request's body, if it's small, before answering. Closing a connection
        with a body still unread resets it, and Windows can then lose the answer."""
        length = (self.headers.get("Content-Length") or "").strip()
        if not re.fullmatch(r"[0-9]{1,5}", length):
            return
        left, deadline = int(length), time.monotonic() + 2
        try:
            while left > 0 and (wait := deadline - time.monotonic()) > 0:
                self.connection.settimeout(wait)
                chunk = self.rfile.read1(left)
                if not chunk:
                    return
                left -= len(chunk)
        except OSError:
            pass
        finally:
            self.connection.settimeout(self.timeout)

    def local_request(self):
        # Blocks DNS rebinding (Host) and cross-site form posts (custom header
        # forces a CORS preflight, which this server never approves).
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0]
        if host not in ("127.0.0.1", "localhost"):
            self.discard_body()
            self.send_json({"error": "forbidden host"}, 403)
            return False
        # All of /api/*, not just POST: an <img> on any website could otherwise
        # trigger a headset capture and display it.
        api = urlparse(self.path).path.startswith("/api/")
        if (self.command == "POST" or api) and not secrets.compare_digest(self.headers.get("X-Frame-UI") or "", UI_KEY):
            self.discard_body()
            self.send_json({"error": "missing or wrong X-Frame-UI header"}, 403)
            return False
        return True

    def send_bytes(self, data, ctype, status=200, headers=(), extension=False, framey=False):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        for name, value in headers:
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        # Nobody may frame the UI (clickjacking).
        self.send_header("X-Content-Type-Options", "nosniff")
        if framey:
            self.send_header("Content-Security-Policy", "default-src 'none'; script-src http://127.0.0.1:* http://localhost:* blob:; style-src 'unsafe-inline'; img-src https: data:; connect-src https:; frame-ancestors 'self'; base-uri 'none'; form-action 'none'")
        elif extension:
            self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; frame-ancestors 'self'; base-uri 'none'; form-action 'none'")
        else:
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Content-Security-Policy", "frame-ancestors 'none'")
        try:
            self.end_headers()
            self.wfile.write(data)
        except ConnectionError as e:  # Windows says ConnectionAbortedError, others BrokenPipeError
            raise ClientGone() from e

    def send_json(self, obj, status=200):
        self.send_bytes(json.dumps(obj).encode(), "application/json", status)

    def send_error_json(self, message, status, apk=None, extra=None):
        body, offline_status = error_body(message)
        if apk is not None:
            body["apk"] = apk
        if extra:
            body.update(extra)
        self.send_json(body, offline_status or status)

    def do_GET(self):
        if not self.local_request():
            return
        url = urlparse(self.path)
        path = url.path
        try:
            if path in ("/", "/index.html"):
                frame_update_health.note_page()  # this start reached the page (update_health)
                self.send_bytes((HERE / "index.html").read_bytes(), "text/html; charset=utf-8")
            elif path == "/headset":
                # Dedicated, large-control UI for the opt-in SteamVR panel.
                self.send_bytes((HERE / "headset.html").read_bytes(), "text/html; charset=utf-8")
            elif path == "/store":
                # The Android store as a headset panel (scripts/store-on-frame.sh).
                self.send_bytes((HERE / "store.html").read_bytes(), "text/html; charset=utf-8")
            elif path == "/api/power":
                self.send_json(_power.status())
            elif path == "/api/power/report":
                args = parse_qs(url.query)
                try:
                    format = args.get('format', ['html'])[0]
                    report_id = args.get('id', [''])[0]
                    data, mime = _power.export(report_id, format)
                except ValueError as exc:
                    raise Failure(str(exc), 409) from exc
                self.send_bytes(data.encode('utf-8'), mime,
                                headers=[('Content-Disposition', f'attachment; filename="frame-power-{report_id}.{format}"')])
            elif path == "/api/extensions":
                self.send_json(frame_extensions.list_extensions())
            elif path == "/api/decky":
                self.send_json(frame_decky.status(ssh))
            elif path == "/api/decky/panel-status":
                self.send_json(frame_decky.panel_status(ssh))
            elif path == "/api/decky/store":
                self.send_json({'plugins': frame_decky_store.catalog()})
            elif path.startswith('/framey/panel/'):
                try:
                    plugin_id = int(path.rsplit('/', 1)[1])
                    self.send_bytes(framey_panel.panel(plugin_id), 'text/html; charset=utf-8', framey=True)
                except (ValueError, FileNotFoundError, OSError):
                    self.send_json({'error':'Framey panel unavailable'}, 404)
            elif path.startswith('/framey/module/'):
                try:
                    plugin_id, receipt, name = path.removeprefix('/framey/module/').split('/', 2)
                    module = framey_panel.local_module(int(plugin_id), receipt, name)
                    # The plugin iframe has an opaque origin; only its module
                    # imports need cross-origin access to these public JS files.
                    self.send_bytes(module, 'text/javascript; charset=utf-8', framey=True,
                                    headers=[('Access-Control-Allow-Origin', 'null')])
                except (ValueError, FileNotFoundError, OSError):
                    self.send_json({'error':'Framey module unavailable'}, 404)
            elif path.startswith('/framey-runtime/'):
                files = {'react.js':'vendor/react-18.3.1.min.js',
                         'react-dom.js':'vendor/react-dom-18.3.1.min.js',
                         'host.js':'framey-host.js'}
                name = files.get(path.rsplit('/',1)[-1])
                if not name:
                    self.send_json({'error':'not found'}, 404)
                else:
                    self.send_bytes((HERE/name).read_bytes(), 'text/javascript; charset=utf-8', framey=True)
            elif path == "/api/headset":
                if LOCAL:
                    raise Failure("Manage this panel from Frame Control on your computer", 400)
                self.send_json(frame_headset.status(ssh))
            elif path.startswith("/extension/"):
                parts = path.split("/")
                if len(parts) != 4:
                    self.send_json({"error": "not found"}, 404)
                else:
                    try:
                        data, ctype = frame_extensions.asset(parts[2], parts[3])
                    except (FileNotFoundError, ValueError, OSError):
                        self.send_json({"error": "extension asset not found"}, 404)
                    else:
                        self.send_bytes(data, ctype, extension=True)
            elif path == "/api/settings/artwork":
                self.send_json(frame_steamgriddb.settings())
            elif path == "/api/artwork/custom":
                with working(self.headers.get("X-Frame-Device")):
                    self.send_json(custom_artwork_status(url.query))
            elif path == "/api/artwork/custom/image":
                with working(self.headers.get("X-Frame-Device")):
                    self.send_bytes(*custom_artwork_image(url.query))
            elif path == "/app.css":
                self.send_bytes((HERE / 'app.css').read_bytes(), 'text/css; charset=utf-8')
            elif path == "/phone-screen.js":
                self.send_bytes((HERE / 'phone-screen.js').read_bytes(), 'text/javascript; charset=utf-8')
            elif path == "/connection-ui.js":
                self.send_bytes((HERE / 'connection-ui.js').read_bytes(), 'text/javascript; charset=utf-8')
            elif path == "/capture-ui.js":
                self.send_bytes((HERE / 'capture-ui.js').read_bytes(), 'text/javascript; charset=utf-8')
            elif path == "/store-ui.js":
                self.send_bytes((HERE / 'store-ui.js').read_bytes(), 'text/javascript; charset=utf-8')
            elif path == "/input-pad.js":
                self.send_bytes((HERE / 'input-pad.js').read_bytes(), 'text/javascript; charset=utf-8')
            elif path == "/artwork-settings.js":
                self.send_bytes((HERE / 'artwork-settings.js').read_bytes(), 'text/javascript; charset=utf-8')
            elif path == "/custom-artwork.js":
                self.send_bytes((HERE / 'custom-artwork.js').read_bytes(), 'text/javascript; charset=utf-8')
            elif path == "/steam-hls.js":
                self.send_bytes((HERE / 'vendor/hls-1.6.13.light.min.js').read_bytes(), 'text/javascript; charset=utf-8')
            elif path == "/control-center.js":
                self.send_bytes((HERE / 'control-center.js').read_bytes(), 'text/javascript; charset=utf-8')
            elif path == "/nxnative.js":
                self.send_bytes((HERE / 'nxnative.js').read_bytes(), 'text/javascript; charset=utf-8')
            elif path == "/setup-wizard.js":
                self.send_bytes((HERE / 'setup-wizard.js').read_bytes(), 'text/javascript; charset=utf-8')
            elif path == "/community-card.js":
                self.send_bytes((HERE / 'community-card.js').read_bytes(), 'text/javascript; charset=utf-8')
            elif path in ("/thanks-card.js", "/what-next-card.js", "/voice-input.js", "/voice-worker.js", "/phone-ui.js", "/travel-ui.js", "/phone-calls.js", "/audio-routes.js"):
                self.send_bytes((HERE / path[1:]).read_bytes(), 'text/javascript; charset=utf-8')
            elif path in VOICE_VENDOR:
                name, ctype = VOICE_VENDOR[path]
                self.send_bytes((HERE / 'vendor' / 'transformers-4.3.2' / name).read_bytes(), ctype)
            elif path.startswith(VOICE_MODEL_PREFIX):
                found = frame_voice.model_file(path[len(VOICE_MODEL_PREFIX):])
                if not found:
                    self.send_json({"error": "the speech model isn't downloaded"}, 404)
                else:
                    self.send_bytes(found.read_bytes(), 'application/json' if found.suffix == '.json' else 'application/octet-stream')
            elif path == "/api/voice":
                self.send_json(frame_voice.state())
            elif path == "/control-center.css":
                self.send_bytes((HERE / 'control-center.css').read_bytes(), 'text/css; charset=utf-8')
            elif path == "/assistant":
                page = (HERE / "assistant.html").read_text(encoding="utf-8").replace("__FRAME_KEY__", json.dumps(UI_KEY).replace("<", "\\u003c"))
                self.send_bytes(page.encode(), "text/html; charset=utf-8")
            elif path == "/api/agent/approval":
                token = (parse_qs(url.query).get("confirmation") or [""])[0]
                self.send_json(frame_agent.approvals.inspect(token))
            elif path == "/wireless-traffic.js":
                self.send_bytes((HERE / "wireless-traffic.js").read_bytes(), "text/javascript; charset=utf-8")
            elif path == "/api/host/wireless-traffic":
                if LOCAL:
                    raise Failure("Traffic sampling requires a Windows or Linux PC", 400)
                self.send_json(frame_wireless_traffic.sample())
            elif path == "/wireless-doctor":
                self.send_bytes((HERE / "wireless-doctor.html").read_bytes(), "text/html; charset=utf-8")
            elif path == "/wired-doctor":
                if LOCAL:
                    raise Failure("Wired connection doctor runs on a computer, not the headset", 400)
                self.send_bytes((HERE / "wired-doctor.html").read_bytes(), "text/html; charset=utf-8")
            elif path == "/api/wireless-doctor":
                # PC-only and independent of LINK/working(): never start or wait for SSH.
                args = parse_qs(url.query)
                self.send_json(frame_wireless_doctor.diagnose(
                    (args.get("device") or [None])[0], local=LOCAL))
            elif path == "/api/host/wired":
                args = parse_qs(url.query)
                try:
                    self.send_json(frame_wired_doctor.diagnose(
                        (args.get("alias") or ["frame"])[0], local=LOCAL))
                except ValueError as error:
                    raise Failure(str(error), 400) from error
            elif path == "/api/steam-pipewire":
                self.send_json(steam_pipewire_state())
            elif path == "/api/host":
                self.send_json({"os": "SteamOS", "fileManager": None, "computer": DEVICE, "mobile": True} if LOCAL else
                               {"os": frame_host.NAME, "fileManager": frame_host.FILE_MANAGER,
                                "computer": "Mac" if frame_host.MAC else "PC"})
            elif path == "/api/host/wireless":
                if LOCAL:
                    raise Failure("Wireless Adapter doctor runs on a Windows PC, not a headset", 400)
                self.send_json(frame_wireless.diagnose())
            elif path == "/api/connection":
                self.send_json(connection_state())
            elif path == "/api/connection/route":
                self.send_json(connection_route())
            elif path == "/api/connection/events":
                self.connection_events()
            elif path in ("/api/devices", "/api/devices/tailscale", "/api/devices/mdns"):
                self.send_json(devices_get(path, url.query))
            elif path == "/api/setup/status":
                self.send_json(setup_status())
            elif path.startswith("/source-image/"):
                from apk_sources import _images
                try:
                    self.send_bytes(*_images.image(path.rsplit("/", 1)[-1]))
                except ClientGone:
                    raise
                except Exception:
                    self.send_json({"error": "Artwork unavailable"}, 404)
            elif path == "/api/sources/details":
                args = parse_qs(url.query)
                try:
                    self.send_json(apk_search.details(source_text({k: v[0] for k, v in args.items()}, "source"),
                                                     source_text({k: v[0] for k, v in args.items()}, "id")))
                except SourceError as e:
                    raise Failure(str(e), 400)
            elif path == "/api/sources":
                self.send_json({"sources": apk_search.sources()})
            elif path == "/api/nxnative":
                self.send_json(frame_nxnative.status())
            elif path == "/api/search":
                self.send_json(source_search(url.query))
            elif path == "/api/apk-versions":
                self.send_json(apk_versions(url.query))
            elif path == "/api/android":
                meant = self.headers.get("X-Frame-Device") if getattr(self, "headers", None) else None
                with working(meant):
                    ensure_master()
                    apps = frame_android.list_apps()
                    backfill_art(apps=apps)
                    imported_error = None
                    try:
                        imported_data = frame_existing.list_imported(device_id=_active_device_id())
                    except frame_android.FrameError as exc:
                        imported_data = {"items": [], "target": None, "steam_account": None,
                                         "steam_account_state": "none", "steam_running": None}
                        imported_error = str(exc)
                try:  # store artwork for the library's cards, from saved indexes only
                    art = apk_search.artwork_for(apps)
                except Exception:
                    art = {}
                payload = {
                    "apps": [dict(a, store_art=art[a['package']]) if a.get('package') in art else a
                             for a in apps],
                    "imported": imported_data["items"],
                    "imported_meta": {
                        "target": imported_data["target"],
                        "steam_account": imported_data["steam_account"],
                        "steam_account_state": imported_data["steam_account_state"],
                        "steam_running": imported_data["steam_running"],
                    },
                }
                if imported_error:
                    payload["imported_error"] = imported_error
                self.send_json(payload)
            elif path == "/api/imported":
                meant = self.headers.get("X-Frame-Device") if getattr(self, "headers", None) else None
                with working(meant):
                    self.send_json(imported_list(url.query))
            elif path == "/api/quest":
                self.send_json(quest_status(url.query))
            elif path == "/api/meta":
                self.send_json(meta_status(url.query))
            elif path == "/api/titles":
                with working():
                    ensure_master()
                    titles_list = frame_titles.list_titles()
                    backfill_art(titles=titles_list)
                self.send_json({"titles": titles_list})
            elif path == "/api/titles/job":
                self.send_json(title_job(url.query))
            elif path == "/api/licenses":
                self.send_json({"notices": licenses()})
            elif path == "/api/panels":
                self.send_json(panels())
            elif path in ("/api/touch", "/api/input"):
                agent = _touch  # both controls use gamescope; KDE Connect starts only for Unicode
                if parse_qs(url.query).get("start") == ["1"]:
                    # Validate and reserve before start() captures its immutable
                    # route and schedules a worker. Status-only polls stay free.
                    meant = self.headers.get("X-Frame-Device")
                    if LINK and not meant:
                        raise Failure("Control start needs the intended X-Frame-Device headset", 400)
                    with working(meant):
                        result = start_pad() if path == "/api/input" else agent.send([])
                else:
                    result = dict(agent.status)
                    if path == "/api/input":
                        result = pad_status(result)
                self.send_json(result)
            elif path == "/api/job":
                self.send_json(job_status(url.query))
            elif path == "/api/queue":
                self.send_json(install_queue())
            elif path == "/api/android/displays":
                self.send_json(android_displays())
            elif path == "/api/android/reports":
                self.send_json({"reports": frame_catalog.recent_reports(),
                                "shared": frame_catalog.compat_db.shared()})
            elif path == "/api/android/catalog":
                self.send_json({"apps": frame_catalog.catalog()})
            elif path == "/api/vr/utilities":
                self.send_json(frame_utilities.catalogue(steam_frame("utilities")["utilities"], frame_compat_db.load()))
            elif path == "/api/macview":
                self.send_json(macview_state(parse_qs(url.query)))
            elif path == "/api/telemetry":
                self.send_json(frame_telemetry.state())
            elif path == "/api/contact":
                self.send_json(frame_contact.state())
            elif path == "/api/computer/state":
                try:
                    state_data = json.loads(ssh("python3 -", stdin=(HERE / "frame_computer.py").read_text(encoding="utf-8"), timeout=20))
                except ValueError:
                    raise Failure("Unexpected response from Frame", 502) from None
                if not isinstance(state_data, dict):
                    raise Failure("Unexpected response from Frame", 502)
                self.send_json(state_data)
            elif path == "/api/status":
                attempt = self.headers.get("X-Frame-Attempt")
                self.send_json(status({}) if attempt is None else attempt_status(self.headers.get("X-Frame-Device"), attempt))
            elif path == "/api/audio-routes":
                with working(self.headers.get("X-Frame-Device")):
                    probe = (HERE / "frame_audio_routes.py").read_text(encoding="utf-8")
                    self.send_json(_parse_remote_dict(ssh("python3 -", stdin=probe, timeout=15)))
            elif path == "/api/storage":
                with working(self.headers.get("X-Frame-Device")):
                    try:
                        storage_data = json.loads(ssh("python3 -", stdin=(HERE / "frame_storage.py").read_text(encoding="utf-8"), timeout=20))
                    except ValueError:
                        raise Failure("Unexpected response from Frame", 502) from None
                    if not isinstance(storage_data, dict):
                        raise Failure("Unexpected response from Frame", 502)
                    self.send_json(storage_data)
            elif path == "/api/running":
                self.send_json(running_games())
            elif path == "/api/steam/owned":
                self.send_json(steam_frame("owned"))
            elif path == "/api/steam/search":
                self.send_json(steam_search(url.query))
            elif path == "/api/steam/browse":
                self.send_json(steam_search(url.query, "browse"))
            elif path == "/api/steam/details":
                self.send_json(steam_search(url.query, "details"))
            elif path == "/api/webinstall/job":
                self.send_json(webinstall_job(url.query))
            elif path == "/api/shots":
                self.send_json(list_shots())
            elif path == "/api/shots/image":
                self.send_bytes(*shot_image(url.query))
            elif path == "/api/record":
                if not HEADSET_RUNTIME:
                    _clips_here()
                self.send_json((headset_recorder if HEADSET_RUNTIME else recorder).status())
            elif path == "/api/clips":
                self.send_json(list_clips())
            elif path == "/api/autosync":
                _clips_here()
                self.send_json(autosync.state())
            elif path == "/api/stream":
                self.stream_video(url.query)
            elif path == "/api/screenshot" and parse_qs(url.query).get("view") == ["panel"]:
                self.send_bytes(panel_capture(url.query), "image/png", headers=[("X-Capture-Source", "panel")])
            elif path == "/api/screenshot" and parse_qs(url.query).get("view") == ["headset"]:
                self.send_bytes(headset_view(), "image/png", headers=[("X-Capture-Source", "steamvr")])
            elif path == "/api/screenshot":
                self.send_bytes(ssh(SCREENSHOT, timeout=20, text=False), "image/png",
                                headers=[("X-Capture-Source", "gamescope")])
            else:
                self.send_json({"error": "not found"}, 404)
        except ClientGone:
            raise
        except Failure as e:
            self.send_error_json(str(e), e.status, e.apk, e.extra)
        except ValueError as e:
            self.send_json({"error": str(e)}, 400)
        except frame_android.FrameError as e:
            self.send_error_json(str(e), 502)
        except Exception as e:
            frame_telemetry.diagnostic(f"GET {path}", e)
            self.send_json({"error": f"{type(e).__name__}: {e}"}, 500)

    def do_POST(self):
        if not self.local_request():
            return
        path = urlparse(self.path).path
        meant = self.headers.get("X-Frame-Device")
        body = None
        try:
            if path == "/api/upload":
                with working(meant):
                    self.send_json(self.upload())
                return
            ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            if path == "/api/artwork/custom" and (
                ctype.startswith("image/")
                or ctype == "application/octet-stream"
                or (not ctype.startswith("application/json")
                    and ("slot=" in urlparse(self.path).query or self.headers.get("X-Artwork-Slot")))
            ):
                args = parse_qs(urlparse(self.path).query)
                kind = (args.get("kind") or [self.headers.get("X-Artwork-Kind") or ""])[0]
                item_id = (args.get("id") or [self.headers.get("X-Artwork-Id") or ""])[0]
                slot = (args.get("slot") or [self.headers.get("X-Artwork-Slot") or ""])[0]
                _custom_artwork_target(kind, item_id)
                try:
                    frame_artwork.validate_slot(slot)
                except ValueError as e:
                    raise Failure(str(e), 400) from e
                raw_len = (self.headers.get("Content-Length") or "0").strip()
                if not (raw_len.isascii() and raw_len.isdigit()):
                    raise Failure("invalid Content-Length", 400)
                length = int(raw_len)
                if length <= 0:
                    raise Failure("Image file is empty. Upload a PNG, JPEG, or GIF image.", 400)
                if length > frame_artwork.MAX_IMAGE:
                    mib = length / (1024 * 1024)
                    raise Failure(f"Image is too large ({mib:.1f} MiB). Maximum file size is 12 MiB.", 413)
                raw = self.rfile.read(length)
                if len(raw) != length:
                    raise Failure("upload interrupted", 400)
                with working(meant):
                    self.send_json(custom_artwork_upload(kind, item_id, slot, raw))
                return
            handler = POST.get(path)
            if not handler:
                self.send_json({"error": "not found"}, 404)
                return
            raw_len = (self.headers.get("Content-Length") or "0").strip()
            if not (raw_len.isascii() and raw_len.isdigit()):
                raise Failure("invalid Content-Length", 400)
            length = int(raw_len)
            limit = MAX_ARTWORK_JSON if path == "/api/artwork/custom" else MAX_JSON
            if not 0 <= length <= limit:
                raise Failure("Image is too large. Maximum file size is 12 MiB." if path == "/api/artwork/custom" else "request body too large", 413)
            body = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(body, dict):
                raise Failure("request body must be a JSON object", 400)
            if path == '/api/power' and body.get('action') == 'start' and LINK and not meant:
                raise Failure('Observation start needs the intended X-Frame-Device headset', 400)
            # Not headset work: switching headsets mustn't wait for (or refuse) these.
            with (contextlib.nullcontext() if path in NOT_HEADSET_WORK else working(meant)):
                result = handler(body)
            self.send_json(result)
        except ClientGone:
            raise
        except Failure as e:
            # A poll that couldn't reach the headset is the headset asleep or away, which the page
            # already shows; like GET /api/status, not an error to report.
            polled = (path, action_of(body)) in POLLS and frame_telemetry.link_failed(e)
            if e.status >= 500 and not polled:
                frame_telemetry.diagnostic(f"POST {path} {action_of(body)}", e)
            self.send_error_json(str(e), e.status, e.apk, e.extra)
        except (ValueError, TypeError) as e:
            self.send_json({"error": f"bad request: {e}"}, 400)
        except frame_android.FrameError as e:
            frame_telemetry.diagnostic(f"POST {path} {action_of(body)}", e)
            self.send_error_json(str(e), 502)
        except Exception as e:
            frame_telemetry.diagnostic(f"POST {path} {action_of(body)}", e)
            self.send_json({"error": f"{type(e).__name__}: {e}"}, 500)

    def connection_events(self):
        """Server-sent events: the connection state each time it changes, until the page goes.
        (The page reads it with fetch, which can send the X-Frame-UI header; EventSource can't.)"""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        self.end_headers()
        self.close_connection = True
        version = -1
        try:
            while True:
                snap = connection_state() if version < 0 else (LINK.wait(version, 15) if LINK else None)
                if snap is None:
                    if not LINK and version >= 0:
                        time.sleep(15)
                    self.wfile.write(b": still here\n\n")  # keeps proxies and the page's watchdog happy
                else:
                    version = max(snap["version"], 0)
                    self.wfile.write(b"data: " + json.dumps(snap).encode() + b"\n\n")
                self.wfile.flush()
        except OSError:
            pass  # the page went away

    def stream_video(self, query):
        """Raw H.264 of the headset view until the page disconnects (see stream_command)."""
        global _stream_proc
        remote = stream_command(query)
        ensure_master()
        # stderr goes to a file: nothing reads it while streaming, and a full
        # pipe would stall ffmpeg. It's only read if the stream fails to start.
        errors = tempfile.TemporaryFile()
        try:
            proc = subprocess.Popen([*SSH, FRAME, remote], stdin=subprocess.PIPE,
                                    stdout=subprocess.PIPE, stderr=errors)
        except BaseException:
            errors.close()
            raise
        try:
            _live_tunnels.add(proc)
            # One viewer at a time: a new stream (another tab, a reload) ends the last one.
            with _stream_lock:
                old, _stream_proc = _stream_proc, proc
            if old and old.poll() is None:
                try:
                    old.terminate()
                except OSError:
                    pass
            chunks = _pipe_reader(proc.stdout)
            # Nothing is sent until the first bytes arrive, so a failure to
            # start still comes back as a JSON error.
            first = _next_chunk(chunks, 20)
            if not first:
                try:
                    proc.kill()
                except OSError:
                    pass
                try:
                    proc.wait(timeout=5)
                except (subprocess.TimeoutExpired, OSError):
                    pass
                errors.seek(0)
                err = strip_ansi(errors.read().decode(errors="replace")).strip()
                raise Failure(err or "The Frame sent no video for 20 s")
            chunk = first
            try:
                self.send_response(200)
                self.send_header("Content-Type", "video/h264")
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Frame-Options", "DENY")
                self.send_header("Content-Security-Policy", "frame-ancestors 'none'")
                self.end_headers()
                self.close_connection = True  # the body ends when the connection does
                while chunk:
                    self.wfile.write(chunk)
                    self.wfile.flush()
                    # A stalled headset view ends the stream rather than
                    # holding this thread (and the page) forever.
                    chunk = _next_chunk(chunks, STREAM_STALL)
            except OSError:
                pass  # the page stopped watching (or stopped reading); the body has started, so no JSON
        finally:
            if proc.poll() is None:
                try:
                    proc.terminate()
                except OSError:
                    pass
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    try:
                        proc.kill()
                    except OSError:
                        pass
                    try:
                        proc.wait(timeout=5)
                    except (subprocess.TimeoutExpired, OSError):
                        pass
                except OSError:
                    pass
            for f in (proc.stdin, proc.stdout, errors):
                if f is not None:
                    try:
                        f.close()
                    except OSError:
                        pass
            _live_tunnels.discard(proc)

    def upload(self):
        """Raw file body. X-Filename names it; X-Mode is 'push', 'push-replace', 'apk' (install), 'apkinfo' (read only)
        or 'title' (a .zip or program to sideload: inspected and kept for /api/titles install)."""
        raw_name = unquote(self.headers.get("X-Filename", ""))
        name = os.path.basename(raw_name)
        mode = self.headers.get("X-Mode", "push")
        raw_len = (self.headers.get("Content-Length") or "0").strip()
        if not (raw_len.isascii() and raw_len.isdigit()):
            raise Failure("invalid Content-Length", 400)
        length = int(raw_len)
        if (not name or name in (".", "..") or name.startswith(".") or "/" in name or "\\" in raw_name
                or any(ord(c) < 32 or ord(c) == 127 for c in raw_name)):
            raise Failure("missing filename", 400)
        if length <= 0:
            raise Failure("empty upload", 400)
        if length > MAX_UPLOAD:
            raise Failure("Browser uploads are limited to 8 GiB; use the desktop app to copy larger files", 413)
        if mode in ("apk", "apkinfo") and not name.lower().endswith(".apk"):
            raise Failure("APK install needs a .apk file", 400)
        backup = None
        if mode == 'android-backup':
            backup = _android_backup(self.headers.get('X-Android-Backup'))
            if (not name.lower().endswith(('.apk', '.obb', '.xapk', '.apks', '.apkm', '.zip')) or '/' in name or '\\' in name
                    or len(backup['paths']) >= 100 or any(Path(p).name == name for p in backup['paths'])):
                raise Failure('Choose one APK and its game data, with no duplicate filenames.', 400)
        prefix = f'{ANDROID_BACKUP_TMP}{os.getpid()}-' if backup is not None else 'frame-ui-'
        tmp = Path(tempfile.mkdtemp(prefix=prefix))
        keep = False
        try:
            dest = tmp / name
            with open(dest, "wb") as f:
                remaining = length
                while remaining:
                    chunk = self.rfile.read(min(remaining, 1 << 20))
                    if not chunk:
                        raise Failure("upload interrupted", 400)
                    f.write(chunk)
                    remaining -= len(chunk)
            if backup is not None:
                with _android_backups_lock:
                    if _android_backups.get(self.headers.get('X-Android-Backup')) is not backup:
                        raise Failure('This import was cancelled. Choose the backup files again.', 400)
                    backup['paths'].append(str(dest))
                    backup['dirs'].append(str(tmp))
                    backup['plan'] = None
                    backup['time'] = time.time()
                keep = True
                return {'message': f'Read {name}', 'token': self.headers.get('X-Android-Backup')}
            if mode in ("push", "push-replace"):
                dest = server_ssh.Download(dest, replace=mode == "push-replace")
            if mode == "media":
                return push_media(dest)
            if mode == "apkinfo":
                # Read an APK for a report without installing it.
                try:
                    info = frame_android.apk_info(str(dest))
                except frame_android.FrameError as e:
                    raise Failure(str(e), 400)
                info.pop("icon_png", None)
                try:
                    frame_android.check_installable(info)
                    info["blocker"] = None
                except frame_android.FrameError as e:
                    info["blocker"] = str(e)
                return {"message": f"Read {info['label']} {info['version']}", "apk": info}
            if mode == "title":
                keep = True  # stage_title owns tmp now, and removes it on failure
                return stage_title(str(dest), temp_dir=str(tmp))
            if mode == "apk":
                # Checked here, before install(), to hand the page a blocker it can offer
                # alternatives for; report these failures the way install() would have.
                start = time.time()
                try:
                    info = frame_android.apk_info(str(dest))
                except frame_android.FrameError as e:
                    frame_android._after_install(None, None, e, start)
                    raise Failure(str(e), 400)
                try:
                    frame_android.check_installable(info)
                except frame_android.FrameError as e:
                    frame_android._after_install(info, None, e, start)
                    raise Failure(str(e), 400, {"package": info["package"], "version_code": info.get("version_code"), "blocker": str(e)})
                ensure_master()
                try:
                    display = self.headers.get("X-APK-Display", "auto")
                    if display not in ("auto", "flat", "vr"):
                        raise frame_android.FrameError("invalid APK display mode")
                    m = frame_android.install(str(dest), source=name,
                                              flatscreen=None if display == "auto" else display == "flat")
                except frame_android.FrameError as e:
                    raise Failure(str(e), 400)
                kind = "VR app" if not m['flatscreen'] else "app"
                notes = " ".join(m.get("vr_issues", []))
                return {"message": f"Installed {m['label']} as its own {kind} in the Steam library. {notes}".strip(), "app": m}
            return {"message": push_file(dest)}
        finally:
            if not keep:
                shutil.rmtree(tmp, ignore_errors=True)


class LoopbackServer(ThreadingHTTPServer):
    def server_bind(self):
        # HTTPServer.server_bind resolves socket.getfqdn(host), a reverse-DNS
        # lookup that can stall for seconds (verified on GitHub's macOS runners).
        # Loopback needs no hostname.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = "127.0.0.1", self.server_address[1]

    def handle_error(self, request, client_address):
        if not isinstance(sys.exc_info()[1], ClientGone):
            super().handle_error(request, client_address)


_ONE_SERVER = None


def one_server():
    """Only one Frame Control server per user: two would each connect, reconnect and
    edit the headsets on their own, and could move each other's installs to another
    headset. Held until this process exits. (FRAME_CONTROL_DATA_DIR gives a second,
    separate one, as the tests do. A private server, the MCP adapter's, runs alongside:
    it can't add, remove or switch headsets.)"""
    lock = frame_devices.file_lock(frame_host.data_dir("server.lock"), timeout=float(os.environ.get("FRAME_CONTROL_SERVER_WAIT") or 20))  # while the app restarts it
    try:
        lock.__enter__()
    except OSError:
        sys.exit("Frame Control is already running on this computer (the app, or a server started "
                 "from a terminal). Quit it, then try again.")
    return lock


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--port", type=int, default=int(os.environ.get("PORT", 47810)))
    ap.add_argument("--exit-on-eof", action="store_true",
                    help="stop cleanly when stdin closes (the app closes it on quit; "
                         "Windows has no SIGTERM to catch)")
    args = ap.parse_args()
    global _ONE_SERVER
    if not LOCAL and not PRIVATE:
        # Refuse before starting daemon workers: the losing process exits through
        # Python teardown, which can race TLS work and crash instead of exit 1.
        _ONE_SERVER = one_server()
    httpd = LoopbackServer(("127.0.0.1", args.port), Handler)
    sweep_tmp()
    if os.environ.get('FRAME_COMPAT_SEARCH_REPORTS') != '0':
        apk_search.compat_reports = apk_search.ReportCache(
            frame_compat_db.load, frame_catalog.reports.verdict, ttl=frame_compat_db.TTL).read
    threading.Thread(target=apk_search.warm, daemon=True).start()  # big indexes download before the first search
    frame_telemetry.start()
    frame_contact.start()
    if not LOCAL:
        server_ssh._set(
            "LINK",
            frame_link.Link(frame_devices.Registry(), env_alias=FRAME if FRAME_FROM_ENV else None,
                            mux_base=MUX_BASE, control=CONTROL, apply=route, explain=unreachable),
        )
        LINK.work_lock, LINK.work = _work_lock, lambda: _work[0]
        frame_report.link = LINK  # its connection summary goes in every report's diagnostics
        frame_report.start_ssh_check()  # ...with which ssh this is, found once in the background
        LINK.start()
        if not PRIVATE:  # one worker per user, in the app's server
            threading.Thread(target=autosync.run, args=(_stop_sync,), daemon=True).start()
    def request_shutdown(*_):
        # shutdown() must run outside the serve_forever thread. Do not raise
        # from SIGTERM: the app can send it after stdin EOF has begun cleanup.
        threading.Thread(target=httpd.shutdown, daemon=True).start()
    if not frame_host.WINDOWS:
        signal.signal(signal.SIGTERM, request_shutdown)
    if args.exit_on_eof:
        def watch_stdin():
            # os.read, not sys.stdin.buffer.read: a buffered read holds stdin's lock,
            # and if a signal stops the server first, Python aborts (SIGABRT) at exit
            # when it can't take that lock back from this thread.
            while os.read(0, 4096):
                pass
            request_shutdown()
        threading.Thread(target=watch_stdin, daemon=True).start()
    try:
        # The real port, which --port 0 leaves to the system (the iPhone app reads it from here).
        print(f"Frame Control on http://127.0.0.1:{httpd.server_address[1]}  (alias: {FRAME}; Ctrl-C to stop)", flush=True)
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        # Cleanup is already underway; later stop signals need no more workers.
        if not frame_host.WINDOWS:
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
        _power.shutdown()
        if HEADSET_RUNTIME:
            if _phone_screen:
                _phone_screen.shutdown()
            if _cast:
                _cast.shutdown()
            headset_recorder.shutdown(timeout=30)
        _stop_sync.set()
        webinstall_shutdown()
        macview.shutdown()  # close the headset's viewers before the agent goes
        # The master was started with -N, so it stays up until told to exit.
        if LINK:
            LINK.stop()
        for proc in list(_live_tunnels):  # ADB forwards and video streams cut off mid-way
            if proc.poll() is None:
                try:
                    proc.terminate()
                except OSError:
                    pass
        _purge_titles(now=float("inf"))  # unconfirmed title uploads
        # Staging folders of work still running (a patched APK mid-copy, an index
        # download): leaving below skips the cleanup their TemporaryDirectory would
        # get at interpreter exit. sweep_tmp at the next start catches any missed.
        sweep_tmp(own=True)
    # Stopped as asked, and everything above is cleaned up. Leave now, without
    # Python's interpreter teardown: daemon threads are still running (app index
    # downloads, the stdin watcher, telemetry, the headset link, request handlers)
    # and none can be stopped promptly. Tearing the interpreter down under them
    # occasionally crashed the process (SIGSEGV, seen on Python 3.13 on Linux):
    # OpenSSL's exit cleanup freed state those threads were using. That teardown
    # also runs atexit handlers and weakref finalizers; nothing here registers
    # atexit work, the only finalizers are TemporaryDirectory cleanups (swept
    # above), and the OS frees the one-server lock with the process.
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(0)


server_ssh.bind(sys.modules[__name__])
server_input.bind(sys.modules[__name__])
server_android_adb.bind(sys.modules[__name__])

if __name__ == "__main__":
    main()
