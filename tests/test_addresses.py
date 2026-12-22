"""Every kind of address a Frame can answer at, through every desktop way of finding it, and
saved and read back. docs/finding-the-frame.md has the rules.

Run: python3 -m unittest discover -s tests -p "test_addresses.py"
"""
import sandbox  # noqa: F401  (first: keeps tests off real data and services)
import contextlib
import itertools
import sys
import tempfile
import types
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
    """What answers at each address one announcement lists, on which SSH port, and which address
    has the paired headset's key: an old address can answer and belong to something else."""

    def __init__(self, v4, v6, port, name=None, key_at=()):
        self.port, self.name, self.key_at = port, name, key_at  # name: where its .local name leads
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

    def matches(self, host, port):
        return self.ip(host) in self.key_at and self.answers(host, port)

    @property
    def service(self):
        return {"host": "frame.local", "ips": list(self.at)}


class NoThread:
    """Runs at once: the stand-ins answer at once too, and thousands of real threads take minutes."""

    def __init__(self, target, args=(), daemon=None):
        self.start = lambda: target(*args)

    def join(self, timeout=None):
        pass


def frames(keys=True):
    """None: nothing lists an address of that kind. keys: also try the key at each address."""
    for v4, v6, port in itertools.product((None, *SERVICES), (None, *SERVICES), (22, 2222)):
        listed = [ip for ip, what in ((V4, v4), (V6, v6)) if what]
        for name in [None, *listed] if listed else []:
            for key_at in {(), *((ip,) for ip in listed), tuple(listed)} if keys else {()}:
                yield (Frame(v4, v6, port, name, key_at),
                       f"IPv4 {v4}, IPv6 {v6}, SSH port {port}, frame.local -> {name}, key at {key_at}")


