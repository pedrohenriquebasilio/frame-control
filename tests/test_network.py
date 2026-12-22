"""frame_network's parsers, with what macOS, Linux and Windows print.

Run: python3 -m unittest discover -s tests
"""
import sandbox  # noqa: F401  (first: keeps tests off real data and services)
import contextlib
import itertools
import json
import sys
import unittest
from concurrent.futures import Future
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


def linux(*links):
    """`ip -4 addr show` for (name, address, flags)."""
    return "".join(f"{n}: {name}: <{flags},UP,LOWER_UP> mtu 1500 qdisc noqueue state UP group default qlen 1000\n    altname x{name}\n"
                   f"    inet {ip}/24 scope global {name}\n       valid_lft forever preferred_lft forever\n"
                   for n, (name, ip, flags) in enumerate((("lo", "127.0.0.1", "LOOPBACK"), *links), 1))


def macos(*links):
    """`ifconfig` for (name, address, flags)."""
    return "".join(f"{name}: flags=8863<UP,{flags},RUNNING> mtu 1500\n\toptions=400<CHANNEL_IO>\n\tinet {ip} netmask 0xffffff00\n" for name, ip, flags in links)


CARD, TUNNEL = "BROADCAST,MULTICAST", "POINTOPOINT,MULTICAST,NOARP"
HOME, ROUTER, ETHERNET, VPN, EXIT_NODE = "192.168.1.5", "192.168.1.1", "10.10.10.2", "10.8.0.6", "100.90.1.2"
# What this computer has, its address towards the router (None: no route to one) and towards the internet.
WIFI, WIRED = ("wlan0", HOME, CARD), ("eth0", ETHERNET, CARD)
NETWORKS = {
    "one card": ([WIFI], HOME, HOME),
    "two cards": ([WIRED, WIFI], HOME, HOME),
    "WireGuard": ([WIFI, ("wg0", VPN, TUNNEL)], HOME, VPN),
    "two cards, WireGuard": ([WIRED, WIFI, ("wg0", VPN, TUNNEL)], HOME, VPN),
    "two cards, OpenVPN": ([WIRED, WIFI, ("tun0", VPN, TUNNEL)], HOME, VPN),
    "two cards, a Tailscale exit node": ([WIRED, WIFI, ("tailscale0", EXIT_NODE, TUNNEL)], HOME, EXIT_NODE),
    "a bridge that is the LAN": ([("br-lan", HOME, CARD), WIRED], HOME, HOME),
    "a bridge that is the LAN, WireGuard": ([("br-lan", HOME, CARD), WIRED, ("wg0", VPN, TUNNEL)], HOME, VPN),
    "Docker": ([WIFI, ("docker0", "172.17.0.1", CARD), ("br-3f2a91c0de11", "172.18.0.1", CARD)], HOME, HOME),
    "a VPN replaces the route to the router": ([WIFI, ("tun0", VPN, TUNNEL)], VPN, VPN),
    "one with a name of its own does": ([WIFI, ("CloudflareWARP", VPN, TUNNEL)], VPN, VPN),
    "a tap VPN does": ([WIFI, ("tap0", VPN, CARD)], VPN, VPN),
    "only a VPN has a route": ([WIFI, ("proton0", VPN, TUNNEL)], None, VPN),
    "no route": ([WIFI], None, None),
}


class AtOnce:
    """A ThreadPoolExecutor without threads: thousands of them take minutes on a busy computer."""

    def __init__(self, max_workers):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass

    def submit(self, call, *args):
        future = Future()
        future.set_result(call(*args))
        return future


