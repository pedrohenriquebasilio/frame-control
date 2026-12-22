"""In-app guided connection discovery and SteamOS Devkit pairing.

Reuses ui/frame_connect.py's tested Devkit protocol and mDNS helpers together
with ui/frame_devices.py's validation and locked ~/.ssh/config editing, so the
desktop UI can discover and pair a Steam Frame without ejecting the user into
an OS terminal window on the happy path.

Zero passwords are accepted, transmitted, logged, or persisted here: if Devkit
pairing is unavailable, the UI offers the existing Terminal SSH password setup
(`open_setup`) as an explicit fallback.

Python stdlib only. Runs on this computer, never on the Frame.
"""
import contextlib
import http.client
import json
import math
import os
import platform
import re
import secrets
import socket
import subprocess
import threading
import time
from pathlib import Path

import frame_connect
import frame_devices
import frame_host

DEVKIT_PORT = frame_connect.DEVKIT_PORT
DEFAULT_ALIAS = "frame"
DEFAULT_USER = frame_devices.DEFAULT_USER
ED25519_KEY_NAME = "id_ed25519_frame"
DEVKIT_KEY_NAME = "id_rsa_frame_devkit"
DISCOVER_TIMEOUT = 2.0
REGISTER_TIMEOUT = 35
PAIRING_POLL_INTERVAL = 2.5
MAX_PAIRING_WAIT = 120
SSH_VERIFY_ATTEMPTS = 5
SSH_VERIFY_DELAY = 1.0
MAX_EXTRA_HOSTS = 8
KEYS_LOCK_NAME = "keys.frame-control.lock"
_keys_lock = threading.Lock()


class SetupError(ValueError):
    """Bad setup input or local prerequisite failure (HTTP 400)."""


def _validate_duration(value, name, *, allow_zero=False, maximum=None):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        kind = "non-negative" if allow_zero else "positive"
        raise SetupError(f"{name} must be a {kind} finite number")
    if (allow_zero and value < 0) or (not allow_zero and value <= 0):
        kind = "non-negative" if allow_zero else "positive"
        raise SetupError(f"{name} must be a {kind} finite number")
    out = float(value)
    if maximum is not None:
        out = min(out, float(maximum))
    return out


def validate_alias(alias=None):
    """Return a validated SSH alias, defaulting to 'frame' when omitted."""
    if alias is None:
        return DEFAULT_ALIAS
    if not isinstance(alias, str):
        raise SetupError("The SSH alias must be a plain name: letters, digits, dot, dash or underscore")
    cleaned = alias.strip() or DEFAULT_ALIAS
    try:
        return frame_devices.check_alias(cleaned)
    except frame_devices.DeviceError as exc:
        raise SetupError(str(exc)) from None


def validate_user(user=None):
    """Return a validated SSH user name, or None to auto-detect from Devkit."""
    if user is None:
        return None
    if not isinstance(user, str):
        raise SetupError("The user name must be letters, digits, dot, dash or underscore")
    cleaned = user.strip()
    if not cleaned:
        return None
    try:
        return frame_devices.check_user(cleaned)
    except frame_devices.DeviceError as exc:
        raise SetupError(str(exc)) from None


def validate_port(port, default=22):
    """Return a validated TCP port (1-65535), or `default` if omitted."""
    if port is None or port == "":
        return default
    try:
        return frame_devices.check_port(port)
    except frame_devices.DeviceError as exc:
        raise SetupError(str(exc)) from None


def validate_host_port(raw_host, port=None, default_port=22):
    """Validate a host/IP (optionally with :port or [ipv6]:port) and return (host, port)."""
    if not isinstance(raw_host, str):
        raise SetupError("Enter your Steam Frame's IP address or host name")
    cleaned = raw_host.strip()
    if not cleaned:
        raise SetupError("Enter your Steam Frame's IP address or host name")
    if re.search(r"[\s\x00-\x1f\x7f]", cleaned):
        raise SetupError(f"{cleaned!r} isn't a host name or IP address")

    parsed_host = cleaned
    embedded_port = None
    if cleaned.startswith("["):
        end = cleaned.find("]")
        if end <= 1:
            raise SetupError(f"{cleaned!r} isn't a valid IPv6 address")
        parsed_host = cleaned[1:end]
        rest = cleaned[end + 1:]
        if rest:
            if not rest.startswith(":") or not rest[1:].isascii() or not rest[1:].isdigit():
                raise SetupError(f"{cleaned!r} isn't a valid IPv6 address and port")
            embedded_port = validate_port(rest[1:])
    else:
        try:
            split_host, split_port = frame_connect.split_port(cleaned)
        except ValueError as exc:
            raise SetupError(str(exc)) from None
        if split_host != cleaned:
            parsed_host = split_host
            embedded_port = split_port

    explicit_port = validate_port(port, default=None) if port is not None and port != "" else None
    if embedded_port is not None and explicit_port is not None and embedded_port != explicit_port:
        raise SetupError("Specify the port either in the address or in the port field, not two different ports")
    final_port = embedded_port if embedded_port is not None else (explicit_port if explicit_port is not None else default_port)

    try:
        host = frame_devices.check_host(parsed_host)
    except frame_devices.DeviceError as exc:
        raise SetupError(str(exc)) from None
    return host, final_port


