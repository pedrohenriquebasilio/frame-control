#!/usr/bin/env python3
"""Runs ON the Frame with frame_steam and, for Beat Saber, frame_songs.

The server sends the selected song as base64 in SONG_PAYLOAD over stdin.
Only the UEVR workflow needs a Proton prefix or downloads.

Usage: python3 - status APPID     # can UEVR run here, is it installed, is the game running
       python3 - install APPID BUILD # download the pinned official release into the game's prefix
       python3 - start APPID BUILD   # launch the game if needed, inject UEVR, confirm SteamVR frames
       python3 - uninstall APPID  # remove the managed install, preserving settings
Prints one JSON object. Errors are {"error": "..."} with exit status 1.

Verified 2026-09-29 on SteamOS 0.4.1 (build 20260925.6191901), Proton 11.0
ARM64 and SteamVR 2.18.1 with Gravitas (1067310): after injection the game has
UEVRBackend.dll loaded and SteamVR counts frame submits for it. Stereo image,
head tracking and controls were not seen: the headset was unworn (docs/mods.md).

UEVR's own injector (a .NET WPF app) is not used. Under Wine and FEX it hung
or ignored input in about one session in four, and gamescope keeps real input
away from it. Instead the official Windows embeddable Python runs INJECT_PY in
the game's Wine session, doing what the injector does on Inject.

No binaries are bundled. UEVR comes from praydog's GitHub release and Python
from python.org, each checked against a pinned hash. Files live in
<prefix>/drive_c/frame-control, never in the game's own folder, and a receipt
records what to remove.
"""
import hashlib
import http.client
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
import zipfile
from pathlib import Path

HOME = Path.home()
STEAM = HOME / ".local/share/Steam"
CACHE = HOME / ".cache/frame-control/mods"
RECEIPTS = HOME / ".local/share/frame-control/mods"
LOCK = Path("/tmp/frame-control-mods.lock")  # tmpfs: gone at reboot, never left in ~
VRCMD = "/opt/steamvr/bin/linuxarm64/vrcmd"
MANAGED = "frame-control"  # drive_c/<this> inside the game's prefix

UEVR = {"version": "1.05", "dir": "uevr-1.05",
        "license": "https://github.com/praydog/UEVR/blob/master/LICENSE",
        "url": "https://github.com/praydog/UEVR/releases/download/1.05/UEVR.zip",
        "sha256": "af4f2f91306802d7ee4e8497d483a547ac8e9a3067dbafb81324100524215d3c"}
# Windows x64 embeddable Python, to run INJECT_PY. Hash from python.org's
# release-file API (sha256_sum).
PYTHON = {"version": "3.14.7", "dir": "python-3.14.7",
          "license": "https://docs.python.org/3.14/license.html",
          "url": "https://www.python.org/ftp/python/3.14.7/python-3.14.7-embed-amd64.zip",
          "sha256": "d297e5ff019966817ad8502465176139f2d3d840fa4ed84b13bed399a6ab1f15"}
SONG_BUILD = "27062452"  # Windows x64 CustomLevels layout checked on Frame
MAX_UNPACKED = 200 << 20  # the two archives unpack to about 50 MB
MAX_DOWNLOAD = 50 << 20  # each archive is 7–13 MB

# The game's environment a second program needs to join its Wine session. Not
# WINESERVERSOCKET and friends: those are inherited file descriptors.
GAME_ENV = re.compile(r"(WINEPREFIX|WINEDLLPATH|WINEDLLOVERRIDES|WINEFSYNC|WINEDEBUG|PATH|DISPLAY|"
                      r"XDG_RUNTIME_DIR|PROTON_VR_RUNTIME|FEX_APP_CONFIG|FEX_APP_CONFIG_LOCATION|"
                      r"SteamAppId|SteamGameId|STEAM_COMPAT_DATA_PATH|WINE_LARGE_ADDRESS_AWARE)=")


