"""Bounded local observations from existing status reads and power controls."""
import hashlib
import json
import os
import tempfile
import threading
import time

import frame_devices
import frame_host

# The visible page polls every 30 seconds. Allow two missed intervals for
# transport and scheduling jitter. A failed read always breaks continuity.
GAP_SECONDS = 90
LIMIT = 100
_lock = threading.Lock()
_unsaved = set()
_latest_poll = {}


def _path(device):
    key = hashlib.sha256(device.encode()).hexdigest()
    return frame_host.data_dir("charge-history", key + ".json")


def _read(path):
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"events": []}
    if not isinstance(state, dict) or not isinstance(state.get("events"), list):
        raise ValueError("Invalid history")
    for row in state["events"] + ([state["last"]] if "last" in state else []):
        if not isinstance(row, dict) or not isinstance(row.get("at"), int):
            raise ValueError("Invalid observation")
    return state


def _save(path, state):
    state["events"] = state["events"][-LIMIT:]
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(state, f, allow_nan=False)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _charge(row):
    return {key: row.get(key) for key in ("at", "percent", "status")}


def _observe(state, sample, counters, now):
    battery = sample.get("battery") or {}
    source = sample.get("tempSource") or {}
    current = dict(at=now, uptime=sample.get("uptime"), percent=battery.get("percent"), status=battery.get("status"),
                   boot=counters.get("boot"), suspends=counters.get("suspends"),
                   temp=sample.get("temp"), zone=source.get("zone"), name=source.get("type"))
    last = state.get("last")
    # Different servers can write this file. Compare the headset's own clock
    # before touching the last reading, pending gap or suspend count.
    if (last and current["boot"] and last.get("boot") == current["boot"]
            and None not in (last.get("uptime"), current["uptime"])
            and current["uptime"] <= last["uptime"]):
        return
    state["last"] = current
    missing = state.pop("missing", False)
    row = _charge(current)
    if last:
        elapsed = now - last["at"]
        known = bool(last.get("boot") and current["boot"])
        reboot = known and last["boot"] != current["boot"]
        slept = None
        if known and not reboot and None not in (last.get("suspends"), current["suspends"]):
            change = current["suspends"] - last["suspends"]
            if change >= 0:
                slept = change
        if missing or elapsed > GAP_SECONDS or elapsed < 0 or reboot or slept:
            row.update(before=_charge(last), reboot=reboot, sleeps=slept, clockChanged=elapsed < 0)
        else:
            if (known and elapsed > 0 and current["zone"] and current["zone"] == last.get("zone")
                    and current["name"] == last.get("name")
                    and None not in (current["temp"], last.get("temp"))):
                sample["tempTrend"] = {"previous": last["temp"], "seconds": elapsed}
            if all(last.get(k) == current[k] for k in ("percent", "status")):
                return
    state["events"].append(row)


def record(device, *, sample=None, request=None, outcome=None, started=None):
    """A missing sample marks a failed read. Storage must never block power or status."""
    counters = sample.pop("sleepCounters", {}) if sample is not None else {}
    if not device:
        return
    path = _path(device)
    with _lock:
        # In this server, also discard late failures and pre-reboot replies.
        if started is not None:
            if started < _latest_poll.get(device, started):
                return
            _latest_poll[device] = started
        try:
            with frame_devices.file_lock(path.with_suffix(".lock"), timeout=.2):
                state = _read(path)
                now = int(time.time())
                if device in _unsaved:
                    state["missing"] = True
                if request:
                    state["events"].append(dict(at=now, request=request, outcome=outcome))
                elif sample is not None:
                    _observe(state, sample, counters, now)
                elif state.get("missing") or not state.get("last"):
                    return
                else:
                    state["missing"] = True
                _save(path, state)
                _unsaved.discard(device)
        except (OSError, ValueError, TypeError, AttributeError, OverflowError, RecursionError):
            _unsaved.add(device)


def history(device, clear=False):
    path = _path(device)
    with _lock, frame_devices.file_lock(path.with_suffix(".lock"), timeout=.2):
        if clear:
            path.unlink(missing_ok=True)
            _unsaved.discard(device)
        state = _read(path)
        last = state.get("last")
        gap = bool(last and (state.get("missing") or device in _unsaved
                             or not 0 <= time.time() - last["at"] <= GAP_SECONDS))
        return {"events": state["events"], "last": _charge(last) if last else None,
                "gap": gap, "unsaved": device in _unsaved}
