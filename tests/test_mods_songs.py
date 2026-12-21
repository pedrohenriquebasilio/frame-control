"""Offline Steam library, mod receipts and the complete on-Frame song helper."""
import sandbox  # noqa: F401
import base64
import json
import os
import shlex
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

import test_mods
import frame_mods as mods
import frame_songs as songs


def map_files():
    info = {"_version": "2.1.0", "_songName": "Test", "_songFilename": "Song.egg",
            "_coverImageFilename": "Cover.png", "_difficultyBeatmapSets": [{
                "_beatmapCharacteristicName": "Standard",
                "_difficultyBeatmaps": [{"_beatmapFilename": "Easy.dat"}]}]}
    return {"Info.dat": json.dumps(info), "Song.egg": b"OggS", "Cover.png": b"\x89PNG\r\n\x1a\n",
            "Easy.dat": '{"version":"3.0.0","colorNotes":[]}'}


def archive(files, links=()):
    return base64.b64encode(test_mods.zip_bytes(files, links)).decode()


class Ownership(unittest.TestCase):
    def test_live_steam_must_confirm_ownership_install_and_idle(self):
        import frame_steam
        with mock.patch.object(frame_steam, "Page") as page:
            client = page.return_value
            ready = dict(owned=True, installed=True, running=False, updating=False)
            for change in ({"owned": False}, {"installed": False}, {"running": None}, {"running": True},
                           {"updating": True}):
                client.eval.return_value = {**ready, **change}
                with self.subTest(change), self.assertRaises(mods.Fail):
                    mods.steam_check(620980, stopped=True)
            client.eval.return_value = ready
            mods.steam_check(620980, stopped=True)
            self.assertEqual(client.close.call_count, 6)


