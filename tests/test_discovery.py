"""Looking for a Frame on the network: ui/frame_discovery.py and its built-in mDNS query.

Run: python3 -m unittest discover -s tests -p "test_discovery.py"
"""
import sandbox  # noqa: F401  (first: keeps tests off real data and services)
import io
import socket
import struct
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "ui"))

import frame_connect as fc  # noqa: E402
import frame_discovery as find  # noqa: E402
import frame_mdns as fm  # noqa: E402

FRAME = {"host": "frame.local", "ips": ["192.168.1.50"], "prefill": []}


class Announcements(unittest.TestCase):
    def test_avahi(self):
        out = ('+;wlan0;IPv4;frame;_steamos-devkit._tcp;local\n'
               '=;wlan0;IPv6;frame;_steamos-devkit._tcp;local;frame.local;fe80::1;32000;"login=steamos"\n'
               '=;wlan0;IPv4;frame;_steamos-devkit._tcp;local;frame.local;192.168.1.50;32000;"login=steamos"\n')
        self.assertEqual(find.parse_avahi(out), [{**FRAME, "prefill": ["frame.local", "192.168.1.50"]}])
        # What terminal setup doesn't read is listed, but not for the wizard to fill in.
        out += '=;wlan0;IPv6;frame;_steamos-devkit._tcp;local;frame.local;fd00::50;32000;"login=steamos"\n'
        self.assertEqual(find.parse_avahi(out), [{"host": "frame.local", "ips": ["192.168.1.50", "fd00::50"],
                                                 "prefill": ["frame.local", "192.168.1.50"]}])

    def test_dns_sd_addresses(self):
        out = ("DATE: ---Mon 21 Dec 2026---\n"
               "Timestamp     A/R    Flags  if Hostname                               Address                                      TTL\n"
               "19:34:35.419  Add        2  15 frame.local.                           192.168.1.50                                 120\n"
               "19:34:35.420  Rmv        0  15 frame.local.                           192.168.1.51                                 120\n"
               "19:34:35.421  Add        2  15 other.local.                           192.168.1.52                                 120\n")
        self.assertEqual(find.parse_dns_sd_addresses(out, "Frame.local"), ["192.168.1.50"])

    def test_advertised_addresses_are_checked(self):
        # A reply can say anything: nothing that isn't an address on the network is tried.
        self.assertEqual(find.usable_ips(["fd00::5", "fe80::1", "127.0.0.1", "::1", "0.0.0.0", "224.0.0.251",
                                        "255.255.255.255", "::ffff:127.0.0.1", "nonsense", "192.168.1.50",
                                        "192.168.1.50"]), ["192.168.1.50", "fd00::5"])
        self.assertEqual(find.services_from([("-oProxyCommand=x", ["192.168.1.50"]), ("bad name", [])]),
                         [{"host": None, "ips": ["192.168.1.50"], "prefill": []}])


class Discovery(unittest.TestCase):
    def test_discover_devkit_uses_macos_dns_sd_fallback_when_path_is_minimal(self):
        browse = ("19:34:35.419  Add        3  15 local.               _steamos-devkit._tcp. frame\n")
        resolve = ("19:34:44.601  frame._steamos-devkit._tcp.local. can be reached at frame.local.:32000 (interface 15)\n")
        seen = []

        address = "19:34:45.000  Add        2  15 frame.local.   192.168.1.50   120\n"

        def fake_run_for(args, secs):
            seen.append(args)
            return browse if "-B" in args else resolve if "-L" in args else address

        with mock.patch.object(find.shutil, "which", return_value=None), \
             mock.patch.object(find.frame_host, "MAC", True), \
             mock.patch.object(find.os, "access", return_value=True), \
             mock.patch.object(find, "run_for", side_effect=fake_run_for):
            self.assertEqual(find.discover_devkit(), [{**FRAME, "prefill": ["frame.local"]}])
            # Only a hostname, which this computer may not be able to look up: ask for its IP.
            address = ""
            with mock.patch.object(fm, "resolve", return_value=["192.168.1.51"]) as resolved:
                self.assertEqual(find.discover_devkit(), [{"host": "frame.local", "ips": ["192.168.1.51"], "prefill": ["frame.local"]}])
            resolved.assert_called_once_with("frame.local")
        self.assertEqual(seen[0][0], "/usr/bin/dns-sd")
        self.assertEqual(seen[1][0], "/usr/bin/dns-sd")

    def test_no_native_tools_asks_the_network_itself(self):
        with mock.patch.object(find.shutil, "which", return_value=None), \
                mock.patch.object(find.frame_host, "MAC", False), \
                mock.patch.object(fm, "browse", return_value=[("frame.local", ["192.168.1.50"])]) as browse:
            self.assertEqual(find.discover_devkit(), [FRAME])
            browse.assert_called_once_with(fc.DEVKIT_SERVICE)
            with mock.patch.dict(find.os.environ, {"FRAME_LOCAL": "1"}), \
                    mock.patch.object(find, "has_devkit") as connect:
                self.assertEqual((find.discover_devkit(), find.scan_devkits()), ([], []))
                connect.assert_not_called()
            browse.assert_called_once()

    def test_scan_keeps_only_devkits_on_the_bounded_list(self):
        with mock.patch.object(find.frame_network, "scan_ips", return_value=["192.168.1.9"]), \
                mock.patch.object(find.frame_network, "gateway", return_value=("192.168.1.1", "en0")), \
                mock.patch.object(find.frame_network, "neighbour_cache", return_value=""), \
                mock.patch.object(find, "has_devkit", side_effect=lambda ip, port: ip == "192.168.1.50") as opened:
            self.assertEqual(find.scan_devkits(), ["192.168.1.50"])
            self.assertLessEqual(opened.call_count, 254)
            self.assertTrue(all(c.args[0].startswith("192.168.1.") for c in opened.call_args_list))
            opened.reset_mock()
            for ips in ([], ["100.100.1.2"], ["8.8.8.8"]):  # none, Tailscale, public
                with mock.patch.object(find.frame_network, "scan_ips", return_value=ips):
                    self.assertEqual(find.scan_devkits(), [])
            opened.assert_not_called()

    def test_a_scan_hit_must_be_a_devkit_service(self):
        replies = {b'{"login": "steamos"}': True, b'{"login": "root"}': True, b"{}": False, b"[]": False, b"not json": False,
                   b"[" * 30000 + b"]" * 30000: False, b" " * (fc.DEVKIT_MAX_BYTES + 1): False}
        for body, expected in replies.items():
            with self.subTest(body=body[:20]), mock.patch.object(find.socket, "create_connection"), \
                    mock.patch.object(fc._opener, "open", return_value=io.BytesIO(body)):
                self.assertIs(find.has_devkit("192.168.1.50", 32000), expected)
        with mock.patch.object(find.socket, "create_connection", side_effect=ConnectionRefusedError), \
                mock.patch.object(fc._opener, "open") as opened:
            self.assertFalse(find.has_devkit("192.168.1.50", 32000))
            opened.assert_not_called()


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


if __name__ == "__main__":
    unittest.main()
