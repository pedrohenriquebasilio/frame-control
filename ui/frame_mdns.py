"""A small mDNS query client (RFC 6762), for computers without dns-sd or avahi-browse.

It asks twice: from the mDNS port, shared with any system mDNS service, whose answers come
to the whole group, which firewalls usually let in; and from an ordinary port, answered
directly, for when port 5353 can't be shared.

Anyone on the network can answer. Replies are only suggestions of where to look: packets,
records and time are all bounded, and whatever can't be read is dropped.
"""
import ipaddress
import re
import select
import socket
import struct
import time

import frame_host
import frame_network

GROUP = ("224.0.0.251", 5353)
A, PTR, AAAA, SRV = 1, 12, 28, 33
MAX_PACKET = 9000  # RFC 6762 section 17
MAX_PACKETS = 256
MAX_RECORDS = 128  # per packet
MAX_QUESTIONS = 32
RESEND = 1.0
SETTLE = 0.7  # once something is found, how long to wait for other headsets
LOCAL_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,62}\.local", re.I)


def read_name(data, offset):
    """(labels, offset after the name). Raises ValueError if it can't be read."""
    labels, after, size, start = [], None, 0, offset
    while True:
        if offset >= len(data):
            raise ValueError("name runs past the packet")
        length = data[offset]
        if length >= 0xC0:
            if offset + 2 > len(data):
                raise ValueError("pointer runs past the packet")
            target = (length & 0x3F) << 8 | data[offset + 1]
            if target >= start:  # only ever backwards, so it can't loop
                raise ValueError("pointer doesn't go back")
            after = offset + 2 if after is None else after
            start = offset = target
            continue
        if length > 63:
            raise ValueError("unknown label type")
        offset += 1
        if not length:
            return tuple(labels), offset if after is None else after
        size += length + 1
        if size > 255 or offset + length > len(data):
            raise ValueError("name is too long")
        labels.append(data[offset:offset + length].decode("utf-8", "replace").lower())
        offset += length


def read_reply(data):
    """[(name, type, value)] of the PTR, SRV, A and AAAA records in a reply, up to the first
    one that can't be read. A PTR's or SRV's value is a name, an address's is its text."""
    records = []
    if not 12 <= len(data) <= MAX_PACKET:
        return records
    _, flags, questions, *counts = struct.unpack_from("!6H", data)
    if flags & 0xF800 != 0x8000 or questions > MAX_QUESTIONS:  # a standard query's reply
        return records
    offset = 12
    try:
        for _ in range(questions):
            offset = read_name(data, offset)[1] + 4
        for _ in range(min(sum(counts), MAX_RECORDS)):
            name, offset = read_name(data, offset)
            kind, klass, ttl, length = struct.unpack_from("!HHIH", data, offset)
            offset += 10
            end = offset + length
            if end > len(data):
                break
            if klass & 0x7FFF == 1 and ttl:  # ttl 0 takes a record back
                if kind in (PTR, SRV):
                    value, stop = read_name(data, offset + (6 if kind == SRV else 0))
                    if stop != end:
                        break
                    records.append((name, kind, value))
                elif (kind, length) in ((A, 4), (AAAA, 16)):
                    records.append((name, kind, str(ipaddress.ip_address(data[offset:end]))))
            offset = end
    except (ValueError, struct.error):
        pass
    return records


def write_query(name, kind):
    labels = b"".join(bytes([len(raw)]) + raw for raw in (label.encode() for label in name))
    return struct.pack("!6H", 0, 0, 1, 0, 0, 0) + labels + b"\0" + struct.pack("!2H", kind, 1)


def _open_sockets(addresses, group):
    socks = []
    for ip in addresses:
        for shared in (True, False):
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(ip))
                s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 255)
                if shared:
                    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                    if hasattr(socket, "SO_REUSEPORT"):
                        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
                    s.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP,
                                 socket.inet_aton(group[0]) + socket.inet_aton(ip))
                    # Bound to the group, it can't take replies meant for the system's service.
                    # Windows can't bind to a group.
                    s.bind(("" if frame_host.WINDOWS else group[0], group[1]))
                else:
                    s.bind((ip, 0))
                s.setblocking(False)
                socks.append(s)
            except OSError:
                s.close()
    return socks


def _ask(question, answer, timeout, group, addresses):
    """Ask, and keep asking for what `answer` says is missing, until it has settled.

    `answer(records)` takes one responder's {(name, type): [values]} and returns
    (result list, questions still to ask). Responders are kept apart, so two headsets that
    claim the same name don't become one."""
    socks = _open_sockets(frame_network.lan_ips() if addresses is None else addresses, group)
    asked, senders = [question], {}

    def send(name, kind):
        for s in socks:
            try:
                s.sendto(write_query(name, kind), group)
            except OSError:
                pass

    try:
        send(*question)
        deadline = time.monotonic() + timeout
        resend = time.monotonic() + RESEND
        for _ in range(MAX_PACKETS):
            left = min(deadline, resend) - time.monotonic()
            ready = select.select(socks, [], [], max(0, left))[0] if socks else []
            if not ready:
                if not socks or time.monotonic() >= deadline:
                    break
                for q in asked:
                    send(*q)
                resend = deadline
                continue
            try:
                data, sender = ready[0].recvfrom(MAX_PACKET + 1)
            except OSError:  # Windows reports an earlier send's ICMP error here
                continue
            if sender[1] != group[1]:  # RFC 6762 section 6: not from an mDNS responder
                continue
            records = senders.setdefault(sender[0], {})
            for name, kind, value in read_reply(data):
                values = records.setdefault((name, kind), [])
                if value not in values:
                    values.append(value)
            found, missing = answer(records)
            for q in missing:
                if q not in asked and len(asked) < MAX_QUESTIONS:
                    asked.append(q)
                    send(*q)
            if found and not missing:
                deadline = min(deadline, time.monotonic() + SETTLE)
    finally:
        for s in socks:
            s.close()
    return [item for records in senders.values() for item in answer(records)[0]]


def browse(service, timeout=2.5, group=GROUP, addresses=None):
    """[(host name or None, [IP, ...])] of what advertises `service` ("_name._tcp")."""
    wanted = (*service.lower().split("."), "local")

    def answer(records):
        found, missing = [], []
        for instance in records.get((wanted, PTR), [])[:16]:
            targets = records.get((instance, SRV), [])[:4]
            if not targets and max(len(label.encode()) for label in instance or ("",)) < 64:
                missing.append((instance, SRV))
            for target in targets:
                host = ".".join(target)
                ips = [ip for kind in (A, AAAA) for ip in records.get((target, kind), [])[:8]]
                if not LOCAL_NAME.fullmatch(host):
                    host = None
                elif not ips:
                    missing.append((target, A))
                if host or ips:
                    found.append((host, ips))
        return found, missing

    return _ask((wanted, PTR), answer, timeout, group, addresses)


def resolve(host, timeout=2, group=GROUP, addresses=None):
    """The IPv4 addresses of a .local name, for a computer that can't look it up itself."""
    host = host.rstrip(".").lower()
    if not LOCAL_NAME.fullmatch(host):
        return []
    name = tuple(host.split("."))
    found = _ask((name, A), lambda records: (records.get((name, A), [])[:8], []), timeout, group, addresses)
    return list(dict.fromkeys(found))