class SongFiles(test_mods.FakeLibrary):
    def setUp(self):
        super().setUp()
        self.root = self.steam / "steamapps/common/Beat Saber"
        self.levels = self.root / "Beat Saber_Data/CustomLevels"
        self.levels.mkdir(parents=True)
        (self.root / "Beat Saber.exe").write_bytes(test_mods.PE)
        (self.root / "Beat Saber_Data/stock").write_bytes(b"stock")
        (self.levels / "Mine").mkdir()
        (self.levels / "Mine/Info.dat").write_bytes(b"mine")
        self.manifest = self.steam / "steamapps/appmanifest_620980.acf"
        self.manifest.write_text(f'"appid" "620980" "buildid" "{mods.SONG_BUILD}" "StateFlags" "4" '
                                 '"installdir" "Beat Saber"')
        self.data = archive(map_files())

    def snapshot(self):
        return {p.relative_to(self.root): p.read_bytes() if p.is_file() else None for p in self.root.rglob("*")}

    def add(self):
        mods.song_action("import-song", mods.SONG_BUILD, self.data)
        return mods.status(620980)["songs"][0]["id"]

    def test_route_pipes_the_real_helper_and_round_trips_one_song(self):
        import server
        before = self.snapshot()
        home = self.steam.parents[2]

        def local_ssh(command, stdin, timeout):
            # Substitute only the Steam client and the system-wide flock location.
            stub = """
class Client:
    def eval(self, expression):
        return dict(installed=True, owned=True, running=False, updating=False)
    def close(self): pass
sys.modules['frame_steam'].Page = Client
LOCK = HOME / "mods.lock"
"""
            source, end = stdin.rsplit('if __name__', 1)
            proc = subprocess.run([sys.executable, *shlex.split(command)[1:]],
                                  input=source + stub + 'if __name__' + end,
                                  capture_output=True, text=True, timeout=timeout, env={**os.environ, "HOME": str(home)})
            if proc.returncode:
                raise server.Failure(proc.stdout or proc.stderr)
            return proc.stdout

        def request(action, **kw):
            return server.mods(dict(action=action, appid=620980, build=mods.SONG_BUILD, **kw))

        with mock.patch.object(server, "ssh", local_ssh):
            self.assertFalse(request("status")["blocked"])
            request("import-song", archive=self.data)
            with self.assertRaisesRegex(server.Failure, "already exists") as duplicate:
                request("import-song", archive=self.data)
            self.assertEqual(duplicate.exception.status, 400)
            row, = request("status")["songs"]
            self.assertEqual((row["name"], row["build"]), ("Test", mods.SONG_BUILD))
            self.assertEqual((self.levels / ("FC-" + row["id"]) / "Song.egg").read_bytes(), b"OggS")
            request("remove-song", id=row["id"])
            self.assertEqual(request("status")["songs"], [])
        self.assertEqual(before, self.snapshot())
        self.urlopen.assert_not_called()

    def test_duplicate_and_user_edits_preserved_then_recovery(self):
        before = self.snapshot()
        song = self.add()
        with self.assertRaisesRegex(ValueError, "already exists"):
            self.add()
        dest = self.levels / ("FC-" + song)
        original = (dest / "Song.egg").read_bytes()
        (dest / "Song.egg").write_bytes(b"mine")
        with self.assertRaisesRegex(ValueError, "changed"):
            mods.song_action("remove-song", mods.SONG_BUILD, song)
        self.assertEqual((dest / "Song.egg").read_bytes(), b"mine")
        (dest / "Song.egg").write_bytes(original)
        (dest / "link").symlink_to(self.levels / "Mine")
        with self.assertRaisesRegex(ValueError, "changed"):
            mods.song_action("remove-song", mods.SONG_BUILD, song)
        (dest / "link").unlink()
        self.manifest.write_text(self.manifest.read_text().replace(mods.SONG_BUILD, "777"))
        with self.assertRaisesRegex(mods.Fail, "only checked"):
            mods.song_action("import-song", "777", self.data)
        mods.song_action("remove-song", "777", song)
        self.assertEqual(before, self.snapshot())

    def test_rejects_invalid_or_unsafe_maps_before_writing(self):
        before = self.snapshot()
        bad = []
        for key in ("../Info.dat", "/abs.dat", "x\\Info.dat", "info.DAT", "mod.dll", "extra.dat", "a/b"):
            bad.append(archive({**map_files(), key: b"x"}))
        for key, data in [("Info.dat", "{}"), ("Easy.dat", "[]"), ("Song.egg", b"MZ"), ("Cover.png", b"bad"),
                          ("Easy.dat", '{"version":"3.0","colorNotes":[],"customData":{"requirements":["mod"]}}')]:
            bad.append(archive({**map_files(), key: data}))
        bad.extend([archive(map_files(), ["link.dat"]), "YWJj", archive({"Info.dat": map_files()["Info.dat"]})])
        for index, payload in enumerate(bad):
            with self.subTest(payload=index), self.assertRaises(ValueError):
                mods.song_action("import-song", mods.SONG_BUILD, payload)
        with mock.patch.object(songs, "MAX_EXPANDED", 10), self.assertRaisesRegex(ValueError, "24 MiB"):
            self.add()
        self.assertEqual(before, self.snapshot())
        self.assertFalse(mods.RECEIPTS.exists())

    def test_changed_build_running_unowned_and_linked_game_are_refused(self):
        with self.assertRaisesRegex(mods.Fail, "build changed"):
            mods.song_action("import-song", "333", self.data)
        self.running = 123
        with self.assertRaisesRegex(mods.Fail, "running"):
            self.add()
        self.running = None
        self.steam_check.side_effect = mods.Fail("not owned")
        with self.assertRaisesRegex(mods.Fail, "not owned"):
            self.add()
        self.steam_check.side_effect = None
        self.levels.rename(self.root / "elsewhere")
        self.levels.symlink_to(self.root / "elsewhere")
        with self.assertRaisesRegex(mods.Fail, "CustomLevels"):
            self.add()
        self.assertEqual([p.name for p in self.levels.iterdir()], ["Mine"])

    def test_missing_or_forged_receipt_and_folder_cannot_select_another_song(self):
        song = self.add()
        folder = self.levels / ("FC-" + song)
        receipt = mods.RECEIPTS / f"song-{song}.json"
        original = receipt.read_bytes()
        receipt.unlink()
        with self.assertRaisesRegex(ValueError, "No Frame Control receipt"):
            mods.song_action("remove-song", mods.SONG_BUILD, song)
        receipt.write_bytes(original)
        folder.rename(self.root / "saved")
        folder.symlink_to(self.levels / "Mine")
        with self.assertRaisesRegex(ValueError, "replaced"):
            mods.song_action("remove-song", mods.SONG_BUILD, song)
        self.assertEqual((self.levels / "Mine/Info.dat").read_bytes(), b"mine")
        self.assertTrue(receipt.exists())

    def test_publish_failure_and_late_game_start_leave_nothing(self):
        before = self.snapshot()
        self.steam_check.side_effect = [None, mods.Fail("running")]
        with self.assertRaisesRegex(mods.Fail, "running"):
            self.add()
        self.steam_check.side_effect = None
        with mock.patch.object(Path, "rename", side_effect=OSError("disk full")), self.assertRaises(OSError):
            self.add()
        self.assertEqual(before, self.snapshot())
        self.assertEqual(songs.records(mods.RECEIPTS), [])
        self.assertTrue(self.add())


