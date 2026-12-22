"""Every kind of address a Frame can answer at, through every desktop way of finding it, and
saved and read back. docs/finding-the-frame.md has the rules.

Run: python3 -m unittest discover -s tests -p "test_addresses.py"
"""
import sandbox  # noqa: F401  (first: keeps tests off real data and services)
import contextlib
import itertools
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "ui"))

import frame_connect as fc  # noqa: E402
import frame_devices as fd  # noqa: E402
import frame_link as fl  # noqa: E402
import frame_setup as fs  # noqa: E402

V4, V6 = "192.168.1.60", "fd00::60"
DEVKIT = fc.DEVKIT_PORT
SERVICES = ("nothing", "ssh", "devkit", "both")


class Frame:
    """One Frame: what answers at each of its addresses, on which SSH port."""

    def __init__(self, v4, v6, port, name=None):
        self.port, self.name = port, name  # the address its .local name leads to, if any
        self.at = {ip: what for ip, what in ((V4, v4), (V6, v6)) if what}

    def open(self, ip, port):
        what = self.at.get(ip)
        return what == "both" and port in (self.port, DEVKIT) or what == "ssh" and port == self.port or \
            what == "devkit" and port == DEVKIT

    def with_(self, service):
        return [ip for ip, what in self.at.items() if what in (service, "both")]

    def ip(self, host):
        return self.name if host == "frame.local" else None if host[0].isalpha() and ":" not in host else host

    def answers(self, host, port=22, timeout=3):
        return bool(self.ip(host)) and bool(self.open(self.ip(host), port))

    @property
    def service(self):
        return {"host": "frame.local", "ips": list(self.at)}


def frames():
    """None: the Frame has no address of that kind."""
    for v4, v6, port in itertools.product((None, *SERVICES), (None, *SERVICES), (22, 2222)):
        if v4 or v6:
            for name in {None, *(ip for ip, what in ((V4, v4), (V6, v6)) if what)}:
                yield Frame(v4, v6, port, name), f"IPv4 {v4}, IPv6 {v6}, SSH port {port}, frame.local -> {name}"


