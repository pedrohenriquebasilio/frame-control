"""One-shot focus check and bounded typing on the Frame. Never read field values."""
import hashlib
import json
from pathlib import Path
import re
import subprocess
import time

import frame_touch as touch


def panel():
    props = touch.gamescope()[1]
    windows = props.get("GAMESCOPE_FOCUSED_WINDOW")
    display = touch.focus_display(props)
    if (not display or not windows or len(windows) != 1 or not windows[0]
            or len(props.get("GAMESCOPE_FOCUSABLE_WINDOWS", [])) % 3):
        return None
    matches = [row for row in touch.focusable(props) if row[0] == windows[0]]
    if len(matches) != 1 or not matches[0][2]:
        return None
    return (display, *matches[0])


# Android 11 dumps the active client's EditorInfo after its input history.
# Filter in the container. Exclude hints, selections, extras and historic fields.
EDITOR_QUERY = r"""dumpsys window displays | grep 'mCurrentFocus='
dumpsys input_method | sed -n '
/^Warning: Current input method client/p
/^  mCurrentTextBoxAttribute:$/,/^  mServedInputConnectionWrapper=/ {
  /^    inputType=/p
  /^    packageName=/p
  /^  mServedInputConnectionWrapper=/p
}'"""


def android_editor(container):
    out = subprocess.run(["podman", "exec", container, "/system/bin/sh", "-c", EDITOR_QUERY],
                         capture_output=True, text=True, timeout=touch.budget(3), check=True).stdout
    if ("Warning:" in out or out.count("mCurrentFocus=") != 1 or out.count("inputType=") != 1
            or out.count("packageName=") != 1):
        return None
    window = re.search(r"mCurrentFocus=Window\{(\w+) u\d+ ([\w.]+)/", out)
    field = re.search(r"packageName=([\w.]+)(?: autofillId=(\S+))? fieldId=(0x[\da-fA-F]+|-?\d+)", out)
    kind = re.search(r"inputType=(0x[\da-fA-F]+|\d+)", out)
    connection = re.search(r"mServedInputConnectionWrapper=(\S+)", out)
    if (not window or not field or not kind or window[2] != field[1]
            or not connection or connection[1] == "null"):
        return None
    # Android InputType: only ordinary text. Exclude password, visible password,
    # web password and all numeric (including PIN) and unknown variations.
    value = int(kind[1], 0)
    if (value & 0xfff) not in (1, 0x11, 0x21, 0x31, 0x41, 0x51, 0x61, 0x71, 0xa1, 0xb1, 0xd1):
        return None
    return window[1], *field.groups(), value, connection[1]


def destination(identity):
    if not identity:
        return {"surface": "unknown"}
    display, window, app, pid = identity
    details = {"display": display, "window": window, "app": app}
    if app in (2001947812, 2001947813):
        return dict(details, surface="control")
    # Frame Control viewers use frame_macview.panel_id. Their inner focus
    # belongs to a different machine, even when their panel has focus.
    if 2_001_000_000 <= app < 2_002_000_000:
        return dict(details, surface="viewer")
    comm = Path(f"/proc/{pid}/comm").read_text().strip()
    editor = None
    if comm in touch.DESKTOP:
        surface = "desktop"
    elif app == 3056000 or 2_800_000_000 <= app < 2_870_000_000 or app == 2873873873:
        surface = "android"
        container = "lepton-dev" if app == 3056000 else f"lepton-steamlaunch-{app}"
        try:
            editor = android_editor(container)
        except (OSError, subprocess.SubprocessError):
            editor = None
        if not editor or panel() != identity:
            return dict(details, surface="android")
        details["package"] = editor[1]
    elif comm in ("steam", "steamwebhelper"):
        surface = "steam"
    else:
        return dict(details, surface="other")
    # Do not include a window title, editor contents or the typed text.
    key = json.dumps([identity, surface, editor]).encode()
    return dict(details, surface=surface, target=hashlib.sha256(key).hexdigest())


def run(request):
    if request["action"] == "check":
        return destination(panel())
    # Check the panel for every character. Re-read the more expensive
    # Android editor metadata at least every eight characters.
    gs = touch.Gamescope()
    touch.DEADLINE[0] = time.monotonic() + 30
    try:
        gs.wait_ready()
        initial = panel()
        for i, ch in enumerate(request["text"]):
            if i and panel() != initial:
                return {"state": "partial"}
            if i % 8 == 0 and destination(initial).get("target") != request["target"]:
                return {"state": "partial" if i else "changed"}
            if not gs.pump() or gs.device is None:
                return {"state": "interrupted"}
            gs.text(ch)
        return {"state": "sent"}
    finally:
        touch.DEADLINE[0] = None
        gs.close()
