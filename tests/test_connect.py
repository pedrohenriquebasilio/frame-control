"""Setup-script checks that need no headset: devkit pairing against a stub of Valve's
steamos-devkit-service, the ~/.ssh/config block, and the mDNS output parsers.

Run: python3 -m unittest discover -s tests
"""
import sandbox  # noqa: F401  (first: keeps tests off real data and services)
import json
import socket
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "ui"))

import frame_connect as fc  # noqa: E402

PUB = "ssh-rsa AAAAB3NzaC1yc2EAAAADAQABAAABgQC+/x= frame-control@old\n"


class StubDevkit(BaseHTTPRequestHandler):
    """Answers like steamos-devkit-service; `reply` picks the /register outcome."""
    reply = (200, b"Registered\n")
    replies = []  # if set, each /register takes the next one instead of `reply`
    properties = {"txtvers": 1, "login": "steamos", "settings": "{}", "devkit1": ["devkit-1"]}
    bodies = []

    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path == "/properties.json":
            self.send_response(200)
            self.send_header("Content-type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(self.properties).encode())
        else:
            self.send_response(404)
            self.end_headers()

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        StubDevkit.bodies.append((self.path, self.headers["Content-Type"], body))
        code, text = StubDevkit.replies.pop(0) if StubDevkit.replies else self.reply
        self.send_response(code)
        self.send_header("Content-type", "text/plain")
        self.end_headers()
        self.wfile.write(text)


class DevkitPairing(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), StubDevkit)
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        StubDevkit.reply = (200, b"Registered\n")
        StubDevkit.bodies = []
        StubDevkit.replies = []
        self.said = []
        self._say, fc.say = fc.say, self.said.append

    def tearDown(self):
        fc.say = self._say

    def test_register_body(self):
        body = fc.register_body(PUB, "frame-control@mac")
        self.assertEqual(body, "ssh-rsa AAAAB3NzaC1yc2EAAAADAQABAAABgQC+/x= frame-control@mac "
                               "900b919520e4cf601998a71eec318fec\n")
        # approve-ssh-key shows split(' ')[2] as the key name.
        self.assertEqual(body.split(" ")[2], "frame-control@mac")
        with self.assertRaises(ValueError):
            fc.register_body("ssh-ed25519 AAAAC3Nz x", "c")

    def test_key_comment_is_one_word(self):
        self.assertEqual(fc.key_comment("Alex's MacBook Pro.local"), "frame-control@Alex-s-MacBook-Pro")
        self.assertEqual(fc.key_comment(""), "frame-control@computer")
        self.assertNotIn(" ", fc.key_comment(" a b\nc "))

    def test_parse_login(self):
        self.assertEqual(fc.parse_login(b'{"login": "steamos", "txtvers": 1}'), "steamos")
        for raw in (b'{"txtvers": 1}', b'{"login": "root"}', b'{"login": "x\\nHost *"}', b'{"login": 5}'):
            self.assertIsNone(fc.parse_login(raw), raw)
        for raw in (b"not json", b"[1]"):
            with self.assertRaises(ValueError):
                fc.parse_login(raw)

    def test_devkit_error(self):
        self.assertEqual(fc.devkit_error(403, b'{"error": "Steam is not running"}\n'), "Steam is not running")
        self.assertEqual(fc.devkit_error(500, b"install-ssh-key:\nboom"), "install-ssh-key:\nboom")
        self.assertEqual(fc.devkit_error(403, b""), "HTTP 403")

    def test_pair_ok(self):
        logins = []
        reason = fc.devkit_pair("127.0.0.1", PUB, "frame-control@test", self.port, logins.append)
        self.assertIsNone(reason)
        self.assertEqual(logins, ["steamos"])
        path, ctype, body = StubDevkit.bodies[0]
        self.assertEqual((path, ctype), ("/register", "text/plain"))
        self.assertEqual(body.decode(), fc.register_body(PUB, "frame-control@test"))
        self.assertTrue(any("Pair new host" in s for s in self.said))

    NOT_PAIRING = (403, b'{"error": "devkit approve-ssh-key: please put the Steam client in pairing mode: '
                        b'Settings -> Developer -> Pair new host"}')

    def test_pair_waits_for_pairing_mode(self):
        # The headset refuses until Steam is on "Pair new host", then prompts.
        StubDevkit.replies = [self.NOT_PAIRING, self.NOT_PAIRING, (200, b"Registered\n")]
        sleep, fc.time.sleep = fc.time.sleep, lambda s: None
        try:
            reason = fc.devkit_pair("127.0.0.1", PUB, "c", self.port)
        finally:
            fc.time.sleep = sleep
        self.assertIsNone(reason)
        self.assertEqual(len(StubDevkit.bodies), 3)

    def test_pair_gives_up_without_pairing_mode(self):
        StubDevkit.reply = self.NOT_PAIRING
        wait, fc.PAIRING_MODE_WAIT = fc.PAIRING_MODE_WAIT, 0
        try:
            reason = fc.devkit_pair("127.0.0.1", PUB, "c", self.port)
        finally:
            fc.PAIRING_MODE_WAIT = wait
        self.assertIn("pairing mode", reason)
        self.assertEqual(len(StubDevkit.bodies), 1)

    def test_pair_refused_falls_back(self):
        StubDevkit.reply = (403, b'{"error": "timeout - Steam did not respond to the pairing request"}')
        logins = []
        reason = fc.devkit_pair("127.0.0.1", PUB, "c", self.port, logins.append)
        self.assertIn("timeout - Steam did not respond", reason)
        # The login is still reported, so the password fallback uses the right user.
        self.assertEqual(logins, ["steamos"])

    def test_pair_without_service_falls_back(self):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            closed = s.getsockname()[1]
        logins = []
        reason = fc.devkit_pair("127.0.0.1", PUB, "c", closed, logins.append)
        self.assertIn("not reachable", reason)
        self.assertEqual((logins, StubDevkit.bodies), ([], []))

    def test_pair_times_out(self):
        # Accepts the connection but never answers, like a prompt nobody taps.
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            s.listen()
            ok, msg = fc.register("127.0.0.1", "x", s.getsockname()[1], timeout=0.5)
        self.assertFalse(ok)
        self.assertIn("no answer", msg)