class LanAddresses(unittest.TestCase):
    def on(self, links, router, internet, system="Linux", route=None):
        """The simulated computer. route: its address towards another one."""
        names = [ip for _, ip, _ in links]
        cards = [ip for name, ip, flags in links if name in ("wlan0", "eth0")]
        text = {"Linux": linux(*links), "macOS": macos(*links), "Windows": "\r\n".join(cards) + "\r\n"}[system]
        stack = contextlib.ExitStack()
        for patch in (mock.patch.object(fn, "gateway", return_value=(ROUTER if router else None, None)),
                      mock.patch.object(fn, "local_ip", side_effect=route or (lambda towards="192.0.2.1": internet if towards == "192.0.2.1" else router or internet)),
                      mock.patch.object(fn, "run", return_value=text), mock.patch.object(fn, "neighbour_cache", return_value=""),
                      mock.patch.object(fn.socket, "gethostbyname_ex", return_value=("pc", [], names)),
                      mock.patch.object(fn.frame_host, "MAC", system == "macOS"), mock.patch.object(fn.frame_host, "WINDOWS", system == "Windows")):
            stack.enter_context(patch)
        return stack

    def test_find_and_the_wizard_scan_the_routers_network_and_nothing_else(self):
        import frame_link
        for (what, (links, router, internet)), system in itertools.product(NETWORKS.items(), ("Linux", "macOS", "Windows")):
            with self.subTest(what, system=system), self.on(links, router, internet, system):
                link = mock.Mock(state={"network": {"local_ip": router, "gateway": ROUTER if router else None}})
                link.active_device.return_value = {"id": "d1", "alias": "frame", "addresses": [{"host": "frame.local"}]}
                asked = []

                def probe(host, port, timeout=3, asked=asked):
                    asked.append(host)
                    return {"state": "unresolved", "detail": ""}
                with mock.patch.object(frame_link, "probe", probe), mock.patch("frame_discovery.discover_devkit", return_value=[]), \
                        mock.patch.object(frame_link, "ThreadPoolExecutor", AtOnce), mock.patch.object(frame_link, "as_completed", list), \
                        mock.patch.object(frame_link.frame_devices, "pinned_keys", return_value=[("ssh-ed25519", "SHA256:x")]):
                    frame_link.mdns_find(link)
                nets = {host.rsplit(".", 1)[0] for host in asked if host[0].isdigit()}
                expected = router or internet  # as before: also a VPN's, if the route to the router goes there
                self.assertEqual(nets, {expected.rsplit(".", 1)[0]} if expected and expected != EXIT_NODE else set())
                self.assertLessEqual(len(set(asked)), 255)
                # The wizard scans by itself, so never a tunnel's network. Windows says which links are network cards.
                tunnel = expected == VPN or not expected or system == "Windows" and links[0][0] == "br-lan"
                self.assertEqual({ip.rsplit(".", 1)[0] for ip in fn.setup_scan_candidates()}, set() if tunnel else nets)

    def test_the_wizard_scans_nothing_when_it_cannot_tell(self):
        for system in ("Linux", "macOS", "Windows"):
            with self.on([WIFI], HOME, HOME, system), mock.patch.object(fn, "run", return_value=""):
                self.assertEqual(fn.setup_scan_candidates(), [])

    def test_the_wizard_leaves_out_what_a_vpn_takes_from_the_lan(self):
        """A phone's hotspot is a /28, and a work VPN can have the rest of that /24. Or it takes half of a /24."""
        for local, on_the_lan in (("172.20.10.5", range(1, 15)), ("192.168.1.5", range(1, 128))):
            net = local.rsplit(".", 1)[0]

            def route(towards="192.0.2.1", local=local, net=net, on_the_lan=on_the_lan):
                return local if towards in (ROUTER, "192.0.2.1") or towards.startswith(net) and int(towards.rsplit(".", 1)[1]) in on_the_lan else VPN
            with self.subTest(local), self.on([("wlan0", local, CARD), ("utun3", VPN, TUNNEL)], local, local, route=route):
                self.assertEqual(sorted(int(ip.rsplit(".", 1)[1]) for ip in fn.setup_scan_candidates()),
                                 [n for n in on_the_lan if f"{net}.{n}" not in (local, ROUTER)])

    def test_an_ethernet_like_tunnel_is_told_apart(self):
        card = linux(("corp", VPN, CARD))
        for kind in ("tun type tap pi off vnet_hdr off", "vxlan id 42 remote 10.0.0.1", "gretap remote 10.0.0.1", "geneve id 1", "bridge forward_delay 1500", "vlan protocol 802.1Q id 10 <REORDER_HDR>", "bond mode 802.3ad"):
            text = card.replace("    altname xcorp\n", f"    link/ether 02:00:00:00:00:01 brd ff:ff:ff:ff:ff:ff promiscuity 0\n    {kind} numtxqueues 1\n")
            with self.subTest(kind), self.on([("corp", VPN, CARD)], VPN, VPN), mock.patch.object(fn, "run", return_value=text):
                self.assertEqual(bool(fn.setup_scan_candidates()), kind.split()[0] in ("bridge", "vlan", "bond"))
        # Nor if a tunnel has the card's own address too.
        with self.on([WIFI, ("wg0", HOME, TUNNEL)], HOME, HOME):
            self.assertEqual(fn.setup_scan_candidates(), [])

    def test_parse_interfaces(self):
        self.assertEqual(fn.parse_interfaces(IFCONFIG), [("127.0.0.1", "lo0", False), ("192.168.1.211", "en0", False), ("100.64.0.5", "utun4", True),
                                                         ("10.8.0.2", "utun5", True), ("169.254.213.92", "en12", False), ("192.168.64.1", "bridge100", False)])
        self.assertEqual(fn.parse_interfaces("7: eth0@if6: <BROADCAST,MULTICAST,UP> mtu 1500\n    inet 10.0.0.2/24 brd 10.0.0.255 scope global eth0\n"
                                             "9: ppp0: <POINTOPOINT,UP> mtu 1400\n    inet 10.9.0.6 peer 10.9.0.5/32 scope global ppp0\n"),
                         [("10.0.0.2", "eth0", False), ("10.9.0.6", "ppp0", True)])

    def test_the_mdns_question_goes_to_this_computers_links(self):
        """The router's first. Known tunnels, containers and Tailscale only if that's where the router is."""
        expected = {"one card": [HOME], "two cards": [HOME, ETHERNET], "two cards, WireGuard": [HOME, ETHERNET], "a bridge that is the LAN": [HOME, ETHERNET],
                    "Docker": [HOME], "two cards, a Tailscale exit node": [HOME, ETHERNET], "a VPN replaces the route to the router": [VPN, HOME], "no route": [HOME]}
        for (what, ips), system in itertools.product(expected.items(), ("Linux", "macOS")):
            with self.subTest(what, system=system), self.on(*NETWORKS[what], system):
                self.assertEqual(fn.lan_ips(), ips)
        for ips, router in ((["192.168.1.8", "169.254.1.1"], "100.64.0.5"), (["192.168.1.8"], None)):
            with self.on([("card", ip, CARD) for ip in ips], router, router, "Windows"):  # without PowerShell's answer
                self.assertEqual(fn.lan_ips(), ["192.168.1.8"])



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