class BuildChecks(test_mods.FakeLibrary):
    def test_build_drift_blocks_launch_before_steam_and_allows_removal(self):
        app = test_mods.APPID
        mods.install(app)
        result = mods.status(app)
        self.assertEqual(result["installedBuild"], "4226881")
        self.assertEqual(mods.read_receipt(app)["sources"][0]["sha256"], mods.UEVR["sha256"])
        manifest = self.steam / f"steamapps/appmanifest_{app}.acf"
        manifest.write_text(manifest.read_text().replace("4226881", "777"))
        self.assertIn("changed", mods.status(app)["blocked"])
        with mock.patch.object(mods.subprocess, "Popen") as launch, self.assertRaisesRegex(mods.Fail, "changed"):
            mods.start(app)
        launch.assert_not_called()
        mods.uninstall(app)
        with self.assertRaisesRegex(mods.Fail, "changed"):
            mods.install(app, "4226881")

    def test_edited_runtime_protected_and_old_version_shown(self):
        app = test_mods.APPID
        mods.install(app)
        receipt = mods.read_receipt(app)
        receipt.update(version="1.04")
        mods.receipt_path(app).write_text(json.dumps(receipt))
        self.assertEqual(mods.status(app)["version"], "1.04")
        with self.assertRaisesRegex(mods.Fail, "changed"):
            mods.start(app)
        extra = self.managed() / "uevr-1.05/custom.ini"
        extra.write_bytes(b"keep")
        with self.assertRaisesRegex(mods.Fail, "edits"):
            mods.uninstall(app)
        self.assertEqual(extra.read_bytes(), b"keep")
        extra.unlink()
        mods.uninstall(app)

    def test_legacy_receipt_cannot_launch_and_uninstall_saves_old_files(self):
        app = test_mods.APPID
        mods.install(app)
        receipt = mods.read_receipt(app)
        del receipt["build"], receipt["files"]
        mods.receipt_path(app).write_text(json.dumps(receipt))
        extra = self.managed() / "uevr-1.05/mine"
        extra.write_text("keep")
        with self.assertRaisesRegex(mods.Fail, "older receipt"):
            mods.start(app)
        self.assertIn("saved", mods.uninstall(app)["message"])
        self.assertFalse(extra.exists())
        backup, = self.managed().glob("previous-uevr-*/uevr-1.05/mine")
        self.assertEqual(backup.read_text(), "keep")

    def test_non_windows_incomplete_build_and_conflicting_folder(self):
        app = test_mods.APPID
        exe = mods.shipping_exe(mods.game(app)["dir"])
        exe.write_bytes(b"MZ")
        with self.assertRaisesRegex(mods.Fail, "x64"):
            mods.install(app)
        exe.write_bytes(test_mods.PE)
        folder = self.managed() / "uevr-1.05"
        folder.mkdir(parents=True)
        with self.assertRaisesRegex(mods.Fail, "Existing files"):
            mods.install(app)
        manifest = self.steam / f"steamapps/appmanifest_{app}.acf"
        manifest.write_text(manifest.read_text().replace('"StateFlags" "4"', '"StateFlags" "6"'))
        with self.assertRaisesRegex(mods.Fail, "complete build"):
            mods.install(app)
        self.urlopen.assert_not_called()
