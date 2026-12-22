"""End-to-end backend, synthetic offline headset, and real browser UI tests for
universal reference import of externally sideloaded apps (ui/frame_existing.py).
"""
import sandbox  # noqa: F401  (first: keeps tests off real data and services)
import base64
import hashlib
import http.client
import importlib.util
import io
import json
import os
import selectors
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "ui"))

import apk_fixtures  # noqa: E402
import frame_android  # noqa: E402
import frame_existing  # noqa: E402
import frame_headset  # noqa: E402
import frame_titles  # noqa: E402
import server  # noqa: E402
from test_framey_textfield_browser import BROWSER, wait_browser_group  # noqa: E402


# ---- Synthetic binary shortcuts.vdf builder ---------------------------------

def _vdf_str(key, val):
    return b"\x01" + key.encode("utf-8") + b"\x00" + val.encode("utf-8") + b"\x00"


def _vdf_u32(key, val):
    return b"\x02" + key.encode("utf-8") + b"\x00" + struct.pack("<I", val & 0xFFFFFFFF)


def _vdf_map(key, body):
    return b"\x00" + key.encode("utf-8") + b"\x00" + body + b"\x08"


def build_shortcuts_vdf(entries):
    parts = []
    for idx, e in enumerate(entries):
        body = b""
        if "appid" in e and e["appid"] is not None:
            body += _vdf_u32("appid", e["appid"])
        body += _vdf_str("AppName", e.get("name", ""))
        body += _vdf_str("Exe", e.get("exe", ""))
        body += _vdf_str("StartDir", e.get("start_dir", ""))
        body += _vdf_str("LaunchOptions", e.get("launch_options", ""))
        if e.get("devkit_gameid"):
            body += _vdf_str("DevkitGameID", e["devkit_gameid"])
        if e.get("vr"):
            body += _vdf_u32("OpenVR", 1)
        parts.append(_vdf_map(str(idx), body))
    return _vdf_map("shortcuts", b"".join(parts)) + b"\x08"


def make_test_apk(package):
    res = apk_fixtures.resources({(1, "", 0): {0: 1, 1: 2}})
    man = apk_fixtures.manifest(package, 0x7F010000, 0x7F010001, 29)
    return apk_fixtures.apk({"AndroidManifest.xml": man, "resources.arsc": res})


def snapshot_tree(root):
    """Hash every regular file and symlink target under root to prove zero mutations."""
    root = Path(root)
    snap = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        for name in sorted(filenames) + [d for d in dirnames if os.path.islink(os.path.join(dirpath, d))]:
            p = Path(dirpath) / name
            rel = str(p.relative_to(root))
            if p.is_symlink():
                snap[rel] = ("symlink", os.readlink(p))
            elif p.is_file():
                snap[rel] = ("file", hashlib.sha256(p.read_bytes()).hexdigest())
    return snap


def make_synthetic_headset(root, *, machine_id="synthetic-headset-alpha-0001"):
    """Populate a realistic offline Steam Frame filesystem under root."""
    home = Path(root) / "home"
    bin_dir = Path(root) / "bin"
    etc_dir = Path(root) / "etc"
    log_file = Path(root) / "commands.log"
    outside_dir = Path(root) / "outside"
    for d in (home, bin_dir, etc_dir, outside_dir):
        d.mkdir(parents=True, exist_ok=True)
    (etc_dir / "machine-id").write_text(machine_id + "\n", encoding="utf-8")
    (outside_dir / "secret.sh").write_text("#!/bin/sh\necho outside\n", encoding="utf-8")

    # 1. Frame Control managed Android app (should be marked already_managed, never offered for import)
    fc_dir = home / "Applications/Android/org.fc.managed"
    fc_dir.mkdir(parents=True)
    (fc_dir / "app.apk").write_bytes(make_test_apk("org.fc.managed"))
    (fc_dir / "launch.sh").write_text("#!/bin/bash\n# lepton\n", encoding="utf-8")
    (fc_dir / "launch.sh").chmod(0o755)
    (fc_dir / "instance.id").write_text("2800001001", encoding="utf-8")
    (fc_dir / "meta.json").write_text(json.dumps({
        "package": "org.fc.managed",
        "label": "FC Managed App",
        "version": "1.0",
        "instance": 2800001001,
        "shortcut": 3100000001,
        "flatscreen": True,
        "vr": False,
    }), encoding="utf-8")

    # 2. External sideloader Android/Lepton app (outside ~/Applications/Android, launched via Steam shortcut)
    ext_and_dir = home / "SideQuestApps/QuestMediaPlayer"
    ext_and_dir.mkdir(parents=True)
    (ext_and_dir / "player.apk").write_bytes(make_test_apk("org.external.mediaplayer"))
    (ext_and_dir / "run-lepton.sh").write_text(
        '#!/bin/bash\nexport STEAM_COMPAT_INSTALL_PATH="$PWD"\nexec lepton waitforexitandrun -- "$PWD/player.apk"\n',
        encoding="utf-8",
    )
    (ext_and_dir / "run-lepton.sh").chmod(0o755)
    (ext_and_dir / "lepton-show-flatscreen").write_text("", encoding="utf-8")
    (ext_and_dir / "instance.id").write_text("2800002222", encoding="utf-8")
    (ext_and_dir / "save-data.json").write_text('{"progress": 42}\n', encoding="utf-8")

    # 3. Unmanaged ~/Applications/Android folder linked by a Steam shortcut (no meta.json)
    unmanaged_vr = home / "Applications/Android/org.external.vrgame"
    unmanaged_vr.mkdir(parents=True)
    (unmanaged_vr / "app.apk").write_bytes(make_test_apk("org.external.vrgame"))
    (unmanaged_vr / "launch.sh").write_text("#!/bin/bash\nexec lepton waitforexitandrun -- app.apk\n", encoding="utf-8")
    (unmanaged_vr / "launch.sh").chmod(0o755)
    (unmanaged_vr / "save.dat").write_bytes(b"vr-save-bytes")

    # 4. Unmanaged ~/Applications/Android folder WITHOUT any Steam shortcut (reference only)
    unlinked_and = home / "Applications/Android/org.unlinked.reader"
    unlinked_and.mkdir(parents=True)
    (unlinked_and / "app.apk").write_bytes(make_test_apk("org.unlinked.reader"))
    (unlinked_and / "lepton-show-flatscreen").write_text("", encoding="utf-8")

    # 5. Ambiguous ~/Applications/Android folder (APK package mismatches folder name)
    mismatch_dir = home / "Applications/Android/org.folder.mismatch"
    mismatch_dir.mkdir(parents=True)
    (mismatch_dir / "app.apk").write_bytes(make_test_apk("org.different.pkg"))

    # 6. Unsupported symlink escaping $HOME inside ~/Applications/Android
    os.symlink(str(outside_dir), str(home / "Applications/Android/org.escape.link"))

    # 7. External Android APK installed inside Lepton Development compatdata/3056000
    lepton_dev_pkg = home / ".local/share/Steam/steamapps/compatdata/3056000/internal/data/app/org.adb.sideloaded-1/base.apk"
    lepton_dev_pkg.parent.mkdir(parents=True)
    lepton_dev_pkg.write_bytes(make_test_apk("org.adb.sideloaded"))

    # 8. External non-Steam native app (AppImage)
    heroic = home / "Apps/Heroic/heroic.AppImage"
    heroic.parent.mkdir(parents=True)
    heroic.write_bytes(b"\x7fELF" + b"\x00" * 60)
    heroic.chmod(0o755)
    (heroic.parent / "saves.txt").write_text("my-heroic-saves\n", encoding="utf-8")

    # 9. Devkit games: one FC-managed, one external Valve Devkit, one reserved name
    fc_devkit = home / "devkit-game/FCManagedGame"
    fc_devkit.mkdir(parents=True)
    (home / "devkit-game/FCManagedGame-framecontrol.json").write_text(
        json.dumps({"id": "FCManagedGame", "name": "FC Managed Game", "shortcut": 3100000010}),
        encoding="utf-8",
    )
    ext_devkit = home / "devkit-game/ValveClientBuild"
    ext_devkit.mkdir(parents=True)
    (home / "devkit-game/ValveClientBuild-settings.json").write_text(
        json.dumps({"compat_tool": "proton-experimental"}),
        encoding="utf-8",
    )
    (home / "devkit-game/ValveClientBuild-argv.json").write_text(json.dumps(["game.exe"]), encoding="utf-8")
    (ext_devkit / "game.exe").write_bytes(b"MZ" + b"\x00" * 62)
    (home / "devkit-game/steamvr").mkdir(parents=True)  # reserved -> unsupported

    # 10. Desktop entries: one standalone native, one stale (missing target), one Flatpak duplicate
    desk_dir = home / ".local/share/applications"
    desk_dir.mkdir(parents=True)
    tool_bin = home / "Apps/LocalTool/tool"
    tool_bin.parent.mkdir(parents=True)
    tool_bin.write_text("#!/bin/sh\necho tool\n", encoding="utf-8")
    tool_bin.chmod(0o755)
    (desk_dir / "local-tool.desktop").write_text(
        f"[Desktop Entry]\nType=Application\nName=Local Native Tool\nExec={tool_bin}\n",
        encoding="utf-8",
    )
    (desk_dir / "broken-tool.desktop").write_text(
        f"[Desktop Entry]\nType=Application\nName=Missing Desktop Tool\nExec={home}/Apps/DoesNotExist/run\n",
        encoding="utf-8",
    )
    (desk_dir / "firefox-dup.desktop").write_text(
        "[Desktop Entry]\nType=Application\nName=Firefox\nExec=flatpak run org.mozilla.firefox\n",
        encoding="utf-8",
    )

    # 11. Steam shortcuts.vdf for active account 111111
    acct1_cfg = home / ".local/share/Steam/userdata/111111/config"
    acct1_cfg.mkdir(parents=True)
    shortcuts_acct1 = [
        # Already FC-managed Android shortcut
        {"appid": 3100000001, "name": "FC Managed App", "exe": f'"{fc_dir}/launch.sh"', "start_dir": f'"{fc_dir}"'},
        # External Android/Lepton shortcut
        {"appid": 3200000101, "name": "Quest Media Player", "exe": f'"{ext_and_dir}/run-lepton.sh"', "start_dir": f'"{ext_and_dir}"'},
        # Unmanaged ~/Applications/Android VR shortcut
        {"appid": 3200000102, "name": "External VR Game", "exe": f'"{unmanaged_vr}/launch.sh"', "start_dir": f'"{unmanaged_vr}"', "vr": True},
        # External Non-Steam native shortcut
        {"appid": 3200000103, "name": "Heroic Games", "exe": f'"{heroic}"', "start_dir": f'"{heroic.parent}"'},
        # Flatpak-backed Steam shortcut (deduplicated with Flatpak list!)
        {"appid": 3200000104, "name": "Firefox", "exe": f'"{bin_dir}/flatpak"', "launch_options": "run org.mozilla.firefox"},
        # External Devkit shortcut (deduplicated with ~/devkit-game/ValveClientBuild!)
        {"appid": 3200000105, "name": "Valve Client Build", "exe": f'"{ext_devkit}/game.exe"', "start_dir": f'"{ext_devkit}"', "devkit_gameid": "ValveClientBuild"},
        # Stale shortcut (missing target exe)
        {"appid": 3200000106, "name": "Deleted Old Game", "exe": f'"{home}/Apps/Gone/game.sh"', "start_dir": f'"{home}/Apps/Gone"'},
        # Duplicate shortcut ID (appears twice -> ambiguous)
        {"appid": 3200000107, "name": "Dup Entry A", "exe": f'"{heroic}"', "start_dir": f'"{heroic.parent}"'},
        {"appid": 3200000107, "name": "Dup Entry B", "exe": f'"{heroic}"', "start_dir": f'"{heroic.parent}"'},
        # Unsupported shortcut (missing name)
        {"appid": 3200000108, "name": "", "exe": f'"{heroic}"'},
    ]
    (acct1_cfg / "shortcuts.vdf").write_bytes(build_shortcuts_vdf(shortcuts_acct1))

    # 12. Fake flatpak, podman, steam, and devkit-utils in bin_dir
    def write_bin(name, body):
        p = bin_dir / name
        p.write_text("#!" + sys.executable + "\n" + body, encoding="utf-8")
        p.chmod(0o755)
        return p

    write_bin("python3", f"""
import os, sys
os.execv({sys.executable!r}, [{sys.executable!r}, *sys.argv[1:]])
""")
    write_bin("flatpak", """
import sys
if sys.argv[1:3] == ['list', '--app']:
    print('org.mozilla.firefox\\tFirefox\\t130.0\\tuser')
    print('org.videolan.VLC\\tVLC\\t3.0.21\\tuser')
""")
    write_bin("podman", """
import sys
if sys.argv[1:2] == ['ps']:
    print('')
""")
    write_bin("steam", f"""
import sys, pathlib
with pathlib.Path({str(log_file)!r}).open('a', encoding='utf-8') as f:
    f.write('steam ' + ' '.join(sys.argv[1:]) + '\\n')
""")
    # Fake devkit-utils on synthetic Frame for safe Devkit open verification
    devkit_utils = home / "devkit-utils"
    devkit_utils.mkdir(parents=True)
    for fn in ("steam-devkit-rpc",):
        p = devkit_utils / fn
        p.write_text(f"""#!{sys.executable}
import sys, pathlib
with pathlib.Path({str(log_file)!r}).open('a', encoding='utf-8') as f:
    f.write('devkit-rpc ' + ' '.join(sys.argv[1:]) + '\\n')
print('success')
""", encoding="utf-8")
        p.chmod(0o755)

    return {
        "root": Path(root),
        "home": home,
        "bin": bin_dir,
        "etc": etc_dir,
        "log": log_file,
        "heroic": heroic,
        "ext_and_dir": ext_and_dir,
        "acct1_vdf": acct1_cfg / "shortcuts.vdf",
    }


def run_probe_against_headset(hs, *, active_account=None, steam_running=False, extra_accounts=(), cef_shortcuts=()):
    """Execute the REAL frame_existing._build_probe_script() locally against a synthetic Frame."""
    script = frame_existing._build_probe_script()
    # Patch /etc/machine-id path to the synthetic headset's etc/machine-id
    script = script.replace('"/etc/machine-id"', repr(str(hs["etc"] / "machine-id")))
    # Optionally stub _cef_probe() cleanly when testing active Steam CEF account switches
    if steam_running:
        cef_override = {
            "running": True,
            "active_account": active_account,
            "running_appids": [],
            "shortcuts": list(cef_shortcuts),
        }
        script = script.replace(
            "cef = _cef_probe()",
            f"cef = {cef_override!r}",
        )
    else:
        script = script.replace("cef = _cef_probe()", 'cef = {"running": False}')

    env = {
        **os.environ,
        "HOME": str(hs["home"]),
        "PATH": str(hs["bin"]) + os.pathsep + os.environ.get("PATH", ""),
    }
    res = subprocess.run(
        [sys.executable, "-"],
        input=script,
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )
    if res.returncode != 0:
        raise AssertionError(f"probe script failed: {res.stderr}\n{res.stdout}")
    return json.loads(res.stdout.strip().splitlines()[-1])


