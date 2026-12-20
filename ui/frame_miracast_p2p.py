#!/usr/bin/env python3
"""Opt-in Wi-Fi Direct discovery and approval for the Miracast companion.

Run it on a Linux machine with a *dedicated* Wi-Fi radio that has its own
wpa_supplicant instance (see docs/miracast-receiver.md). It:

1. advertises the radio as a Miracast primary sink (Wi-Fi Display IE),
2. listens for a phone or PC that picks it, and asks you before accepting.
   Nothing is accepted automatically unless you list its P2P device address
   with --allow,
3. accepts as a group client (GO intent 0) or by joining the sender's group
   when it sends an invitation (Samsung DeX does),
4. gets an address on the group (DHCP through busybox udhcpc, or the address
   wpa_supplicant assigned), then
5. writes the sender's RTSP address to --handoff for frame_miracastview.py.

It needs whatever rights reach that wpa_supplicant's control socket and
configure the group interface (usually root, on that radio only). It opens
no listening sockets. It refuses a radio that already has a P2P group or is connected to a
network. On exit it stops advertising, removes only the groups it started and
restores the settings it changed.
"""
import argparse
from dataclasses import dataclass
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import time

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
        self.sock.bind(self.local)
        self.sock.connect(path)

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
            os.unlink(self.local)
            os.rmdir(self.dir)
        except OSError:
            pass


LEASE_MARK = 'FRAME-LEASE '


def lease_script():
    """busybox udhcpc -s target: apply the lease and report it on stdout."""
    if sys.argv[1] not in ('bound', 'renew'):
        return 0
    env = os.environ
    subprocess.run(['ip', 'addr', 'replace', '%s/%s' % (env['ip'], env.get('mask', '24')), 'dev', env['interface']],
                   check=True)
    print(LEASE_MARK + json.dumps({k: env.get(k, '') for k in ('ip', 'mask', 'router', 'serverid')}), flush=True)
    return 0


