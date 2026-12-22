"""Which network this computer is on, and whether Tailscale is up.

Frame Control remembers which of a headset's addresses worked on which network,
so it needs a stable name for "this network". The Wi-Fi name (SSID) is the
friendly one, but macOS 14+ hides it from apps without Location permission, and
wired networks have none. So every network is identified by a fingerprint of
its default gateway: the router's IP and MAC address, which stay the same for a
given home or office network. The user can give a fingerprint a name.

Runs on this computer (macOS, Linux, Windows). Python stdlib only; every probe
is a short command with a timeout, and each parser has fixtures in
tests/test_network.py.
"""
import hashlib
import ipaddress
import json
import os
import re
import socket
import subprocess
import time

import frame_host

TIMEOUT = 3


def run(argv, timeout=TIMEOUT):
    """A command's stdout, or "" if it's missing, fails or takes too long."""
    try:
        r = subprocess.run(argv, capture_output=True, stdin=subprocess.DEVNULL, timeout=timeout,
                           **({"creationflags": subprocess.CREATE_NO_WINDOW} if frame_host.WINDOWS else {}))
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return r.stdout.decode("utf-8", "replace") if r.returncode == 0 else ""


def valid_ip(text):
    if not isinstance(text, str):
        return False
    try:
        ipaddress.ip_address(text)
        return True
    except ValueError:
        return False


def norm_mac(text):
    """"b4:fb:e4:1:87:3f" or "B4-FB-E4-01-87-3F" -> "b4:fb:e4:01:87:3f"; None if it isn't a MAC."""
    if not isinstance(text, str):
        return None
    parts = re.split(r"[:-]", text.strip())
    if len(parts) != 6 or not all(re.fullmatch(r"[0-9A-Fa-f]{1,2}", p) for p in parts):
        return None
    mac = ":".join(p.lower().zfill(2) for p in parts)
    return None if mac in ("00:00:00:00:00:00", "ff:ff:ff:ff:ff:ff") else mac


# ---- default gateway -------------------------------------------------------

def parse_route_macos(text):
    """`route -n get default` -> (gateway, interface)."""
    gw = re.search(r"^\s*gateway:\s*(\S+)", text, re.M)
    iface = re.search(r"^\s*interface:\s*(\S+)", text, re.M)
    gateway = gw.group(1) if gw and valid_ip(gw.group(1)) else None
    return gateway, iface.group(1) if iface else None


def parse_route_linux(text):
    """`ip -4 route show default` -> (gateway, interface) of the lowest-metric route."""
    best = None
    for line in text.splitlines():
        m = re.search(r"^default via (\S+) dev (\S+)", line.strip())
        if not m or not valid_ip(m.group(1)):
            continue
        metric = re.search(r"\bmetric (\d+)", line)
        key = int(metric.group(1)) if metric else 0
        if best is None or key < best[0]:
            best = (key, m.group(1), m.group(2))
    return (best[1], best[2]) if best else (None, None)


def parse_route_windows(text):
    """`route print -4 0.0.0.0` -> (gateway, local IP of the interface), lowest metric wins."""
    best = None
    for line in text.splitlines():
        f = line.split()
        if len(f) == 5 and f[0] == "0.0.0.0" and f[1] == "0.0.0.0" and valid_ip(f[2]) and f[4].isdigit():
            if best is None or int(f[4]) < best[0]:
                best = (int(f[4]), f[2], f[3])
    return (best[1], best[2]) if best else (None, None)


# ---- the gateway's MAC address ----------------------------------------------

def parse_arp_macos(text, ip):
    """`arp -n IP` -> MAC ("? (192.168.1.1) at b4:fb:e4:b5:67:55 on en0 ifscope [ethernet]")."""
    m = re.search(r"\(" + re.escape(ip) + r"\) at (\S+)", text)
    return norm_mac(m.group(1)) if m else None


def parse_neigh_linux(text, ip):
    """`ip neigh show IP` -> MAC ("192.168.1.1 dev wlan0 lladdr b4:fb:... REACHABLE")."""
    for line in text.splitlines():
        f = line.split()
        if f and f[0] == ip and "lladdr" in f:
            return norm_mac(f[f.index("lladdr") + 1]) if f.index("lladdr") + 1 < len(f) else None
    return None


def parse_arp_windows(text, ip):
    """`arp -a IP` -> MAC ("  192.168.1.1           b4-fb-e4-b5-67-55     dynamic")."""
    for line in text.splitlines():
        f = line.split()
        if len(f) >= 2 and f[0] == ip:
            return norm_mac(f[1])
    return None


# ---- Wi-Fi name --------------------------------------------------------------