class EveryAddress(unittest.TestCase):
    def for_every_frame(self, check, keys=True):
        count = 0
        for frame, text in frames(keys):
            count += 1
            with self.subTest(text):
                check(frame)
        self.assertEqual(count, 448 if keys else 128)

    @contextlib.contextmanager
    def terminal(self, frame, found_by="announcement", keys=("pin",), services=None):
        """Terminal setup's view of the network."""
        ips = list(frame.at)
        with mock.patch.object(fc, "discover_devkit", return_value=services or ([frame.service] if found_by == "announcement" else [])), \
                mock.patch.object(fc, "scan_devkits", return_value=[ip for ip in frame.with_("devkit") if ip == V4]
                                  if found_by == "scan" else []), \
                mock.patch.object(fc, "paired_headset", return_value=(list(keys), ips if found_by == "last IP" else [])), \
                mock.patch.object(fc, "port_open", side_effect=frame.answers), \
                mock.patch.object(fc, "is_devkit", side_effect=lambda h, *a, **k: frame.answers(h, DEVKIT)), \
                mock.patch.object(fc, "resolved_ips", side_effect=lambda h: [ip for ip in [frame.ip(h)] if ip]), \
                mock.patch.object(fc, "has_key", side_effect=lambda h, k, p=22: frame.matches(h, p)), \
                mock.patch.object(fc, "together", side_effect=lambda check, items: [check(item) for item in items]), \
                mock.patch("builtins.input", side_effect=EOFError), mock.patch.object(fc, "say"):
            yield

    def test_the_setup_wizard_lists_every_address(self):
        def check(frame):
            link = mock.Mock(state={"network": {"id": "n"}})
            link.reg.devices.return_value = [] if frame.port == 22 else [
                {"alias": "frame", "port": frame.port, "addresses": [{"host": "192.168.1.50"}]}]
            with mock.patch.object(fc, "discover_devkit", return_value=[frame.service]), \
                    mock.patch.object(fc, "scan_devkits", return_value=[]), \
                    mock.patch.object(fs, "_resolve_ip", side_effect=lambda h, p: frame.ip(h)), \
                    mock.patch.object(fs, "_tcp_probe", side_effect=lambda ip, p, t: (bool(frame.open(ip, p)), 1)), \
                    mock.patch.object(fc, "fetch_login", return_value="steamos"), \
                    mock.patch.object(fs, "threading", types.SimpleNamespace(Thread=NoThread)), \
                    tempfile.TemporaryDirectory() as d:
                rows = fs.discover_headsets(timeout=30, ssh_dir=Path(d) / "ssh", link=link)["candidates"]
            listed = [(r["host"], r["port"]) for r in rows]
            self.assertEqual(len(listed), len(set(listed)), rows)
            # Everything announced, on the usual port, and wherever SSH answers on a saved one.
            hosts = ["frame.local", *frame.at]
            self.assertEqual(set(listed), {(h, 22) for h in hosts} | {(h, frame.port) for h in hosts if frame.answers(h, frame.port)}, rows)
            for r in rows:
                self.assertEqual((r["ssh_reachable"], r["devkit_reachable"]),
                                 (frame.answers(r["host"], r["port"]), frame.answers(r["host"], DEVKIT)), r)
            # Pair with Headset needs the devkit service, so what has it comes first.
            order = [(not r["devkit_reachable"], not r["ssh_reachable"]) for r in rows]
            self.assertEqual(order, sorted(order), rows)
        self.for_every_frame(check, keys=False)  # the wizard doesn't check keys

    def test_find_on_this_network_lists_every_address(self):
        def check(frame):
            for saved in ("frame.local", V4):
                device = {"id": "d1", "alias": "frame", "port": frame.port, "addresses": [{"host": saved}]}
                link = mock.Mock(state={"network": {"id": "n"}})
                link.active_device.return_value = device

                def probe(host, port, timeout=3):
                    ip = frame.ip(host)
                    state = "unresolved" if not ip else "answered" if frame.open(ip, port) else "timeout"
                    return {"state": state, "ip": ip, "rtt_ms": 1, "detail": "test"}
                with mock.patch.object(fl, "probe", side_effect=probe), mock.patch.object(fl, "threading", types.SimpleNamespace(Thread=NoThread)), \
                        mock.patch.object(fl.frame_network, "lan_ips", return_value=[]), \
                        mock.patch.object(fl.frame_network, "neighbour_cache", return_value=""), \
                        mock.patch.object(fl.frame_network, "local_scan_candidates", return_value=[V4]), \
                        mock.patch.object(fl.frame_devices, "pinned_keys", return_value=[("ssh-ed25519", "SHA256:x")]), \
                        mock.patch.object(fl, "matches_pinned_key", side_effect=lambda ip, port, keys: frame.matches(ip, port)), \
                        mock.patch.object(fc, "discover_devkit", return_value=[frame.service]):
                    found = fl.mdns_find(link)
                rows = {r["host"]: r for r in found["hosts"]}
                self.assertEqual(len(rows), len(found["hosts"]), found)
                self.assertEqual(set(rows), {"frame.local", *frame.at}, found)
                for host, row in rows.items():
                    self.assertEqual(row["state"] == "answered", frame.answers(host, frame.port), row)
                    # Only an address that is saved says so. Any other can be added.
                    self.assertEqual(row["added"], host == saved or row["ip"] == saved, row)
                self.assertEqual(found["answered"], any(frame.matches(ip, frame.port) for ip in frame.at if ":" not in ip), found)
        self.for_every_frame(check)

    def test_find_lists_the_ip_behind_a_saved_name(self):
        # Nothing is announced: the name is all there is to go on, and its IP can be added too.
        device = {"id": "d1", "alias": "frame", "port": 22, "addresses": [{"host": "frame.local"}]}
        link = mock.Mock(state={"network": {"id": "n"}})
        link.active_device.return_value = device
        with mock.patch.object(fl, "probe", side_effect=lambda h, p, timeout=3: {
                "state": "answered" if h == "frame.local" else "unresolved", "ip": V4 if h == "frame.local" else None, "rtt_ms": 1, "detail": "x"}), \
                mock.patch.object(fl.frame_network, "lan_ips", return_value=[]), \
                mock.patch.object(fl.frame_network, "neighbour_cache", return_value=""), \
                mock.patch.object(fl.frame_network, "local_scan_candidates", return_value=[V4]), \
                mock.patch.object(fl.frame_devices, "pinned_keys", return_value=[("ssh-ed25519", "SHA256:x")]), \
                mock.patch.object(fl, "matches_pinned_key", return_value=True), \
                mock.patch.object(fc, "discover_devkit", return_value=[]):
            found = fl.mdns_find(link)
        self.assertEqual([(r["host"], r["ip"], r["state"], r["added"]) for r in found["hosts"]],
                         [("frame.local", V4, "answered", True), (V4, V4, "answered", False)])

    def test_a_name_that_answers_over_ipv6_does_not_hide_the_ipv4_address(self):
        device = {"id": "d1", "alias": "frame", "port": 22, "addresses": [{"host": "frame.local"}]}
        link = mock.Mock(state={"network": {"id": "n"}})
        link.active_device.return_value = device
        for ip in ("fe80::1%en0", V6):
            at = {"frame.local": ip, V4: V4}
            with self.subTest(ip=ip), \
                    mock.patch.object(fl, "probe", side_effect=lambda h, p, timeout=3: {
                        "state": "answered" if h in at else "unresolved", "ip": at.get(h), "rtt_ms": 1, "detail": "x"}), \
                    mock.patch.object(fl.frame_network, "lan_ips", return_value=[]), \
                    mock.patch.object(fl.frame_network, "neighbour_cache", return_value=""), \
                    mock.patch.object(fl.frame_network, "local_scan_candidates", return_value=[V4]), \
                    mock.patch.object(fl.frame_devices, "pinned_keys", return_value=[("ssh-ed25519", "SHA256:x")]), \
                    mock.patch.object(fl, "matches_pinned_key", return_value=True), \
                    mock.patch.object(fc, "discover_devkit", return_value=[]):
                found = fl.mdns_find(link)
            self.assertEqual([r["host"] for r in found["hosts"]], ["frame.local", V4])

    def test_the_wizard_still_tries_the_usual_port_after_a_custom_one(self):
        # The first search filled in port 2222, so the next one is asked for that port.
        link = mock.Mock(state={"network": {"id": "n"}})
        link.reg.devices.return_value = [{"alias": "frame", "port": 2222, "addresses": [{"host": "192.168.1.50"}]}]
        up = {(V4, 2222), (V4, DEVKIT), ("192.168.1.70", 22)}
        for scanned in (False, True):
            ips = [V4, "192.168.1.70"]
            with self.subTest(scanned=scanned), \
                    mock.patch.object(fc, "discover_devkit", return_value=[] if scanned else [{"host": None, "ips": [ip]} for ip in ips]), \
                    mock.patch.object(fc, "scan_devkits", return_value=ips), \
                    mock.patch.object(fs, "_resolve_ip", side_effect=lambda h, p: None if h == "frame.local" else h), \
                    mock.patch.object(fs, "_tcp_probe", side_effect=lambda ip, p, t: ((ip, p) in up, 1)), \
                    mock.patch.object(fc, "fetch_login", return_value="steamos"), \
                    mock.patch.object(fs, "threading", types.SimpleNamespace(Thread=NoThread)), \
                    tempfile.TemporaryDirectory() as d:
                rows = fs.discover_headsets(port=2222, timeout=30, ssh_dir=Path(d) / "ssh", link=link)["candidates"]
            self.assertEqual({(r["host"], r["port"]) for r in rows if r["ssh_reachable"]}, {(V4, 2222), ("192.168.1.70", 22)})

    def test_terminal_setup_asks_every_address_for_the_key(self):
        def check(frame):
            old = fc.join_port("192.168.1.50", frame.port)
            for found_by in ("announcement", "last IP", "scan"):
                right = [ip for ip in frame.at if frame.matches(ip, frame.port)]
                if found_by == "scan":
                    right = [ip for ip in right if ip == V4 and ip in frame.with_("devkit")]
                if frame.name and frame.matches("frame.local", frame.port) and frame.name in frame.with_("devkit"):
                    right.append(frame.name)  # frame.local is tried in every case
                with self.terminal(frame, found_by), mock.patch.object(fc, "configured_host", return_value=old):
                    found = fc.pick_host(None)
                self.assertEqual(bool(found), bool(right), (found_by, found))
                if found:
                    self.assertTrue(frame.matches(*found), (found_by, found))
        self.for_every_frame(check)

    def test_a_first_terminal_setup_never_picks_between_headsets(self):
        other = "192.168.1.70"
        a, b = {"host": "frame.local", "ips": [V4, V6]}, {"host": "frame-2.local", "ips": [other]}
        cases = {
            "one": ([a], {V4: "both", V6: "both"}, V4),
            "one, on two network cards": ([a, {**a, "ips": [V4]}], {V4: "both", V6: "both"}, V4),
            "one, pairing only over IPv6": ([a], {V6: "devkit"}, V6),
            "one, heard on a second card without an address": ([a, {**a, "ips": []}], {V4: "both"}, "frame.local"),
            "one, announced under an old and a new name": ([{**a, "ips": [V4]}, {**b, "ips": [V4]}], {V4: "both"}, "frame.local"),
            "two": ([a, b], {V4: "both", other: "both"}, None),
            "two, one asleep": ([a, b], {other: "both"}, other),
            "two with one name on two networks": ([a, {"host": "frame.local", "ips": [other]}], {V4: "both", other: "both"}, None),
            "two without names": ([{"host": None, "ips": [V4]}, {"host": None, "ips": [other]}], {V4: "both", other: "devkit"}, None),
            "two, pairing answers at one": ([a, b], {V4: "ssh", other: "devkit"}, other),
            "two, pairing answers at neither": ([a, b], {V4: "ssh", other: "ssh"}, None),
            "an old address of the other's": ([{**a, "ips": [V4]}, {**b, "ips": [V4, other]}], {V4: "both", other: "both"}, None),
            "the same, the other way round": ([{**b, "ips": [V4, other]}, {**a, "ips": [V4]}], {V4: "both", other: "both"}, None),
            "an old address, with only one address answering": ([{**a, "ips": [V4]}, {**b, "ips": [V4, other]}], {V4: "both"}, V4),
        }
        for name, (services, at, expected) in cases.items():
            with self.subTest(name):
                # The name can only be looked up where that's what is being tried.
                frame = Frame(None, None, 22, name=V4 if expected == "frame.local" else None)
                frame.at = at
                if "a new name" in name:  # both can be looked up
                    frame.ip = lambda h: V4 if h.endswith(".local") else h
                with self.terminal(frame, keys=(), services=services), \
                        mock.patch.object(fc, "configured_host", return_value=None):
                    said = []
                    with mock.patch.object(fc, "say", side_effect=said.append):
                        self.assertEqual(fc.pick_host(None), expected and (expected, 22))
                        if expected is None:  # it lists them all, and without anyone to ask, it stops
                            line, = [text for text in said if "more than one Frame" in text]
                            self.assertTrue(all(ip in line for ip in at), line)
                            self.assertEqual(fc.main([]), 1)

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
                    frame = Frame(*(("both", None) if ip == V4 else (None, "both")), port, key_at=(ip,))
                    with self.terminal(frame), mock.patch.object(fc, "expect_paired", return_value=True), \
                            mock.patch.object(fc, "make_key"), mock.patch.object(fc, "key_login_works", return_value=True):
                        self.assertEqual(fc.main([]), 0)
                    self.assertEqual(fc.configured_host(), fc.join_port(ip, port))


if __name__ == "__main__":
    unittest.main()
