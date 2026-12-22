"""Connect this computer to the Steam Frame: find it, create keys, add a `Host frame`
alias to ~/.ssh/config and get a key onto the headset. It first asks Valve's
SteamOS devkit service (port 32000) to pair, which needs only a tap on the
headset; if that service isn't there or says no, it copies the key over SSH,
asking for the Developer Mode password once. Cross-platform setup used on
macOS, Linux, and Windows (same config block as scripts/connect.sh, so either
can re-run over the other). Idempotent.

Usage: python3 ui/frame_connect.py [--alias NAME] [HOST_OR_IP[:PORT] or [IPV6]:PORT]
       python3 ui/frame_connect.py [--alias NAME] --find
           only look for the Frame: prints its address and changes nothing
       python3 ui/frame_connect.py [--alias NAME] --expect HOST
           only save the paired Frame's SSH key for HOST, for scripts/connect.sh
Env:   FRAME_USER (default steamos), FRAME_ALIAS (default frame; --alias wins, for
       terminals that don't pass the environment on, like Windows' `start`)
"""
import base64
import contextlib
import http.client
import io
import ipaddress
import json
import os
import platform
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

# The app runs this with python -I, which leaves the script's folder off sys.path.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import frame_host  # noqa: E402
import frame_mdns  # noqa: E402
import frame_network  # noqa: E402

FRAME_USER = os.environ.get("FRAME_USER", "steamos")
USER_FROM_ENV = "FRAME_USER" in os.environ
FRAME_ALIAS = os.environ.get("FRAME_ALIAS", "frame")
# $FRAME_CONTROL_SSH_DIR in tests, as frame_devices.ssh_dir(), so they never touch the real one.
SSH_DIR = Path(os.environ.get("FRAME_CONTROL_SSH_DIR") or Path.home() / ".ssh")
KEY = SSH_DIR / "id_ed25519_frame"
# The devkit service only accepts ssh-rsa keys (write_key in Valve's
# steamos-devkit-service), so pairing uses a second key next to the ed25519 one.
DEVKIT_KEY = SSH_DIR / "id_rsa_frame_devkit"
CONFIG = SSH_DIR / "config"
NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
# Both go into ~/.ssh/config, so nothing that could add a line or a directive.
for _name, _value in (("FRAME_ALIAS", FRAME_ALIAS), ("FRAME_USER", FRAME_USER)):
    if not NAME_RE.fullmatch(_value):
        sys.exit(f"{_name} must be a plain name, not {_value!r}")
BEGIN = f"# >>> steam-frame ({FRAME_ALIAS}) >>>"
END = f"# <<< steam-frame ({FRAME_ALIAS}) <<<"

# Appends the key from stdin unless it's already there. base64 keeps it intact
# through Windows' command-line quoting.
ADD_KEY = """umask 077
mkdir -p ~/.ssh
k=$(cat)
grep -qxF "$k" ~/.ssh/authorized_keys 2>/dev/null || printf '%s\\n' "$k" >> ~/.ssh/authorized_keys
"""
ADD_KEY_CMD = 'sh -c "$(echo %s | base64 -d)"' % base64.b64encode(ADD_KEY.encode()).decode()


def say(msg):
    print(msg, flush=True)


# --- Valve's SteamOS devkit pairing (steamos-devkit-service on the headset). HTTP on
# port 32000: GET /properties.json names the user to log in as; POST /register with
# "ssh-rsa <key> <comment> <magic>" shows an approve prompt in the headset (the
# comment is what it displays, 30 s to answer), then installs the key and turns sshd on.
# The prompt only appears while Steam is on Settings > Developer > Pair new host;
# otherwise /register answers 403 "please put the Steam client in pairing mode".

DEVKIT_PORT = 32000
DEVKIT_SERVICE = "_steamos-devkit._tcp"
MAGIC_PHRASE = "900b919520e4cf601998a71eec318fec"  # fixed token Valve's client appends
REGISTER_TIMEOUT = 60
PAIRING_MODE_WAIT = 120  # seconds to keep asking while the user opens "Pair new host"
DEVKIT_MAX_BYTES = 65536


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if fp is not None:
            fp.close()
        body = io.BytesIO(f"unexpected redirect (HTTP {code})".encode("ascii"))
        raise urllib.error.HTTPError(req.full_url, code, f"unexpected redirect ({msg})", headers, body)


# A LAN host: never go through an HTTP(S)_PROXY from the environment, and never follow redirects.
_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirectHandler())


def key_comment(node):
    """"frame-control@<short host name>" as one word: the headset splits the body on spaces."""
    name = re.sub(r"[^A-Za-z0-9._-]+", "-", (node or "").split(".")[0]).strip("-.") or "computer"
    return f"frame-control@{name}"


