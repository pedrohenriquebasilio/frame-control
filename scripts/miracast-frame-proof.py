#!/usr/bin/env python3
"""Shows a simulated Miracast cast as a panel on a real Frame and records what
the headset's viewer decoded. Runs on a Linux companion with SSH to the Frame.

    python3 scripts/miracast-frame-proof.py --frame frame --seconds 20 [--shot out.png]

The sender is tests/wfd_sim.py on loopback (real H.264 from ffmpeg's
rtp_mpegts muxer). The panel, tunnel and viewer are Frame Control's own
(ui/frame_miracastview.py). Only this run's viewer browser profile
(miracast-view) is closed afterwards. Prints one JSON line of evidence.
"""
import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'ui'))
sys.path.insert(0, str(ROOT / 'tests'))
import frame_miracastview as mv  # noqa: E402
from frame_macview import _quote  # noqa: E402
import wfd_sim  # noqa: E402


def main():
    p = argparse.ArgumentParser()
    p.add_argument('--frame', default='frame')
    p.add_argument('--seconds', type=float, default=20)
    p.add_argument('--shot', help='save a headset (stereo) screenshot while the panel is up')
    args = p.parse_args()
    sim = wfd_sim.SimSource(ffmpeg=True).start()
    run = mv.ssh_runner(args.frame)
    view = mv.MiracastView(['ssh', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=8'], run, args.frame,
                           source='127.0.0.1:%d' % sim.port)
    evidence = {'samples': []}
    try:
        view.ensure_agent()
        deadline = time.monotonic() + 30
        while view.receiver().get('state') != 'playing':
            if time.monotonic() > deadline:
                raise SystemExit('never playing: %s' % view.receiver())
            time.sleep(0.2)
        t0 = time.monotonic()
        evidence['panel'] = view.show(mv.SRC, width=1920, height=1080)
        evidence['show_seconds'] = round(time.monotonic() - t0, 2)
        evidence['route'] = view.route
        end = time.monotonic() + args.seconds
        shot_at = time.monotonic() + args.seconds / 2
        while time.monotonic() < end:
            st = view.receiver()
            evidence['samples'].append({k: st.get(k) for k in ('state', 'frames', 'keyframes', 'decoded', 'dropped', 'gaps')})
            if args.shot and shot_at and time.monotonic() > shot_at:
                shot_at = 0
                out = run('python3 -', stdin=(ROOT / 'ui' / 'frame_vrshot.py').read_text(), timeout=30)
                result = json.loads(out.strip().splitlines()[-1])
                if result.get('path'):
                    subprocess.run(['scp', '-q', '%s:%s' % (args.frame, result['path']), args.shot], check=True)
                    stem = result['path'].rsplit('.', 1)[0]
                    run('rm -f %s*' % _quote(stem))
                evidence['shot'] = result
            time.sleep(1)
        evidence['final'] = view.receiver()
        evidence['viewers'] = len(view.call('/status').get('streams', []))
    finally:
        try:
            view.stop(mv.SRC)
            time.sleep(3)  # the viewer closes its window, then the profile's browser is ended
        except mv.MacViewError as e:
            evidence['stop_error'] = str(e)
        view.shutdown()
        sim.teardown_event.set()
        sim.stop()
    left = run("pgrep -fa '[f]rame-control/miracast-view' || true").strip()
    evidence['viewer_processes_left'] = left
    print(json.dumps(evidence))


if __name__ == '__main__':
    main()
