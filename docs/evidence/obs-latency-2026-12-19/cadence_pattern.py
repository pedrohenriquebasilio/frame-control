"""Run on the Frame beside frame_media_player.py: a head-locked square whose grey
level changes about 40 times a second, so every new mirror frame differs."""
import os, subprocess, sys, threading, time
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from frame_media_player import Overlay, OverlayBusy
os.environ.setdefault('XDG_RUNTIME_DIR', f'/run/user/{os.getuid()}')
def wake():  # keep the unworn headset rendering, as marker.py does
    while True:
        subprocess.run(['/opt/steamvr/bin/linuxarm64/vrcmd', '--handlewakeup'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(1)
threading.Thread(target=wake, daemon=True).start()
vr = Overlay(); h = vr.create('framecontrol.obs.cadence', 0.5, 1.0, order=200)
end = time.monotonic() + float(sys.argv[1]); i = 0
try:
    while time.monotonic() < end:
        g = 40 + (i * 37) % 180; i += 1
        try: vr.pixels(h, bytes((g, g, g, 255)) * 64 * 64, 64, 64)
        except OverlayBusy: pass
        time.sleep(1 / 40)
finally:
    vr.close()