@unittest.skipIf(os.name == "nt", "POSIX synthetic Frame filesystem")
class SyntheticHeadsetDiscoveryAndLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="fc-existing-test-")
        self.addCleanup(self.tmp.cleanup)
        self.data_dir = Path(self.tmp.name) / "data"
        self.data_dir.mkdir()
        self.old_data_env = os.environ.get("FRAME_CONTROL_DATA_DIR")
        os.environ["FRAME_CONTROL_DATA_DIR"] = str(self.data_dir)
        self.addCleanup(self._restore_env)
        frame_existing.clear_scans()
        self.hs = make_synthetic_headset(Path(self.tmp.name) / "headset-a", machine_id="headset-alpha-1111")

    def _restore_env(self):
        frame_existing.clear_scans()
        if self.old_data_env is None:
            os.environ.pop("FRAME_CONTROL_DATA_DIR", None)
        else:
            os.environ["FRAME_CONTROL_DATA_DIR"] = self.old_data_env

    def test_discovery_classifies_all_sources_and_edge_cases_without_mutations(self):
        before = snapshot_tree(self.hs["home"])
        probe = run_probe_against_headset(self.hs)
        report = frame_existing.analyze_probe(probe, saved_items=(), device_id="dev-a")

        self.assertEqual(report["steam_account"], "111111")
        self.assertEqual(report["steam_account_state"], "inferred_single")

        # Already managed by Frame Control must NOT appear in importable candidates
        managed_names = {m["name"] for m in report["already_managed"]}
        self.assertIn("FC Managed App", managed_names)
        self.assertIn("FC Managed Game", managed_names)

        by_name = {c["name"]: c for c in report["candidates"]}
        self.assertNotIn("FC Managed App", by_name)
        self.assertNotIn("FC Managed Game", by_name)

        # External Android/Lepton shortcut outside ~/Applications/Android
        qmp = by_name["Quest Media Player"]
        self.assertEqual(qmp["kind"], "android_shortcut")
        self.assertEqual(qmp["package"], "org.external.mediaplayer")
        self.assertEqual(qmp["vr"], False)
        self.assertTrue(qmp["launch_supported"])
        self.assertEqual(qmp["launcher"]["method"], "steam_shortcut")
        self.assertEqual(qmp["launcher"]["appid"], 3200000101)
        self.assertTrue(qmp["recommended"])

        # Unmanaged ~/Applications/Android merged with its Steam shortcut (no duplicate!)
        vr = by_name["External VR Game"]
        self.assertEqual(vr["kind"], "android_shortcut")
        self.assertEqual(vr["package"], "org.external.vrgame")
        self.assertTrue(vr["vr"])
        self.assertTrue(vr["launch_supported"])

        # Unmanaged ~/Applications/Android without Steam shortcut -> reference only
        unlinked = next(c for c in report["candidates"] if c.get("package") == "org.unlinked.reader")
        self.assertEqual(unlinked["kind"], "android_unlinked")
        self.assertFalse(unlinked["launch_supported"])

        # External APK in Lepton Development compatdata/3056000
        lepton_adb = next(c for c in report["candidates"] if c.get("package") == "org.adb.sideloaded")
        self.assertEqual(lepton_adb["kind"], "android_lepton")
        self.assertFalse(lepton_adb["launch_supported"])
        self.assertTrue(any("LEPTON_NO_CLEANUP=1" in n for n in lepton_adb["notes"]))

        # Non-Steam native shortcut (Heroic AppImage)
        heroic = by_name["Heroic Games"]
        self.assertEqual(heroic["kind"], "shortcut")
        self.assertTrue(heroic["launch_supported"])
        self.assertEqual(heroic["launcher"]["appid"], 3200000103)

        # External Devkit game (deduplicated with shortcut, safe open via Devkit)
        devkit = by_name["Valve Client Build"]
        self.assertEqual(devkit["kind"], "devkit")
        self.assertEqual(devkit["devkit_id"], "ValveClientBuild")
        self.assertTrue(devkit["launch_supported"])
        self.assertEqual(devkit["already_visible_in"], "Games → Sideloaded")

        # Flatpak with Steam shortcut (deduplicated with both shortcut and firefox-dup.desktop!)
        ff = by_name["Firefox"]
        self.assertEqual(ff["kind"], "flatpak")
        self.assertTrue(ff["launch_supported"])
        self.assertEqual(ff["launcher"]["method"], "steam_shortcut")
        self.assertEqual(sum(1 for c in report["candidates"] if c["name"] == "Firefox"), 1)

        # Standalone Flatpak without shortcut -> reference only, not pre-selected
        vlc = by_name["VLC"]
        self.assertEqual(vlc["kind"], "flatpak")
        self.assertFalse(vlc["launch_supported"])
        self.assertFalse(vlc["recommended"])

        # Standalone .desktop entry -> reference only (never executes raw Exec=)
        tool = by_name["Local Native Tool"]
        self.assertEqual(tool["kind"], "native_desktop")
        self.assertFalse(tool["launch_supported"])

        # Skipped: stale, duplicate/ambiguous, unsupported
        skipped_by_status = {}
        for s in report["skipped"]:
            skipped_by_status.setdefault(s["status"], []).append(s)
        self.assertTrue(any(s["name"] == "Deleted Old Game" for s in skipped_by_status.get("stale", [])))
        self.assertTrue(any(s["name"] == "Missing Desktop Tool" for s in skipped_by_status.get("stale", [])))
        self.assertTrue(any("Duplicate Steam shortcut ID" in s["reason"] for s in skipped_by_status.get("ambiguous", [])))
        self.assertTrue(any("does not match folder name" in s["reason"] for s in skipped_by_status.get("ambiguous", [])))
        self.assertTrue(any("Symlinked Android" in s["reason"] for s in skipped_by_status.get("unsupported", [])))
        self.assertTrue(any("Reserved" in s["reason"] for s in skipped_by_status.get("unsupported", [])))

        # Zero mutations on synthetic headset
        self.assertEqual(before, snapshot_tree(self.hs["home"]))

    def test_import_persistence_safe_open_stale_missing_and_reference_only_removal(self):
        before = snapshot_tree(self.hs["home"])
        ssh_cmds = []

        def fake_ssh(cmd, input=None, timeout=120):
            ssh_cmds.append(cmd)
            if cmd == "python3 -" and input and "REMOTE_PROBE_BODY" not in input and "_scan_android_dirs" in input:
                return json.dumps(run_probe_against_headset(self.hs))
            if cmd.startswith("steam steam://rungameid/"):
                # Run fake steam binary to log the exact invocation
                gid = cmd.split("steam://rungameid/", 1)[1].split()[0]
                subprocess.run([str(self.hs["bin"] / "steam"), f"steam://rungameid/{gid}"], check=True)
                return ""
            if "steam-devkit-rpc run-game" in cmd:
                gid = cmd.split("gameid=", 1)[1].split()[0]
                subprocess.run([str(self.hs["home"] / "devkit-utils/steam-devkit-rpc"), f"run-game", f"gameid={gid}"], check=True)
                return "success\n"
            if "test -d devkit-game/" in cmd:
                return "yes\n"
            return ""

        with mock.patch.object(frame_android, "ssh", side_effect=fake_ssh), \
             mock.patch.object(frame_titles, "ensure_utils", return_value=None):
            scan_res = frame_existing.scan(device_id="dev-a")
            by_name = {c["name"]: c for c in scan_res["candidates"]}
            qmp_id = by_name["Quest Media Player"]["id"]
            heroic_id = by_name["Heroic Games"]["id"]
            devkit_id = by_name["Valve Client Build"]["id"]
            unlinked_id = next(c["id"] for c in scan_res["candidates"] if c.get("package") == "org.unlinked.reader")

            # Import selected references
            imp = frame_existing.import_selected(
                scan_res["scan_token"], [qmp_id, heroic_id, devkit_id, unlinked_id], device_id="dev-a"
            )
            self.assertEqual(len(imp["imported"]), 4)
            self.assertEqual(len(imp["items"]), 4)

            # Re-importing the exact same IDs is idempotent (no duplicates!)
            imp_again = frame_existing.import_selected(scan_res["scan_token"], [qmp_id], device_id="dev-a")
            self.assertEqual(len(imp_again["imported"]), 0)
            self.assertEqual(len(imp_again["items"]), 4)

            # Persisted across fresh list_imported reload
            listed = frame_existing.list_imported(device_id="dev-a")
            self.assertEqual({i["id"] for i in listed["items"]}, {qmp_id, heroic_id, devkit_id, unlinked_id})

            # Safe open via Steam shortcut -> ONLY steam://rungameid/<game_id>, never raw exe!
            launch_res = frame_existing.launch_imported(qmp_id, device_id="dev-a")
            self.assertIn("Opening Quest Media Player", launch_res["message"])
            expected_gid = (3200000101 << 32) | 0x02000000
            self.assertIn(f"steam steam://rungameid/{expected_gid}", self.hs["log"].read_text(encoding="utf-8"))
            self.assertFalse(any("run-lepton.sh" in c for c in ssh_cmds))

            # Safe open via Devkit -> ONLY steam-devkit-rpc run-game
            frame_existing.launch_imported(devkit_id, device_id="dev-a")
            self.assertIn("devkit-rpc run-game gameid=ValveClientBuild", self.hs["log"].read_text(encoding="utf-8"))

            # Reference-only app refuses launch cleanly with ConflictError
            with self.assertRaises(frame_existing.ConflictError):
                frame_existing.launch_imported(unlinked_id, device_id="dev-a")

            # Remove Heroic's target executable on synthetic headset -> stale status & launch refused
            saved_heroic_bytes = self.hs["heroic"].read_bytes()
            self.hs["heroic"].unlink()
            refreshed = frame_existing.list_imported(device_id="dev-a", force_probe=True)
            heroic_item = next(i for i in refreshed["items"] if i["id"] == heroic_id)
            self.assertEqual(heroic_item["status"], "stale")
            self.assertFalse(heroic_item["launch_supported"])
            with self.assertRaises(frame_existing.ConflictError):
                frame_existing.launch_imported(heroic_id, device_id="dev-a")
            self.hs["heroic"].write_bytes(saved_heroic_bytes)
            self.hs["heroic"].chmod(0o755)

            # Remove Quest Media Player from shortcuts.vdf -> missing status (reference preserved, launch refused)
            orig_vdf = self.hs["acct1_vdf"].read_bytes()
            self.hs["acct1_vdf"].write_bytes(build_shortcuts_vdf([]))
            refreshed2 = frame_existing.list_imported(device_id="dev-a", force_probe=True)
            qmp_item = next(i for i in refreshed2["items"] if i["id"] == qmp_id)
            self.assertEqual(qmp_item["status"], "missing")
            self.assertFalse(qmp_item["launch_supported"])
            with self.assertRaises(frame_existing.ConflictError):
                frame_existing.launch_imported(qmp_id, device_id="dev-a")
            self.hs["acct1_vdf"].write_bytes(orig_vdf)

            # Reference-only removal deletes ONLY from local store, leaving headset 100% untouched!
            rem = frame_existing.remove_reference(qmp_id, device_id="dev-a")
            self.assertIn("remain on the Frame", rem["message"])
            after_rem = frame_existing.list_imported(device_id="dev-a")
            self.assertNotIn(qmp_id, {i["id"] for i in after_rem["items"]})
            self.assertEqual(before, snapshot_tree(self.hs["home"]))

    def test_target_headset_switch_and_steam_account_switch_isolation(self):
        # Add a second Steam account (222222) on headset A
        acct2_cfg = self.hs["home"] / ".local/share/Steam/userdata/222222/config"
        acct2_cfg.mkdir(parents=True)
        (acct2_cfg / "shortcuts.vdf").write_bytes(build_shortcuts_vdf([
            {"appid": 3300000201, "name": "Account Two Game", "exe": f'"{self.hs["heroic"]}"'},
        ]))
        # Second synthetic headset B with distinct machine-id
        hs_b = make_synthetic_headset(Path(self.tmp.name) / "headset-b", machine_id="headset-beta-2222")

        current = {"hs": self.hs, "acct": "111111", "steam_running": True}

        def fake_probe():
            return run_probe_against_headset(
                current["hs"],
                active_account=current["acct"],
                steam_running=current["steam_running"],
            )

        def fake_headset_id():
            mid = (current["hs"]["etc"] / "machine-id").read_text(encoding="utf-8").strip()
            return hashlib.sha256(("frame-control-headset:" + mid).encode("utf-8")).hexdigest()[:16]

        with mock.patch.object(frame_existing, "probe_frame", side_effect=fake_probe), \
             mock.patch.object(frame_existing, "probe_headset_id", side_effect=fake_headset_id):
            # On Headset A, Account 111111: Account 222222's shortcut is skipped as other_account
            scan_a = frame_existing.scan(device_id="dev-a")
            self.assertTrue(any(
                s["name"] == "Account Two Game" and s["status"] == "other_account"
                for s in scan_a["skipped"]
            ))
            heroic_id = next(c["id"] for c in scan_a["candidates"] if c["name"] == "Heroic Games")

            # Switching to Headset B invalidates Headset A's scan token
            current["hs"] = hs_b
            with self.assertRaises(frame_existing.ConflictError):
                frame_existing.import_selected(scan_a["scan_token"], [heroic_id], device_id="dev-b")

            # Back to Headset A -> import succeeds on Account 111111
            current["hs"] = self.hs
            frame_existing.import_selected(scan_a["scan_token"], [heroic_id], device_id="dev-a")

            # Switch to Headset B -> Headset A's imports do NOT leak to Headset B
            current["hs"] = hs_b
            list_b = frame_existing.list_imported(device_id="dev-b")
            self.assertEqual(list_b["items"], [])

            # Back to Headset A, switch active Steam account to 222222 -> preserved with wrong_account, launch blocked!
            current["hs"] = self.hs
            current["acct"] = "222222"
            list_wrong = frame_existing.list_imported(device_id="dev-a")
            self.assertEqual(len(list_wrong["items"]), 1)
            self.assertEqual(list_wrong["items"][0]["status"], "wrong_account")
            self.assertFalse(list_wrong["items"][0]["launch_supported"])
            with self.assertRaises(frame_existing.ConflictError):
                frame_existing.launch_imported(heroic_id, device_id="dev-a")

            # Steam stopped with 2 accounts -> ambiguous account, launch blocked!
            current["steam_running"] = False
            current["acct"] = None
            list_ambig = frame_existing.list_imported(device_id="dev-a")
            self.assertEqual(list_ambig["steam_account_state"], "ambiguous")
            self.assertEqual(list_ambig["items"][0]["status"], "account_unconfirmed")
            self.assertFalse(list_ambig["items"][0]["launch_supported"])
            with self.assertRaises(frame_existing.ConflictError):
                frame_existing.launch_imported(heroic_id, device_id="dev-a")

    def test_corrupt_vdf_produces_warning_without_crashing_other_sources(self):
        self.hs["acct1_vdf"].write_bytes(b"\x00shortcuts\x00\x99truncated-garbage")
        probe = run_probe_against_headset(self.hs)
        report = frame_existing.analyze_probe(probe, device_id="dev-a")
        self.assertTrue(any("shortcuts.vdf" in w for w in report["warnings"]))
        # Non-VDF sources (Devkit, Flatpak, unmanaged Android) still discover cleanly!
        kinds = {c["kind"] for c in report["candidates"]}
        self.assertIn("devkit", kinds)
        self.assertIn("flatpak", kinds)
        self.assertIn("android_unlinked", kinds)

    def test_parent_directory_symlink_escape_is_rejected_as_unsupported(self):
        escape_parent = self.hs["home"] / "Apps/EscapeDir"
        os.symlink(str(self.hs["root"] / "outside"), str(escape_parent))
        orig_vdf = self.hs["acct1_vdf"].read_bytes()
        try:
            self.hs["acct1_vdf"].write_bytes(build_shortcuts_vdf([
                {"appid": 3200000199, "name": "Escaped Script", "exe": f'"{escape_parent}/secret.sh"', "start_dir": f'"{escape_parent}"'},
            ]))
            probe = run_probe_against_headset(self.hs)
            report = frame_existing.analyze_probe(probe, device_id="dev-a")
            self.assertFalse(any(c["name"] == "Escaped Script" for c in report["candidates"]))
            self.assertTrue(any(
                s["name"] == "Escaped Script" and s["status"] == "unsupported"
                for s in report["skipped"]
            ))
        finally:
            self.hs["acct1_vdf"].write_bytes(orig_vdf)
            escape_parent.unlink()

    def test_symlinked_home_root_rejects_escapes_and_preserves_legitimate_aliases(self):
        # Mirror macOS (/var -> /private/var) and immutable Linux (/home -> /var/home)
        # where HOME itself lives behind a symlinked parent directory.
        real_root = Path(self.tmp.name) / "private_var"
        real_root.mkdir()
        alias_root = Path(self.tmp.name) / "var"
        os.symlink(str(real_root), str(alias_root))

        hs = make_synthetic_headset(alias_root / "headset-symlinked", machine_id="headset-symlink-9999")
        # Remove shortcut ID from FC-managed meta.json to also verify path-based matching under HOME alias
        fc_meta_path = hs["home"] / "Applications/Android/org.fc.managed/meta.json"
        fc_meta = json.loads(fc_meta_path.read_text(encoding="utf-8"))
        fc_meta.pop("shortcut", None)
        fc_meta_path.write_text(json.dumps(fc_meta), encoding="utf-8")

        before = snapshot_tree(hs["home"])
        base_probe = run_probe_against_headset(hs)
        self.assertEqual(snapshot_tree(hs["home"]), before)
        self.assertEqual(base_probe["home"], os.path.realpath(str(hs["home"])))
        self.assertIn(str(hs["home"]), base_probe["home_aliases"])

        base_report = frame_existing.analyze_probe(base_probe, saved_items=(), device_id="dev-alias")
        base_by_name = {c["name"]: c for c in base_report["candidates"]}
        self.assertNotIn("FC Managed App", base_by_name)
        self.assertTrue(any(m["name"] == "FC Managed App" for m in base_report["already_managed"]))
        self.assertIn("Heroic Games", base_by_name)
        self.assertIn("Quest Media Player", base_by_name)
        vr = base_by_name["External VR Game"]
        self.assertEqual(vr["kind"], "android_shortcut")
        self.assertEqual(vr["android_folder"], "org.external.vrgame")
        # Unmanaged ~/Applications/Android/org.external.vrgame must merge cleanly (no duplicate android_unlinked)
        self.assertEqual(
            [c for c in base_report["candidates"] if c.get("package") == "org.external.vrgame"],
            [vr],
        )

        # Now add an escaping parent symlink, a legitimate in-home symlink alias,
        # an external symlink alias pointing to HOME, and an escaping .desktop entry.
        escape_parent = hs["home"] / "Apps/EscapeDir"
        os.symlink(str(hs["root"] / "outside"), str(escape_parent))
        in_home_alias = hs["home"] / "Apps/HeroicAlias"
        os.symlink(str(hs["home"] / "Apps/Heroic"), str(in_home_alias))
        extra_home_alias = Path(self.tmp.name) / "extra-home-alias"
        os.symlink(str(hs["home"]), str(extra_home_alias))
        escaped_desktop = hs["home"] / ".local/share/applications/escaped-tool.desktop"
        escaped_desktop.write_text(
            f"[Desktop Entry]\nType=Application\nName=Escaped Desktop\nExec={escape_parent}/secret.sh\n",
            encoding="utf-8",
        )

        hs["acct1_vdf"].write_bytes(build_shortcuts_vdf([
            # Legitimate app via symlinked HOME root
            {"appid": 3200000201, "name": "Heroic Via Alias Root", "exe": f'"{hs["heroic"]}"', "start_dir": f'"{hs["heroic"].parent}"'},
            # Legitimate app via in-home symlink alias
            {"appid": 3200000202, "name": "Heroic Via In-Home Link", "exe": f'"{in_home_alias}/heroic.AppImage"', "start_dir": f'"{in_home_alias}"'},
            # Legitimate app via tilde expansion
            {"appid": 3200000203, "name": "Heroic Via Tilde", "exe": '"~/Apps/Heroic/heroic.AppImage"', "start_dir": '"~/Apps/Heroic"'},
            # Escapes via symlinked HOME root + parent directory symlink
            {"appid": 3200000211, "name": "Escaped Via Alias Root", "exe": f'"{escape_parent}/secret.sh"', "start_dir": f'"{escape_parent}"'},
            # Escapes via tilde expansion + parent directory symlink
            {"appid": 3200000212, "name": "Escaped Via Tilde", "exe": '"~/Apps/EscapeDir/secret.sh"', "start_dir": '"~/Apps/EscapeDir"'},
            # Escapes via relative exe inside escaping start_dir
            {"appid": 3200000213, "name": "Escaped Via Relative StartDir", "exe": '"./secret.sh"', "start_dir": f'"{escape_parent}"'},
            # Escapes via an unrelated symlink alias pointing to HOME
            {"appid": 3200000214, "name": "Escaped Via Extra Home Alias", "exe": f'"{extra_home_alias}/Apps/EscapeDir/secret.sh"', "start_dir": f'"{extra_home_alias}/Apps/EscapeDir"'},
        ]))

        probe = run_probe_against_headset(hs)
        report = frame_existing.analyze_probe(probe, saved_items=(), device_id="dev-alias")
        cand_names = {c["name"] for c in report["candidates"]}

        for allowed in ("Heroic Via Alias Root", "Heroic Via In-Home Link", "Heroic Via Tilde"):
            self.assertIn(allowed, cand_names)

        for blocked in (
            "Escaped Via Alias Root",
            "Escaped Via Tilde",
            "Escaped Via Relative StartDir",
            "Escaped Via Extra Home Alias",
            "Escaped Desktop",
        ):
            self.assertNotIn(blocked, cand_names)
            self.assertTrue(
                any(s["name"] == blocked and s["status"] == "unsupported" for s in report["skipped"]),
                f"Expected {blocked} in skipped as unsupported, got: {report['skipped']}",
            )

    def test_external_devkit_cross_account_ownership_blocks_unsafe_import_and_launch(self):
        """Finding 2 regression: multi-account Devkit ownership, no dual listing, legacy unscoped save guard, valid same-account launch."""
        acct2_cfg = self.hs["home"] / ".local/share/Steam/userdata/222222/config"
        acct2_cfg.mkdir(parents=True)
        (acct2_cfg / "shortcuts.vdf").write_bytes(build_shortcuts_vdf([]))
        before = snapshot_tree(self.hs["home"])

        # Case A: Account 222222 is active while account 111111 owns ValveClientBuild
        probe_acct2 = run_probe_against_headset(self.hs, active_account="222222", steam_running=True)
        with mock.patch.object(frame_existing, "probe_frame", return_value=probe_acct2):
            scan_acct2 = frame_existing.scan(device_id="dev-a")
            self.assertFalse(
                any(c.get("devkit_id") == "ValveClientBuild" for c in scan_acct2["candidates"]),
                "Account 111111's Devkit game must not be importable on account 222222",
            )
            devkit_skips = [
                s for s in scan_acct2["skipped"]
                if "Valve Client Build" in s.get("name", "") or "ValveClientBuild" in s.get("location", "")
            ]
            self.assertEqual(len(devkit_skips), 1, f"Expected single skipped entry (no dual listing): {devkit_skips}")
            self.assertEqual(devkit_skips[0]["status"], "other_account")
            self.assertIn("111111", devkit_skips[0]["reason"])

        # Case B: Steam closed (ambiguous multi-account state) -> not importable, no dual listing
        probe_closed = run_probe_against_headset(self.hs, steam_running=False)
        with mock.patch.object(frame_existing, "probe_frame", return_value=probe_closed):
            scan_closed = frame_existing.scan(device_id="dev-a")
            self.assertEqual(scan_closed["steam_account_state"], "ambiguous")
            self.assertFalse(
                any(c.get("devkit_id") == "ValveClientBuild" for c in scan_closed["candidates"]),
                "Devkit game must not be importable under ambiguous Steam account state",
            )
            closed_skips = [
                s for s in scan_closed["skipped"]
                if "Valve Client Build" in s.get("name", "") or "ValveClientBuild" in s.get("location", "")
            ]
            self.assertEqual(len(closed_skips), 1, f"Expected single skipped entry (no dual listing): {closed_skips}")
            self.assertEqual(closed_skips[0]["status"], "ambiguous")

        # Case C: Legacy unscoped Devkit save (no steam_account / no appid) must be blocked on 222222 & ambiguous state
        hid = probe_acct2["headset_id"]
        legacy_id = frame_existing._import_id("devkit", "ValveClientBuild")
        legacy_record = {
            "id": legacy_id,
            "kind": "devkit",
            "category": "devkit",
            "name": "Valve Client Build",
            "source_label": "External Devkit game",
            "devkit_id": "ValveClientBuild",
            "launcher": {"method": "devkit", "devkit_id": "ValveClientBuild"},
            "steam_account": None,
            "imported_at": 1700000000,
        }
        frame_existing._save_store({
            "version": frame_existing.STORE_VERSION,
            "targets": {
                f"headset:{hid}": {
                    "headset_id": hid,
                    "device_id": "dev-a",
                    "updated_at": 1700000000,
                    "items": [frame_existing._normalize_saved_item(legacy_record)],
                }
            },
        })

        launched = []
        with mock.patch.object(frame_titles, "launch", side_effect=lambda gid: launched.append(gid) or {"id": gid}):
            # Legacy unscoped save on wrong account 222222 -> wrong_account & launch rejected
            rec_wrong = frame_existing.reconcile_items([legacy_record], probe_acct2)[0]
            self.assertEqual(rec_wrong["status"], "wrong_account")
            self.assertFalse(rec_wrong["launch_supported"])
            with mock.patch.object(frame_existing, "probe_frame", return_value=probe_acct2):
                with self.assertRaises(frame_existing.ConflictError):
                    frame_existing.launch_imported(legacy_id, device_id="dev-a")

            # Legacy unscoped save under ambiguous Steam state -> account_unconfirmed & launch rejected
            rec_ambig = frame_existing.reconcile_items([legacy_record], probe_closed)[0]
            self.assertEqual(rec_ambig["status"], "account_unconfirmed")
            self.assertFalse(rec_ambig["launch_supported"])
            with mock.patch.object(frame_existing, "probe_frame", return_value=probe_closed):
                with self.assertRaises(frame_existing.ConflictError):
                    frame_existing.launch_imported(legacy_id, device_id="dev-a")

            # Multi-account headset where neither account has a VDF shortcut (registered=True only) -> blocked on 222222
            probe_no_sc = {
                "headset_id": hid,
                "steam_accounts": ["111111", "222222"],
                "cef": {"running": True, "active_account": "222222", "running_appids": [], "shortcuts": []},
                "vdf_shortcuts": {"111111": [], "222222": []},
                "devkit": [{
                    "id": "ValveClientBuild", "valid_id": True, "reserved": False,
                    "is_symlink": False, "escapes_home": False, "registered": True, "frame_control": False,
                }],
            }
            rec_unproven = frame_existing.reconcile_items([legacy_record], probe_no_sc)[0]
            self.assertEqual(rec_unproven["status"], "account_unconfirmed")
            self.assertFalse(rec_unproven["launch_supported"])
            with mock.patch.object(frame_existing, "probe_frame", return_value=probe_no_sc):
                with self.assertRaises(frame_existing.ConflictError):
                    frame_existing.launch_imported(legacy_id, device_id="dev-a")
            self.assertEqual(launched, [])

            # Case D (genuine positive): Account 111111 active -> valid same-account import & launch succeeds
            probe_acct1 = run_probe_against_headset(self.hs, active_account="111111", steam_running=True)
            with mock.patch.object(frame_existing, "probe_frame", return_value=probe_acct1):
                # Legacy unscoped save reconciles as ready when active account 111111 owns the live shortcut
                rec_ok_legacy = frame_existing.reconcile_items([legacy_record], probe_acct1)[0]
                self.assertEqual(rec_ok_legacy["status"], "ready")
                self.assertTrue(rec_ok_legacy["launch_supported"])

                # Fresh scan & import on 111111 scopes steam_account='111111' and launches cleanly
                frame_existing._save_store(frame_existing._empty_store())
                scan_acct1 = frame_existing.scan(device_id="dev-a")
                cand1 = next(c for c in scan_acct1["candidates"] if c.get("devkit_id") == "ValveClientBuild")
                self.assertTrue(cand1["launch_supported"])
                self.assertEqual(cand1["steam_account"], "111111")
                self.assertEqual(cand1["launcher"]["steam_account"], "111111")
                frame_existing.import_selected(scan_acct1["scan_token"], [cand1["id"]], device_id="dev-a")
                out = frame_existing.launch_imported(cand1["id"], device_id="dev-a")
                self.assertIn("Valve Client Build", out["message"])
                self.assertEqual(launched, ["ValveClientBuild"])

        self.assertEqual(before, snapshot_tree(self.hs["home"]))

    def test_devkit_target_validation_blocks_missing_and_unverifiable_and_preserves_valid_launch(self):
        """Regression & positives: Devkit target validation across probe, discovery, reconciliation, and launch RPC."""
        gid = "ValveClientBuild"
        devkit_dir = self.hs["home"] / "devkit-game" / gid
        target = devkit_dir / "game.exe"
        argv_path = self.hs["home"] / "devkit-game" / f"{gid}-argv.json"
        orig_target = target.read_bytes()
        orig_argv = argv_path.read_text(encoding="utf-8")
        orig_vdf = self.hs["acct1_vdf"].read_bytes()
        stamp_path = self.hs["home"] / frame_titles.UTILS / frame_titles.STAMP
        stamp_path.write_text(frame_titles.utils_stamp(), encoding="utf-8")

        def local_ssh(cmd, input=None, timeout=30):
            return subprocess.check_output(
                ["bash", "-c", cmd],
                cwd=str(self.hs["home"]),
                text=True,
                timeout=timeout,
                env=dict(os.environ, HOME=str(self.hs["home"]), PATH=str(self.hs["bin"]) + os.pathsep + os.environ["PATH"]),
            )

        def rpc_lines():
            if not self.hs["log"].exists():
                return []
            return [line for line in self.hs["log"].read_text(encoding="utf-8").splitlines() if line.strip()]

        with mock.patch.object(
            frame_existing, "probe_frame",
            side_effect=lambda: run_probe_against_headset(self.hs, active_account="111111", steam_running=True),
        ), mock.patch.object(frame_android, "ssh", side_effect=local_ssh):
            # 1. Valid shortcut-linked Devkit positive: probe verifies target_exists=True and launch sends RPC
            scan_ok = frame_existing.scan(device_id="dev-a")
            dev_cand = next(c for c in scan_ok["candidates"] if c.get("devkit_id") == gid)
            self.assertTrue(dev_cand["launch_supported"])
            self.assertEqual(dev_cand["launcher"]["method"], "devkit")
            dev_id = dev_cand["id"]

            imp = frame_existing.import_selected(scan_ok["scan_token"], [dev_id], device_id="dev-a")
            self.assertEqual(imp["items"][0]["status"], "ready")
            self.assertTrue(imp["items"][0]["launch_supported"])
            frame_existing.launch_imported(dev_id, device_id="dev-a")
            self.assertEqual(rpc_lines(), [f"devkit-rpc run-game gameid={gid}"])

            # Also keep a scan token minted while game.exe existed to verify import_selected re-checks live target
            pre_delete_scan = frame_existing.scan(device_id="dev-a")
            # Remove saved reference so pre_delete_scan isn't skipped merely as already_imported
            frame_existing.remove_reference(dev_id, device_id="dev-a")
            pre_delete_scan = frame_existing.scan(device_id="dev-a")
            frame_existing.import_selected(pre_delete_scan["scan_token"], [dev_id], device_id="dev-a")

            # 2. Regression: remove game.exe while retaining shortcut, directory, -settings.json, -argv.json
            target.unlink()
            live_missing = run_probe_against_headset(self.hs, active_account="111111", steam_running=True)
            d_missing = next(x for x in live_missing["devkit"] if x["id"] == gid)
            self.assertEqual(d_missing["target"], "game.exe")
            self.assertFalse(d_missing["target_exists"])
            sc_missing = next(v for k, v in live_missing["shortcut_checks"].items() if str(target) in k)
            self.assertFalse(sc_missing["exists"])

            refreshed = frame_existing.list_imported(device_id="dev-a", force_probe=True)["items"]
            dev_item = next(x for x in refreshed if x["id"] == dev_id)
            self.assertEqual(dev_item["status"], "stale")
            self.assertEqual(dev_item["status_label"], "Target missing")
            self.assertFalse(dev_item["launch_supported"])

            with self.assertRaises(frame_existing.ConflictError):
                frame_existing.launch_imported(dev_id, device_id="dev-a")
            # No additional RPC may be sent after the single valid launch in step 1
            self.assertEqual(len(rpc_lines()), 1)

            # Rescan after removing reference must NOT offer it as importable; must skip as stale
            frame_existing.remove_reference(dev_id, device_id="dev-a")
            rescan = frame_existing.scan(device_id="dev-a")
            self.assertFalse(any(c.get("devkit_id") == gid for c in rescan["candidates"]))
            self.assertTrue(any(
                s["name"] == "Valve Client Build" and s["category"] == "devkit" and s["status"] == "stale"
                for s in rescan["skipped"]
            ))
            # Pre-deletion scan token must refuse to import the now-missing target
            stale_imp = frame_existing.import_selected(pre_delete_scan["scan_token"], [dev_id], device_id="dev-a")
            self.assertEqual(stale_imp["imported"], [])
            self.assertEqual(len(stale_imp["skipped"]), 1)

            # 3. Registered-only Devkit (no Steam shortcut, single account): valid argv positive & missing/unverifiable blocks
            self.hs["acct1_vdf"].write_bytes(build_shortcuts_vdf([]))
            target.write_bytes(orig_target)
            target.chmod(0o755)
            scan_reg_only = frame_existing.scan(device_id="dev-a")
            reg_cand = next((c for c in scan_reg_only["candidates"] if c.get("devkit_id") == gid), None)
            self.assertIsNotNone(reg_cand, f"Valid registered-only Devkit wrongly skipped: {scan_reg_only['skipped']}")
            self.assertTrue(reg_cand["launch_supported"])
            self.assertEqual(reg_cand["launcher"]["method"], "devkit")
            frame_existing.import_selected(scan_reg_only["scan_token"], [dev_id], device_id="dev-a")
            frame_existing.launch_imported(dev_id, device_id="dev-a")
            self.assertEqual(len(rpc_lines()), 2)

            # 3a. Quoted path with spaces + CLI argument in -argv.json -> valid positive, then stale when deleted
            spaced_exe = devkit_dir / "Sub Dir" / "my game.exe"
            spaced_exe.parent.mkdir(parents=True)
            spaced_exe.write_bytes(orig_target)
            argv_path.write_text(json.dumps(['"Sub Dir/my game.exe" --windowed']), encoding="utf-8")
            ref_spaced_ok = frame_existing.list_imported(device_id="dev-a", force_probe=True)["items"][0]
            self.assertEqual(ref_spaced_ok["status"], "ready")
            self.assertTrue(ref_spaced_ok["launch_supported"])

            spaced_exe.unlink()
            ref_spaced_missing = frame_existing.list_imported(device_id="dev-a", force_probe=True)["items"][0]
            self.assertEqual(ref_spaced_missing["status"], "stale")
            self.assertFalse(ref_spaced_missing["launch_supported"])
            with self.assertRaises(frame_existing.ConflictError):
                frame_existing.launch_imported(dev_id, device_id="dev-a")
            self.assertEqual(len(rpc_lines()), 2)

            # 3b. Missing/unverifiable -argv.json on registered-only Devkit -> stale & blocked
            argv_path.unlink()
            ref_unverifiable = frame_existing.list_imported(device_id="dev-a", force_probe=True)["items"][0]
            self.assertEqual(ref_unverifiable["status"], "stale")
            self.assertFalse(ref_unverifiable["launch_supported"])
            with self.assertRaises(frame_existing.ConflictError):
                frame_existing.launch_imported(dev_id, device_id="dev-a")
            self.assertEqual(len(rpc_lines()), 2)
            frame_existing.remove_reference(dev_id, device_id="dev-a")
            scan_unverifiable = frame_existing.scan(device_id="dev-a")
            self.assertFalse(any(c.get("devkit_id") == gid for c in scan_unverifiable["candidates"]))
            self.assertTrue(any(
                s["name"] == gid and s["category"] == "devkit" and s["status"] == "stale"
                for s in scan_unverifiable["skipped"]
            ))

            # 4. Symlink-escaping Devkit argv target -> unsupported & blocked
            target.unlink()
            os.symlink(str(self.hs["root"] / "outside" / "secret.sh"), str(target))
            argv_path.write_text(orig_argv, encoding="utf-8")
            scan_escape = frame_existing.scan(device_id="dev-a")
            self.assertFalse(any(c.get("devkit_id") == gid for c in scan_escape["candidates"]))
            self.assertTrue(any(
                s["name"] == gid and s["category"] == "devkit" and s["status"] == "unsupported"
                for s in scan_escape["skipped"]
            ))

            # 5. Unregistered Devkit folder without argv remains visible as reference-only
            loose_dir = self.hs["home"] / "devkit-game" / "LooseExternal"
            loose_dir.mkdir()
            scan_loose = frame_existing.scan(device_id="dev-a")
            loose_cand = next((c for c in scan_loose["candidates"] if c.get("devkit_id") == "LooseExternal"), None)
            self.assertIsNotNone(loose_cand)
            self.assertFalse(loose_cand["launch_supported"])
            self.assertEqual(loose_cand["launcher"]["method"], "none")
            loose_imp = frame_existing.import_selected(scan_loose["scan_token"], [loose_cand["id"]], device_id="dev-a")
            self.assertEqual(loose_imp["items"][0]["status"], "reference_only")
            self.assertFalse(loose_imp["items"][0]["launch_supported"])
            with self.assertRaises(frame_existing.ConflictError):
                frame_existing.launch_imported(loose_cand["id"], device_id="dev-a")
            self.assertEqual(len(rpc_lines()), 2)

        # Restore fixture state cleanly
        self.hs["acct1_vdf"].write_bytes(orig_vdf)
        target.unlink()
        target.write_bytes(orig_target)
        argv_path.write_text(orig_argv, encoding="utf-8")

    def test_cef_vdf_merge_normalizes_checks_without_accepting_mismatched_or_unverified(self):
        """Finding 3 regression: CEF unquoted exe + empty start_dir merged with VDF quoted exe + filled start_dir."""
        before = snapshot_tree(self.hs["home"])
        heroic_path = str(self.hs["heroic"])
        cef_sc = [{
            "appid": 3200000103,
            "name": "Heroic Games",
            "devkit_gameid": "",
            "vr": False,
            "exe": heroic_path,  # unquoted from CEF
            "start_dir": "",     # empty from CEF; VDF has quoted exe + filled start_dir
            "launch_options": "",
            "source": "cef",
        }]
        probe = run_probe_against_headset(
            self.hs, active_account="111111", steam_running=True, cef_shortcuts=cef_sc,
        )
        report = frame_existing.analyze_probe(probe, saved_items=(), device_id="dev-a")
        heroic_cand = next((c for c in report["candidates"] if c["name"] == "Heroic Games"), None)
        self.assertIsNotNone(heroic_cand, f"Heroic Games wrongly skipped: {report['skipped']}")
        self.assertTrue(heroic_cand["launch_supported"])

        saved_heroic = [{
            "id": frame_existing._import_id("shortcut", "111111:3200000103"),
            "kind": "shortcut",
            "category": "shortcut",
            "name": "Heroic Games",
            "source_label": "Steam non-Steam shortcut",
            "launcher": {
                "method": "steam_shortcut",
                "appid": 3200000103,
                "game_id": frame_existing._shortcut_game_id(3200000103),
                "steam_account": "111111",
            },
            "steam_account": "111111",
        }]
        rec = frame_existing.reconcile_items(saved_heroic, probe)[0]
        self.assertEqual(rec["status"], "ready")
        self.assertTrue(rec["launch_supported"])

        # Negative 1: Missing binary on disk must STILL be stale under CEF+VDF merge
        saved_bytes = self.hs["heroic"].read_bytes()
        try:
            self.hs["heroic"].unlink()
            probe_missing_bin = run_probe_against_headset(
                self.hs, active_account="111111", steam_running=True, cef_shortcuts=cef_sc,
            )
            rep_missing = frame_existing.analyze_probe(probe_missing_bin, saved_items=(), device_id="dev-a")
            self.assertFalse(any(c["name"] == "Heroic Games" for c in rep_missing["candidates"]))
            self.assertTrue(any(s["name"] == "Heroic Games" and s["status"] == "stale" for s in rep_missing["skipped"]))
            rec_missing = frame_existing.reconcile_items(saved_heroic, probe_missing_bin)[0]
            self.assertEqual(rec_missing["status"], "stale")
            self.assertFalse(rec_missing["launch_supported"])
        finally:
            self.hs["heroic"].write_bytes(saved_bytes)
            self.hs["heroic"].chmod(0o755)

        # Negative 2: Mismatched CEF exe (missing new path) vs VDF exe (existing old path) must NEVER borrow VDF's valid check
        cef_mismatch = [{
            "appid": 3200000103,
            "name": "Heroic Games",
            "devkit_gameid": "",
            "vr": False,
            "exe": str(self.hs["home"] / "Apps/Heroic/missing-moved.AppImage"),
            "start_dir": "",
            "launch_options": "",
            "source": "cef",
        }]
        probe_mismatch = run_probe_against_headset(
            self.hs, active_account="111111", steam_running=True, cef_shortcuts=cef_mismatch,
        )
        rep_mismatch = frame_existing.analyze_probe(probe_mismatch, saved_items=(), device_id="dev-a")
        self.assertFalse(any(c["name"] == "Heroic Games" for c in rep_mismatch["candidates"]))
        self.assertTrue(any(s["name"] == "Heroic Games" and s["status"] == "stale" for s in rep_mismatch["skipped"]))
        rec_mismatch = frame_existing.reconcile_items(saved_heroic, probe_mismatch)[0]
        self.assertEqual(rec_mismatch["status"], "stale")
        self.assertFalse(rec_mismatch["launch_supported"])

        # Negative 3: Unverified target (empty shortcut_checks) still fails closed
        probe_unverified = dict(probe, shortcut_checks={})
        rec_unverified = frame_existing.reconcile_items(saved_heroic, probe_unverified)[0]
        self.assertEqual(rec_unverified["status"], "stale")
        self.assertFalse(rec_unverified["launch_supported"])

        self.assertEqual(before, snapshot_tree(self.hs["home"]))

    def test_headset_b_zero_imports_avoids_full_discovery_and_preserves_reconnect(self):
        """Finding 4 regression: zero probes on empty store, no full discovery on Headset B, preserves reconnect under new device_id."""
        hs_b = make_synthetic_headset(Path(self.tmp.name) / "headset-b", machine_id="headset-beta-2222")
        before_a = snapshot_tree(self.hs["home"])
        before_b = snapshot_tree(hs_b["home"])

        # Instrument Headset B's flatpak & podman to catch any accidental full discovery
        b_exec_log = Path(self.tmp.name) / "hs-b-cmds.log"
        for tool in ("flatpak", "podman"):
            p = hs_b["bin"] / tool
            lines = p.read_text(encoding="utf-8").splitlines()
            p.write_text("\n".join([
                lines[0],
                f"import pathlib; pathlib.Path({str(b_exec_log)!r}).open('a').write({tool!r} + '\\n')",
                *lines[1:],
            ]) + "\n", encoding="utf-8")
            p.chmod(0o755)

        current_hs = {"hs": hs_b}
        ssh_calls = []

        def fake_ssh(cmd, input=None, timeout=120):
            hs = current_hs["hs"]
            is_full = bool(input and "_scan_lepton_compat" in input)
            ssh_calls.append({"hs": hs["etc"].parent.name, "cmd": cmd, "is_full": is_full})
            script = input or ""
            if '"/etc/machine-id"' in script:
                script = script.replace('"/etc/machine-id"', repr(str(hs["etc"] / "machine-id")))
            if "cef = _cef_probe()" in script:
                script = script.replace("cef = _cef_probe()", 'cef = {"running": False}')
            env = {
                **os.environ,
                "HOME": str(hs["home"]),
                "PATH": str(hs["bin"]) + os.pathsep + os.environ.get("PATH", ""),
            }
            res = subprocess.run([sys.executable, "-"], input=script, capture_output=True, text=True, env=env, timeout=30)
            self.assertEqual(res.returncode, 0, res.stderr)
            return res.stdout

        with mock.patch.object(frame_android, "ssh", side_effect=fake_ssh):
            # 1. Empty global store -> ZERO SSH calls on Headset B
            res_empty = frame_existing.list_imported(device_id="dev-b", force_probe=False)
            self.assertEqual(res_empty["items"], [])
            self.assertEqual(ssh_calls, [])

            # 2. Save an import on Headset A
            current_hs["hs"] = self.hs
            scan_a = frame_existing.scan(device_id="dev-a")
            heroic_id = next(c["id"] for c in scan_a["candidates"] if c["name"] == "Heroic Games")
            frame_existing.import_selected(scan_a["scan_token"], [heroic_id], device_id="dev-a")

            # 3. Ordinary list_imported on Headset B (0 saved imports) -> NO full discovery, NO flatpak/podman!
            ssh_calls.clear()
            current_hs["hs"] = hs_b
            res_b = frame_existing.list_imported(device_id="dev-b", force_probe=False)
            self.assertEqual(res_b["items"], [])
            full_calls_b = [c for c in ssh_calls if c["is_full"]]
            self.assertEqual(full_calls_b, [], f"Headset B must not run full discovery: {ssh_calls}")
            cmds_b = b_exec_log.read_text(encoding="utf-8").splitlines() if b_exec_log.exists() else []
            self.assertEqual(cmds_b, [], f"Headset B ran external discovery binaries: {cmds_b}")

            # 4. Reconnect physical Headset A under a DIFFERENT device_id -> preserves persisted references!
            ssh_calls.clear()
            current_hs["hs"] = self.hs
            res_a_reconnected = frame_existing.list_imported(device_id="dev-a-renamed", force_probe=False)
            self.assertEqual([i["id"] for i in res_a_reconnected["items"]], [heroic_id])
            self.assertEqual(res_a_reconnected["items"][0]["status"], "ready")

        self.assertEqual(before_a, snapshot_tree(self.hs["home"]))
        self.assertEqual(before_b, snapshot_tree(hs_b["home"]))

    def test_shortcut_identity_drift_blocks_flatpak_android_and_target_repoint_and_preserves_positives(self):
        """Blocker 1: Flatpak retargeting, Android APK/folder mismatch, target repoint, and stale scan-to-import fail closed."""
        home = self.hs["home"]
        orig_vdf = self.hs["acct1_vdf"].read_bytes()
        vr_apk = home / "Applications/Android/org.external.vrgame/app.apk"
        orig_vr_apk = vr_apk.read_bytes()
        qmp_apk = self.hs["ext_and_dir"] / "player.apk"
        orig_qmp_apk = qmp_apk.read_bytes()
        other_app = home / "Apps/Other/other.AppImage"
        dispatches = []
        state = {"active": "111111", "cef_shortcuts": []}

        def fake_ssh(cmd, input=None, timeout=45):
            if cmd == "python3 -":
                script = input.replace('"/etc/machine-id"', repr(str(self.hs["etc"] / "machine-id")))
                cef_val = {
                    "running": True,
                    "active_account": state["active"],
                    "shortcuts": state["cef_shortcuts"],
                    "running_appids": [],
                }
                script = script.replace("cef = _cef_probe()", f"cef = {cef_val!r}")
                env = dict(os.environ, HOME=str(home), PATH=str(self.hs["bin"]) + os.pathsep + os.environ["PATH"])
                return subprocess.run(
                    [sys.executable, "-"], input=script, env=env, cwd=home,
                    capture_output=True, text=True, check=True, timeout=timeout,
                ).stdout
            if cmd.startswith("steam steam://rungameid/"):
                uri = cmd.split()[1]
                subprocess.run([str(self.hs["bin"] / "steam"), uri], check=True)
                dispatches.append(uri)
                return ""
            raise AssertionError(f"Unexpected SSH command: {cmd}")

        def read_vdf_rows():
            return json.loads(fake_ssh("python3 -", input=frame_existing._build_probe_script()))["vdf_shortcuts"]["111111"]

        state["cef_shortcuts"] = read_vdf_rows()
        initial_tree = snapshot_tree(home)

        with mock.patch.object(frame_android, "ssh", side_effect=fake_ssh), \
             mock.patch.object(server, "ensure_master"), \
             mock.patch.object(server, "_active_device_id", return_value="dev-a"):
            try:
                # 1. Flatpak shortcut drift (Firefox 3200000104 -> VLC): fail closed, 0 dispatches; restore -> valid re-open
                scan1 = server.imported_action({"action": "scan"})
                ff_cand = next(c for c in scan1["candidates"] if c["name"] == "Firefox")
                vr_cand = next(c for c in scan1["candidates"] if c["name"] == "External VR Game")
                qmp_cand = next(c for c in scan1["candidates"] if c["name"] == "Quest Media Player")
                heroic_cand = next(c for c in scan1["candidates"] if c["name"] == "Heroic Games")

                imp = server.imported_action({
                    "action": "import",
                    "scan_token": scan1["scan_token"],
                    "ids": [ff_cand["id"], vr_cand["id"], qmp_cand["id"]],
                })
                self.assertEqual(len(imp["imported"]), 3)
                self.assertEqual(snapshot_tree(home), initial_tree)

                # Valid same-account opens succeed before drift
                server.imported_action({"action": "launch", "id": ff_cand["id"]})
                server.imported_action({"action": "launch", "id": vr_cand["id"]})
                self.assertEqual(len(dispatches), 2)

                # Retarget shortcut 3200000104 from Firefox to VLC in both VDF and CEF
                mutated_rows = [dict(r) for r in read_vdf_rows()]
                ff_row = next(r for r in mutated_rows if r["appid"] == ff_cand["launcher"]["appid"])
                ff_row.update(launch_options="run org.videolan.VLC", name="VLC")
                self.hs["acct1_vdf"].write_bytes(build_shortcuts_vdf(mutated_rows))
                state["cef_shortcuts"] = mutated_rows

                refreshed = server.imported_action({"action": "refresh"})["items"]
                ff_item = next(x for x in refreshed if x["id"] == ff_cand["id"])
                self.assertEqual(ff_item["status"], "stale")
                self.assertFalse(ff_item["launch_supported"])
                self.assertIn("org.videolan.VLC", ff_item["status_detail"])
                dispatches.clear()
                with self.assertRaises(server.Failure) as ctx_ff:
                    server.imported_action({"action": "launch", "id": ff_cand["id"]})
                self.assertEqual(ctx_ff.exception.status, 409)
                self.assertEqual(dispatches, [])

                # Restore Firefox shortcut -> genuine positive re-opens cleanly without reinstall
                self.hs["acct1_vdf"].write_bytes(orig_vdf)
                state["cef_shortcuts"] = read_vdf_rows()
                ff_restored = next(x for x in server.imported_action({"action": "refresh"})["items"] if x["id"] == ff_cand["id"])
                self.assertEqual(ff_restored["status"], "ready")
                self.assertTrue(ff_restored["launch_supported"])
                server.imported_action({"action": "launch", "id": ff_cand["id"]})
                self.assertEqual(len(dispatches), 1)

                # 2. Android APK/folder mismatch on unmanaged ~/Applications/Android/org.external.vrgame
                vr_apk.write_bytes(make_test_apk("org.different.game"))
                fresh_scan = server.imported_action({"action": "scan"})
                self.assertTrue(any(
                    s["status"] == "ambiguous" and "org.external.vrgame" in s.get("reason", "")
                    for s in fresh_scan["skipped"]
                ))
                vr_item = next(x for x in server.imported_action({"action": "refresh"})["items"] if x["id"] == vr_cand["id"])
                self.assertEqual(vr_item["status"], "ambiguous")
                self.assertFalse(vr_item["launch_supported"])
                dispatches.clear()
                with self.assertRaises(server.Failure) as ctx_vr:
                    server.imported_action({"action": "launch", "id": vr_cand["id"]})
                self.assertEqual(ctx_vr.exception.status, 409)
                self.assertEqual(dispatches, [])

                # Restore matching APK -> genuine positive re-opens cleanly
                vr_apk.write_bytes(orig_vr_apk)
                vr_restored = next(x for x in server.imported_action({"action": "refresh"})["items"] if x["id"] == vr_cand["id"])
                self.assertEqual(vr_restored["status"], "ready")
                self.assertTrue(vr_restored["launch_supported"])
                server.imported_action({"action": "launch", "id": vr_cand["id"]})
                self.assertEqual(len(dispatches), 1)

                # 3. External sideloader Android APK package drift on Quest Media Player
                qmp_apk.write_bytes(make_test_apk("org.different.player"))
                qmp_item = next(x for x in server.imported_action({"action": "refresh"})["items"] if x["id"] == qmp_cand["id"])
                self.assertEqual(qmp_item["status"], "ambiguous")
                self.assertFalse(qmp_item["launch_supported"])
                dispatches.clear()
                with self.assertRaises(server.Failure) as ctx_qmp:
                    server.imported_action({"action": "launch", "id": qmp_cand["id"]})
                self.assertEqual(ctx_qmp.exception.status, 409)
                self.assertEqual(dispatches, [])
                qmp_apk.write_bytes(orig_qmp_apk)

                # 4. Stale scan-to-import + post-import shortcut target repoint on Heroic Games
                other_app.parent.mkdir(parents=True, exist_ok=True)
                other_app.write_bytes(b"\x7fELF" + b"\x00" * 60)
                other_app.chmod(0o755)
                pre_repoint_scan = server.imported_action({"action": "scan"})
                repointed_rows = [dict(r) for r in read_vdf_rows()]
                h_row = next(r for r in repointed_rows if r["appid"] == heroic_cand["launcher"]["appid"])
                h_row.update(exe=f'"{other_app}"', start_dir=f'"{other_app.parent}"')
                self.hs["acct1_vdf"].write_bytes(build_shortcuts_vdf(repointed_rows))
                state["cef_shortcuts"] = repointed_rows

                # Stale scan token must refuse to import the repointed target
                stale_imp = server.imported_action({
                    "action": "import",
                    "scan_token": pre_repoint_scan["scan_token"],
                    "ids": [heroic_cand["id"]],
                })
                self.assertEqual(stale_imp["imported"], [])
                self.assertEqual(len(stale_imp["skipped"]), 1)

                # Restore Heroic, import cleanly, then repoint -> saved Heroic must fail closed with 0 dispatches
                self.hs["acct1_vdf"].write_bytes(orig_vdf)
                state["cef_shortcuts"] = read_vdf_rows()
                h_scan = server.imported_action({"action": "scan"})
                self.assertEqual(
                    len(server.imported_action({"action": "import", "scan_token": h_scan["scan_token"], "ids": [heroic_cand["id"]]})["imported"]),
                    1,
                )
                self.hs["acct1_vdf"].write_bytes(build_shortcuts_vdf(repointed_rows))
                state["cef_shortcuts"] = repointed_rows
                h_item = next(x for x in server.imported_action({"action": "refresh"})["items"] if x["id"] == heroic_cand["id"])
                self.assertEqual(h_item["status"], "stale")
                self.assertFalse(h_item["launch_supported"])
                dispatches.clear()
                with self.assertRaises(server.Failure) as ctx_h:
                    server.imported_action({"action": "launch", "id": heroic_cand["id"]})
                self.assertEqual(ctx_h.exception.status, 409)
                self.assertEqual(dispatches, [])

                # Remove all references -> only local store cleared
                for iid in (ff_cand["id"], vr_cand["id"], qmp_cand["id"], heroic_cand["id"]):
                    server.imported_action({"action": "remove", "id": iid})
                self.assertEqual(server.imported_action({"action": "refresh"})["items"], [])
            finally:
                self.hs["acct1_vdf"].write_bytes(orig_vdf)
                vr_apk.write_bytes(orig_vr_apk)
                qmp_apk.write_bytes(orig_qmp_apk)
                if other_app.parent.exists():
                    shutil.rmtree(other_app.parent)
            self.assertEqual(snapshot_tree(home), initial_tree)

    def test_directory_replacing_launcher_file_fails_closed_across_discovery_reconcile_and_open(self):
        """Blocker 2: an empty directory replacing Heroic's AppImage must fail closed in discovery, reconciliation, import, and Open."""
        home = self.hs["home"]
        heroic = self.hs["heroic"]
        orig_bytes = heroic.read_bytes()
        initial_tree = snapshot_tree(home)
        dispatches = []

        def fake_ssh(cmd, input=None, timeout=45):
            if cmd == "python3 -":
                script = input.replace('"/etc/machine-id"', repr(str(self.hs["etc"] / "machine-id")))
                cef_val = {"running": True, "active_account": "111111", "shortcuts": [], "running_appids": []}
                script = script.replace("cef = _cef_probe()", f"cef = {cef_val!r}")
                env = dict(os.environ, HOME=str(home), PATH=str(self.hs["bin"]) + os.pathsep + os.environ["PATH"])
                return subprocess.run(
                    [sys.executable, "-"], input=script, env=env, cwd=home,
                    capture_output=True, text=True, check=True, timeout=timeout,
                ).stdout
            if cmd.startswith("steam steam://rungameid/"):
                uri = cmd.split()[1]
                subprocess.run([str(self.hs["bin"] / "steam"), uri], check=True)
                dispatches.append(uri)
                return ""
            raise AssertionError(f"Unexpected SSH command: {cmd}")

        with mock.patch.object(frame_android, "ssh", side_effect=fake_ssh), \
             mock.patch.object(server, "ensure_master"), \
             mock.patch.object(server, "_active_device_id", return_value="dev-a"):
            try:
                scan1 = server.imported_action({"action": "scan"})
                heroic_cand = next(c for c in scan1["candidates"] if c["name"] == "Heroic Games")
                heroic_id = heroic_cand["id"]
                server.imported_action({"action": "import", "scan_token": scan1["scan_token"], "ids": [heroic_id]})
                server.imported_action({"action": "launch", "id": heroic_id})
                self.assertEqual(len(dispatches), 1)

                # Control: missing file -> stale & HTTP 409, 0 dispatches
                heroic.unlink()
                dispatches.clear()
                item_absent = next(x for x in server.imported_action({"action": "refresh"})["items"] if x["id"] == heroic_id)
                self.assertEqual(item_absent["status"], "stale")
                self.assertFalse(item_absent["launch_supported"])
                with self.assertRaises(server.Failure) as ctx_abs:
                    server.imported_action({"action": "launch", "id": heroic_id})
                self.assertEqual(ctx_abs.exception.status, 409)
                self.assertEqual(dispatches, [])

                # Replace launcher path with an empty directory -> must fail closed identically!
                heroic.mkdir()
                self.assertFalse(heroic.is_file())
                self.assertTrue(heroic.is_dir())

                probe = frame_existing.probe_frame()
                analysis = frame_existing.analyze_probe(probe, saved_items=(), device_id="dev-a")
                self.assertFalse(any(c["name"] == "Heroic Games" for c in analysis["candidates"]))
                self.assertTrue(any(s["name"] == "Heroic Games" and s["status"] == "stale" for s in analysis["skipped"]))

                item_dir = next(x for x in server.imported_action({"action": "refresh"})["items"] if x["id"] == heroic_id)
                self.assertEqual(item_dir["status"], "stale")
                self.assertFalse(item_dir["launch_supported"])
                with self.assertRaises(server.Failure) as ctx_dir:
                    server.imported_action({"action": "launch", "id": heroic_id})
                self.assertEqual(ctx_dir.exception.status, 409)
                self.assertEqual(dispatches, [])

                # Stale scan token captured while Heroic was a file must refuse import once replaced by directory
                server.imported_action({"action": "remove", "id": heroic_id})
                stale_imp = server.imported_action({"action": "import", "scan_token": scan1["scan_token"], "ids": [heroic_id]})
                self.assertEqual(stale_imp["imported"], [])

                # Restore regular file -> valid positive re-import & Open succeeds
                heroic.rmdir()
                heroic.write_bytes(orig_bytes)
                heroic.chmod(0o755)
                scan2 = server.imported_action({"action": "scan"})
                h2 = next(c for c in scan2["candidates"] if c["name"] == "Heroic Games")
                self.assertTrue(h2["launch_supported"])
                server.imported_action({"action": "import", "scan_token": scan2["scan_token"], "ids": [h2["id"]]})
                server.imported_action({"action": "launch", "id": h2["id"]})
                self.assertEqual(len(dispatches), 1)
                server.imported_action({"action": "remove", "id": h2["id"]})
                self.assertEqual(server.imported_action({"action": "refresh"})["items"], [])
            finally:
                if heroic.is_dir():
                    heroic.rmdir()
                if not heroic.is_file():
                    heroic.write_bytes(orig_bytes)
                    heroic.chmod(0o755)
            self.assertEqual(snapshot_tree(home), initial_tree)

    def test_multi_account_flatpak_and_devkit_independent_import_persistence_reopen_and_removal(self):
        """Blocker 3: account A's Flatpak/Devkit saves never suppress account B; A+B persist across A/B/A with wrong-account guards."""
        home = self.hs["home"]
        acct2_cfg = home / ".local/share/Steam/userdata/222222/config"
        acct2_cfg.mkdir(parents=True)
        ext_devkit = home / "devkit-game/ValveClientBuild"
        acct2_rows = [
            {"appid": 3200000222, "name": "Firefox", "exe": f'"{self.hs["bin"]}/flatpak"', "launch_options": "run org.mozilla.firefox"},
            {"appid": 3200000223, "name": "Valve Client Build", "exe": f'"{ext_devkit}/game.exe"', "start_dir": f'"{ext_devkit}"', "devkit_gameid": "ValveClientBuild"},
        ]
        (acct2_cfg / "shortcuts.vdf").write_bytes(build_shortcuts_vdf(acct2_rows))
        stamp_path = home / frame_titles.UTILS / frame_titles.STAMP
        stamp_path.write_text(frame_titles.utils_stamp(), encoding="utf-8")
        before_tree = snapshot_tree(home)

        dispatches = []
        state = {"active": "111111"}

        def fake_ssh(cmd, input=None, timeout=45):
            if cmd == "python3 -":
                script = input.replace('"/etc/machine-id"', repr(str(self.hs["etc"] / "machine-id")))
                cef_val = {"running": True, "active_account": state["active"], "shortcuts": [], "running_appids": []}
                script = script.replace("cef = _cef_probe()", f"cef = {cef_val!r}")
                env = dict(os.environ, HOME=str(home), PATH=str(self.hs["bin"]) + os.pathsep + os.environ["PATH"])
                return subprocess.run(
                    [sys.executable, "-"], input=script, env=env, cwd=home,
                    capture_output=True, text=True, check=True, timeout=timeout,
                ).stdout
            if cmd.startswith("steam steam://rungameid/"):
                uri = cmd.split()[1]
                subprocess.run([str(self.hs["bin"] / "steam"), uri], check=True)
                dispatches.append(f"steam {uri}")
                return ""
            if "steam-devkit-rpc run-game" in cmd:
                out = subprocess.check_output(
                    ["bash", "-c", cmd], cwd=str(home), text=True, timeout=timeout,
                    env=dict(os.environ, HOME=str(home), PATH=str(self.hs["bin"]) + os.pathsep + os.environ["PATH"]),
                )
                dispatches.append(cmd)
                return out
            if cmd.startswith("cat devkit-utils/") or "test -d devkit-game/" in cmd:
                return subprocess.check_output(
                    ["bash", "-c", cmd], cwd=str(home), text=True, timeout=timeout,
                    env=dict(os.environ, HOME=str(home), PATH=str(self.hs["bin"]) + os.pathsep + os.environ["PATH"]),
                )
            raise AssertionError(f"Unexpected SSH command: {cmd}")

        with mock.patch.object(frame_android, "ssh", side_effect=fake_ssh), \
             mock.patch.object(server, "ensure_master"), \
             mock.patch.object(server, "_active_device_id", return_value="dev-a"):
            # 1. Account A (111111): scan, import Firefox & Valve Client Build, verify ready & same-account Open
            scan_a = server.imported_action({"action": "scan"})
            ff_a = next(c for c in scan_a["candidates"] if c["name"] == "Firefox")
            dk_a = next(c for c in scan_a["candidates"] if c["name"] == "Valve Client Build")
            self.assertEqual(ff_a["steam_account"], "111111")
            self.assertEqual(dk_a["steam_account"], "111111")
            imp_a = server.imported_action({"action": "import", "scan_token": scan_a["scan_token"], "ids": [ff_a["id"], dk_a["id"]]})
            self.assertEqual(len(imp_a["imported"]), 2)
            server.imported_action({"action": "launch", "id": ff_a["id"]})
            server.imported_action({"action": "launch", "id": dk_a["id"]})
            self.assertEqual(len(dispatches), 2)

            # 2. Switch to Account B (222222): A's saves are wrong_account (409, 0 RPCs), and B CAN discover & import its own!
            state["active"] = "222222"
            dispatches.clear()
            ref_b_before = {x["id"]: x for x in server.imported_action({"action": "refresh"})["items"]}
            self.assertEqual(ref_b_before[ff_a["id"]]["status"], "wrong_account")
            self.assertEqual(ref_b_before[dk_a["id"]]["status"], "wrong_account")
            for blocked_id in (ff_a["id"], dk_a["id"]):
                with self.assertRaises(server.Failure) as ctx:
                    server.imported_action({"action": "launch", "id": blocked_id})
                self.assertEqual(ctx.exception.status, 409)
            self.assertEqual(dispatches, [])

            scan_b = server.imported_action({"action": "scan"})
            ff_b = next((c for c in scan_b["candidates"] if c["name"] == "Firefox"), None)
            dk_b = next((c for c in scan_b["candidates"] if c["name"] == "Valve Client Build"), None)
            self.assertIsNotNone(ff_b, f"Account B Firefox wrongly suppressed: {scan_b['skipped']}")
            self.assertIsNotNone(dk_b, f"Account B Devkit wrongly suppressed: {scan_b['skipped']}")
            self.assertNotEqual(ff_b["id"], ff_a["id"])
            self.assertNotEqual(dk_b["id"], dk_a["id"])
            self.assertEqual(ff_b["steam_account"], "222222")
            self.assertEqual(ff_b["launcher"]["appid"], 3200000222)
            self.assertEqual(dk_b["steam_account"], "222222")
            self.assertEqual(dk_b["launcher"]["appid"], 3200000223)

            imp_b = server.imported_action({"action": "import", "scan_token": scan_b["scan_token"], "ids": [ff_b["id"], dk_b["id"]]})
            self.assertEqual(len(imp_b["imported"]), 2)
            self.assertEqual(len(imp_b["items"]), 4)

            # Re-scan on Account B deduplicates B's own imported Firefox & Devkit
            scan_b2 = server.imported_action({"action": "scan"})
            self.assertFalse(any(c["name"] in ("Firefox", "Valve Client Build") for c in scan_b2["candidates"]))
            self.assertTrue(any(s["name"] == "Firefox" and s["status"] == "already_imported" for s in scan_b2["skipped"]))
            self.assertTrue(any(s["name"] == "Valve Client Build" and s["status"] == "already_imported" for s in scan_b2["skipped"]))

            # On Account B: B's items open cleanly; A's items remain blocked with 0 RPCs
            server.imported_action({"action": "launch", "id": ff_b["id"]})
            server.imported_action({"action": "launch", "id": dk_b["id"]})
            self.assertEqual(len(dispatches), 2)
            self.assertIn(frame_existing._shortcut_game_id(3200000222), dispatches[0])
            self.assertIn("gameid=ValveClientBuild", dispatches[1])
            dispatches.clear()
            for blocked_id in (ff_a["id"], dk_a["id"]):
                with self.assertRaises(server.Failure) as ctx:
                    server.imported_action({"action": "launch", "id": blocked_id})
                self.assertEqual(ctx.exception.status, 409)
            self.assertEqual(dispatches, [])

            # 3. Switch back to Account A (A/B/A persistence): all 4 survive, A re-opens, B is wrong_account (0 RPCs)
            state["active"] = "111111"
            ref_a_again = {x["id"]: x for x in server.imported_action({"action": "refresh"})["items"]}
            self.assertEqual(set(ref_a_again), {ff_a["id"], dk_a["id"], ff_b["id"], dk_b["id"]})
            self.assertEqual(ref_a_again[ff_a["id"]]["status"], "ready")
            self.assertEqual(ref_a_again[dk_a["id"]]["status"], "ready")
            self.assertEqual(ref_a_again[ff_b["id"]]["status"], "wrong_account")
            self.assertEqual(ref_a_again[dk_b["id"]]["status"], "wrong_account")

            server.imported_action({"action": "launch", "id": ff_a["id"]})
            server.imported_action({"action": "launch", "id": dk_a["id"]})
            self.assertEqual(len(dispatches), 2)
            self.assertIn(frame_existing._shortcut_game_id(3200000104), dispatches[0])
            dispatches.clear()
            for blocked_id in (ff_b["id"], dk_b["id"]):
                with self.assertRaises(server.Failure) as ctx:
                    server.imported_action({"action": "launch", "id": blocked_id})
                self.assertEqual(ctx.exception.status, 409)
            self.assertEqual(dispatches, [])

            # 4. Reference-only removal of Account A's entries preserves Account B's entries and Frame files
            server.imported_action({"action": "remove", "id": ff_a["id"]})
            server.imported_action({"action": "remove", "id": dk_a["id"]})
            state["active"] = "222222"
            remaining = {x["id"]: x for x in server.imported_action({"action": "refresh"})["items"]}
            self.assertEqual(set(remaining), {ff_b["id"], dk_b["id"]})
            self.assertEqual(remaining[ff_b["id"]]["status"], "ready")
            self.assertEqual(remaining[dk_b["id"]]["status"], "ready")
            server.imported_action({"action": "launch", "id": ff_b["id"]})
            self.assertEqual(len(dispatches), 1)
            server.imported_action({"action": "remove", "id": ff_b["id"]})
            server.imported_action({"action": "remove", "id": dk_b["id"]})
            self.assertEqual(server.imported_action({"action": "refresh"})["items"], [])

            # 5. Prior (legacy unscoped-ID) saves under account 111111 still deduplicate on 111111 and never block 222222
            probe_now = frame_existing.probe_frame()
            hid = probe_now["headset_id"]
            legacy_ff = frame_existing._normalize_saved_item({
                "id": frame_existing._import_id("flatpak", "org.mozilla.firefox"),
                "kind": "flatpak",
                "category": "flatpak",
                "name": "Firefox",
                "source_label": "Flatpak (user)",
                "flatpak_id": "org.mozilla.firefox",
                "launcher": {"method": "steam_shortcut", "appid": 3200000104, "steam_account": "111111"},
                "steam_account": "111111",
                "location": "org.mozilla.firefox",
                "imported_at": 1700000000,
            })
            legacy_dk = frame_existing._normalize_saved_item({
                "id": frame_existing._import_id("devkit", "ValveClientBuild"),
                "kind": "devkit",
                "category": "devkit",
                "name": "Valve Client Build",
                "source_label": "External Devkit game",
                "devkit_id": "ValveClientBuild",
                "launcher": {"method": "devkit", "devkit_id": "ValveClientBuild", "appid": 3200000105, "steam_account": "111111"},
                "steam_account": "111111",
                "location": "~/devkit-game/ValveClientBuild",
                "imported_at": 1700000000,
            })
            frame_existing._save_store({
                "version": frame_existing.STORE_VERSION,
                "targets": {
                    f"headset:{hid}": {
                        "headset_id": hid,
                        "device_id": "dev-a",
                        "updated_at": 1700000000,
                        "items": [legacy_ff, legacy_dk],
                    },
                },
            })
            # Account 111111 sees legacy records as ready & already_imported (no duplicate offered)
            state["active"] = "111111"
            scan_leg_a = server.imported_action({"action": "scan"})
            self.assertFalse(any(c["name"] in ("Firefox", "Valve Client Build") for c in scan_leg_a["candidates"]))
            ref_leg_a = {x["id"]: x for x in server.imported_action({"action": "refresh"})["items"]}
            self.assertEqual(ref_leg_a[legacy_ff["id"]]["status"], "ready")
            self.assertEqual(ref_leg_a[legacy_dk["id"]]["status"], "ready")

            # Account 222222 still gets its own Firefox & Valve Client Build while legacy 111111 stays wrong_account
            state["active"] = "222222"
            scan_leg_b = server.imported_action({"action": "scan"})
            self.assertTrue(any(c["name"] == "Firefox" and c["steam_account"] == "222222" for c in scan_leg_b["candidates"]))
            self.assertTrue(any(c["name"] == "Valve Client Build" and c["steam_account"] == "222222" for c in scan_leg_b["candidates"]))

        self.assertEqual(snapshot_tree(home), before_tree)

    def test_android_shortcut_repoint_same_folder_change_spellings_and_legacy_fail_safe(self):
        """P1 #1 regression: real launcher binding across scan/import/reload/launch, same-folder exe change, equivalent spellings, and fail-safe legacy records."""
        home = self.hs["home"]
        vr_dir = home / "Applications/Android/org.external.vrgame"
        vr_launch = vr_dir / "launch.sh"
        orig_launch = vr_launch.read_bytes()
        orig_vdf = self.hs["acct1_vdf"].read_bytes()
        other_sh = vr_dir / "other.sh"
        non_lepton = vr_dir / "heroic-copy.AppImage"
        initial_tree = snapshot_tree(home)
        dispatches = []
        state = {"active": "111111", "cef_shortcuts": []}

        def fake_ssh(cmd, input=None, timeout=45):
            if cmd == "python3 -":
                script = input.replace('"/etc/machine-id"', repr(str(self.hs["etc"] / "machine-id")))
                cef_val = {
                    "running": True,
                    "active_account": state["active"],
                    "shortcuts": state["cef_shortcuts"],
                    "running_appids": [],
                }
                script = script.replace("cef = _cef_probe()", f"cef = {cef_val!r}")
                env = dict(os.environ, HOME=str(home), PATH=str(self.hs["bin"]) + os.pathsep + os.environ["PATH"])
                return subprocess.run(
                    [sys.executable, "-"], input=script, env=env, cwd=home,
                    capture_output=True, text=True, check=True, timeout=timeout,
                ).stdout
            if cmd.startswith("steam steam://rungameid/"):
                uri = cmd.split()[1]
                subprocess.run([str(self.hs["bin"] / "steam"), uri], check=True)
                dispatches.append(uri)
                return ""
            raise AssertionError(f"Unexpected SSH command: {cmd}")

        def read_vdf_rows():
            return json.loads(fake_ssh("python3 -", input=frame_existing._build_probe_script()))["vdf_shortcuts"]["111111"]

        def write_rows(rows):
            self.hs["acct1_vdf"].write_bytes(build_shortcuts_vdf(rows))
            state["cef_shortcuts"] = [dict(r) for r in rows]

        state["cef_shortcuts"] = read_vdf_rows()

        with mock.patch.object(frame_android, "ssh", side_effect=fake_ssh), \
             mock.patch.object(server, "ensure_master"), \
             mock.patch.object(server, "_active_device_id", return_value="dev-a"):
            try:
                # 1. Scan binds canonical resolved launcher target in launcher["target"]
                scan1 = server.imported_action({"action": "scan"})
                vr_cand = next(c for c in scan1["candidates"] if c["name"] == "External VR Game")
                vr_id = vr_cand["id"]
                appid = vr_cand["launcher"]["appid"]
                self.assertEqual(vr_cand["launcher"]["target"], "~/Applications/Android/org.external.vrgame/launch.sh")

                # 2. Repoint 3200000102 in BOTH CEF & VDF from launch.sh to heroic.AppImage while KEEPING Start In at org.external.vrgame
                repointed = [dict(r) for r in read_vdf_rows()]
                next(r for r in repointed if r["appid"] == appid)["exe"] = f'"{self.hs["heroic"]}"'
                write_rows(repointed)

                # Old scan token must refuse import; fresh probe must NOT match 3200000102 to org.external.vrgame
                live_after_repoint = frame_existing.analyze_probe(frame_existing.probe_frame(), device_id="dev-a")
                self.assertFalse(any(c["id"] == vr_id for c in live_after_repoint["candidates"]))
                stale_imp = server.imported_action({"action": "import", "scan_token": scan1["scan_token"], "ids": [vr_id]})
                self.assertEqual(stale_imp["imported"], [])
                self.assertEqual(len(stale_imp["skipped"]), 1)

                # 3. Same-folder executable change (launch.sh -> other.sh in org.external.vrgame) also blocks stale scan token
                other_sh.write_text("#!/bin/bash\nexec lepton waitforexitandrun -- app.apk\n", encoding="utf-8")
                other_sh.chmod(0o755)
                same_folder_rows = [dict(r) for r in read_vdf_rows()]
                next(r for r in same_folder_rows if r["appid"] == appid)["exe"] = f'"{other_sh}"'
                write_rows(same_folder_rows)
                stale_same_folder = server.imported_action({"action": "import", "scan_token": scan1["scan_token"], "ids": [vr_id]})
                self.assertEqual(stale_same_folder["imported"], [])
                self.assertEqual(len(stale_same_folder["skipped"]), 1)

                # 4. Restore valid launch.sh -> import, reload ready, valid positive Open succeeds
                self.hs["acct1_vdf"].write_bytes(orig_vdf)
                state["cef_shortcuts"] = read_vdf_rows()
                scan_ok = server.imported_action({"action": "scan"})
                imp_ok = server.imported_action({"action": "import", "scan_token": scan_ok["scan_token"], "ids": [vr_id]})
                self.assertEqual(len(imp_ok["imported"]), 1)
                self.assertEqual(imp_ok["imported"][0]["launcher"]["target"], "~/Applications/Android/org.external.vrgame/launch.sh")
                frame_existing.clear_scans()
                ref_ok = next(x for x in server.imported_action({"action": "refresh"})["items"] if x["id"] == vr_id)
                self.assertEqual(ref_ok["status"], "ready")
                self.assertTrue(ref_ok["launch_supported"])
                server.imported_action({"action": "launch", "id": vr_id})
                self.assertEqual(len(dispatches), 1)

                # 5. Saved record after cross-folder repoint (keeping Start In at org.external.vrgame) -> stale, 409, 0 RPC
                write_rows(repointed)
                frame_existing.clear_scans()
                ref_repointed = next(x for x in server.imported_action({"action": "refresh"})["items"] if x["id"] == vr_id)
                self.assertEqual(ref_repointed["status"], "stale")
                self.assertFalse(ref_repointed["launch_supported"])
                dispatches.clear()
                with self.assertRaises(server.Failure) as ctx_rep:
                    server.imported_action({"action": "launch", "id": vr_id})
                self.assertEqual(ctx_rep.exception.status, 409)
                self.assertEqual(dispatches, [])

                # 6. Saved record after same-folder exe change (launch.sh -> other.sh) -> stale, 409, 0 RPC
                write_rows(same_folder_rows)
                frame_existing.clear_scans()
                ref_same_dir = next(x for x in server.imported_action({"action": "refresh"})["items"] if x["id"] == vr_id)
                self.assertEqual(ref_same_dir["status"], "stale")
                self.assertFalse(ref_same_dir["launch_supported"])
                with self.assertRaises(server.Failure) as ctx_same:
                    server.imported_action({"action": "launch", "id": vr_id})
                self.assertEqual(ctx_same.exception.status, 409)
                self.assertEqual(dispatches, [])

                # 7. Symlink replacing launch.sh inside org.external.vrgame pointing to heroic.AppImage -> stale, 409, 0 RPC
                self.hs["acct1_vdf"].write_bytes(orig_vdf)
                state["cef_shortcuts"] = read_vdf_rows()
                vr_launch.unlink()
                os.symlink(str(self.hs["heroic"]), str(vr_launch))
                ref_sym = next(x for x in server.imported_action({"action": "refresh"})["items"] if x["id"] == vr_id)
                self.assertEqual(ref_sym["status"], "stale")
                self.assertFalse(ref_sym["launch_supported"])
                with self.assertRaises(server.Failure) as ctx_sym:
                    server.imported_action({"action": "launch", "id": vr_id})
                self.assertEqual(ctx_sym.exception.status, 409)
                self.assertEqual(dispatches, [])
                vr_launch.unlink()
                vr_launch.write_bytes(orig_launch)
                vr_launch.chmod(0o755)

                # 8. Equivalent spellings & quotes of the SAME launcher stay ready and open cleanly
                spellings = [
                    (str(vr_launch), f'"{vr_dir}"'),                                 # unquoted
                    (f"'{vr_launch}'", f'"{vr_dir}"'),                               # single-quoted
                    ('"~/Applications/Android/org.external.vrgame/launch.sh"', f'"{vr_dir}"'),
                    (f'"{vr_dir}/./launch.sh"', f'"{vr_dir}/"'),                     # dot segment & trailing slash
                    ('"./launch.sh"', f'"{vr_dir}"'),                                # relative to Start In
                ]
                base_rows = read_vdf_rows()
                for exe_spelling, sdir_spelling in spellings:
                    with self.subTest(exe=exe_spelling, start_dir=sdir_spelling):
                        rows_sp = [dict(r) for r in base_rows]
                        sc_sp = next(r for r in rows_sp if r["appid"] == appid)
                        sc_sp["exe"] = exe_spelling
                        sc_sp["start_dir"] = sdir_spelling
                        write_rows(rows_sp)
                        ref_sp = next(x for x in server.imported_action({"action": "refresh"})["items"] if x["id"] == vr_id)
                        self.assertEqual(ref_sp["status"], "ready")
                        self.assertTrue(ref_sp["launch_supported"])
                        dispatches.clear()
                        server.imported_action({"action": "launch", "id": vr_id})
                        self.assertEqual(len(dispatches), 1)

                # 9. Fail-safe legacy record (saved without launcher["target"], location = folder only)
                store = frame_existing._load_store()
                bucket = next(iter(store["targets"].values()))
                bucket["items"][0]["launcher"].pop("target", None)
                bucket["items"][0]["location"] = "~/Applications/Android/org.external.vrgame"
                frame_existing._save_store(store)

                # 9a. Intact legacy record -> ready & opens cleanly
                self.hs["acct1_vdf"].write_bytes(orig_vdf)
                state["cef_shortcuts"] = read_vdf_rows()
                ref_leg_ok = next(x for x in server.imported_action({"action": "refresh"})["items"] if x["id"] == vr_id)
                self.assertEqual(ref_leg_ok["status"], "ready")
                self.assertTrue(ref_leg_ok["launch_supported"])
                dispatches.clear()
                server.imported_action({"action": "launch", "id": vr_id})
                self.assertEqual(len(dispatches), 1)

                # 9b. Legacy record repointed to heroic.AppImage (keeping Start In) -> stale, 409, 0 RPC
                write_rows(repointed)
                ref_leg_rep = next(x for x in server.imported_action({"action": "refresh"})["items"] if x["id"] == vr_id)
                self.assertEqual(ref_leg_rep["status"], "stale")
                self.assertFalse(ref_leg_rep["launch_supported"])
                dispatches.clear()
                with self.assertRaises(server.Failure) as ctx_lrep:
                    server.imported_action({"action": "launch", "id": vr_id})
                self.assertEqual(ctx_lrep.exception.status, 409)
                self.assertEqual(dispatches, [])

                # 9c. Legacy record repointed to non-Lepton ELF binary inside org.external.vrgame -> stale, 409, 0 RPC
                non_lepton.write_bytes(self.hs["heroic"].read_bytes())
                non_lepton.chmod(0o755)
                elf_rows = [dict(r) for r in read_vdf_rows()]
                next(r for r in elf_rows if r["appid"] == appid)["exe"] = f'"{non_lepton}"'
                write_rows(elf_rows)
                ref_leg_elf = next(x for x in server.imported_action({"action": "refresh"})["items"] if x["id"] == vr_id)
                self.assertEqual(ref_leg_elf["status"], "stale")
                self.assertFalse(ref_leg_elf["launch_supported"])
                with self.assertRaises(server.Failure) as ctx_lelf:
                    server.imported_action({"action": "launch", "id": vr_id})
                self.assertEqual(ctx_lelf.exception.status, 409)
                self.assertEqual(dispatches, [])

                # Reference-only removal leaves Frame files untouched
                server.imported_action({"action": "remove", "id": vr_id})
                self.assertEqual(server.imported_action({"action": "refresh"})["items"], [])
            finally:
                self.hs["acct1_vdf"].write_bytes(orig_vdf)
                if vr_launch.is_symlink() or not vr_launch.exists():
                    if vr_launch.is_symlink():
                        vr_launch.unlink()
                    vr_launch.write_bytes(orig_launch)
                    vr_launch.chmod(0o755)
                for extra in (other_sh, non_lepton):
                    if extra.exists() or extra.is_symlink():
                        extra.unlink()
            self.assertEqual(snapshot_tree(home), initial_tree)

    def test_lossless_launcher_targets_preserve_quotes_spaces_and_long_paths_across_probe_and_dispatch(self):
        """Follow-up regression: literal trailing quotes/spaces and >260-char targets stay lossless across probe, import, reload, and Open."""
        home = self.hs["home"]
        heroic = self.hs["heroic"]
        heroic_apos = Path(str(heroic) + "'")
        heroic_space = Path(str(heroic) + " ")
        spaced_dir = home / "Apps" / "Bob's Space Dir"
        spaced_sh = spaced_dir / "my game.sh"
        vr_dir = home / "Applications/Android/org.external.vrgame"
        vr_launch = vr_dir / "launch.sh"
        deep_root = vr_dir / ("a" * 105)
        deep_dir = deep_root / ("b" * 105)
        long_a = deep_dir / "launch-one.sh"
        long_b = deep_dir / "launch-two.sh"
        orig_vdf = self.hs["acct1_vdf"].read_bytes()
        initial_tree = snapshot_tree(home)
        dispatches = []
        state = {"active": "111111", "cef_shortcuts": []}

        def fake_ssh(cmd, input=None, timeout=45):
            if cmd == "python3 -":
                script = input.replace('"/etc/machine-id"', repr(str(self.hs["etc"] / "machine-id")))
                cef_val = {
                    "running": True,
                    "active_account": state["active"],
                    "shortcuts": state["cef_shortcuts"],
                    "running_appids": [],
                }
                script = script.replace("cef = _cef_probe()", f"cef = {cef_val!r}")
                env = dict(os.environ, HOME=str(home), PATH=str(self.hs["bin"]) + os.pathsep + os.environ["PATH"])
                return subprocess.run(
                    [sys.executable, "-"], input=script, env=env, cwd=home,
                    capture_output=True, text=True, check=True, timeout=timeout,
                ).stdout
            if cmd.startswith("steam steam://rungameid/"):
                uri = cmd.split()[1]
                subprocess.run([str(self.hs["bin"] / "steam"), uri], check=True)
                dispatches.append(uri)
                return ""
            raise AssertionError(f"Unexpected SSH command: {cmd}")

        def read_vdf_rows():
            return json.loads(fake_ssh("python3 -", input=frame_existing._build_probe_script()))["vdf_shortcuts"]["111111"]

        def write_rows(rows):
            self.hs["acct1_vdf"].write_bytes(build_shortcuts_vdf(rows))
            state["cef_shortcuts"] = [dict(r) for r in rows]

        def set_shortcut(appid, exe, start_dir=None):
            rows = [dict(r) for r in read_vdf_rows()]
            row = next(r for r in rows if r["appid"] == appid)
            row["exe"] = exe
            if start_dir is not None:
                row["start_dir"] = start_dir
            write_rows(rows)

        state["cef_shortcuts"] = read_vdf_rows()

        with mock.patch.object(frame_android, "ssh", side_effect=fake_ssh), \
             mock.patch.object(server, "ensure_master"), \
             mock.patch.object(server, "_active_device_id", return_value="dev-a"):
            try:
                # --- Part A: literal trailing apostrophe, trailing space, and spaced/apostrophe paths ---
                for extra in (heroic_apos, heroic_space):
                    extra.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                    extra.chmod(0o755)
                spaced_dir.mkdir(parents=True)
                spaced_sh.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                spaced_sh.chmod(0o755)

                scan_h = server.imported_action({"action": "scan"})
                h_cand = next(c for c in scan_h["candidates"] if c["name"] == "Heroic Games")
                h_id = h_cand["id"]
                h_appid = h_cand["launcher"]["appid"]
                self.assertEqual(h_cand["launcher"]["target"], "~/Apps/Heroic/heroic.AppImage")

                # Repoint to heroic.AppImage' (distinct file ending in literal apostrophe) -> stale scan rejected
                set_shortcut(h_appid, f'"{heroic_apos}"')
                stale_apos_imp = server.imported_action({"action": "import", "scan_token": scan_h["scan_token"], "ids": [h_id]})
                self.assertEqual(stale_apos_imp["imported"], [])
                self.assertEqual(len(stale_apos_imp["skipped"]), 1)

                # Restore heroic.AppImage, import cleanly, verify valid Open dispatches once
                self.hs["acct1_vdf"].write_bytes(orig_vdf)
                state["cef_shortcuts"] = read_vdf_rows()
                h_imp = server.imported_action({"action": "import", "scan_token": server.imported_action({"action": "scan"})["scan_token"], "ids": [h_id]})
                self.assertEqual(len(h_imp["imported"]), 1)
                frame_existing.clear_scans()
                h_ok = next(x for x in server.imported_action({"action": "refresh"})["items"] if x["id"] == h_id)
                self.assertEqual(h_ok["status"], "ready")
                dispatches.clear()
                server.imported_action({"action": "launch", "id": h_id})
                self.assertEqual(len(dispatches), 1)

                # Repoint saved Heroic to heroic.AppImage' and heroic.AppImage<space> -> both stale, 409, 0 dispatches
                for wrong_exe in (f'"{heroic_apos}"', f'"{heroic_space}"'):
                    with self.subTest(wrong_exe=wrong_exe):
                        set_shortcut(h_appid, wrong_exe)
                        frame_existing.clear_scans()
                        ref_wrong = next(x for x in server.imported_action({"action": "refresh"})["items"] if x["id"] == h_id)
                        self.assertEqual(ref_wrong["status"], "stale")
                        self.assertFalse(ref_wrong["launch_supported"])
                        dispatches.clear()
                        with self.assertRaises(server.Failure) as ctx_wrong:
                            server.imported_action({"action": "launch", "id": h_id})
                        self.assertEqual(ctx_wrong.exception.status, 409)
                        self.assertEqual(dispatches, [])

                # Genuine positive: import heroic.AppImage' directly -> ready & dispatches (quoted and unquoted equivalents),
                # then repointing back to heroic.AppImage fails closed
                server.imported_action({"action": "remove", "id": h_id})
                set_shortcut(h_appid, f'"{heroic_apos}"')
                apos_scan = server.imported_action({"action": "scan"})
                apos_cand = next(c for c in apos_scan["candidates"] if c["id"] == h_id)
                self.assertEqual(apos_cand["launcher"]["target"], "~/Apps/Heroic/heroic.AppImage'")
                apos_imp = server.imported_action({"action": "import", "scan_token": apos_scan["scan_token"], "ids": [h_id]})
                self.assertEqual(apos_imp["imported"][0]["launcher"]["target"], "~/Apps/Heroic/heroic.AppImage'")
                for equiv_exe in (f'"{heroic_apos}"', str(heroic_apos)):
                    set_shortcut(h_appid, equiv_exe)
                    frame_existing.clear_scans()
                    ref_apos = next(x for x in server.imported_action({"action": "refresh"})["items"] if x["id"] == h_id)
                    self.assertEqual(ref_apos["status"], "ready")
                    self.assertTrue(ref_apos["launch_supported"])
                    dispatches.clear()
                    server.imported_action({"action": "launch", "id": h_id})
                    self.assertEqual(len(dispatches), 1)
                set_shortcut(h_appid, f'"{heroic}"')
                frame_existing.clear_scans()
                ref_back = next(x for x in server.imported_action({"action": "refresh"})["items"] if x["id"] == h_id)
                self.assertEqual(ref_back["status"], "stale")
                dispatches.clear()
                with self.assertRaises(server.Failure) as ctx_back:
                    server.imported_action({"action": "launch", "id": h_id})
                self.assertEqual(ctx_back.exception.status, 409)
                self.assertEqual(dispatches, [])

                # Genuine positive: spaced path with internal apostrophe imports, reloads ready, and dispatches
                server.imported_action({"action": "remove", "id": h_id})
                set_shortcut(h_appid, f'"{spaced_sh}"', start_dir=f'"{spaced_dir}"')
                sp_scan = server.imported_action({"action": "scan"})
                sp_imp = server.imported_action({"action": "import", "scan_token": sp_scan["scan_token"], "ids": [h_id]})
                self.assertEqual(sp_imp["imported"][0]["launcher"]["target"], "~/Apps/Bob's Space Dir/my game.sh")
                frame_existing.clear_scans()
                ref_sp = next(x for x in server.imported_action({"action": "refresh"})["items"] if x["id"] == h_id)
                self.assertEqual(ref_sp["status"], "ready")
                dispatches.clear()
                server.imported_action({"action": "launch", "id": h_id})
                self.assertEqual(len(dispatches), 1)
                server.imported_action({"action": "remove", "id": h_id})

                # --- Part B: >260-char Android launcher & two distinct paths sharing first 260 chars ---
                self.hs["acct1_vdf"].write_bytes(orig_vdf)
                state["cef_shortcuts"] = read_vdf_rows()
                deep_dir.mkdir(parents=True)
                for f in (long_a, long_b):
                    f.write_bytes(vr_launch.read_bytes())
                    f.chmod(0o755)

                vr_rows = read_vdf_rows()
                vr_appid = next(r["appid"] for r in vr_rows if r["name"] == "External VR Game")
                set_shortcut(vr_appid, f'"{long_a}"')

                long_scan = server.imported_action({"action": "scan"})
                vr_cand = next(c for c in long_scan["candidates"] if c["name"] == "External VR Game")
                vr_id = vr_cand["id"]
                expected_a = f"~/Applications/Android/org.external.vrgame/{'a' * 105}/{'b' * 105}/launch-one.sh"
                expected_b = f"~/Applications/Android/org.external.vrgame/{'a' * 105}/{'b' * 105}/launch-two.sh"
                self.assertEqual(len(expected_a), 268)
                self.assertEqual(expected_a[:260], expected_b[:260])
                self.assertEqual(vr_cand["launcher"]["target"], expected_a)

                # Repoint to launch-two.sh (shares first 262 chars) -> identity mismatch, stale scan rejected
                set_shortcut(vr_appid, f'"{long_b}"')
                live_b = next(c for c in frame_existing.analyze_probe(frame_existing.probe_frame(), device_id="dev-a")["candidates"] if c["id"] == vr_id)
                self.assertEqual(live_b["launcher"]["target"], expected_b)
                self.assertFalse(frame_existing._candidate_identity_matches(vr_cand, live_b))
                stale_long = server.imported_action({"action": "import", "scan_token": long_scan["scan_token"], "ids": [vr_id]})
                self.assertEqual(stale_long["imported"], [])
                self.assertEqual(len(stale_long["skipped"]), 1)

                # Restore launch-one.sh -> import preserves full 268-char target; reload ready & Open dispatches
                set_shortcut(vr_appid, f'"{long_a}"')
                imp_long = server.imported_action({"action": "import", "scan_token": server.imported_action({"action": "scan"})["scan_token"], "ids": [vr_id]})
                self.assertEqual(len(imp_long["imported"]), 1)
                self.assertEqual(imp_long["imported"][0]["launcher"]["target"], expected_a)
                for equiv_long in (f'"{long_a}"', f"'{long_a}'", str(long_a)):
                    set_shortcut(vr_appid, equiv_long)
                    frame_existing.clear_scans()
                    ref_long = next(x for x in server.imported_action({"action": "refresh"})["items"] if x["id"] == vr_id)
                    self.assertEqual(ref_long["status"], "ready")
                    self.assertTrue(ref_long["launch_supported"])
                    dispatches.clear()
                    server.imported_action({"action": "launch", "id": vr_id})
                    self.assertEqual(len(dispatches), 1)

                # Repoint saved 268-char launcher to launch-two.sh (same first 262 chars) -> stale, 409, 0 dispatches
                set_shortcut(vr_appid, f'"{long_b}"')
                frame_existing.clear_scans()
                ref_long_stale = next(x for x in server.imported_action({"action": "refresh"})["items"] if x["id"] == vr_id)
                self.assertEqual(ref_long_stale["status"], "stale")
                self.assertFalse(ref_long_stale["launch_supported"])
                dispatches.clear()
                with self.assertRaises(server.Failure) as ctx_long:
                    server.imported_action({"action": "launch", "id": vr_id})
                self.assertEqual(ctx_long.exception.status, 409)
                self.assertEqual(dispatches, [])

                server.imported_action({"action": "remove", "id": vr_id})
                self.assertEqual(server.imported_action({"action": "refresh"})["items"], [])
            finally:
                self.hs["acct1_vdf"].write_bytes(orig_vdf)
                for extra in (heroic_apos, heroic_space):
                    if extra.exists() or extra.is_symlink():
                        extra.unlink()
                if spaced_dir.exists():
                    shutil.rmtree(spaced_dir)
                if deep_root.exists():
                    shutil.rmtree(deep_root)
            self.assertEqual(snapshot_tree(home), initial_tree)

    def test_multi_apk_all_android_discovery_paths_fail_closed_and_preserve_single_apk(self):
        """P1 #2 regression: enumerate all APKs across _inspect_apk_dir, _scan_android_dirs, and _scan_lepton_compat before selecting."""
        home = self.hs["home"]
        qmp_dir = self.hs["ext_and_dir"]
        vr_dir = home / "Applications/Android/org.external.vrgame"
        compat_pkg_dir = home / ".local/share/Steam/steamapps/compatdata/3056000/internal/data/app/org.adb.sideloaded-1"
        orig_qmp_apk = (qmp_dir / "player.apk").read_bytes()
        orig_vr_apk = (vr_dir / "app.apk").read_bytes()
        orig_vdf = self.hs["acct1_vdf"].read_bytes()
        initial_tree = snapshot_tree(home)
        dispatches = []
        state = {"active": "111111", "cef_shortcuts": []}

        def fake_ssh(cmd, input=None, timeout=45):
            if cmd == "python3 -":
                script = input.replace('"/etc/machine-id"', repr(str(self.hs["etc"] / "machine-id")))
                cef_val = {
                    "running": True,
                    "active_account": state["active"],
                    "shortcuts": state["cef_shortcuts"],
                    "running_appids": [],
                }
                script = script.replace("cef = _cef_probe()", f"cef = {cef_val!r}")
                env = dict(os.environ, HOME=str(home), PATH=str(self.hs["bin"]) + os.pathsep + os.environ["PATH"])
                return subprocess.run(
                    [sys.executable, "-"], input=script, env=env, cwd=home,
                    capture_output=True, text=True, check=True, timeout=timeout,
                ).stdout
            if cmd.startswith("steam steam://rungameid/"):
                uri = cmd.split()[1]
                subprocess.run([str(self.hs["bin"] / "steam"), uri], check=True)
                dispatches.append(uri)
                return ""
            raise AssertionError(f"Unexpected SSH command: {cmd}")

        def read_vdf_rows():
            return json.loads(fake_ssh("python3 -", input=frame_existing._build_probe_script()))["vdf_shortcuts"]["111111"]

        state["cef_shortcuts"] = read_vdf_rows()

        with mock.patch.object(frame_android, "ssh", side_effect=fake_ssh), \
             mock.patch.object(server, "ensure_master"), \
             mock.patch.object(server, "_active_device_id", return_value="dev-a"):
            try:
                # 1. Capture pre-mutation scan token for Quest Media Player, External VR Game, and Lepton ADB app
                scan1 = server.imported_action({"action": "scan"})
                qmp_cand = next(c for c in scan1["candidates"] if c["name"] == "Quest Media Player")
                vr_cand = next(c for c in scan1["candidates"] if c["name"] == "External VR Game")
                adb_cand = next(c for c in scan1["candidates"] if c.get("package") == "org.adb.sideloaded")
                qmp_id, vr_id, adb_id = qmp_cand["id"], vr_cand["id"], adb_cand["id"]

                # 2. Path A (_inspect_apk_dir): add app.apk (original pkg) alongside player.apk (different pkg)
                (qmp_dir / "app.apk").write_bytes(orig_qmp_apk)
                (qmp_dir / "player.apk").write_bytes(make_test_apk("org.different.player"))

                probe_qmp = frame_existing.probe_frame()
                qmp_hint = next(
                    v["script_hint"] for v in probe_qmp["shortcut_checks"].values()
                    if v.get("resolved", "").endswith("run-lepton.sh")
                )
                self.assertEqual(qmp_hint["apk_count"], 2)
                self.assertIsNone(qmp_hint["apk"])

                # Stale scan token must refuse import; fresh scan skips as ambiguous
                stale_qmp = server.imported_action({"action": "import", "scan_token": scan1["scan_token"], "ids": [qmp_id]})
                self.assertEqual(stale_qmp["imported"], [])
                scan_qmp_amb = server.imported_action({"action": "scan"})
                self.assertFalse(any(c["id"] == qmp_id for c in scan_qmp_amb["candidates"]))
                self.assertTrue(any(
                    s["name"] == "Quest Media Player" and s["status"] == "ambiguous"
                    for s in scan_qmp_amb["skipped"]
                ))

                # Restore single player.apk -> import cleanly, positive Open works
                (qmp_dir / "app.apk").unlink()
                (qmp_dir / "player.apk").write_bytes(orig_qmp_apk)
                scan_ok = server.imported_action({"action": "scan"})
                imp = server.imported_action({
                    "action": "import",
                    "scan_token": scan_ok["scan_token"],
                    "ids": [qmp_id, vr_id, adb_id],
                })
                self.assertEqual(len(imp["imported"]), 3)
                server.imported_action({"action": "launch", "id": qmp_id})
                server.imported_action({"action": "launch", "id": vr_id})
                self.assertEqual(len(dispatches), 2)

                # Re-introduce app.apk + player.apk on saved Quest Media Player -> ambiguous, 409, 0 RPC
                (qmp_dir / "app.apk").write_bytes(orig_qmp_apk)
                (qmp_dir / "player.apk").write_bytes(make_test_apk("org.different.player"))
                frame_existing.clear_scans()
                qmp_item = next(x for x in server.imported_action({"action": "refresh"})["items"] if x["id"] == qmp_id)
                self.assertEqual(qmp_item["status"], "ambiguous")
                self.assertFalse(qmp_item["launch_supported"])
                dispatches.clear()
                with self.assertRaises(server.Failure) as ctx_qmp:
                    server.imported_action({"action": "launch", "id": qmp_id})
                self.assertEqual(ctx_qmp.exception.status, 409)
                self.assertEqual(dispatches, [])

                # Symlinked second APK alongside app.apk -> still apk_count=2, ambiguous, 409, 0 RPC
                (qmp_dir / "player.apk").unlink()
                os.symlink(str(vr_dir / "app.apk"), str(qmp_dir / "player.apk"))
                qmp_sym = next(x for x in server.imported_action({"action": "refresh"})["items"] if x["id"] == qmp_id)
                self.assertEqual(qmp_sym["status"], "ambiguous")
                self.assertFalse(qmp_sym["launch_supported"])
                with self.assertRaises(server.Failure) as ctx_qsym:
                    server.imported_action({"action": "launch", "id": qmp_id})
                self.assertEqual(ctx_qsym.exception.status, 409)
                self.assertEqual(dispatches, [])

                # Restore single player.apk -> positive recovery works cleanly
                (qmp_dir / "player.apk").unlink()
                (qmp_dir / "app.apk").unlink()
                (qmp_dir / "player.apk").write_bytes(orig_qmp_apk)
                qmp_rec = next(x for x in server.imported_action({"action": "refresh"})["items"] if x["id"] == qmp_id)
                self.assertEqual(qmp_rec["status"], "ready")
                self.assertTrue(qmp_rec["launch_supported"])
                server.imported_action({"action": "launch", "id": qmp_id})
                self.assertEqual(len(dispatches), 1)

                # 3. Path B (_scan_android_dirs): add second APK alongside app.apk in ~/Applications/Android/org.external.vrgame
                (vr_dir / "second.apk").write_bytes(make_test_apk("org.different.game"))
                probe_vr = frame_existing.probe_frame()
                u_vr = next(u for u in probe_vr["unmanaged_android"] if u["folder"] == "org.external.vrgame")
                self.assertEqual(u_vr["apk_count"], 2)
                self.assertIsNone(u_vr["apk"])

                # Saved External VR Game becomes ambiguous, 409, 0 RPC
                vr_item = next(x for x in server.imported_action({"action": "refresh"})["items"] if x["id"] == vr_id)
                self.assertEqual(vr_item["status"], "ambiguous")
                self.assertFalse(vr_item["launch_supported"])
                dispatches.clear()
                with self.assertRaises(server.Failure) as ctx_vr:
                    server.imported_action({"action": "launch", "id": vr_id})
                self.assertEqual(ctx_vr.exception.status, 409)
                self.assertEqual(dispatches, [])

                # Fresh scan skips org.external.vrgame as ambiguous & stale scan refuses import after removing ref
                server.imported_action({"action": "remove", "id": vr_id})
                (vr_dir / "second.apk").unlink()
                pre_vr_multi_scan = server.imported_action({"action": "scan"})
                self.assertTrue(any(c["id"] == vr_id for c in pre_vr_multi_scan["candidates"]))
                (vr_dir / "second.apk").write_bytes(make_test_apk("org.different.game"))
                scan_vr_amb = server.imported_action({"action": "scan"})
                self.assertFalse(any(c["id"] == vr_id for c in scan_vr_amb["candidates"]))
                self.assertTrue(any(
                    s["status"] == "ambiguous" and "2 APK files" in s.get("reason", "")
                    for s in scan_vr_amb["skipped"]
                ))
                stale_vr = server.imported_action({"action": "import", "scan_token": pre_vr_multi_scan["scan_token"], "ids": [vr_id]})
                self.assertEqual(stale_vr["imported"], [])
                self.assertEqual(len(stale_vr["skipped"]), 1)

                # Corrupt single APK in ~/Applications/Android/org.external.vrgame fails closed at discovery too
                (vr_dir / "second.apk").unlink()
                (vr_dir / "app.apk").write_bytes(b"not-a-valid-apk")
                scan_vr_bad = server.imported_action({"action": "scan"})
                self.assertFalse(any(c.get("android_folder") == "org.external.vrgame" for c in scan_vr_bad["candidates"]))
                self.assertTrue(any(
                    s["status"] == "ambiguous" and "could not be verified" in s.get("reason", "")
                    for s in scan_vr_bad["skipped"]
                ))
                (vr_dir / "app.apk").write_bytes(orig_vr_apk)

                # 4. Path C (_scan_lepton_compat): same-package split APK succeeds; mixed-package APK fails closed
                (compat_pkg_dir / "split_config.arm64_v8a.apk").write_bytes(make_test_apk("org.adb.sideloaded"))
                adb_split = next(x for x in server.imported_action({"action": "refresh"})["items"] if x["id"] == adb_id)
                self.assertEqual(adb_split["status"], "reference_only")

                (compat_pkg_dir / "extra.apk").write_bytes(make_test_apk("org.other.pkg"))
                adb_mixed = next(x for x in server.imported_action({"action": "refresh"})["items"] if x["id"] == adb_id)
                self.assertEqual(adb_mixed["status"], "missing")
                (compat_pkg_dir / "extra.apk").unlink()
                (compat_pkg_dir / "split_config.arm64_v8a.apk").unlink()

                # Clean reference-only removal
                for iid in (qmp_id, adb_id):
                    server.imported_action({"action": "remove", "id": iid})
                self.assertEqual(server.imported_action({"action": "refresh"})["items"], [])
            finally:
                self.hs["acct1_vdf"].write_bytes(orig_vdf)
                for p in (qmp_dir / "app.apk", qmp_dir / "player.apk"):
                    if p.is_symlink() or p.exists():
                        p.unlink()
                (qmp_dir / "player.apk").write_bytes(orig_qmp_apk)
                if (vr_dir / "second.apk").exists() or (vr_dir / "second.apk").is_symlink():
                    (vr_dir / "second.apk").unlink()
                (vr_dir / "app.apk").write_bytes(orig_vr_apk)
                for fn in ("split_config.arm64_v8a.apk", "extra.apk"):
                    ep = compat_pkg_dir / fn
                    if ep.exists() or ep.is_symlink():
                        ep.unlink()
            self.assertEqual(snapshot_tree(home), initial_tree)

    def test_spaced_unquoted_flatpak_uses_probe_identity_for_import_revalidation_and_dispatch(self):
        """Regression: unquoted Flatpak paths with spaces retain Flatpak identity across probe, stale import, revalidation, and dispatch."""
        home = self.hs["home"]
        orig_vdf = self.hs["acct1_vdf"].read_bytes()
        spaced_dir = home / "Apps/My Tools"
        fp = spaced_dir / "flatpak"
        not_fp = spaced_dir / "not-flatpak"
        initial_tree = snapshot_tree(home)
        dispatches = []
        state = {"active": "111111", "cef_shortcuts": []}

        def fake_ssh(cmd, input=None, timeout=45):
            if cmd == "python3 -":
                script = input.replace('"/etc/machine-id"', repr(str(self.hs["etc"] / "machine-id")))
                cef_val = {
                    "running": True,
                    "active_account": state["active"],
                    "shortcuts": state["cef_shortcuts"],
                    "running_appids": [],
                }
                script = script.replace("cef = _cef_probe()", f"cef = {cef_val!r}")
                env = dict(os.environ, HOME=str(home), PATH=str(self.hs["bin"]) + os.pathsep + os.environ["PATH"])
                return subprocess.run(
                    [sys.executable, "-"], input=script, env=env, cwd=home,
                    capture_output=True, text=True, check=True, timeout=timeout,
                ).stdout
            if cmd.startswith("steam steam://rungameid/"):
                uri = cmd.split()[1]
                subprocess.run([str(self.hs["bin"] / "steam"), uri], check=True)
                dispatches.append(uri)
                return ""
            raise AssertionError(f"Unexpected SSH command: {cmd}")

        def read_vdf_rows():
            return json.loads(fake_ssh("python3 -", input=frame_existing._build_probe_script()))["vdf_shortcuts"]["111111"]

        # Helper-level controls: system flatpak, probe-resolved spaced path, and genuine non-Flatpak binaries
        self.assertEqual(
            frame_existing._extract_flatpak_id_from_shortcut("flatpak", "run org.mozilla.firefox", {"token": "flatpak", "resolved": "/usr/bin/flatpak"}),
            "org.mozilla.firefox",
        )
        self.assertEqual(
            frame_existing._extract_flatpak_id_from_shortcut(
                str(fp), "run org.mozilla.firefox", {"token": str(fp), "resolved": str(fp)},
            ),
            "org.mozilla.firefox",
        )
        self.assertIsNone(
            frame_existing._extract_flatpak_id_from_shortcut(
                "/home/u/Apps/tool /usr/bin/flatpak", "run org.mozilla.firefox",
                {"token": "/home/u/Apps/tool", "resolved": "/home/u/Apps/tool"},
            )
        )
        self.assertIsNone(
            frame_existing._extract_flatpak_id_from_shortcut(
                f"{fp}'", "run org.mozilla.firefox", {"token": f"{fp}'", "resolved": f"{fp}'"},
            )
        )

        with mock.patch.object(frame_android, "ssh", side_effect=fake_ssh), \
             mock.patch.object(server, "ensure_master"), \
             mock.patch.object(server, "_active_device_id", return_value="dev-a"):
            try:
                spaced_dir.mkdir(parents=True)
                fp.write_bytes((self.hs["bin"] / "flatpak").read_bytes())
                fp.chmod(0o755)
                not_fp.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                not_fp.chmod(0o755)

                base_rows = read_vdf_rows()
                ff_appid = next(r["appid"] for r in base_rows if r["name"] == "Firefox")
                fx = "org.mozilla.firefox"
                vlc = "org.videolan.VLC"

                def set_ff(cef_exe, vdf_exe, launch_opts, extra_rows=()):
                    vdf_rows = [
                        dict(r, exe=vdf_exe, launch_options=launch_opts) if r["appid"] == ff_appid else dict(r)
                        for r in base_rows
                    ] + [dict(x) for x in extra_rows]
                    cef_rows = [
                        dict(r, exe=cef_exe, launch_options=launch_opts) if r["appid"] == ff_appid else dict(r)
                        for r in base_rows
                    ] + [dict(x) for x in extra_rows]
                    self.hs["acct1_vdf"].write_bytes(build_shortcuts_vdf(vdf_rows))
                    state["cef_shortcuts"] = cef_rows

                # 1. Quoted spaced Flatpak + unquoted CEF / quoted VDF + both unquoted: valid controls dispatch cleanly
                set_ff(f'"{fp}"', f'"{fp}"', f"run {fx}")
                scan_q = server.imported_action({"action": "scan"})
                ff_cands = [c for c in scan_q["candidates"] if c["name"] == "Firefox"]
                self.assertEqual([(c["kind"], c["launcher"].get("appid"), c["launcher"].get("target")) for c in ff_cands], [("flatpak", ff_appid, "~/Apps/My Tools/flatpak")])
                ff_id = ff_cands[0]["id"]
                self.assertEqual(len(server.imported_action({"action": "import", "scan_token": scan_q["scan_token"], "ids": [ff_id]})["imported"]), 1)

                for cef_exe, vdf_exe in ((f'"{fp}"', f'"{fp}"'), (str(fp), f'"{fp}"'), (str(fp), str(fp))):
                    set_ff(cef_exe, vdf_exe, f"run {fx}")
                    frame_existing.clear_scans()
                    item = next(x for x in server.imported_action({"action": "refresh"})["items"] if x["id"] == ff_id)
                    self.assertEqual(item["status"], "ready")
                    self.assertTrue(item["launch_supported"])
                    dispatches.clear()
                    server.imported_action({"action": "launch", "id": ff_id})
                    self.assertEqual(len(dispatches), 1)

                # 2. Stale scan-to-import with unquoted CEF / quoted VDF after changing only launch_options Firefox -> VLC
                server.imported_action({"action": "remove", "id": ff_id})
                set_ff(str(fp), f'"{fp}"', f"run {fx}")
                scan_mixed = server.imported_action({"action": "scan"})
                self.assertEqual(
                    [(c["kind"], c["launcher"].get("appid")) for c in scan_mixed["candidates"] if c["name"] == "Firefox"],
                    [("flatpak", ff_appid)],
                )
                set_ff(str(fp), f'"{fp}"', f"run {vlc}")
                stale_imp = server.imported_action({"action": "import", "scan_token": scan_mixed["scan_token"], "ids": [ff_id]})
                self.assertEqual(stale_imp["imported"], [])
                self.assertEqual(len(stale_imp["skipped"]), 1)

                # 3. Saved Firefox reference revalidation: wrong package (VLC) blocks with 409 and 0 RPCs
                set_ff(str(fp), f'"{fp}"', f"run {fx}")
                scan_fx = server.imported_action({"action": "scan"})
                imp_fx = server.imported_action({"action": "import", "scan_token": scan_fx["scan_token"], "ids": [ff_id]})
                self.assertEqual([(x["kind"], x["name"]) for x in imp_fx["imported"]], [("flatpak", "Firefox")])
                set_ff(str(fp), f'"{fp}"', f"run {vlc}")
                frame_existing.clear_scans()
                reval_vlc = next(x for x in server.imported_action({"action": "refresh"})["items"] if x["id"] == ff_id)
                self.assertEqual(reval_vlc["status"], "stale")
                self.assertFalse(reval_vlc["launch_supported"])
                self.assertIn(vlc, reval_vlc["status_detail"])
                dispatches.clear()
                with self.assertRaises(server.Failure) as ctx_vlc:
                    server.imported_action({"action": "launch", "id": ff_id})
                self.assertEqual(ctx_vlc.exception.status, 409)
                self.assertEqual(dispatches, [])

                # 4. Missing/uninstalled, ambiguous, and unverified executables fail closed with 0 RPCs
                set_ff(str(fp), f'"{fp}"', "run org.example.NotInstalled")
                frame_existing.clear_scans()
                reval_missing = next(x for x in server.imported_action({"action": "refresh"})["items"] if x["id"] == ff_id)
                self.assertEqual(reval_missing["status"], "stale")
                self.assertFalse(reval_missing["launch_supported"])
                dispatches.clear()
                with self.assertRaises(server.Failure) as ctx_miss:
                    server.imported_action({"action": "launch", "id": ff_id})
                self.assertEqual(ctx_miss.exception.status, 409)
                self.assertEqual(dispatches, [])
                miss_scan = server.imported_action({"action": "scan"})
                self.assertFalse(any(c["launcher"].get("appid") == ff_appid for c in miss_scan["candidates"]))
                self.assertTrue(any(s["category"] == "flatpak" and s["status"] == "stale" for s in miss_scan["skipped"]))

                dup_sys_fp = {"appid": 3200000199, "name": "Firefox System", "exe": f'"{self.hs["bin"] / "flatpak"}"', "launch_options": f"run {fx}"}
                set_ff(str(fp), f'"{fp}"', f"run {fx}", extra_rows=(dup_sys_fp,))
                frame_existing.clear_scans()
                reval_ambig = next(x for x in server.imported_action({"action": "refresh"})["items"] if x["id"] == ff_id)
                self.assertEqual(reval_ambig["status"], "ambiguous")
                self.assertFalse(reval_ambig["launch_supported"])
                dispatches.clear()
                with self.assertRaises(server.Failure) as ctx_ambig:
                    server.imported_action({"action": "launch", "id": ff_id})
                self.assertEqual(ctx_ambig.exception.status, 409)
                self.assertEqual(dispatches, [])

                # 5. Genuine non-Flatpak shortcut with spaces & "run org.mozilla.firefox" stays a generic shortcut
                non_fp_row = {"appid": 3200000198, "name": "Spaced NonFlatpak", "exe": str(not_fp), "launch_options": f"run {fx}"}
                set_ff(str(fp), f'"{fp}"', f"run {fx}", extra_rows=(non_fp_row,))
                scan_nonfp = server.imported_action({"action": "scan"})
                nonfp_cand = next(c for c in scan_nonfp["candidates"] if c["name"] == "Spaced NonFlatpak")
                self.assertEqual(nonfp_cand["kind"], "shortcut")
                self.assertIsNone(nonfp_cand["flatpak_id"])

                # 6. Deleted Flatpak binary (unverified executable) fails closed with 0 RPCs
                fp.unlink()
                set_ff(str(fp), f'"{fp}"', f"run {fx}")
                frame_existing.clear_scans()
                reval_del = next(x for x in server.imported_action({"action": "refresh"})["items"] if x["id"] == ff_id)
                self.assertEqual(reval_del["status"], "stale")
                self.assertFalse(reval_del["launch_supported"])
                dispatches.clear()
                with self.assertRaises(server.Failure) as ctx_del:
                    server.imported_action({"action": "launch", "id": ff_id})
                self.assertEqual(ctx_del.exception.status, 409)
                self.assertEqual(dispatches, [])

                server.imported_action({"action": "remove", "id": ff_id})
            finally:
                self.hs["acct1_vdf"].write_bytes(orig_vdf)
                if spaced_dir.exists():
                    shutil.rmtree(spaced_dir)
            self.assertEqual(snapshot_tree(home), initial_tree)

    def test_stale_shortcut_recovery_requires_remove_then_reimport_or_restore_refresh(self):
        """Regression: intentional shortcut target change blocks rescan reimport until Remove reference…, while restoring target + Refresh status also recovers."""
        home = self.hs["home"]
        orig_vdf = self.hs["acct1_vdf"].read_bytes()
        alt_heroic = home / "Apps/Heroic/heroic-v2.AppImage"
        vr_dir = home / "Applications/Android/org.external.vrgame"
        alt_vr_launch = vr_dir / "launch-v2.sh"
        non_lepton = vr_dir / "non-lepton.bin"
        initial_tree = snapshot_tree(home)
        dispatches = []
        state = {"active": "111111", "cef_shortcuts": []}

        def fake_ssh(cmd, input=None, timeout=45):
            if cmd == "python3 -":
                script = input.replace('"/etc/machine-id"', repr(str(self.hs["etc"] / "machine-id")))
                cef_val = {
                    "running": True,
                    "active_account": state["active"],
                    "shortcuts": state["cef_shortcuts"],
                    "running_appids": [],
                }
                script = script.replace("cef = _cef_probe()", f"cef = {cef_val!r}")
                env = dict(os.environ, HOME=str(home), PATH=str(self.hs["bin"]) + os.pathsep + os.environ["PATH"])
                return subprocess.run(
                    [sys.executable, "-"], input=script, env=env, cwd=home,
                    capture_output=True, text=True, check=True, timeout=timeout,
                ).stdout
            if cmd.startswith("steam steam://rungameid/"):
                uri = cmd.split()[1]
                subprocess.run([str(self.hs["bin"] / "steam"), uri], check=True)
                dispatches.append(uri)
                return ""
            raise AssertionError(f"Unexpected SSH command: {cmd}")

        def read_vdf_rows():
            return json.loads(fake_ssh("python3 -", input=frame_existing._build_probe_script()))["vdf_shortcuts"]["111111"]

        def write_rows(rows):
            self.hs["acct1_vdf"].write_bytes(build_shortcuts_vdf(rows))
            state["cef_shortcuts"] = [dict(r) for r in rows]

        state["cef_shortcuts"] = read_vdf_rows()

        with mock.patch.object(frame_android, "ssh", side_effect=fake_ssh), \
             mock.patch.object(server, "ensure_master"), \
             mock.patch.object(server, "_active_device_id", return_value="dev-a"):
            try:
                # 1. Import Heroic Games and External VR Game
                scan1 = server.imported_action({"action": "scan"})
                heroic = next(c for c in scan1["candidates"] if c["name"] == "Heroic Games")
                vr = next(c for c in scan1["candidates"] if c["name"] == "External VR Game")
                imp1 = server.imported_action({
                    "action": "import",
                    "scan_token": scan1["scan_token"],
                    "ids": [heroic["id"], vr["id"]],
                })
                self.assertEqual(len(imp1["imported"]), 2)

                # 2. Intentional launcher change on Frame (same account & shortcut appid)
                alt_heroic.write_bytes(b"\x7fELF" + b"\x01" * 60)
                alt_heroic.chmod(0o755)
                alt_vr_launch.write_text("#!/bin/bash\nexec lepton waitforexitandrun -- app.apk\n", encoding="utf-8")
                alt_vr_launch.chmod(0o755)
                changed_rows = [dict(r) for r in read_vdf_rows()]
                for r in changed_rows:
                    if r["appid"] == heroic["launcher"]["appid"]:
                        r["exe"] = f'"{alt_heroic}"'
                    elif r["appid"] == vr["launcher"]["appid"]:
                        r["exe"] = f'"{alt_vr_launch}"'
                write_rows(changed_rows)

                # Refresh marks both stale with actionable recovery guidance (not "refresh or re-import")
                ref_stale = server.imported_action({"action": "refresh"})["items"]
                for cid in (heroic["id"], vr["id"]):
                    item = next(x for x in ref_stale if x["id"] == cid)
                    self.assertEqual(item["status"], "stale")
                    self.assertEqual(item["status_label"], "Shortcut changed")
                    self.assertFalse(item["launch_supported"])
                    self.assertNotIn("refresh or re-import", item["status_detail"].lower())
                    self.assertIn("Refresh status", item["status_detail"])
                    self.assertIn("Remove reference…", item["status_detail"])
                    self.assertIn("Import existing…", item["status_detail"])

                # Launch fails closed with 409 and the same guidance
                dispatches.clear()
                with self.assertRaises(server.Failure) as ctx_launch:
                    server.imported_action({"action": "launch", "id": heroic["id"]})
                self.assertEqual(ctx_launch.exception.status, 409)
                self.assertIn("Remove reference…", str(ctx_launch.exception))
                self.assertEqual(dispatches, [])

                # 3. Attempting rescan/re-import while stale reference exists stays blocked by _already_imported_match
                scan_blocked = server.imported_action({"action": "scan"})
                self.assertFalse(any(c["id"] == heroic["id"] for c in scan_blocked["candidates"]))
                self.assertTrue(any(
                    s.get("id") == heroic["id"] and s["status"] == "already_imported"
                    for s in scan_blocked["skipped"]
                ))
                reimp_blocked = server.imported_action({
                    "action": "import",
                    "scan_token": scan1["scan_token"],
                    "ids": [heroic["id"]],
                })
                self.assertEqual(reimp_blocked["imported"], [])
                self.assertEqual(reimp_blocked["skipped"][0]["reason"], "Already imported.")

                # 4. Path A: restoring original target + Refresh status recovers without removing the reference
                self.hs["acct1_vdf"].write_bytes(orig_vdf)
                state["cef_shortcuts"] = read_vdf_rows()
                ref_restored = next(
                    x for x in server.imported_action({"action": "refresh"})["items"]
                    if x["id"] == heroic["id"]
                )
                self.assertEqual(ref_restored["status"], "ready")
                self.assertTrue(ref_restored["launch_supported"])
                server.imported_action({"action": "launch", "id": heroic["id"]})
                self.assertEqual(len(dispatches), 1)
                dispatches.clear()

                # 5. Path B: intentional target change -> deliberate Remove reference… -> fresh Import existing… -> Open
                write_rows(changed_rows)
                snap_with_new_target = snapshot_tree(home)
                ref_stale2 = next(
                    x for x in server.imported_action({"action": "refresh"})["items"]
                    if x["id"] == heroic["id"]
                )
                self.assertEqual(ref_stale2["status"], "stale")

                rem = server.imported_action({"action": "remove", "id": heroic["id"]})
                self.assertIn("remain on the Frame", rem["message"])

                scan_fresh = server.imported_action({"action": "scan"})
                heroic_v2 = next(c for c in scan_fresh["candidates"] if c["name"] == "Heroic Games")
                self.assertEqual(heroic_v2["launcher"]["target"], "~/Apps/Heroic/heroic-v2.AppImage")
                imp_v2 = server.imported_action({
                    "action": "import",
                    "scan_token": scan_fresh["scan_token"],
                    "ids": [heroic_v2["id"]],
                })
                self.assertEqual(len(imp_v2["imported"]), 1)
                item_v2 = next(x for x in imp_v2["items"] if x["id"] == heroic_v2["id"])
                self.assertEqual(item_v2["status"], "ready")
                self.assertTrue(item_v2["launch_supported"])
                self.assertEqual(item_v2["launcher"]["target"], "~/Apps/Heroic/heroic-v2.AppImage")
                server.imported_action({"action": "launch", "id": item_v2["id"]})
                self.assertEqual(len(dispatches), 1)

                # Original app files and saves stay untouched across Remove reference… + fresh Import existing… + Open
                self.assertEqual(snapshot_tree(home), snap_with_new_target)
                self.assertEqual((home / "Apps/Heroic/saves.txt").read_text(encoding="utf-8"), "my-heroic-saves\n")

                # 6. Legacy unverified-target copy also guides Remove reference… + Import existing…
                non_lepton.write_bytes(self.hs["heroic"].read_bytes())
                non_lepton.chmod(0o755)
                store = frame_existing._load_store()
                bucket = next(iter(store["targets"].values()))
                for saved_item in bucket["items"]:
                    if saved_item["id"] == vr["id"]:
                        saved_item["launcher"].pop("target", None)
                        saved_item["location"] = "~/Applications/Android/org.external.vrgame"
                frame_existing._save_store(store)
                elf_rows = [dict(r) for r in read_vdf_rows()]
                next(r for r in elf_rows if r["appid"] == vr["launcher"]["appid"])["exe"] = f'"{non_lepton}"'
                write_rows(elf_rows)
                vr_unverified = next(
                    x for x in server.imported_action({"action": "refresh"})["items"]
                    if x["id"] == vr["id"]
                )
                self.assertEqual(vr_unverified["status"], "stale")
                self.assertNotIn("refresh or re-import", vr_unverified["status_detail"].lower())
                self.assertIn("Refresh status", vr_unverified["status_detail"])
                self.assertIn("Remove reference…", vr_unverified["status_detail"])
                self.assertIn("Import existing…", vr_unverified["status_detail"])

                # Clean up references
                for iid in (heroic_v2["id"], vr["id"]):
                    server.imported_action({"action": "remove", "id": iid})
            finally:
                self.hs["acct1_vdf"].write_bytes(orig_vdf)
                for extra in (alt_heroic, alt_vr_launch, non_lepton):
                    if extra.exists() or extra.is_symlink():
                        extra.unlink()
            self.assertEqual(snapshot_tree(home), initial_tree)


