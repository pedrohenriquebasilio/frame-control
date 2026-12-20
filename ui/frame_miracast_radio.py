#!/usr/bin/env python3
"""Wi-Fi Direct control shared by the companion and the headset.

When run directly on the Frame this is the entire privileged process. It runs
under isolated Python, talks only to the existing supplicant and accepts
one approval over an inherited pipe. No user-supplied paths or commands.
"""
from dataclasses import dataclass
import ipaddress
import json
import os
import re
import secrets
import select
import signal
import socket
import subprocess
import sys
import tempfile
import time
import uuid

# Primary sink, session available (Table 5: device type 0b01, bits 5:4 =
# 0b01), RTSP port 7236, 50 Mbps.
SINK_DEVICE_INFO = '000600111c440032'
APPROVAL_SECONDS = 120


@dataclass
class Request:
    addr: str
    kind: str  # 'provdisc' (asks first), 'connect' (GO negotiation) or 'join' (invitation)
    name: str = ''
    detail: str = ''


@dataclass
class Group:
    ifname: str
    role: str  # 'client' or 'GO'
    peer: str
    go_ip: str = ''
    ip: str = ''
    mask: str = ''


def peer_info(text):
    """P2P_PEER output: the address line, then one `key=value` per line."""
    return dict(line.split('=', 1) for line in text.splitlines() if '=' in line)


def fields(line):
    """`key=value` pairs from a wpa_supplicant event, quoted values kept whole."""
    return {k: v.strip('"') for k, v in re.findall(r'(\w+)=("[^"]*"|\S+)', line)}


def wfd_rtsp_port(subelems):
    """RTSP port from a peer's WFD Device Information subelement (ID 0), or 0."""
    s = (subelems or '').lower().removeprefix('0x')
    if len(s) >= 18 and s[:6] == '000006':
        return int(s[10:14], 16)
    return 0


def is_source(subelems):
    """Device type bits 1:0 of WFD Device Information: 00 source, 11 dual-role."""
    s = (subelems or '').lower().removeprefix('0x')
    return len(s) >= 18 and s[:6] == '000006' and int(s[6:10], 16) & 3 in (0, 3)