# Runs under Windows Python in the game's Wine session: the steps of UEVR
# 1.05's frontend (UEVR/MainWindow.xaml.cs Inject_Clicked, UEVR/Injector.cs)
# with "Nullify VR plugins" on and the OpenVR runtime. Prints one JSON line.
INJECT_PY = r"""
import ctypes, json, os, sys
from ctypes import wintypes as W
exe, uevr, profile = sys.argv[1:4]
k32 = ctypes.WinDLL("kernel32", use_last_error=True)
H, P, SZ = W.HANDLE, ctypes.c_void_p, ctypes.c_size_t
for name, res, args in (
        ("OpenProcess", H, [W.DWORD, W.BOOL, W.DWORD]),
        ("CloseHandle", W.BOOL, [H]),
        ("VirtualAllocEx", P, [H, P, SZ, W.DWORD, W.DWORD]),
        ("VirtualFreeEx", W.BOOL, [H, P, SZ, W.DWORD]),
        ("WriteProcessMemory", W.BOOL, [H, P, P, SZ, P]),
        ("CreateRemoteThread", H, [H, P, SZ, P, P, W.DWORD, P]),
        ("WaitForSingleObject", W.DWORD, [H, W.DWORD]),
        ("GetModuleHandleW", W.HMODULE, [W.LPCWSTR]),
        ("LoadLibraryW", W.HMODULE, [W.LPCWSTR]),
        ("FreeLibrary", W.BOOL, [W.HMODULE]),
        ("GetProcAddress", P, [W.HMODULE, ctypes.c_char_p]),
        ("CreateToolhelp32Snapshot", H, [W.DWORD, W.DWORD]),
        ("Process32FirstW", W.BOOL, [H, P]), ("Process32NextW", W.BOOL, [H, P]),
        ("Module32FirstW", W.BOOL, [H, P]), ("Module32NextW", W.BOOL, [H, P])):
    fn = getattr(k32, name)
    fn.restype, fn.argtypes = res, args
INVALID = ctypes.c_void_p(-1).value

class Entry(ctypes.Structure):  # PROCESSENTRY32W
    _fields_ = [("size", W.DWORD), ("usage", W.DWORD), ("pid", W.DWORD), ("heap", ctypes.c_void_p),
                ("module", W.DWORD), ("threads", W.DWORD), ("parent", W.DWORD), ("prio", ctypes.c_long),
                ("flags", W.DWORD), ("name", W.WCHAR * 260)]

class Module(ctypes.Structure):  # MODULEENTRY32W
    _fields_ = [("size", W.DWORD), ("mid", W.DWORD), ("pid", W.DWORD), ("glbl", W.DWORD), ("proc", W.DWORD),
                ("base", ctypes.c_void_p), ("bytes", W.DWORD), ("handle", W.HMODULE),
                ("name", W.WCHAR * 256), ("path", W.WCHAR * 260)]

def fail(msg):
    print(json.dumps({"error": f"{msg} (Windows error {ctypes.get_last_error()})"})); sys.exit(1)

def snapshot(flags, pid, entry, first, next_, match):
    snap = k32.CreateToolhelp32Snapshot(flags, pid)
    if not snap or snap == INVALID:
        fail("couldn't list processes")
    try:
        entry.size = ctypes.sizeof(entry)
        ok = first(snap, ctypes.byref(entry))
        while ok:
            if match(entry):
                return entry
            ok = next_(snap, ctypes.byref(entry))
    finally:
        k32.CloseHandle(snap)

def remote_call(proc, fn, arg, wait_ms):
    t = k32.CreateRemoteThread(proc, None, 0, fn, arg, 0, None)
    if not t:
        fail("CreateRemoteThread failed")
    try:
        return k32.WaitForSingleObject(t, wait_ms) == 0  # WAIT_OBJECT_0
    finally:
        k32.CloseHandle(t)

def inject(proc, pid, name):
    path = os.path.join(uevr, name)
    data = ctypes.create_unicode_buffer(path)
    mem = k32.VirtualAllocEx(proc, None, ctypes.sizeof(data), 0x3000, 0x04)  # commit|reserve, read/write
    if not mem:
        fail(f"couldn't allocate in {exe}")
    try:
        if not k32.WriteProcessMemory(proc, mem, data, ctypes.sizeof(data), None):
            fail(f"couldn't write into {exe}")
        load = k32.GetProcAddress(k32.GetModuleHandleW("kernel32.dll"), b"LoadLibraryW")
        if not remote_call(proc, load, mem, 30000):
            fail(f"loading {name} into {exe} didn't finish in 30 s")
    finally:
        k32.VirtualFreeEx(proc, mem, 0, 0x8000)  # MEM_RELEASE
    m = snapshot(0x18, pid, Module(), k32.Module32FirstW, k32.Module32NextW,  # TH32CS_SNAPMODULE | SNAPMODULE32
                 lambda m: m.path.lower() == path.lower())
    if not m:
        fail(f"{name} didn't load into {exe}")
    return path, m.base

e = snapshot(2, 0, Entry(), k32.Process32FirstW, k32.Process32NextW,  # TH32CS_SNAPPROCESS
             lambda e: e.name.lower() == exe.lower())
if not e:
    fail(f"{exe} isn't running")
pid = e.pid
proc = k32.OpenProcess(0x1F0FFF, False, pid)  # PROCESS_ALL_ACCESS
if not proc:
    fail(f"couldn't open {exe}")
path, base = inject(proc, pid, "UEVRPluginNullifier.dll")
local = k32.LoadLibraryW(path)
fn = local and k32.GetProcAddress(local, b"nullify")
if not fn:
    fail("couldn't find UEVRPluginNullifier.dll's nullify")
offset = fn - local  # same DLL, same layout in both processes
k32.FreeLibrary(local)
# The frontend waits 2 s for nullify and carries on either way; so do we, but say so.
nullified = remote_call(proc, base + offset, None, 2000)
inject(proc, pid, "openvr_api.dll")
# The frontend saves the runtime choice in the per-game config before UEVRBackend reads it.
os.makedirs(profile, exist_ok=True)
cfg = os.path.join(profile, "config.txt")
lines = open(cfg).read().splitlines() if os.path.exists(cfg) else []
lines = [l for l in lines if not l.startswith("Frontend_RequestedRuntime=")] + ["Frontend_RequestedRuntime=openvr_api.dll"]
open(cfg, "w").write("\n".join(lines) + "\n")
inject(proc, pid, "UEVRBackend.dll")
k32.CloseHandle(proc)
print(json.dumps({"pid": pid, "nullified": nullified}))
"""


