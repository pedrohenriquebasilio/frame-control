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
import json
import os
import re
import subprocess
import sys
import tempfile
import time

from frame_miracast_radio import (Discovery, Group, Request, WpaCtrl, is_source, peer_info,
                                  save_settings, wfd_rtsp_port)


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
