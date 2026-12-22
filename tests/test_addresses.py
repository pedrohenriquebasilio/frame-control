"""Every kind of address a Frame can answer at, through every desktop way of finding it, and
saved and read back. docs/finding-the-frame.md has the rules.

Run: python3 -m unittest discover -s tests -p "test_addresses.py"
"""
import sandbox  # noqa: F401  (first: keeps tests off real data and services)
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
import frame_discovery as discovery  # noqa: E402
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
        return {"host": "frame.local", "ips": list(self.at), "prefill": []}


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

    def test_the_setup_wizard_lists_every_address(self):
        def check(frame):
            link = mock.Mock(state={"network": {"id": "n"}})
            link.reg.devices.return_value = [] if frame.port == 22 else [
                {"alias": "frame", "port": frame.port, "addresses": [{"host": "192.168.1.50"}]}]
            with mock.patch.object(discovery, "discover_devkit", return_value=[frame.service]), \
                    mock.patch.object(discovery, "scan_devkits", return_value=[]), \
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
                        mock.patch.object(fl.frame_network, "local_ip", return_value=None), \
                        mock.patch.object(fl.frame_network, "neighbour_cache", return_value=""), \
                        mock.patch.object(fl.frame_network, "local_scan_candidates", return_value=[V4]), \
                        mock.patch.object(fl.frame_devices, "pinned_keys", return_value=[("ssh-ed25519", "SHA256:x")]), \
                        mock.patch.object(fl, "matches_pinned_key", side_effect=lambda ip, port, keys: frame.matches(ip, port)), \
                        mock.patch.object(discovery, "discover_devkit", return_value=[frame.service]):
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
                mock.patch.object(fl.frame_network, "local_ip", return_value=None), \
                mock.patch.object(fl.frame_network, "neighbour_cache", return_value=""), \
                mock.patch.object(fl.frame_network, "local_scan_candidates", return_value=[V4]), \
                mock.patch.object(fl.frame_devices, "pinned_keys", return_value=[("ssh-ed25519", "SHA256:x")]), \
                mock.patch.object(fl, "matches_pinned_key", return_value=True), \
                mock.patch.object(discovery, "discover_devkit", return_value=[]):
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
                    mock.patch.object(fl.frame_network, "local_ip", return_value=None), \
                    mock.patch.object(fl.frame_network, "neighbour_cache", return_value=""), \
                    mock.patch.object(fl.frame_network, "local_scan_candidates", return_value=[V4]), \
                    mock.patch.object(fl.frame_devices, "pinned_keys", return_value=[("ssh-ed25519", "SHA256:x")]), \
                    mock.patch.object(fl, "matches_pinned_key", return_value=True), \
                    mock.patch.object(discovery, "discover_devkit", return_value=[]):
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
                    mock.patch.object(discovery, "discover_devkit", return_value=[] if scanned else [{"host": None, "ips": [ip], "prefill": []} for ip in ips]), \
                    mock.patch.object(discovery, "scan_devkits", return_value=ips), \
                    mock.patch.object(fs, "_resolve_ip", side_effect=lambda h, p: None if h == "frame.local" else h), \
                    mock.patch.object(fs, "_tcp_probe", side_effect=lambda ip, p, t: ((ip, p) in up, 1)), \
                    mock.patch.object(fc, "fetch_login", return_value="steamos"), \
                    mock.patch.object(fs, "threading", types.SimpleNamespace(Thread=NoThread)), \
                    tempfile.TemporaryDirectory() as d:
                rows = fs.discover_headsets(port=2222, timeout=30, ssh_dir=Path(d) / "ssh", link=link)["candidates"]
            self.assertEqual({(r["host"], r["port"]) for r in rows if r["ssh_reachable"]}, {(V4, 2222), ("192.168.1.70", 22)})


# What a network tool prints for one headset: its name, IPv4 addresses and IPv6 addresses.
def avahi(name, v4, v6=()):
    rows = [("IPv4", ip) for ip in v4] + [("IPv6", ip) for ip in v6]
    return "".join(f"=;wlan0;{kind};{name};_steamos-devkit._tcp;local;{name}.local;{ip};32000;\n" for kind, ip in rows)


def dns_sd(args, headsets):
    name = next((n for n in headsets if args[2].split(".")[0] == n), None)
    if args[1] == "-B":
        return "".join(f"19:34:35.419  Add  3  15 local.  _steamos-devkit._tcp. {n}\n" for n in headsets)
    if args[1] == "-L":
        return f"19:34:44.601  {name}._steamos-devkit._tcp.local. can be reached at {name}.local.:32000 (interface 15)\n"
    name = args[3].split(".")[0]
    return "".join(f"19:34:45.000  Add  2  15 {name}.local.   {ip}   120\n" for ips in headsets[name] for ip in ips)


