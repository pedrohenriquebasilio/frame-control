"""Audio/video offset of the Frame Media Source in an OBS recording.

  av.py --helper PATH --label NAME [--seconds 42]

Starts the OBS helper, recreates the Media Source, records in OBS while the
2026-10-25 stimulus (../obs-validation-2026-10-25/stimulus.py) shows a white
marker and plays a 200 ms 1 kHz tone together every five seconds, then runs
that folder's analyse.py on the recording. Positive audio_minus_video_ms means
sound comes after the picture. OBS runs in the `obslat` container.
"""
import argparse
import asyncio
import json
import os
import subprocess
import sys
import time

import websockets

HERE = os.path.dirname(os.path.abspath(__file__))
OCT = os.path.join(HERE, '..', 'obs-validation-2026-10-25')


async def obs(kind, data=None):
    async with websockets.connect('ws://127.0.0.1:4455', max_size=None) as ws:
        await ws.recv()
        await ws.send(json.dumps({'op': 1, 'd': {'rpcVersion': 1}}))
        await ws.recv()
        await ws.send(json.dumps({'op': 6, 'd': {'requestType': kind, 'requestId': '1', 'requestData': data or {}}}))
        while True:
            reply = json.loads(await ws.recv())
            if reply['op'] == 7:
                return reply['d']


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--helper', required=True)
    ap.add_argument('--label', required=True)
    ap.add_argument('--seconds', type=float, default=42)
    args = ap.parse_args()
    subprocess.run(['scp', '-q', os.path.join(OCT, 'stimulus.py'), 'frame:/tmp/obs-latency/'], check=True)
    helper = subprocess.Popen([sys.executable, args.helper, '--port', '15099'], stderr=subprocess.DEVNULL)
    try:
        time.sleep(4)
        subprocess.run([sys.executable, os.path.join(HERE, 'obs_source.py')], check=True, stdout=subprocess.DEVNULL)
        time.sleep(6)
        subprocess.run(['docker', 'exec', 'obslat', 'sh', '-c', 'rm -rf /tmp/rec; mkdir -p /tmp/rec'], check=True)
        asyncio.run(obs('SetRecordDirectory', {'recordDirectory': '/tmp/rec'}))
        asyncio.run(obs('StartRecord'))
        subprocess.run(['ssh', 'frame', f'cd /tmp/obs-latency && timeout -s TERM {args.seconds} python3 -u stimulus.py'],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(3)
        stopped = asyncio.run(obs('StopRecord'))
        path = stopped['responseData']['outputPath']
    finally:
        helper.terminate()
        helper.wait(timeout=15)
    time.sleep(2)
    out = f'/tmp/obslat/av-{args.label}-{int(time.time())}{os.path.splitext(path)[1]}'
    subprocess.run(['docker', 'cp', f'obslat:{path}', out], check=True)
    analysis = subprocess.run([sys.executable, os.path.join(OCT, 'analyse.py'), out], capture_output=True, text=True)
    result = json.loads(analysis.stdout)
    keep = {k: result[k] for k in ('duration_s', 'video_frames', 'visual_markers_s', 'audio_onsets_s',
                                   'audio_minus_video_ms', 'offset_median_ms', 'offset_min_max_ms')}
    os.makedirs(os.path.join(HERE, 'runs'), exist_ok=True)
    with open(os.path.join(HERE, 'runs', f"{time.strftime('%H%M%S')}-av-{args.label}.json"), 'w') as fh:
        json.dump({'label': args.label, 'helper': os.path.basename(args.helper), **keep}, fh, indent=1)
    print(args.label, keep['offset_median_ms'], keep['offset_min_max_ms'], len(keep['audio_minus_video_ms']))


if __name__ == '__main__':
    main()
