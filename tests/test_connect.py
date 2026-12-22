"""Setup-script checks that need no headset: devkit pairing against a stub of Valve's
steamos-devkit-service, the ~/.ssh/config block, and the mDNS output parsers.

Run: python3 -m unittest discover -s tests
"""
import sandbox  # noqa: F401  (first: keeps tests off real data and services)
import contextlib
import json
import socket
import struct
import sys
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "ui"))

import frame_connect as fc  # noqa: E402
import frame_mdns as fm  # noqa: E402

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
                mock.patch.object(fc, "port_open", return_value=True), \
                mock.patch.object(fc, "discover_devkit", return_value=[]), \
                mock.patch.object(fc, "scan_devkits", return_value=[]), \
                mock.patch.object(fc, "resolved_ips", return_value=[]), \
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
        self.assertEqual(fc.parse_avahi(out), [{"host": "frame.local", "ips": ["192.168.1.50"]}])

    def test_dns_sd_addresses(self):
        out = ("DATE: ---Mon 21 Dec 2026---\n"
               "Timestamp     A/R    Flags  if Hostname                               Address                                      TTL\n"
               "19:34:35.419  Add        2  15 frame.local.                           192.168.1.50                                 120\n"
               "19:34:35.420  Rmv        0  15 frame.local.                           192.168.1.51                                 120\n"
               "19:34:35.421  Add        2  15 other.local.                           192.168.1.52                                 120\n")
        self.assertEqual(fc.parse_dns_sd_addresses(out, "Frame.local"), ["192.168.1.50"])

    def test_advertised_addresses_are_checked(self):
        # A reply can say anything: nothing that isn't an address on the network is tried.
        self.assertEqual(fc.usable_ips(["fd00::5", "fe80::1", "127.0.0.1", "::1", "0.0.0.0", "224.0.0.251",
                                        "255.255.255.255", "::ffff:127.0.0.1", "nonsense", "192.168.1.50",
                                        "192.168.1.50"]), ["192.168.1.50", "fd00::5"])
        self.assertEqual(fc.services_from([("-oProxyCommand=x", ["192.168.1.50"]), ("bad name", [])]),
                         [{"host": None, "ips": ["192.168.1.50"]}])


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

        address = "19:34:45.000  Add        2  15 frame.local.   192.168.1.50   120\n"

        def fake_run_for(args, secs):
            seen.append(args)
            return browse if "-B" in args else resolve if "-L" in args else address

        with mock.patch.object(fc.shutil, "which", return_value=None), \
             mock.patch.object(fc.frame_host, "MAC", True), \
             mock.patch.object(fc.os, "access", return_value=True), \
             mock.patch.object(fc, "run_for", side_effect=fake_run_for):
            self.assertEqual(fc.discover_devkit(), [{"host": "frame.local", "ips": ["192.168.1.50"]}])
            # Only a hostname, which this computer may not be able to look up: ask for its IP.
            address = ""
            with mock.patch.object(fm, "resolve", return_value=["192.168.1.51"]) as resolved:
                self.assertEqual(fc.discover_devkit(), [{"host": "frame.local", "ips": ["192.168.1.51"]}])
            resolved.assert_called_once_with("frame.local")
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
            for tool in ("nc", "ssh", "dns-sd", "python3", "curl"):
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

    def run_connect_sh(self, stubs, config=None, pins=()):
        """connect.sh with every tool that finds or reaches a headset replaced, and config as the
        SSH config. -> (the address it chose or None, stderr). self.logins has the ssh and
        ssh-copy-id calls that would log in, self.config the SSH config afterwards."""
        import os
        import re
        import shutil
        import subprocess
        import tempfile
        zsh = shutil.which("zsh")
        if not zsh:
            self.skipTest("needs zsh to execute connect.sh")
        with tempfile.TemporaryDirectory() as tmp:
            bindir = Path(tmp) / "bin"
            bindir.mkdir()
            defaults = dict.fromkeys(("nc", "ssh", "dns-sd", "python3", "curl", "ssh-keyscan", "ssh-copy-id"), "exit 1")
            for tool, body in {**defaults, "ssh-keygen": "exit 1", **stubs}.items():
                log = f'[ "$1" = -G ] || echo "{tool} $*" >> "$HOME/logins"\n' if tool in ("ssh", "ssh-copy-id") else ""
                (bindir / tool).write_text(f"#!/bin/sh\n{log}{body}\n", encoding="utf-8")
                (bindir / tool).chmod(0o755)
            ssh_config = Path(tmp) / ".ssh" / "config"
            if config:
                ssh_config.parent.mkdir()
                ssh_config.write_text(config, encoding="utf-8")
            for name in pins:  # keys the app has saved
                (ssh_config.parent / "frame-control-hosts").mkdir(exist_ok=True)
                (ssh_config.parent / "frame-control-hosts" / name).touch()
            env = {**os.environ, "HOME": tmp, "FRAME_ALIAS": "frame",
                   "PATH": f"{bindir}:{os.environ.get('PATH', '')}"}
            res = subprocess.run([zsh, str(ROOT / "scripts" / "connect.sh")], input="\n", capture_output=True,
                                 text=True, env=env, timeout=60)
            logins = Path(tmp) / "logins"
            self.logins = logins.read_text(encoding="utf-8").splitlines() if logins.exists() else []
            self.config = ssh_config.read_text(encoding="utf-8") if ssh_config.exists() else None
            found = re.search(r"found: (\S+)", res.stdout)
            return found and found.group(1), res.stderr

    def test_connect_sh_uses_the_python_finder(self):
        found, _ = self.run_connect_sh({
            "python3": 'case "$*" in *--find*) echo 192.168.1.50;; esac'})
        self.assertEqual(found, "192.168.1.50")

    def test_connect_sh_saves_the_key_for_what_the_finder_found(self):
        config = "Host frame\n  HostName 10.0.0.5\n"
        away = {"ssh": '[ "$1" = -G ] && echo "hostname 10.0.0.5"; exit 1'}
        finder = 'echo "$*" >> "$HOME/finder"; case "$*" in *--find*) echo 192.168.1.50;; *--expect*) exit %d;; esac'
        # --find only looks, so the key must be held to that address before anything logs in.
        found, err = self.run_connect_sh({**away, "python3": finder % 0}, config)
        self.assertEqual(found, "192.168.1.50", err)
        found, err = self.run_connect_sh({**away, "python3": finder % 2}, config)
        self.assertIsNone(found)
        self.assertEqual((self.logins, self.config), ([], config))
        self.assertNotIn("Type the Frame's IP", err)

    # What the shell's own search sees: a headset whose name doesn't resolve, but whose IP answers.
    SHELL_FRAME = {
        "dns-sd": 'case "$1" in\n'
                  '-B) echo "1:0 Add 3 15 local. _steamos-devkit._tcp. frame";;\n'
                  '-L) echo "1:0 frame._steamos-devkit._tcp.local. can be reached at frame.local.:32000 (interface 15)";;\n'
                  '-G) echo "1:0 Add 2 15 frame.local. 192.168.1.50 120";;\nesac',
        "nc": 'case "$*" in *"192.168.1.50 22") exit 0;; esac; exit 1',
        "curl": """case "$*" in *//192.168.1.50:*) echo '{"login": "steamos"}';; *) exit 1;; esac""",
    }

    def test_connect_sh_without_python_uses_the_advertised_ip(self):
        found, err = self.run_connect_sh(self.SHELL_FRAME)
        self.assertEqual(found, "192.168.1.50", err)

    def test_connect_sh_without_python_refuses_another_headsets_key(self):
        saved = {**self.SHELL_FRAME,
                 "ssh": '[ "$1" = -G ] && echo "hostname 10.0.0.5"; exit 0',
                 "ssh-keygen": '[ "$1" = -F ] && echo "10.0.0.5 ssh-ed25519 AAAA"; exit 0'}
        config = "Host frame\n  HostName 10.0.0.5\n"
        found, err = self.run_connect_sh({**saved, "ssh-keyscan": 'echo "$3 ssh-ed25519 BBBB"'}, config)
        self.assertIsNone(found)
        self.assertIn("a different SSH key", err)
        self.assertEqual((self.logins, self.config), ([], config))
        found, err = self.run_connect_sh({**saved, "ssh-keyscan": 'echo "$3 ssh-ed25519 AAAA"'}, config)
        self.assertEqual(found, "192.168.1.50", err)
        self.assertTrue(self.logins)
        self.assertTrue(all("StrictHostKeyChecking=yes" in line for line in self.logins), self.logins)
        self.assertIn("HostName 192.168.1.50", self.config)

    def test_connect_sh_holds_the_configured_address_to_the_apps_key(self):
        config = "Host frame\n  HostName 192.168.1.50\n"
        base = {**self.SHELL_FRAME, "ssh": '[ "$1" = -G ] && echo "hostname 192.168.1.50"; exit 1'}
        # With Python, the finder saves the key first.
        python = ('case "$*" in *"--expect 192.168.1.50"*) touch "$HOME/expected";; esac; exit 0')
        known = '[ "$1" = -F ] && [ -e "$HOME/expected" ] && echo "192.168.1.50 ssh-ed25519 AAAA"; exit 0'
        found, err = self.run_connect_sh({**base, "python3": python, "ssh-keygen": known}, config)
        self.assertEqual(found, "192.168.1.50", err)
        self.assertTrue(self.logins)
        self.assertTrue(all("StrictHostKeyChecking=yes" in line for line in self.logins), self.logins)
        # It couldn't, or there's no Python to do it: nothing logs in, wherever the Frame answers.
        broken = {"python3": 'case "$*" in *--expect*) exit 2;; esac'}
        elsewhere = {"ssh": '[ "$1" = -G ] && echo "hostname 10.0.0.5"; exit 1'}
        for extra, pins in ((broken, ()), ({}, ("d1",)), (elsewhere, ("d1",))):
            with self.subTest(extra=extra):
                found, err = self.run_connect_sh({**base, **extra}, config, pins)
                self.assertIsNone(found)
                self.assertEqual((self.logins, self.config), ([], config))
                self.assertNotIn("Type the Frame's IP", err)
        self.assertIn("needs Python", err)

    def test_connect_sh_asks_about_a_key_nothing_has_saved(self):
        for saved, check in (("exit 1", "ask"), ("echo '192.168.1.50 ssh-ed25519 AAAA'", "yes")):
            with self.subTest(check):
                self.run_connect_sh({**self.SHELL_FRAME, "ssh-keygen": f'[ "$1" = -F ] || exit 0; {saved}'})
                copies = [line for line in self.logins if line.startswith("ssh-copy-id")]
                self.assertEqual(len(copies), 1, self.logins)
                self.assertIn(f"StrictHostKeyChecking={check} ", copies[0])

    def test_connect_sh_changes_nothing_when_the_python_finder_refuses(self):
        config = "Host frame\n  HostName 10.0.0.5\n"
        found, _ = self.run_connect_sh({
            **self.SHELL_FRAME, "python3": 'case "$*" in *--find*) exit 1;; esac',
            "ssh": '[ "$1" = -G ] && echo "hostname 10.0.0.5"; exit 0'}, config)
        self.assertIsNone(found)
        self.assertEqual((self.logins, self.config), ([], config))


