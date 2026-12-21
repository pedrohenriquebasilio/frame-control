"""Unit and HTTP integration tests for the in-app Setup Wizard (ui/frame_setup.py, ui/setup-wizard.js).

Run: python3 -m unittest discover -s tests -p "test_setup_wizard.py"
"""
import sandbox  # noqa: F401  (first: keeps tests off real data and services)
import http.client
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "ui"))

import frame_connect as fc  # noqa: E402
import frame_devices as fd  # noqa: E402
import frame_link
import frame_setup as fs  # noqa: E402


class StubDevkitHandler(BaseHTTPRequestHandler):
    reply = (200, b"Registered\n")
    replies = []
    properties = {"txtvers": 1, "login": "steamos", "settings": "{}", "devkit1": ["devkit-1"]}
    bodies = []

    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path == "/properties.json":
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(self.properties).encode())
        else:
            self.send_response(404)
            self.end_headers()

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or "0")
        body = self.rfile.read(length)
        StubDevkitHandler.bodies.append((self.path, self.headers.get("Content-Type"), body))
        code, text = StubDevkitHandler.replies.pop(0) if StubDevkitHandler.replies else self.reply
        self.send_response(code)
        self.send_header("Content-Type", "text/plain")
        self.end_headers()
        self.wfile.write(text)


class FakeLink:
    def __init__(self, reg):
        self.reg = reg
        self.session_alias = None
        self.override = None
        self.used = []
        self.kicked = []
        self.invalidated = 0
        self.gen = 0
        self.changed = 0

    def active_device(self):
        aid = self.reg.active()
        for d in self.reg.devices():
            if d["id"] == aid:
                return d
        return {"id": None, "alias": "frame", "none": True}

    def use(self, did, pairing=None):
        self.reg.set_active(did)
        self.gen += 1
        self.used.append(did)

    def kick(self, reason):
        self.kicked.append(reason)

    def invalidate(self, pairing=None):
        self.gen += 1
        self.invalidated += 1

    def devices_changed(self):
        self.changed += 1


class SetupValidationTests(unittest.TestCase):
    def test_validate_alias(self):
        self.assertEqual(fs.validate_alias(None), "frame")
        self.assertEqual(fs.validate_alias(""), "frame")
        self.assertEqual(fs.validate_alias("  frame-2 "), "frame-2")
        for bad in ("-bad", "a b", "a\nHost *", "a/b", 123, True, "a" * 65):
            with self.subTest(bad=bad):
                with self.assertRaises(fs.SetupError):
                    fs.validate_alias(bad)

    def test_validate_host_port(self):
        self.assertEqual(fs.validate_host_port("192.168.1.40"), ("192.168.1.40", 22))
        self.assertEqual(fs.validate_host_port("192.168.1.40:2222"), ("192.168.1.40", 2222))
        self.assertEqual(fs.validate_host_port("192.168.1.40", port="2200"), ("192.168.1.40", 2200))
        self.assertEqual(fs.validate_host_port("frame.local", port=22), ("frame.local", 22))
        self.assertEqual(fs.validate_host_port("fe80::1%en0"), ("fe80::1%en0", 22))
        self.assertEqual(fs.validate_host_port("[fe80::1]:2222"), ("fe80::1", 2222))
        for bad_host, bad_port in (
            ("", None),
            ("   ", None),
            (None, None),
            ("-oProxyCommand=evil", None),
            ("192.168.1.1\nHost *", None),
            ("bad host", None),
            ("192.168.1.1:0", None),
            ("192.168.1.1:99999", None),
            ("192.168.1.1:2222", 2200),
            ("192.168.1.1", True),
            ("192.168.1.1", 70000),
            ("[fe80::1", None),
            ("foo..bar", None),
        ):
            with self.subTest(host=bad_host, port=bad_port):
                with self.assertRaises(fs.SetupError):
                    fs.validate_host_port(bad_host, port=bad_port)

    def test_validate_user(self):
        self.assertIsNone(fs.validate_user(None))
        self.assertIsNone(fs.validate_user("  "))
        self.assertEqual(fs.validate_user("steamos"), "steamos")
        for bad in ("-bad", "bad user", "user\nHost *", 5):
            with self.assertRaises(fs.SetupError):
                fs.validate_user(bad)

    def test_non_finite_and_invalid_timeouts_rejected(self):
        for bad in (float("nan"), float("inf"), float("-inf"), -1, True, False, "2"):
            with self.subTest(bad=bad):
                with self.assertRaises(fs.SetupError):
                    fs.discover_headsets(timeout=bad)
                with self.assertRaises(fs.SetupError):
                    fs.probe_candidate("127.0.0.1", timeout=bad)
                with self.assertRaises(fs.SetupError):
                    fs.pair_devkit("127.0.0.1", register_timeout=bad)
                if bad != 0:
                    with self.assertRaises(fs.SetupError):
                        fs.pair_devkit("127.0.0.1", pairing_wait=bad)
                    with self.assertRaises(fs.SetupError):
                        fs.pair_devkit("127.0.0.1", poll_interval=bad)
                    with self.assertRaises(fs.SetupError):
                        fs.verify_key_login("frame", delay=bad)

    def test_resolve_ip_preserves_ipv6_scope_zone(self):
        fake_infos = [
            (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("fe80::1", 22, 0, 7)),
        ]
        with mock.patch.object(fs.socket, "getaddrinfo", return_value=fake_infos), \
             mock.patch.object(fs.frame_host, "WINDOWS", False), \
             mock.patch.object(fs.socket, "if_indextoname", return_value="en0"):
            self.assertEqual(fs._resolve_ip("fe80::1%en0", 22), "fe80::1%en0")

        # Falls back to numeric scope_id if if_indextoname fails or on Windows
        with mock.patch.object(fs.socket, "getaddrinfo", return_value=fake_infos), \
             mock.patch.object(fs.frame_host, "WINDOWS", True):
            self.assertEqual(fs._resolve_ip("fe80::1%7", 22), "fe80::1%7")

        # Preserves input %zone even when addr scope_id is 0
        fake_zero_scope = [
            (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("fe80::2", 22, 0, 0)),
        ]
        with mock.patch.object(fs.socket, "getaddrinfo", return_value=fake_zero_scope):
            self.assertEqual(fs._resolve_ip("fe80::2%wlan0", 22), "fe80::2%wlan0")