class CrossPlatformAccountTargetAndPackagingTests(unittest.TestCase):
    """Cross-platform safety, account/target isolation, and multi-platform packaging checks."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="fc-existing-unit-")
        self.addCleanup(self.tmp.cleanup)
        self.data_dir = Path(self.tmp.name) / "data"
        self.data_dir.mkdir()
        self.old_data_env = os.environ.get("FRAME_CONTROL_DATA_DIR")
        os.environ["FRAME_CONTROL_DATA_DIR"] = str(self.data_dir)
        self.addCleanup(self._restore_env)
        frame_existing.clear_scans()

    def _restore_env(self):
        frame_existing.clear_scans()
        if self.old_data_env is None:
            os.environ.pop("FRAME_CONTROL_DATA_DIR", None)
        else:
            os.environ["FRAME_CONTROL_DATA_DIR"] = self.old_data_env

    def test_remote_probe_compiles_cleanly_on_current_python(self):
        compile(frame_existing.REMOTE_PROBE_BODY, "frame_existing_remote_probe.py", "exec")
        compile(frame_existing.REMOTE_HEADSET_ID_SCRIPT, "frame_existing_headset_id.py", "exec")

    def test_packaging_includes_frame_existing_across_all_platforms(self):
        # Desktop extraResources filter (app/package.json)
        pkg = json.loads((ROOT / "app" / "package.json").read_text(encoding="utf-8"))
        ui_entry = next(r for r in pkg["build"]["extraResources"] if r.get("from") == "../ui")
        self.assertIn("*.py", ui_entry["filter"])

        # Desktop afterPack / installer check (app/build/check-resources.js)
        checker_text = (ROOT / "app" / "build" / "check-resources.js").read_text(encoding="utf-8")
        self.assertIn('"ui/frame_existing.py"', checker_text)
        if shutil.which("node"):
            r = subprocess.run(
                ["node", "-e", "const cr = require('./app/build/check-resources'); console.log(JSON.stringify(cr.REQUIRED));"],
                cwd=str(ROOT), capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("ui/frame_existing.py", json.loads(r.stdout))

        # iOS companion bundle (ios/scripts/make_frame_bundle.py)
        spec = importlib.util.spec_from_file_location(
            "make_frame_bundle", ROOT / "ios" / "scripts" / "make_frame_bundle.py"
        )
        make_frame_bundle = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(make_frame_bundle)
        ios_bundled = {p.relative_to(ROOT).as_posix() for p in make_frame_bundle.files()}
        self.assertIn("ui/frame_existing.py", ios_bundled)

        # Headset panel bundle (ui/frame_headset.py)
        with tarfile.open(fileobj=io.BytesIO(frame_headset.bundle()), mode="r:gz") as archive:
            self.assertIn("ui/frame_existing.py", set(archive.getnames()))

        # Android companion bundle (android/app/build.gradle)
        gradle = (ROOT / "android" / "app" / "build.gradle").read_text(encoding="utf-8")
        self.assertIn("ui/**", gradle)

    def test_cef_running_without_active_account_never_imports_or_launches_shortcuts(self):
        probe = {
            "headset_id": "1111222233334444",
            "steam_accounts": ["111111", "222222"],
            "cef": {
                "running": True,
                "active_account": None,
                "running_appids": [3200000103],
                "shortcuts": [
                    {"appid": 3200000103, "name": "Unattributed CEF App", "exe": '"/home/deck/app.sh"', "start_dir": '"/home/deck"'},
                ],
            },
            "vdf_shortcuts": {
                "111111": [{"appid": 3200000103, "name": "Account One App", "exe": '"/home/deck/app.sh"', "start_dir": '"/home/deck"'}],
                "222222": [{"appid": 3200000203, "name": "Account Two App", "exe": '"/home/deck/app2.sh"', "start_dir": '"/home/deck"'}],
            },
            "shortcut_checks": {
                '"/home/deck/app.sh"\x00/home/deck': {"exists": True, "resolved": "/home/deck/app.sh", "escapes_home": False},
                '"/home/deck/app2.sh"\x00/home/deck': {"exists": True, "resolved": "/home/deck/app2.sh", "escapes_home": False},
            },
        }
        report = frame_existing.analyze_probe(probe, device_id="dev-a")
        self.assertEqual(report["steam_account_state"], "ambiguous")
        self.assertEqual(report["candidates"], [])
        self.assertTrue(any("did not report the active account" in w for w in report["warnings"]))
        self.assertTrue(all(s["status"] == "ambiguous" for s in report["skipped"]))

        saved = [{
            "id": frame_existing._import_id("shortcut", "111111:3200000103"),
            "kind": "shortcut",
            "category": "shortcut",
            "name": "Account One App",
            "source_label": "Steam non-Steam shortcut",
            "launcher": {"method": "steam_shortcut", "appid": 3200000103, "game_id": frame_existing._shortcut_game_id(3200000103), "steam_account": "111111"},
            "steam_account": "111111",
        }]
        reconciled = frame_existing.reconcile_items(saved, probe)
        self.assertEqual(reconciled[0]["status"], "account_unconfirmed")
        self.assertFalse(reconciled[0]["launch_supported"])
        self.assertFalse(reconciled[0]["running"])

    def test_reconcile_blocks_unconfirmed_account_missing_check_and_wrong_devkit_account(self):
        # 1. Shortcut with expected_acct when active_account is None (account_state == "none") -> blocked
        probe_no_acct = {
            "headset_id": "1111222233334444",
            "steam_accounts": [],
            "cef": {
                "running": True,
                "active_account": None,
                "running_appids": [],
                "shortcuts": [
                    {"appid": 3200000103, "name": "Heroic", "exe": '"/home/deck/heroic"', "start_dir": '"/home/deck"'},
                ],
            },
            "shortcut_checks": {
                '"/home/deck/heroic"\x00/home/deck': {"exists": True, "resolved": "/home/deck/heroic", "escapes_home": False},
            },
        }
        saved_sc = [{
            "id": frame_existing._import_id("shortcut", "111111:3200000103"),
            "kind": "shortcut",
            "category": "shortcut",
            "name": "Heroic",
            "source_label": "Steam non-Steam shortcut",
            "launcher": {"method": "steam_shortcut", "appid": 3200000103, "game_id": frame_existing._shortcut_game_id(3200000103), "steam_account": "111111"},
            "steam_account": "111111",
        }]
        rec_no_acct = frame_existing.reconcile_items(saved_sc, probe_no_acct)
        self.assertEqual(rec_no_acct[0]["status"], "account_unconfirmed")
        self.assertFalse(rec_no_acct[0]["launch_supported"])

        # 2. Missing shortcut_checks entry must fail closed (stale), NEVER ready
        probe_missing_check = {
            "headset_id": "1111222233334444",
            "steam_accounts": ["111111"],
            "cef": {"running": True, "active_account": "111111", "running_appids": [], "shortcuts": []},
            "vdf_shortcuts": {
                "111111": [{"appid": 3200000103, "name": "Heroic", "exe": '"/home/deck/heroic"', "start_dir": '"/home/deck"'}],
            },
            "shortcut_checks": {},
        }
        rec_missing = frame_existing.reconcile_items(saved_sc, probe_missing_check)
        self.assertEqual(rec_missing[0]["status"], "stale")
        self.assertFalse(rec_missing[0]["launch_supported"])

        # 3. Devkit game bound to account 111111 cannot open when account 222222 is active
        probe_wrong_devkit = {
            "headset_id": "1111222233334444",
            "steam_accounts": ["111111", "222222"],
            "cef": {"running": True, "active_account": "222222", "running_appids": [3200000105], "shortcuts": []},
            "devkit": [{"id": "ValveClientBuild", "valid_id": True, "reserved": False, "is_symlink": False, "escapes_home": False, "registered": True, "frame_control": False}],
        }
        saved_devkit = [{
            "id": frame_existing._import_id("devkit", "ValveClientBuild"),
            "kind": "devkit",
            "category": "devkit",
            "name": "Valve Client Build",
            "source_label": "External Devkit game",
            "devkit_id": "ValveClientBuild",
            "launcher": {"method": "devkit", "devkit_id": "ValveClientBuild", "appid": 3200000105, "steam_account": "111111"},
            "steam_account": "111111",
        }]
        rec_devkit = frame_existing.reconcile_items(saved_devkit, probe_wrong_devkit)
        self.assertEqual(rec_devkit[0]["status"], "wrong_account")
        self.assertFalse(rec_devkit[0]["launch_supported"])
        self.assertFalse(rec_devkit[0]["running"])

        # 4. Unregistered Devkit folder is imported as reference-only (launch_supported=False)
        probe_unreg_devkit = {
            "headset_id": "1111222233334444",
            "steam_accounts": ["111111"],
            "cef": {"running": False},
            "devkit": [{"id": "LooseFolder", "valid_id": True, "reserved": False, "is_symlink": False, "escapes_home": False, "registered": False, "frame_control": False, "display_path": "~/devkit-game/LooseFolder"}],
        }
        report_unreg = frame_existing.analyze_probe(probe_unreg_devkit, device_id="dev-a")
        loose = next(c for c in report_unreg["candidates"] if c["devkit_id"] == "LooseFolder")
        self.assertFalse(loose["launch_supported"])
        self.assertEqual(loose["launcher"]["method"], "none")
        rec_loose = frame_existing.reconcile_items([loose], probe_unreg_devkit)
        self.assertEqual(rec_loose[0]["status"], "reference_only")

    def test_devkit_unverified_shortcut_check_and_mismatched_argv_fail_closed(self):
        saved_devkit = [{
            "id": frame_existing._import_id("devkit", "ValveClientBuild"),
            "kind": "devkit",
            "category": "devkit",
            "name": "Valve Client Build",
            "source_label": "External Devkit game",
            "devkit_id": "ValveClientBuild",
            "launcher": {
                "method": "devkit",
                "devkit_id": "ValveClientBuild",
                "appid": 3200000105,
                "game_id": frame_existing._shortcut_game_id(3200000105),
                "steam_account": "111111",
            },
            "steam_account": "111111",
        }]
        base_sc = [{
            "appid": 3200000105,
            "name": "Valve Client Build",
            "exe": '"/home/deck/devkit-game/ValveClientBuild/game.exe"',
            "start_dir": '"/home/deck/devkit-game/ValveClientBuild"',
            "devkit_gameid": "ValveClientBuild",
        }]
        base_devkit = {
            "id": "ValveClientBuild",
            "path": "/home/deck/devkit-game/ValveClientBuild",
            "display_path": "~/devkit-game/ValveClientBuild",
            "valid_id": True,
            "reserved": False,
            "is_symlink": False,
            "escapes_home": False,
            "registered": True,
            "frame_control": False,
            "target": "game.exe",
            "target_exists": True,
            "target_escapes_home": False,
        }

        # 1. Missing shortcut_checks entry for shortcut-linked Devkit fails closed as stale
        probe_missing_sc_check = {
            "headset_id": "1111222233334444",
            "steam_accounts": ["111111"],
            "cef": {"running": True, "active_account": "111111", "running_appids": [], "shortcuts": []},
            "vdf_shortcuts": {"111111": base_sc},
            "devkit": [base_devkit],
            "shortcut_checks": {},
        }
        rep1 = frame_existing.analyze_probe(probe_missing_sc_check, device_id="dev-a")
        self.assertFalse(any(c.get("devkit_id") == "ValveClientBuild" for c in rep1["candidates"]))
        self.assertTrue(any(s["status"] == "stale" and s["category"] == "devkit" for s in rep1["skipped"]))
        rec1 = frame_existing.reconcile_items(saved_devkit, probe_missing_sc_check)[0]
        self.assertEqual(rec1["status"], "stale")
        self.assertFalse(rec1["launch_supported"])

        # 2. Shortcut check exists=True, but Devkit argv target is missing -> fails closed as stale
        probe_missing_argv_target = {
            **probe_missing_sc_check,
            "devkit": [{**base_devkit, "target": "missing.exe", "target_exists": False}],
            "shortcut_checks": {
                '"/home/deck/devkit-game/ValveClientBuild/game.exe"\x00/home/deck/devkit-game/ValveClientBuild': {
                    "exists": True,
                    "resolved": "/home/deck/devkit-game/ValveClientBuild/game.exe",
                    "escapes_home": False,
                },
            },
        }
        rep2 = frame_existing.analyze_probe(probe_missing_argv_target, device_id="dev-a")
        self.assertFalse(any(c.get("devkit_id") == "ValveClientBuild" for c in rep2["candidates"]))
        self.assertTrue(any(s["status"] == "stale" and s["category"] == "devkit" for s in rep2["skipped"]))
        rec2 = frame_existing.reconcile_items(saved_devkit, probe_missing_argv_target)[0]
        self.assertEqual(rec2["status"], "stale")
        self.assertFalse(rec2["launch_supported"])

        # 3. Registered-only Devkit without verified target_exists -> fails closed as stale
        probe_unverified_reg = {
            "headset_id": "1111222233334444",
            "steam_accounts": ["111111"],
            "cef": {"running": True, "active_account": "111111", "running_appids": [], "shortcuts": []},
            "vdf_shortcuts": {"111111": []},
            "devkit": [{k: v for k, v in base_devkit.items() if k != "target_exists"}],
            "shortcut_checks": {},
        }
        rep3 = frame_existing.analyze_probe(probe_unverified_reg, device_id="dev-a")
        self.assertFalse(any(c.get("devkit_id") == "ValveClientBuild" for c in rep3["candidates"]))
        self.assertTrue(any(s["status"] == "stale" and s["category"] == "devkit" for s in rep3["skipped"]))
        rec3 = frame_existing.reconcile_items(saved_devkit, probe_unverified_reg)[0]
        self.assertEqual(rec3["status"], "stale")
        self.assertFalse(rec3["launch_supported"])

    def test_uninstalled_flatpak_shortcut_is_skipped_as_stale_and_device_mismatch_rejected(self):
        probe = {
            "headset_id": "1111222233334444",
            "steam_accounts": ["111111"],
            "cef": {"running": True, "active_account": "111111", "running_appids": [], "shortcuts": []},
            "vdf_shortcuts": {
                "111111": [
                    {"appid": 3200000188, "name": "Removed Flatpak", "exe": '"/usr/bin/flatpak"', "start_dir": '"/usr/bin"', "launch_options": "run org.example.RemovedApp"},
                    {"appid": 3200000189, "name": "Keep Me", "exe": '"/home/deck/keep.sh"', "start_dir": '"/home/deck"'},
                ],
            },
            "flatpaks": [],
            "shortcut_checks": {
                '"/usr/bin/flatpak"\x00/usr/bin': {"exists": True, "resolved": "/usr/bin/flatpak", "escapes_home": False},
                '"/home/deck/keep.sh"\x00/home/deck': {"exists": True, "resolved": "/home/deck/keep.sh", "escapes_home": False},
            },
        }
        with mock.patch.object(frame_existing, "probe_frame", return_value=probe):
            scan_res = frame_existing.scan(device_id="dev-a")
            self.assertFalse(any(c["name"] == "Removed Flatpak" for c in scan_res["candidates"]))
            self.assertTrue(any(
                s["name"] == "Removed Flatpak" and s["status"] == "stale"
                for s in scan_res["skipped"]
            ))
            keep_id = next(c["id"] for c in scan_res["candidates"] if c["name"] == "Keep Me")
            # Switching between named device and None must reject the scan token
            with self.assertRaises(frame_existing.ConflictError):
                frame_existing.import_selected(scan_res["scan_token"], [keep_id], device_id=None)

    def test_launcher_target_normalization_and_same_probe_target_fail_closed(self):
        # Canonical literal filesystem paths normalize dot segments without stripping quotes/spaces or truncating >260 chars
        norm = frame_existing._normalize_launcher({
            "method": "steam_shortcut",
            "appid": 3200000102,
            "steam_account": "111111",
            "target": "~/Applications/Android/org.external.vrgame/./launch.sh",
        })
        self.assertEqual(norm["target"], "~/Applications/Android/org.external.vrgame/launch.sh")

        long_a = f"~/Applications/Android/org.external.vrgame/{'a' * 105}/{'b' * 105}/launch-one.sh"
        long_b = f"~/Applications/Android/org.external.vrgame/{'a' * 105}/{'b' * 105}/launch-two.sh"
        self.assertEqual(len(long_a), 268)
        self.assertEqual(long_a[:260], long_b[:260])
        self.assertEqual(
            frame_existing._normalize_launcher({"method": "steam_shortcut", "appid": 3200000102, "target": long_a})["target"],
            long_a,
        )
        for literal in ("~/Apps/Heroic/heroic.AppImage'", '~/Apps/Heroic/heroic.AppImage"', "~/Apps/Heroic/heroic.AppImage "):
            self.assertEqual(
                frame_existing._normalize_launcher({"method": "steam_shortcut", "appid": 3200000102, "target": literal})["target"],
                literal,
            )

        # Rejected targets fail closed to method="none" (never downgraded into a weaker target-less legacy launcher)
        for bad_target in (
            "/home/deck/bad\npath",
            '"~/Applications/Android/org.external.vrgame/./launch.sh"',
            "/" + "a" * (frame_existing.MAX_TARGET_LEN + 1),
            "",
            "relative/path.sh",
            "~/Apps/dir/",
        ):
            bad_sc = frame_existing._normalize_launcher({"method": "steam_shortcut", "appid": 3200000102, "target": bad_target})
            self.assertEqual(bad_sc, {"method": "none"})
            bad_dk = frame_existing._normalize_launcher({"method": "devkit", "devkit_id": "ValveClientBuild", "target": bad_target})
            self.assertEqual(bad_dk, {"method": "none"})

        # Genuine legacy records without a target key remain representable
        legacy = frame_existing._normalize_launcher({"method": "steam_shortcut", "appid": 3200000102, "steam_account": "111111"})
        self.assertEqual(legacy["method"], "steam_shortcut")
        self.assertNotIn("target", legacy)

        # _same_probe_target compares full verified resolved targets losslessly and never falls back to display_resolved
        self.assertFalse(frame_existing._same_probe_target("~/Apps/a.sh", {}))
        self.assertFalse(frame_existing._same_probe_target("~/Apps/a.sh", {"display_resolved": "~/Apps/a.sh"}, home="/home/deck"))
        self.assertFalse(frame_existing._same_probe_target("~/Apps/a.sh", {"resolved": "/home/deck/Apps/a.sh"}))
        self.assertTrue(frame_existing._same_probe_target(
            "~/Apps/a.sh", {"resolved": "/home/deck/Apps/a.sh"}, home="/home/deck",
        ))
        self.assertTrue(frame_existing._same_probe_target(
            "~/Apps/a.sh", {"resolved": "/var/home/deck/Apps/a.sh"}, home="/home/deck", home_aliases=("/home/deck", "/var/home/deck"),
        ))
        self.assertFalse(frame_existing._same_probe_target(
            "~/Apps/a.sh", {"resolved": "/home/deck/Apps/b.sh"}, home="/home/deck",
        ))
        self.assertFalse(frame_existing._same_probe_target(
            "~/Apps/heroic.AppImage", {"resolved": "/home/deck/Apps/heroic.AppImage'"}, home="/home/deck",
        ))
        self.assertFalse(frame_existing._same_probe_target(
            "~/Apps/heroic.AppImage", {"resolved": "/home/deck/Apps/heroic.AppImage "}, home="/home/deck",
        ))
        self.assertTrue(frame_existing._same_probe_target(
            long_a, {"resolved": "/home/deck/" + long_a[2:]}, home="/home/deck",
        ))
        self.assertFalse(frame_existing._same_probe_target(
            long_a, {"resolved": "/home/deck/" + long_b[2:]}, home="/home/deck",
        ))


class ServerImportedEndpointGuardTests(unittest.TestCase):
    """Input validation and route-switch guards on /api/imported."""

    def test_validation_rejects_bad_inputs_before_ssh(self):
        with mock.patch.object(server, "ensure_master") as mock_master:
            for bad in (
                {"action": "bogus"},
                {"action": "import"},
                {"action": "import", "scan_token": "tok", "ids": []},
                {"action": "import", "scan_token": "tok", "ids": ["../bad"]},
                {"action": "launch", "id": "not-valid"},
                {"action": "remove", "id": "imp_short"},
            ):
                with self.subTest(body=bad):
                    with self.assertRaises(server.Failure) as ctx:
                        server.imported_action(bad)
                    self.assertEqual(ctx.exception.status, 400)
            mock_master.assert_not_called()


# ---- Minimal stdlib Chrome DevTools Protocol driver for real UI E2E ---------

SLOW = 60  # seconds to wait for something that has to come: a busy computer may need many times the usual second


class _CdpPage:
    def __init__(self, ws_url, timeout=20):
        host_port, path = ws_url[len("ws://"):].split("/", 1)
        host, port = host_port.split(":", 1)
        self.timeout = timeout
        self.sock = None
        self.rest = b""
        self.seq = 0
        deadline = time.monotonic() + timeout
        try:
            try:
                self.sock = socket.create_connection(
                    (host, int(port)),
                    timeout=self._remaining(deadline, "handshake"),
                )
            except (socket.timeout, TimeoutError) as exc:
                raise TimeoutError("CDP handshake timed out") from exc
            key = base64.b64encode(os.urandom(16)).decode("ascii")
            self._sendall((
                f"GET /{path} HTTP/1.1\r\nHost: {host_port}\r\nUpgrade: websocket\r\n"
                f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
            ).encode("ascii"), deadline, "handshake")
            buf = b""
            while b"\r\n\r\n" not in buf:
                if len(buf) > 65536:
                    raise RuntimeError("CDP handshake response too large")
                self.sock.settimeout(self._remaining(deadline, "handshake"))
                try:
                    chunk = self.sock.recv(4096)
                except (socket.timeout, TimeoutError) as exc:
                    raise TimeoutError("CDP handshake timed out") from exc
                if not chunk:
                    raise EOFError("CDP closed during handshake")
                buf += chunk
            head, self.rest = buf.split(b"\r\n\r\n", 1)
            status_line = head.split(b"\r\n", 1)[0]
            status = status_line.split(None, 2)
            if len(status) < 2 or status[1] != b"101":
                raise RuntimeError(f"CDP handshake failed: {status_line.decode('latin1', 'replace')}")
        except BaseException:
            self.close()
            raise

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()

    def close(self):
        sock = getattr(self, "sock", None)
        self.sock = None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass

    def _remaining(self, deadline, context):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(f"CDP {context} timed out")
        return remaining

    def _sendall(self, data, deadline, context):
        view = memoryview(data)
        sent = 0
        while sent < len(view):
            self.sock.settimeout(self._remaining(deadline, context))
            try:
                n = self.sock.send(view[sent:])
            except (socket.timeout, TimeoutError) as exc:
                raise TimeoutError(f"CDP {context} timed out") from exc
            if n == 0:
                raise EOFError(f"CDP closed during {context}")
            sent += n

    def _read(self, n, deadline=None, context="read"):
        if deadline is None:
            deadline = time.monotonic() + self.timeout
        self._remaining(deadline, context)
        while len(self.rest) < n:
            self.sock.settimeout(self._remaining(deadline, context))
            try:
                chunk = self.sock.recv(65536)
            except (socket.timeout, TimeoutError) as exc:
                raise TimeoutError(f"CDP {context} timed out") from exc
            if not chunk:
                raise EOFError("CDP closed")
            self.rest += chunk
        out, self.rest = self.rest[:n], self.rest[n:]
        return out

    def _send_frame(self, opcode, data, deadline=None, context="send"):
        if deadline is None:
            deadline = time.monotonic() + self.timeout
        mask = os.urandom(4)
        n = len(data)
        head = bytes([0x80 | (opcode & 0x0F)]) + (
            bytes([0x80 | n]) if n < 126 else
            bytes([0x80 | 126]) + struct.pack(">H", n) if n < 65536 else
            bytes([0x80 | 127]) + struct.pack(">Q", n)
        )
        self._sendall(head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data)), deadline, context)

    def _send(self, payload, deadline=None, context="send"):
        self._send_frame(0x1, payload.encode("utf-8"), deadline=deadline, context=context)

    def _recv(self, deadline=None, context="recv"):
        if deadline is None:
            deadline = time.monotonic() + self.timeout
        msg = b""
        while True:
            self._remaining(deadline, context)
            b0, b1 = self._read(2, deadline=deadline, context=context)
            op = b0 & 0x0F
            n = b1 & 0x7F
            if n == 126:
                n = struct.unpack(">H", self._read(2, deadline=deadline, context=context))[0]
            elif n == 127:
                n = struct.unpack(">Q", self._read(8, deadline=deadline, context=context))[0]
            mask = self._read(4, deadline=deadline, context=context) if b1 & 0x80 else None
            pl = self._read(n, deadline=deadline, context=context)
            if mask:
                pl = bytes(b ^ mask[i % 4] for i, b in enumerate(pl))
            if op == 0x8:
                raise EOFError("CDP closed")
            if op == 0x9:
                self._send_frame(0xA, pl, deadline=deadline, context=context)
                continue
            if op == 0xA:
                continue
            msg += pl
            if b0 & 0x80:
                return json.loads(msg.decode("utf-8"))

    def call(self, method, params=None):
        self.seq += 1
        cid = self.seq
        deadline = time.monotonic() + self.timeout
        self._send(
            json.dumps({"id": cid, "method": method, "params": params or {}}),
            deadline=deadline,
            context=method,
        )
        while True:
            self._remaining(deadline, method)
            msg = self._recv(deadline=deadline, context=method)
            if msg.get("id") == cid:
                if "error" in msg:
                    raise RuntimeError(f"CDP {method}: {msg['error']}")
                return msg.get("result", {})

    def eval(self, expr):
        res = self.call("Runtime.evaluate", {"expression": expr, "awaitPromise": True, "returnByValue": True})
        if "exceptionDetails" in res:
            raise RuntimeError(f"JS exception: {res['exceptionDetails']}")
        return res.get("result", {}).get("value")

    def wait_for(self, expr, timeout=SLOW):
        deadline = time.monotonic() + timeout
        last = None
        while time.monotonic() < deadline:
            last = self.eval(expr)
            if last:
                return last
            remaining = deadline - time.monotonic()
            if remaining > 0:
                time.sleep(min(0.1, remaining))
        raise AssertionError(f"Timed out waiting for JS condition: {expr} (last={last!r})")

    def reload(self):
        # The old page answers until the new one is there, so it carries a mark.
        self.eval("window.beforeReload = true")
        self.call("Page.reload", {"ignoreCache": True})
        self.wait_for("!window.beforeReload && document.readyState === 'complete'")

    def screenshot(self, path):
        res = self.call("Page.captureScreenshot", {"format": "png"})
        Path(path).write_bytes(base64.b64decode(res["data"]))

    def click(self, selector, timeout=SLOW):
        # A DOM click also works on hidden or covered buttons, so press where the rendered control is, once it stands
        # still. A list that appears above it between press and release still takes the click: then press again. A
        # control that was clicked says so, and isn't clicked twice.
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            point = self.wait_for(f"""(async () => {{
                const find = () => {{
                    const el = document.querySelector({json.dumps(selector)});
                    if (!el || el.disabled) return;
                    el.scrollIntoView({{block: 'center', behavior: 'instant'}});
                    const rect = el.getBoundingClientRect();
                    const x = rect.left + rect.width / 2, y = rect.top + rect.height / 2;
                    if (el.contains(document.elementFromPoint(x, y))) return {{el, x, y}};
                }};
                const before = find();
                await new Promise(done => setTimeout(done, 100));
                const now = find();
                if (!before || !now || before.el !== now.el || before.x !== now.x || before.y !== now.y) return;
                window.testClicked = false;
                now.el.addEventListener('click', () => {{ window.testClicked = true; }}, {{capture: true, once: true}});
                return {{x: now.x, y: now.y}};
            }})()""", timeout=max(0.1, deadline - time.monotonic()))
            for event in ("mousePressed", "mouseReleased"):
                self.call("Input.dispatchMouseEvent", {
                    "type": event, "button": "left", "clickCount": 1, **point,
                })
            if self.eval("window.testClicked !== false"):  # or it opened another page
                return
        raise AssertionError(f"{selector} moved away from every click")


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class _LoopbackTcpListener:
    """Deterministic loopback TCP accept-and-close listener for mock SSH ports.

    Uses a non-blocking listening socket paired with a socketpair wakeup
    channel in selectors so close() always unblocks the accept loop, joins the
    thread with a bounded timeout, and closes every descriptor even on Linux
    where closing a listening socket from another thread does not wake accept().
    """

    def __init__(self, *, backlog=16, join_timeout=3.0):
        self._join_timeout = join_timeout
        self._stop = threading.Event()
        self._sock = None
        self._wake_r = None
        self._wake_w = None
        self._thread = None
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("127.0.0.1", 0))
            sock.listen(backlog)
            sock.setblocking(False)
            self._sock = sock
            self.port = sock.getsockname()[1]

            wake_r, wake_w = socket.socketpair()
            wake_r.setblocking(False)
            wake_w.setblocking(False)
            self._wake_r = wake_r
            self._wake_w = wake_w

            self._thread = threading.Thread(
                target=self._accept_loop,
                name=f"mock-ssh-listener-{self.port}",
                daemon=True,
            )
            self._thread.start()
        except BaseException:
            self._close_sockets()
            raise

    @property
    def thread(self):
        return self._thread

    @property
    def sock(self):
        return self._sock

    def _accept_loop(self):
        sel = selectors.DefaultSelector()
        try:
            sel.register(self._sock, selectors.EVENT_READ)
            sel.register(self._wake_r, selectors.EVENT_READ)
            while not self._stop.is_set():
                events = sel.select()
                if self._stop.is_set():
                    break
                for key, _ in events:
                    if key.fileobj is self._wake_r:
                        try:
                            self._wake_r.recv(1024)
                        except OSError:
                            pass
                        continue
                    while not self._stop.is_set():
                        try:
                            conn, _ = self._sock.accept()
                        except BlockingIOError:
                            break
                        except ConnectionAbortedError:
                            continue
                        except OSError:
                            return
                        try:
                            conn.close()
                        except OSError:
                            pass
        except OSError:
            pass
        finally:
            sel.close()

    def _close_sockets(self):
        for s in (self._sock, self._wake_r, self._wake_w):
            if s is not None:
                try:
                    s.close()
                except OSError:
                    pass

    def close(self, timeout=None):
        if timeout is None:
            timeout = self._join_timeout
        self._stop.set()
        if self._wake_w is not None:
            try:
                self._wake_w.send(b"\x01")
            except OSError:
                pass
        try:
            if self._thread is not None and self._thread.is_alive():
                self._thread.join(timeout=timeout)
        finally:
            self._close_sockets()
        if self._thread is not None and self._thread.is_alive():
            raise RuntimeError(
                f"Mock TCP listener thread {self._thread.name} did not exit within {timeout}s"
            )

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()


def _ws_server_frame(opcode, payload=b"", *, fin=True):
    b0 = (0x80 if fin else 0x00) | (opcode & 0x0F)
    n = len(payload)
    if n < 126:
        head = bytes([b0, n])
    elif n < 65536:
        head = bytes([b0, 126]) + struct.pack(">H", n)
    else:
        head = bytes([b0, 127]) + struct.pack(">Q", n)
    return head + payload


def _ws_read_http_request(conn, timeout=3.0):
    conn.settimeout(timeout)
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = conn.recv(4096)
        if not chunk:
            break
        buf += chunk
    return buf


def _ws_read_client_frame(conn, timeout=3.0):
    conn.settimeout(timeout)

    def _read_exact(n):
        buf = b""
        while len(buf) < n:
            chunk = conn.recv(n - len(buf))
            if not chunk:
                raise EOFError("client closed")
            buf += chunk
        return buf

    b0, b1 = _read_exact(2)
    n = b1 & 0x7F
    if n == 126:
        n = struct.unpack(">H", _read_exact(2))[0]
    elif n == 127:
        n = struct.unpack(">Q", _read_exact(8))[0]
    mask = _read_exact(4) if (b1 & 0x80) else None
    payload = _read_exact(n)
    if mask:
        payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
    return b0 & 0x0F, bool(b1 & 0x80), payload


class CdpPageTests(unittest.TestCase):
    """Deterministic loopback regressions for the stdlib _CdpPage test client."""

    _WS_101 = (
        b"HTTP/1.1 101 Switching Protocols\r\n"
        b"Upgrade: websocket\r\n"
        b"Connection: Upgrade\r\n\r\n"
    )

    def _start_peer(self, handler, *, rcvbuf=None):
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        wake_r = None
        wake_w = None
        try:
            srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            if rcvbuf is not None:
                try:
                    srv.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, rcvbuf)
                except OSError:
                    pass
            srv.bind(("127.0.0.1", 0))
            srv.listen(4)
            srv.setblocking(False)
            port = srv.getsockname()[1]
            wake_r, wake_w = socket.socketpair()
            wake_r.setblocking(False)
            wake_w.setblocking(False)
        except BaseException:
            for s in (srv, wake_r, wake_w):
                if s is not None:
                    try:
                        s.close()
                    except OSError:
                        pass
            raise

        stop = threading.Event()
        peer_errors = []
        conn_lock = threading.Lock()
        active_conn = [None]

        def _serve():
            conn = None
            sel = selectors.DefaultSelector()
            try:
                sel.register(srv, selectors.EVENT_READ)
                sel.register(wake_r, selectors.EVENT_READ)
                deadline = time.monotonic() + 12.0
                while not stop.is_set() and conn is None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return
                    events = sel.select(timeout=remaining)
                    if not events or stop.is_set():
                        return
                    for key, _ in events:
                        if key.fileobj is wake_r:
                            try:
                                wake_r.recv(1024)
                            except OSError:
                                pass
                            return
                        try:
                            accepted, _ = srv.accept()
                        except (BlockingIOError, ConnectionAbortedError):
                            continue
                        except OSError:
                            return
                        accepted.setblocking(True)
                        with conn_lock:
                            if stop.is_set():
                                try:
                                    accepted.close()
                                except OSError:
                                    pass
                                return
                            active_conn[0] = accepted
                        conn = accepted
                        break
            except OSError:
                return
            finally:
                sel.close()

            if conn is None:
                return
            try:
                if rcvbuf is not None:
                    try:
                        conn.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, rcvbuf)
                    except OSError:
                        pass
                handler(conn, stop)
            except OSError:
                pass
            except BaseException as exc:
                peer_errors.append(exc)
            finally:
                with conn_lock:
                    active_conn[0] = None
                try:
                    conn.close()
                except OSError:
                    pass

        thread = threading.Thread(target=_serve, name=f"cdp-peer-{port}", daemon=True)
        thread.start()

        def _cleanup():
            stop.set()
            try:
                wake_w.send(b"\x01")
            except OSError:
                pass
            with conn_lock:
                c = active_conn[0]
            if c is not None:
                try:
                    c.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
            try:
                thread.join(timeout=3.0)
            finally:
                for s in (srv, wake_r, wake_w):
                    try:
                        s.close()
                    except OSError:
                        pass
                with conn_lock:
                    c = active_conn[0]
                    active_conn[0] = None
                if c is not None:
                    try:
                        c.close()
                    except OSError:
                        pass
            self.assertFalse(thread.is_alive(), f"CDP peer thread {thread.name} did not exit")

        self.addCleanup(_cleanup)
        return f"ws://127.0.0.1:{port}/devtools/page/test", stop, peer_errors, thread

    def _run_cdp_probe(self, ws_url, body, *, watchdog=10.0):
        """Run a _CdpPage probe in a bounded child process so pre-fix hangs fail instead of blocking."""
        script = f"""