def packet(*records, flags=0x8400, counts=None):
    """An mDNS reply holding (name, type, value) records, or bytes as they are."""
    def wire(name):
        return b"".join(bytes([len(x)]) + x.encode() for x in name.split(".")) + b"\0"
    out = struct.pack("!6H", 0, flags, 0, counts or len(records), 0, 0)
    for record in records:
        if isinstance(record, bytes):
            out += record
            continue
        name, kind, value = record
        data = (socket.inet_aton(value) if kind == fm.A else
                struct.pack("!3H", 0, 0, 32000) + wire(value) if kind == fm.SRV else wire(value))
        out += wire(name) + struct.pack("!HHIH", kind, 0x8001, 120, len(data)) + data
    return out


SERVICE = "_steamos-devkit._tcp.local"
ADVERT = [(SERVICE, fm.PTR, "frame." + SERVICE), ("frame." + SERVICE, fm.SRV, "frame.local"),
          ("frame.local", fm.A, "192.168.1.50")]


class PythonMdns(unittest.TestCase):
    def responder(self, *replies):
        """A responder on loopback that sends `replies` to each question. -> its address"""
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.bind(("127.0.0.1", 0))
        self.addCleanup(sock.close)
        group = sock.getsockname()

        def serve():
            while True:
                try:
                    data, sender = sock.recvfrom(9000)
                    if not data:
                        return
                    for reply in replies:
                        reply = reply(data) if callable(reply) else reply
                        if reply:
                            sock.sendto(reply, sender)
                except OSError:
                    return
        thread = threading.Thread(target=serve, daemon=True)
        thread.start()

        def stop():
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.sendto(b"", group)
            thread.join(2)
        self.addCleanup(stop)
        return group

    def browse(self, *replies, timeout=0.6):
        return fm.browse(fc.DEVKIT_SERVICE, timeout=timeout, group=self.responder(*replies), addresses=["127.0.0.1"])

    def test_finds_the_name_and_ip(self):
        self.assertEqual(self.browse(packet(*ADVERT)), [("frame.local", ["192.168.1.50"])])

    def test_asks_for_whatever_the_first_reply_left_out(self):
        def reply(query):
            name, offset = fm.read_name(query, 12)
            kind = struct.unpack_from("!H", query, offset)[0]
            return next((packet(r) for r in ADVERT if r[:2] == (".".join(name), kind)), None)
        self.assertEqual(self.browse(reply), [("frame.local", ["192.168.1.50"])])

    def test_resolves_a_name(self):
        group = self.responder(packet(ADVERT[2]))
        self.assertEqual(fm.resolve("Frame.local.", 0.5, group, ["127.0.0.1"]), ["192.168.1.50"])
        self.assertEqual(fm.resolve("frame.example.com", 0.5, group, ["127.0.0.1"]), [])

    def test_malformed_packets_are_ignored(self):
        header = struct.pack("!6H", 0, 0x8400, 0, 1, 0, 0)
        tail = struct.pack("!HHIH", fm.A, 1, 120, 4) + b"\x01\x02\x03\x04"
        bad = {
            "empty": b"",
            "short header": header[:7],
            "a name pointing at itself": header + b"\xc0\x0c" + tail,
            "two names pointing at each other": header + b"\xc0\x0e\xc0\x0c" + tail,
            "a label then a pointer back to it": header + b"\x01a\xc0\x0c" + tail,
            "a pointer past the end": header + b"\xff\xff" + tail,
            "half a pointer": header + b"\xc0",
            "a label past the end": header + b"\x3fabc",
            "an unknown label type": header + b"\x80" + tail,
            "a name without an end": header + b"\x01a" * 200 + tail,
            "a record past the end": header + b"\0" + struct.pack("!HHIH", fm.A, 1, 120, 400) + b"\x01",
            "many claimed records": packet(counts=65535),
            "an oversized packet": packet(*ADVERT) + b"\0" * fm.MAX_PACKET,
            "a query": packet(*ADVERT, flags=0),
        }
        for what, data in bad.items():
            with self.subTest(what):
                self.assertEqual(fm.read_reply(data), [])
        # They neither stop the search nor hide the headset that also answered.
        self.assertEqual(self.browse(*[b for b in bad.values() if b], packet(*ADVERT)),
                         [("frame.local", ["192.168.1.50"])])

    def test_records_before_a_broken_one_are_kept(self):
        self.assertEqual(len(fm.read_reply(packet(*ADVERT, b"\xc0\xff\xff"))), 3)

    def test_time_is_bounded_when_nobody_or_everybody_answers(self):
        flood = [packet((SERVICE, fm.PTR, f"x{i}." + SERVICE)) for i in range(64)]
        for replies in ((), flood):
            started = time.monotonic()
            self.assertEqual(self.browse(*replies, timeout=0.5), [])
            self.assertLess(time.monotonic() - started, 8)  # generous: a busy machine is slow too

    def test_a_reply_from_another_port_is_ignored(self):
        def elsewhere(query):
            return None
        group = self.responder(elsewhere)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as other:
            other.bind(("127.0.0.1", 0))
            real = fm._open_sockets

            def opened(addresses, to):
                socks = real(addresses, to)
                for s in socks:
                    other.sendto(packet(*ADVERT), s.getsockname())
                return socks
            with mock.patch.object(fm, "_open_sockets", side_effect=opened):
                self.assertEqual(fm.browse(fc.DEVKIT_SERVICE, 0.3, group, ["127.0.0.1"]), [])