class EveryAddress(unittest.TestCase):
    def for_every_frame(self, check):
        count = 0
        for frame, text in frames():
            count += 1
            with self.subTest(text):
                check(frame)
        self.assertEqual(count, 128)

    @contextlib.contextmanager
    def terminal(self, frame, found_by="announcement", keys=("pin",)):
        """Terminal setup's view of the network."""
        ips = list(frame.at)
        with mock.patch.object(fc, "discover_devkit", return_value=[frame.service] if found_by == "announcement" else []), \
                mock.patch.object(fc, "scan_devkits", return_value=[ip for ip in frame.with_("devkit") if ip == V4]
                                  if found_by == "scan" else []), \
                mock.patch.object(fc, "paired_headset", return_value=(list(keys), ips if found_by == "last IP" else [])), \
                mock.patch.object(fc, "port_open", side_effect=frame.answers), \
                mock.patch.object(fc, "is_devkit", side_effect=lambda h, *a, **k: frame.answers(h, DEVKIT)), \
                mock.patch.object(fc, "resolved_ips", side_effect=lambda h: [ip for ip in [frame.ip(h)] if ip]), \
                mock.patch.object(fc, "has_key", side_effect=lambda h, k, p=22: p == frame.port and frame.answers(h, p)), \
                mock.patch.object(fc, "say"):
            yield

    def test_the_setup_wizard(self):
        def check(frame):
            link = mock.Mock(state={"network": {"id": "n"}})
            link.reg.path = Path("/nonexistent/devices.json")
            link.reg.devices.return_value = [] if frame.port == 22 else [
                {"alias": "frame", "port": frame.port, "addresses": [{"host": "192.168.1.50"}]}]
            with mock.patch.object(fc, "discover_devkit", return_value=[frame.service]), \
                    mock.patch.object(fc, "scan_devkits", return_value=[]), \
                    mock.patch.object(fs, "_resolve_ip", side_effect=lambda h, p: frame.ip(h)), \
                    mock.patch.object(fs, "_tcp_probe", side_effect=lambda ip, p, t: (bool(frame.open(ip, p)), 1)), \
                    mock.patch.object(fc, "fetch_login", return_value="steamos"), \
                    tempfile.TemporaryDirectory() as d:
                rows = fs.discover_headsets(timeout=1.0, ssh_dir=Path(d) / "ssh", link=link)["candidates"]
            first = rows[0]
            both = set(frame.with_("devkit")) & set(frame.with_("ssh"))
            # Pair with Headset needs the devkit service, so an address that has it comes first.
            self.assertEqual(first["devkit_reachable"], bool(frame.with_("devkit")), rows)
            if both:
                self.assertIn(first["ip"], both, rows)
                self.assertTrue(first["ssh_reachable"], rows)
            elif not frame.with_("devkit") and frame.with_("ssh"):
                self.assertTrue(first["ssh_reachable"], rows)
            if first["ssh_reachable"]:
                self.assertEqual(first["port"], frame.port, rows)
                self.assertTrue(frame.open(first["ip"], first["port"]), rows)
            # One Frame is one row, unless only a second one shows where SSH answers.
            answering = [r for r in rows if r["devkit_reachable"] or r["ssh_reachable"]]
            if both or not (frame.with_("devkit") and frame.with_("ssh")) or frame.port == 22:
                self.assertLessEqual(len(answering), 1, rows)
            else:
                self.assertEqual({r["port"] for r in answering if r["ssh_reachable"]}, {frame.port}, rows)
        self.for_every_frame(check)

    def test_find_on_this_network(self):
        def check(frame):
            device = {"id": "d1", "alias": "frame", "port": frame.port, "addresses": [{"host": "192.168.1.50"}]}
            link = mock.Mock(state={"network": {"id": "n"}})
            link.active_device.return_value = device

            def probe(host, port, timeout=3):
                ip = frame.ip(host)
                state = "unresolved" if not ip else "answered" if frame.open(ip, port) else "timeout"
                return {"state": state, "ip": ip, "rtt_ms": 1, "detail": "test"}
            with mock.patch.object(fl, "probe", side_effect=probe), \
                    mock.patch.object(fl.frame_network, "lan_ips", return_value=[]), \
                    mock.patch.object(fl.frame_network, "neighbour_cache", return_value=""), \
                    mock.patch.object(fl.frame_network, "local_scan_candidates", return_value=[]), \
                    mock.patch.object(fl.frame_devices, "pinned_keys", return_value=[("ssh-ed25519", "SHA256:x")]), \
                    mock.patch.object(fl, "matches_pinned_key", side_effect=lambda ip, port, saved: frame.open(ip, port)), \
                    mock.patch.object(fc, "discover_devkit", return_value=[frame.service]):
                found = fl.mdns_find(link)
            row, = found["hosts"]  # one Frame, one row
            self.assertEqual(row["state"] == "answered", bool(frame.with_("ssh")), row)
            if row["state"] == "answered":
                self.assertTrue(frame.open(row["ip"], frame.port), row)
                self.assertFalse(row["added"], row)  # so the button to add it is there
            self.assertEqual(found["answered"], bool(frame.with_("ssh")))
        self.for_every_frame(check)

    def test_terminal_setup(self):
        def check(frame):
            old = fc.join_port("192.168.1.50", frame.port)
            for found_by in ("announcement", "last IP", "scan"):
                ssh = [ip for ip in frame.with_("ssh") if found_by != "scan" or ip == V4 and ip in frame.with_("devkit")]
                with self.terminal(frame, found_by), mock.patch.object(fc, "configured_host", return_value=old):
                    found = fc.pick_host(None)
                if frame.name in frame.with_("ssh") and frame.name in frame.with_("devkit"):
                    ssh = ssh or [frame.name]  # frame.local is tried in every case
                # A paired Frame is found exactly where SSH answers, on the port it was set up on.
                self.assertEqual(bool(found), bool(ssh), (found_by, found))
                if found:
                    self.assertEqual(found[1], frame.port)
                    self.assertTrue(frame.answers(*found), found)
            with self.terminal(frame, keys=()), mock.patch.object(fc, "configured_host", return_value=old):
                found = fc.pick_host(None)
            # A first pairing can also start where only the devkit service answers: that turns SSH on.
            self.assertEqual(bool(found), bool(frame.with_("ssh") or frame.with_("devkit")), found)
            if found:
                self.assertTrue(frame.answers(*found) or found[1] == 22 and frame.answers(found[0], DEVKIT), found)
        self.for_every_frame(check)

    def test_an_announcement_that_still_lists_another_frames_address(self):
        """B's announcement still has an address that A has now. Neither may hide the other."""
        other = "192.168.1.70"
        for a_does, b_does, a_ips, order in itertools.product(
                ("both", "devkit", "ssh"), ("both", "devkit", "ssh"), ([V4], [V4, V6]), (1, -1)):
            with self.subTest(a=a_does, b=b_does, a_ips=a_ips, a_first=order == 1):
                at = {V4: a_does, V6: a_does if V6 in a_ips else None, other: b_does}

                def is_open(ip, port):
                    return port == DEVKIT and at.get(ip) in ("both", "devkit") or port == 22 and at.get(ip) in ("both", "ssh")
                lines = [f"=;wlan0;IPv4;{name};_steamos-devkit._tcp;local;{name}.local;{ip};32000;"
                         for name, ips in (("frame-a", a_ips), ("frame-b", [V4, other]))[::order] for ip in ips]
                with mock.patch.object(fc, "run_for", return_value="\n".join(lines)), \
                        mock.patch.object(fc.shutil, "which", side_effect=lambda tool: tool if "avahi" in tool else None), \
                        mock.patch.object(fc.frame_host, "which", side_effect=lambda tool: tool if "avahi" in tool else None), \
                        mock.patch.object(fc, "scan_devkits", return_value=[]), \
                        mock.patch.object(fs, "_resolve_ip", side_effect=lambda h, p: None if h.endswith(".local") else h), \
                        mock.patch.object(fs, "_tcp_probe", side_effect=lambda ip, p, t: (is_open(ip, p), 1)), \
                        mock.patch.object(fc, "fetch_login", return_value="steamos"), \
                        mock.patch.object(fc, "resolved_ips", side_effect=lambda h: [] if h.endswith(".local") else [h]), \
                        mock.patch.object(fc, "port_open", side_effect=lambda h, p=22, timeout=3: is_open(h, p)), \
                        mock.patch.object(fc, "is_devkit", side_effect=lambda h, *a, **k: is_open(h, DEVKIT)), \
                        mock.patch.object(fc, "say"), tempfile.TemporaryDirectory() as d:
                    link = mock.Mock(state={})
                    link.reg.path, link.reg.devices.return_value = Path("/nonexistent/devices.json"), []
                    rows = fs.discover_headsets(timeout=1.0, ssh_dir=Path(d) / "ssh", link=link)["candidates"]
                    found = fc.advertised_addresses(False)
                answering = {r["ip"] for r in rows if r["devkit_reachable"] or r["ssh_reachable"]}
                self.assertIn(other, answering, rows)
                self.assertTrue(answering & set(a_ips), rows)
                # Setup in a terminal sees more than one too, so it asks instead of picking one.
                self.assertIn((other, 22), found)
                self.assertGreater(len(found), 1, found)

    def test_one_frame_heard_on_two_network_cards_is_one(self):
        def heard(*cards):
            text = "\n".join(f"=;{card};IPv{6 if ':' in ip else 4};frame;_steamos-devkit._tcp;local;{name}.local;{ip};32000;"
                             for card, name, ips in cards for ip in ips)
            with mock.patch.object(fc, "run_for", return_value=text), \
                    mock.patch.object(fc.shutil, "which", side_effect=lambda tool: tool if "avahi" in tool else None), \
                    mock.patch.object(fc.frame_host, "which", side_effect=lambda tool: tool if "avahi" in tool else None):
                return fc.discover_devkit()
        one = [{"host": "frame.local", "ips": [V4, V6]}]
        self.assertEqual(heard(("wlan0", "frame", [V4, V6]), ("eth0", "frame", [V4, V6])), one)
        self.assertEqual(heard(("wlan0", "frame", [V4]), ("eth0", "frame", [V4, V6])), one)
        self.assertEqual(heard(("wlan0", "frame", [V6, V4]), ("eth0", "frame", [V4])), one)
        # The same name on two networks can be two Frames.
        self.assertEqual(heard(("wlan0", "frame", [V4]), ("eth0", "frame", ["10.0.0.5"])),
                         [{"host": "frame.local", "ips": [V4]}, {"host": "frame.local", "ips": ["10.0.0.5"]}])
        # Two Frames that both announce an address: it's listed, but as neither's.
        self.assertEqual(heard(("wlan0", "a", [V4, V6]), ("wlan0", "b", [V4, "10.0.0.5"])),
                         [{"host": "a.local", "ips": [V6]}, {"host": "b.local", "ips": ["10.0.0.5"]}, {"host": None, "ips": [V4]}])

    def test_one_devkit_answer_holds_for_every_port_of_an_ip(self):
        # The devkit service is asked once for each row, and one of those can go unanswered.
        for missed in (1, 2):
            asked = []

            def probe(ip, port, timeout):
                if port == DEVKIT and ip == V4:
                    asked.append(ip)
                    return len(asked) != missed, 1
                return (ip, port) == (V4, 2222), 1
            link = mock.Mock(state={"network": {"id": "n"}})
            link.reg.path = Path("/nonexistent/devices.json")
            link.reg.devices.return_value = [{"alias": "frame", "port": 2222, "addresses": [{"host": "192.168.1.50"}]}]
            with self.subTest(missed=missed), \
                    mock.patch.object(fc, "discover_devkit", return_value=[{"host": None, "ips": [V4]}]), \
                    mock.patch.object(fc, "scan_devkits", return_value=[]), \
                    mock.patch.object(fs, "_resolve_ip", side_effect=lambda h, p: None if h == "frame.local" else h), \
                    mock.patch.object(fs, "_tcp_probe", side_effect=probe), \
                    mock.patch.object(fc, "fetch_login", return_value="steamos"), tempfile.TemporaryDirectory() as d:
                rows = fs.discover_headsets(timeout=1.0, ssh_dir=Path(d) / "ssh", link=link)["candidates"]
                row, = [r for r in rows if r["ip"] == V4]
                self.assertEqual((row["port"], row["ssh_reachable"], row["devkit_reachable"], row["login"]),
                                 (2222, True, True, "steamos"))

    @contextlib.contextmanager
    def ssh_folder(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(fc, "SSH_DIR", Path(d)), \
                mock.patch.object(fc, "CONFIG", Path(d) / "config"):
            yield Path(d)

    def test_saved_and_read_back(self):
        for host, port in itertools.product((V4, V6, "fe80::1%en0", "frame.local"), (22, 2222, 65535)):
            with self.subTest(host=host, port=port), self.ssh_folder() as d:
                text = fc.join_port(host, port)
                self.assertEqual(fc.split_port(text), (host, port))
                fc.write_config(host, port)
                self.assertEqual(fc.configured_host(), text)
                self.assertEqual(fc.ssh_ports(text), (22,) if port == 22 else (port, 22))
                self.assertTrue(fc.is_configured(host, port, text))
                self.assertFalse(fc.is_configured(host, 2200, text))
                # The app reads the same file.
                block, = fd.parse_blocks(fd.read_config(d / "config"))
                self.assertEqual((block["hostname"], block["port"]), (host, port))
                # Typed in a terminal, or handed over by the wizard.
                with mock.patch.object(fc, "reachable", side_effect=lambda h, p: (h, p) == (host, port)), \
                        mock.patch.object(fc, "say"):
                    self.assertEqual(fc.pick_host(text), (host, port))
                    self.assertEqual(fc.pick_host(None), (host, port))
                self.assertEqual(fs.validate_host_port(text), (host, port))
        for bad in ("[fd00::60", "fd00::60]:22", "[]:22", "[fd00::60]:0", "[fd00::60]:x", "[-oProxyCommand=x]:22", "[a b]:22"):
            with self.subTest(bad), mock.patch.object(fc, "say"), mock.patch.object(fc, "reachable", return_value=True):
                self.assertIsNone(fc.pick_host(bad))

    def test_a_frame_that_keeps_changing_address_is_found_every_time(self):
        for port, order in itertools.product((22, 2222), ((V4, V6, V4), (V6, V4, V6), (V6, V6, V4))):
            with self.subTest(port=port, order=order), self.ssh_folder():
                fc.write_config("192.168.1.50", port)
                for ip in order:
                    frame = Frame(*(("both", None) if ip == V4 else (None, "both")), port)
                    with self.terminal(frame), mock.patch.object(fc, "expect_paired", return_value=True), \
                            mock.patch.object(fc, "make_key"), mock.patch.object(fc, "key_login_works", return_value=True):
                        self.assertEqual(fc.main([]), 0)
                    self.assertEqual(fc.configured_host(), fc.join_port(ip, port))


if __name__ == "__main__":
    unittest.main()
