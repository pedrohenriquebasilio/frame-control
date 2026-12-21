"""Windows-only paths, faked on any OS: ~/.ssh/config's ACL and link-local IPv6 zones.

Run: python3 -m unittest discover -s tests
"""
import sandbox  # noqa: F401  (first: keeps tests off real data and services)
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "ui"))

import frame_host  # noqa: E402
import frame_devices as fd  # noqa: E402

REFUSED = ("Bad permissions. Try removing permissions for user: UNKNOWN\\UNKNOWN (S-1-5-21-1-2-3-1000) "
           "on file C:/Users/bob/.ssh/config.\r\nBad owner or permissions on C:\\Users\\bob/.ssh/config\r\n")


def ran(*results):
    """subprocess.run stand-in answering whoami, then icacls."""
    calls = []

    def run(argv, **kw):
        calls.append(argv)
        return results[len(calls) - 1]
    return run, calls


class MakePrivate(unittest.TestCase):
    def test_windows_sets_owner_only_acl_by_sid(self):
        run, calls = ran(subprocess.CompletedProcess([], 0, '"desktop\\björn","S-1-5-21-9-8-7-1001"\r\n'.encode("cp850")),
                         subprocess.CompletedProcess([], 0))
        with mock.patch.object(frame_host, "WINDOWS", True), mock.patch.object(frame_host.subprocess, "run", run):
            self.assertTrue(frame_host.make_private(Path("C:/x/config")))
        self.assertEqual(calls[1][1:], [str(Path("C:/x/config")), "/inheritance:r", "/grant:r",
                                        "*S-1-5-21-9-8-7-1001:F", "*S-1-5-18:F", "*S-1-5-32-544:F"])

    def test_windows_falls_back_to_username_and_reports_failure(self):
        run, calls = ran(subprocess.CompletedProcess([], 1, b""), subprocess.CompletedProcess([], 5))
        with mock.patch.object(frame_host, "WINDOWS", True), mock.patch.object(frame_host.subprocess, "run", run), \
                mock.patch.dict(os.environ, {"USERNAME": "bob"}):
            self.assertFalse(frame_host.make_private(Path("config")))
        self.assertIn("bob:F", calls[1])

    @unittest.skipIf(os.name == "nt", "POSIX modes")
    def test_posix_chmods_600(self):
        with tempfile.NamedTemporaryFile() as f:
            os.chmod(f.name, 0o644)
            self.assertTrue(frame_host.make_private(f.name))
            self.assertEqual(os.stat(f.name).st_mode & 0o777, 0o600)


class ConfigWrites(unittest.TestCase):
    def setUp(self):
        self.ssh = Path(tempfile.mkdtemp(prefix="frame-acl-"))
        self.addCleanup(shutil.rmtree, self.ssh, ignore_errors=True)
        self.config = self.ssh / "config"

    def test_devices_and_connect_writes_make_the_file_private(self):
        import frame_connect as fc
        self.config.write_text("Host other\n  User me\n", encoding="utf-8")
        with mock.patch.object(frame_host, "make_private", return_value=True) as private, \
                mock.patch.object(fc, "SSH_DIR", self.ssh), mock.patch.object(fc, "CONFIG", self.config):
            fc.write_config("10.0.0.5")
            self.assertTrue(fd.repair_permissions(self.config))
            fd.rewrite_block("frame", path=self.config, user="deck")
        self.assertEqual(private.call_count, 3)
        self.assertIn("User deck", self.config.read_text(encoding="utf-8"))
        self.assertTrue(all(Path(c.args[0]).parent == self.ssh for c in private.call_args_list))
        self.assertIn("Host other", self.config.read_text(encoding="utf-8"))

    def test_setup_runs_isolated_as_the_app_starts_it(self):
        r = subprocess.run([sys.executable, "-I", "-B", str(ROOT / "ui" / "frame_connect.py"), "--help"],
                           capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=30)
        self.assertNotIn("ModuleNotFoundError", r.stderr)
        self.assertIn("frame_connect.py", r.stdout + r.stderr)

    def test_repair_keeps_the_bytes_and_skips_a_missing_file(self):
        self.assertFalse(fd.repair_permissions(self.config))
        data = "# caf\xe9 (ANSI, not UTF-8)\r\nHost a\r\n".encode("cp1252")
        self.config.write_bytes(data)
        with mock.patch.object(frame_host, "make_private", return_value=True):
            self.assertTrue(fd.repair_permissions(self.config))
        self.assertEqual(self.config.read_bytes(), data)

    def test_repair_fails_without_the_acl_and_leaves_the_file(self):
        self.config.write_bytes(b"Host a\n")
        before = self.config.stat().st_ino
        with mock.patch.object(frame_host, "make_private", return_value=False):
            self.assertFalse(fd.repair_permissions(self.config))
        self.assertEqual((self.config.read_bytes(), self.config.stat().st_ino), (b"Host a\n", before))
        self.assertEqual(sorted(f.name for f in self.ssh.iterdir()), ["config", fd.LOCK_NAME])