def _ssh_dir(ssh_dir=None):
    return Path(ssh_dir) if ssh_dir is not None else frame_devices.ssh_dir()


def _make_ssh_dir(directory):
    # Match frame_connect.make_ssh_dir: avoid owner-only ACL trap on Windows.
    if os.name == "nt":
        directory.mkdir(parents=True, exist_ok=True)
    else:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)


def alias_configured(alias=DEFAULT_ALIAS, config_path=None, unknown=False):
    """True if `alias` resolves to an explicit HostName in ~/.ssh/config. `unknown` is the
    answer when ssh can't say."""
    alias = validate_alias(alias)
    path = Path(config_path) if config_path is not None else frame_devices.ssh_config()
    if not path.is_file():
        return False
    blocks = frame_devices.parse_blocks(frame_devices.read_config(path))
    if any(b["alias"] == alias and b.get("hostname") for b in blocks):
        return True
    try:
        res = frame_host.run_ssh(
            ["ssh", "-F", str(path), "-G", alias],
            capture_output=True,
            stdin=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return unknown
    if res.returncode != 0:
        return unknown
    match = re.search(r"^hostname\s+(.+)$", res.stdout or "", re.M)
    return bool(match and match.group(1).strip() != alias)


def setup_status(link=None, ssh_dir=None, default_alias=DEFAULT_ALIAS):
    """Report SSH tool, key, and headset configuration state for first-run UI guidance."""
    directory = _ssh_dir(ssh_dir)
    config_path = directory / "config"
    blocks = frame_devices.parse_blocks(frame_devices.read_config(config_path))
    managed_aliases = [b["alias"] for b in blocks]

    configured_devices = []
    emptied = False
    active_alias = default_alias
    next_alias = default_alias
    if link is not None:
        active = link.active_device()
        if active and active.get("alias") and not active.get("none"):
            active_alias = active["alias"]
        emptied = link.reg.emptied()
        for dev in link.reg.devices():
            configured_devices.append({
                "id": dev["id"],
                "name": dev["name"],
                "alias": dev["alias"],
                "port": dev.get("port", 22),
                "user": dev.get("user", DEFAULT_USER),
                "addresses": [a["host"] for a in dev.get("addresses") or ()],
                "active": bool(active and dev["id"] == active.get("id")),
            })
        try:
            import frame_link
            next_alias = frame_link.next_alias(link)
        except Exception:
            taken = set(managed_aliases) | {d["alias"] for d in configured_devices}
            if default_alias in taken:
                idx = 2
                while f"{default_alias}-{idx}" in taken:
                    idx += 1
                next_alias = f"{default_alias}-{idx}"
            else:
                next_alias = default_alias
    else:
        taken = set(managed_aliases)
        if default_alias in taken:
            idx = 2
            while f"{default_alias}-{idx}" in taken:
                idx += 1
            next_alias = f"{default_alias}-{idx}"

    ed25519_ready = (directory / ED25519_KEY_NAME).is_file() and (directory / f"{ED25519_KEY_NAME}.pub").is_file()
    devkit_ready = (directory / DEVKIT_KEY_NAME).is_file() and (directory / f"{DEVKIT_KEY_NAME}.pub").is_file()
    default_configured = alias_configured(default_alias, config_path=config_path)
    has_saved_headset = bool(configured_devices) or bool(managed_aliases)
    needs_setup = not (has_saved_headset or default_configured)
    if needs_setup:
        next_alias = default_alias

    return {
        "local": False,
        "ssh_available": bool(frame_host.which("ssh")),
        "ssh_keygen_available": bool(frame_host.which("ssh-keygen")),
        "keys": {
            "ed25519": ed25519_ready,
            "devkit_rsa": devkit_ready,
        },
        "managed_aliases": managed_aliases,
        "configured_devices": configured_devices,
        "has_managed_config": bool(managed_aliases),
        "has_saved_headset": has_saved_headset,
        "default_alias_configured": default_configured,
        "emptied": emptied,
        "needs_setup": needs_setup,
        "active_alias": active_alias,
        "next_alias": next_alias,
        "mdns_tool": bool(frame_host.which("dns-sd") or frame_host.which("avahi-browse")),
        "os": frame_host.NAME,
    }


def _tcp_probe(host, port, timeout):
    start = time.monotonic()
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True, max(1, int((time.monotonic() - start) * 1000))
    except OSError:
        return False, None


def _resolve_ip(host, port):
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        return None
    if not infos:
        return None
    chosen = next((info for info in infos if info[0] == socket.AF_INET), infos[0])
    family, addr = chosen[0], chosen[4]
    ip = addr[0]
    if family == socket.AF_INET6 and len(addr) > 3 and addr[3] and "%" not in ip:
        try:
            ip = f"{ip}%{addr[3] if frame_host.WINDOWS else socket.if_indextoname(addr[3])}"
        except (OSError, AttributeError):
            ip = f"{ip}%{addr[3]}"
    if family == socket.AF_INET6 and "%" not in ip and "%" in host:
        ip = f"{ip}%{host.split('%', 1)[1]}"
    return ip


def probe_candidate(host, port=22, devkit_port=DEVKIT_PORT, timeout=DISCOVER_TIMEOUT, source="manual", advertised=False,
                    deadline=None):
    """Resolve `host` and check TCP reachability on SSH `port` and Devkit `devkit_port`."""
    timeout = _validate_duration(timeout, "timeout", allow_zero=False, maximum=30.0)
    if deadline is None:
        deadline = time.monotonic() + timeout
    ip = _resolve_ip(host, port)
    if not ip:
        return {
            "host": host,
            "ip": None,
            "port": port,
            "ssh_reachable": False,
            "devkit_reachable": False,
            "devkit_port": devkit_port,
            "login": None,
            "advertised": bool(advertised),
            "source": source,
            "rtt_ms": None,
        }

    per_probe = timeout / 2.0

    def remaining_budget(cap):
        remaining = deadline - time.monotonic()
        return min(cap, remaining) if remaining > 0 else 0.0

    ssh_timeout = remaining_budget(per_probe)
    ssh_ok, ssh_rtt = _tcp_probe(ip, port, ssh_timeout) if ssh_timeout > 0 else (False, None)

    devkit_timeout = remaining_budget(per_probe)
    devkit_ok, devkit_rtt = _tcp_probe(ip, devkit_port, devkit_timeout) if devkit_timeout > 0 else (False, None)

    login = None
    if devkit_ok:
        login_timeout = remaining_budget(min(timeout, 2.0))
        if login_timeout > 0:
            try:
                raw_login = frame_connect.fetch_login(ip, port=devkit_port, timeout=login_timeout)
                login = validate_user(raw_login) if raw_login else None
            except (OSError, http.client.HTTPException, ValueError):
                login = None

    rtt_ms = ssh_rtt if ssh_rtt is not None else devkit_rtt
    return {
        "host": host,
        "ip": ip,
        "port": port,
        "ssh_reachable": ssh_ok,
        "devkit_reachable": devkit_ok,
        "devkit_port": devkit_port,
        "login": login,
        "advertised": bool(advertised),
        "source": source,
        "rtt_ms": rtt_ms,
    }


def may_be_paired(link, ssh_dir=None, default_alias=DEFAULT_ALIAS):
    """Whether a Frame is already set up here: a saved device, a saved key or an SSH entry.
    Also True when any of those can't be read, since that isn't the same as having none."""
    directory = _ssh_dir(ssh_dir)
    if link is None or link.reg.devices():
        return True
    try:
        try:
            saved = json.loads(link.reg.path.read_text(encoding="utf-8"))
            if not isinstance(saved, dict) or saved.get("devices") != []:
                return True  # entries the registry skipped, or not a list at all
        except FileNotFoundError:
            pass
        try:
            if any(not name.startswith(".scan-") for name in os.listdir(directory / frame_devices.PIN_DIR)):
                return True
        except FileNotFoundError:
            pass
        try:
            config = (directory / "config").read_text(encoding="utf-8")
        except FileNotFoundError:
            return False
        return (bool(frame_devices.BLOCK_RE.search(config))  # even a damaged block
                or alias_configured(default_alias, directory / "config", unknown=True))
    except (OSError, ValueError):
        return True


def discover_headsets(extra_hosts=(), port=22, devkit_port=DEVKIT_PORT, timeout=DISCOVER_TIMEOUT,
                      ssh_dir=None, link=None, default_alias=DEFAULT_ALIAS):
    """Try every address the headset could be at (docs/finding-the-frame.md), scanning this
    network only if none answers, and return one candidate per headset."""
    default_port = validate_port(port, default=22)
    devkit_port = validate_port(devkit_port, default=DEVKIT_PORT)
    timeout = _validate_duration(timeout, "timeout", allow_zero=False, maximum=30.0)
    if isinstance(extra_hosts, str):
        extra_hosts = [extra_hosts]
    elif extra_hosts is None:
        extra_hosts = []
    elif not isinstance(extra_hosts, (list, tuple)):
        raise SetupError("hosts must be a list of addresses")
    if len(extra_hosts) > MAX_EXTRA_HOSTS:
        raise SetupError(f"At most {MAX_EXTRA_HOSTS} addresses can be probed at once")

    # Map (host, port) -> {"source": ..., "advertised": ..., "guess": ...}
    targets = {}

    def add_target(host_val, port_val, source, advertised=False, guess=False):
        norm = host_val.rstrip(".")
        if not norm:
            return
        try:
            norm = frame_devices.check_host(norm)
        except frame_devices.DeviceError:
            return
        key = (norm, port_val)
        prev = targets.get(key)
        if prev is None:
            targets[key] = {"source": source, "advertised": bool(advertised), "guess": guess}
        else:
            prev["guess"] = prev["guess"] and guess
            prev["advertised"] = prev["advertised"] or bool(advertised)
            if source == "manual":
                prev["source"] = "manual"

    for raw in extra_hosts:
        if raw is None or (isinstance(raw, str) and not raw.strip()):
            continue
        h, p = validate_host_port(raw, port=None, default_port=default_port)
        add_target(h, p, source="manual", advertised=False)

    config_path = _ssh_dir(ssh_dir) / "config"
    for block in frame_devices.parse_blocks(frame_devices.read_config(config_path)):
        if block.get("hostname"):
            add_target(block["hostname"], block.get("port") or default_port, source="config", advertised=False)

    if link is not None:
        for dev in link.reg.devices():
            dev_port = dev.get("port") or default_port
            for addr in dev.get("addresses") or ():
                if addr.get("host"):
                    add_target(addr["host"], dev_port, source="saved", advertised=False)

    # A headset set up on another SSH port keeps it when its address changes, so whatever is
    # found is tried there too.
    saved_ports = [p for p in dict.fromkeys(dev.get("port") for dev in (link.reg.devices() if link is not None else ()))
                   if p and p != default_port]

    def add_found(host_val, source, advertised=False):
        add_target(host_val, default_port, source, advertised)
        for p in saved_ports:
            add_target(host_val, p, source, advertised, guess=True)

    try:
        services = frame_connect.discover_devkit()
    except (OSError, SystemExit):
        services = []
    for service in services:
        for h in [service["host"], *service["ips"]]:
            if h:
                add_found(h, source="mdns", advertised=True)

    if link is not None and getattr(link, "reg", None):
        network = ((getattr(link, "state", None) or {}).get("network") or {}).get("id")
        for dev in link.reg.devices():
            for addr in dev.get("addresses", []):
                # An address from another network is somebody else's here.
                if addr.get("last_ip") and network and addr.get("last_ip_network") == network:
                    add_target(addr["last_ip"], dev.get("port") or default_port, source="saved", advertised=False)

    add_found("frame.local", source="mdns")

    def probe_all(items):
        rows = [None] * len(items)
        deadline = time.monotonic() + timeout + 1.5
        probe_deadline = deadline - 0.25

        def run_probe(idx, host_val, port_val, meta):
            try:
                rows[idx] = probe_candidate(
                    host_val,
                    port_val,
                    devkit_port=devkit_port,
                    timeout=timeout,
                    source=meta["source"],
                    advertised=meta["advertised"],
                    deadline=probe_deadline,
                )
            except OSError:
                rows[idx] = None

        # Daemon threads joined against a shared deadline so a stalled mDNS lookup
        # (e.g. macOS mDNSResponder taking ~35s on frame.local) never blocks discovery.
        threads = [
            threading.Thread(
                target=run_probe,
                args=(idx, host_val, port_val, meta),
                daemon=True,
            )
            for idx, ((host_val, port_val), meta) in enumerate(items)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            remaining = deadline - time.monotonic()
            if remaining > 0:
                thread.join(remaining)
        return [row for row in rows if row]

    def answers(row):
        return row["ssh_reachable"] or row["devkit_reachable"]

    rows = probe_all(list(targets.items()))
    if not any(map(answers, rows)):
        # Probed again even if tried before (it may have only just woken), as what it was then.
        hits = [(ip, p) for ip in frame_connect.scan_devkits(devkit_port) for p in (default_port, *saved_ports)]
        for ip, p in hits:
            targets.setdefault((ip, p), {"source": "scan", "advertised": False, "guess": p != default_port})
        rows += probe_all([(at, targets[at]) for at in hits])

    def open_ips(some):
        return {row["ip"] for row in some if row["ssh_reachable"]}

    # Every row for an IP was asked about the same devkit service: one answer holds for all.
    devkits = {row["ip"]: row["login"] for row in rows if row["devkit_reachable"]}
    for row in rows:
        if row["ip"] in devkits:
            row["devkit_reachable"], row["login"] = True, row["login"] or devkits[row["ip"]]

    # A guessed port is listed only if SSH answers there and not on the usual one.
    guesses = {at for at, meta in targets.items() if meta["guess"]}
    usual = open_ips(row for row in rows if (row["host"], row["port"]) not in guesses)
    rows = [row for row in rows if (row["host"], row["port"]) not in guesses
            or row["ssh_reachable"] and row["ip"] not in usual]
    # Pairing needs the devkit service, and approving it turns SSH on: an address with only SSH
    # doesn't replace one that can pair.
    results = [row for row in frame_connect.one_row_per_headset(
        rows, services, rank=lambda r: (not r["devkit_reachable"], not r["ssh_reachable"], r["ip"] is None))
        if row["advertised"] or row["source"] == "manual" or answers(row)]
    # One IP on two ports is one headset if SSH answers on only one of them. So are the addresses
    # of one announcement: one that both pairs and takes SSH stands for those that can't do both.
    headset = {ip: n for n, service in enumerate(services) for ip in service["ips"]}
    reached = open_ips(results)
    complete = {headset.get(row["ip"]) for row in results if row["ssh_reachable"] and row["devkit_reachable"]} - {None}
    results = [row for row in results if row["ssh_reachable"] or row["source"] == "manual"
               or not (row["ip"] in reached or headset.get(row["ip"]) in complete)]

    results.sort(key=lambda r: (
        not r["devkit_reachable"],  # anything can have SSH open
        not r["ssh_reachable"],
        not r["advertised"],
        r["source"] != "manual",
        r["rtt_ms"] if r["rtt_ms"] is not None else 999999,
        r["host"],
    ))

    return {
        "candidates": results,
        # A scan can turn up someone else's headset while a paired one sleeps, so its result
        # is only filled in for someone who has nothing paired yet.
        "prefill_scan": not may_be_paired(link, ssh_dir, default_alias),
        "mdns_tool": bool(frame_host.which("dns-sd") or frame_host.which("avahi-browse")),
        "hint": ("No headset answered. Wake it and check that it's on the same network, then rescan, or "
                 "enter its IP address from Steam Frame Quick Settings (Settings -> Internet)."),
    }


def _ensure_one_key(path, kind, comment):
    """Create an SSH keypair if absent, or derive its .pub if only the private key exists."""
    pub_path = path.with_suffix(".pub")
    if path.is_file() and pub_path.is_file():
        return False
    if path.is_file() and not pub_path.is_file():
        try:
            res = frame_host.run_ssh(
                ["ssh-keygen", "-y", "-f", str(path)],
                capture_output=True,
                stdin=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise SetupError(f"Could not read existing SSH key {path.name}: {exc}") from None
        if res.returncode != 0 or not (res.stdout or "").strip():
            raise SetupError(f"Could not read public key for existing SSH key {path.name}")
        pub_line = res.stdout.strip()
        if len(pub_line.split()) < 3:
            pub_line = f"{pub_line} {comment}"
        pub_path.write_text(pub_line + "\n", encoding="utf-8")
        return False

    bits = ["-b", "3072"] if kind == "rsa" else []
    try:
        res = frame_host.run_ssh(
            ["ssh-keygen", "-q", "-t", kind, *bits, "-N", "", "-C", comment, "-f", str(path)],
            capture_output=True,
            stdin=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
    except FileNotFoundError:
        raise SetupError("ssh-keygen is not installed on this computer. Install the OpenSSH client and try again.") from None
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SetupError(f"Could not generate SSH key {path.name}: {exc}") from None
    if res.returncode != 0 or not pub_path.is_file():
        detail = (res.stderr or res.stdout or "").strip()
        raise SetupError(f"ssh-keygen failed for {path.name}" + (f": {detail[:200]}" if detail else ""))
    return True


def ensure_keys(ssh_dir=None, node=None):
    """Ensure Frame Control's managed ed25519 and Devkit RSA SSH keys exist."""
    directory = _ssh_dir(ssh_dir)
    _make_ssh_dir(directory)
    host_name = node if node is not None else platform.node()
    comment = frame_connect.key_comment(host_name)
    ed25519_path = directory / ED25519_KEY_NAME
    devkit_path = directory / DEVKIT_KEY_NAME
    try:
        with _keys_lock, frame_devices.file_lock(directory / KEYS_LOCK_NAME):
            created = []
            if _ensure_one_key(ed25519_path, "ed25519", f"{host_name or 'computer'}->steam-frame"):
                created.append(ED25519_KEY_NAME)
            if _ensure_one_key(devkit_path, "rsa", comment):
                created.append(DEVKIT_KEY_NAME)
            try:
                devkit_pub = devkit_path.with_suffix(".pub").read_text(encoding="utf-8")
            except OSError as exc:
                raise SetupError(f"Could not read the pairing public key: {exc}") from None
    except OSError as exc:
        raise SetupError(f"Could not lock SSH keys directory: {exc}") from None
    return {
        "ed25519": ed25519_path,
        "devkit": devkit_path,
        "devkit_pub": devkit_pub,
        "comment": comment,
        "created": created,
    }


def config_block_lines(alias, host, port=22, user=DEFAULT_USER):
    """Build the managed ~/.ssh/config block lines compatible with frame_connect.py."""
    alias = validate_alias(alias)
    host, port = validate_host_port(host, port=port)
    user = validate_user(user) or DEFAULT_USER
    return [
        frame_devices.begin_mark(alias),
        f"Host {alias}",
        f"  HostName {frame_devices.ssh_host(host)}",
        *([f"  Port {port}"] if port != 22 else []),
        f"  User {user}",
        f"  IdentityFile ~/.ssh/{ED25519_KEY_NAME}",
        f"  IdentityFile ~/.ssh/{DEVKIT_KEY_NAME}",
        "  IdentitiesOnly yes",
        "  ServerAliveInterval 30",
        "Host *",
        frame_devices.end_mark(alias),
    ]


def write_managed_config(alias, host, port=22, user=DEFAULT_USER, config_path=None):
    """Atomically write or update ALIAS's managed block at the top of ~/.ssh/config."""
    alias = validate_alias(alias)
    host, port = validate_host_port(host, port=port)
    user = validate_user(user) or DEFAULT_USER
    path = Path(config_path) if config_path is not None else frame_devices.ssh_config()
    _make_ssh_dir(path.parent)
    begin = frame_devices.begin_mark(alias)
    end = frame_devices.end_mark(alias)
    block = config_block_lines(alias, host, port, user)

    def change(lines):
        begin_count = lines.count(begin)
        end_count = lines.count(end)
        if begin_count or end_count:
            if begin_count > 1 or end_count > 1:
                raise SetupError(f"~/.ssh/config has duplicate managed block markers for '{alias}'; repair it before saving")
            if begin_count != 1 or end_count != 1:
                raise SetupError(f"~/.ssh/config has an incomplete managed block for '{alias}'; repair it before saving")
            begin_idx = lines.index(begin)
            end_idx = lines.index(end)
            if end_idx <= begin_idx:
                raise SetupError(f"~/.ssh/config has malformed managed block markers for '{alias}'; repair it before saving")
            kept = lines[:begin_idx] + lines[end_idx + 1:]
        else:
            kept = list(lines)
        new_lines = block + kept
        return None if new_lines == lines else new_lines

    return frame_devices._edit_config(path, change)


def verify_key_login(alias, config_path=None, attempts=SSH_VERIFY_ATTEMPTS, delay=SSH_VERIFY_DELAY):
    """Verify passwordless SSH login for `alias`, retrying briefly while sshd starts."""
    alias = validate_alias(alias)
    delay = _validate_duration(delay, "delay", allow_zero=True, maximum=30.0)
    path = Path(config_path) if config_path is not None else frame_devices.ssh_config()
    cmd = ["ssh"]
    if path.is_file():
        cmd += ["-F", str(path)]
    cmd += [
        "-o", "BatchMode=yes",
        "-o", "ConnectTimeout=5",
        "-o", "StrictHostKeyChecking=accept-new",
        alias,
        "true",
    ]
    total = max(1, int(attempts))
    for attempt in range(total):
        try:
            res = frame_host.run_ssh(
                cmd,
                capture_output=True,
                stdin=subprocess.DEVNULL,
                timeout=15,
            )
            if res.returncode == 0:
                return True
        except (OSError, subprocess.TimeoutExpired):
            pass
        if attempt + 1 < total and delay > 0:
            time.sleep(delay)
    return False


def sync_paired_device(link, alias, host, port=22, user=DEFAULT_USER, busy=lambda: 0, work_lock=None, pairing_id=None):
    """Import/update the newly paired headset in Frame Control's device registry."""
    if link is None:
        return None
    lock = work_lock if work_lock is not None else contextlib.nullcontext()
    with lock:
        link.reg.undismiss(alias)
        link.reg.sync_from_config(seed=True)
        dev = link.reg.by_alias(alias)
        if dev is None:
            dev = link.reg.add_device(
                alias,
                user=user,
                port=port,
                hosts=[host],
                identity_files=[f"~/.ssh/{ED25519_KEY_NAME}", f"~/.ssh/{DEVKIT_KEY_NAME}"],
            )
        else:
            if not any(a["host"] == host for a in dev.get("addresses") or ()):
                link.reg.add_address(dev["id"], host, label="From Setup Wizard", first=True)
            if dev.get("user") != user or dev.get("port") != port:
                link.reg.update_device(dev["id"], user=user, port=port)
        dev = link.reg.get(dev["id"])
        pairing = None
        if pairing_id:
            pairing = {"token": pairing_id, "id": dev["id"], "alias": alias, "host": host, "user": user,
                       "port": port, "hosts": {row["host"] for row in dev["addresses"]},
                       "expected_block": {"hostname": host, "user": user, "port": port}}
        link.setup_pairing = pairing
        if not busy():
            active = link.active_device()
            if not active or active.get("id") != dev["id"]:
                link.use(dev["id"], pairing=pairing)
            else:
                link.invalidate(pairing=pairing)
        link.devices_changed()
    return {
        "id": dev["id"],
        "name": dev["name"],
        "alias": dev["alias"],
        "user": dev["user"],
        "port": dev["port"],
        "addresses": [a["host"] for a in dev.get("addresses") or ()],
    }


def _superseded():
    return {"ok": False, "status": "superseded", "fallback_recommended": False,
            "error": "The headset approved access, but another setup or headset selection took priority. "
                     "Check Devices for saved headsets. This did not revoke access on the headset."}


def _save_config(alias, host, port, user, config_path):
    try:
        write_managed_config(alias, host, port, user, config_path=config_path)
    except OSError as exc:
        raise SetupError(f"Paired with headset, but couldn't update ~/.ssh/config: {exc}") from None


def activate_pairing(approval, link, work_lock, busy=lambda: 0):
    with work_lock:
        pending = getattr(link, "setup_approval", None)
        if not pending or pending["token"] != approval:
            return _superseded()
        link.setup_approval = None
        if (time.monotonic() > pending["expires"] or link.active_device()["id"] != pending["active"]
                or getattr(link, "gen", None) != pending["generation"]):
            return _superseded()
        target = pending["target"]
        _save_config(**target, config_path=pending["config_path"])
        pairing_id = secrets.token_urlsafe(24)
        device = sync_paired_device(link, **target, busy=busy, pairing_id=pairing_id)
        return {"ok": True, "status": "paired", "device": device, **target, "pairing_id": pairing_id,
                "route_generation": link.gen if link.gen != pending["generation"] else None}


def pair_devkit(host, alias=DEFAULT_ALIAS, port=None, user=None, devkit_port=DEVKIT_PORT,
                wait_for_pairing_mode=False, pairing_wait=MAX_PAIRING_WAIT,
                poll_interval=PAIRING_POLL_INTERVAL, register_timeout=REGISTER_TIMEOUT,
                verify_ssh=True, ssh_dir=None, link=None, busy=lambda: 0, node=None,
                work_lock=None, defer_activation=False):
    """Generate/reuse keys and pair with SteamOS's Devkit HTTP /register service.

    Only writes ~/.ssh/config and updates saved devices after /register succeeds.
    """
    alias = validate_alias(alias)
    clean_host, clean_port = validate_host_port(host, port=port)
    explicit_user = validate_user(user)
    clean_devkit_port = validate_port(devkit_port, default=DEVKIT_PORT)
    pairing_wait = _validate_duration(pairing_wait, "pairing_wait", allow_zero=True, maximum=MAX_PAIRING_WAIT)
    poll_interval = _validate_duration(poll_interval, "poll_interval", allow_zero=True, maximum=MAX_PAIRING_WAIT)
    register_timeout = _validate_duration(register_timeout, "register_timeout", allow_zero=False, maximum=60.0)

    lock = work_lock if work_lock is not None else contextlib.nullcontext()
    attempt = object()
    if link is not None:
        with lock:
            link.setup_attempt = attempt
            link.setup_approval = None
            initial_id = link.active_device()["id"]
            generation = getattr(link, "gen", None)

    def superseded(*, config_written=False):
        if link is None:
            return False
        active = link.active_device()
        imported_own_config = config_written and active["alias"] == alias
        return link.setup_attempt is not attempt or (active["id"] != initial_id and not imported_own_config)

    directory = _ssh_dir(ssh_dir)
    config_path = directory / "config"
    keys = ensure_keys(ssh_dir=directory, node=node)

    try:
        raw_login = frame_connect.fetch_login(clean_host, port=clean_devkit_port, timeout=5)
    except (OSError, http.client.HTTPException, ValueError) as exc:
        return {
            "ok": False,
            "status": "unreachable",
            "host": clean_host,
            "port": clean_port,
            "alias": alias,
            "devkit_port": clean_devkit_port,
            "error": (f"SteamOS Devkit service isn't reachable at {clean_host}:{clean_devkit_port} "
                      f"({frame_connect.why(exc)}). Make sure Developer Mode is on, or pair with SSH password in Terminal."),
            "fallback_recommended": True,
        }

    discovered_login = None
    if raw_login:
        try:
            discovered_login = validate_user(raw_login)
        except SetupError:
            discovered_login = None

    effective_user = explicit_user or discovered_login or DEFAULT_USER
    try:
        body = frame_connect.register_body(keys["devkit_pub"], keys["comment"])
    except ValueError as exc:
        raise SetupError(f"Could not prepare Devkit pairing key: {exc}") from None

    ok, msg = frame_connect.register(clean_host, body, port=clean_devkit_port, timeout=register_timeout)
    if not ok and wait_for_pairing_mode and pairing_wait > 0 and "pairing mode" in msg.lower():
        deadline = time.monotonic() + pairing_wait
        while not ok and "pairing mode" in msg.lower() and time.monotonic() < deadline:
            time.sleep(max(0.0, float(poll_interval)))
            ok, msg = frame_connect.register(clean_host, body, port=clean_devkit_port, timeout=register_timeout)

    if not ok:
        lower = msg.lower()
        if "pairing mode" in lower:
            return {
                "ok": False,
                "status": "waiting_for_pairing_mode",
                "host": clean_host,
                "port": clean_port,
                "alias": alias,
                "user": effective_user,
                "comment": keys["comment"],
                "retry_after_ms": int(max(0.5, float(poll_interval)) * 1000),
                "message": "On your Steam Frame, open Steam Settings -> Developer -> Pair new host, then approve the pairing request.",
                "error": msg,
                "fallback_recommended": False,
            }
        if "timeout" in lower or "no answer" in lower:
            return {
                "ok": False,
                "status": "timeout",
                "host": clean_host,
                "port": clean_port,
                "alias": alias,
                "user": effective_user,
                "error": f"Pairing timed out on the headset ({msg}). Open Pair new host and try again, or use Terminal password setup.",
                "fallback_recommended": True,
            }
        return {
            "ok": False,
            "status": "refused",
            "host": clean_host,
            "port": clean_port,
            "alias": alias,
            "user": effective_user,
            "error": f"Pairing was refused by the headset ({msg}). Try again or pair with SSH password in Terminal.",
            "fallback_recommended": True,
        }

    with lock:
        if superseded():
            return _superseded()
        if defer_activation:
            token = secrets.token_urlsafe(24)
            link.setup_approval = {
                "token": token, "expires": time.monotonic() + MAX_PAIRING_WAIT,
                "active": initial_id, "generation": generation, "config_path": config_path,
                "target": {"alias": alias, "host": clean_host, "port": clean_port, "user": effective_user},
            }
            return {"ok": True, "status": "approved", "approval": token}
        _save_config(alias, clean_host, clean_port, effective_user, config_path)

    ssh_verified = verify_key_login(alias, config_path=config_path) if verify_ssh else False
    with lock:
        if superseded(config_written=True):
            return _superseded()
        device = sync_paired_device(link, alias, clean_host, clean_port, effective_user, busy=busy)

    return {
        "ok": True,
        "status": "paired",
        "alias": alias,
        "host": clean_host,
        "port": clean_port,
        "user": effective_user,
        "comment": keys["comment"],
        "ssh_verified": ssh_verified,
        "device": device,
        "message": (f"Paired '{alias}' ({clean_host}) via SteamOS Devkit."
                    + (" Key login verified." if ssh_verified else " SSH is starting up; Frame Control will connect automatically.")),
    }