class Discovery:
    """Pure policy over wpa_supplicant events. on_event() returns actions:
    ('cmd', text), ('ask', Request), ('group', Group), ('removed', ifname),
    ('log', text)."""

    def __init__(self, allow=(), now=time.monotonic):
        self.allow = {a.lower() for a in allow}
        self.approved = {}  # addr -> expiry
        self.asked = {}  # addr -> Request awaiting an answer
        self.connecting = {}  # addr -> expiry, so a retried request isn't answered twice
        self.now = now

    # Only settings that GET can read back, so each is restored exactly.
    # device_type and config_methods can't be (GET device_type answers FAIL
    # on wpa_supplicant 2.10), so they belong in the dedicated instance's
    # config file instead (docs/miracast-receiver.md).
    SETTINGS = ('device_name', 'p2p_go_intent', 'wifi_display')

    @staticmethod
    def setup(name):
        return ['SET device_name ' + name, 'SET p2p_go_intent 0', 'SET wifi_display 1',
                'WFD_SUBELEM_SET 0 ' + SINK_DEVICE_INFO, 'P2P_LISTEN']

    @staticmethod
    def teardown(groups, saved):
        """Stop advertising, remove only the groups this run started, and put
        back the settings it changed (saved: name -> value from GET)."""
        cmds = ['P2P_STOP_FIND'] + ['P2P_GROUP_REMOVE ' + g for g in sorted(groups)]
        # wpa_supplicant 2.10 answers FAIL to "WFD_SUBELEM_SET 0" with no
        # value; the trailing space is the empty value that clears it.
        cmds.append('WFD_SUBELEM_SET 0 ' + saved.get('wfd', ''))
        cmds += ['SET %s %s' % (k, saved[k]) for k in Discovery.SETTINGS if k in saved]
        return cmds

    def _ok(self, addr):
        return addr in self.allow or self.approved.get(addr, 0) > self.now()

    def _accept(self, req):
        if req.kind == 'provdisc':
            return []  # approved; the sender's GO negotiation request follows
        if self.connecting.get(req.addr, 0) > self.now():
            return []
        self.connecting[req.addr] = self.now() + 30
        if req.kind == 'join':
            return [('cmd', 'P2P_CONNECT %s pbc join' % req.addr)]
        return [('cmd', 'P2P_CONNECT %s pbc go_intent=0' % req.addr)]

    def answer(self, addr, yes):
        req = self.asked.pop(addr, None)
        if not req:
            return []
        if not yes:
            return [('cmd', 'P2P_REJECT %s' % addr), ('log', 'Refused %s' % addr)]
        self.approved[addr] = self.now() + APPROVAL_SECONDS
        return self._accept(req)

    def _request(self, req):
        if self._ok(req.addr):
            return self._accept(req)
        if req.addr in self.asked:
            self.asked[req.addr] = req  # newest kind wins; still one question
            return []
        self.asked[req.addr] = req
        return [('ask', req)]

    def on_event(self, line):
        line = re.sub(r'^<\d+>', '', line.strip())
        word, _, rest = line.partition(' ')
        f = fields(rest)
        addr = (rest.split(' ', 1)[0] if rest else '').lower()
        if word == 'P2P-PROV-DISC-PBC-REQ':
            return self._request(Request(addr, 'provdisc', f.get('name', ''), word))
        if word == 'P2P-GO-NEG-REQUEST':
            if f.get('dev_passwd_id') not in (None, '4'):
                return [('log', 'Ignored %s: only push-button pairing is supported' % addr)]
            return self._request(Request(addr, 'connect', '', word))
        if word == 'P2P-INVITATION-RECEIVED':
            go = (f.get('go_dev_addr') or f.get('sa') or '').lower()
            if not go:
                return []
            return self._request(Request(go, 'join', '', word))
        if word == 'P2P-GROUP-STARTED':
            parts = rest.split()
            if len(parts) < 2:
                return []
            self.connecting.clear()
            return [('group', Group(parts[0], parts[1], f.get('go_dev_addr', '').lower(),
                                    f.get('go_ip_addr', ''), f.get('ip_addr', ''), f.get('ip_mask', '')))]
        if word == 'P2P-GROUP-REMOVED':
            return [('removed', addr)]
        if word in ('P2P-GO-NEG-FAILURE', 'P2P-GROUP-FORMATION-FAILURE', 'WPS-FAIL'):
            self.connecting.clear()
            return [('log', line)]
        return []


class WpaCtrl:
    """wpa_supplicant control socket (a Unix datagram socket)."""

    def __init__(self, path):
        self.dir = tempfile.mkdtemp(prefix='frame-p2p-')
        self.local = os.path.join(self.dir, 'ctrl')
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        try:
            self.sock.bind(self.local)
            self.sock.connect(path)
        except OSError:
            self.close()
            raise

    def request(self, cmd, timeout=5):
        self.sock.settimeout(timeout)
        self.sock.send(cmd.encode())
        while True:
            reply = self.sock.recv(65536).decode('utf-8', 'replace')
            if not reply.startswith('<'):
                return reply.strip()

    def event(self, timeout):
        self.sock.settimeout(timeout)
        try:
            return self.sock.recv(65536).decode('utf-8', 'replace')
        except socket.timeout:
            return None

    def close(self):
        self.sock.close()
        try:
            if os.path.exists(self.local):
                os.unlink(self.local)
            os.rmdir(self.dir)
        except OSError:
            pass


def save_settings(ctrl):
    saved = {k: ctrl.request('GET ' + k) for k in Discovery.SETTINGS}
    saved = {k: v for k, v in saved.items() if not v.startswith('FAIL') and '\n' not in v}
    wfd = ctrl.request('WFD_SUBELEM_GET 0')
    if re.fullmatch(r'[0-9a-fA-F]*', wfd):
        saved['wfd'] = wfd
    return saved