FRAME = {"host": "frame.local", "ips": ["192.168.1.50"]}


class FindingTheFrame(unittest.TestCase):
    """docs/finding-the-frame.md, for setup in a terminal."""

    def find(self, services=(), ssh=(), names=None, devkits=(), scan=(), keys=(), last_ips=(), key_at=(),
             configured=None, port=22):
        """The address setup would use, when SSH answers on `port` at the `ssh` addresses."""
        self.said = []
        self.scans = mock.Mock(return_value=list(scan))
        names = names or {}
        with mock.patch.object(fc, "discover_devkit", return_value=list(services)), \
                mock.patch.object(fc, "port_open", side_effect=lambda h, p=22, timeout=3: p == port and h in ssh), \
                mock.patch.object(fc, "resolved_ips", side_effect=lambda h: names.get(h, [] if h[0].isalpha() else [h])), \
                mock.patch.object(fc, "is_devkit", side_effect=lambda h, *a, **k: h in devkits), \
                mock.patch.object(fc, "scan_devkits", self.scans), \
                mock.patch.object(fc, "paired_headset", return_value=(list(keys), list(last_ips))), \
                mock.patch.object(fc, "has_key", side_effect=lambda h, k, p=22: p == port and h in key_at), \
                mock.patch.object(fc, "configured_host", return_value=configured), \
                mock.patch.object(fc, "say", side_effect=self.said.append):
            found = fc.pick_host(None)
        if found:
            self.assertEqual(found[1], port)
        return found and found[0]

    def test_no_native_tools_asks_the_network_itself(self):
        with mock.patch.object(fc.shutil, "which", return_value=None), \
                mock.patch.object(fc.frame_host, "MAC", False), \
                mock.patch.object(fm, "browse", return_value=[("frame.local", ["192.168.1.50"])]) as browse:
            self.assertEqual(fc.discover_devkit(), [FRAME])
            browse.assert_called_once_with(fc.DEVKIT_SERVICE)
            with mock.patch.dict(fc.os.environ, {"FRAME_LOCAL": "1"}), \
                    mock.patch.object(fc, "port_open") as connect:
                self.assertEqual((fc.discover_devkit(), fc.scan_devkits()), ([], []))
                connect.assert_not_called()
            browse.assert_called_once()

    def test_name_fails_but_ip_answers(self):
        self.assertEqual(self.find([FRAME], ssh=["192.168.1.50"]), "192.168.1.50")
        self.scans.assert_not_called()

    def test_name_is_used_only_where_it_leads_to_the_advertised_ip(self):
        both = ["frame.local", "192.168.1.50"]
        self.assertEqual(self.find([FRAME], both, {"frame.local": ["192.168.1.50"]}), "frame.local")
        elsewhere = {"frame.local": ["10.0.0.9"]}
        self.assertEqual(self.find([FRAME], both, elsewhere, keys=["pin"], key_at=both), "192.168.1.50")
        # A first setup has no key to go by. Pairing decides, and without it the name comes first.
        self.assertEqual(self.find([FRAME], both, elsewhere, devkits=both[1:]), "192.168.1.50")
        self.assertEqual(self.find([FRAME], both, elsewhere), "frame.local")

    def test_scan_is_the_last_resort_and_needs_ssh(self):
        self.assertEqual(self.find(ssh=["frame.local"], devkits=["frame.local"], scan=["192.168.1.60"]), "frame.local")
        self.scans.assert_not_called()
        self.assertEqual(self.find(ssh=["192.168.1.60"], scan=["192.168.1.60"]), "192.168.1.60")
        paired = dict(keys=["pin"], key_at=["192.168.1.60"], configured="10.0.0.5")
        self.assertIsNone(self.find(scan=["192.168.1.60"], **paired))
        self.assertTrue(any("SSH isn't reachable" in line for line in self.said), self.said)

    def test_a_first_pairing_can_start_with_ssh_off(self):
        ip = "192.168.1.50"
        for args in (dict(services=[FRAME]), dict(scan=[ip])):
            self.assertEqual(self.find(**args, devkits=[ip]), ip)
            self.assertIsNone(self.find(**args, devkits=[ip], keys=["pin"], key_at=[ip]))
        self.assertEqual(self.find(devkits=["frame.local"]), "frame.local")

    def test_dead_adverts_are_checked_together(self):
        dead = [{"host": None, "ips": [f"10.0.{n}.{i}" for i in range(5)]} for n in range(8)]

        def port_open(host, port=22, timeout=3):
            time.sleep(0 if host == "192.168.1.50" else 0.2)
            return host == "192.168.1.50"
        with mock.patch.object(fc, "discover_devkit", return_value=[*dead, {"host": None, "ips": ["192.168.1.50"]}]), \
                mock.patch.object(fc, "port_open", side_effect=port_open), mock.patch.object(fc, "say"):
            started = time.monotonic()
            self.assertEqual(fc.advertised_headsets(True), [[("192.168.1.50", 22)]])
            self.assertLess(time.monotonic() - started, 6)  # one after another: 8 s

    def test_a_found_address_is_held_to_the_paired_key(self):
        # A key scan only shows that a host knows the Frame's public key. Every login there must
        # make it prove the private one, or a spoofed advert gets the password.
        import tempfile
        keys = [("ssh-ed25519", "AAAAC3NzaC1lZDI1NTE5AAAAIGFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFh")]
        with tempfile.TemporaryDirectory() as d, mock.patch.object(fc, "SSH_DIR", Path(d)), \
                mock.patch.object(fc, "CONFIG", Path(d) / "config"), mock.patch.object(fc, "say"), \
                mock.patch.object(fc, "paired_headset", return_value=(keys, [])):
            known = Path(d) / "known_hosts"
            known.write_text("other ssh-ed25519 AAAA", encoding="utf-8")  # no newline at the end
            self.assertEqual(fc.host_key_check("192.168.1.50"), "accept-new")
            for _ in range(2):
                self.assertTrue(fc.expect_paired("192.168.1.50", 22, "10.0.0.5"))
            self.assertEqual(known.read_text(encoding="utf-8").splitlines(),
                             ["other ssh-ed25519 AAAA", f"192.168.1.50 {' '.join(keys[0])}"])
            self.assertEqual(fc.host_key_check("192.168.1.50"), "yes")
            with mock.patch.object(fc, "pick_host", return_value=("192.168.1.50", 22)), \
                    mock.patch.object(fc, "make_key"), \
                    mock.patch.object(fc, "pair_with_devkit", return_value=("steamos", "off")), \
                    mock.patch.object(fc, "KEY", Path(d) / "key"), \
                    mock.patch.object(fc, "key_login_works", return_value=False), \
                    mock.patch("builtins.input", return_value="y"), \
                    mock.patch.object(fc.frame_host, "make_private", return_value=True), \
                    mock.patch.object(fc.subprocess, "run") as run:
                (Path(d) / "key.pub").write_text("ssh-ed25519 AAAA me", encoding="utf-8")
                run.return_value.returncode = 255
                # known_keys goes through frame_host.run_ssh, so `run` sees only the login.
                with mock.patch.object(fc, "known_keys", return_value=keys):
                    self.assertEqual(fc.main([]), 1)
            self.assertIn("StrictHostKeyChecking=yes", run.call_args.args[0])
            with mock.patch.object(fc, "expect_keys", side_effect=OSError("disk full")):
                self.assertFalse(fc.expect_paired("192.168.1.50", 22, None))

    def test_a_custom_ssh_port_survives_an_address_change(self):
        ip = "192.168.1.60"
        for paired in (dict(keys=["pin"], key_at=[ip, "frame.local"]), {}):
            for where in (dict(services=[{"host": None, "ips": [ip]}]), dict(scan=[ip]),
                          *([dict(last_ips=[ip])] if paired else [])):
                with self.subTest(paired=bool(paired), where=where):
                    self.assertEqual(self.find(**where, **paired, ssh=[ip], devkits=[ip],
                                               configured="192.168.1.50:2222", port=2222), ip)
            self.assertEqual(self.find(**paired, ssh=["frame.local"], devkits=["frame.local"],
                                       configured="192.168.1.50:2222", port=2222), "frame.local")
            # It may be back on the usual port, but a port nobody set up isn't tried.
            self.assertEqual(self.find([{"host": None, "ips": [ip]}], [ip], **paired,
                                       configured="192.168.1.50:2222"), ip)
            self.assertIsNone(self.find([{"host": None, "ips": [ip]}], [ip], **paired,
                                        configured="192.168.1.50", port=2222))

    def test_with_two_ports_open_the_paired_key_decides(self):
        ip = "192.168.1.60"
        with mock.patch.object(fc, "discover_devkit", return_value=[{"host": None, "ips": [ip]}]), \
                mock.patch.object(fc, "port_open", side_effect=lambda h, p=22, timeout=3: h == ip), \
                mock.patch.object(fc, "is_devkit", side_effect=lambda h, *a, **k: h == ip), \
                mock.patch.object(fc, "resolved_ips", side_effect=lambda h: [] if h[0].isalpha() else [h]), \
                mock.patch.object(fc, "scan_devkits", return_value=[]), \
                mock.patch.object(fc, "say"), \
                mock.patch.object(fc, "has_key", side_effect=lambda h, k, p=22: p == 22) as shown, \
                mock.patch.object(fc, "paired_headset", return_value=(["pin"], [])):
            self.assertEqual(fc.find_address("192.168.1.50:2222"), (ip, 22))
            self.assertEqual({c.args[2] for c in shown.call_args_list}, {22, 2222})
            with mock.patch.object(fc, "paired_headset", return_value=([], [])):
                self.assertEqual(fc.find_address("192.168.1.50:2222"), (ip, 2222))  # one Frame, not two

    def test_several_headsets_are_the_users_choice(self):
        two = [FRAME, {"host": "frame-2.local", "ips": ["192.168.1.51"]}]
        self.assertIsNone(self.find(two, ssh=["192.168.1.50", "192.168.1.51"]))
        self.assertTrue(any("192.168.1.50, 192.168.1.51" in line for line in self.said), self.said)
        self.assertEqual(self.find(two, ssh=["192.168.1.50", "192.168.1.51"], keys=["pin"],
                                   key_at=["192.168.1.51"]), "192.168.1.51")

    def test_a_first_pairing_starts_where_pairing_answers(self):
        """An old address that another computer now has must not win over the headset, whatever
        frame.local leads to. Neither may an address with only SSH open."""
        old, frame, name = "192.168.1.50", "192.168.1.60", "frame.local"

        def ad(*ips, host=None):
            return {"host": host, "ips": list(ips)}
        announced = {"both in one": [ad(old, frame)], "both in one, by name": [ad(old, frame, host=name)], "two headsets": [ad(old), ad(frame)],
                     "only the old one": [ad(old)], "only the headset": [ad(frame)], "nothing": []}
        for leads_to in (None, old, frame):
            for what, services in announced.items():
                for ssh_too in (True, False):
                    with self.subTest(frame_local=leads_to, announced=what, ssh_too=ssh_too):
                        names = {name: [leads_to]} if leads_to else {}
                        ssh = [old, *([frame] if ssh_too else []), *([name] if leads_to == old or leads_to == frame and ssh_too else [])]
                        found = self.find(services, ssh, names, devkits=[frame, *([name] if leads_to == frame else [])])
                        listed = [ip for service in services for ip in service["ips"]]
                        if frame in listed or leads_to == frame:
                            self.assertIn(found, (frame, name) if leads_to == frame else (frame,))
                        else:  # nothing else is known, so the password question names it
                            self.assertEqual(found, old if old in listed else None)
        # Neither is known to be the headset, or both are: the user says which.
        for devkits in ([], [old, frame]):
            self.assertIsNone(self.find([ad(old), ad(frame)], [old, frame], devkits=devkits))
            self.assertTrue(any(f"more than one Frame answers: {old}, {frame}." in line for line in self.said), self.said)

    def test_a_first_pairing_knows_one_headset_from_two(self):
        old, frame, other, name = "192.168.1.50", "192.168.1.60", "192.168.1.70", "frame.local"

        def ad(host, *ips):
            return {"host": host, "ips": list(ips)}
        # announced, what the name leads to, SSH answers at, pairing answers at -> the address, or None: it asks
        cases = {
            "its name only leads to a link-local address": ([ad(name, frame)], ["fe80::1%en0"], [], [name, frame], name),
            "heard on a second card without an address": ([ad(name, frame), ad(name)], ["fe80::1%en0"], [], [name, frame], name),
            "its name also leads to an old address": ([ad(None, old)], [frame, old], [old], [name], name),
            "the same, announced twice": ([ad(None, frame), ad("deck.local", frame)], [old, frame], [], [name, frame], name),
            "announced with an old address, no pairing": ([ad(name, old)], [frame], [name, old], [], name),
            "the same, and the old one is off": ([ad(name, old)], [frame], [name], [], name),
            "its name leads to another headset": ([ad(name, frame)], [other], [], [name, frame], None),
            "another headset's name leads there too": ([ad("deck.local", frame)], [other], [], [name, frame], None),
            "two old announcements, no pairing": ([ad(None, old), ad(name, old)], [frame, old], [name, old], [], None),
            "an IPv4 and an IPv6 address": ([ad(name, frame, "fd00::60")], [frame], [], [name, frame, "fd00::60"], name),
        }
        for what, (services, leads_to, ssh, devkits, expected) in cases.items():
            for services in (services, services[::-1]):
                with self.subTest(what, services=services):
                    self.assertEqual(self.find(services, ssh, {name: leads_to}, devkits=devkits), expected, self.said)

    def test_a_refused_address_is_not_kept_as_the_headset(self):
        """Another computer at an old address answers first. Its key is saved when ssh first connects,
        so an alias left on it would make the next run refuse the user's own headset."""
        import tempfile
        ours = [fc.BEGIN, "Host frame", "  HostName 192.168.1.60", "  User steamos", "Host *", fc.END]
        for before in ([], ours):
            for answer, arg, kept in (("", None, True), ("", "192.168.1.50", True), ("y", None, not before), ("y", "192.168.1.50", False)):
                with self.subTest(before=bool(before), answer=answer, arg=arg), tempfile.TemporaryDirectory() as d, \
                        mock.patch.object(fc, "SSH_DIR", Path(d)), mock.patch.object(fc, "CONFIG", Path(d) / "config"), \
                        mock.patch.object(fc, "KEY", Path(d) / "key"), mock.patch.object(fc, "make_key"), \
                        mock.patch.object(fc, "pick_host", return_value=("192.168.1.50", 22)), \
                        mock.patch.object(fc, "expect_paired", return_value=True), \
                        mock.patch.object(fc, "key_login_works", return_value=False), \
                        mock.patch.object(fc, "pair_with_devkit", return_value=("steamos", "off")), \
                        mock.patch.object(fc, "host_key_check", return_value="accept-new"), mock.patch.object(fc, "say"), \
                        mock.patch.object(fc.frame_host, "make_private", return_value=True), \
                        mock.patch("builtins.input", return_value=answer), mock.patch.object(fc.subprocess, "run") as run:
                    run.return_value.returncode = 255
                    (Path(d) / "key.pub").write_text("ssh-ed25519 AAAA me", encoding="utf-8")
                    other = ["Host nas", "  HostName 192.168.1.9"]
                    fc.CONFIG.write_text("\n".join([*before, *other]) + "\n", encoding="utf-8")
                    self.assertEqual(fc.main([arg] if arg else []), 1)
                    block, rest = fc.split_config()
                    self.assertEqual(rest, other)
                    self.assertEqual(block, before if kept else fc.config_block("192.168.1.50", 22, block[3].split()[1]))

    def test_the_password_is_only_sent_after_a_yes_to_that_address(self):
        import tempfile
        for host, port, shown in (("192.168.1.60", 22, "192.168.1.60"), ("fd00::60", 2222, "fd00::60 port 2222")):
            for answer in ("", "n", "no", "what", EOFError, KeyboardInterrupt, "y", " YES "):
                with self.subTest(host=host, answer=answer), tempfile.TemporaryDirectory() as d, \
                        mock.patch.object(fc, "SSH_DIR", Path(d)), mock.patch.object(fc, "CONFIG", Path(d) / "config"), \
                        mock.patch.object(fc, "KEY", Path(d) / "key"), mock.patch.object(fc, "make_key"), \
                        mock.patch.object(fc, "pick_host", return_value=(host, port)), \
                        mock.patch.object(fc, "expect_paired", return_value=True), \
                        mock.patch.object(fc, "key_login_works", return_value=False), \
                        mock.patch.object(fc, "pair_with_devkit", return_value=("deck", "off")), \
                        mock.patch.object(fc, "host_key_check", return_value="accept-new"), mock.patch.object(fc, "say"), \
                        mock.patch.object(fc.frame_host, "make_private", return_value=True), \
                        mock.patch("builtins.input", side_effect=[answer]) as asked, \
                        mock.patch.object(fc.subprocess, "run") as run:
                    (Path(d) / "key.pub").write_text("ssh-ed25519 AAAA me", encoding="utf-8")
                    run.return_value.returncode = 255
                    self.assertEqual(fc.main([]), 1)
                    self.assertEqual(asked.call_args.args[0], f"Send the Developer Mode password to deck at {shown}? "
                                     "Only if that's your Frame [y/N]: ")
                    self.assertEqual(run.called, answer in ("y", " YES "))
                    if run.called:
                        self.assertIn(f"deck@{host}", run.call_args.args[0])

    def test_a_paired_headset_is_only_accepted_with_its_key(self):
        args = dict(services=[FRAME], ssh=["192.168.1.50", "192.168.1.70"], keys=["pin"], configured="10.0.0.5")
        self.assertIsNone(self.find(**args))
        self.assertTrue(any("a different SSH key" in line for line in self.said), self.said)
        self.assertEqual(self.find(**args, key_at=["192.168.1.50"]), "192.168.1.50")
        self.assertEqual(self.find(**args, last_ips=["192.168.1.70"], key_at=["192.168.1.70"]), "192.168.1.70")

    def setup_paired(self, shown_key, argv=(), moved_by_app=False, damage=None, **patches):
        """main() for a headset paired at 10.0.0.5, when another address shows shown_key.
        moved_by_app: the app has since connected at that address, and moved the alias there.
        damage(home) then breaks something saved.
        -> (exit code, SSH config before, after, the ssh commands run)."""
        import os
        import tempfile
        import frame_devices
        import frame_link
        saved = "AAAAC3NzaC1lZDI1NTE5AAAAIGFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFh"
        self.said, logins = [], []

        def run(args, **kw):
            logins.append(args)
            return mock.Mock(returncode=255, stdout="", stderr="")
        shows = [("ssh-ed25519", frame_devices.fingerprint(shown_key or saved))]
        with tempfile.TemporaryDirectory() as d, contextlib.ExitStack() as stack:
            home = Path(d)
            (home / "known_hosts").write_text(f"10.0.0.5 ssh-ed25519 {saved}\n", encoding="utf-8")
            (home / "key.pub").write_text("ssh-ed25519 AAAA me", encoding="utf-8")
            replaced = {"SSH_DIR": home, "CONFIG": home / "config", "KEY": home / "key",
                        "make_key": mock.Mock(), "say": self.said.append,
                        "discover_devkit": lambda: [FRAME], "scan_devkits": lambda: [],
                        "resolved_ips": lambda h: [] if h[0].isalpha() else [h],
                        "is_devkit": lambda h, *a, **k: h == "192.168.1.50",
                        "port_open": lambda h, *a, **k: h == "192.168.1.50",
                        "pair_with_devkit": mock.Mock(return_value=("steamos", "refused")), **patches}
            for name, value in replaced.items():
                stack.enter_context(mock.patch.object(fc, name, value))
            stack.enter_context(mock.patch.object(
                frame_link, "matches_pinned_key", side_effect=lambda ip, port, pins: any(k in shows for k in pins)))
            stack.enter_context(mock.patch("builtins.input", side_effect=lambda text: "y" if "password" in text else ""))
            stack.enter_context(mock.patch.dict(
                os.environ, {"FRAME_CONTROL_SSH_DIR": d, "FRAME_CONTROL_DATA_DIR": str(home / "data")}))
            fc.write_config("10.0.0.5", 22, "steamos")
            if moved_by_app:
                registry = frame_devices.Registry()
                registry.sync_from_config()
                self.assertTrue(frame_devices.pinned(registry.by_alias(fc.FRAME_ALIAS)["id"]))
                # What frame_link does once a paired headset connects somewhere else.
                self.assertTrue(frame_devices.rewrite_block(fc.FRAME_ALIAS, hostname="192.168.1.50"))
                self.assertEqual(fc.host_key_check("192.168.1.50"), "accept-new")
            if damage:
                damage(home)
            before = fc.CONFIG.read_text(encoding="utf-8")
            real = fc.frame_host.run_ssh
            stack.enter_context(mock.patch.object(
                fc.frame_host, "run_ssh", side_effect=lambda a, **k: (real if a[0] == "ssh-keygen" else run)(a, **k)))
            # main()'s password login is the only caller of subprocess.run left.
            real_run = fc.subprocess.run
            stack.enter_context(mock.patch.object(
                fc.subprocess, "run", side_effect=lambda a, **k: (run if a[0] == "ssh" else real_run)(a, **k)))
            try:
                code = fc.main(list(argv))
            except SystemExit as e:
                code = e.code
            (home / "known_hosts").chmod(0o600)
            self.known = (home / "known_hosts").read_text(encoding="utf-8")
            return code, before, fc.CONFIG.read_text(encoding="utf-8"), logins

    def test_setup_leaves_the_alias_alone_for_another_headsets_key(self):
        other = "AAAAC3NzaC1lZDI1NTE5AAAAIGJiYmJiYmJiYmJiYmJiYmJiYmJiYmJiYmJiYmJiYmJi"
        code, before, after, logins = self.setup_paired(other)
        self.assertEqual((code, after, logins), (1, before, []))
        self.assertTrue(any("a different SSH key" in line for line in self.said), self.said)
        # The same run with the saved key goes on to log in, and only to that key.
        _, _, after, logins = self.setup_paired(None)
        self.assertIn("HostName 192.168.1.50", after)
        self.assertEqual(len(logins), 2)
        for args in logins:
            self.assertIn("StrictHostKeyChecking=yes", args)

    def test_setup_holds_an_address_the_app_moved_to_to_the_paired_key(self):
        for argv in ([], ["192.168.1.50"]):
            with self.subTest(argv=argv):
                _, _, _, logins = self.setup_paired(None, argv, moved_by_app=True)
                self.assertEqual(len(logins), 2)  # the key check, then the password
                for args in logins:
                    self.assertIn("StrictHostKeyChecking=yes", args)
                self.assertIn("192.168.1.50 ssh-ed25519 AAAAC3", self.known)

    def test_a_paired_headset_whose_key_is_lost_is_not_new(self):
        import os

        def pin(home):
            return next((home / "frame-control-hosts").iterdir())

        def locked(path):
            path.chmod(0)
            if os.access(path, os.R_OK):
                self.skipTest("this user can read any file")
        cases = {"pin deleted": lambda home: pin(home).unlink(),
                 "pin damaged": lambda home: pin(home).write_bytes(b"\xff\xfe"),
                 "device list damaged": lambda home: (home / "data" / "devices.json").write_text("{")}
        if os.name != "nt":
            cases["pin unreadable"] = lambda home: locked(pin(home))
            cases["known_hosts unreadable"] = lambda home: (pin(home).unlink(), locked(home / "known_hosts"))
        for name, damage in cases.items():
            # Still answering where the app moved it, or found there with the alias elsewhere.
            for away in (False, True):
                def broken(home, damage=damage, away=away):
                    if away:
                        fc.write_config("10.0.0.9", 22, "steamos")
                    damage(home)
                with self.subTest(name, away=away):
                    code, before, after, logins = self.setup_paired(None, moved_by_app=True, damage=broken)
                    self.assertEqual((code, after, logins), (fc.KEY_PROBLEM, before, []))
                    self.assertTrue(any("SSH key saved for" in line for line in self.said), self.said)

    def test_setup_stops_when_the_saved_key_cannot_be_read(self):
        read = fc.known_keys
        failures = [fc.subprocess.TimeoutExpired("ssh-keygen", 5)]  # once: later reads work

        def known_keys(*args):
            if failures:
                raise failures.pop()
            return read(*args)
        code, before, after, logins = self.setup_paired(None, known_keys=known_keys)
        self.assertEqual((code, after, logins), (fc.KEY_PROBLEM, before, []))
        self.assertTrue(any("couldn't read the SSH key" in line for line in self.said), self.said)

    def test_scan_keeps_only_devkits_on_the_bounded_list(self):
        with mock.patch.object(fc.frame_network, "lan_ips", return_value=["192.168.1.9"]), \
                mock.patch.object(fc.frame_network, "gateway", return_value=("192.168.1.1", "en0")), \
                mock.patch.object(fc.frame_network, "neighbour_cache", return_value=""), \
                mock.patch.object(fc, "port_open", side_effect=lambda h, *a, **k: h in ("192.168.1.50", "192.168.1.51")) as opened, \
                mock.patch.object(fc, "is_devkit", side_effect=lambda h, *a, **k: h == "192.168.1.50"):
            self.assertEqual(fc.scan_devkits(), ["192.168.1.50"])
            self.assertLessEqual(opened.call_count, 254)
            self.assertTrue(all(c.args[0].startswith("192.168.1.") for c in opened.call_args_list))
            opened.reset_mock()
            for ips in ([], ["100.100.1.2"], ["8.8.8.8"]):  # none, Tailscale, public
                with mock.patch.object(fc.frame_network, "lan_ips", return_value=ips):
                    self.assertEqual(fc.scan_devkits(), [])
            opened.assert_not_called()

    def test_find_only_looks_and_expect_saves_the_key(self):
        import contextlib
        import io
        import tempfile
        old, new, key = "192.168.1.50", "192.168.1.60", ("ssh-ed25519", "AAAAC3NzaC1lZDI1NTE5AAAAIGFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFh")
        with tempfile.TemporaryDirectory() as d, mock.patch.object(fc, "SSH_DIR", Path(d)), \
                mock.patch.object(fc, "CONFIG", Path(d) / "config"), \
                mock.patch.object(fc, "paired_headset", return_value=([key], [])), \
                mock.patch.object(fc, "discover_devkit", return_value=[{"host": None, "ips": [new]}]), \
                mock.patch.object(fc, "port_open", side_effect=lambda h, *a, **k: h == new), \
                mock.patch.object(fc, "has_key", return_value=True), contextlib.redirect_stderr(io.StringIO()):
            fc.write_config(old)
            (Path(d) / "known_hosts").write_text(f"{old} {' '.join(key)}\n", encoding="utf-8")

            def folder():
                return {p.name: p.read_bytes() for p in Path(d).iterdir()}
            before, out = folder(), io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(fc.main(["--find"]), 0)
            self.assertEqual((out.getvalue(), folder()), (f"{new}\n", before))
            self.assertEqual(fc.main(["--expect", new]), 0)
            self.assertIn(f"{new} {' '.join(key)}", (Path(d) / "known_hosts").read_text(encoding="utf-8"))

    def test_find_prints_only_the_address(self):
        import contextlib
        import io
        for host, code in (("192.168.1.50", 0), (None, 1)):
            out, err = io.StringIO(), io.StringIO()

            def look(configured, ports):
                fc.say("  - looking")
                self.assertEqual(ports, (22,))  # all scripts/connect.sh can set up
                return host and (host, 22)
            with mock.patch.object(fc, "find_address", side_effect=look), \
                    mock.patch.object(fc, "configured_host", return_value=None), \
                    contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                self.assertEqual(fc.main(["--find"]), code)
            self.assertEqual(out.getvalue(), f"{host}\n" if host else "")
            self.assertIn("looking", err.getvalue())


if __name__ == "__main__":
    unittest.main()