class WhatTheWizardFillsIn(unittest.TestCase):
    """By itself, the wizard only fills in what it did in v0.4.80: the first answering, or announced,
    address among the names and IPv4 addresses the system's own tool finds, the ones set up before and
    frame.local. Whatever else it finds now is for the user to pick."""

    def before(self, port, config, devices, probe):
        """v0.4.80's own search, which frame_connect still has."""
        targets = {}
        for host in fc.discover_devkit():
            targets.setdefault((host.rstrip("."), port), [False])[0] = True
        for host, at in [*config, *((a["host"], d["port"]) for d in devices for a in d["addresses"]), ("frame.local", port)]:
            targets.setdefault((host, at), [False])
        rows = [(not devkit, not ssh, not advertised, host, at) for (host, at), (advertised,) in targets.items()
                for ssh, devkit in [probe(host, at)] if advertised or ssh or devkit]
        return min(rows)[3:] if rows else None

    def test_only_what_it_filled_in_before(self):
        old, last, v6 = "192.168.1.50", "192.168.1.70", "fd00::60"
        tools = {"none": {}, "avahi": {"avahi-browse": "avahi-browse"}, "dns-sd": {"dns-sd": "dns-sd"}}
        announced = {"nothing": {}, "the Frame": {"frame": ([V4], [])}, "over IPv6 too": {"frame": ([V4], [v6])}, "over IPv6 only": {"frame": ([], [v6])},
                     "an old IP too": {"frame": ([old, V4], [])}, "two": {"frame": ([V4], []), "frame-2": ([last], [])}}
        up = {"nothing": {}, "the Frame": {V4: "both", v6: "both"}, "only over IPv6": {v6: "both"}, "the last IP": {last: "ssh"},
              "the last IP and the Frame": {last: "both", V4: "both"}, "the old one": {old: "ssh"}, "the old one and the Frame": {old: "ssh", V4: "devkit"}}
        saved = {"nothing": ([], None), "a name": ([{"host": "frame.local"}], 22), "an old IP": ([{"host": old}], 2222),
                 "a last IP": ([{"host": "frame.local", "last_ip": last, "last_ip_network": "n"}], 22)}
        count = filled = more = 0
        for (tool, which), (ad, headsets), (at, open_), (known, (addresses, device_port)), name in itertools.product(
                tools.items(), announced.items(), up.items(), saved.items(), (None, V4, old)):
            devices = [{"alias": "frame", "port": device_port, "addresses": addresses}] if addresses else []
            link = mock.Mock(state={"network": {"id": "n"}})
            link.reg.devices.return_value = devices

            def ip(host):
                return host if not host[0].isalpha() or ":" in host else name if host == "frame.local" else None

            def probe(host, port, open_=open_, ip=ip):
                what = open_.get(ip(host))
                return what in ("ssh", "both") and port == 22, what in ("devkit", "both")

            def tool_output(args, secs, headsets=headsets):
                return dns_sd(args, headsets) if args[0] == "dns-sd" else "".join(avahi(n, *ips) for n, ips in headsets.items())
            with self.subTest(tool=tool, announced=ad, up=at, saved=known, frame_local=name), \
                    mock.patch.object(fc.shutil, "which", side_effect=which.get), mock.patch.object(fc.frame_host, "MAC", False), \
                    mock.patch.object(fc, "run_for", side_effect=tool_output), mock.patch.object(discovery, "run_for", side_effect=tool_output), \
                    mock.patch.object(discovery.frame_mdns, "browse", return_value=[(f"{n}.local", [*a, *b]) for n, (a, b) in headsets.items()]), \
                    mock.patch.object(discovery.frame_mdns, "resolve", return_value=[]), \
                    mock.patch.object(discovery, "scan_devkits", return_value=[i for i, what in open_.items() if what != "ssh" and ":" not in i]), \
                    mock.patch.object(fs, "_resolve_ip", side_effect=lambda h, p: ip(h)), \
                    mock.patch.object(fs, "_tcp_probe", side_effect=lambda i, p, t: (True, 1) if probe(i, p)[p == DEVKIT] else (False, None)), \
                    mock.patch.object(fc, "fetch_login", return_value="steamos"), \
                    mock.patch.object(fs, "threading", types.SimpleNamespace(Thread=NoThread)), tempfile.TemporaryDirectory() as d:
                rows = fs.discover_headsets(timeout=30, ssh_dir=Path(d) / "ssh", link=link)["candidates"]
                expected = self.before(22, [], devices, probe)
            marked = [(r["host"], r["port"]) for r in rows if r["prefill"]]
            self.assertEqual(marked, [expected] if expected else [], rows)
            count, filled, more = count + 1, filled + bool(marked), more + (len(rows) > len(marked))
            for r in rows:  # by itself, never one of these
                if r["source"] == "scan" or ":" in r["host"] or (r["host"] == last and "last" in known and "two" not in ad):
                    self.assertFalse(r["prefill"], r)
        self.assertEqual(count, 3 * 6 * 7 * 4 * 3)
        self.assertGreater(min(filled, more), 300)  # the table is about something

    def test_an_edited_or_configured_address(self):
        """A typed address and an SSH entry of this app's count as set up before."""
        block = "# >>> steam-frame (frame) >>>\nHost frame\n  HostName 192.168.1.51\n  Port 2200\n# <<< steam-frame (frame) <<<\n"
        for config, typed, up, expected in ((block, [], {"192.168.1.51"}, ("192.168.1.51", 2200)), ("", ["192.168.1.52"], set(), ("192.168.1.52", 22)),
                                            (block, ["192.168.1.52"], {"192.168.1.51"}, ("192.168.1.51", 2200)), (block, [], set(), None)):
            with self.subTest(config=bool(config), typed=typed), tempfile.TemporaryDirectory() as d, \
                    mock.patch.object(discovery, "discover_devkit", return_value=[]), mock.patch.object(discovery, "scan_devkits", return_value=[V4]), \
                    mock.patch.object(fs, "_resolve_ip", side_effect=lambda h, p: None if h[0].isalpha() else h), \
                    mock.patch.object(fs, "_tcp_probe", side_effect=lambda ip, p, t: (ip in up and p != DEVKIT, 1)):
                (Path(d) / "config").write_text(config, encoding="utf-8")
                rows = fs.discover_headsets(extra_hosts=typed, timeout=1, ssh_dir=d)["candidates"]
            self.assertEqual([(r["host"], r["port"]) for r in rows if r["prefill"]], [expected] if expected else [])


if __name__ == "__main__":
    unittest.main()