def address(group, dhcp_timeout=20):
    """Our address on the group and the sender's. Returns the sender's IP."""
    if group.role != 'client':
        raise RuntimeError('The sender made this receiver the group owner, which needs a DHCP server. '
                           'Not supported yet; ask the sender to connect again.')
    if group.go_ip and group.ip:
        subprocess.run(['ip', 'addr', 'replace', '%s/%s' % (group.ip, group.mask or '24'), 'dev', group.ifname],
                       check=True)
        return group.go_ip
    out = subprocess.run(['busybox', 'udhcpc', '-i', group.ifname, '-n', '-q', '-f', '-t', str(dhcp_timeout // 3),
                          '-T', '3', '-s', os.path.abspath(__file__)],
                         capture_output=True, text=True, timeout=dhcp_timeout + 10)
    for line in out.stdout.splitlines():
        if line.startswith(LEASE_MARK):
            lease = json.loads(line[len(LEASE_MARK):])
            return lease['router'] or lease['serverid']
    raise RuntimeError('No address from the sender over Wi-Fi Direct: ' + (out.stderr.strip()[-200:] or 'timeout'))


def handoff(path, data):
    """Atomic write, readable only by the person who started the helper."""
    if not path:
        return
    directory = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(dir=directory, prefix='.frame-miracast-')
    with os.fdopen(fd, 'w') as f:
        json.dump(data, f)
    uid, gid = os.environ.get('SUDO_UID'), os.environ.get('SUDO_GID')
    if uid and gid and os.geteuid() == 0:
        os.chown(tmp, int(uid), int(gid))
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def printable(text, limit=64):
    """A sender-chosen name, safe to show on a terminal: no control or escape
    characters, bounded length."""
    return ''.join(c for c in str(text) if c.isprintable())[:limit]


def ask_tty(req, peer_name, tty='/dev/tty'):
    """Asks on the controlling terminal; no terminal means no."""
    question = '\nAccept a Miracast connection from "%s" (%s)? [y/N] ' % (
        printable(peer_name or req.name or 'unknown'), printable(req.addr, 17))
    try:
        # Separate opens: a text-mode 'r+' open of a tty fails (not seekable).
        with open(tty, 'w') as out, open(tty, 'r') as answer:
            out.write(question)
            out.flush()
            return answer.readline().strip().lower() in ('y', 'yes')
    except OSError:
        return False


def check_radio(ctrl, ctrl_path):
    """Refuse a radio that is already in use: an existing P2P group, or its
    station interface connected to a network."""
    for name in ctrl.request('INTERFACES').split():
        if name.startswith('p2p-') and not name.startswith('p2p-dev-'):
            raise RuntimeError('This radio already has a Wi-Fi Direct group (%s). Use a dedicated radio.' % name)
        station = os.path.join(os.path.dirname(ctrl_path), name)
        if name.startswith('p2p-dev-') or not os.path.exists(station):
            continue
        other = WpaCtrl(station)
        try:
            status = dict(l.split('=', 1) for l in other.request('STATUS').splitlines() if '=' in l)
        finally:
            other.close()
        if status.get('wpa_state') == 'COMPLETED':
            raise RuntimeError('This radio is connected to "%s". Use a dedicated radio, not one in use.'
                               % status.get('ssid', '?'))


def save_settings(ctrl):
    saved = {k: ctrl.request('GET ' + k) for k in Discovery.SETTINGS}
    saved = {k: v for k, v in saved.items() if not v.startswith('FAIL') and '\n' not in v}
    wfd = ctrl.request('WFD_SUBELEM_GET 0')
    if re.fullmatch(r'[0-9a-fA-F]*', wfd):
        saved['wfd'] = wfd
    return saved


def run(args, ctrl, mon, ask=ask_tty, log=print, ctrl_path=''):
    disc = Discovery(args.allow)
    check_radio(ctrl, ctrl_path)
    saved = save_settings(ctrl)
    groups = set()
    current = None
    # Everything after the settings are saved is undone by the finally block,
    # including a setup command or ATTACH that fails part way.
    try:
        for cmd in Discovery.setup(args.name):
            reply = ctrl.request(cmd)
            if reply != 'OK':
                raise RuntimeError('wpa_supplicant refused "%s": %s' % (cmd, reply))
        if mon.request('ATTACH') != 'OK':
            raise RuntimeError('Could not watch wpa_supplicant events')
        log('Advertising "%s" as a Miracast receiver. Pick it on the phone or PC.' % args.name)
        handoff(args.handoff, {'source': None})
        deadline = time.monotonic() + args.seconds if args.seconds else None
        while deadline is None or time.monotonic() < deadline:
            line = mon.event(1.0)
            if line is None:
                continue
            pending = disc.on_event(line)
            while pending:
                kind, value = pending.pop(0)
                if kind == 'cmd':
                    reply = ctrl.request(value, timeout=10)
                    if not reply.startswith(('OK', 'FAIL')) and not re.fullmatch(r'[0-9a-f]+', reply):
                        log('wpa_supplicant: %s -> %s' % (value, reply))
                elif kind == 'ask':
                    name = peer_info(ctrl.request('P2P_PEER ' + value.addr)).get('device_name', '')
                    pending += disc.answer(value.addr, ask(value, name))
                elif kind == 'group':
                    groups.add(value.ifname)
                    try:
                        sender_ip = address(value)
                        info = peer_info(ctrl.request('P2P_PEER ' + value.peer))
                        port = wfd_rtsp_port(info.get('wfd_subelems')) or 7236
                        current = value.ifname
                        source = '%s:%d' % (sender_ip, port)
                        handoff(args.handoff, {'source': source, 'iface': value.ifname,
                                               'name': info.get('device_name', '')})
                        log('Connected: sender RTSP at %s' % source)
                    except (RuntimeError, OSError, subprocess.SubprocessError, ValueError) as e:
                        log('Group failed: %s' % e)
                        ctrl.request('P2P_GROUP_REMOVE ' + value.ifname)
                elif kind == 'removed':
                    groups.discard(value)
                    if value == current:
                        current = None
                        handoff(args.handoff, {'source': None})
                        log('The sender disconnected.')
                    ctrl.request('P2P_LISTEN')
                elif kind == 'log':
                    log(value)
    finally:
        for cmd in Discovery.teardown(groups, saved):
            try:
                reply = ctrl.request(cmd)
            except OSError as e:
                reply = 'FAIL (%s)' % e
            if reply.startswith('FAIL'):
                log('Cleanup: wpa_supplicant refused "%s": %s' % (cmd, reply))
        try:
            handoff(args.handoff, {'source': None})
        except OSError as e:
            log('Could not clear the handoff file: %s' % e)


def main(argv=None):
    if len(sys.argv) == 2 and sys.argv[1] in ('deconfig', 'bound', 'renew', 'leasefail', 'nak'):
        return lease_script()
    p = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    p.add_argument('--ctrl', required=True, help="the wpa_supplicant control socket of the P2P device, "
                                                 "for example /run/frame-p2p/p2p-dev-wlan1")
    p.add_argument('--name', default='Frame Miracast', help='the name phones and PCs list')
    p.add_argument('--allow', action='append', default=[], metavar='P2P_ADDRESS',
                   help='accept this sender without asking (repeatable)')
    p.add_argument('--handoff', help='where to write the sender address for frame_miracastview.py --source-file')
    p.add_argument('--seconds', type=int, default=0, help='stop after this long (0: until Ctrl-C)')
    args = p.parse_args(argv)
    ctrl, mon = WpaCtrl(args.ctrl), WpaCtrl(args.ctrl)
    try:
        run(args, ctrl, mon, ctrl_path=args.ctrl)
    except KeyboardInterrupt:
        pass
    except (RuntimeError, OSError) as e:
        print('frame_miracast_p2p: %s' % e, file=sys.stderr)
        return 1
    finally:
        ctrl.close()
        mon.close()
    return 0


if __name__ == '__main__':
    sys.exit(main())
