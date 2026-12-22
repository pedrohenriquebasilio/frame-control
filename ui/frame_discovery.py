"""Where the Frame could be on this network, for the setup wizard and Find on this network, in the
order of docs/finding-the-frame.md. The system's own mDNS tool is asked first: dns-sd (macOS;
Bonjour for Windows) or avahi-browse (Linux). Without one, or when it finds nothing, frame_mdns
asks the network itself."""
import http.client
import ipaddress
import json
import os
import shutil
import socket
from concurrent.futures import ThreadPoolExecutor

import frame_connect
import frame_host
import frame_mdns
import frame_network
from frame_connect import DEVKIT_PORT, DEVKIT_SERVICE, HOST_RE, run_for


def parse_dns_sd_addresses(text, host):
    """The addresses `dns-sd -G v4v6 HOST` printed for host."""
    rows = [line.split() for line in text.splitlines()]
    return [f[5] for f in rows
            if len(f) > 5 and f[1] == "Add" and f[4].rstrip(".").lower() == host.rstrip(".").lower()]


def usable_ips(ips):
    """The advertised addresses worth trying, IPv4 first. Link-local IPv6 needs an interface to
    go with it, and nothing on the network may send us to this computer itself."""
    out = []
    for text in ips:
        try:
            ip = ipaddress.ip_address(text)
        except ValueError:
            continue
        if not (ip.is_loopback or ip.is_multicast or ip.is_unspecified or ip.is_reserved
                or (ip.version == 6 and (ip.is_link_local or ip.ipv4_mapped))) and ip not in out:
            out.append(ip)
    return [str(ip) for ip in sorted(out, key=lambda ip: ip.version)]


def services_from(found, prefill=()):
    """(host, ips) pairs -> [{"host": name or None, "ips": [...], "prefill": [...]}], one per
    advertised headset. prefill: those of its addresses the setup wizard may fill in by itself."""
    out = []
    for host, ips in found:
        host = (host or "").rstrip(".")
        service = {"host": host if HOST_RE.fullmatch(host) else None, "ips": usable_ips(ips)}
        service["prefill"] = [at for at in (service["host"], *service["ips"]) if at in prefill]
        if (service["host"] or service["ips"]) and service not in out:
            out.append(service)
    return out


def parse_avahi(text):
    """What `avahi-browse -rpt` resolved ("=" lines), a headset's IPv4 and IPv6 lines as one."""
    found = {}
    for line in text.splitlines():
        f = line.split(";")
        if len(f) >= 9 and f[0] == "=":
            found.setdefault((f[1], f[3], f[6]), []).append(f[7])
    prefill = {at.rstrip(".") for at in frame_connect.parse_avahi(text)}
    return services_from(((host, ips) for (_, _, host), ips in found.items()), prefill)


def _dns_sd_service(dns_sd, name):
    host = frame_connect.parse_dns_sd_resolve(run_for([dns_sd, "-L", name, DEVKIT_SERVICE, "local."], 2))
    if not host or not HOST_RE.fullmatch(host):
        return None, []
    ips = usable_ips(parse_dns_sd_addresses(run_for([dns_sd, "-G", "v4v6", host], 2), host))
    return host, ips or frame_mdns.resolve(host)


def on_the_frame():
    """The phone apps' server runs on the headset itself, which has nothing to look for."""
    return os.environ.get("FRAME_LOCAL") == "1"


def discover_devkit():
    """What advertises Valve's devkit service, as services_from lists it."""
    if on_the_frame():
        return []
    found = []
    dns_sd = shutil.which("dns-sd") or ("/usr/bin/dns-sd" if frame_host.MAC and os.access("/usr/bin/dns-sd", os.X_OK) else None)
    avahi = shutil.which("avahi-browse")
    if dns_sd:
        names = frame_connect.parse_dns_sd_browse(run_for([dns_sd, "-B", DEVKIT_SERVICE, "local."], 3))[:4]
        if names:
            with ThreadPoolExecutor(max_workers=len(names)) as pool:
                pairs = list(pool.map(lambda name: _dns_sd_service(dns_sd, name), names))
            found = services_from(pairs, {host.rstrip(".") for host, _ in pairs if host})
    elif avahi:
        found = parse_avahi(run_for([avahi, "-rpt", DEVKIT_SERVICE], 5))
    return found or services_from(frame_mdns.browse(DEVKIT_SERVICE))


def has_devkit(ip, port):
    """frame_connect.is_devkit for a scan, which asks a whole network: it gives up sooner."""
    try:
        with socket.create_connection((ip, port), timeout=1):
            pass
        with frame_connect._opener.open(frame_connect.devkit_url(ip, port, "/properties.json"), timeout=2) as r:
            props = json.loads(frame_connect._read_bounded(r))
    except (OSError, http.client.HTTPException, ValueError, RecursionError):
        return False
    return isinstance(props, dict) and isinstance(props.get("login"), str)


def scan_devkits(port=DEVKIT_PORT):
    """The last resort: addresses on this computer's own private /24 where a SteamOS devkit
    service answers."""
    if on_the_frame():
        return []
    here = frame_network.scan_ips()
    if not here:
        return []
    gateway, neighbours = frame_network.gateway()[0], frame_network.neighbour_cache()
    ips = list(dict.fromkeys(ip for local in here for ip in frame_network.local_scan_candidates(local, gateway, neighbours)))
    with ThreadPoolExecutor(max_workers=64) as pool:
        hits = pool.map(lambda ip: has_devkit(ip, port), ips)
        return [ip for ip, hit in zip(ips, hits) if hit]