class Fail(Exception):
    pass


def libraries():
    """Steam library folders: the default one plus any in libraryfolders.vdf."""
    libs = [STEAM]
    try:
        text = (STEAM / "steamapps/libraryfolders.vdf").read_text(encoding="utf-8", errors="replace")
        libs += [Path(p.replace("\\\\", "\\")) for p in re.findall(r'"path"\s+"([^"]+)"', text)]
    except OSError:
        pass
    seen, out = set(), []
    for lib in libs:
        key = os.path.realpath(lib)
        if key not in seen:
            seen.add(key)
            out.append(lib)
    return out


def game(appid):
    """Where the game is installed and its Proton prefix, from its app manifest."""
    found = []
    for lib in libraries():
        apps = lib.resolve() / "steamapps"
        manifest = apps / f"appmanifest_{appid}.acf"
        try:
            text = manifest.read_text(encoding="utf-8")
        except FileNotFoundError:
            continue

        def field(key):
            values = re.findall(r'"' + key + r'"\s+"([^"]*)"', text, re.I)
            return values[0] if len(values) == 1 else ""

        folder, build = field("installdir"), field("buildid")
        if (manifest.is_symlink() or field("appid") != str(appid) or not folder
                or folder in (".", "..") or "/" in folder or "\\" in folder):
            raise Fail("Invalid Steam app manifest. Check the installation in Steam.")
        root = apps / "common" / folder
        if not root.is_dir() or root.resolve() != lib.resolve() / "steamapps/common" / folder:
            raise Fail("Missing or linked Steam game directory")
        found.append({"appid": appid, "name": field("name") or str(appid), "dir": root,
                      "build": build if re.fullmatch(r"[1-9][0-9]{0,11}", build) else None,
                      "complete": field("StateFlags") == "4",
                      "prefix": apps / f"compatdata/{appid}/pfx"})
    if not found:
        raise Fail(f"app {appid} isn't installed on this Frame")
    if len(found) > 1:
        raise Fail("Multiple Steam installs found. Resolve duplicate manifests in Steam first.")
    return found[0]


