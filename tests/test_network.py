"""frame_network's parsers, with what macOS, Linux and Windows print.

Run: python3 -m unittest discover -s tests
"""
import sandbox  # noqa: F401  (first: keeps tests off real data and services)
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "ui"))

import frame_network as fn  # noqa: E402

MAC_ROUTE = """   route to: default
destination: default
       mask: default
    gateway: 192.168.1.1
  interface: en0
      flags: <UP,GATEWAY,DONE,STATIC,PRCLONING,GLOBAL>
"""
MAC_ARP = "? (192.168.1.1) at b4:fb:e4:1:87:3f on en0 ifscope [ethernet]\n"
MAC_ARP_INCOMPLETE = "? (192.168.1.1) at (incomplete) on en0 ifscope [ethernet]\n"
MAC_SUMMARY = """<dictionary> {
  BSSID : <redacted>
  ConnectionID : 1
  InterfaceType : WiFi
  LinkStatusActive : TRUE
  NetworkID : <redacted>
  SSID : <redacted>
  Security : WPA2_PSK
}"""
MAC_SUMMARY_NAMED = MAC_SUMMARY.replace("SSID : <redacted>\n  Security", "SSID : Home Net\n  Security")
MAC_SUMMARY_WIRED = "<dictionary> {\n  InterfaceType : Ethernet\n  LinkStatusActive : TRUE\n}"

LINUX_ROUTE = """default via 10.0.0.1 dev wlp2s0 proto dhcp src 10.0.0.23 metric 600
default via 192.168.50.1 dev enp3s0 proto dhcp src 192.168.50.9 metric 100
"""
LINUX_NEIGH = "192.168.50.1 dev enp3s0 lladdr 00:11:22:aa:bb:cc REACHABLE\n"
NMCLI = "no:Neighbour\nyes:Cafe\\: upstairs\nno:\n"

WIN_ROUTE = """===========================================================================
Interface List
 12...00 15 5d 01 02 03 ......Intel(R) Wi-Fi 6 AX201 160MHz
===========================================================================

IPv4 Route Table
===========================================================================
Active Routes:
Network Destination        Netmask          Gateway       Interface  Metric
          0.0.0.0          0.0.0.0     192.168.0.254    192.168.0.40     50
          0.0.0.0          0.0.0.0      192.168.1.1    192.168.1.50     35
===========================================================================
Persistent Routes:
  None
"""
WIN_ARP = """
Interface: 192.168.1.50 --- 0xc
  Internet Address      Physical Address      Type
  192.168.1.1           b4-fb-e4-b5-67-55     dynamic
"""
NETSH = """
There is 1 interface on the system:

    Name                   : Wi-Fi
    Description            : Intel(R) Wi-Fi 6 AX201 160MHz
    State                  : connected
    SSID                   : Office 5G
    BSSID                  : 12:34:56:78:9a:bc
    Network type           : Infrastructure
"""
NETSH_OFF = NETSH.replace("State                  : connected", "State                  : disconnected")

TAILSCALE = json.dumps({
    "BackendState": "Running",
    "CurrentTailnet": {"Name": "example.github"},
    "Self": {"HostName": "laptop", "DNSName": "laptop.tail1234.ts.net.", "TailscaleIPs": ["fd7a:115c:a1e0::1", "100.101.102.103"]},
    "Peer": {"nodekey:1": {"HostName": "frame", "DNSName": "frame.tail1234.ts.net.", "OS": "linux", "Online": True,
                           "TailscaleIPs": ["100.101.102.103", "fd7a:115c:a1e0::1234:5678"]},
             "nodekey:2": {"HostName": "phone", "DNSName": "phone.tail1234.ts.net.", "OS": "iOS", "Online": False,
                           "TailscaleIPs": ["100.77.1.2"]}},
})