def parse_summary_macos(text):
    """`ipconfig getsummary IFACE` -> (ssid, is_wifi). macOS prints "<redacted>" without Location permission."""
    kind = re.search(r"^\s*InterfaceType\s*:\s*(\S+)", text, re.M)
    ssid = re.search(r"^\s*SSID\s*:\s*(.+?)\s*$", text, re.M)
    name = ssid.group(1) if ssid else None
    if name in ("<redacted>", ""):
        name = None
    return name, (kind.group(1).lower() == "wifi") if kind else None


def parse_nmcli(text):
    """`nmcli -t -f active,ssid dev wifi` -> the active SSID (colons in names come escaped as \\:)."""
    for line in text.splitlines():
        if line.startswith("yes:"):
            return line[4:].replace("\\:", ":") or None
    return None


def parse_netsh(text):
    """`netsh wlan show interfaces` -> the connected SSID (not the BSSID line)."""
    for block in re.split(r"(?=^\s*Name\s*:)", text, flags=re.M):
        state = re.search(r"^\s*State\s*:\s*(\S+)", block, re.M)
        ssid = re.search(r"^\s*SSID\s*:\s*(.+?)\s*$", block, re.M)
        if ssid and (not state or state.group(1).lower() == "connected"):
            return ssid.group(1)
    return None


# ---- Tailscale -----------------------------------------------------------------

def tailscale_cli():
    extra = []
    if frame_host.MAC:
        extra.append("/Applications/Tailscale.app/Contents/MacOS/Tailscale")
    elif frame_host.WINDOWS:
        for base in (os.environ.get("ProgramFiles"), os.environ.get("ProgramFiles(x86)")):
            if base:
                extra.append(os.path.join(base, "Tailscale", "tailscale.exe"))
    return frame_host.which("tailscale", *extra)


def parse_tailscale(text):
    """`tailscale status --json` -> {"up", "ip", "name", "tailnet", "peers": [...]}.

    Each peer: {"name", "dns" (MagicDNS name, no trailing dot), "ips", "os", "online"}.
    """
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        return {"up": False, "peers": []}
    if not isinstance(data, dict):
        return {"up": False, "peers": []}
    me = data.get("Self") if isinstance(data.get("Self"), dict) else {}
    me_ips = me.get("TailscaleIPs") if isinstance(me.get("TailscaleIPs"), list) else []
    me_dns = me.get("DNSName") if isinstance(me.get("DNSName"), str) else ""
    tailnet = (data.get("CurrentTailnet") or {}).get("Name") if isinstance(data.get("CurrentTailnet"), dict) else None
    out = {"up": data.get("BackendState") == "Running",
           "ip": next((ip for ip in me_ips if isinstance(ip, str) and "." in ip), None),
           "name": me_dns.rstrip(".") or None,
           "tailnet": tailnet, "peers": []}
    peers = data.get("Peer") if isinstance(data.get("Peer"), dict) else {}
    for p in peers.values():
        if not isinstance(p, dict):
            continue
        raw_ips = p.get("TailscaleIPs") if isinstance(p.get("TailscaleIPs"), list) else []
        name = p.get("HostName") if isinstance(p.get("HostName"), str) else ""
        dns = p.get("DNSName") if isinstance(p.get("DNSName"), str) else ""
        os_name = p.get("OS") if isinstance(p.get("OS"), str) else ""
        out["peers"].append({"name": name, "dns": dns.rstrip("."),
                             "ips": [ip for ip in raw_ips if isinstance(ip, str)],
                             "os": os_name, "online": bool(p.get("Online"))})
    return out


def tailscale_status():
    cli = tailscale_cli()
    if not cli:
        return {"up": False, "installed": False, "peers": []}
    out = parse_tailscale(run([cli, "status", "--json"], timeout=4) or "{}")
    out["installed"] = True
    return out


TAILNET_V4 = ipaddress.ip_network("100.64.0.0/10")
TAILNET_V6 = ipaddress.ip_network("fd7a:115c:a1e0::/48")


def is_tailscale(host):
    if not isinstance(host, str):
        return False
    host = host.lower().rstrip(".")
    if host.endswith(".ts.net"):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return ip in (TAILNET_V4 if ip.version == 4 else TAILNET_V6)


def guess_kind(host):
    """What sort of address a host is: mdns, tailscale, lan or manual."""
    if not isinstance(host, str):
        return "manual"
    h = host.lower().rstrip(".")
    if h.endswith(".local"):
        return "mdns"
    if is_tailscale(h):
        return "tailscale"
    try:
        ip = ipaddress.ip_address(h.split("%")[0])
        if ip.is_private or ip.is_link_local:
            return "lan"
    except ValueError:
        pass
    return "manual"