import gc, json, socket, sys, time, warnings
sys.path.insert(0, {str(ROOT / "tests")!r})
import test_frame_existing as mod

ws_url = {ws_url!r}
created = []
orig_create = socket.create_connection
def tracked_create(*args, **kwargs):
    s = orig_create(*args, **kwargs)
    created.append(s)
    return s
socket.create_connection = tracked_create

warnings.simplefilter("error", ResourceWarning)
t0 = time.monotonic()
out = {{"ok": False, "exc_type": None, "exc_msg": None, "result": None}}
try:
{body}
    out["ok"] = True
except BaseException as exc:
    out["exc_type"] = type(exc).__name__
    out["exc_msg"] = str(exc)
finally:
    out["elapsed"] = time.monotonic() - t0
    gc.collect()
    out["sockets_closed"] = all(s.fileno() == -1 for s in created)
    out["socket_count"] = len(created)
print(json.dumps(out))
"""
        proc = subprocess.Popen(
            [sys.executable, "-c", script],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            stdout, stderr = proc.communicate(timeout=watchdog)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
            self.fail(f"_CdpPage probe hung past {watchdog}s watchdog")
        self.assertEqual(proc.returncode, 0, f"probe crashed (rc={proc.returncode}): {stderr}")
        lines = [line for line in stdout.splitlines() if line.strip()]
        self.assertTrue(lines, f"probe produced no output; stderr={stderr}")
        return json.loads(lines[-1])

    def test_handshake_eof_fails_fast_and_closes_socket(self):
        for label, partial in (
            ("immediate-eof", b""),
            ("truncated-headers", b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"),
        ):
            with self.subTest(case=label):
                def _handler(conn, _stop, data=partial):
                    _ws_read_http_request(conn)
                    if data:
                        conn.sendall(data)
                    conn.close()

                ws_url, _stop, _errs, _t = self._start_peer(_handler)
                res = self._run_cdp_probe(ws_url, "    mod._CdpPage(ws_url, timeout=0.35)")
                self.assertEqual(res["exc_type"], "EOFError", res)
                self.assertIn("handshake", res["exc_msg"])
                self.assertLess(res["elapsed"], 1.5)
                self.assertGreaterEqual(res["socket_count"], 1)
                self.assertTrue(res["sockets_closed"], res)

    def test_handshake_non_101_fails_fast_and_closes_socket(self):
        def _handler(conn, _stop):
            _ws_read_http_request(conn)
            conn.sendall(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n")

        ws_url, _stop, _errs, _t = self._start_peer(_handler)
        res = self._run_cdp_probe(ws_url, "    mod._CdpPage(ws_url, timeout=0.35)")
        self.assertEqual(res["exc_type"], "RuntimeError", res)
        self.assertIn("404", res["exc_msg"])
        self.assertTrue(res["sockets_closed"], res)

    def test_handshake_trickling_headers_bounded_by_single_deadline(self):
        def _handler(conn, stop):
            _ws_read_http_request(conn)
            conn.sendall(b"HTTP/1.1 101 Switching Protocols\r\n")
            while not stop.is_set():
                conn.sendall(b"X-Trickle: 1\r\n")
                stop.wait(0.08)

        ws_url, _stop, _errs, _t = self._start_peer(_handler)
        res = self._run_cdp_probe(ws_url, "    mod._CdpPage(ws_url, timeout=0.3)")
        self.assertEqual(res["exc_type"], "TimeoutError", res)
        self.assertLess(res["elapsed"], 1.5, res)
        self.assertTrue(res["sockets_closed"], res)

    def test_read_trickling_payload_bounded_by_single_deadline(self):
        def _handler(conn, stop):
            _ws_read_http_request(conn)
            conn.sendall(self._WS_101)
            _ws_read_client_frame(conn)
            body = b'{"id":1,"result":{"ok":true}}' + (b" " * 64)
            conn.sendall(bytes([0x81, len(body)]))
            for b in body:
                if stop.is_set():
                    return
                conn.sendall(bytes([b]))
                stop.wait(0.08)

        ws_url, _stop, _errs, _t = self._start_peer(_handler)
        res = self._run_cdp_probe(
            ws_url,
            "    page = mod._CdpPage(ws_url, timeout=0.3)\n"
            "    try:\n"
            "        page.call('Page.enable')\n"
            "    finally:\n"
            "        page.close()",
        )
        self.assertEqual(res["exc_type"], "TimeoutError", res)
        self.assertLess(res["elapsed"], 1.5, res)
        self.assertTrue(res["sockets_closed"], res)

    def test_recv_ping_flood_bounded_by_single_deadline(self):
        def _handler(conn, stop):
            _ws_read_http_request(conn)
            conn.sendall(self._WS_101)
            _ws_read_client_frame(conn)
            while not stop.is_set():
                conn.sendall(_ws_server_frame(0x9, b"ping"))
                stop.wait(0.08)

        ws_url, _stop, _errs, _t = self._start_peer(_handler)
        res = self._run_cdp_probe(
            ws_url,
            "    page = mod._CdpPage(ws_url, timeout=0.3)\n"
            "    try:\n"
            "        page.call('Page.enable')\n"
            "    finally:\n"
            "        page.close()",
        )
        self.assertEqual(res["exc_type"], "TimeoutError", res)
        self.assertLess(res["elapsed"], 1.5, res)
        self.assertTrue(res["sockets_closed"], res)

    def test_recv_fragmented_frames_bounded_by_single_deadline(self):
        def _handler(conn, stop):
            _ws_read_http_request(conn)
            conn.sendall(self._WS_101)
            _ws_read_client_frame(conn)
            conn.sendall(_ws_server_frame(0x1, b'{"id":1,', fin=False))
            while not stop.is_set():
                stop.wait(0.08)
                conn.sendall(_ws_server_frame(0x0, b" ", fin=False))

        ws_url, _stop, _errs, _t = self._start_peer(_handler)
        res = self._run_cdp_probe(
            ws_url,
            "    page = mod._CdpPage(ws_url, timeout=0.3)\n"
            "    try:\n"
            "        page.call('Page.enable')\n"
            "    finally:\n"
            "        page.close()",
        )
        self.assertEqual(res["exc_type"], "TimeoutError", res)
        self.assertLess(res["elapsed"], 1.5, res)
        self.assertTrue(res["sockets_closed"], res)

    def test_call_event_stream_flood_bounded_by_single_deadline(self):
        def _handler(conn, stop):
            _ws_read_http_request(conn)
            conn.sendall(self._WS_101)
            _ws_read_client_frame(conn)
            ev = _ws_server_frame(0x1, b'{"method":"Page.frameNavigated","params":{}}')
            while not stop.is_set():
                conn.sendall(ev)
                stop.wait(0.08)

        ws_url, _stop, _errs, _t = self._start_peer(_handler)
        res = self._run_cdp_probe(
            ws_url,
            "    page = mod._CdpPage(ws_url, timeout=0.3)\n"
            "    try:\n"
            "        page.call('Page.enable')\n"
            "    finally:\n"
            "        page.close()",
        )
        self.assertEqual(res["exc_type"], "TimeoutError", res)
        self.assertLess(res["elapsed"], 1.5, res)
        self.assertTrue(res["sockets_closed"], res)

    def test_send_stalled_peer_bounded_by_single_deadline(self):
        def _handler(conn, stop):
            _ws_read_http_request(conn)
            conn.sendall(self._WS_101)
            stop.wait(12.0)

        ws_url, _stop, _errs, _t = self._start_peer(_handler, rcvbuf=4096)
        res = self._run_cdp_probe(
            ws_url,
            "    page = mod._CdpPage(ws_url, timeout=0.35)\n"
            "    try:\n"
            "        try:\n"
            "            page.sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)\n"
            "        except OSError:\n"
            "            pass\n"
            "        page.call('Runtime.evaluate', {'expression': 'x' * (256 * 1024)})\n"
            "    finally:\n"
            "        page.close()",
        )
        self.assertEqual(res["exc_type"], "TimeoutError", res)
        self.assertLess(res["elapsed"], 1.5, res)
        self.assertTrue(res["sockets_closed"], res)

    def test_send_trickling_partial_writes_enforces_single_deadline(self):
        """Partial send() progress must not reset the overall deadline."""
        res = self._run_cdp_probe(
            "ws://127.0.0.1:1/unused",
            "    class TrickleSock:\n"
            "        def __init__(self):\n"
            "            self.timeouts = []\n"
            "            self.calls = 0\n"
            "        def settimeout(self, t):\n"
            "            self.timeouts.append(t)\n"
            "        def send(self, data):\n"
            "            self.calls += 1\n"
            "            time.sleep(0.07)\n"
            "            return 1\n"
            "        def sendall(self, data):\n"
            "            view = memoryview(data)\n"
            "            sent = 0\n"
            "            while sent < len(view):\n"
            "                sent += self.send(view[sent:])\n"
            "        def close(self):\n"
            "            pass\n"
            "    page = mod._CdpPage.__new__(mod._CdpPage)\n"
            "    page.timeout = 0.25\n"
            "    page.sock = TrickleSock()\n"
            "    page.rest = b''\n"
            "    page.seq = 0\n"
            "    try:\n"
            "        page._send('a' * 64)\n"
            "    finally:\n"
            "        out['result'] = {'calls': page.sock.calls, 'timeouts': page.sock.timeouts}",
        )
        self.assertEqual(res["exc_type"], "TimeoutError", res)
        self.assertLess(res["elapsed"], 1.0, res)
        timeouts = res["result"]["timeouts"]
        self.assertGreaterEqual(res["result"]["calls"], 2, res)
        self.assertGreaterEqual(len(timeouts), 2, res)
        self.assertGreater(timeouts[0], timeouts[-1], res)

    def test_mid_frame_eof_and_close_frame_raise_eof_error(self):
        for label in ("mid-frame-eof", "close-frame"):
            with self.subTest(case=label):
                def _handler(conn, _stop, mode=label):
                    _ws_read_http_request(conn)
                    conn.sendall(self._WS_101)
                    _ws_read_client_frame(conn)
                    if mode == "mid-frame-eof":
                        conn.sendall(bytes([0x81, 32]) + b'{"id":')
                    else:
                        conn.sendall(_ws_server_frame(0x8, struct.pack(">H", 1000)))
                    conn.close()

                ws_url, _stop, _errs, _t = self._start_peer(_handler)
                res = self._run_cdp_probe(
                    ws_url,
                    "    page = mod._CdpPage(ws_url, timeout=0.5)\n"
                    "    try:\n"
                    "        page.call('Page.enable')\n"
                    "    finally:\n"
                    "        page.close()",
                )
                self.assertEqual(res["exc_type"], "EOFError", res)
                self.assertLess(res["elapsed"], 1.5, res)
                self.assertTrue(res["sockets_closed"], res)

    def test_positive_normal_reply_events_control_frames_and_errors(self):
        received = []
        pongs = []
        padded_val = "ok-" + ("z" * 280)

        def _handler(conn, _stop):
            _ws_read_http_request(conn)
            # Split handshake response + piggyback an unrelated event after CRLFCRLF.
            piggyback = _ws_server_frame(0x1, b'{"method":"Page.domContentEventFired","params":{}}')
            conn.sendall(b"HTTP/1.1 101 ")
            time.sleep(0.02)
            conn.sendall(b"Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n\r\n" + piggyback)

            # Call 1: send event, ping (expect pong), unsolicited pong, and fragmented >125-byte reply with interleaved ping.
            op1, masked1, raw1 = _ws_read_client_frame(conn)
            received.append((op1, masked1, json.loads(raw1.decode("utf-8"))))
            conn.sendall(_ws_server_frame(0x1, b'{"method":"Network.requestWillBeSent","params":{}}'))
            conn.sendall(_ws_server_frame(0x9, b"hb-1"))
            p_op, p_masked, p_pl = _ws_read_client_frame(conn)
            pongs.append((p_op, p_masked, p_pl))
            conn.sendall(_ws_server_frame(0xA, b"unsolicited-pong"))

            reply1 = json.dumps({"id": 1, "result": {"value": padded_val}}).encode("utf-8")
            mid = len(reply1) // 2
            conn.sendall(_ws_server_frame(0x1, reply1[:mid], fin=False))
            conn.sendall(_ws_server_frame(0x9, b"hb-mid"))
            p_op2, p_masked2, p_pl2 = _ws_read_client_frame(conn)
            pongs.append((p_op2, p_masked2, p_pl2))
            conn.sendall(_ws_server_frame(0x0, reply1[mid:], fin=True))

            # Call 2: Runtime.evaluate positive return
            op2, masked2, raw2 = _ws_read_client_frame(conn)
            received.append((op2, masked2, json.loads(raw2.decode("utf-8"))))
            conn.sendall(_ws_server_frame(0x1, json.dumps({
                "id": 2,
                "result": {"result": {"type": "string", "value": "ready"}},
            }).encode("utf-8")))

            # Call 3: CDP error response
            op3, masked3, raw3 = _ws_read_client_frame(conn)
            received.append((op3, masked3, json.loads(raw3.decode("utf-8"))))
            conn.sendall(_ws_server_frame(0x1, json.dumps({
                "id": 3,
                "error": {"code": -32000, "message": "boom"},
            }).encode("utf-8")))

        ws_url, _stop, peer_errors, peer_thread = self._start_peer(_handler)
        page = _CdpPage(ws_url, timeout=3.0)
        sock = page.sock
        try:
            self.assertEqual(page.call("Page.enable"), {"value": padded_val})
            self.assertEqual(page.wait_for("document.readyState", timeout=2.0), "ready")
            with self.assertRaisesRegex(RuntimeError, r"CDP Page\.reload:.*boom"):
                page.call("Page.reload")
        finally:
            page.close()
        peer_thread.join(timeout=3.0)
        self.assertFalse(peer_thread.is_alive())
        self.assertIsNone(page.sock)
        self.assertEqual(sock.fileno(), -1)
        self.assertEqual(peer_errors, [])
        self.assertEqual(pongs, [(0xA, True, b"hb-1"), (0xA, True, b"hb-mid")])
        self.assertEqual([r[2]["method"] for r in received], ["Page.enable", "Runtime.evaluate", "Page.reload"])
        self.assertTrue(all(r[0] == 0x1 and r[1] for r in received))

    def test_peer_cleanup_exits_promptly_on_early_failure_without_client(self):
        t0 = time.monotonic()
        _, _, _, peer_thread = self._start_peer(lambda conn, stop: stop.wait(10.0))
        self.assertTrue(peer_thread.is_alive())
        self.doCleanups()
        self.assertFalse(peer_thread.is_alive())
        self.assertLess(time.monotonic() - t0, 1.0)


class LoopbackTcpListenerTests(unittest.TestCase):
    """Deterministic lifecycle regressions for _LoopbackTcpListener."""

    def test_normal_accept_and_close_leaves_no_thread_or_open_socket(self):
        before = {t.ident for t in threading.enumerate()}
        with _LoopbackTcpListener() as listener:
            self.assertTrue(listener.thread.is_alive())
            port = listener.port
            for _ in range(2):
                with socket.create_connection(("127.0.0.1", port), timeout=2.0) as client:
                    client.settimeout(2.0)
                    self.assertEqual(client.recv(16), b"")
        self.assertFalse(listener.thread.is_alive())
        self.assertEqual(listener.sock.fileno(), -1)
        # Idempotent second close must be a safe no-op.
        listener.close()
        with self.assertRaises(OSError):
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                pass
        after = {t.ident for t in threading.enumerate()}
        self.assertEqual(after - before, set())

    def test_early_failure_before_any_connection_stops_and_joins_listeners(self):
        before = {t.ident for t in threading.enumerate()}
        t0 = time.monotonic()
        listeners = []
        with self.assertRaisesRegex(RuntimeError, "early boom"):
            with _LoopbackTcpListener() as first, _LoopbackTcpListener() as second:
                listeners.extend((first, second))
                raise RuntimeError("early boom")
        elapsed = time.monotonic() - t0
        self.assertEqual(len(listeners), 2)
        for listener in listeners:
            self.assertFalse(listener.thread.is_alive())
            self.assertEqual(listener.sock.fileno(), -1)
        self.assertLess(elapsed, 1.0)
        after = {t.ident for t in threading.enumerate()}
        self.assertEqual(after - before, set())


@unittest.skipUnless(sys.platform.startswith("linux") and BROWSER, "Needs Linux Chrome or Chromium")
class RealServerAndBrowserE2ETest(unittest.TestCase):
    """Real ui/server.py + real headless Chrome + synthetic offline Frame (over fake local ssh shim)."""

    def _start_mock_ssh_listener(self):
        listener = _LoopbackTcpListener()

        def _cleanup():
            listener.close()
            self.assertFalse(listener.thread.is_alive())
            self.assertEqual(listener.sock.fileno(), -1)

        self.addCleanup(_cleanup)
        return listener

    def _check_empty_library_and_import_routes(self, page, proof_dir):
        def capture(name):
            if proof_dir:
                Path(proof_dir).mkdir(parents=True, exist_ok=True)
                page.screenshot(Path(proof_dir) / name)

        def check_scan_and_cancel(proof=None):
            page.wait_for("document.querySelector('#existingImportDlg').open && "
                          "document.querySelector('#existingImportList').innerText.includes('Quest Media Player')")
            self.assertFalse(page.eval("document.querySelector('#installChooser').open"))
            self.assertTrue(page.eval("document.querySelector('#existingImportError').hidden"))
            self.assertFalse(page.eval("document.querySelector('#existingImportGo').disabled"))
            if proof:
                capture(proof)
            self.assertTrue(page.eval("""(() => {
                const go = document.querySelector('#existingImportGo');
                const rect = go.getBoundingClientRect();
                return document.elementFromPoint(rect.left + rect.width / 2, rect.bottom - 1) === go;
            })()"""), "Import selected should be visible without scrolling the dialog")
            page.click("#existingImportCancel")
            page.wait_for("!document.querySelector('#existingImportDlg').open")

        page.wait_for("!!document.querySelector('#andApps .lib-empty [data-import-existing]')")
        capture("empty-apps.png")
        page.click("#andApps .lib-empty [data-import-existing]")
        check_scan_and_cancel()

        page.click('[data-page="apps"] [data-open-install]')
        capture("choose-import.png")
        page.click("#installImportExisting")
        check_scan_and_cancel()

        page.click('#nav a[href="#games"]')
        page.click('#libraryScope [data-scope="installed"]')
        page.click('#librarySources [data-library-source="sideloaded"]')
        page.wait_for("!document.querySelector('#titleList').textContent.includes('Loading…')")
        capture("sideloaded.png")
        page.click("#sideloadImportExisting")
        check_scan_and_cancel()

        page.click('[data-page="games"] [data-open-install]')
        page.call("Network.enable")
        page.call("Network.setBlockedURLs", {"urls": ["*/api/imported"]})
        page.click("#installImportExisting")
        page.wait_for("!document.querySelector('#existingImportError').hidden")
        capture("scan-failed.png")
        self.assertIn("Rescan", page.eval("document.querySelector('#existingImportStatus').innerText"))
        self.assertEqual(page.eval("document.querySelector('#existingImportSelectionNote').innerText"), "")
        self.assertTrue(page.eval("document.querySelector('#existingImportGo').disabled"))
        page.call("Network.setBlockedURLs", {"urls": []})
        page.click("#existingImportScan")
        check_scan_and_cancel("rescan.png")
        page.click('#nav a[href="#apps"]')
        page.wait_for("!!document.querySelector('#andApps .lib-empty')")

    def test_full_ui_import_cancel_reload_open_stale_and_remove_flow(self):
        proof_dir = os.environ.get("FRAME_PROOF_DIR")
        with tempfile.TemporaryDirectory(prefix="fc-e2e-existing-") as tmp:
            tmp_path = Path(tmp)
            hs = make_synthetic_headset(tmp_path / "headset", machine_id="headset-browser-e2e-01")
            before_tree = snapshot_tree(hs["home"])
            # Start with only external apps, then put the managed fixture back for the populated view.
            managed = hs["home"] / "Applications/Android/org.fc.managed"
            managed.rename(tmp_path / "managed")

            data_dir = tmp_path / "data"
            ssh_dir = tmp_path / "ssh_dir"
            shim_dir = tmp_path / "shim_bin"
            profile_dir = tmp_path / "chrome-profile"
            for d in (data_dir, ssh_dir, shim_dir, profile_dir):
                d.mkdir()

            # Write a managed ~/.ssh/config entry + loopback TCP listener so frame_link connects
            # cleanly in full desktop mode with X-Frame-Device active.
            dummy_ssh_port = self._start_mock_ssh_listener().port

            (ssh_dir / "config").write_text(
                "# >>> steam-frame (frame) >>>\n"
                "Host frame\n"
                "  HostName 127.0.0.1\n"
                f"  Port {dummy_ssh_port}\n"
                "  User steamos\n"
                "# <<< steam-frame (frame) <<<\n",
                encoding="utf-8",
            )

            # Write a fake `ssh` executable that runs remote commands locally in the synthetic Frame $HOME
            # while redirecting /etc/machine-id inside probe scripts to the synthetic etc/machine-id.
            ssh_shim = shim_dir / "ssh"
            ssh_shim.write_text(f"""#!{sys.executable}
