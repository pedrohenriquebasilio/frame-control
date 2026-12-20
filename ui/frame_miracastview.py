#!/usr/bin/env python3
"""Experimental Miracast receiver: show a phone or PC that casts to a Linux
companion as a panel in the Frame. Opt-in command; the app never starts it.

    python3 ui/frame_miracastview.py --experimental --frame frame \\
        --source-file /run/user/$UID/frame-miracast.json

The source comes from frame_miracast_p2p.py's handoff file (an approved
Wi-Fi Direct sender) or from --source IP:PORT. The viewer, tunnel and panel
launch are Mac in the headset's (frame_macview.MacView); only the helper
process differs (frame_miracast_agent.py). See docs/miracast-receiver.md.
"""
import argparse
import json
import os
import subprocess
import sys
import time

from frame_macview import MacView, MacViewError, ROOT
from frame_miracast_agent import SRC, parse_source


class MiracastView(MacView):
    host = 'miracast'
    viewer_profile = 'miracast-view'

    def __init__(self, *args, source=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.prefer_usb = False  # the Mac-only USB-C route probe
        self.source = source

    def unavailable(self):
        if not sys.platform.startswith('linux'):
            return 'The Miracast receiver companion runs on Linux.'
        return None

    def build(self):
        pass

    def agent_command(self):
        return [sys.executable, str(ROOT / 'ui' / 'frame_miracast_agent.py')]

    def agent_environment(self):
        env = super().agent_environment()
        if self.source:
            env['FRAME_MIRACAST_SOURCE'] = self.source
        return env

    def set_source(self, source):
        self.source = source
        return self.call('/source', method='POST', **({'addr': source} if source else {}))

    def receiver(self):
        return self.call('/status').get('miracast', {})


class RemoteError(MacViewError):
    def __init__(self, message, stdout=''):
        super().__init__(message)
        self.stdout = stdout


def ssh_runner(frame):
    def run(remote, stdin=None, timeout=30):
        r = subprocess.run(['ssh', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=8', frame, remote],
                           input=stdin, capture_output=True, text=True, timeout=timeout)
        if r.returncode:
            raise RemoteError((r.stderr or r.stdout).strip()[-400:] or 'ssh failed', r.stdout)
        return r.stdout
    return run


def read_handoff(path):
    try:
        with open(path) as f:
            source = json.load(f).get('source')
    except (OSError, ValueError, AttributeError):
        return None
    if not source:
        return None
    try:
        parse_source(source)
    except ValueError:
        return None
    return source


def main(argv=None):
    p = argparse.ArgumentParser(description='Experimental: a Miracast cast as a Frame panel.')
    p.add_argument('--experimental', action='store_true', required=True,
                   help='required: this is an unfinished feature (docs/miracast-receiver.md)')
    p.add_argument('--frame', default='frame', help='SSH alias of the headset')
    src = p.add_mutually_exclusive_group(required=True)
    src.add_argument('--source', help='the sender RTSP address, IP:PORT')
    src.add_argument('--source-file', help="frame_miracast_p2p.py's --handoff file")
    p.add_argument('--once', action='store_true', help='exit after the first cast ends')
    args = p.parse_args(argv)
    if args.source:
        parse_source(args.source)
    view = MiracastView(['ssh', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=8'], ssh_runner(args.frame),
                        args.frame, source=args.source)
    shown, last_message, current = False, None, args.source
    try:
        view.ensure_agent()
        while True:
            if args.source_file:
                wanted = read_handoff(args.source_file)
                if wanted != current:
                    view.set_source(wanted)
                    current = wanted
            state = view.receiver()
            if state.get('message') != last_message:
                last_message = state.get('message')
                print('[miracast] %s' % last_message, flush=True)
            if state.get('state') == 'playing' and not shown:
                mode = state.get('mode', '1920x1080@30').split('@')[0].split('x')
                result = view.show(SRC, width=int(mode[0]), height=int(mode[1]))
                print('[miracast] panel %s' % result['panel'], flush=True)
                shown = True
            elif state.get('state') != 'playing' and shown:
                view.stop(SRC)
                shown = False
                if args.once:
                    break
            time.sleep(0.5)
    except KeyboardInterrupt:
        pass
    except MacViewError as e:
        print('[miracast] %s' % e, file=sys.stderr)
        return 1
    finally:
        view.shutdown()
    return 0


if __name__ == '__main__':
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    sys.exit(main())
