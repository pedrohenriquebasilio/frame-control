"""Run on the Frame beside ui/frame_media_player.py, frame_media.py and frame_splat.py.

Flips a head-locked OpenVR square between black and white at random intervals
and, at the same time, reads /dev/video99 (the SteamVR mirror the OBS helper
encodes). Prints JSON lines on stdout, timed with this host's CLOCK_REALTIME:
  {"kind": "flip", "t": ..., "white": true}    after SetOverlayRaw returned
  {"kind": "mirror", "t": ..., "white": true}  first mirror frame read with the new colour
"""
import json
import os
import random
import signal
import subprocess
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from frame_media_player import Overlay, OverlayBusy  # noqa: E402

os.environ.setdefault('XDG_RUNTIME_DIR', f'/run/user/{os.getuid()}')
duration = float(sys.argv[1]) if len(sys.argv) > 1 else 60
mirror_tap = '--no-mirror-tap' not in sys.argv
quit = threading.Event()
signal.signal(signal.SIGTERM, lambda *_: quit.set())
lock = threading.Lock()


def emit(**event):
    with lock:
        print(json.dumps(event), flush=True)


def wake():
    while not quit.is_set():
        subprocess.run(['/opt/steamvr/bin/linuxarm64/vrcmd', '--handlewakeup'],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        quit.wait(1)


W, H = 16, 9


def tap():
    # Centre 10% of the mirror, averaged down to 16x9 grey pixels per frame.
    cmd = ['ffmpeg', '-hide_banner', '-loglevel', 'error', '-nostdin',
           '-f', 'v4l2', '-video_size', '1920x1080', '-i', '/dev/video99',
           '-vf', f'crop=192:108,scale={W}:{H}:flags=area,format=gray',
           '-f', 'rawvideo', '-flush_packets', '1', '-']
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE)
    white = None
    try:
        while not quit.is_set():
            frame = proc.stdout.read(W * H)
            if len(frame) < W * H:
                break
            now = time.time()
            level = sum(frame) / len(frame)
            state = white
            if level > 170:
                state = True
            elif level < 80:
                state = False
            if state != white:
                white = state
                emit(kind='mirror', t=now, white=white, level=round(level, 1))
    finally:
        proc.terminate()
        proc.wait()


threading.Thread(target=wake, daemon=True).start()
if mirror_tap:
    threading.Thread(target=tap, daemon=True).start()
vr = Overlay()
handle = vr.create('framecontrol.obs.latency', 0.5, 1.0, order=200)
black = b'\x00\x00\x00\xff' * 64 * 64
white = b'\xff\xff\xff\xff' * 64 * 64
try:
    vr.pixels(handle, black, 64, 64)
    end = time.monotonic() + duration
    state = False
    quit.wait(2)
    while not quit.is_set() and time.monotonic() < end:
        state = not state
        try:
            before = time.time()
            vr.pixels(handle, white if state else black, 64, 64)
            emit(kind='flip', t=before, done=time.time(), white=state)
        except OverlayBusy:
            emit(kind='busy', t=time.time())
            state = not state
        quit.wait(random.uniform(0.8, 1.4))
finally:
    quit.set()
    vr.close()