def register_body(pub, comment):
    fields = pub.split()
    if len(fields) < 2 or fields[0] != "ssh-rsa":
        raise ValueError("the devkit service only takes ssh-rsa keys")
    return f"ssh-rsa {fields[1]} {comment} {MAGIC_PHRASE}\n"


def parse_login(raw):
    """The `login` from /properties.json if it's a plain user name, else None. "root"
    means several users are configured and Valve's client switches between them; we
    can't, so it counts as no answer."""
    props = json.loads(raw)
    if not isinstance(props, dict):
        raise ValueError("properties.json isn't a JSON object")
    login = props.get("login")
    if isinstance(login, str) and NAME_RE.fullmatch(login) and login != "root":
        return login
    return None


def devkit_error(status, raw):
    """A readable reason from a failed /register: its {"error": ...} JSON, or the text."""
    text = raw.decode("utf-8", "replace").strip()
    try:
        err = json.loads(text).get("error")
    except (ValueError, AttributeError):
        err = None
    return str(err or text or f"HTTP {status}")[:300]


def devkit_url(host, port, path):
    if ":" in host:
        return f"http://[{host.replace('%', '%25')}]:{port}{path}"
    return f"http://{host}:{port}{path}"


def why(e):
    return str(getattr(e, "reason", None) or e)


def _read_bounded(resp, limit=DEVKIT_MAX_BYTES):
    data = resp.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"devkit response exceeded {limit} bytes")
    return data


def fetch_login(host, port=DEVKIT_PORT, timeout=5):
    """GET /properties.json. Raises OSError (HTTP errors included) or ValueError."""
    with _opener.open(devkit_url(host, port, "/properties.json"), timeout=timeout) as r:
        return parse_login(_read_bounded(r))


def register(host, body, port=DEVKIT_PORT, timeout=REGISTER_TIMEOUT):
    """POST /register, which waits while someone answers the prompt. -> (ok, message)"""
    req = urllib.request.Request(devkit_url(host, port, "/register"), data=body.encode("ascii"),
                                 headers={"Content-Type": "text/plain"}, method="POST")
    try:
        with _opener.open(req, timeout=timeout) as r:
            return True, _read_bounded(r).decode("utf-8", "replace").strip()
    except urllib.error.HTTPError as e:
        with e:
            return False, devkit_error(e.code, e.read(DEVKIT_MAX_BYTES))
    except (OSError, http.client.HTTPException, ValueError) as e:
        return False, f"no answer ({why(e)})"


def devkit_pair(host, pub, comment, port=DEVKIT_PORT, on_login=None):
    """The password-free route. -> None once paired, else the reason, which means: fall
    back to copying the key with the password. on_login(user) runs before the prompt
    with the login properties.json names, so the fallback uses that user too."""
    try:
        login = fetch_login(host, port)
    except (OSError, http.client.HTTPException, ValueError) as e:
        return f"devkit service not reachable on port {port}: {why(e)}"
    if login and on_login:
        on_login(login)
    say("    In the headset: Steam Settings > Developer > Pair new host, then approve the request")
    try:
        body = register_body(pub, comment)
    except ValueError as e:
        return f"devkit pairing failed: {e}"
    ok, msg = register(host, body, port)
    # The headset refuses at once unless Steam is on its "Pair new host" screen
    # (verified on a Frame, 2026-09-26), so keep asking while the user opens it.
    deadline = time.monotonic() + PAIRING_MODE_WAIT
    while not ok and "pairing mode" in msg and time.monotonic() < deadline:
        time.sleep(3)
        ok, msg = register(host, body, port)
    return None if ok else f"devkit pairing failed: {msg}"


def join_port(host, port):
    """One text for an address, which split_port reads back: "host", "host:2222" or "[fd00::5]:2222"."""
    if port == 22:
        return host
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


def split_port(arg):
    """"host:2222" -> ("host", 2222), "[fd00::5]:2222" -> ("fd00::5", 2222); anything else, a
    plain IPv6 address too, keeps port 22."""
    if arg.startswith("[") and arg.endswith("]"):
        return arg[1:-1], 22
    host, sep, port = arg.rpartition(":")
    bracketed = host.startswith("[") and host.endswith("]")
    if bracketed:
        host = host[1:-1]
    if sep and host and port.isascii() and port.isdigit() and (bracketed or ":" not in host):
        num = int(port)
        if 1 <= num <= 65535:
            return host, num
        raise ValueError(f"port must be 1-65535, not {port}")
    return arg, 22