def windows_x64(path):
    if not path.is_file() or path.resolve() != path.absolute():
        return False
    with path.open("rb") as f:
        if f.read(2) != b"MZ":
            return False
        f.seek(60)
        f.seek(int.from_bytes(f.read(4), "little"))
        return f.read(6) == b"PE\x00\x00\x64\x86"


def steam_check(appid, stopped=False):
    """Ask the current Steam client, independently of files left on disk."""
    import frame_steam
    page = frame_steam.Page()
    try:
        state = page.eval("""(id => {
          const game = appStore.allApps.find(a => a.appid === id && a.app_type === 1);
          const running = globalThis.SteamUIStore?.RunningApps;
          const dl = new Map(downloadsStore.m_DownloadOverview || []).get("0");
          return {owned: game?.BIsOwned?.() === true && !game.BIsBorrowed?.() && !game.BIsOwnedByAnotherUser?.(),
                  installed: !!game?.local_per_client_data?.installed,
                  updating: dl?.update_appid === id,
                  running: Array.isArray(running) ? running.some(a => a.appid === id) : null};
        })(%d)""" % appid)
    finally:
        page.close()
    if not state or state.get("owned") is not True or state.get("installed") is not True:
        raise Fail("Steam must confirm that you own and have installed this game. Check your Steam sign-in.")
    if state.get("updating") or (stopped and state.get("running") is not False):
        raise Fail("Quit the game and finish Steam updates first.")


def build_problem(g):
    if not g["build"] or not g["complete"]:
        return "Steam has no complete build here. Finish updates and verify game files."


def song_layout(g):
    levels = g["dir"] / "Beat Saber_Data/CustomLevels"
    if (not windows_x64(g["dir"] / "Beat Saber.exe") or not levels.is_dir()
            or levels.resolve() != levels.absolute()):
        raise Fail("Expected the Steam Windows x64 edition with an existing CustomLevels folder.")
    if game_pid("Beat Saber.exe"):
        raise Fail("Beat Saber is running. Quit it first.")
    return levels


def song_action(action, build, payload):
    import frame_songs
    g = game(620980)

    def check():
        steam_check(620980, stopped=True)
        current = game(620980)
        if current != g or build_problem(current) or build != current["build"]:
            raise Fail("Steam build changed or incomplete. Check the game again.")
        return song_layout(current)

    levels = check()
    if action == "import-song":
        if build != SONG_BUILD:
            raise Fail(f"Song import is only checked on build {SONG_BUILD}.")
        return frame_songs.import_song(levels, RECEIPTS, build, payload, check)
    return frame_songs.remove_song(levels, RECEIPTS, payload)


def shipping_exe(game_dir):
    """The Unreal Engine game binary (…/Binaries/Win64/*-Win64-Shipping.exe), or None."""
    found = [p for p in game_dir.glob("*/Binaries/Win64/*.exe")
             if p.name.lower().endswith("-win64-shipping.exe") and p.is_file()]
    found += [p for p in game_dir.glob("Binaries/Win64/*.exe")
              if p.name.lower().endswith("-win64-shipping.exe") and p.is_file()]
    return max(found, key=lambda p: p.stat().st_size) if found else None


def game_pid(exe_name):
    """The running Wine process for this .exe (its cmdline is the Windows path)."""
    want = "\\" + exe_name.lower()
    try:
        entries = list(Path("/proc").iterdir())
    except OSError:
        return None
    for d in entries:
        if not (d.name.isascii() and d.name.isdigit()):
            continue
        try:
            cmd = (d / "cmdline").read_bytes().split(b"\0")[0].decode(errors="replace").lower()
        except OSError:
            continue
        if cmd.endswith(want):
            return int(d.name)
    return None


def loaded(pid, name):
    try:
        with open(f"/proc/{pid}/maps", encoding="utf-8", errors="replace") as f:
            return any(line.rstrip().endswith("/" + name) for line in f)
    except OSError:
        return False


def receipt_path(appid):
    return RECEIPTS / f"{appid}-uevr.json"


