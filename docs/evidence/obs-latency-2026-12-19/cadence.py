"""Repeated pictures in the helper's real Frame command (method of PR #1004).

  cadence.py HELPER LABEL: runs HELPER's remote_command on the Frame for 7 s
  of moving pattern at FFmpeg verbose level. Reports the fps filter's dup
  count and repeated decoded pictures in the centre crop.
"""
import hashlib, importlib.util, json, os, re, subprocess, sys, time
HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location('h', sys.argv[1]); h = importlib.util.module_from_spec(spec); spec.loader.exec_module(h)
cmd = h.remote_command().replace('-loglevel warning', '-loglevel verbose').replace(' -f mpegts', ' -t 7 -f mpegts')
remote = f'cd /tmp/obs-latency && (timeout 12 python3 cadence_pattern.py 11 >/dev/null 2>&1 &); sleep 2; {cmd}'
r = subprocess.run(['ssh', 'frame', remote], capture_output=True, timeout=60)
dups = [int(x) for x in re.findall(rb'(\d+) frames duplicated', r.stderr)]
raw = subprocess.run(['ffmpeg', '-v', 'error', '-i', 'pipe:0', '-map', '0:v', '-vf', 'crop=iw/10:ih/10,format=gray',
                      '-f', 'rawvideo', '-'], input=r.stdout, capture_output=True).stdout
size = 128 * 72
frames = [raw[i:i + size] for i in range(0, len(raw) - size + 1, size)]
# PR #1004's metric: a picture counts as new when the mean absolute luma change exceeds 1.5/255.
change = [sum(abs(x - y) for x, y in zip(a, b)) / size for a, b in zip(frames, frames[1:])]
repeats = sum(c <= 1.5 for c in change)
levels = [round(sum(f) / size) for f in frames[::15]]
out = {'label': sys.argv[2], 'fps_filter_dup': dups[-1] if dups else None, 'decoded_frames': len(frames),
       'repeated_pictures': repeats, 'centre_levels_every_15': levels, 'ts_bytes': len(r.stdout)}
os.makedirs(os.path.join(HERE, 'runs'), exist_ok=True)
json.dump(out, open(os.path.join(HERE, 'runs', f"{time.strftime('%H%M%S')}-cadence-{sys.argv[2]}.json"), 'w'), indent=1)
print(json.dumps(out))