def port_open(host, port=22, timeout=3):
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except (OSError, UnicodeError):
        return False


def reachable(host, port):
    """sshd, or the devkit service, which turns sshd on once a pairing is approved."""
    try:
        socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError:
        return False
    return port_open(host, port) or port_open(host, DEVKIT_PORT)


# --- Finding the Frame, in the order of docs/finding-the-frame.md. The system's own mDNS
# tool is asked first: dns-sd (macOS; Bonjour for Windows) or avahi-browse (Linux). Without
# one, or when it finds nothing, frame_mdns asks the network itself.

def run_for(args, seconds):
    """What a command printed within `seconds`; dns-sd never exits by itself."""
    try:
        out = subprocess.run(args, capture_output=True, timeout=seconds).stdout
    except subprocess.TimeoutExpired as e:
        out = e.stdout
    except OSError:
        out = b""
    return (out or b"").decode("utf-8", "replace")


def parse_dns_sd_browse(text):
    """Instance names from `dns-sd -B _steamos-devkit._tcp`, deduplicated, in order."""
    pat = re.compile(r"\sAdd\s+\d+\s+\d+\s+\S+\s+" + re.escape(DEVKIT_SERVICE) + r"\.\s+(.+?)\s*$")
    names = []
    for line in text.splitlines():
        m = pat.search(line)
        if m and m.group(1) not in names:
            names.append(m.group(1))
    return names


def parse_dns_sd_resolve(text):
    """The target host from `dns-sd -L` ("... can be reached at frame.local.:32000")."""
    m = re.search(r"can be reached at (\S+?)\.?:\d+", text)
    return m.group(1) if m else None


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


def services_from(found):
    """(host, ips) pairs -> [{"host": name or None, "ips": [...]}], one per advertised headset."""
    out = []
    for host, ips in found:
        host = (host or "").rstrip(".")
        service = {"host": host if HOST_RE.fullmatch(host) else None, "ips": usable_ips(ips)}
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
    return services_from((host, ips) for (_, _, host), ips in found.items())


def _dns_sd_service(dns_sd, name):
    host = parse_dns_sd_resolve(run_for([dns_sd, "-L", name, DEVKIT_SERVICE, "local."], 2))
    if not host or not HOST_RE.fullmatch(host):
        return None, []
    ips = usable_ips(parse_dns_sd_addresses(run_for([dns_sd, "-G", "v4v6", host], 2), host))
    return host, ips or frame_mdns.resolve(host)


def on_the_frame():
    """The phone apps' server runs on the headset itself, which has nothing to look for."""
    return os.environ.get("FRAME_LOCAL") == "1"


def discover_devkit():
    """What advertises Valve's devkit service: [{"host": name or None, "ips": [...]}]."""
    if on_the_frame():
        return []
    found = []
    dns_sd = shutil.which("dns-sd") or ("/usr/bin/dns-sd" if frame_host.MAC and os.access("/usr/bin/dns-sd", os.X_OK) else None)
    avahi = shutil.which("avahi-browse")
    if dns_sd:
        names = parse_dns_sd_browse(run_for([dns_sd, "-B", DEVKIT_SERVICE, "local."], 3))[:4]
        if names:
            with ThreadPoolExecutor(max_workers=len(names)) as pool:
                found = services_from(pool.map(lambda name: _dns_sd_service(dns_sd, name), names))
    elif avahi:
        found = parse_avahi(run_for([avahi, "-rpt", DEVKIT_SERVICE], 5))
    return found or services_from(frame_mdns.browse(DEVKIT_SERVICE))


def scan_devkits(port=DEVKIT_PORT):
    """The last resort: addresses on this computer's own private /24 where a SteamOS devkit
    service answers."""
    if on_the_frame():
        return []
    here = frame_network.lan_ips()
    if not here:
        return []
    ips = frame_network.local_scan_candidates(here[0], frame_network.gateway()[0], frame_network.neighbour_cache())
    with ThreadPoolExecutor(max_workers=64) as pool:
        hits = pool.map(lambda ip: port_open(ip, port, timeout=1) and is_devkit(ip, port, timeout=2), ips)
        return [ip for ip, hit in zip(ips, hits) if hit]


HOST_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9.:%-]*")


def is_devkit(host, port=DEVKIT_PORT, timeout=5):
    """Whether a SteamOS devkit service answers at host, as it does on a Frame in Developer Mode:
    its properties.json names a login. Anything else on that port (or a reply that can't be read,
    nested past Python's limit included) is not one."""
    try:
        with _opener.open(devkit_url(host, port, "/properties.json"), timeout=timeout) as r:
            props = json.loads(_read_bounded(r))
    except (OSError, http.client.HTTPException, ValueError, RecursionError):
        return False
    return isinstance(props, dict) and isinstance(props.get("login"), str)