def read_receipt(appid):
    try:
        data = json.loads(receipt_path(appid).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("exe"), str) or not isinstance(data.get("prefix"), str):
        return None
    return data


def managed_dir(g):
    return g["prefix"] / "drive_c" / MANAGED


def launch_problem(g, exe, receipt):
    problem = build_problem(g)
    if problem:
        return problem
    if not exe or not windows_x64(exe):
        return "No Windows x64 Unreal Engine shipping executable found."
    if not g["prefix"].is_dir():
        return "No Proton prefix yet, play it once first."
    if receipt:
        if (receipt.get("appid") != g["appid"] or receipt.get("mod") != "UEVR" or receipt.get("build") != g["build"]
                or receipt.get("version") != UEVR["version"]
                or receipt["prefix"] != str(g["prefix"]) or receipt["exe"] != exe.name):
            return "Game build or mod changed, or an older receipt lacks a build. Remove UEVR and review before reinstalling."
        if not receipt.get("files") or file_hashes(managed_dir(g)) != receipt["files"]:
            return "UEVR files changed. Restore or remove the installation before playing."


def status(appid):
    g = game(appid)
    result = {"appid": appid, "name": g["name"], "build": g["build"], "blocked": build_problem(g)}
    if appid == 620:
        return dict(result, mod="Portal2VR", eligible=False, installed=False)
    if appid == 620980:
        import frame_songs
        try:
            song_layout(g)
            steam_check(appid, stopped=True)
        except Exception as e:
            result["blocked"] = str(e)
        return dict(result, mod="Custom Levels", songBuild=SONG_BUILD, songs=frame_songs.records(RECEIPTS))
    exe = shipping_exe(g["dir"])
    r = read_receipt(appid)
    pid = game_pid(exe.name) if exe else None
    return dict(result, mod="UEVR", version=r.get("version") if r else UEVR["version"],
                installedBuild=r.get("build") if r else None, blocked=launch_problem(g, exe, r),
                eligible=bool(exe), exe=exe.name if exe else None, prefix=g["prefix"].is_dir(),
                installed=bool(r), running=bool(pid), injected=bool(pid and loaded(pid, "UEVRBackend.dll")))


def file_hashes(base):
    files = {}
    for sub in (UEVR["dir"], PYTHON["dir"]):
        folder = base / sub
        if folder.is_symlink() or base.resolve() != base.absolute():
            raise Fail("Linked mod folder. Check the Proton prefix.")
        for path in folder.rglob("*"):
            if path.is_symlink():
                raise Fail("Linked file in mod folder")
            if path.is_file():
                digest = hashlib.sha256()
                with path.open("rb") as stream:
                    for block in iter(lambda: stream.read(1 << 20), b""):
                        digest.update(block)
                files[str(path.relative_to(base))] = digest.hexdigest()
    return files


def fetch(url, digest, algo):
    """Download into the cache once, and check its hash every time it's used."""
    CACHE.mkdir(parents=True, exist_ok=True)
    path = CACHE / url.rsplit("/", 1)[1]
    if not path.exists():
        part = path.with_suffix(path.suffix + ".part")
        try:
            with urllib.request.urlopen(url, timeout=60) as r, open(part, "wb") as f:
                for block in iter(lambda: r.read(1 << 20), b""):
                    if f.tell() + len(block) > MAX_DOWNLOAD:
                        raise Fail(f"{url} is bigger than expected; stopped the download")
                    f.write(block)
        except (OSError, http.client.HTTPException, Fail) as e:
            part.unlink(missing_ok=True)
            raise Fail(f"download failed: {url}: {e}")
        part.rename(path)
    h = hashlib.new(algo)
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    if h.hexdigest() != digest:
        path.unlink()
        raise Fail(f"{path.name} doesn't match its published {algo}; deleted it, try again")
    return path