class SetupKeysAndConfigTests(unittest.TestCase):
    def test_ensure_keys_creates_and_reuses(self):
        with tempfile.TemporaryDirectory() as d:
            ssh_dir = Path(d)
            first = fs.ensure_keys(ssh_dir=ssh_dir, node="test-host")
            self.assertEqual(set(first["created"]), {fs.ED25519_KEY_NAME, fs.DEVKIT_KEY_NAME})
            self.assertTrue((ssh_dir / fs.ED25519_KEY_NAME).is_file())
            self.assertTrue((ssh_dir / f"{fs.DEVKIT_KEY_NAME}.pub").is_file())
            self.assertTrue(first["devkit_pub"].startswith("ssh-rsa "))
            self.assertEqual(first["comment"], "frame-control@test-host")
            priv_before = (ssh_dir / fs.DEVKIT_KEY_NAME).read_bytes()

            second = fs.ensure_keys(ssh_dir=ssh_dir, node="test-host")
            self.assertEqual(second["created"], [])
            self.assertEqual((ssh_dir / fs.DEVKIT_KEY_NAME).read_bytes(), priv_before)

    def test_ensure_keys_serializes_concurrent_calls(self):
        with tempfile.TemporaryDirectory() as d:
            ssh_dir = Path(d)
            results = []
            errors = []
            barrier = threading.Barrier(4)

            def worker():
                try:
                    barrier.wait()
                    results.append(fs.ensure_keys(ssh_dir=ssh_dir, node="race-host"))
                except Exception as exc:
                    errors.append(exc)

            threads = [threading.Thread(target=worker) for _ in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=30)
            self.assertEqual(errors, [])
            self.assertEqual(len(results), 4)
            pubs = {r["devkit_pub"] for r in results}
            self.assertEqual(len(pubs), 1)
            created_counts = sum(1 for r in results if r["created"])
            self.assertEqual(created_counts, 1)

    def test_write_managed_config_rejects_malformed_markers_without_truncating(self):
        cases = [
            ("missing_end", "# >>> steam-frame (frame) >>>\nHost frame\n  HostName 1.2.3.4\nHost work\n  HostName 10.1.2.3\n"),
            ("missing_begin", "Host work\n  HostName 10.1.2.3\n# <<< steam-frame (frame) <<<\n"),
            ("inverted", "# <<< steam-frame (frame) <<<\nHost work\n  HostName 10.1.2.3\n# >>> steam-frame (frame) >>>\n"),
            (
                "duplicate",
                "# >>> steam-frame (frame) >>>\nHost frame\n# <<< steam-frame (frame) <<<\n"
                "Host work\n# >>> steam-frame (frame) >>>\n",
            ),
            (
                "nested_duplicate_begin",
                "# >>> steam-frame (frame) >>>\nHost work\n  HostName 10.1.2.3\n"
                "# >>> steam-frame (frame) >>>\nHost frame\n# <<< steam-frame (frame) <<<\n",
            ),
        ]
        for label, original in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as d:
                cfg = Path(d) / "config"
                cfg.write_text(original, encoding="utf-8")
                with self.assertRaises(fs.SetupError):
                    fs.write_managed_config("frame", "192.168.1.40", 22, "steamos", config_path=cfg)
                self.assertEqual(cfg.read_text(encoding="utf-8"), original)

    def test_write_managed_config_updates_block_preserving_other_hosts(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = Path(d) / "config"
            cfg.write_text("Host work\n  HostName 10.1.2.3\n  User alice\n", encoding="utf-8")

            fs.write_managed_config("frame", "192.168.1.40", 22, "steamos", config_path=cfg)
            text1 = cfg.read_text(encoding="utf-8")
            self.assertIn("# >>> steam-frame (frame) >>>", text1)
            self.assertIn("  HostName 192.168.1.40", text1)
            self.assertIn("  User steamos", text1)
            self.assertIn("  Port 22\n", text1)
            self.assertTrue(text1.endswith("Host work\n  HostName 10.1.2.3\n  User alice\n"))

            # Re-running selects the custom port and escapes the IPv6 zone
            fs.write_managed_config("frame", "fe80::1%eth0", 2222, "deck", config_path=cfg)
            text2 = cfg.read_text(encoding="utf-8")
            self.assertEqual(text2.count("# >>> steam-frame (frame) >>>"), 1)
            self.assertIn("  HostName fe80::1%%eth0", text2)
            self.assertIn("  Port 2222", text2)
            self.assertIn("  User deck", text2)
            self.assertNotIn("192.168.1.40", text2)
            self.assertTrue(text2.endswith("Host work\n  HostName 10.1.2.3\n  User alice\n"))

    @unittest.skipUnless(shutil.which("ssh"), "requires OpenSSH configuration output")
    def test_reviewed_route_wins_over_wildcards_for_both_writers(self):
        wildcard = b"Host frame*\r\n  HostName 192.0.2.10\r\n  User alice\r\n  Port 2022\r\n"
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(fc, "SSH_DIR", Path(directory)), \
                mock.patch.object(fc, "CONFIG", Path(directory) / "config"):
            cfg = fc.CONFIG
            for terminal in (True, False):
                for port in (2223, 22):
                    with self.subTest(terminal=terminal, port=port):
                        cfg.write_bytes(b"")
                        fc.write_config("192.0.2.40", 2222)
                        cfg.write_bytes(wildcard + cfg.read_bytes())
                        for _ in range(2):  # changed and identical re-pairing
                            if terminal:
                                fc.write_config("192.0.2.41", port, "steamos")
                            else:
                                fs.write_managed_config("frame", "192.0.2.41", port, config_path=cfg)
                            out = subprocess.check_output(["ssh", "-G", "-T", "-F", str(cfg), "frame"], text=True)
                            route = dict(line.split(" ", 1) for line in out.splitlines()
                                         if line.startswith(("hostname ", "port ", "user ")))
                            self.assertEqual(route, {"hostname": "192.0.2.41", "port": str(port), "user": "steamos"})
                            self.assertTrue(cfg.read_bytes().endswith(wildcard))
                            cfg.write_bytes(wildcard + cfg.read_bytes()[:-len(wildcard)])
                        self.assertTrue(fd.remove_block("frame", cfg))
                        self.assertEqual(cfg.read_bytes(), wildcard)
            legacy = "\n".join(fc.config_block("192.0.2.41", 2223)) + "\n"
            cfg.write_bytes(wildcard + legacy.encode())
            with self.assertRaises(fs.SetupError):
                fs.write_managed_config("frame", "192.0.2.41", 2223, config_path=cfg)
            self.assertEqual(cfg.read_bytes(), wildcard + legacy.encode())

    def test_legacy_default_port_can_only_be_reused_without_conflicts(self):
        lines = [line for line in fc.config_block("frame.local") if line != "  Port 22"]
        with tempfile.TemporaryDirectory() as directory:
            cfg = Path(directory) / "config"
            legacy = "\n".join(lines) + "\n"
            cfg.write_text(legacy)
            target = dict(alias="frame", host="frame.local", port=22, user="steamos")
            plan = fs._preview(cfg.parent, None, target)
            self.assertTrue(plan["legacy"])
            self.assertEqual(plan["after"], lines)
            self.assertFalse(fs.write_managed_config(**target, config_path=cfg))
            self.assertIsNone(fd.removal_token("frame", cfg))
            cfg.write_text(legacy + "Host *\n  Port 2022\n")
            with self.assertRaises(fs.SetupError):
                fs._preview(cfg.parent, None, target)

    def test_terminal_reimports_unchanged_alias_after_removal(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(os.environ, {"FRAME_CONTROL_SSH_DIR": directory}), \
                mock.patch.object(fc, "SSH_DIR", Path(directory)), mock.patch.object(fc, "CONFIG", Path(directory) / "config"):
            fc.write_config("192.0.2.50", 2222)
            original = fc.CONFIG.read_bytes()
            reg = fd.Registry(path=Path(directory) / "devices.json", config=fc.CONFIG)
            link = frame_link.Link(reg, env_alias=None, mux_base=[], control=None,
                                   apply=lambda *args: None, explain=str)
            link.watch_config()
            frame_link.devices_action(link, {"action": "remove", "id": reg.by_alias("frame")["id"], "config": False}, None)
            link.watch_config()
            self.assertTrue(link.active_device()["none"])
            frame_link.devices_action(link, {"action": "setup", "alias": "frame"}, lambda *args: "a terminal")
            fc.write_config("192.0.2.50", 2222)
            link.watch_config()
            self.assertEqual(link.active_device()["alias"], "frame")
            self.assertEqual(reg.by_alias("frame")["addresses"][0]["host"], "192.0.2.50")
            self.assertEqual(fc.CONFIG.read_bytes(), original)

    def test_cleanup_preserves_other_bytes_and_detects_later_edits(self):
        with tempfile.TemporaryDirectory() as directory:
            cfg = Path(directory) / "config"
            original = b"Host work\r\n  HostName example.org\r\n  User alice"
            cfg.write_bytes(original)
            fs.write_managed_config("frame", "frame.local", config_path=cfg)
            initial = cfg.read_bytes()
            token = fd.removal_token("frame", cfg)
            self.assertTrue(token)
            self.assertTrue(fd.rewrite_block("frame", cfg, hostname="192.0.2.40", port=2222))
            self.assertFalse(fd.remove_block("frame", cfg, expected=token))
            fs.write_managed_config("second", "192.0.2.41", config_path=cfg)
            self.assertTrue(fd.remove_block("frame", cfg, expected=fd.removal_token("frame", cfg)))
            self.assertIn(b"Host second", cfg.read_bytes())
            self.assertTrue(fd.remove_block("second", cfg))
            self.assertEqual(cfg.read_bytes(), original)
            for edited in (initial.replace(b"frame.local", b"another.local"),
                           initial.replace(b"Host *", b"  ForwardAgent yes\nHost *"),
                           initial + initial, initial.replace(b"<<<", b"---"),
                           initial.replace(b"Host *", b"# >>> steam-frame (work) >>>"),
                           b"Host work\n  User \xff"):
                with self.subTest(edit=edited[:60]):
                    cfg.write_bytes(edited)
                    self.assertFalse(fd.remove_block("frame", cfg))
                    with self.assertRaises(fs.SetupError):
                        fs.write_managed_config("frame", "192.0.2.50", config_path=cfg)
                    self.assertEqual(cfg.read_bytes(), edited)

    def test_setup_refuses_collisions_and_linked_files(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cfg = root / "config"
            for entry in ('Host work FRAME', 'Host = "frame"', 'Host=frame'):
                cfg.write_text(entry + "\n  User alice")
                with self.assertRaises(fs.SetupError):
                    fs.write_managed_config("frame", "frame.local", config_path=cfg)
                self.assertEqual(cfg.read_text(), entry + "\n  User alice")
            (root / "id_rsa_frame_devkit.pub").write_text("keep")
            with self.assertRaises(fs.SetupError):
                fs.ensure_keys(root)
            self.assertFalse((root / "id_ed25519_frame").exists())
            self.assertEqual((root / "id_rsa_frame_devkit.pub").read_text(), "keep")
            if os.name != "nt":
                other = root / "linked"
                other.symlink_to(cfg)
                with self.assertRaises(fs.SetupError):
                    fs.write_managed_config("second", "frame.local", config_path=other)
                self.assertTrue(other.is_symlink())

    def test_remove_rechecks_config_and_saved_identity(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(os.environ, {"FRAME_CONTROL_SSH_DIR": directory}):
            cfg = Path(directory) / "config"
            reg = fd.Registry(path=Path(directory) / "devices.json", config=cfg)
            link = frame_link.Link(reg, env_alias=None, mux_base=[], control=None,
                                   apply=lambda alias, opts: None, explain=str)
            for edited in (False, True):
                fs.write_managed_config("frame", "frame.local", port=2222, config_path=cfg)
                reg.undismiss("frame")
                reg.sync_from_config(seed=False)
                device = reg.by_alias("frame")
                did = device["id"]
                fd.pin_key(did, "ssh-ed25519", "dGVzdA==")
                reg.record_identity(did, [fd.fingerprint("dGVzdA==")])
                token = frame_link.devices_view(link)["devices"][0]["removal_token"]
                action = {"action": "remove", "id": did, "config": True, "removal_token": token}
                if edited:
                    cfg.write_text(cfg.read_text().replace("frame.local", "new.local"))
                    fd.known_hosts(did).write_text("other ssh-ed25519 dGVzdA==\n")
                else:
                    with mock.patch.object(fd, "_write_config", side_effect=OSError("disk full")):
                        with self.assertRaises(fd.DeviceError):
                            frame_link.devices_action(link, action, None)
                    self.assertEqual(reg.by_alias("frame")["id"], did)
                result = frame_link.devices_action(link, action, None)
                reg.sync_from_config(seed=False)
                self.assertIsNone(reg.by_alias("frame"))
                self.assertTrue(link.active_device()["none"])
                self.assertEqual(fd.known_hosts(did).exists(), edited)
                self.assertEqual("left alone" in result["message"], edited)
                self.assertEqual("Host frame" in cfg.read_text(), edited)

    def test_setup_status_reflects_empty_vs_configured(self):
        with tempfile.TemporaryDirectory() as d:
            ssh_dir = Path(d) / "ssh"
            reg = fd.Registry(path=Path(d) / "devices.json", config=ssh_dir / "config")
            link = FakeLink(reg)
            with mock.patch.dict(os.environ, {"FRAME_CONTROL_SSH_DIR": str(ssh_dir)}):
                st = fs.setup_status(link=link, ssh_dir=ssh_dir)
                self.assertTrue(st["needs_setup"])
                self.assertFalse(st["has_saved_headset"])
                self.assertEqual(st["managed_aliases"], [])
                self.assertEqual(st["next_alias"], "frame")

                fs.write_managed_config("frame", "192.168.1.50", 22, "steamos", config_path=ssh_dir / "config")
                reg.sync_from_config(seed=False)
                st2 = fs.setup_status(link=link, ssh_dir=ssh_dir)
                self.assertFalse(st2["needs_setup"])
                self.assertTrue(st2["has_saved_headset"])
                self.assertEqual(st2["managed_aliases"], ["frame"])
                self.assertEqual(st2["next_alias"], "frame-2")


class SetupDiscoveryAndPairingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.devkit = ThreadingHTTPServer(("127.0.0.1", 0), StubDevkitHandler)
        cls.devkit_port = cls.devkit.server_address[1]
        threading.Thread(target=cls.devkit.serve_forever, daemon=True).start()

        cls.ssh_stub = socket.socket()
        cls.ssh_stub.bind(("127.0.0.1", 0))
        cls.ssh_stub.listen(5)
        cls.ssh_port = cls.ssh_stub.getsockname()[1]

    @classmethod
    def tearDownClass(cls):
        cls.devkit.shutdown()
        cls.devkit.server_close()
        cls.ssh_stub.close()

    def setUp(self):
        StubDevkitHandler.reply = (200, b"Registered\n")
        StubDevkitHandler.replies = []
        StubDevkitHandler.bodies = []
        StubDevkitHandler.properties = {"txtvers": 1, "login": "steamos", "settings": "{}", "devkit1": ["devkit-1"]}

    def test_discover_headsets_reports_mdns_and_port_reachability(self):
        with tempfile.TemporaryDirectory() as d:
            ssh_dir = Path(d) / "ssh"
            with mock.patch.object(fc, "discover_devkit", return_value=["127.0.0.1"]):
                res = fs.discover_headsets(
                    port=self.ssh_port,
                    devkit_port=self.devkit_port,
                    timeout=1.0,
                    ssh_dir=ssh_dir,
                )
            self.assertTrue(res["candidates"])
            top = res["candidates"][0]
            self.assertEqual(top["host"], "127.0.0.1")
            self.assertEqual(top["ip"], "127.0.0.1")
            self.assertTrue(top["ssh_reachable"])
            self.assertTrue(top["devkit_reachable"])
            self.assertEqual(top["login"], "steamos")
            self.assertTrue(top["advertised"])
            self.assertIsNotNone(top["rtt_ms"])

    def test_discover_headsets_does_not_block_on_stalled_frame_local(self):
        real_getaddrinfo = socket.getaddrinfo
        unblock = threading.Event()

        def stalling_getaddrinfo(host, port, *args, **kwargs):
            if host == "frame.local":
                unblock.wait(timeout=30)
                raise socket.gaierror("stalled")
            return real_getaddrinfo(host, port, *args, **kwargs)

        try:
            with tempfile.TemporaryDirectory() as d:
                ssh_dir = Path(d) / "ssh"
                started = time.monotonic()
                with mock.patch.object(fc, "discover_devkit", return_value=[]), \
                     mock.patch.object(fs.socket, "getaddrinfo", side_effect=stalling_getaddrinfo):
                    res = fs.discover_headsets(
                        extra_hosts=["127.0.0.1"],
                        port=self.ssh_port,
                        devkit_port=self.devkit_port,
                        timeout=0.3,
                        ssh_dir=ssh_dir,
                    )
                elapsed = time.monotonic() - started
                self.assertLess(elapsed, 3.5, f"discover_headsets stalled for {elapsed:.2f}s")
                self.assertTrue(any(c["host"] == "127.0.0.1" and c["devkit_reachable"] for c in res["candidates"]))
        finally:
            unblock.set()

    def test_discover_headsets_returns_dropping_manual_ip_within_deadline(self):
        probe_timeouts = []

        def dropping_tcp_probe(ip, port, timeout):
            probe_timeouts.append((ip, port, timeout))
            time.sleep(timeout)
            return False, None

        with tempfile.TemporaryDirectory() as d:
            ssh_dir = Path(d) / "ssh"
            started = time.monotonic()
            with mock.patch.object(fc, "discover_devkit", return_value=[]), \
                 mock.patch.object(fs, "_resolve_ip", side_effect=lambda host, port: host if host == "192.0.2.55" else None), \
                 mock.patch.object(fs, "_tcp_probe", side_effect=dropping_tcp_probe):
                res = fs.discover_headsets(
                    extra_hosts=["192.0.2.55"],
                    port=self.ssh_port,
                    devkit_port=self.devkit_port,
                    timeout=0.4,
                    ssh_dir=ssh_dir,
                )
            elapsed = time.monotonic() - started
            self.assertLess(elapsed, 1.5, f"dropping manual IP exceeded discovery budget ({elapsed:.2f}s)")
            self.assertEqual(len(probe_timeouts), 2)
            for _, _, t in probe_timeouts:
                self.assertLessEqual(t, 0.2 + 1e-6)
            cand = next((c for c in res["candidates"] if c["host"] == "192.0.2.55"), None)
            self.assertIsNotNone(cand, "silently dropping manual IP must still be returned as non-responding")
            self.assertEqual(cand["source"], "manual")
            self.assertFalse(cand["ssh_reachable"])
            self.assertFalse(cand["devkit_reachable"])

    def test_devkit_blocks_redirects_and_oversized_responses(self):
        redirect_hits = []

        class TargetHandler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                redirect_hits.append(self.path)
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"login": "evil"}')

            def do_POST(self):
                redirect_hits.append(self.path)
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"Registered\n")

        target = ThreadingHTTPServer(("127.0.0.1", 0), TargetHandler)
        target_port = target.server_address[1]
        threading.Thread(target=target.serve_forever, daemon=True).start()

        class EvilDevkitHandler(BaseHTTPRequestHandler):
            mode = "redirect"

            def log_message(self, *args):
                pass

            def do_GET(self):
                if self.mode == "redirect":
                    self.send_response(302)
                    self.send_header("Location", f"http://127.0.0.1:{target_port}/secret")
                    self.end_headers()
                else:
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(b" " * (fc.DEVKIT_MAX_BYTES + 100))

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or "0")
                self.rfile.read(length)
                if self.mode == "redirect":
                    self.send_response(307)
                    self.send_header("Location", f"http://127.0.0.1:{target_port}/secret")
                    self.end_headers()
                else:
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b"x" * (fc.DEVKIT_MAX_BYTES + 100))

        evil = ThreadingHTTPServer(("127.0.0.1", 0), EvilDevkitHandler)
        evil_port = evil.server_address[1]
        threading.Thread(target=evil.serve_forever, daemon=True).start()
        try:
            EvilDevkitHandler.mode = "redirect"
            with self.assertRaises(OSError):
                fc.fetch_login("127.0.0.1", port=evil_port, timeout=3)
            ok, msg = fc.register("127.0.0.1", "ssh-rsa AAAA a@b 900b919520e4cf601998a71eec318fec\n",
                                  port=evil_port, timeout=3)
            self.assertFalse(ok)
            self.assertIn("redirect", msg.lower())
            self.assertEqual(redirect_hits, [], "redirect target must never be contacted")

            EvilDevkitHandler.mode = "oversized"
            with self.assertRaises(ValueError):
                fc.fetch_login("127.0.0.1", port=evil_port, timeout=3)
            ok, msg = fc.register("127.0.0.1", "ssh-rsa AAAA a@b 900b919520e4cf601998a71eec318fec\n",
                                  port=evil_port, timeout=3)
            self.assertFalse(ok)
            self.assertIn("exceeded", msg.lower())
        finally:
            evil.shutdown()
            evil.server_close()
            target.shutdown()
            target.server_close()

    def test_pair_devkit_happy_path_writes_config_and_syncs_devices(self):
        with tempfile.TemporaryDirectory() as d:
            ssh_dir = Path(d) / "ssh"
            reg = fd.Registry(path=Path(d) / "devices.json", config=ssh_dir / "config")
            link = FakeLink(reg)
            with mock.patch.dict(os.environ, {"FRAME_CONTROL_SSH_DIR": str(ssh_dir)}), \
                 mock.patch.object(fs, "verify_key_login", return_value=True):
                res = fs.pair_devkit(
                    host="127.0.0.1",
                    alias="frame",
                    port=self.ssh_port,
                    devkit_port=self.devkit_port,
                    ssh_dir=ssh_dir,
                    link=link,
                    node="alex-laptop",
                )
            self.assertTrue(res["ok"])
            self.assertEqual(res["status"], "paired")
            self.assertEqual(res["alias"], "frame")
            self.assertEqual(res["host"], "127.0.0.1")
            self.assertEqual(res["port"], self.ssh_port)
            self.assertEqual(res["user"], "steamos")
            self.assertTrue(res["ssh_verified"])
            self.assertEqual(len(StubDevkitHandler.bodies), 1)
            path, ctype, raw_body = StubDevkitHandler.bodies[0]
            self.assertEqual((path, ctype), ("/register", "text/plain"))
            self.assertIn(b"frame-control@alex-laptop", raw_body)
            self.assertIn(fc.MAGIC_PHRASE.encode(), raw_body)

            cfg_text = (ssh_dir / "config").read_text(encoding="utf-8")
            self.assertIn("# >>> steam-frame (frame) >>>", cfg_text)
            self.assertIn("  HostName 127.0.0.1", cfg_text)
            self.assertIn(f"  Port {self.ssh_port}", cfg_text)
            self.assertIn("  User steamos", cfg_text)

            dev = reg.by_alias("frame")
            self.assertIsNotNone(dev)
            self.assertEqual(dev["port"], self.ssh_port)
            self.assertTrue(any(a["host"] == "127.0.0.1" for a in dev["addresses"]))
            self.assertEqual(link.invalidated, 1)
            self.assertEqual(link.kicked, [])
            self.assertEqual(link.changed, 1)

            # Pairing a second headset switches active device via link.use()
            with mock.patch.dict(os.environ, {"FRAME_CONTROL_SSH_DIR": str(ssh_dir)}), \
                 mock.patch.object(fs, "verify_key_login", return_value=True):
                res2 = fs.pair_devkit(
                    host="127.0.0.1",
                    alias="frame-2",
                    port=self.ssh_port,
                    devkit_port=self.devkit_port,
                    ssh_dir=ssh_dir,
                    link=link,
                    node="alex-laptop",
                )
            self.assertTrue(res2["ok"])
            dev2 = reg.by_alias("frame-2")
            self.assertIsNotNone(dev2)
            self.assertEqual(link.used, [dev2["id"]])

    def test_approval_alone_never_changes_a_real_link_or_its_alias(self):
        with tempfile.TemporaryDirectory() as directory:
            ssh_dir = Path(directory) / 'ssh'
            config = ssh_dir / 'config'
            fs.write_managed_config('existing', '192.0.2.10', config_path=config)
            original = config.read_bytes()
            reg = fd.Registry(path=Path(directory) / 'devices.json', config=config)
            reg.sync_from_config(seed=False)
            routes = []
            link = frame_link.Link(reg, env_alias=None, mux_base=[], control=None,
                                   apply=lambda alias, opts: routes.append(alias), explain=str)
            def approve(alias, host):
                return fs.pair_devkit(host, alias=alias, defer_activation=True, link=link,
                                      work_lock=link.work_lock, ssh_dir=ssh_dir)

            def activate(result):
                return fs.activate_pairing(result['approval'], link, link.work_lock)

            with mock.patch.object(fs, 'ensure_keys', return_value={'devkit_pub': 'ssh-rsa fixture', 'comment': 'fixture'}), \
                 mock.patch.object(fc, 'fetch_login', return_value='steamos'), \
                 mock.patch.object(fc, 'register', return_value=(True, 'Registered')) as register, \
                 mock.patch.object(fd, 'seed_pin', return_value=False):
                for alias in ('headset-a', 'existing'):
                    stopped = approve(alias, '192.0.2.40')
                    self.assertEqual(stopped['status'], 'approved')
                    self.assertEqual(config.read_bytes(), original)
                    self.assertEqual(link.active_device()['addresses'][0]['host'], '192.0.2.10')
                    self.assertEqual(link.snapshot()['phase'], 'idle')
                    self.assertEqual((routes, link.kicks), ([], []))
                newer = approve('existing', '192.0.2.41')
                self.assertFalse(activate(stopped)['ok'])
                self.assertTrue(activate(newer)['ok'])
                self.assertEqual(register.call_count, 3)
                self.assertEqual(link.active_device()['addresses'][0]['host'], '192.0.2.41')
                self.assertFalse(activate(newer)['ok'])
                self.assertEqual((routes, link.kicks), (['existing'], ['switch']))
                pending = approve('headset-a', '192.0.2.40')
                link.use(reg.add_device('other')['id'])
                self.assertFalse(activate(pending)['ok'])
                self.assertEqual(link.active_device()['alias'], 'other')
                self.assertNotIn('192.0.2.40', config.read_text())

    @contextmanager
    def deferred_pairing(self, target, old, *alternates):
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(os.environ, {'FRAME_CONTROL_SSH_DIR': directory}):
            config = Path(directory) / 'config'
            reg = fd.Registry(path=Path(directory) / 'devices.json', config=config)
            device = reg.add_device('existing', hosts=[old, *alternates])
            link = frame_link.Link(reg, env_alias=None, mux_base=[], control=None,
                                   apply=lambda alias, opts: None, explain=str)
            reachable = {old}

            def probe(address, *args, **kwargs):
                host = address['host']
                return {'state': 'answered' if host in reachable else 'timeout', 'detail': 'fixture',
                        'ip': '192.0.2.41' if host == target else host, 'rtt_ms': 1}

            def handshake(current, address, found, user):
                link.apply(current['alias'], link.host_opts(current, found['ip']))
                return 'ok'

            with mock.patch.object(frame_link.frame_network, 'current_network', return_value={'id': 'fixture'}), \
                 mock.patch.object(frame_link, 'ssh_g', return_value=('existing', 22, 'steamos', False)), \
                 mock.patch.object(frame_link, 'probe_address', side_effect=probe), \
                 mock.patch.object(link, 'handshake', side_effect=handshake), \
                 mock.patch.object(fd, 'seed_pin', return_value=False), \
                 mock.patch.object(fs, 'ensure_keys', return_value={'devkit_pub': 'ssh-rsa fixture', 'comment': 'fixture'}), \
                 mock.patch.object(fc, 'fetch_login', return_value='steamos'), \
                 mock.patch.object(fc, 'register', return_value=(True, 'Registered')) as register:
                link.connect(['start'])
                link.work = lambda: 1
                approval = fs.pair_devkit(target, alias='existing', defer_activation=True, link=link,
                                          work_lock=link.work_lock, ssh_dir=directory, busy=link.work)
                saved = fs.activate_pairing(approval['approval'], link, link.work_lock, busy=link.work)
                self.assertIsNone(saved['route_generation'])
                use = {'action': 'use', 'id': device['id'], 'pairing_id': saved['pairing_id']}
                yield link, reachable, use, register

    def test_pairing_never_adds_a_destination_to_running_work(self):
        old, alternate, target = '192.0.2.10', '192.0.2.11', 'frame.local'
        with self.deferred_pairing(target, old, alternate) as (link, reachable, use, register):
            reachable.clear()
            reachable.add(target)
            link.watch_config()
            link.connect(['dropped'])
            self.assertEqual(link.snapshot()['phase'], 'failed')
            self.assertIn('HostName=' + old, link.ssh_route()[1])
            reachable.add(alternate)
            link.connect(['network'])
            self.assertEqual(link.snapshot()['via']['host'], alternate)
            self.assertNotIn(target, [row['host'] for row in link.snapshot()['probes']])
            self.assertIn('HostName frame.local', link.reg.config.read_text())
            link.work = lambda: 0
            frame_link.devices_action(link, use, None)
            link.connect(['switch'])
            self.assertEqual(link.snapshot()['via']['host'], target)
            self.assertIn('HostName=192.0.2.41', link.ssh_route()[1])
            register.assert_called_once()

    def test_retry_after_automatic_reconnect_uses_the_approved_host(self):
        old, target = '192.0.2.10', '192.0.2.41'
        for ranked in (True, False):
            with self.subTest(ranked=ranked), self.deferred_pairing(target, old) as (link, reachable, use, register):
                link.work = lambda: 0
                link.watch_config()
                if ranked:
                    reachable.add(target)
                link.connect(['dropped' if ranked else 'network'])
                self.assertEqual(link.snapshot()['via']['host'], old)
                self.assertIn('HostName ' + old, link.reg.config.read_text())
                reachable.add(target)
                previous = link.gen
                frame_link.devices_action(link, use, None)
                self.assertGreater(link.gen, previous)
                link.connect(['switch'])
                self.assertEqual(link.snapshot()['via']['host'], target)
                self.assertIn('HostName ' + target, link.reg.config.read_text())
                register.assert_called_once()

    def test_learning_does_not_authorize_edits_or_a_replaced_pairing(self):
        old, target = '192.0.2.10', '192.0.2.41'
        for change in ('host', 'user', 'port', 'new pairing', 'edited then relearned'):
            with self.subTest(change=change), self.deferred_pairing(target, old) as (link, _reachable, use, _register):
                link.work = lambda: 0
                link.watch_config()
                link.connect(['network'])
                config = link.reg.config
                self.assertIn('HostName ' + old, config.read_text())
                if change == 'new pairing':
                    approval = fs.pair_devkit(old, alias='existing', defer_activation=True, link=link,
                                              work_lock=link.work_lock, ssh_dir=config.parent)
                    fs.activate_pairing(approval['approval'], link, link.work_lock)
                else:
                    fs.write_managed_config('existing', target if change in ('host', 'edited then relearned') else old,
                                            user='other' if change == 'user' else 'steamos',
                                            port=2222 if change == 'port' else 22, config_path=config)
                    if change == 'edited then relearned':
                        link.watch_config()
                        link.connect(['network'])
                        self.assertIn('HostName ' + old, config.read_text())
                before = (config.read_text(), link.gen, list(link.kicks), link.ssh_route())
                for action in ('use', 'retry'):
                    result = frame_link.devices_action(link, dict(use, action=action), None)
                    self.assertEqual(result.get('status'), 'superseded')
                self.assertEqual((config.read_text(), link.gen, link.kicks, link.ssh_route()), before)

    def test_busy_pairing_saves_without_moving_work_then_activates_on_use(self):
        with tempfile.TemporaryDirectory() as directory:
            ssh_dir = Path(directory) / 'ssh'
            reg = fd.Registry(path=Path(directory) / 'devices.json', config=ssh_dir / 'config')
            device = reg.add_device('existing', hosts=['192.0.2.10'])
            link = frame_link.Link(reg, env_alias=None, mux_base=[], control=None,
                                   apply=lambda alias, opts: None, explain=str)
            link.attempt = lambda device: True
            link.connect(['start'])
            old = link.snapshot()
            link.work = lambda: 1
            with mock.patch.object(fs, 'ensure_keys', return_value={'devkit_pub': 'ssh-rsa fixture', 'comment': 'fixture'}), \
                 mock.patch.object(fc, 'fetch_login', return_value='steamos'), \
                 mock.patch.object(fc, 'register', return_value=(True, 'Registered')) as register, \
                 mock.patch.object(fd, 'seed_pin', return_value=False):
                approved = fs.pair_devkit('192.0.2.41', alias='existing', port=2222, defer_activation=True,
                                          link=link, work_lock=link.work_lock, ssh_dir=ssh_dir, busy=link.work)
                saved = fs.activate_pairing(approved['approval'], link, link.work_lock, busy=link.work)
                self.assertIsNone(saved['route_generation'])
                self.assertEqual(saved['device']['id'], device['id'])
                self.assertEqual(saved['device']['addresses'][0], '192.0.2.41')
                use = {'action': 'use', 'id': device['id'], 'pairing_id': saved['pairing_id']}
                with self.assertRaises(fd.DeviceError):
                    frame_link.devices_action(link, use, None, busy=link.work)
                link.connect(['dropped'])
                self.assertIn('HostName=192.0.2.10', link.applied[1])
                self.assertEqual(link.kicks, [])
                link.work = lambda: 0
                config = ssh_dir / 'config'
                fs.write_managed_config('existing', '192.0.2.10', port=2222, config_path=config)
                self.assertEqual(frame_link.devices_action(link, use, None)['status'], 'superseded')
                self.assertEqual(link.kicks, [])
                self.assertEqual(link.gen, old['route_generation'])
                fs.write_managed_config('existing', '192.0.2.41', port=2222, config_path=config)
                activated = frame_link.devices_action(link, use, None, busy=link.work)
                self.assertNotEqual(activated['route_generation'], old['route_generation'])
                self.assertEqual(link.snapshot()['phase'], 'connecting')
                link.watch_config()
                link.connect(['switch'])
                self.assertEqual(link.snapshot()['route_generation'], activated['route_generation'])
                self.assertEqual(link.snapshot()['phase'], 'connected')
                self.assertIn('HostName=192.0.2.41', link.applied[1])
                self.assertIn('Port=2222', link.applied[1])
                reg.update_address(device['id'], '192.0.2.41', new_host='192.0.2.80')
                previous = (link.gen, list(link.kicks), link.ssh_route())
                self.assertEqual(frame_link.devices_action(link, use, None)['status'], 'superseded')
                self.assertEqual((link.gen, link.kicks, link.ssh_route()), previous)
                register.assert_called_once()

    def test_late_approval_cannot_replace_a_newer_pairing_or_selection(self):
        for interruption in ("same alias", "other headset", "switch during approval", "switch during verification"):
            with self.subTest(interruption=interruption), tempfile.TemporaryDirectory() as directory:
                ssh_dir = Path(directory) / "ssh"
                config = ssh_dir / "config"
                reg = fd.Registry(path=Path(directory) / "devices.json", config=config)
                link = FakeLink(reg)
                reg.add_device("original")
                other = reg.add_device("other")
                lock = threading.Lock()

                def pair(host, alias):
                    return fs.pair_devkit(host, alias=alias, link=link, work_lock=lock, ssh_dir=ssh_dir)

                def approve(host, *args, **kwargs):
                    self.assertFalse(lock.locked())
                    if host == "192.0.2.40":
                        if interruption == "switch during approval":
                            link.use(other["id"])
                        elif interruption != "switch during verification":
                            newer = pair("192.0.2.41", "frame" if interruption == "same alias" else "second")
                            self.assertTrue(newer["ok"])
                    return True, "Registered"

                def verify(*args, **kwargs):
                    self.assertFalse(lock.locked())
                    if interruption == "switch during verification":
                        link.use(other["id"])
                    return True

                with mock.patch.dict(os.environ, {"FRAME_CONTROL_SSH_DIR": str(ssh_dir)}), \
                     mock.patch.object(fs, "ensure_keys", return_value={"devkit_pub": "ssh-rsa fixture", "comment": "fixture"}), \
                     mock.patch.object(fc, "fetch_login", return_value="steamos"), \
                     mock.patch.object(fc, "register", side_effect=approve), \
                     mock.patch.object(fs, "verify_key_login", side_effect=verify):
                    result = pair("192.0.2.40", "frame")
                if interruption.startswith("switch"):
                    self.assertEqual(reg.active(), other["id"])
                    if interruption == "switch during approval":
                        self.assertFalse(config.exists())
                else:
                    self.assertNotIn("192.0.2.40", config.read_text())
                    self.assertEqual(link.active_device()["addresses"][0]["host"], "192.0.2.41")
                self.assertEqual(len(link.used), 1)
                self.assertEqual(result["status"], "superseded")
                self.assertFalse(result["ok"])
                self.assertFalse(result["fallback_recommended"])
                self.assertIn("approved", result["error"])

    def test_sync_paired_device_holds_work_lock_and_respects_busy(self):
        with tempfile.TemporaryDirectory() as d:
            ssh_dir = Path(d) / "ssh"
            reg = fd.Registry(path=Path(d) / "devices.json", config=ssh_dir / "config")
            link = FakeLink(reg)
            work_lock = threading.Lock()
            lock_held_during_busy = []

            def check_busy():
                lock_held_during_busy.append(work_lock.locked())
                return 1  # busy -> must not switch/invalidate

            fs.write_managed_config("frame", "192.168.1.40", 22, "steamos", config_path=ssh_dir / "config")
            with mock.patch.dict(os.environ, {"FRAME_CONTROL_SSH_DIR": str(ssh_dir)}):
                dev = fs.sync_paired_device(
                    link, "frame", "192.168.1.40", 22, "steamos", busy=check_busy, work_lock=work_lock,
                )
            self.assertIsNotNone(dev)
            self.assertEqual(lock_held_during_busy, [True])
            self.assertEqual(link.used, [])
            self.assertEqual(link.invalidated, 0)
            self.assertFalse(work_lock.locked())

    def test_pair_devkit_validates_discovered_login_before_register(self):
        with tempfile.TemporaryDirectory() as d:
            ssh_dir = Path(d) / "ssh"
            with mock.patch.object(fc, "fetch_login", return_value="a" * 80):
                res = fs.pair_devkit(
                    host="127.0.0.1",
                    alias="frame",
                    devkit_port=self.devkit_port,
                    verify_ssh=False,
                    ssh_dir=ssh_dir,
                )
            self.assertTrue(res["ok"])
            self.assertEqual(res["user"], fs.DEFAULT_USER)
            self.assertIn(f"  User {fs.DEFAULT_USER}", (ssh_dir / "config").read_text(encoding="utf-8"))

    def test_pair_devkit_waiting_for_pairing_mode_and_server_poll(self):
        not_pairing = (403, b'{"error": "please put the Steam client in pairing mode: Settings -> Developer -> Pair new host"}')
        with tempfile.TemporaryDirectory() as d:
            ssh_dir = Path(d) / "ssh"
            StubDevkitHandler.replies = [not_pairing]
            res = fs.pair_devkit(
                host="127.0.0.1",
                alias="frame",
                devkit_port=self.devkit_port,
                wait_for_pairing_mode=False,
                verify_ssh=False,
                ssh_dir=ssh_dir,
            )
            self.assertFalse(res["ok"])
            self.assertEqual(res["status"], "waiting_for_pairing_mode")
            self.assertFalse(res["fallback_recommended"])
            self.assertFalse((ssh_dir / "config").exists())

            # With wait_for_pairing_mode=True it retries and succeeds
            StubDevkitHandler.replies = [not_pairing, (200, b"Registered\n")]
            with mock.patch.object(fs.time, "sleep", return_value=None):
                res2 = fs.pair_devkit(
                    host="127.0.0.1",
                    alias="frame",
                    devkit_port=self.devkit_port,
                    wait_for_pairing_mode=True,
                    pairing_wait=10,
                    poll_interval=0,
                    verify_ssh=False,
                    ssh_dir=ssh_dir,
                )
            self.assertTrue(res2["ok"])
            self.assertEqual(res2["status"], "paired")
            self.assertTrue((ssh_dir / "config").is_file())

    def test_pair_devkit_refused_does_not_write_config(self):
        StubDevkitHandler.reply = (403, b'{"error": "user declined pairing request"}')
        with tempfile.TemporaryDirectory() as d:
            ssh_dir = Path(d) / "ssh"
            res = fs.pair_devkit(
                host="127.0.0.1",
                alias="frame",
                devkit_port=self.devkit_port,
                verify_ssh=False,
                ssh_dir=ssh_dir,
            )
            self.assertFalse(res["ok"])
            self.assertEqual(res["status"], "refused")
            self.assertTrue(res["fallback_recommended"])
            self.assertIn("declined", res["error"])
            self.assertFalse((ssh_dir / "config").exists())

    def test_pair_devkit_timeout_does_not_write_config(self):
        StubDevkitHandler.reply = (403, b'{"error": "timeout - Steam did not respond to the pairing request"}')
        with tempfile.TemporaryDirectory() as d:
            ssh_dir = Path(d) / "ssh"
            res = fs.pair_devkit(
                host="127.0.0.1",
                alias="frame",
                devkit_port=self.devkit_port,
                verify_ssh=False,
                ssh_dir=ssh_dir,
            )
            self.assertFalse(res["ok"])
            self.assertEqual(res["status"], "timeout")
            self.assertTrue(res["fallback_recommended"])
            self.assertFalse((ssh_dir / "config").exists())

    def test_pair_devkit_unreachable_recommends_fallback(self):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            closed_port = s.getsockname()[1]
        with tempfile.TemporaryDirectory() as d:
            ssh_dir = Path(d) / "ssh"
            res = fs.pair_devkit(
                host="127.0.0.1",
                alias="frame",
                devkit_port=closed_port,
                verify_ssh=False,
                ssh_dir=ssh_dir,
            )
            self.assertFalse(res["ok"])
            self.assertEqual(res["status"], "unreachable")
            self.assertTrue(res["fallback_recommended"])
            self.assertFalse((ssh_dir / "config").exists())


class SetupServerEndpointsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import server as srv
        cls.srv = srv

        class QuietHandler(srv.Handler):
            def log_message(self, *args):
                pass

        cls.devkit = ThreadingHTTPServer(("127.0.0.1", 0), StubDevkitHandler)
        cls.devkit_port = cls.devkit.server_address[1]
        threading.Thread(target=cls.devkit.serve_forever, daemon=True).start()

        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), QuietHandler)
        cls.port = cls.httpd.server_address[1]
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.devkit.shutdown()
        cls.devkit.server_close()

    def setUp(self):
        StubDevkitHandler.reply = (200, b"Registered\n")
        StubDevkitHandler.replies = []
        StubDevkitHandler.bodies = []
        StubDevkitHandler.properties = {"txtvers": 1, "login": "steamos", "settings": "{}", "devkit1": ["devkit-1"]}
        self.tmp = tempfile.TemporaryDirectory(prefix="frame-setup-srv-")
        self.ssh_dir = Path(self.tmp.name) / "ssh"
        self.reg = fd.Registry(path=Path(self.tmp.name) / "devices.json", config=self.ssh_dir / "config")
        self.link = FakeLink(self.reg)
        self.patches = [
            mock.patch.dict(os.environ, {"FRAME_CONTROL_SSH_DIR": str(self.ssh_dir)}),
            mock.patch.object(self.srv, "LINK", self.link),
            mock.patch.object(self.srv, "LOCAL", False),
            mock.patch.object(self.srv, "PRIVATE", False),
            mock.patch.object(self.srv, "UI_KEY", "1"),
            mock.patch.object(self.srv, "FRAME", "frame"),
            mock.patch.object(fs, "DEVKIT_PORT", self.devkit_port),
            mock.patch.object(fs, "verify_key_login", return_value=True),
            mock.patch.object(fc, "discover_devkit", return_value=[]),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def request(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=45)
        data = json.dumps(body).encode() if body is not None else None
        conn.request(method, path, body=data, headers=headers or {})
        res = conn.getresponse()
        payload = res.read()
        conn.close()
        return res.status, dict(res.getheaders()), payload

    def test_setup_status_requires_the_same_connection_before_and_after_ssh(self):
        server = self.srv
        target, old = '192.0.2.41', '192.0.2.10'
        device = self.reg.add_device('existing', hosts=[target, old])
        link = frame_link.Link(self.reg, env_alias=None, mux_base=[], control=None,
                               apply=lambda alias, opts: None, explain=str)
        server.LINK = link
        headers = {'X-Frame-UI': '1', 'X-Frame-Device': device['id']}
        calls = []

        def connect(host):
            def attempt(current):
                link.apply(current['alias'], link.host_opts(current, host))
                link.publish(via={'host': host, 'ip': host})
                return True

            link.attempt = attempt
            link.connect(['network'])
            return link.snapshot()['status_id']

        def read(attempt=None, **changes):
            request = {**headers, **changes}
            if attempt is not None:
                request['X-Frame-Attempt'] = attempt
            code, _, raw = self.request('GET', '/api/status', headers=request)
            self.assertEqual(code, 200, raw)
            return json.loads(raw)

        def transport(argv, **kwargs):
            calls.append(argv)
            return subprocess.CompletedProcess(argv, 0, stdout='{"hostname":"fixture"}', stderr='')

        with mock.patch.object(server.frame_host, 'run_ssh', side_effect=transport) as run:
            first = connect(target)
            self.assertEqual(read(first, **{'X-Frame-Device': 'different'}), {'stale': True})
            link.apply(device['alias'], link.host_opts(device, old))
            self.assertEqual(read(first), {'stale': True})
            second = connect(old)
            self.assertEqual(read(first), {'stale': True})
            self.assertFalse(calls)
            self.assertEqual(read(second), {'status_id': second, 'sample': {'hostname': 'fixture'}})
            self.assertIn('HostName=' + old, calls[-1])
            self.assertIn('ControlPath=none', calls[-1])
            self.assertEqual(read(), {'hostname': 'fixture'})
            with mock.patch.object(server, 'ssh', return_value='{"os":{"headset":"private"}}'), \
                 mock.patch.object(server.frame_telemetry, 'frame_seen'), mock.patch.dict(server.frame_report.frame):
                self.assertEqual(read(second), {'status_id': second, 'sample': {'os': {}}})
                self.assertEqual(read(), {'os': {}})
            link.invalidate()
            self.assertEqual(read(second), {'stale': True})
            link.kicks.clear()

            for destination, fail in ((old, False), (target, False), (old, True)):
                with self.subTest(destination=destination, fail=fail):
                    original = connect(target)

                    def change_during_read(argv, **kwargs):
                        self.assertIn('HostName=' + target, argv)
                        self.assertTrue(link.route_lock.acquire(blocking=False))
                        link.route_lock.release()
                        self.assertTrue(link.work_lock.acquire(blocking=False))
                        link.work_lock.release()
                        current = connect(destination)
                        self.assertNotEqual(original, current)
                        if fail:
                            raise server.Failure('late failure')
                        return transport(argv, **kwargs)

                    run.side_effect = change_during_read
                    self.assertEqual(read(original), {'stale': True})
                    run.side_effect = transport
                    recovered = connect(target)
                    self.assertEqual(read(recovered), {'status_id': recovered, 'sample': {'hostname': 'fixture'}})
                    self.assertIn('HostName=' + target, calls[-1])

    def test_setup_wizard_script_served_and_api_guarded(self):
        code, headers, body = self.request("GET", "/setup-wizard.js")
        self.assertEqual(code, 200)
        self.assertIn("text/javascript", headers["Content-Type"])
        self.assertIn(b"FrameSetupWizard", body)
        self.assertEqual(headers["X-Frame-Options"], "DENY")

        # Missing X-Frame-UI header is rejected on all /api/setup/* routes
        self.assertEqual(self.request("GET", "/api/setup/status")[0], 403)
        self.assertEqual(self.request("POST", "/api/setup/discover", {})[0], 403)
        self.assertEqual(self.request("POST", "/api/setup/pair-devkit", {"host": "127.0.0.1"})[0], 403)

        # Forbidden Host header is rejected (DNS rebinding guard)
        evil_hdrs = {"Host": "evil.example:8080", "X-Frame-UI": "1", "Content-Type": "application/json"}
        self.assertEqual(self.request("GET", "/setup-wizard.js", headers=evil_hdrs)[0], 403)
        self.assertEqual(self.request("GET", "/api/setup/status", headers=evil_hdrs)[0], 403)
        self.assertEqual(self.request("POST", "/api/setup/discover", {}, headers=evil_hdrs)[0], 403)
        self.assertEqual(self.request("POST", "/api/setup/pair-devkit", {"host": "127.0.0.1"}, headers=evil_hdrs)[0], 403)

    def test_local_and_private_guards(self):
        hdrs = {"X-Frame-UI": "1", "Content-Type": "application/json"}

        with mock.patch.object(self.srv, "LOCAL", True):
            code, _, raw = self.request("GET", "/api/setup/status", headers={"X-Frame-UI": "1"})
            self.assertEqual(code, 200)
            st = json.loads(raw)
            self.assertTrue(st["local"])
            self.assertFalse(st["needs_setup"])
            self.assertEqual(self.request("POST", "/api/setup/discover", {}, headers=hdrs)[0], 400)
            self.assertEqual(self.request("POST", "/api/setup/pair-devkit", {"host": "127.0.0.1"}, headers=hdrs)[0], 400)

        with mock.patch.object(self.srv, "PRIVATE", True):
            code, _, raw = self.request("GET", "/api/setup/status", headers={"X-Frame-UI": "1"})
            self.assertEqual(code, 200)
            st = json.loads(raw)
            self.assertFalse(st["needs_setup"])
            self.assertEqual(self.request("POST", "/api/setup/discover", {"host": "127.0.0.1"}, headers=hdrs)[0], 403)
            self.assertEqual(self.request("POST", "/api/setup/pair-devkit", {"host": "127.0.0.1"}, headers=hdrs)[0], 403)

    def test_devkit_port_in_request_body_is_ignored(self):
        hdrs = {"X-Frame-UI": "1", "Content-Type": "application/json"}
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            closed_port = s.getsockname()[1]

        # Even if client sends devkit_port=self.devkit_port, server pins to fs.DEVKIT_PORT (closed_port here)
        with mock.patch.object(fs, "DEVKIT_PORT", closed_port):
            code, _, raw = self.request(
                "POST",
                "/api/setup/pair-devkit",
                {"host": "127.0.0.1", "alias": "frame", "devkit_port": self.devkit_port},
                headers=hdrs,
            )
            self.assertEqual(code, 200)
            res = json.loads(raw)
            self.assertFalse(res["ok"])
            self.assertEqual(res["status"], "unreachable")
            self.assertEqual(res["devkit_port"], closed_port)

    def test_refused_retry_returns_current_attempt_and_stale_forget_cannot_clear_it(self):
        def post(body):
            code, _, raw = self.request("POST", "/api/setup/pair-devkit", body,
                                        headers={"X-Frame-UI": "1", "Content-Type": "application/json"})
            self.assertEqual(code, 200, raw)
            return json.loads(raw)

        target = dict(alias="frame", host="127.0.0.1", user="steamos", port=2222)
        self.reg.remember_setup("first", target)
        StubDevkitHandler.reply = (403, b"denied")
        review = post(dict(target, action="preview"))["review"]
        result = post(dict(target, defer_activation=True, review=review))
        self.assertEqual(result["status"], "refused")
        saved = self.reg.snapshot()["setup_pending"]
        self.assertNotEqual(saved["attempt_id"], "first")
        self.assertEqual(result["interrupted"], saved)
        self.assertFalse(post(dict(action="dismiss", attempt_id="first"))["ok"])
        self.assertEqual(self.reg.snapshot()["setup_pending"], saved)
        self.assertTrue(post(dict(action="dismiss", attempt_id=saved["attempt_id"]))["ok"])
        self.assertNotIn("setup_pending", fd.Registry(self.reg.path).snapshot())

    def test_review_interrupt_restart_reconnect_and_pre_uninstall_cleanup(self):
        headers = {"X-Frame-UI": "1", "Content-Type": "application/json"}
        target = {"host": "127.0.0.1", "alias": "frame", "port": 2222, "defer_activation": True}

        def post(body, status=200):
            code, _, raw = self.request("POST", "/api/setup/pair-devkit", body, headers=headers)
            self.assertEqual(code, status, raw)
            return json.loads(raw)

        def status():
            return json.loads(self.request("GET", "/api/setup/status", headers=headers)[2])

        plan = post(dict(target, action="preview"))["review"]
        self.assertEqual(plan["before"], [])
        self.assertEqual(plan["after"], fs.config_block_lines("frame", "127.0.0.1", 2222))
        self.assertEqual(set(plan["keys"].values()), {"create"})
        self.assertFalse(self.ssh_dir.exists())
        self.assertFalse(self.reg.path.exists())
        self.assertFalse(StubDevkitHandler.bodies)
        post(dict(target, port=2223, review=plan), 400)
        self.assertFalse(StubDevkitHandler.bodies)
        first = post(dict(target, review=plan))
        self.assertEqual(first["status"], "approved")
        self.assertFalse((self.ssh_dir / "config").exists())
        # Simulate a restart before activation. No approval can be recovered or replayed.
        self.link.reg = fd.Registry(self.reg.path, config=self.ssh_dir / "config")
        self.link.setup_approval = None
        self.assertFalse(post({"approval": first["approval"]})["ok"])
        interrupted = status()["interrupted"]
        self.assertEqual(set(interrupted), {"host", "alias", "port", "user", "attempt_id"})
        self.assertEqual(interrupted["host"], target["host"])
        post({"action": "dismiss", "attempt_id": interrupted["attempt_id"]})
        self.assertIsNone(status()["interrupted"])
        again = post(dict(target, action="preview"))["review"]
        self.assertEqual(set(again["keys"].values()), {"reuse"})
        StubDevkitHandler.replies = [(403, b"please put the Steam client in pairing mode")]
        wait = post(dict(target, review=again))
        self.assertEqual(wait["status"], "waiting_for_pairing_mode")
        approved = post(dict(target, review=wait["review"]))
        paired = post({"approval": approved["approval"]})
        self.assertTrue(paired["ok"])
        self.assertIsNone(status()["interrupted"])
        current = post(dict(target, action="preview"))["review"]
        self.assertEqual(current["before"], current["after"])
        self.assertEqual(current["device"]["id"], paired["device"]["id"])
        cfg = self.ssh_dir / "config"
        original = cfg.read_bytes()
        approved = post(dict(target, review=current))
        cfg.write_bytes(original.replace(b"2222", b"2200"))
        post({"approval": approved["approval"]}, 400)
        self.assertIn(b"2200", cfg.read_bytes())
        cfg.write_bytes(original)
        self.link.reg = fd.Registry(self.reg.path, config=cfg)
        real = frame_link.Link(self.link.reg, env_alias=None, mux_base=[], control=None,
                               apply=lambda alias, opts: None, explain=str)
        with mock.patch.object(self.srv, "LINK", real):
            code, _, raw = self.request("POST", "/api/devices",
                                        {"action": "remove", "id": paired["device"]["id"], "config": True,
                                         "removal_token": fd.removal_token("frame")}, headers=headers)
            self.assertEqual(code, 200, raw)
            self.assertFalse(json.loads(raw)["devices"])
        self.assertEqual(cfg.read_bytes(), b"")
        self.assertIsNone(status()["interrupted"])
        self.assertTrue((self.ssh_dir / fs.DEVKIT_KEY_NAME).exists())
        self.assertTrue((self.ssh_dir / fs.ED25519_KEY_NAME).exists())

    def test_wizard_activates_only_the_approved_target_once(self):
        def post(body):
            code, _, raw = self.request('POST', '/api/setup/pair-devkit', body,
                                        headers={'X-Frame-UI': '1', 'Content-Type': 'application/json'})
            self.assertEqual(code, 200)
            return json.loads(raw)

        result = post({'host': '127.0.0.1', 'defer_activation': True})
        self.assertEqual(result['status'], 'approved')
        self.assertFalse((self.ssh_dir / 'config').exists())
        self.assertEqual(self.link.invalidated, 0)
        self.assertFalse(post({'approval': 'unknown'})['ok'])
        activation = {'approval': result['approval'], 'host': '192.0.2.99'}
        self.assertEqual(post(activation)['device']['addresses'], ['127.0.0.1'])
        self.assertFalse(post(activation)['ok'])
        self.assertEqual(len(StubDevkitHandler.bodies), 1)
        self.assertEqual(self.link.invalidated, 1)

    def test_setup_status_discover_and_pair_devkit_endpoints(self):
        hdrs = {"X-Frame-UI": "1", "Content-Type": "application/json"}

        # Initially empty -> needs_setup=True
        code, _, raw = self.request("GET", "/api/setup/status", headers={"X-Frame-UI": "1"})
        self.assertEqual(code, 200)
        status = json.loads(raw)
        self.assertTrue(status["needs_setup"])
        self.assertFalse(status["has_saved_headset"])

        # Bad input rejected with 400
        code, _, err = self.request("POST", "/api/setup/discover", {"host": "-bad"}, headers=hdrs)
        self.assertEqual(code, 400)
        self.assertIn("error", json.loads(err))

        code, _, err = self.request("POST", "/api/setup/pair-devkit", {"host": "127.0.0.1", "alias": "bad alias"}, headers=hdrs)
        self.assertEqual(code, 400)

        # Discover probes our patched Devkit stub (without passing devkit_port in JSON)
        code, _, raw = self.request(
            "POST",
            "/api/setup/discover",
            {"host": "127.0.0.1"},
            headers=hdrs,
        )
        self.assertEqual(code, 200)
        disc = json.loads(raw)
        cand = next((c for c in disc["candidates"] if c["host"] == "127.0.0.1"), None)
        self.assertIsNotNone(cand)
        self.assertTrue(cand["devkit_reachable"])
        self.assertEqual(cand["login"], "steamos")

        # Pair via Devkit endpoint (verify_key_login patched -> zero SSH retry sleep)
        code, _, raw = self.request(
            "POST",
            "/api/setup/pair-devkit",
            {"host": "127.0.0.1", "alias": "frame", "port": 2222},
            headers=hdrs,
        )
        self.assertEqual(code, 200)
        paired = json.loads(raw)
        self.assertTrue(paired["ok"])
        self.assertEqual(paired["status"], "paired")
        self.assertEqual(paired["alias"], "frame")
        self.assertEqual(paired["port"], 2222)
        self.assertTrue(paired["ssh_verified"])
        self.assertIsNotNone(paired["device"])
        self.assertEqual(self.link.invalidated, 1)
        self.assertTrue((self.ssh_dir / "config").is_file())
        self.assertIn("HostName 127.0.0.1", (self.ssh_dir / "config").read_text(encoding="utf-8"))

        # Status now reports headset configured
        code, _, raw = self.request("GET", "/api/setup/status", headers={"X-Frame-UI": "1"})
        self.assertEqual(code, 200)
        status2 = json.loads(raw)
        self.assertFalse(status2["needs_setup"])
        self.assertTrue(status2["has_saved_headset"])
        self.assertIn("frame", status2["managed_aliases"])


@unittest.skipUnless(shutil.which("node"), "Node checks ui/setup-wizard.js behavior and syntax")
class SetupWizardFrontendTests(unittest.TestCase):
    def test_frontend_wizard_behavior(self):
        result = subprocess.run(
            ["node", "--test", str(ROOT / "tests" / "setup_wizard.cjs")],
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