# The headset shares wlan0 with SteamOS. Never disconnect it, restart its
# supplicant, replace a route, grant socket access or start a second daemon.
CONTROL = '/run/wpa_supplicant/p2p-dev-wlan0'
STATION = '/run/wpa_supplicant/wlan0'
MAC = re.compile(r'(?:[0-9a-f]{2}:){5}[0-9a-f]{2}')
GROUP = re.compile(r'p2p-wlan0-[0-9]{1,5}')
LAN = tuple(map(ipaddress.IPv4Network, ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16')))


class RadioError(Exception):
    pass


def ip(*args):
    return subprocess.run(['/usr/bin/ip', '-4', *args], capture_output=True, text=True,
                          timeout=4, check=True).stdout


def assign_address(group):
    """Use the peer's lease on our new group only. No DHCP routes or DNS."""
    local, remote = group.ip, group.go_ip
    if not (local and remote):
        # BusyBox's default DHCP hook can replace system DNS and the default
        # route. A private, fixed hook only reports the two addresses.
        with tempfile.TemporaryDirectory(dir='/run', prefix='frame-cast-') as tmp:
            hook = os.path.join(tmp, 'lease')
            with open(hook, 'x') as f:
                f.write('#!/bin/sh\n[ "$1" = bound ] || exit 0\n'
                        'printf "LEASE %s %s\\n" "$ip" "${serverid:-$router}"\n')
            os.chmod(hook, 0o700)
            out = subprocess.run(['/usr/bin/busybox', 'udhcpc', '-i', group.ifname, '-n', '-q', '-f',
                                  '-t', '4', '-T', '2', '-s', hook], capture_output=True, text=True,
                                 timeout=12, env={'PATH': '/usr/bin:/bin'})
        lease = re.search(r'^LEASE ([0-9.]+) ([0-9.]+)$', out.stdout, re.M)
        if out.returncode or not lease:
            raise RadioError('The sender did not give the Frame a Wi-Fi Direct address.')
        local, remote = lease.groups()
    a, b = ipaddress.IPv4Address(local), ipaddress.IPv4Address(remote)
    if a == b or not any(a in net and b in net for net in LAN):
        raise RadioError('The sender did not provide a private Wi-Fi Direct network.')
    # Refuse overlap with an existing local network, including a VPN route.
    for route in json.loads(ip('-j', 'route', 'show', 'table', 'all')):
        dst = route.get('dst', 'default')
        if dst == 'default':
            continue
        net = ipaddress.IPv4Network(dst, strict=False)
        if net.prefixlen and (a in net or b in net):
            raise RadioError('The sender’s network overlaps another network on the Frame.')
    ip('addr', 'add', f'{a}/32', 'dev', group.ifname)
    ip('route', 'add', f'{b}/32', 'dev', group.ifname, 'src', str(a))
    if json.loads(ip('-j', 'route', 'get', str(b)))[0].get('dev') != group.ifname:
        raise RadioError('The Frame could not isolate the Wi-Fi Direct route.')
    return str(b)


def report(state, **fields):
    print(json.dumps(dict(state=state, **fields)), flush=True)


def checked(ctrl, command):
    if ctrl.request(command, timeout=3) != 'OK':
        raise RadioError('SteamOS refused the wireless display request. Stop other casting sessions and retry.')


def station_up(station):
    return peer_info(station.request('STATUS', timeout=3)).get('wpa_state') == 'COMPLETED'


class NetworkManager:
    """Let SteamOS own the group or it drops the new interface before DHCP.

    Keep IP configuration in assign_address: a sender must not replace the
    headset's DNS or default route. Only the ephemeral profile is ours.
    """
    device = 'p2p-dev-wlan0'

    def __init__(self):
        self.uuid = str(uuid.uuid4())
        self.created = False

    def nm(self, *args, wait=5):
        result = subprocess.run(['/usr/bin/nmcli', '--wait', str(wait), *args],
                                env={'PATH': '/usr/bin:/bin', 'LC_ALL': 'C'},
                                capture_output=True, text=True, timeout=wait + 5)
        if result.returncode:
            raise RadioError('NetworkManager could not configure Wi-Fi Direct. Check Wi-Fi and try again.')
        return result.stdout.strip()

    def state(self):
        status = self.nm('-g', 'GENERAL.STATE,GENERAL.CON-UUID', 'device', 'show', self.device).splitlines()
        return int(status[0].split()[0]), status[1] if len(status) > 1 else ''

    def check_idle(self):
        if self.state() != (30, ''):
            raise RadioError('Wi-Fi Direct is busy or unavailable. Check Wi-Fi and try again.')

    def connect(self, ctrl, peer, join):
        if self.created or not MAC.fullmatch(peer):
            raise RadioError('Invalid or repeated Wi-Fi Direct request.')
        self.check_idle()
        self.nm('connection', 'add', 'save', 'no', 'type', 'wifi-p2p', 'con-name', 'fc-miracast-' + self.uuid[:8],
                'connection.uuid', self.uuid, 'ifname', self.device, 'wifi-p2p.peer', peer,
                'wifi-p2p.wfd-ies', '00:00:06:00:11:1c:44:00:32', 'ipv4.method', 'disabled',
                'ipv6.method', 'disabled', 'connection.autoconnect', 'no')
        self.created = True
        self.nm('connection', 'up', 'uuid', self.uuid, wait=0)
        if join:
            # NM 1.52 always initiates negotiation. A sender that already
            # owns its group needs an explicit join during NM's CONFIG stage.
            self.wait_for(50)
            # Stop our outstanding GO negotiation first. Otherwise its retries
            # can outlive the join request and prevent WPS from starting.
            checked(ctrl, 'P2P_CANCEL')
            checked(ctrl, 'P2P_CONNECT ' + peer + ' pbc join')

    def wait_for(self, wanted):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            state, current = self.state()
            if (current and current != self.uuid) or state > wanted:
                break
            if state == wanted and current == self.uuid:
                return
            time.sleep(.1)
        raise RadioError('The approved Wi-Fi Direct connection did not become ready.')

    def close(self):
        if self.created:
            self.nm('connection', 'delete', 'uuid', self.uuid)
            self.created = False


def listen(ctrl, mon, station, commands, send=report, configure=assign_address, now=time.monotonic, network=None):
    """One approved phone per session. Only the server owns the command pipe."""
    interfaces = ctrl.request('INTERFACES').split()
    if not interfaces or 'FAIL' in interfaces or 'UNKNOWN' in interfaces:
        raise RadioError('Could not check the current Wi-Fi Direct connections.')
    if any(i.startswith('p2p-') and not i.startswith('p2p-dev-') for i in interfaces):
        raise RadioError('Wi-Fi Direct is already in use. Stop the other connection first.')
    if network:
        network.check_idle()
    saved = save_settings(ctrl)
    if saved.get('wfd') != '' or saved.get('wifi_display') not in ('0', '1'):
        raise RadioError('Another wireless display is active or this SteamOS build lacks Wi-Fi Display.')
    # A fresh supplicant returns FAIL for an unset device_name.
    saved.setdefault('device_name', '')
    if not saved['device_name'].isprintable() or len(saved['device_name']) > 64:
        raise RadioError('The current Wi-Fi Direct name cannot be restored safely.')
    connected = station_up(station)
    checked(mon, 'ATTACH')
    disc = Discovery(now=now)
    active = approved = pending = peer = None
    changed = []
    connecting = False
    deadline = now() + 120
    check_at = now() + 2
    try:
        for key, value in [('wifi_display', '1'), ('device_name', 'Steam Frame')]:
            if saved[key] != value:
                checked(ctrl, 'SET ' + key + ' ' + value)
                changed.append(('SET ' + key + ' ' + saved[key], 'GET ' + key, value))
        checked(ctrl, 'WFD_SUBELEM_SET 0 ' + SINK_DEVICE_INFO)
        changed.append(('WFD_SUBELEM_SET 0 ', 'WFD_SUBELEM_GET 0', SINK_DEVICE_INFO))
        checked(ctrl, 'P2P_LISTEN')
        changed.append(('P2P_STOP_FIND', None, None))
        send('listening')
        while now() < deadline:
            if now() >= check_at:
                if connected and not station_up(station):
                    raise RadioError('Wi-Fi disconnected. Stopped casting to let SteamOS reconnect.')
                check_at = now() + 2
            ready, _, _ = select.select([commands, mon.sock], [], [], 0.5)
            actions = []
            if commands in ready:
                line = commands.readline(128)
                if not line or line == 'stop\n':
                    return
                if not pending or line not in (f'accept {pending}\n', f'decline {pending}\n'):
                    raise RadioError('This pairing request has expired.')
                yes = line.startswith('accept ')
                pending = None
                if not yes:
                    # No connection has started. P2P_REJECT also blacklists
                    # this device for future sessions on the shared radio.
                    return
                actions = disc.answer(peer, True)
                approved = peer
                send('connecting')
                deadline = now() + 45
            elif mon.sock in ready:
                event = mon.event(1)
                if not event:
                    continue
                actions = disc.on_event(event)
            for kind, value in actions:
                if kind == 'ask':
                    if pending or approved or not MAC.fullmatch(value.addr):
                        disc.asked.pop(value.addr, None)
                        continue
                    peer = value.addr
                    info = peer_info(ctrl.request('P2P_PEER ' + peer))
                    name = info.get('device_name') or value.name or 'Unknown device'
                    pending = secrets.token_hex(12)
                    send('approval', name=''.join(c for c in name if c.isprintable())[:64],
                         address=peer, request=pending)
                    deadline = now() + 30
                elif kind == 'cmd' and approved and not active and not connecting:
                    if value in (f'P2P_CONNECT {approved} pbc join', f'P2P_CONNECT {approved} pbc go_intent=0'):
                        if network:
                            network.connect(ctrl, approved, value.endswith(' pbc join'))
                        else:
                            checked(ctrl, value)
                        connecting = True
                elif kind == 'group' and connecting and not active:
                    if value.role == 'GO' and GROUP.fullmatch(value.ifname):
                        # Our negotiation made us group owner. We support only
                        # the client role, so release this newly created group.
                        active = value.ifname
                        raise RadioError('The sender needs the Frame to run a hotspot. This mode is unsupported.')
                    if value.peer != approved or value.role != 'client' or not GROUP.fullmatch(value.ifname):
                        raise RadioError('The sender must own the approved Wi-Fi Direct group.')
                    active = value.ifname
                    connecting = False
                    if network:
                        network.wait_for(100)
                    sender = configure(value)
                    info = peer_info(ctrl.request('P2P_PEER ' + approved))
                    port = wfd_rtsp_port(info.get('wfd_subelems')) or 7236
                    if port < 1024:
                        raise RadioError('The sender advertised an unsupported display port.')
                    send('connected', source=f'{sender}:{port}')
                    deadline = now() + 4 * 3600
                elif kind == 'removed' and active and value == active:
                    active = None
                    return
                elif kind == 'log' and connecting and 'FAIL' in value:
                    raise RadioError('Wi-Fi Direct pairing failed. Start again and choose Steam Frame.')
        raise RadioError('Casting timed out. Start again to accept a new connection.')
    finally:
        failed = False
        if network:
            try:
                network.close()
            except (OSError, RadioError, subprocess.SubprocessError):
                failed = True
        elif active:
            changed.append(('P2P_GROUP_REMOVE ' + active, None, None))
        elif connecting:
            changed.append(('P2P_CANCEL', None, None))
        if approved:
            # A join can leave NM's initial push-button negotiation authorized.
            # Without revocation, the next attempt can form a group before
            # we see a fresh approval request. Never flush unrelated peers.
            try:
                if (ctrl.request('P2P_UNAUTHORIZE ' + approved, timeout=2) != 'OK'
                        and not ctrl.request('P2P_PEER ' + approved, timeout=2).startswith('FAIL')):
                    failed = True
            except OSError:
                failed = True
        for undo, query, ours in reversed(changed):
            try:
                if not query or ctrl.request(query, timeout=2) == ours:
                    checked(ctrl, undo)
            except (OSError, RadioError):
                failed = True
        if failed:
            raise RadioError('SteamOS could not restore all Wi-Fi Direct settings. Restart the Frame.')


def main():
    if os.geteuid() != 0:
        raise SystemExit('The headset radio helper needs elevated access.')
    import contextlib
    import fcntl

    def stop(*_):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGHUP, stop)
    os.umask(0o077)
    try:
        with contextlib.ExitStack() as stack:
            lock = stack.enter_context(open('/run/frame-control-miracast.lock', 'a'))
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise RadioError('A casting session is already running.') from None
            sockets = [stack.enter_context(contextlib.closing(WpaCtrl(path)))
                       for path in (CONTROL, CONTROL, STATION)]
            network = NetworkManager() if os.path.isdir('/run/NetworkManager') else None
            listen(*sockets, sys.stdin, network=network)
    except KeyboardInterrupt:
        pass
    except RadioError as exc:
        report('error', message=str(exc))
        return 1
    except (OSError, ValueError, subprocess.SubprocessError, IndexError):
        report('error', message='Could not use the Frame Wi-Fi Direct interface. Check Wi-Fi and try again.')
        return 1
    report('off')
    return 0


if __name__ == '__main__':
    sys.exit(main())