def unpack(archive, dest, budget):
    """Extract a ZIP into dest, refusing anything that would land outside it."""
    root = os.path.realpath(dest)
    with zipfile.ZipFile(archive) as z:
        for info in z.infolist():
            target = os.path.realpath(os.path.join(dest, info.filename))
            if target != root and not target.startswith(root + os.sep):
                raise Fail(f"{archive.name} has an entry outside its folder: {info.filename}")
            if (info.external_attr >> 16) & 0o170000 == 0o120000:
                raise Fail(f"{archive.name} contains a symlink: {info.filename}")
            budget -= info.file_size
            if budget < 0:
                raise Fail(f"{archive.name} unpacks to more than expected")
        z.extractall(dest)
    return budget


def install(appid, expected_build=None):
    g = game(appid)
    if expected_build is not None and g["build"] != expected_build:
        raise Fail("Steam build changed. Check the game again.")
    exe = shipping_exe(g["dir"])
    r = read_receipt(appid)
    problem = launch_problem(g, exe, r)
    if problem:
        raise Fail(problem)
    if game_pid(exe.name):
        raise Fail(f"{g['name']} is running; quit it first")
    if r:
        return {"message": f"UEVR {r['version']} is already installed for {g['name']}", **status(appid)}
    steam_check(appid, stopped=True)
    base = managed_dir(g)
    targets = [base / item["dir"] for item in (UEVR, PYTHON)]
    if (base.resolve() != base.absolute() or os.path.lexists(receipt_path(appid))
            or any(os.path.lexists(t) for t in targets)):
        raise Fail("Existing files or receipt found. Check the prefix before installing.")
    archives = [(fetch(item["url"], item["sha256"], "sha256"), item["dir"]) for item in (UEVR, PYTHON)]
    fresh = not base.exists()
    moved = []
    RECEIPTS.mkdir(parents=True, exist_ok=True)
    tmp = receipt_path(appid).with_suffix(".tmp")
    if os.path.lexists(tmp):
        raise Fail("Check the unfinished mod receipt before installing.")
    base.mkdir(exist_ok=True)
    try:
        with tempfile.TemporaryDirectory(dir=base) as folder:
            stage = Path(folder)
            budget = MAX_UNPACKED
            for archive, sub in archives:
                budget = unpack(archive, stage / sub, budget)
            for need in (stage / UEVR["dir"] / "UEVRBackend.dll", stage / PYTHON["dir"] / "python.exe"):
                if not need.is_file():
                    raise Fail(f"the download has no {need.name}")
            (stage / PYTHON["dir"] / "frame_inject.py").write_text(INJECT_PY, encoding="utf-8")
            receipt = {"appid": appid, "mod": "UEVR", "version": UEVR["version"], "exe": exe.name,
                       "build": g["build"], "installed": int(time.time()), "prefix": str(g["prefix"]),
                       "remove": list(map(str, targets)), "remove_if_empty": [str(base)] if fresh else [],
                       "files": file_hashes(stage), "sources": [UEVR, PYTHON]}
            with tmp.open("x", encoding="utf-8") as f:
                json.dump(receipt, f, indent=1)
            steam_check(appid, stopped=True)
            if game(appid) != g or game_pid(exe.name):
                raise Fail("Game started or changed during download. Check it again.")
            for target in targets:
                (stage / target.name).rename(target)
                moved.append(target)
        tmp.rename(receipt_path(appid))
    except Exception:
        for target in moved:
            shutil.rmtree(target)
        if fresh:
            try:
                base.rmdir()
            except OSError:
                pass
        raise
    finally:
        tmp.unlink(missing_ok=True)
    return {"message": f"Installed UEVR {UEVR['version']} for {g['name']}", **status(appid)}


def x11_windows(display):
    """(id, name, width) for each named top-level window, via xwininfo."""
    try:
        out = subprocess.run(["xwininfo", "-root", "-tree"], env={**os.environ, "DISPLAY": display},
                             capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10).stdout
    except (OSError, subprocess.TimeoutExpired):
        return []
    return [(int(m[1], 16), m[2], int(m[3])) for m in re.finditer(r'(0x[0-9a-f]+) "([^"]*)":.*?\)\s+(\d+)x\d+', out)]