import os, subprocess, sys, time
args = sys.argv[1:]
is_master = False
i = 0
while i < len(args):
    if args[i] == '-O':
        action = args[i + 1] if i + 1 < len(args) else ''
        sys.exit(0 if action in ('check', 'exit') else 0)
    if args[i] in ('-o', '-F', '-i', '-p', '-l', '-S'):
        i += 2
        continue
    if args[i].startswith('-'):
        if 'M' in args[i] or 'N' in args[i]:
            is_master = True
        i += 1
        continue
    break
cmd_parts = args[i+1:]
if not cmd_parts:
    if is_master:
        try:
            time.sleep(600)
        except KeyboardInterrupt:
            pass
    sys.exit(0)
cmd = ' '.join(cmd_parts) if len(cmd_parts) > 1 else cmd_parts[0]
stdin_data = sys.stdin.buffer.read() if not sys.stdin.isatty() else b''
if b'"/etc/machine-id"' in stdin_data:
    stdin_data = stdin_data.replace(b'"/etc/machine-id"', {repr(str(hs["etc"] / "machine-id")).encode()!r})
if b'cef = _cef_probe()' in stdin_data:
    stdin_data = stdin_data.replace(b'cef = _cef_probe()', b'cef = {{"running": False}}')
env = dict(os.environ)
env['HOME'] = {str(hs["home"])!r}
env['PATH'] = {str(hs["bin"])!r} + os.pathsep + env.get('PATH', '')
p = subprocess.run(['bash', '-c', cmd], input=stdin_data, env=env, cwd={str(hs["home"])!r})
sys.exit(p.returncode)
""", encoding="utf-8")
            ssh_shim.chmod(0o755)

            port = _free_port()
            server_env = {
                **os.environ,
                "FRAME_ALIAS": "frame",
                "FRAME_CONTROL_DATA_DIR": str(data_dir),
                "FRAME_CONTROL_SSH_DIR": str(ssh_dir),
                "FRAME_CONTROL_TELEMETRY": "0",
                "FRAME_COMPAT_DB_URL": "http://127.0.0.1:9",
                "PYTHONDONTWRITEBYTECODE": "1",
                "PATH": str(shim_dir) + os.pathsep + os.environ.get("PATH", ""),
            }
            server_log = tempfile.TemporaryFile()
            chrome_log = (tmp_path / "chrome.log").open("w+", encoding="utf-8", errors="replace")
            srv = subprocess.Popen(
                [sys.executable, str(ROOT / "ui" / "server.py"), "--port", str(port)],
                env=server_env,
                stdout=server_log,
                stderr=subprocess.STDOUT,
            )
            chrome = None
            page = None
            try:
                # Wait for ui/server.py
                srv_deadline = time.monotonic() + SLOW
                while time.monotonic() < srv_deadline:
                    if srv.poll() is not None:
                        server_log.seek(0)
                        raise RuntimeError("server exited early:\n" + server_log.read().decode(errors="replace"))
                    try:
                        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
                        conn.request("GET", "/")
                        if conn.getresponse().status == 200:
                            conn.close()
                            break
                        conn.close()
                    except OSError:
                        pass
                    time.sleep(0.05)
                else:
                    server_log.seek(0)
                    raise RuntimeError("server failed to start:\n" + server_log.read().decode(errors="replace"))

                # Launch headless Chrome with CDP on an ephemeral port (matches repo browser tests)
                chrome = subprocess.Popen(
                    [
                        BROWSER,
                        "--headless",
                        "--disable-gpu",
                        "--no-first-run",
                        "--no-default-browser-check",
                        "--disable-background-networking",
                        "--disable-component-extensions-with-background-pages",
                        "--window-size=1280,900",
                        "--remote-debugging-address=127.0.0.1",
                        "--remote-debugging-port=0",
                        f"--user-data-dir={profile_dir}",
                        f"http://127.0.0.1:{port}/#apps",
                    ],
                    stdout=chrome_log,
                    stderr=chrome_log,
                    start_new_session=True,
                )
                ws_url = None
                cdp_deadline = time.monotonic() + SLOW
                while time.monotonic() < cdp_deadline:
                    if chrome.poll() is not None:
                        chrome_log.seek(0)
                        raise RuntimeError(f"Chrome exited early ({chrome.returncode}):\n" + chrome_log.read()[-4000:])
                    try:
                        active_port = (profile_dir / "DevToolsActivePort").read_text(encoding="utf-8").splitlines()[0]
                        conn = http.client.HTTPConnection("127.0.0.1", int(active_port), timeout=2)
                        conn.request("GET", "/json/list")
                        r = conn.getresponse()
                        if r.status == 200:
                            targets = json.loads(r.read())
                            for t in targets:
                                if t.get("type") == "page" and t.get("webSocketDebuggerUrl"):
                                    ws_url = t["webSocketDebuggerUrl"]
                                    break
                        conn.close()
                        if ws_url:
                            break
                    except (OSError, IndexError, ValueError):
                        pass
                    time.sleep(0.05)
                if not ws_url:
                    chrome_log.seek(0)
                    self.fail("Chrome CDP target did not appear:\n" + chrome_log.read()[-4000:])

                page = _CdpPage(ws_url)
                page.call("Page.enable")
                page.call("Emulation.setDeviceMetricsOverride", {
                    "width": 390, "height": 844, "deviceScaleFactor": 1, "mobile": True,
                })
                self._check_empty_library_and_import_routes(page, proof_dir)
                (tmp_path / "managed").rename(managed)
                self.assertEqual(before_tree, snapshot_tree(hs["home"]))
                page.call("Emulation.setDeviceMetricsOverride", {
                    "width": 1280, "height": 900, "deviceScaleFactor": 1, "mobile": False,
                })
                page.reload()

                # 1. BEFORE import: Apps -> Installed shows only FC Managed App; external apps are invisible!
                page.wait_for("document.querySelector('#andApps')?.textContent?.includes('FC Managed App')")
                before_text = page.eval("document.querySelector('#andApps').textContent")
                self.assertIn("FC Managed App", before_text)
                self.assertNotIn("Quest Media Player", before_text)
                self.assertNotIn("Heroic Games", before_text)
                if proof_dir:
                    Path(proof_dir).mkdir(parents=True, exist_ok=True)
                    page.screenshot(Path(proof_dir) / "01-before-import.png")

                # 2. Click Import existing… -> modal opens and discovers external apps
                page.click("#importExistingBtn")
                page.wait_for("document.getElementById('existingImportDlg').open && document.querySelectorAll('#existingImportList input[type=checkbox]').length >= 4")
                modal_text = page.eval("document.getElementById('existingImportDlg').textContent")
                self.assertIn("Quest Media Player", modal_text)
                self.assertIn("Heroic Games", modal_text)
                self.assertIn("Valve Client Build", modal_text)
                self.assertIn("Firefox", modal_text)
                self.assertIn("Already in Frame Control & skipped", modal_text)
                if proof_dir:
                    page.screenshot(Path(proof_dir) / "02-import-modal-discovered.png")

                # 3. Cancel flow: clicking Cancel closes modal and imports ZERO items
                page.click("#existingImportCancel")
                page.wait_for("!document.getElementById('existingImportDlg').open")
                self.assertEqual(page.eval("document.querySelectorAll('[data-imp-card]').length"), 0)

                # 4. Re-open, select recommended items, click Import selected
                page.click("#importExistingBtn")
                page.wait_for("document.getElementById('existingImportDlg').open && !document.getElementById('existingImportGo').disabled")
                page.click("#existingImportSelectNone")
                self.assertTrue(page.eval("document.querySelector('#existingImportGo').disabled"))
                page.click("#existingImportSelectRec")
                page.click("#existingImportGo")
                page.wait_for("!document.getElementById('existingImportDlg').open && document.querySelectorAll('[data-imp-card]').length >= 3")

                # 5. FULL PAGE RELOAD: verify imported apps persist in the normal Apps -> Installed library!
                page.reload()
                page.wait_for("document.querySelector('#andApps')?.textContent?.includes('Quest Media Player') && document.querySelector('#andApps')?.textContent?.includes('Heroic Games')")
                after_text = page.eval("document.querySelector('#andApps').textContent")
                self.assertIn("FC Managed App", after_text)
                self.assertIn("Quest Media Player", after_text)
                self.assertIn("Heroic Games", after_text)
                self.assertIn("Firefox", after_text)
                self.assertNotIn("Target missing", after_text)
                self.assertIn("Imported", after_text)
                if proof_dir:
                    page.eval("document.getElementById('androidLibrary')?.scrollIntoView({block:'start'})")
                    time.sleep(0.15)
                    page.screenshot(Path(proof_dir) / "03-after-import-reloaded.png")

                # 6. Safe Open: click Open on Quest Media Player -> ONLY steam://rungameid/<game_id>!
                page.eval("""(() => {
                  const card = [...document.querySelectorAll('[data-imp-card]')].find(el => el.textContent.includes('Quest Media Player'));
                  card.querySelector('[data-imp="launch"]').click();
                })()""")
                deadline = time.monotonic() + 10
                expected_gid = (3200000101 << 32) | 0x02000000
                while time.monotonic() < deadline:
                    if hs["log"].exists() and f"steam://rungameid/{expected_gid}" in hs["log"].read_text(encoding="utf-8"):
                        break
                    time.sleep(0.1)
                self.assertTrue(hs["log"].exists(), "Safe open did not invoke steam")
                self.assertIn(f"steam steam://rungameid/{expected_gid}", hs["log"].read_text(encoding="utf-8"))
                # Wait for launch's follow-up library refresh (loadAndroid) to settle before mutating Heroic.
                page.wait_for(
                    "(() => {"
                    " const card = [...document.querySelectorAll('[data-imp-card]')].find(el => el.textContent.includes('Quest Media Player'));"
                    " const btn = card && card.querySelector('[data-imp=\"launch\"]');"
                    " return !!btn && !btn.disabled && btn.getAttribute('aria-busy') !== 'true'"
                    " && document.getElementById('andApps')?.getAttribute('aria-busy') !== 'true';"
                    "})()"
                )

                # 7. Stale target refresh in UI: remove Heroic binary on synthetic headset -> Refresh status shows Target missing
                saved_heroic = hs["heroic"].read_bytes()
                hs["heroic"].unlink()
                page.click('[data-imp-card] [aria-label="More for Heroic Games"]')
                page.wait_for("document.getElementById('installedDetail').open && document.getElementById('installedDetailBody').textContent.includes('Heroic Games')")
                page.click('#installedDetailBody [data-imp="refresh"]')
                page.wait_for(
                    "(() => {"
                    " const body = document.getElementById('installedDetailBody');"
                    " const refresh = body && body.querySelector('[data-imp=\"refresh\"]');"
                    " const remove = body && body.querySelector('[data-imp=\"remove\"]');"
                    " return !!body && body.textContent.includes('Target missing')"
                    " && !!refresh && !refresh.disabled && !!remove && !remove.disabled;"
                    "})()"
                )
                self.assertIsNone(page.eval("document.querySelector('#installedDetailBody [data-imp=\"launch\"]')"))
                if proof_dir:
                    page.screenshot(Path(proof_dir) / "04-imported-detail-stale.png")
                hs["heroic"].write_bytes(saved_heroic)
                hs["heroic"].chmod(0o755)

                # 8. Declining keeps the reference. Confirming removes only the local entry.
                page.eval("window.confirm = message => { window.promptText = message; return false; }")
                page.click('#installedDetailBody [data-imp="remove"]')
                self.assertIn("Only the reference", page.eval("window.promptText"))
                self.assertTrue(page.eval("document.querySelector('#installedDetail').open"))
                page.eval("window.confirm = () => true")
                page.click('#installedDetailBody [data-imp="remove"]')
                page.wait_for("!document.getElementById('installedDetail').open && !document.getElementById('andApps').textContent.includes('Heroic Games')")

                # Reload page: Heroic Games stays removed, Quest Media Player stays persisted!
                page.reload()
                page.wait_for("document.querySelector('#andApps')?.textContent?.includes('Quest Media Player')")
                reloaded_text = page.eval("document.querySelector('#andApps').textContent")
                self.assertNotIn("Heroic Games", reloaded_text)
                self.assertIn("Quest Media Player", reloaded_text)
                page.click("#importExistingBtn")
                page.wait_for("document.querySelector('#existingImportList').innerText.includes('Heroic Games')")
                self.assertNotIn("Quest Media Player", page.eval("document.querySelector('#existingImportList').innerText"))
                page.click("#existingImportCancel")

                # Data preservation proof: synthetic headset files & saves are byte-for-byte identical!
                self.assertEqual(before_tree, snapshot_tree(hs["home"]))
            finally:
                if page:
                    page.close()
                if chrome:
                    try:
                        os.killpg(chrome.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    chrome.wait(timeout=5)
                    wait_browser_group(chrome.pid)
                srv.terminate()
                srv.wait(timeout=10)
                server_log.close()
                chrome_log.close()

    def test_sideloaded_direct_open_reload_and_device_switch_in_browser(self):
        """Finding 1 & 4 browser E2E: direct #sideloaded open, reload, and Frame A <-> B switch without visiting Apps."""
        with tempfile.TemporaryDirectory(prefix="fc-e2e-sideloaded-") as tmp:
            tmp_path = Path(tmp)
            hs_a = make_synthetic_headset(tmp_path / "headset-a", machine_id="headset-browser-a-01")
            hs_b = make_synthetic_headset(tmp_path / "headset-b", machine_id="headset-browser-b-02")
            before_a = snapshot_tree(hs_a["home"])
            before_b = snapshot_tree(hs_b["home"])
            ssh_log = tmp_path / "ssh-calls.jsonl"

            data_dir = tmp_path / "data"
            ssh_dir = tmp_path / "ssh_dir"
            shim_dir = tmp_path / "shim_bin"
            profile_dir = tmp_path / "chrome-profile"
            for d in (data_dir, ssh_dir, shim_dir, profile_dir):
                d.mkdir()

            port_a, port_b = (self._start_mock_ssh_listener().port for _ in range(2))
            (ssh_dir / "config").write_text(
                "# >>> steam-frame (frame) >>>\n"
                "Host frame\n"
                "  HostName 127.0.0.1\n"
                f"  Port {port_a}\n"
                "  User steamos\n"
                "# <<< steam-frame (frame) <<<\n"
                "# >>> steam-frame (frame-b) >>>\n"
                "Host frame-b\n"
                "  HostName 127.0.0.1\n"
                f"  Port {port_b}\n"
                "  User steamos\n"
                "# <<< steam-frame (frame-b) <<<\n",
                encoding="utf-8",
            )

            ssh_shim = shim_dir / "ssh"
            ssh_shim.write_text(f"""#!{sys.executable}
import json, os, subprocess, sys, time
args = sys.argv[1:]
is_master = False
target_port = None
i = 0
while i < len(args):
    if args[i] == '-O':
        sys.exit(0)
    if args[i] == '-p' and i + 1 < len(args):
        target_port = args[i + 1]
        i += 2
        continue
    if args[i] in ('-o', '-F', '-i', '-l', '-S'):
        if args[i] == '-o' and i + 1 < len(args) and args[i + 1].lower().startswith('port='):
            target_port = args[i + 1].split('=', 1)[1]
        i += 2
        continue
    if args[i].startswith('-'):
        if 'M' in args[i] or 'N' in args[i]:
            is_master = True
        i += 1
        continue
    break
host_arg = args[i] if i < len(args) else ''
cmd_parts = args[i+1:]
if not cmd_parts:
    if is_master:
        try:
            time.sleep(600)
        except KeyboardInterrupt:
            pass
    sys.exit(0)
use_b = (target_port == {str(port_b)!r}) or (host_arg == 'frame-b')
hs_name = 'b' if use_b else 'a'
hs_home = {str(hs_b["home"])!r} if use_b else {str(hs_a["home"])!r}
hs_bin = {str(hs_b["bin"])!r} if use_b else {str(hs_a["bin"])!r}
hs_mid = {str(hs_b["etc"] / "machine-id")!r} if use_b else {str(hs_a["etc"] / "machine-id")!r}
cmd = ' '.join(cmd_parts) if len(cmd_parts) > 1 else cmd_parts[0]
stdin_data = sys.stdin.buffer.read() if not sys.stdin.isatty() else b''
is_full_probe = b'def _scan_lepton_compat():' in stdin_data
with open({str(ssh_log)!r}, 'a', encoding='utf-8') as lf:
    lf.write(json.dumps({{"hs": hs_name, "cmd": cmd[:120], "is_full_probe": is_full_probe}}) + '\\n')
if b'"/etc/machine-id"' in stdin_data:
    stdin_data = stdin_data.replace(b'"/etc/machine-id"', repr(hs_mid).encode())
if b'cef = _cef_probe()' in stdin_data:
    stdin_data = stdin_data.replace(b'cef = _cef_probe()', b'cef = {{"running": False}}')
env = dict(os.environ)
env['HOME'] = hs_home
env['PATH'] = hs_bin + os.pathsep + env.get('PATH', '')
p = subprocess.run(['bash', '-c', cmd], input=stdin_data, env=env, cwd=hs_home)
sys.exit(p.returncode)
""", encoding="utf-8")
            ssh_shim.chmod(0o755)

            port = _free_port()
            server_env = {
                **os.environ,
                "FRAME_ALIAS": "frame",
                "FRAME_CONTROL_DATA_DIR": str(data_dir),
                "FRAME_CONTROL_SSH_DIR": str(ssh_dir),
                "FRAME_CONTROL_TELEMETRY": "0",
                "FRAME_COMPAT_DB_URL": "http://127.0.0.1:9",
                "PYTHONDONTWRITEBYTECODE": "1",
                "PATH": str(shim_dir) + os.pathsep + os.environ.get("PATH", ""),
            }
            server_log = tempfile.TemporaryFile()
            chrome_log = (tmp_path / "chrome.log").open("w+", encoding="utf-8", errors="replace")
            srv = subprocess.Popen(
                [sys.executable, str(ROOT / "ui" / "server.py"), "--port", str(port)],
                env=server_env,
                stdout=server_log,
                stderr=subprocess.STDOUT,
            )
            chrome = None
            page = None
            try:
                srv_deadline = time.monotonic() + SLOW
                while time.monotonic() < srv_deadline:
                    if srv.poll() is not None:
                        server_log.seek(0)
                        raise RuntimeError("server exited early:\n" + server_log.read().decode(errors="replace"))
                    try:
                        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
                        conn.request("GET", "/")
                        if conn.getresponse().status == 200:
                            conn.close()
                            break
                        conn.close()
                    except OSError:
                        pass
                    time.sleep(0.05)

                # Wait until server connects to frame (Headset A) and import recommended apps via HTTP API
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
                conn.request("POST", "/api/imported", body=json.dumps({"action": "scan"}),
                             headers={"X-Frame-UI": "1", "Content-Type": "application/json"})
                r = conn.getresponse()
                scan_data = json.loads(r.read().decode("utf-8"))
                conn.close()
                self.assertEqual(r.status, 200, scan_data)
                heroic_id = next(c["id"] for c in scan_data["candidates"] if c["name"] == "Heroic Games")

                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
                conn.request("POST", "/api/imported",
                             body=json.dumps({"action": "import", "scan_token": scan_data["scan_token"], "ids": [heroic_id]}),
                             headers={"X-Frame-UI": "1", "Content-Type": "application/json"})
                r = conn.getresponse()
                imp_data = json.loads(r.read().decode("utf-8"))
                conn.close()
                self.assertEqual(r.status, 200, imp_data)

                # Launch Chrome DIRECTLY on #sideloaded (never visiting #apps!)
                chrome = subprocess.Popen(
                    [
                        BROWSER, "--headless", "--disable-gpu", "--no-first-run", "--no-default-browser-check",
                        "--disable-background-networking", "--disable-component-extensions-with-background-pages",
                        "--window-size=1280,900", "--remote-debugging-address=127.0.0.1", "--remote-debugging-port=0",
                        f"--user-data-dir={profile_dir}",
                        f"http://127.0.0.1:{port}/#sideloaded",
                    ],
                    stdout=chrome_log, stderr=chrome_log, start_new_session=True,
                )
                ws_url = None
                cdp_deadline = time.monotonic() + SLOW
                while time.monotonic() < cdp_deadline:
                    try:
                        active_port = (profile_dir / "DevToolsActivePort").read_text(encoding="utf-8").splitlines()[0]
                        conn = http.client.HTTPConnection("127.0.0.1", int(active_port), timeout=2)
                        conn.request("GET", "/json/list")
                        r = conn.getresponse()
                        if r.status == 200:
                            for t in json.loads(r.read()):
                                if t.get("type") == "page" and t.get("webSocketDebuggerUrl"):
                                    ws_url = t["webSocketDebuggerUrl"]
                                    break
                        conn.close()
                        if ws_url:
                            break
                    except (OSError, IndexError, ValueError):
                        pass
                    time.sleep(0.05)
                self.assertIsNotNone(ws_url, "Chrome CDP target did not appear")

                page = _CdpPage(ws_url)
                page.call("Page.enable")

                def switch_to(device):
                    """Switch as a person does. The server refuses while a list is still being read, and only then is it
                    asked again: a page that ignores the switch, or any other answer, fails the test."""
                    deadline = time.monotonic() + SLOW
                    while True:
                        said = page.eval(f"""(async () => {{
                            const real = window.fetch;
                            let answered;
                            const answer = new Promise(done => {{ answered = done; }});
                            window.fetch = async (url, options) => {{
                                const reply = await real(url, options);
                                if (url === '/api/devices' && options?.body && JSON.parse(options.body).action === 'use')
                                    answered(reply.ok ? '' : (await reply.clone().json()).error);
                                return reply;
                            }};
                            try {{
                                const sel = document.getElementById('devSel');
                                sel.value = {device!r};
                                sel.dispatchEvent(new Event('change', {{ bubbles: true }}));
                                return await Promise.race([answer,
                                    new Promise(done => setTimeout(done, 15000, 'the page asked for no switch, or got no answer'))]);
                            }} finally {{ window.fetch = real; }}
                        }})()""")
                        if not said:
                            return
                        self.assertRegex(said, "^Wait for what's running on ")
                        self.assertLess(time.monotonic(), deadline, said)
                        time.sleep(0.2)

                # 1. Direct open #sideloaded shows Heroic Games without visiting #apps
                page.wait_for(
                    "document.getElementById('sideloaded')?.hidden === false"
                    " && document.getElementById('importedShortcutsList')?.hidden === false"
                    " && document.getElementById('importedShortcutsList')?.textContent?.includes('Heroic Games')"
                )

                # 2. Full browser reload while staying on #sideloaded preserves Heroic Games!
                page.reload()
                page.wait_for(
                    "document.getElementById('sideloaded')?.hidden === false"
                    " && document.getElementById('importedShortcutsList')?.hidden === false"
                    " && document.getElementById('importedShortcutsList')?.textContent?.includes('Heroic Games')"
                )

                # 3. Wait for device selector with both headsets, then switch to Headset B while on #sideloaded
                page.wait_for(
                    "window.connDevice && [...document.querySelectorAll('#devSel option')].some(o => o.value === window.connDevice)"
                    " && document.querySelectorAll('#devSel option').length >= 2"
                )
                dev_a_id = page.eval(
                    "([...document.querySelectorAll('#devSel option')].find(o => o.textContent.trim() === 'Steam Frame') || {}).value"
                )
                dev_b_id = page.eval(
                    "([...document.querySelectorAll('#devSel option')].find(o => o.textContent.trim() === 'frame-b') || {}).value"
                )
                self.assertTrue(dev_a_id and dev_b_id and dev_a_id != dev_b_id, (dev_a_id, dev_b_id))
                ssh_log.write_text("", encoding="utf-8")
                switch_to(dev_b_id)
                page.wait_for(
                    f"window.connDevice === {dev_b_id!r}"
                    " && window.frameConnectionUI?.link?.s?.phase === 'connected'"
                    " && document.getElementById('importedShortcutsList')?.hidden === true"
                    " && document.querySelector('#titleList') && !document.querySelector('#titleList').textContent.includes('Waiting for')"
                )
                time.sleep(0.4)
                calls_b = [json.loads(l) for l in ssh_log.read_text(encoding="utf-8").splitlines() if l.strip()]
                full_b = [c for c in calls_b if c["hs"] == "b" and c["is_full_probe"]]
                self.assertEqual(full_b, [], f"Headset B (0 imports) ran full discovery on switch: {calls_b}")

                # 4. Switch BACK to Headset A while staying on #sideloaded -> Heroic Games reappears!
                page.wait_for(f"window.frameConnectionUI?.dv?.list?.some(d => d.id === {dev_a_id!r} && !d.active)")
                switch_to(dev_a_id)
                page.wait_for(
                    f"window.connDevice === {dev_a_id!r}"
                    " && window.frameConnectionUI?.link?.s?.phase === 'connected'"
                    " && document.getElementById('importedShortcutsList')?.hidden === false"
                    " && document.getElementById('importedShortcutsList')?.textContent?.includes('Heroic Games')"
                )

                # 5. Now visit #apps -> normal Android apps + imported apps still render cleanly
                page.eval("location.hash = '#apps'")
                page.wait_for(
                    "document.querySelector('#andApps')?.textContent?.includes('FC Managed App')"
                    " && document.querySelector('#andApps')?.textContent?.includes('Heroic Games')"
                )

                self.assertEqual(before_a, snapshot_tree(hs_a["home"]))
                self.assertEqual(before_b, snapshot_tree(hs_b["home"]))
            finally:
                if page:
                    page.close()
                if chrome:
                    try:
                        os.killpg(chrome.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    chrome.wait(timeout=5)
                    wait_browser_group(chrome.pid)
                srv.terminate()
                srv.wait(timeout=10)
                server_log.close()
                chrome_log.close()


if __name__ == "__main__":
    unittest.main()
