"""On-demand Frame audio metadata. Never open a playback or recording stream."""
import json
import os
import subprocess


def read(command):
    # Address the existing user socket explicitly so a read cannot autospawn
    # an audio daemon when the session is down.
    env = {**os.environ, "LC_ALL": "C"}
    runtime = env.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    env.setdefault("PULSE_SERVER", f"unix:{runtime}/pulse/native")
    try:
        result = subprocess.run(
            ["pactl", "--format=json", command], timeout=4, check=True,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env=env)
        data = json.loads(result.stdout)
        return data if isinstance(data, dict) else {}
    except (OSError, subprocess.SubprocessError, ValueError):
        return {}


def label(value):
    text = value.strip() if isinstance(value, str) else ""
    return text[:120] if text and text != "(null)" else None


def is_monitor(row):
    # pactl reports an empty sink name for a standalone input.
    relation = row.get("monitor_source")
    if isinstance(relation, str) and relation.strip() != "(null)":
        return bool(relation.strip())
    props = row.get("properties")
    kind = label(props.get("device.class")) if isinstance(props, dict) else None
    return kind == "monitor" if kind else row["name"].endswith(".monitor")


def level(volume):
    """Highest configured channel, including boosts. Missing channels aren't silence."""
    if not isinstance(volume, dict) or not volume:
        return None
    values = [v.get("value") if isinstance(v, dict) else None for v in volume.values()]
    if all(type(v) is int and 0 <= v <= 0x7fffffff for v in values):
        return round(max(values) * 100 / 65536)  # PA_VOLUME_NORM


def apps(streams, target, index):
    if type(index) is not int or not isinstance(streams, list):
        return None
    names = []
    for stream in streams:
        if not isinstance(stream, dict) or type(stream.get(target)) is not int:
            return None
        if stream[target] == index:
            props = stream.get("properties")
            name = label(props.get("application.name")) if isinstance(props, dict) else None
            names.append(name or "Unknown app")
    return sorted(names)


def direction(data, info, target, stream_key):
    rows = data.get(target + "s")
    if not isinstance(rows, list):
        return None
    devices = []
    seen = set()
    for row in rows:
        name = row.get("name") if isinstance(row, dict) else None
        if not label(name) or name in seen:
            return None  # A partial inventory could look like a disconnected device.
        seen.add(name)
        devices.append({
            "id": name,
            "label": label(row.get("description")) or name,
            "monitor": target == "source" and is_monitor(row),
            "port": label(row.get("active_port")),
            "state": label(row.get("state")),
            "muted": row.get("mute") if isinstance(row.get("mute"), bool) else None,
            "level": level(row.get("volume")),
            "apps": apps(data.get(stream_key), target, row.get("index")),
        })
    default = info.get("default_" + target + "_name")
    return {"default": default if isinstance(default, str) and default in seen else None,
            "devices": devices}


def snapshot():
    # Join streams by index within a single listing. Only endpoint names survive
    # across snapshots, since the audio server can recycle indices on reconnect.
    data = read("list")
    info = read("info") if data else {}
    return {"output": direction(data, info, "sink", "sink_inputs"),
            "input": direction(data, info, "source", "source_outputs")}


if __name__ == "__main__":
    print(json.dumps(snapshot()))
