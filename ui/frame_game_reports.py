"""Personal Steam play tests. Stored only in app data, outside the shared APK reports."""
import datetime
import json
import os
import re
import tempfile

import frame_host

PLATFORMS = ("frame", "pc")
CHOICES = {
    "enjoyment": ("Recommend", "Wouldn’t recommend"),
    "launch": ("Launched", "Failed"),
    "controls": ("Working", "Issues", "Unusable"),
    "performance": ("Smooth", "Uneven", "Unplayable"),
    "transfer": ("Progress appeared", "Progress missing"),
}


def _version(value):
    if not isinstance(value, str) or not re.fullmatch(r"[\w.+() -]{1,48}", value) or not value.strip():
        raise ValueError("Enter a game version or build ID (up to 48 characters).")
    return value.strip()


def _validate(data):
    if not isinstance(data, dict):
        raise ValueError("Expected a play report.")
    tested = data.get("tested")
    if not isinstance(tested, str) or not re.fullmatch(r"\d{4}-\d\d-\d\d", tested):
        raise ValueError("Enter a test date.")
    if datetime.date.fromisoformat(tested) > datetime.date.today():
        raise ValueError("The test date cannot be in the future.")
    report = {"tested": tested, "version": _version(data.get("version"))}
    for key, choices in CHOICES.items():
        value = data.get(key, "")
        if value != "" and value not in choices:
            raise ValueError(f"Invalid {key} result.")
        report[key] = value
    if not any(report[key] for key in CHOICES):
        raise ValueError("Choose at least one result.")
    if report["transfer"]:
        report["sourceVersion"] = _version(data.get("sourceVersion"))
    return report


def handle(body):
    appid, action = body.get("appid"), body.get("action")
    if type(appid) is not int or not 0 < appid <= 0xffffffff:
        raise ValueError("Invalid Steam app ID.")
    folder = frame_host.data_dir("game-reports")
    paths = {p: folder / f"{appid}-{p}.json" for p in PLATFORMS}
    try:
        if action == "read":
            reports = {}
            for platform, path in paths.items():
                try:
                    reports[platform] = _validate(json.loads(path.read_text(encoding="utf-8")))
                except FileNotFoundError:
                    pass
                except (ValueError, RecursionError):
                    reports[platform] = {"unreadable": True}
            return {"reports": reports}
        platform = body.get("platform")
        if platform not in PLATFORMS:
            raise ValueError("Choose standalone or PC.")
        path = paths[platform]
        if action == "clear":
            path.unlink(missing_ok=True)
            return {"report": None}
        if action != "save":
            raise ValueError("Invalid play report action.")
        report = _validate(body.get("report"))
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        tmp = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=folder, delete=False)
        try:
            with tmp:
                json.dump(report, tmp)
            os.replace(tmp.name, path)
        finally:
            if os.path.exists(tmp.name):
                os.unlink(tmp.name)
        return {"report": report}
    except OSError:
        raise ValueError("Cannot access local play reports. Check app storage and try again.") from None
