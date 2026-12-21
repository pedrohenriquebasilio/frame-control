"""One local Beat Saber map at a time. Runs on the Frame under the mods lock."""
import base64
import hashlib
import io
import json
import os
import re
import tempfile
import zipfile
import zlib
from pathlib import Path

MAX_ZIP = 12 << 20
MAX_EXPANDED = 24 << 20
SONG_ID = re.compile(r"[0-9a-f]{64}")
NAME = re.compile(r"[\w ()+.-]{1,128}\.(dat|ogg|egg|jpg|jpeg|png)", re.I)


def unique_keys(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("Duplicate map metadata keys")
    return obj


def metadata(data):
    if len(data) > 4 << 20:
        raise ValueError("Map metadata is too large")
    obj = json.loads(data.decode("utf-8-sig"), object_pairs_hook=unique_keys)
    if not isinstance(obj, dict):
        raise ValueError("Expected a map JSON object")
    return obj


def basic_map(files):
    info = metadata(files["Info.dat"])
    name = info["_songName"]
    if not isinstance(name, str) or not name.strip() or len(name) > 200:
        raise ValueError("Missing or invalid song name")
    if not str(info["_version"]).startswith("2."):
        raise ValueError("Use a basic map with v2 Info.dat")
    audio, cover = info["_songFilename"], info["_coverImageFilename"]
    if not audio.lower().endswith((".ogg", ".egg")) or not files[audio].startswith(b"OggS"):
        raise ValueError("Missing Ogg audio")
    if not ((cover.lower().endswith(".png") and files[cover].startswith(b"\x89PNG\r\n\x1a\n"))
            or (cover.lower().endswith((".jpg", ".jpeg")) and files[cover].startswith(b"\xff\xd8\xff"))):
        raise ValueError("Missing PNG or JPEG cover")
    expected = {"Info.dat", audio, cover}
    for group in info["_difficultyBeatmapSets"]:
        if group["_beatmapCharacteristicName"] != "Standard":
            raise ValueError("Only Standard maps are supported")
        for difficulty in group["_difficultyBeatmaps"]:
            chart = difficulty["_beatmapFilename"]
            if not chart.lower().endswith(".dat") or chart in expected:
                raise ValueError("Expected a separate chart per difficulty")
            expected.add(chart)
            data = metadata(files[chart])
            if not ((str(data.get("_version")).startswith("2.") and isinstance(data.get("_notes"), list))
                    or (str(data.get("version")).startswith("3.") and isinstance(data.get("colorNotes"), list))):
                raise ValueError("Use a v2 or v3 chart")
            for part in (info, difficulty, data):
                custom = part.get("_customData") or part.get("customData") or {}
                if custom.get("_requirements") or custom.get("requirements"):
                    raise ValueError("This song requires mods")
    if len(expected) < 4 or files.keys() != expected:
        raise ValueError("Include only Info.dat, audio, cover and referenced charts")
    return name


def read_map(encoded):
    try:
        raw = base64.b64decode(encoded, validate=True)
        if len(raw) > MAX_ZIP:
            raise ValueError("Choose a ZIP up to 12 MiB")
        files, seen, remaining = {}, set(), MAX_EXPANDED
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            if len(archive.infolist()) > 16:
                raise ValueError("Too many entries")
            for entry in archive.infolist():
                name = entry.orig_filename
                if (not NAME.fullmatch(name) or name.startswith((".", " ")) or name.casefold() in seen
                        or re.match(r"(?i)(con|prn|aux|nul|com[1-9]|lpt[1-9]) *\.", name)
                        or (entry.external_attr >> 16) & 0o170000 not in (0, 0o100000)
                        or entry.flag_bits & 1 or entry.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)):
                    raise ValueError("Use unique regular map files at the root of the ZIP")
                seen.add(name.casefold())
                remaining -= entry.file_size
                if remaining < 0:
                    raise ValueError("Map expands beyond 24 MiB")
                # Bound each inflate call even if the directory understates the size.
                with archive.open(entry) as source:
                    files[name] = source.read(entry.file_size + 1)
                if len(files[name]) != entry.file_size:
                    raise ValueError("Song ZIP entry size mismatch")
        return hashlib.sha256(raw).hexdigest(), basic_map(files), files
    except (KeyError, TypeError, AttributeError, RecursionError, zipfile.BadZipFile, zlib.error, EOFError) as e:
        raise ValueError("Invalid song ZIP or missing map files") from e


def records(receipts):
    rows = []
    for path in sorted(receipts.glob("song-*.json")):
        song = path.stem[5:]
        if SONG_ID.fullmatch(song) and not path.is_symlink() and path.is_file():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if data["sha256"] == song:
                    rows.append({"id": song, "name": data["name"], "build": data["build"]})
            except (OSError, ValueError, TypeError, KeyError):
                continue  # a damaged receipt must not hide the other songs
    return rows


def import_song(levels, receipts, build, encoded, recheck):
    song, name, files = read_map(encoded)
    dest = levels / ("FC-" + song)
    receipt = receipts / f"song-{song}.json"
    if os.path.lexists(dest) or os.path.lexists(receipt):
        raise ValueError("This song already exists. No files were changed.")
    record = {"name": name, "build": build, "levels": str(levels), "sha256": song,
              "files": {key: hashlib.sha256(value).hexdigest() for key, value in files.items()}}
    receipts.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=levels.parent) as tmp:
        stage = Path(tmp) / "map"
        stage.mkdir()
        for key, value in files.items():
            (stage / key).write_bytes(value)
        recheck()
        with tempfile.TemporaryDirectory(dir=receipts) as journal:
            pending = Path(journal) / "receipt"
            pending.write_text(json.dumps(record), encoding="utf-8")
            os.link(pending, receipt)
            try:
                if os.path.lexists(dest):
                    raise ValueError("Song folder already exists")
                stage.rename(dest)
            except Exception:
                receipt.unlink()
                raise
    return {"message": "Imported one song. Launch Beat Saber to check Custom Levels."}


def remove_song(levels, receipts, song):
    if not SONG_ID.fullmatch(song):
        raise ValueError("Invalid song id")
    receipt = receipts / f"song-{song}.json"
    if receipt.is_symlink() or not receipt.is_file():
        raise ValueError("No Frame Control receipt for this song")
    data = json.loads(receipt.read_text(encoding="utf-8"))
    if data["levels"] != str(levels) or data["sha256"] != song:
        raise ValueError("Song receipt belongs to a different installation")
    dest = levels / ("FC-" + song)
    if os.path.lexists(dest):
        if dest.is_symlink() or not dest.is_dir():
            raise ValueError("Song folder was replaced")
        actual = {}
        for path in dest.iterdir():
            if (path.name not in data["files"] or path.is_symlink() or not path.is_file()
                    or path.stat().st_size > MAX_EXPANDED):
                raise ValueError("Song folder changed. Keep a backup and check it manually.")
            actual[path.name] = hashlib.sha256(path.read_bytes()).hexdigest()
        if actual != data["files"]:
            raise ValueError("Song files changed. Restore them before removing this song.")
        with tempfile.TemporaryDirectory(dir=levels.parent) as tmp:
            removed = Path(tmp) / "map"
            dest.rename(removed)
            try:
                receipt.unlink()
            except OSError:
                removed.rename(dest)
                raise
    else:  # interrupted install, or the user already removed the folder
        receipt.unlink()
    return {"message": "Removed the selected song"}