class ConfigBlock(unittest.TestCase):
    def test_both_keys(self):
        block = fc.config_block("frame.local", 22, "steamos")
        self.assertEqual(block[0], fc.BEGIN)
        self.assertEqual(block[-1], fc.END)
        self.assertIn("  User steamos", block)
        self.assertNotIn("  Port 22", block)
        files = [line for line in block if line.startswith("  IdentityFile")]
        self.assertEqual(files, ["  IdentityFile ~/.ssh/id_ed25519_frame", "  IdentityFile ~/.ssh/id_rsa_frame_devkit"])
        self.assertIn("  IdentitiesOnly yes", block)
        self.assertEqual(block[-2], "Host *")
        self.assertIn("  Port 2222", fc.config_block("10.0.0.5", 2222))

    def test_write_config_replaces_block(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            saved = fc.SSH_DIR, fc.CONFIG
            fc.SSH_DIR, fc.CONFIG = Path(d), Path(d) / "config"
            try:
                fc.CONFIG.write_text("Host other\n  User me\n", encoding="utf-8")
                fc.write_config("frame.local")
                self.assertEqual(fc.configured_user(), "steamos")
                fc.write_config("10.0.0.5", 22, "deck")
                text = fc.CONFIG.read_text(encoding="utf-8")
                self.assertEqual(fc.configured_user(), "deck")  # not "me" from Host other
                self.assertEqual(fc.configured_host(), "10.0.0.5")
            finally:
                fc.SSH_DIR, fc.CONFIG = saved
        self.assertEqual(text.count(fc.BEGIN), 1)
        self.assertIn("HostName 10.0.0.5", text)
        self.assertIn("User deck", text)
        self.assertNotIn("frame.local", text)
        self.assertTrue(text.endswith("Host other\n  User me\n"))

    def test_configured_host_preserves_custom_port_on_reconnect(self):
        import tempfile
        from unittest import mock
        with tempfile.TemporaryDirectory() as d:
            saved = fc.SSH_DIR, fc.CONFIG
            fc.SSH_DIR, fc.CONFIG = Path(d), Path(d) / "config"
            try:
                fc.write_config("10.0.0.5", 2222, "deck")
                self.assertEqual(fc.configured_host(), "10.0.0.5:2222")
                seen = []
                with mock.patch.object(fc, "reachable", side_effect=lambda h, p: seen.append((h, p)) or (h, p) == ("10.0.0.5", 2222)), \
                        mock.patch.object(fc, "say"):
                    self.assertEqual(fc.pick_host(None), ("10.0.0.5", 2222))
                self.assertEqual(seen, [("10.0.0.5", 2222)])
            finally:
                fc.SSH_DIR, fc.CONFIG = saved

    def test_a_guessed_name_must_be_a_steamos_devkit_not_any_ssh_server(self):
        # #922: on a domain network whose DNS answers every name, "frame" reached a reverse-proxy
        # VM with SSH open, and the setup paired with it as if it were the headset.
        import io
        from unittest import mock

        def answers(body):
            def opener(url, timeout=None):
                if body is None:
                    raise ConnectionRefusedError(111, "refused")
                return io.BytesIO(body)
            return mock.patch.object(fc._opener, "open", side_effect=opener)

        said = []
        with mock.patch.object(fc, "configured_host", return_value=None), \
                mock.patch.object(fc, "reachable", return_value=True), \
                mock.patch.object(fc, "discover_devkit", return_value=[]), \
                mock.patch.object(fc, "say", side_effect=said.append):
            # Nothing on the devkit port, some other JSON service there, or a reply too deeply
            # nested to read: none of them is a Frame, and setup carries on to mDNS.
            for body in (None, b"{}", b'{"error": "not found"}', b"[]", b"[" * 30000 + b"]" * 30000):
                with self.subTest(body=body[:20] if body else body), answers(body):
                    said.clear()
                    self.assertIsNone(fc.pick_host(None))
                    self.assertTrue(any("no SteamOS devkit service there" in line for line in said), said)
                    self.assertTrue(any("asking mDNS" in line for line in said), said)
            with answers(None):
                # What was typed, or set up before, is still taken on SSH alone.
                self.assertEqual(fc.pick_host("192.168.1.169"), ("192.168.1.169", 22))
                with mock.patch.object(fc, "configured_host", return_value="10.0.0.5"):
                    self.assertEqual(fc.pick_host(None), ("10.0.0.5", 22))
            for login in (b'{"login": "steamos"}', b'{"login": "root"}'):  # root: several users, still a devkit
                with self.subTest(login=login), answers(login):
                    self.assertEqual(fc.pick_host(None), (fc.FRAME_ALIAS + ".local", 22))

    def test_pick_host_rejects_out_of_range_ports_without_crashing(self):
        from unittest import mock
        said = []
        with mock.patch.object(fc, "say", side_effect=said.append):
            for bad in ("127.0.0.1:0", "127.0.0.1:65536", "127.0.0.1:99999"):
                self.assertIsNone(fc.pick_host(bad), bad)
        self.assertEqual(len(said), 3)
        self.assertTrue(all("1-65535" in line for line in said))

    def test_write_config_cleans_tmp_file_on_oserror(self):
        import errno
        import tempfile
        from unittest import mock
        with tempfile.TemporaryDirectory() as d:
            saved = fc.SSH_DIR, fc.CONFIG
            fc.SSH_DIR, fc.CONFIG = Path(d), Path(d) / "config"
            try:
                with mock.patch.object(fc.os, "replace", side_effect=OSError(errno.ENOSPC, "no space")):
                    with self.assertRaises(OSError):
                        fc.write_config("10.0.0.5", 22, "steamos")
                leftovers = [p.name for p in Path(d).iterdir() if ".tmp" in p.name]
                self.assertEqual(leftovers, [])
            finally:
                fc.SSH_DIR, fc.CONFIG = saved


class MdnsParsers(unittest.TestCase):
    def test_dns_sd(self):
        browse = ("Browsing for _steamos-devkit._tcp\n"
                  "Timestamp     A/R    Flags  if Domain               Service Type         Instance Name\n"
                  "19:34:35.419  Add        3  15 local.               _steamos-devkit._tcp. frame\n"
                  "19:34:35.611  Add        2   1 local.               _steamos-devkit._tcp. frame\n"
                  "19:34:35.700  Add        2  15 local.               _steamos-devkit._tcp. My Frame\n"
                  "19:34:36.000  Rmv        0  15 local.               _steamos-devkit._tcp. gone\n")
        self.assertEqual(fc.parse_dns_sd_browse(browse), ["frame", "My Frame"])
        resolve = ("Lookup frame._steamos-devkit._tcp.local.\n"
                   "19:34:44.601  frame._steamos-devkit._tcp.local. can be reached at frame.local.:32000 (interface 15)\n")
        self.assertEqual(fc.parse_dns_sd_resolve(resolve), "frame.local")
        self.assertIsNone(fc.parse_dns_sd_resolve("Lookup frame\n"))

    def test_avahi(self):
        out = ('+;wlan0;IPv4;frame;_steamos-devkit._tcp;local\n'
               '=;wlan0;IPv6;frame;_steamos-devkit._tcp;local;frame.local;fe80::1;32000;"login=steamos"\n'
               '=;wlan0;IPv4;frame;_steamos-devkit._tcp;local;frame.local;192.168.1.50;32000;"login=steamos"\n')
        self.assertEqual(fc.parse_avahi(out), ["frame.local", "192.168.1.50"])


class Hardening(unittest.TestCase):
    def test_http_exception_and_corrupt_pub_fall_back_cleanly(self):
        import http.client
        from unittest import mock

        with mock.patch.object(fc._opener, "open", side_effect=http.client.BadStatusLine("bad")):
            ok, msg = fc.register("127.0.0.1", "body", 32000)
            self.assertFalse(ok)
            self.assertIn("no answer", msg)
            reason = fc.devkit_pair("127.0.0.1", PUB, "frame-control@test", 32000)
            self.assertIn("not reachable", reason)

        with mock.patch.object(fc, "fetch_login", return_value="steamos"), \
             mock.patch.object(fc, "say"):
            reason = fc.devkit_pair("127.0.0.1", "ssh-ed25519 AAAA bad", "frame-control@test", 32000)
            self.assertIn("ssh-rsa", reason)

    def test_ipv6_zone_escaped_in_devkit_url_and_ssh_config_round_trip(self):
        import tempfile
        self.assertEqual(fc.devkit_url("fe80::1%en0", 32000, "/register"),
                         "http://[fe80::1%25en0]:32000/register")
        block = fc.config_block("fe80::1%en0", 22, "steamos")
        self.assertIn("  HostName fe80::1%%en0", block)
        with tempfile.TemporaryDirectory() as d:
            saved = fc.SSH_DIR, fc.CONFIG
            fc.SSH_DIR, fc.CONFIG = Path(d), Path(d) / "config"
            try:
                fc.write_config("fe80::1%en0", 22, "steamos")
                self.assertEqual(fc.configured_host(), "fe80::1%en0")
            finally:
                fc.SSH_DIR, fc.CONFIG = saved

    def test_split_port_guards_non_ascii_digits_and_empty_host(self):
        self.assertEqual(fc.split_port("frame:²"), ("frame:²", 22))
        self.assertEqual(fc.split_port(":22"), (":22", 22))
        self.assertEqual(fc.split_port("10.0.0.5:2222"), ("10.0.0.5", 2222))

    def test_key_login_works_bounds_timeout_and_handles_ssh_errors(self):
        import subprocess
        from unittest import mock

        captured = {}

        def fake_run(cmd, **kwargs):
            captured.update(kwargs)
            return subprocess.CompletedProcess(cmd, 0)

        with mock.patch.object(fc.frame_host, "run_ssh", side_effect=fake_run):
            self.assertTrue(fc.key_login_works())
        self.assertIsNotNone(captured.get("timeout"))

        with mock.patch.object(fc.frame_host, "run_ssh", side_effect=subprocess.TimeoutExpired("ssh", 15)):
            self.assertFalse(fc.key_login_works())
        with mock.patch.object(fc.frame_host, "run_ssh", side_effect=FileNotFoundError("ssh")):
            self.assertFalse(fc.key_login_works())


class MacOSParityAndRecovery(unittest.TestCase):
    def test_discover_devkit_uses_macos_dns_sd_fallback_when_path_is_minimal(self):
        from unittest import mock
        browse = ("19:34:35.419  Add        3  15 local.               _steamos-devkit._tcp. frame\n")
        resolve = ("19:34:44.601  frame._steamos-devkit._tcp.local. can be reached at frame.local.:32000 (interface 15)\n")
        seen = []

        def fake_run_for(args, secs):
            seen.append(args)
            return browse if "-B" in args else resolve

        with mock.patch.object(fc.shutil, "which", return_value=None), \
             mock.patch.object(fc.frame_host, "MAC", True), \
             mock.patch.object(fc.os, "access", return_value=True), \
             mock.patch.object(fc, "run_for", side_effect=fake_run_for):
            self.assertEqual(fc.discover_devkit(), ["frame.local"])
        self.assertEqual(seen[0][0], "/usr/bin/dns-sd")
        self.assertEqual(seen[1][0], "/usr/bin/dns-sd")

    def test_config_lock_acquires_and_releases_posix_lock(self):
        import tempfile
        from unittest import mock
        if fc.os.name == "nt":
            self.skipTest("POSIX fcntl lock test")
        import fcntl
        calls = []
        with tempfile.TemporaryDirectory() as d:
            saved = fc.SSH_DIR
            fc.SSH_DIR = Path(d)
            try:
                with mock.patch.object(fcntl, "lockf", side_effect=lambda fh, op: calls.append(op)):
                    with fc.config_lock():
                        pass
            finally:
                fc.SSH_DIR = saved
        self.assertEqual(calls, [fcntl.LOCK_EX | fcntl.LOCK_NB, fcntl.LOCK_UN])

    def test_interactive_ip_retry_and_macos_local_network_hint(self):
        import tempfile
        from unittest import mock
        with tempfile.TemporaryDirectory() as d:
            saved = fc.SSH_DIR, fc.CONFIG, fc.KEY, fc.DEVKIT_KEY, fc.FRAME_ALIAS, fc.BEGIN, fc.END
            fc.SSH_DIR = Path(d)
            fc.CONFIG = Path(d) / "config"
            fc.KEY = Path(d) / "id_ed25519_frame"
            fc.DEVKIT_KEY = Path(d) / "id_rsa_frame_devkit"
            said = []
            try:
                # 1. Invalid / unreachable retry then valid IP reaches setup and succeeds.
                picks = [None, None, ("192.168.1.42", 22)]
                with mock.patch.object(fc, "pick_host", side_effect=picks) as pick, \
                     mock.patch.object(fc.frame_host, "MAC", True), \
                     mock.patch.object(fc, "say", side_effect=said.append), \
                     mock.patch("builtins.input", side_effect=["192.168.1.99", " 192.168.1.42 "]), \
                     mock.patch.object(fc, "make_key"), \
                     mock.patch.object(fc, "key_login_works", return_value=True):
                    rc = fc.main(["--alias", "frame-mac"])
                self.assertEqual(rc, 0)
                self.assertEqual([c.args[0] for c in pick.call_args_list], [None, "192.168.1.99", "192.168.1.42"])
                self.assertTrue(any("Local Network" in line for line in said))
                self.assertIn("HostName 192.168.1.42", fc.CONFIG.read_text(encoding="utf-8"))

                # 2. KeyboardInterrupt / empty input exits 1 cleanly without traceback.
                for exc_or_val in (KeyboardInterrupt(), EOFError(), "   "):
                    side = exc_or_val if isinstance(exc_or_val, BaseException) else [exc_or_val]
                    with mock.patch.object(fc, "pick_host", return_value=None), \
                         mock.patch.object(fc, "say"), \
                         mock.patch("builtins.input", side_effect=side):
                        self.assertEqual(fc.main([]), 1)
            finally:
                fc.SSH_DIR, fc.CONFIG, fc.KEY, fc.DEVKIT_KEY, fc.FRAME_ALIAS, fc.BEGIN, fc.END = saved

    def test_connect_sh_prompts_for_ip_and_avoids_broken_relative_command(self):
        import os
        import shutil
        import subprocess
        import tempfile
        script = ROOT / "scripts" / "connect.sh"
        bash = shutil.which("bash")
        if bash:
            chk = subprocess.run([bash, "-n", str(script)], capture_output=True, text=True)
            self.assertEqual(chk.returncode, 0, chk.stderr)
        zsh = shutil.which("zsh")
        if not zsh:
            self.skipTest("needs zsh to execute connect.sh")
        with tempfile.TemporaryDirectory() as tmp:
            bindir = Path(tmp) / "bin"
            bindir.mkdir()
            for tool in ("nc", "ssh", "dns-sd"):
                stub = bindir / tool
                stub.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
                stub.chmod(0o755)
            env = {**os.environ, "HOME": tmp, "PATH": f"{bindir}:{os.environ.get('PATH', '')}"}
            res = subprocess.run([zsh, str(script)], input="bad host!\n\n", capture_output=True, text=True,
                                 env=env, timeout=15)
            self.assertEqual(res.returncode, 1)
            self.assertIn("Type the Frame's IP address", res.stderr)
            self.assertIn("isn't a host name or IP address", res.stderr)
            self.assertNotIn("scripts/connect.sh 192.168.x.y", res.stderr)


if __name__ == "__main__":
    unittest.main()