def frame_submits(appid):
    """SteamVR's count of frames the app has submitted, or None if it isn't a scene app."""
    try:
        stats = json.loads(subprocess.run([VRCMD, "--stats"], capture_output=True, text=True,
                                          encoding="utf-8", errors="replace", timeout=15).stdout)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None
    if not isinstance(stats, list):
        return None
    return next((s.get("frame_submits") for s in stats if isinstance(s, dict) and s.get("key") == f"steam.app.{appid}"), None)


def wait(what, seconds, check, step=2):
    end = time.time() + seconds
    while time.time() < end:
        v = check()
        if v is not None and v is not False:  # 0 frames is still an answer
            return v
        time.sleep(step)
    raise Fail(f"timed out waiting for {what}")


def start(appid, expected_build=None):
    g = game(appid)
    if expected_build is not None and g["build"] != expected_build:
        raise Fail("Steam build changed. Check the game again.")
    r = read_receipt(appid)
    if not r:
        raise Fail(f"UEVR isn't installed for {g['name']}")
    problem = launch_problem(g, shipping_exe(g["dir"]), r)
    if problem:
        raise Fail(problem)
    steam_check(appid)
    exe = r["exe"]
    pid = game_pid(exe)
    if pid and loaded(pid, "UEVRBackend.dll"):
        return {"message": f"UEVR is already running in {g['name']}", "frame_submits": frame_submits(appid), **status(appid)}
    if not pid:
        subprocess.Popen(["steam", f"steam://rungameid/{appid}"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         env={**os.environ, "DISPLAY": os.environ.get("DISPLAY", ":0")}, start_new_session=True)
        pid = wait(f"{g['name']} to start", 120, lambda: game_pid(exe))
    try:
        environ = Path(f"/proc/{pid}/environ").read_text(encoding="utf-8", errors="replace")
    except OSError:
        raise Fail(f"{exe} exited") from None
    game_env = dict(line.split("=", 1) for line in environ.split("\0") if GAME_ENV.match(line))
    display = game_env.get("DISPLAY")
    if not display or "WINEPREFIX" not in game_env:
        raise Fail(f"{exe} doesn't look like a Proton game process")
    # UEVR hooks the game's D3D11/12 device, so wait for its window. Proton's
    # own helper windows ("Steam", "Default IME", …) are small.
    wait("the game window", 90, lambda: any(w[2] >= 640 for w in x11_windows(display)))
    time.sleep(10)
    if (game(appid) != g or os.path.realpath(game_env["WINEPREFIX"]) != str(g["prefix"].resolve())
            or game_env.get("SteamAppId", str(appid)) != str(appid)):
        raise Fail("The running game does not match the installed build and prefix.")
    # Our own environment (HOME and the rest) under the game's Wine settings.
    env = {**os.environ, **game_env}
    base = f"C:\\{MANAGED}"
    profile = f"C:\\users\\steamuser\\AppData\\Roaming\\UnrealVRMod\\{Path(exe).stem}"
    try:
        out = subprocess.run(["wine", f"{base}\\{PYTHON['dir']}\\python.exe", f"{base}\\{PYTHON['dir']}\\frame_inject.py",
                              exe, f"{base}\\{UEVR['dir']}", profile], env=env, capture_output=True, text=True,
                             encoding="utf-8", errors="replace", timeout=120, stdin=subprocess.DEVNULL,
                             cwd=str(Path(r["prefix"]) / "drive_c" / MANAGED))
    except subprocess.TimeoutExpired:
        raise Fail("the injection step didn't finish in 2 minutes") from None
    except OSError as e:
        raise Fail(f"couldn't run wine: {e}") from None
    reply = None
    for line in reversed(out.stdout.splitlines()):
        try:
            parsed = json.loads(line)
        except ValueError:
            continue
        if isinstance(parsed, dict):
            reply = parsed
            break
    if not reply or "error" in reply:
        err_msg = (reply or {}).get("error")
        fallback = (out.stderr.strip().splitlines() or ["no output"])[-1]
        raise Fail("UEVR injection failed: " + (str(err_msg) if err_msg else fallback))
    try:
        wait("UEVRBackend.dll to load in the game", 20, lambda: loaded(pid, "UEVRBackend.dll"))
    except Fail:
        raise Fail(f"the injection reported success but {exe} has no UEVRBackend.dll") from None
    submits = None
    try:
        submits = wait("SteamVR frames", 30, lambda: frame_submits(appid))
    except Fail:
        pass
    return {"message": f"UEVR injected into {g['name']}" + ("; SteamVR is receiving its frames" if submits is not None
                                                            else "; SteamVR hasn't reported frames from it yet"),
            "frame_submits": submits, **status(appid)}


def uninstall(appid):
    r = read_receipt(appid)
    if not r:
        raise Fail(f"UEVR isn't installed for app {appid}")
    if game_pid(r["exe"]):
        raise Fail("the game is running; quit it first")
    prefix = Path(r["prefix"])
    if prefix not in [lib.resolve() / f"steamapps/compatdata/{appid}/pfx" for lib in libraries()]:
        raise Fail(f"receipt names a prefix that isn't app {appid}'s")
    base = managed_dir({"prefix": prefix})
    targets = [base / item["dir"] for item in (UEVR, PYTHON)]
    if (r.get("appid") != appid or r.get("mod") != "UEVR" or r.get("remove") != list(map(str, targets))
            or base.resolve() != base.absolute()):
        raise Fail("receipt lists a path Frame Control didn't create")
    # Older receipts have no inventory. Move their two directories aside intact.
    files = file_hashes(base)
    backup = None
    if "files" not in r and any(target.exists() for target in targets):
        backup = Path(tempfile.mkdtemp(prefix="previous-uevr-", dir=base))
        for target in targets:
            if target.exists():
                target.rename(backup / target.name)
    elif any(r["files"].get(k) != v for k, v in files.items()):
        raise Fail("Mod files changed. Move your edits aside before removing UEVR.")
    else:
        for target in targets:
            shutil.rmtree(target, ignore_errors=True)
    if any(os.path.lexists(t) for t in targets):
        raise Fail("couldn't remove UEVR. Try Remove again.")
    if r.get("remove_if_empty") == [str(base)]:
        try:
            base.rmdir()
        except OSError:
            pass
    receipt_path(appid).unlink()
    if not any(RECEIPTS.glob("*-uevr.json")):  # no other game uses the downloads
        for artifact in (UEVR, PYTHON):
            (CACHE / artifact["url"].rsplit("/", 1)[1]).unlink(missing_ok=True)
        try:
            CACHE.rmdir()
        except OSError:
            pass
        try:
            RECEIPTS.rmdir()
        except OSError:
            pass
    message = f"Removed UEVR. Earlier files saved in drive_c/{MANAGED}/{backup.name}." if backup else "Removed UEVR"
    return {"message": message, "appid": appid, "removed": list(map(str, targets))}


def main(argv, payload=None):
    if (len(argv) not in (2, 3) or argv[0] not in ("status", "install", "start", "uninstall", "import-song", "remove-song")
            or not (argv[1].isascii() and argv[1].isdigit() and int(argv[1]) > 0)):
        raise Fail("usage: status|install|start|uninstall APPID")
    action, appid = argv[0], int(argv[1])
    if action == "status":
        return status(appid)
    if (action in ("import-song", "remove-song")) != (appid == 620980) or appid == 620:
        raise Fail("Unsupported mod action for this game")
    import fcntl  # only on the Frame; the server and its tests also import this module on Windows
    # One change at a time, or an uninstall could delete what an install is moving in.
    LOCK.parent.mkdir(parents=True, exist_ok=True)
    with open(LOCK, "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise Fail("another mod action is still running on the Frame; try again when it finishes") from None
        if action == "uninstall":
            return uninstall(appid)
        if len(argv) != 3 or not argv[2]:
            raise Fail("Steam build changed. Check the game again.")
        if appid == 620980:
            return song_action(action, argv[2], payload)
        return {"install": install, "start": start}[action](appid, argv[2])


if __name__ == "__main__":
    try:
        print(json.dumps(main(sys.argv[1:], globals().get("SONG_PAYLOAD"))))
    except (Fail, ValueError) as e:
        print(json.dumps({"error": str(e), "status": 400}))
        sys.exit(1)
    except Exception as e:  # still one JSON object, for the server to show
        print(json.dumps({"error": f"{type(e).__name__}: {e}"}))
        sys.exit(1)