class ServerRepair(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import server
        cls.server = server

    def setUp(self):
        self.ssh = Path(tempfile.mkdtemp(prefix="frame-acl-"))
        self.addCleanup(shutil.rmtree, self.ssh, ignore_errors=True)
        (self.ssh / "config").write_text("Host a\n", encoding="utf-8")
        patches = [mock.patch.dict(os.environ, {"FRAME_CONTROL_SSH_DIR": str(self.ssh)}),
                   mock.patch.object(frame_host, "WINDOWS", True),
                   mock.patch.object(self.server, "_config_repaired", False)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def test_repairs_the_refused_config_once(self):
        with mock.patch.object(fd, "repair_permissions", return_value=True) as repair:
            self.assertTrue(self.server.repair_ssh_config(REFUSED))
            self.assertFalse(self.server.repair_ssh_config(REFUSED))
        repair.assert_called_once()

    def test_leaves_other_files_and_errors_alone(self):
        key = REFUSED.replace(".ssh/config", ".ssh/id_ed25519_frame")
        with mock.patch.object(fd, "repair_permissions") as repair:
            self.assertFalse(self.server.repair_ssh_config(key))
            self.assertFalse(self.server.repair_ssh_config("ssh: connect to host frame port 22: timed out"))
            with mock.patch.object(frame_host, "WINDOWS", False):
                self.assertFalse(self.server.repair_ssh_config(REFUSED))
        repair.assert_not_called()

    def test_ssh_retries_after_repairing(self):
        results = iter([subprocess.CompletedProcess([], 255, "", REFUSED), subprocess.CompletedProcess([], 0, "ok", "")])
        with mock.patch.object(frame_host, "run_ssh", lambda *a, **k: next(results)), \
                mock.patch.object(fd, "repair_permissions", return_value=True), \
                mock.patch.object(self.server, "LINK", None):
            self.assertEqual(self.server.ssh("true"), "ok")

    def test_safe_ssh_retries_one_pending_socket_failure(self):
        pending = "close - IO is still pending on closed socket. read:1, write:0, io:000001\n"
        results = [subprocess.CompletedProcess([], 255, "", pending),
                   subprocess.CompletedProcess([], 0, "ok", "")]
        with mock.patch.object(frame_host, "run_ssh", side_effect=results) as run, \
                mock.patch.object(self.server, "LINK", None):
            self.assertEqual(self.server.ssh("true", retry=True), "ok")
        self.assertEqual(run.call_count, 2)

    def test_safe_retry_reconnects_the_selected_route(self):
        dropped = subprocess.CompletedProcess([], 1, "", "client_loop: send disconnect: Connection reset\n")
        copied = subprocess.CompletedProcess([], 0, "ok", "")
        link = mock.Mock(gen=7)
        address = ["HostName=old"]
        # Reconnecting picked a new address for the same headset: the retry must use it.
        with mock.patch.object(frame_host, "run_ssh", side_effect=[dropped, copied]) as run, \
                mock.patch.object(self.server, "LINK", link), \
                mock.patch.object(self.server, "ensure_master",
                                  side_effect=lambda: address.__setitem__(0, "HostName=new")) as ensure:
            result = self.server._run_retryable_ssh(lambda: ["scp", address[0]])
        self.assertIs(result, copied)
        link.lost.assert_called_once_with(dropped.stderr, 7)
        ensure.assert_called_once()
        self.assertEqual([c.args[0] for c in run.call_args_list], [["scp", "HostName=old"], ["scp", "HostName=new"]])

    def test_safe_retry_never_goes_to_another_headset(self):
        dropped = subprocess.CompletedProcess([], 1, "", "client_loop: send disconnect: Connection reset\n")
        with mock.patch.object(frame_host, "run_ssh", return_value=dropped) as run, \
                mock.patch.object(self.server, "LINK", mock.Mock(gen=7)), \
                mock.patch.object(self.server, "FRAME", "frame-a"), \
                mock.patch.object(self.server, "ensure_master",
                                  side_effect=lambda: setattr(self.server, "FRAME", "frame-b")):
            result = self.server._run_retryable_ssh(lambda: ["scp", self.server.FRAME])
        self.assertIs(result, dropped)
        run.assert_called_once()

    def test_ordinary_ssh_does_not_retry_pending_socket_failure(self):
        pending = subprocess.CompletedProcess([], 255, "", "close - IO is still pending on closed socket. "
                                                               "read:1, write:0, io:000001\n")
        with mock.patch.object(frame_host, "run_ssh", return_value=pending) as run, \
                mock.patch.object(self.server, "LINK", None), \
                self.assertRaises(self.server.Failure) as caught:
            self.server.ssh("may-change-state")
        run.assert_called_once()
        body, status = self.server.error_body(str(caught.exception))
        self.assertEqual(status, 503)
        self.assertEqual(body["error"], "The connection to the Frame dropped. Try again.")

    def test_only_panel_listing_uses_the_safe_retry(self):
        with mock.patch.object(self.server, "ssh", return_value='{"panels": []}') as ssh:
            self.assertEqual(self.server.panels_action({}), {"panels": []})
            self.assertTrue(ssh.call_args.kwargs["retry"])
            self.server.panels_action({"action": "focus", "key": "panel"})
            self.assertFalse(ssh.call_args.kwargs["retry"])


class LinkLocalZone(unittest.TestCase):
    """A .local name answering on fe80::: Windows' ssh needs fe80::1%12, not %wireless_32768."""

    def probe(self, windows):
        import frame_link as fl
        info = [(fl.socket.AF_INET6, fl.socket.SOCK_STREAM, 6, "", ("fe80::1", 22, 0, 12))]
        sock = mock.MagicMock()
        with mock.patch.object(frame_host, "WINDOWS", windows), \
                mock.patch.object(fl.socket, "getaddrinfo", return_value=info), \
                mock.patch.object(fl.socket, "socket", return_value=sock), \
                mock.patch.object(fl.socket, "if_indextoname", return_value="wireless_32768", create=True):
            return fl.probe("frame.local", 22)["ip"]

    def test_windows_uses_the_numeric_zone(self):
        self.assertEqual(self.probe(True), "fe80::1%12")

    def test_elsewhere_uses_the_interface_name(self):
        self.assertEqual(self.probe(False), "fe80::1%wireless_32768")


class WindowsArgvBudget(unittest.TestCase):
    """Keep every SSH remote command well below Windows' 32,767-char CreateProcessW limit."""

    BUDGET = 16384

    def _windows_cmdline_len(self, ssh_opts, remote_cmd):
        return len(subprocess.list2cmdline(["ssh", *ssh_opts, "frame", remote_cmd]))

    def test_ssh_remote_commands_stay_within_windows_argv_budget(self):
        import frame_android as android
        import frame_android_data as android_data
        import frame_backup as backup
        import frame_dictation as dictation
        import server
        import server_ssh

        # Realistic Windows HOST_OPTS generated by frame_link.Link.host_opts()
        # (longest typical case: IPv6 link-local with numeric zone + long Windows user path).
        windows_host_opts = [
            "-o", "StrictHostKeyChecking=yes",
            "-o", "HostName=fe80::1234:5678:9abc:def0%%12",
            "-o", "HostKeyAlias=frame-control-0123456789abcdef",
            "-o", r'UserKnownHostsFile="C:/Users/Administrator/AppData/Roaming/Frame Control/known_hosts/0123456789abcdef"',
            "-o", "HashKnownHosts=no",
            "-o", "User=deck",
            "-o", "Port=22",
        ]
        ssh_opts = [*server.SSH[1:], *windows_host_opts]
        backup_opts = [*android.SSH_OPTS, *windows_host_opts]
        self.assertGreater(len(subprocess.list2cmdline(["ssh", *windows_host_opts, "frame"])), 200)

        commands = [
            ("frame_backup plan (stdin)", backup_opts, backup.remote_command("plan", via_stdin=True)),
            ("frame_backup pack (stdin)", backup_opts, backup.remote_command("pack", "saves:1234", via_stdin=True)),
            ("frame_backup session (stdin)", backup_opts, backup.remote_command("session", via_stdin=True)),
            ("frame_backup check (bootstrap)", backup_opts, backup.remote_command("check")),
            ("frame_backup restore (bootstrap)", backup_opts,
             backup.remote_command("restore", "saves:1234", "20261207-120000")),
            ("reviewed restore", backup_opts,
             backup.remote_command("restore", "saves:1234", "20261207-120000", "a" * 64, "b" * 64)),
            ("reviewed Android restore", backup_opts,
             backup._private_command({"id": "android:com.example.game", "instance": 1}, "a" * 64, "b" * 64)),
            ("InputAgent.command()", ssh_opts,
             server.InputAgent().command("/home/deck/.local/share/frame-control/kdeconnect/incoming/0123456789abcdef")),
            ("TouchAgent.command()", ssh_opts, server.TouchAgent().command()),
            ("frame_android_data backup", backup_opts,
             android_data._data_command("backup", {"package": "com.example.game", "instance": 1})),
            ("frame_android_data restore", backup_opts,
             android_data._data_command("restore", {"package": "com.example.game", "instance": 1})),
        ]
        # Both dictation requests use a fixed bootstrap. Even a full draft
        # and the helper source must travel over stdin, outside the command line.
        self.addCleanup(dictation.reset)
        ssh = mock.Mock(side_effect=['{"identity":"field","target":"Notes"}', '"inserted"'])
        review = dictation.action({"action": "check"}, "frame", ssh)
        draft = "A" * 1000
        result = dictation.action({"action": "insert", "token": review["token"], "text": draft}, "frame", ssh)
        self.assertEqual(result, {"status": "inserted"})
        check, insert = ssh.call_args_list
        self.assertEqual(check.args[0], insert.args[0])
        self.assertNotIn(draft, insert.args[0])
        self.assertIn(draft, insert.kwargs["stdin"])
        commands.append(("frame_dictation check and insert", ssh_opts, insert.args[0]))

        part = '"$HOME"/Downloads/.frame-transfer-0123456789ab.part'
        name = "'" * 251 + ".bin"
        for replace in (False, True):
            with mock.patch.object(server, "ssh", return_value=name + "\n") as publish:
                server_ssh._publish_copy(part, "Downloads", name, 2**63 - 1, replace, None, mock.Mock())
            publish.assert_called_once()
            commands.append((f"publish download (replace={replace})", ssh_opts, publish.call_args.args[0]))
        for label, opts, remote_cmd in commands:
            with self.subTest(command=label):
                size = self._windows_cmdline_len(opts, remote_cmd)
                self.assertLess(size, self.BUDGET, f"{label} is {size} chars (budget {self.BUDGET})")

    def test_every_inline_python_dash_c_ssh_site_is_audited(self):
        """Fail if any ui/*.py introduces an un-audited inline `python3 -c` SSH command."""
        import re

        pattern = re.compile(r"python3(?:\s+-[A-Za-z]+)*\s+-c\b|'python3'\s*,\s*(?:'-[A-Za-z]+'\s*,\s*)*'-c'|\"python3\"\s*,\s*(?:\"-[A-Za-z]+\"\s*,\s*)*\"-c\"")
        audited_counts = {
            "frame_android_data.py": 1,
            "frame_backup.py": 1,
            "frame_backup_remote.py": 2,  # comments/docstrings only
            "frame_dictation.py": 1,
            "server.py": 1,
            "server_input.py": 2,
            "server_ssh.py": 1,
        }
        found = {}
        for path in sorted((ROOT / "ui").glob("*.py")):
            text = path.read_text(encoding="utf-8")
            matches = [i + 1 for i, line in enumerate(text.splitlines()) if pattern.search(line)]
            if matches:
                found[path.name] = matches
        found_counts = {name: len(lines) for name, lines in found.items()}
        self.assertEqual(
            found_counts,
            audited_counts,
            f"Inline python3 -c site counts changed ({found}): audit any new site in WindowsArgvBudget!",
        )


if __name__ == "__main__":
    unittest.main()