# ---- putting it together ----------------------------------------------------------

def network_id(gateway, mac):
    """A short, stable id for a network: its gateway's IP and MAC. None until both are known."""
    if not gateway or not mac:
        return None
    return "n-" + hashlib.sha1(f"{gateway}|{mac}".encode()).hexdigest()[:10]


def local_ip(towards="192.0.2.1"):
    """This computer's address on the default route (UDP connect sends nothing)."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect((towards, 9))
            return s.getsockname()[0]
    except OSError:
        return None


# Interfaces of tunnels and VPNs that go by a usual name, and of virtual machines and containers.
TUNNEL = re.compile(r"(utun|tun|tap|wg|tailscale|zt|feth|ppp|ipsec|gif|stf)")
TUNNEL_KIND = re.compile(r"\s+(tun|wireguard|ppp|vxlan|geneve|\w*gre|\w*gretap|\w*erspan|ipip|sit|ip6tnl|ip6?_?vti6?|xfrm)\s")
CONTAINER = re.compile(r"(lo|docker|veth|br-|virbr|vmnet|vmenet|bridge\d|awdl|llw)")


def parse_interfaces(text):
    """[(IPv4, interface, whether it's a tunnel)] from macOS `ifconfig` or Linux `ip -d -4 addr show`. Both
    print an interface's flags, and Linux what kind it is. A tunnel, whatever its name, is point to point or
    has no neighbours, or it's one of the kinds that carry Ethernet."""
    out, name, tunnel = [], "", False
    for line in text.splitlines():
        m = re.match(r"(?:\d+: )?([^\s:@]+)[^\s:]*: .*?<([^>]*)>", line)
        if m:
            name = m.group(1)
            tunnel = bool({"POINTOPOINT", "NOARP"} & set(m.group(2).split(",")) or TUNNEL.match(name))
        elif TUNNEL_KIND.match(line):
            tunnel = True
        m = re.match(r"\s+inet (\d+\.\d+\.\d+\.\d+)", line)
        if m:
            out.append((m.group(1), name, tunnel))
    return out


# -Physical leaves out VPN, Hyper-V and WSL adapters, whatever the language or their names.
WINDOWS_LAN = ("Get-NetAdapter -Physical | Where-Object Status -eq Up | "
               "Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue | ForEach-Object IPAddress")


def _interfaces():
    """parse_interfaces for this computer. On Windows, whatever isn't a network card counts as a tunnel."""
    if frame_host.WINDOWS:
        cards = run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", WINDOWS_LAN], timeout=8).split()
        try:
            found = socket.gethostbyname_ex(socket.gethostname())[2]
        except OSError:
            found = []
        return [(ip, "", False) for ip in cards] + [(ip, "", True) for ip in found if ip not in cards]
    return parse_interfaces(run(["ifconfig"] if frame_host.MAC else ["ip", "-d", "-4", "addr", "show"]))


def _towards_router():
    """(this computer's address on the network that Find on this network scans, the router's)."""
    router = gateway()[0]
    return (local_ip(router) if router else None) or local_ip(), router


def setup_scan_candidates():
    """What the setup wizard scans, which it does without being asked: the network that Find on this
    network scans, but nothing behind a VPN or another tunnel. That can be other people's computers."""
    local, router = _towards_router()
    links = [tunnel for ip, _, tunnel in _interfaces() if ip == local]
    if not links or any(links):
        return []
    # The network can be smaller than the /24, or a VPN can take a part of it. What leaves from another
    # address than this one isn't on it.
    return [ip for ip in local_scan_candidates(local, router, neighbour_cache()) if local_ip(ip) == local]


def lan_ips():
    """This computer's private IPv4 addresses on its own links, where the built-in mDNS query is sent. The
    one towards the router comes first. This only asks a question there: it's not what gets scanned."""
    rows = _interfaces()
    found = [_towards_router()[0], *(ip for ip, name, tunnel in rows if not tunnel and not CONTAINER.match(name))]
    if frame_host.WINDOWS:
        found += [ip for ip, _, _ in rows]
    out = []
    for text in found:
        ip = _ipv4(text)
        if ip and ip.is_private and not (ip.is_loopback or ip.is_link_local or is_tailscale(text)) and text not in out:
            out.append(text)
    return out[:8]


def _ipv4(text):
    if not isinstance(text, str):
        return None
    try:
        ip = ipaddress.ip_address(text)
    except ValueError:
        return None
    return ip if ip.version == 4 else None


def parse_neighbours(text, local, gateway=None):
    """Numeric IPv4 neighbours on this host's /24, excluding itself and its router.

    Accepts Linux `ip neigh`, macOS `arp -an` and Windows `arp -a`. The active
    search uses the same /24; the cache just puts recently seen peers first.
    """
    local_addr = _ipv4(local)
    if local_addr is None:
        return []
    subnet = ipaddress.ip_network(f"{local_addr}/24", strict=False)
    skip = {local_addr, subnet.network_address, subnet.broadcast_address}
    gw_addr = _ipv4(gateway)
    if gw_addr is not None:
        skip.add(gw_addr)
    found = []
    for match in re.finditer(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])", text):
        addr = _ipv4(match.group())
        if addr is not None and addr in subnet and addr not in skip:
            ip = str(addr)
            if ip not in found:
                found.append(ip)
    return found


def local_scan_candidates(local=None, gateway_ip=None, neighbours=""):
    """Bounded IPv4 search order for an explicit Find action; never scan a WAN."""
    addr = _ipv4(local or local_ip())
    if (addr is None or not addr.is_private or addr.is_loopback or
            addr.is_unspecified or is_tailscale(str(addr))):
        return []
    local_str = str(addr)
    subnet = ipaddress.ip_network(f"{local_str}/24", strict=False)
    recent = parse_neighbours(neighbours, local_str, gateway_ip)
    gw_addr = _ipv4(gateway_ip)
    excluded = set(recent) | {local_str}
    if gw_addr is not None:
        excluded.add(str(gw_addr))
    return recent + [str(ip) for ip in subnet.hosts() if str(ip) not in excluded]


def neighbour_cache():
    if frame_host.MAC:
        return run(["arp", "-an"])
    if frame_host.WINDOWS:
        return run(["arp", "-a"])
    return run(["ip", "-4", "neigh", "show"])


def gateway():
    """(gateway IP, interface) of the default route."""
    if frame_host.MAC:
        return parse_route_macos(run(["route", "-n", "get", "default"]))
    if frame_host.WINDOWS:
        return parse_route_windows(run(["route", "print", "-4", "0.0.0.0"]))
    return parse_route_linux(run(["ip", "-4", "route", "show", "default"]))


def gateway_mac(ip):
    if frame_host.MAC:
        return parse_arp_macos(run(["arp", "-n", ip]), ip)
    if frame_host.WINDOWS:
        return parse_arp_windows(run(["arp", "-a", ip]), ip)
    return parse_neigh_linux(run(["ip", "neigh", "show", ip]), ip)


def poke(ip):
    """Make the system look up the gateway's MAC (an ARP entry can expire)."""
    try:
        with socket.create_connection((ip, 53), timeout=0.3):
            pass
    except OSError:
        pass


def wifi(interface):
    """(ssid or None, is_wifi or None) for the default route's interface."""
    if frame_host.MAC:
        if interface:
            ssid, is_wifi = parse_summary_macos(run(["ipconfig", "getsummary", interface]))
            if ssid or is_wifi is False:
                return ssid, is_wifi
            m = re.search(r"Current Wi-Fi Network: (.+)", run(["networksetup", "-getairportnetwork", interface]))
            return (m.group(1).strip() if m else None), is_wifi
        return None, None
    if frame_host.WINDOWS:
        ssid = parse_netsh(run(["netsh", "wlan", "show", "interfaces"]))
        return ssid, True if ssid else None
    if frame_host.which("nmcli"):
        ssid = parse_nmcli(run(["nmcli", "-t", "-f", "active,ssid", "dev", "wifi"]))
    else:
        ssid = run(["iwgetid", "-r"]).strip() or None
    return ssid, True if ssid else (interface.startswith(("wl", "wlan")) if interface else None)


def fingerprint():
    """The cheap part, polled every few seconds: (gateway, interface, gateway MAC)."""
    gw, iface = gateway()
    mac = None
    if gw:
        mac = gateway_mac(gw)
        if not mac:
            poke(gw)
            mac = gateway_mac(gw)
    return gw, iface, mac


def current_network(fp=None, with_tailscale=True):
    """Everything the connection status shows about this computer's network."""
    gw, iface, mac = fp or fingerprint()
    ssid, is_wifi = wifi(iface) if gw else (None, None)
    net = {"id": network_id(gw, mac), "gateway": gw, "gateway_mac": mac, "interface": iface,
           "ssid": ssid, "wifi": is_wifi, "local_ip": local_ip(gw) if gw else None, "checked": time.time()}
    if with_tailscale:
        ts = tailscale_status()
        net["tailscale"] = {k: ts.get(k) for k in ("up", "installed", "ip", "name", "tailnet")}
    return net