def resolved_ips(host):
    """host's addresses, IPv4 first."""
    try:
        infos = socket.getaddrinfo(host, 22, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        return []
    return list(dict.fromkeys(info[4][0] for info in sorted(infos, key=lambda info: info[0] != socket.AF_INET)))


def together(check, items):
    """check() of every item at once, in order, so one that doesn't answer can't hold up the rest."""
    items = list(items)
    if not items:
        return []
    with ThreadPoolExecutor(max_workers=min(64, len(items))) as pool:
        return list(pool.map(check, items))


def ssh_ports(configured):
    """The SSH ports to look for a headset on: one set up on another port keeps it when its
    address changes."""
    try:
        port = split_port(configured)[1] if configured else 22
    except ValueError:
        port = 22
    return (port, 22) if port != 22 else (22,)


def usable(host, paired, ports=(22,)):
    """The addresses, [(host, port)], setup can go on with at host: every port that answers for
    a paired headset, since only one may have its key. Approving a first pairing turns SSH on,
    so until then the devkit service is enough."""
    found = [(host, port) for port in ports if port_open(host, port)]
    if paired:
        return found
    return found[:1] or ([(host, 22)] if is_devkit(host) else [])


def shown(host, port):
    return host if port == 22 else f"{host} port {port}"


def apart(ips, others):
    """Whether these can't be one headset's IPs: IPv4 addresses in both, and none in common. An
    IPv6 address alone says nothing, since a name may lead to one that wasn't announced."""
    return not set(ips) & set(others) and all(any(":" not in ip for ip in some) for some in (ips, others))


def advertised_headsets(paired, ports=(22,)):
    """[[(host, port), ...], ...]: for each advertised headset, its addresses that answer."""
    say(f"  - asking mDNS for {DEVKIT_SERVICE}")

    def candidates(service):
        host, ips = service["host"], service["ips"]
        # The name outlives a new DHCP lease, so it's used if this computer can look it up. A
        # paired headset's must lead to an IP announced with it.
        return ([host] if host and (not paired or not ips or set(resolved_ips(host)) & set(ips)) else []) + ips

    services = discover_devkit()
    headsets = together(candidates, services)
    hosts = list(dict.fromkeys(h for headset in headsets for h in headset))
    answers = dict(zip(hosts, together(lambda h: usable(h, paired, ports), hosts)))
    for h in hosts:
        if not answers[h]:
            say(f"  - {h}: advertised, but SSH isn't reachable there")
    out = []
    for service, headset in zip(services, headsets):
        found = [at for h in headset for at in answers[h]]
        # One headset can be heard on several network cards, with other addresses on each.
        same = next((at for s, at in out if s["host"] and s["host"] == service["host"] and not apart(s["ips"], service["ips"])), None)
        if same is not None:
            same += [at for at in found if at not in same]
        elif found:
            out.append((service, found))
    return [found for _, found in out]


def named_addresses(paired, ports=(22,)):
    # A guessed name can land on any SSH server: a network whose DNS answers every name (a
    # wildcard record for a reverse proxy, say) sends "frame" there. So it must be a devkit.
    names = list(dict.fromkeys([f"{FRAME_ALIAS}.local", "frame.local", FRAME_ALIAS]))
    for name, (ssh, devkit) in zip(names, together(lambda n: (usable(n, True, ports), is_devkit(n)), names)):
        if devkit and (ssh or not paired):
            return ssh if paired else ssh[:1] or [(name, 22)]
        say(f"  - {name}: answers SSH, but no SteamOS devkit service there: not a Frame" if ssh else
            f"  - {name}: not resolvable, or port {ports[0]} closed")
    return []


def scanned_addresses(paired, ports=(22,)):
    say("  - checking this network's own addresses for a SteamOS devkit service")
    ips = scan_devkits()
    out = []
    for ip, ssh in zip(ips, together(lambda ip: usable(ip, True, ports), ips)):
        if paired and not ssh:
            say(f"  - {ip}: a SteamOS devkit service, but SSH isn't reachable there")
        out += ssh if paired else ssh[:1] or [(ip, 22)]
    return out


# Exit code when a paired headset's saved key can't be used. Another address won't help, so
# neither main nor scripts/connect.sh asks for one.
KEY_PROBLEM = 2


def known_name(host, port=22):
    """host as ssh writes it in known_hosts."""
    return host.lower() if port == 22 else f"[{host.lower()}]:{port}"


def known_keys(host, port=22):
    """[(type, blob)] that ssh's known_hosts has for an address. Raises OSError if it can't be
    read, which isn't the same as having none."""
    path = SSH_DIR / "known_hosts"
    try:
        path.open("rb").close()
    except FileNotFoundError:
        return []
    r = frame_host.run_ssh(["ssh-keygen", "-F", known_name(host, port), "-f", str(path)],
                           capture_output=True, stdin=subprocess.DEVNULL, text=True, encoding="utf-8",
                           errors="replace", timeout=5)
    if r.returncode not in (0, 1):  # 1: nothing saved for it
        raise OSError(f"ssh-keygen couldn't search {path}: {(r.stderr or '').strip()}")
    fields = [line.split() for line in (r.stdout or "").splitlines() if line and line[0] not in "#@"]
    return [(f[1], f[2]) for f in fields if len(f) >= 3]


def expect_keys(host, port, keys):
    """Save a paired headset's keys for an address it was found at, before anything logs in
    there. A key scan only shows that the host knows the public key; ssh makes it prove it
    has the private one, and host_key_check refuses any other key."""
    have = known_keys(host, port)
    lines = [f"{known_name(host, port)} {kind} {blob}\n" for kind, blob in keys if (kind, blob) not in have]
    if not lines:
        return
    make_ssh_dir()
    with open(SSH_DIR / "known_hosts", "a+b") as fh:
        if fh.tell():
            fh.seek(-1, os.SEEK_END)
            if fh.read(1) != b"\n":
                lines.insert(0, "\n")
        fh.write("".join(lines).encode())


def host_key_check(host, port=22):
    """StrictHostKeyChecking for a login: a first-seen key is trusted (as the prompt ssh-copy-id
    shows would) only where no key is saved for the address yet."""
    try:
        return "yes" if known_keys(host, port) else "accept-new"
    except (OSError, subprocess.TimeoutExpired):
        return "yes"


def paired_headset(configured):
    """(keys, last IPs) already saved for this alias's headset. The keys, [(type, blob)],
    are Frame Control's pin, else what ssh's known_hosts has for the configured address.
    Raises OSError or ValueError if the headset had a key that can't be found or read."""
    import frame_devices
    registry = frame_devices.Registry()
    with contextlib.suppress(FileNotFoundError):  # Registry takes a damaged list for an empty one
        try:
            json.loads(registry.path.read_text(encoding="utf-8"))
        except ValueError as e:
            raise ValueError(f"Frame Control's list of headsets is damaged. Restore {registry.path}, "
                             f"or move it away and set up your headsets again ({e})") from e
    device = registry.by_alias(FRAME_ALIAS)
    pins = [(kind, blob) for kind, blob, _ in frame_devices.pinned_entries(device["id"])] if device else []
    if pins:
        return pins, usable_ips(a["last_ip"] for a in device.get("addresses") or [] if a.get("last_ip"))
    keys = known_keys(*split_port(configured)) if configured else []
    if not keys and device and frame_devices.identity_established(device):
        raise ValueError("it's missing or damaged. In Frame Control, open Devices and use Check its key")
    return keys, []


def has_key(host, keys, port=22):
    """Whether host shows one of the keys. It's a hint, not proof: see expect_keys."""
    import frame_devices
    import frame_link
    saved = [(kind, frame_devices.fingerprint(blob)) for kind, blob in keys]
    return any(frame_link.matches_pinned_key(ip, port, saved) for ip in resolved_ips(host)[:2])


def first_addresses(ports=(22,)):
    """Where a first pairing can start: one address, or several if they may be different headsets.
    Only the devkit service shows that a SteamOS headset is there, and pairing with it needs no
    password. So an address where it answers comes first, frame.local before the advertised ones."""
    headsets = advertised_headsets(False, ports)
    names = named_addresses(False, ports)  # only where the devkit service answers
    hosts = list(dict.fromkeys(host for headset in [names, *headsets] for host, _ in headset))
    devkits = dict(zip(hosts, together(is_devkit, hosts)))
    ips = {host: resolved_ips(host) or [host] for host in hosts}

    def ips_of(headset):
        return [ip for host, _ in headset for ip in ips[host]]

    pairing = [found for headset in headsets if (found := [at for at in headset if devkits[at[0]]])]
    if names:
        same = next((headset for headset in pairing if names[0] in headset or set(ips_of(names)) & set(ips_of(headset))), None)
        if same is None:
            pairing.insert(0, names)
        else:
            same[:] = names + [at for at in same if at not in names]
    headsets = pairing or headsets
    found = [at for headset in headsets for at in headset]
    several = len(headsets) > 1 and len({ips[host][0] for host, _ in found}) > 1 and \
        not (pairing and set.intersection(*(set(ips[host]) for host, _ in found)))
    # Two headsets can answer to one name: it leads to one, and is announced with the other's IP.
    several = several or any(headset[0][0] not in ips_of(headset[:1]) and apart(ips_of(headset[:1]), ips_of(headset[1:]))
                             for headset in pairing)
    return found if several else found[:1]


def find_address(configured=None, ports=None):
    """Look for the Frame without being told where it is. -> (host, port) or None. An already
    paired headset is only accepted elsewhere if it shows the SSH key saved for it."""
    ports = ports or ssh_ports(configured)
    try:
        keys, last_ips = paired_headset(configured)
    except (OSError, ValueError, subprocess.TimeoutExpired) as e:
        # Not the same as having no saved key, which would allow a first pairing.
        say(f"  - couldn't read the SSH key saved for '{FRAME_ALIAS}': {e}")
        raise SystemExit(KEY_PROBLEM) from e

    def last_addresses(paired, ports):
        return [at for found in together(lambda ip: usable(ip, paired, ports), last_ips) for at in found]

    def advertised(paired, ports):
        return [at for headset in advertised_headsets(paired, ports) for at in headset]

    if not keys:
        found = first_addresses(ports) or scanned_addresses(False, ports)
        if len(found) > 1:
            say(f"  - more than one Frame answers: {', '.join(shown(*at) for at in dict.fromkeys(found))}. "
                "Type the address of yours")
        return found[0] if len(found) == 1 else None
    for look in (advertised, last_addresses, named_addresses, scanned_addresses):
        found = list(dict.fromkeys(look(True, ports)))
        for at, ok in zip(found, together(lambda at: has_key(at[0], keys, at[1]), found)):
            if ok:
                return at
            say(f"  - {shown(*at)}: not the headset '{FRAME_ALIAS}' is paired with (a different SSH key). "
                "Type this address to set it up anyway")
    return None


def is_configured(host, port, configured):
    return bool(configured) and known_name(host, port) == known_name(*split_port(configured))


def expect_paired(host, port, configured):
    """Hold a headset that was looked up, or is already set up, to its saved keys. The app moves
    the alias to whichever address last worked and keeps the key in a file of its own, so ssh's
    known_hosts may have nothing for the configured address either. -> whether that worked."""
    try:
        expect_keys(host, port, paired_headset(configured)[0])
        return True
    except (OSError, ValueError, subprocess.TimeoutExpired) as e:
        say(f"Couldn't hold {host} to the SSH key saved for '{FRAME_ALIAS}': {e}")
        return False


def pick_host(arg):
    configured = None if arg else configured_host()
    known = arg or configured
    if known:
        try:
            host, port = split_port(known)
        except ValueError as e:
            say(f"  - {known}: {e}")
        else:
            if not HOST_RE.fullmatch(host):
                say(f"  - {known!r} isn't a host name or IP address")
                return None
            if reachable(host, port):
                return host, port
            say(f"  - {known}: not resolvable, or ports {port} and {DEVKIT_PORT} closed")
    if arg:
        return None
    return find_address(configured)


def make_ssh_dir():
    # Windows: no mode. Python 3.12.4+ turns 0o700 into an owner-only ACL, which locks
    # the user out if the folder's owner is Administrators; the profile's ACL suffices.
    if os.name == "nt":
        SSH_DIR.mkdir(exist_ok=True)
    else:
        SSH_DIR.mkdir(mode=0o700, exist_ok=True)


def make_key(path, kind, comment):
    if path.exists():
        say(f"    exists: {path}")
        return
    bits = ["-b", "3072"] if kind == "rsa" else []
    subprocess.run(["ssh-keygen", "-q", "-t", kind, *bits, "-N", "", "-C", comment, "-f", str(path)], check=True)
    say(f"    created {path}")


def config_block(host, port=22, user=FRAME_USER):
    return [BEGIN, f"Host {FRAME_ALIAS}", f"  HostName {host.replace('%', '%%')}", *([f"  Port {port}"] if port != 22 else []),
            f"  User {user}",
            "  IdentityFile ~/.ssh/id_ed25519_frame", "  IdentityFile ~/.ssh/id_rsa_frame_devkit",
            "  IdentitiesOnly yes", "  ServerAliveInterval 30", "Host *", END]


class config_lock:
    """The lock Frame Control takes to edit ~/.ssh/config (frame_devices.file_lock), so a
    running app and this setup never write over each other's change."""

    def __enter__(self):
        self.fh = open(SSH_DIR / "config.frame-control.lock", "a+")
        try:
            for _ in range(300):
                try:
                    if os.name == "nt":
                        import msvcrt
                        self.fh.seek(0)
                        msvcrt.locking(self.fh.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl
                        fcntl.lockf(self.fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    return self
                except OSError:
                    time.sleep(0.1)
            return self  # 30 s: go ahead rather than fail the setup
        except BaseException:
            self.fh.close()
            raise

    def __exit__(self, *exc):
        try:
            if os.name == "nt":
                import msvcrt
                self.fh.seek(0)
                msvcrt.locking(self.fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.lockf(self.fh, fcntl.LOCK_UN)
        except OSError:
            pass
        self.fh.close()
        return False


def write_config(host, port=22, user=FRAME_USER):
    make_ssh_dir()
    with config_lock():
        _write_config(host, port, user)


def split_config():
    """~/.ssh/config as (our managed block's lines, the rest)."""
    old = CONFIG.read_text(encoding="utf-8") if CONFIG.exists() else ""
    block, kept, inside = [], [], False
    for line in old.splitlines():
        inside = inside or line == BEGIN
        (block if inside or line == END else kept).append(line)
        inside = inside and line != END
    return block, kept


def restore_config(block):
    """Put the alias back as it was, after a setup that didn't reach the user's Frame. The next
    one would otherwise take the address it left behind for a headset that was set up."""
    with config_lock():
        _write_block(block)


def _write_config(host, port, user):
    _write_block(config_block(host, port, user))


def _write_block(block):
    """Replace our managed block and put it first: ssh uses the first value it sees per
    option. The trailing "Host *" returns the rest of the file to global scope."""
    kept = split_config()[1]
    tmp = CONFIG.with_name(f"config.frame-control.{os.getpid()}.tmp")
    try:
        tmp.write_text("\n".join(block + kept) + "\n", encoding="utf-8")
        if not frame_host.make_private(tmp):
            say("    couldn't make ~/.ssh/config private; if ssh says \"Bad owner or permissions\", "
                "Frame Control repairs it when it next connects")
        # On Windows a running ssh.exe (Frame Control's own, say) keeps the config open
        # and locked, so the swap can fail for a moment; keep trying for a while.
        for attempt in range(60):
            try:
                os.replace(tmp, CONFIG)
                return
            except PermissionError:
                if attempt == 0:
                    say("    ~/.ssh/config is in use by another ssh; waiting for it...")
                time.sleep(0.5)
        raise SystemExit("~/.ssh/config stayed locked by another program. Quit Frame Control "
                         "and any ssh windows, then run the setup again.")
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def key_login_works():
    try:
        host, port = split_port(configured_host() or FRAME_ALIAS)
        return frame_host.run_ssh(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5",
                                   "-o", f"StrictHostKeyChecking={host_key_check(host, port)}", FRAME_ALIAS, "true"],
                                  capture_output=True, timeout=15).returncode == 0
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return False


def configured_user():
    """The User in our managed block, so a re-run keeps one the headset named earlier."""
    if not CONFIG.exists():
        return None
    try:
        lines = CONFIG.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return None
    inside = False
    for line in lines:
        if line in (BEGIN, END):
            inside = line == BEGIN
        elif inside and line.startswith("  User "):
            name = line[7:].strip()
            return name if NAME_RE.fullmatch(name) else None
    return None


def configured_host():
    """Reuse the last configured route (including custom port) before trying .local."""
    if not CONFIG.exists():
        return None
    try:
        lines = CONFIG.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return None
    inside, host, port = False, None, None
    for line in lines:
        if line in (BEGIN, END):
            inside = line == BEGIN
        elif inside and line.startswith("  HostName "):
            cand = line[11:].strip().replace("%%", "%")
            if HOST_RE.fullmatch(cand):
                host = cand
        elif inside and line.startswith("  Port "):
            cand = line[7:].strip()
            if cand.isascii() and cand.isdigit() and 1 <= int(cand) <= 65535:
                port = int(cand)
    if not host:
        return None
    return join_port(host, port or 22)


def pair_with_devkit(host, port, user):
    """Try devkit pairing and confirm key login. -> (user, None) or (user, reason to fall back)."""
    say("==> Pairing through the headset's SteamOS devkit service (no password)")
    chosen = [user]

    def use_login(login):
        if login == chosen[0]:
            return
        if USER_FROM_ENV:
            say(f"    the headset logs in as '{login}'; keeping FRAME_USER={user}")
        else:
            chosen[0] = login
            say(f"    the headset logs in as '{login}'")
            write_config(host, port, login)

    try:
        pub = DEVKIT_KEY.with_suffix(".pub").read_text(encoding="utf-8")
    except OSError as e:
        return user, f"can't read the pairing key: {e}"
    reason = devkit_pair(host, pub, key_comment(platform.node()), on_login=use_login)
    if reason:
        return chosen[0], reason
    # The approval is what turns sshd on, so it may take a moment to answer.
    for _ in range(10):
        if key_login_works():
            return chosen[0], None
        time.sleep(1)
    return chosen[0], "paired, but key login still fails"


def agreed(question):
    """Whether the user says yes. No is the default, and the answer when there's nobody to ask."""
    try:
        return input(question).strip().lower() in ("y", "yes")
    except (EOFError, KeyboardInterrupt):
        return False


def use_alias(alias):
    """--alias: set up another headset under its own ~/.ssh/config alias (Devices tab)."""
    global FRAME_ALIAS, BEGIN, END
    if not NAME_RE.fullmatch(alias):
        sys.exit(f"--alias must be a plain name, not {alias!r}")
    FRAME_ALIAS = alias
    BEGIN = f"# >>> steam-frame ({FRAME_ALIAS}) >>>"
    END = f"# <<< steam-frame ({FRAME_ALIAS}) <<<"


def main(argv):
    if argv and argv[0] in ("-h", "--help"):
        sys.exit(__doc__)
    if len(argv) >= 2 and argv[0] == "--alias":
        use_alias(argv[1])
        argv = argv[2:]
    if argv == ["--find"]:
        with contextlib.redirect_stdout(sys.stderr):
            found = find_address(configured_host(), (22,))  # scripts/connect.sh sets up port 22 only
        if found:
            print(found[0])
        return 0 if found else 1
    if len(argv) == 2 and argv[0] == "--expect":
        with contextlib.redirect_stdout(sys.stderr):
            return 0 if expect_paired(argv[1], 22, configured_host()) else KEY_PROBLEM
    say("==> Looking for the Steam Frame")
    arg, configured = (argv[0] if argv else None), configured_host()
    found = pick_host(arg)
    while not found:
        say("Could not reach the Frame over SSH.")
        say("Check: headset awake; Developer Mode on and a user password set; same network; no client isolation.")
        if frame_host.MAC:
            say("On macOS, also check System Settings > Privacy & Security > Local Network.")
        try:
            typed = input("Type the Frame's IP address (Quick Settings shows it), or press Enter to quit: ").strip()
        except (EOFError, KeyboardInterrupt):
            typed = ""
        if not typed:
            return 1
        arg = typed
        found = pick_host(typed)
    host, port = found
    if (not arg or is_configured(host, port, configured)) and not expect_paired(host, port, configured):
        return KEY_PROBLEM
    say(f"    found: {host}" + (f" port {port}" if port != 22 else ""))

    say("==> SSH keys")
    make_ssh_dir()
    make_key(KEY, "ed25519", f"{platform.node() or 'computer'}->steam-frame")
    make_key(DEVKIT_KEY, "rsa", key_comment(platform.node()))

    user = FRAME_USER if USER_FROM_ENV else (configured_user() or FRAME_USER)
    say(f"==> ~/.ssh/config alias '{FRAME_ALIAS}' -> {host}")
    before = split_config()[0]
    write_config(host, port, user)

    say("==> Checking key login")
    if key_login_works():
        say("    key login already works")
    else:
        user, reason = pair_with_devkit(host, port, user)
        if not reason:
            say("    paired; key login OK")
        else:
            say(f"    {reason}; falling back to the password")
            if not agreed(f"Send the Developer Mode password to {user} at {shown(host, port)}? Only if that's your Frame [y/N]: "):
                restore_config(before)
                say("Nothing was sent. To use another address, run this again with it.")
                return 1
            say("    copying the key: enter the Developer Mode password when asked")
            pub = KEY.with_suffix(".pub").read_text(encoding="utf-8").strip()
            r = subprocess.run(["ssh", "-o", f"StrictHostKeyChecking={host_key_check(host, port)}", "-o", "PubkeyAuthentication=no",
                                "-p", str(port), f"{user}@{host}", ADD_KEY_CMD],
                               input=pub + "\n", text=True, encoding="utf-8", errors="replace")
            if r.returncode != 0 or not key_login_works():
                if not arg and not before:  # one that was typed, or showed the saved key, is kept
                    restore_config(before)
                say("Key login still isn't working. Check the password and run this again.")
                return 1
            say("    key login OK")
    say(f"\nDone. Frame Control can reach the Frame now. In a terminal: ssh {FRAME_ALIAS}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