IFCONFIG = """lo0: flags=8049<UP,LOOPBACK,RUNNING,MULTICAST> mtu 16384
\tinet 127.0.0.1 netmask 0xff000000
en0: flags=8b63<UP,BROADCAST,RUNNING> mtu 1500
\tinet6 fe80::1%en0 prefixlen 64
\tinet 192.168.1.211 netmask 0xffffff00 broadcast 192.168.1.255
utun4: flags=8051<UP,POINTOPOINT,RUNNING,MULTICAST> mtu 1280
\tinet 100.64.0.5 --> 100.64.0.5 netmask 0xffffffff
utun5: flags=8051<UP,POINTOPOINT,RUNNING,MULTICAST> mtu 1280
\tinet 10.8.0.2 --> 10.8.0.1 netmask 0xffffffff
en12: flags=8863<UP,BROADCAST,RUNNING> mtu 1500
\tinet 169.254.213.92 netmask 0xffff0000 broadcast 169.254.255.255
bridge100: flags=8863<UP,BROADCAST,RUNNING> mtu 1500
\tinet 192.168.64.1 netmask 0xffffff00 broadcast 192.168.64.255
"""
IP_ADDR = """1: lo    inet 127.0.0.1/8 scope host lo
2: eno2    inet 192.168.1.221/24 brd 192.168.1.255 scope global eno2
4: wg0    inet 10.77.77.1/30 scope global wg0
5: wlp3s0    inet 10.0.0.7/24 brd 10.0.0.255 scope global wlp3s0
8: docker0    inet 172.17.0.1/16 brd 172.17.255.255 scope global docker0
"""


class LanAddresses(unittest.TestCase):
    def lan(self, default, text, mac=False):
        with mock.patch.object(fn, "local_ip", return_value=default), mock.patch.object(fn, "run", return_value=text), \
                mock.patch.object(fn.frame_host, "MAC", mac), mock.patch.object(fn.frame_host, "WINDOWS", False):
            return fn.lan_ips()

    def test_a_vpn_on_the_default_route_does_not_hide_the_lan(self):
        for vpn in ("100.64.0.5", "10.8.0.2"):  # a Tailscale exit node, another VPN
            self.assertEqual(self.lan(vpn, IFCONFIG, mac=True), ["192.168.1.211"])

    def test_the_default_routes_network_comes_first(self):
        self.assertEqual(self.lan("10.0.0.7", IP_ADDR), ["10.0.0.7", "192.168.1.221"])
        self.assertEqual(self.lan("192.168.1.221", IP_ADDR), ["192.168.1.221", "10.0.0.7"])

    def test_without_the_tool_only_a_private_default_route_counts(self):
        self.assertEqual(self.lan("192.168.1.9", ""), ["192.168.1.9"])
        for ip in ("100.64.0.5", "8.8.8.8", None):
            self.assertEqual(self.lan(ip, ""), [])

    def test_windows_lists_its_adapters_after_the_default_route(self):
        with mock.patch.object(fn, "local_ip", return_value="100.64.0.5"), \
                mock.patch.object(fn.frame_host, "WINDOWS", True), \
                mock.patch.object(fn, "run", return_value=""), \
                mock.patch.object(fn.socket, "gethostbyname_ex", return_value=("pc", [], ["192.168.1.8", "169.254.1.1"])):
            self.assertEqual(fn.lan_ips(), ["192.168.1.8"])

    def test_windows_puts_network_cards_before_vpns_and_wsl(self):
        with mock.patch.object(fn, "local_ip", return_value="10.8.0.6"), \
                mock.patch.object(fn.frame_host, "WINDOWS", True), \
                mock.patch.object(fn, "run", return_value="192.168.1.20\r\n"), \
                mock.patch.object(fn.socket, "gethostbyname_ex",
                                  return_value=("pc", [], ["172.28.16.1", "10.8.0.6", "192.168.1.20"])):
            self.assertEqual(fn.lan_ips()[0], "192.168.1.20")

    def test_a_vpn_with_its_own_interface_name_comes_after_the_lan(self):
        for name in ("nordlynx", "proton0", "cscotun0", "CloudflareWARP", "gpd0", "ipsec0"):
            text = f"3: {name}    inet 10.5.0.2/16 scope global {name}\n" + IP_ADDR
            with self.subTest(name):
                self.assertEqual(self.lan("10.5.0.2", text), ["192.168.1.221", "10.0.0.7", "10.5.0.2"])
        # An unfamiliar name still counts when there's nothing better.
        self.assertEqual(self.lan("192.168.1.5", "2: lan0    inet 192.168.1.5/24 scope global lan0\n"), ["192.168.1.5"])


class Parsers(unittest.TestCase):
    def test_macos(self):
        self.assertEqual(fn.parse_route_macos(MAC_ROUTE), ("192.168.1.1", "en0"))
        self.assertEqual(fn.parse_route_macos("route: writing to routing socket: not in table\n"), (None, None))
        self.assertEqual(fn.parse_arp_macos(MAC_ARP, "192.168.1.1"), "b4:fb:e4:01:87:3f")  # padded
        self.assertIsNone(fn.parse_arp_macos(MAC_ARP_INCOMPLETE, "192.168.1.1"))
        self.assertIsNone(fn.parse_arp_macos(MAC_ARP, "192.168.1.10"))
        self.assertEqual(fn.parse_summary_macos(MAC_SUMMARY), (None, True))  # no Location permission
        self.assertEqual(fn.parse_summary_macos(MAC_SUMMARY_NAMED), ("Home Net", True))
        self.assertEqual(fn.parse_summary_macos(MAC_SUMMARY_WIRED), (None, False))

    def test_linux(self):
        self.assertEqual(fn.parse_route_linux(LINUX_ROUTE), ("192.168.50.1", "enp3s0"))  # lowest metric
        self.assertEqual(fn.parse_route_linux(""), (None, None))
        self.assertEqual(fn.parse_neigh_linux(LINUX_NEIGH, "192.168.50.1"), "00:11:22:aa:bb:cc")
        self.assertIsNone(fn.parse_neigh_linux("192.168.50.1 dev enp3s0 FAILED\n", "192.168.50.1"))
        self.assertEqual(fn.parse_nmcli(NMCLI), "Cafe: upstairs")
        self.assertIsNone(fn.parse_nmcli("no:Neighbour\n"))

    def test_neighbour_scan_stays_on_local_subnet(self):
        nearby = ("192.168.50.31 dev wlan0 lladdr 00:11:22:33:44:55 REACHABLE\n"
                  "192.168.51.31 dev wlan0 lladdr 00:11:22:33:44:66 STALE\n"
                  "192.168.50.1 dev wlan0 lladdr 00:11:22:33:44:77 STALE\n")
        self.assertEqual(fn.parse_neighbours(nearby, "192.168.50.9", "192.168.50.1"), ["192.168.50.31"])
        candidates = fn.local_scan_candidates("192.168.50.9", "192.168.50.1", nearby)
        self.assertEqual(candidates[0], "192.168.50.31")
        self.assertEqual(len(candidates), 252)
        self.assertNotIn("192.168.51.31", candidates)
        self.assertEqual(fn.local_scan_candidates("100.101.1.4", "100.101.1.1"), [])

    def test_neighbour_scan_skips_network_broadcast_and_non_ipv4_locals(self):
        win_arp = (
            "Interface: 192.168.50.9 --- 0xc\n"
            "  192.168.50.0          ff-ff-ff-ff-ff-ff     static\n"
            "  192.168.50.1          b4-fb-e4-b5-67-55     dynamic\n"
            "  192.168.50.31         00-11-22-33-44-55     dynamic\n"
            "  192.168.50.255        ff-ff-ff-ff-ff-ff     static\n"
        )
        self.assertEqual(fn.parse_neighbours(win_arp, "192.168.50.9", "192.168.50.1"), ["192.168.50.31"])
        candidates = fn.local_scan_candidates("192.168.50.9", "192.168.50.1", win_arp)
        self.assertEqual(candidates[0], "192.168.50.31")
        self.assertEqual(len(candidates), 252)
        self.assertNotIn("192.168.50.0", candidates)
        self.assertNotIn("192.168.50.255", candidates)
        self.assertEqual(fn.local_scan_candidates("0.0.0.0"), [])
        self.assertEqual(fn.parse_neighbours(win_arp, "fd00::1"), [])
        self.assertEqual(fn.local_scan_candidates("fd00::1"), [])
        self.assertEqual(fn.local_scan_candidates("fe80::1"), [])

    def test_windows(self):
        self.assertEqual(fn.parse_route_windows(WIN_ROUTE), ("192.168.1.1", "192.168.1.50"))
        self.assertEqual(fn.parse_arp_windows(WIN_ARP, "192.168.1.1"), "b4:fb:e4:b5:67:55")
        self.assertEqual(fn.parse_netsh(NETSH), "Office 5G")  # not the BSSID
        self.assertIsNone(fn.parse_netsh(NETSH_OFF))

    def test_netsh_handles_multiple_interfaces(self):
        second_connected = (
            "There are 2 interfaces on the system:\n\n"
            "    Name                   : Wi-Fi\n"
            "    Description            : Intel(R) Wi-Fi 6 AX201 160MHz\n"
            "    State                  : disconnected\n\n"
            "    Name                   : Wi-Fi 2\n"
            "    Description            : USB Wireless LAN\n"
            "    State                  : connected\n"
            "    SSID                   : Office 5G\n"
            "    BSSID                  : 12:34:56:78:9a:bc\n"
        )
        first_connected = (
            "There are 2 interfaces on the system:\n\n"
            "    Name                   : Wi-Fi\n"
            "    State                  : connected\n"
            "    SSID                   : Home 5G\n\n"
            "    Name                   : Wi-Fi 2\n"
            "    State                  : disconnected\n"
        )
        both_disconnected = second_connected.replace("State                  : connected", "State                  : disconnected")
        self.assertEqual(fn.parse_netsh(second_connected), "Office 5G")
        self.assertEqual(fn.parse_netsh(first_connected), "Home 5G")
        self.assertIsNone(fn.parse_netsh(both_disconnected))

    def test_mac_addresses(self):
        self.assertEqual(fn.norm_mac("B4-FB-E4-B5-67-55"), "b4:fb:e4:b5:67:55")
        for bad in ("", "(incomplete)", "ff:ff:ff:ff:ff:ff", "00:00:00:00:00:00", "b4:fb:e4:b5:67", "zz:fb:e4:b5:67:55"):
            self.assertIsNone(fn.norm_mac(bad), bad)

    def test_network_id_is_stable_and_needs_both_parts(self):
        a = fn.network_id("192.168.1.1", "b4:fb:e4:b5:67:55")
        self.assertEqual(a, fn.network_id("192.168.1.1", "b4:fb:e4:b5:67:55"))
        self.assertTrue(a.startswith("n-"))
        self.assertNotEqual(a, fn.network_id("192.168.1.1", "b4:fb:e4:b5:67:56"))  # same IP, another router
        self.assertIsNone(fn.network_id("192.168.1.1", None))
        self.assertIsNone(fn.network_id(None, "b4:fb:e4:b5:67:55"))

    def test_tailscale(self):
        ts = fn.parse_tailscale(TAILSCALE)
        self.assertTrue(ts["up"])
        self.assertEqual(ts["ip"], "100.101.102.103")
        self.assertEqual(ts["name"], "laptop.tail1234.ts.net")
        self.assertEqual(ts["tailnet"], "example.github")
        frame = ts["peers"][0]
        self.assertEqual((frame["name"], frame["dns"], frame["os"], frame["online"]),
                         ("frame", "frame.tail1234.ts.net", "linux", True))
        self.assertFalse(fn.parse_tailscale(json.dumps({"BackendState": "Stopped", "Self": {}}))["up"])
        self.assertEqual(fn.parse_tailscale("not json"), {"up": False, "peers": []})
        self.assertEqual(fn.parse_tailscale("[]"), {"up": False, "peers": []})

    def test_address_kinds(self):
        cases = {"frame.local": "mdns", "frame.local.": "mdns", "frame.tail1234.ts.net": "tailscale",
                 "100.101.102.103": "tailscale", "fd7a:115c:a1e0::1234:5678": "tailscale",
                 "192.168.1.40": "lan", "10.0.0.5": "lan", "fe80::1%en0": "lan",
                 "frame.example.com": "manual", "8.8.8.8": "manual"}
        for host, kind in cases.items():
            self.assertEqual(fn.guess_kind(host), kind, host)

    def test_valid_ip_is_tailscale_guess_kind_and_norm_mac_handle_non_strings(self):
        for bad in (None, 123, True, b"\x7f\x00\x00\x01", ["192.168.1.1"]):
            with self.subTest(bad=bad):
                self.assertFalse(fn.valid_ip(bad))
                self.assertFalse(fn.is_tailscale(bad))
                self.assertEqual(fn.guess_kind(bad), "manual")
                self.assertIsNone(fn.norm_mac(bad))

    def test_parse_tailscale_handles_malformed_self_peer_and_non_string_inputs(self):
        self.assertEqual(fn.parse_tailscale(None), {"up": False, "peers": []})
        malformed = json.dumps({"BackendState": "Running", "Self": ["bad"], "Peer": ["bad"]})
        self.assertEqual(fn.parse_tailscale(malformed),
                         {"up": True, "ip": None, "name": None, "tailnet": None, "peers": []})
        odd_fields = json.dumps({
            "BackendState": "Running",
            "Self": {"DNSName": 123, "TailscaleIPs": [None, 42, "100.64.1.2"]},
            "Peer": {"k": {"HostName": 9, "DNSName": 42, "TailscaleIPs": "not-list", "OS": 7, "Online": True}},
        })
        parsed = fn.parse_tailscale(odd_fields)
        self.assertEqual(parsed["ip"], "100.64.1.2")
        self.assertIsNone(parsed["name"])
        self.assertEqual(parsed["peers"], [{"name": "", "dns": "", "ips": [], "os": "", "online": True}])


if __name__ == "__main__":
    unittest.main()
