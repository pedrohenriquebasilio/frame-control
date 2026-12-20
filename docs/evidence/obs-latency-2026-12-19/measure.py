"""Measure Frame mirror -> OBS latency with marker.py on the Frame.

Runs the OBS helper under test toward a tee port. The tee timestamps each
datagram, forwards it to OBS's port and feeds a single-threaded low-delay
FFmpeg decoder (the fastest a receiver can show a picture). If --obs is given,
obs-websocket screenshots of the Media Source are polled as fast as OBS
answers. Each tap records the first time it sees the marker's new colour.

Needs: python3 with numpy and websockets (only for --obs), ffmpeg, ssh frame.
"""
import argparse
import asyncio
import base64
import json
import os
import re
import shlex
import socket
import statistics
import struct
import subprocess
import sys
import threading
import time
import zlib

HERE = os.path.dirname(os.path.abspath(__file__))
REMOTE = '/tmp/obs-latency'
W, H = 16, 9


def clock_offset(frame, samples=20):
    """Frame CLOCK_REALTIME minus this host's, from the lowest-RTT exchange."""
    script = 'import sys,time\nfor _ in sys.stdin: print(time.time(),flush=True)'
    proc = subprocess.Popen(['ssh', frame, f'python3 -u -c {shlex.quote(script)}'],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    best = None
    for _ in range(samples):
        a = time.time()
        proc.stdin.write('\n')
        proc.stdin.flush()
        remote = float(proc.stdout.readline())
        b = time.time()
        if best is None or b - a < best[0]:
            best = (b - a, remote - (a + b) / 2)
    proc.stdin.close()
    proc.wait()
    return {'rtt_ms': best[0] * 1000, 'offset_s': best[1]}


class Edges:
    def __init__(self, name):
        self.name, self.white, self.events = name, None, []

    def level(self, t, level):
        state = self.white
        if level > 170:
            state = True
        elif level < 80:
            state = False
        if state != self.white:
            self.white = state
            self.events.append({'t': t, 'white': state, 'level': round(level, 1)})


def decoder_tap(edges, stop, threads):
    cmd = ['ffmpeg', '-hide_banner', '-loglevel', 'info', '-nostdin', '-copyts',
           '-fflags', 'nobuffer', '-flags', 'low_delay', '-probesize', '32768', '-analyzeduration', '0',
           '-threads', str(threads), '-f', 'mpegts', '-i', 'pipe:0', '-map', '0:v:0',
           '-vf', f'showinfo,crop=iw/10:ih/10,scale={W}:{H}:flags=area,format=gray',
           '-fps_mode', 'passthrough', '-f', 'rawvideo', '-flush_packets', '1', 'pipe:1']
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=False)
    proc.pts = {}  # decoded frame number -> 90 kHz PTS

    def read():
        n = 0
        while True:
            frame = proc.stdout.read(W * H)
            if len(frame) < W * H:
                return
            before = len(edges.events)
            edges.level(time.time(), sum(frame) / len(frame))
            if len(edges.events) > before:
                edges.events[-1]['frame'] = n
            n += 1

    def info():
        for line in proc.stderr:
            m = re.search(rb'\bn:\s*(\d+) pts:\s*(\d+)', line)
            if m:
                proc.pts[int(m.group(1))] = int(m.group(2))
    threading.Thread(target=read, daemon=True).start()
    threading.Thread(target=info, daemon=True).start()
    return proc


def tee(listen, forward, decoder, stop, stats):
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 << 20)
    sock.bind(('127.0.0.1', listen))
    sock.settimeout(0.2)
    out = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    video_pid, pes = None, None  # pes: [pts, bytes still expected]
    while not stop.is_set():
        try:
            data = sock.recv(65536)
        except socket.timeout:
            continue
        now = time.time()
        for at in range(0, len(data) - 187, 188):
            p = data[at:at + 188]
            pid = ((p[1] & 31) << 8) | p[2]
            control = (p[3] >> 4) & 3
            offset = 5 + p[4] if control & 2 else 4
            payload = p[offset:] if control & 1 else b''
            if p[1] & 0x40 and payload[:4] == b'\x00\x00\x01\xe0':
                video_pid = pid
                length = int.from_bytes(payload[4:6], 'big')
                pts = (((payload[9] >> 1) & 7) << 30 | payload[10] << 22 | (payload[11] >> 1) << 15
                       | payload[12] << 7 | payload[13] >> 1) if payload[7] & 0x80 else None
                pes = [pts, length + 6] if length else None
                # An IDR slice (NAL type 5) follows the repeated SPS/PPS in the first packet.
                i = payload.find(b'\x00\x00\x01', 9)
                while 0 <= i < len(payload) - 3:
                    if payload[i + 3] & 31 == 5:
                        stats['idr'].append(now)
                        break
                    i = payload.find(b'\x00\x00\x01', i + 3)
            if pid == video_pid and pes:
                pes[1] -= len(payload)
                if pes[1] <= 0:
                    stats['arrivals'][pes[0]] = now
                    pes = None
        stats['datagrams'] += 1
        stats['bytes'] += len(data)
        out.sendto(data, ('127.0.0.1', forward))
        try:
            decoder.stdin.write(data)
            decoder.stdin.flush()
        except (BrokenPipeError, OSError):
            pass


def png_grey_centre(data):
    """Mean grey of the centre tenth of an 8-bit RGB(A) PNG screenshot."""
    pos, idat, width, height, kind = 8, b'', 0, 0, 0
    while pos < len(data):
        n, tag = struct.unpack('>I4s', data[pos:pos + 8])
        body = data[pos + 8:pos + 8 + n]
        if tag == b'IHDR':
            width, height, depth, kind = struct.unpack('>IIBB', body[:10])
        elif tag == b'IDAT':
            idat += body
        pos += 12 + n
    bpp = {2: 3, 6: 4}[kind]
    raw = zlib.decompress(idat)
    stride = width * bpp
    rows, prev = [], bytearray(stride)
    for y in range(height):
        f = raw[y * (stride + 1)]
        line = bytearray(raw[y * (stride + 1) + 1:(y + 1) * (stride + 1)])
        for x in range(stride):
            a = line[x - bpp] if x >= bpp else 0
            b = prev[x]
            c = prev[x - bpp] if x >= bpp else 0
            if f == 1:
                line[x] = (line[x] + a) & 255
            elif f == 2:
                line[x] = (line[x] + b) & 255
            elif f == 3:
                line[x] = (line[x] + (a + b) // 2) & 255
            elif f == 4:
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                line[x] = (line[x] + (a if pa <= pb and pa <= pc else b if pb <= pc else c)) & 255
        rows.append(line)
        prev = line
    # The centre 2x1 of a 16x9 screenshot, inside the head-locked marker.
    x0, x1 = width * 7 // 16, width * 9 // 16
    y0, y1 = height * 4 // 9, height * 5 // 9
    values = [sum(rows[y][x * bpp:x * bpp + 3]) / 3 for y in range(y0, y1) for x in range(x0, x1)]
    return sum(values) / len(values)


async def obs_poll(url, source, edges, stop, stats):
    import websockets
    async with websockets.connect(url, max_size=None) as ws:
        hello = json.loads(await ws.recv())
        await ws.send(json.dumps({'op': 1, 'd': {'rpcVersion': 1}}))
        await ws.recv()
        n = 0
        while not stop.is_set():
            n += 1
            sent = time.time()
            await ws.send(json.dumps({'op': 6, 'd': {'requestType': 'GetSourceScreenshot', 'requestId': str(n),
                                                     'requestData': {'sourceName': source, 'imageFormat': 'png',
                                                                     'imageWidth': 16, 'imageHeight': 9}}}))
            reply = json.loads(await ws.recv())
            got = time.time()
            status = reply['d']['requestStatus']
            if not status['result']:
                stats['obs_errors'] += 1
                await asyncio.sleep(0.05)
                continue
            png = base64.b64decode(reply['d']['responseData']['imageData'].split(',', 1)[1])
            stats['obs_polls'] += 1
            stats['obs_poll_ms'].append((got - sent) * 1000)
            # The screenshot was rendered somewhere inside [sent, got].
            edges.level((sent + got) / 2, png_grey_centre(png))


def pair(flips, seen):
    out = [(e['t'] - f['t']) * 1000 if e['white'] == f['white'] else None for f, e in zip(flips, seen)]
    return out + [None] * (len(flips) - len(out))


def match(flips, edges):
    """Pair flips with one tap's colour changes, in order.

    The marker alternates and holds each colour for at least 0.8 s, so a tap
    sees every displayed flip in order. Order, not proximity, pairs them: a
    latency longer than one flip interval cannot pass for a short one. The
    first flips may never be displayed while the headset wakes, and a tap can
    see a bright scene before the marker reaches it (OBS shows the room about
    two seconds late). So try skipping up to four flips and starting at each of
    the first few white edges, and keep the pairing whose latencies are all
    valid and most consistent. Random flip intervals (0.8-1.4 s) make a wrong
    pairing about ten times less consistent than a right one.
    """
    if not flips:
        return []
    best = None
    for j in range(0, 5):
        seen = [e for e in edges if e['t'] >= flips[j]['t']] if j < len(flips) else []
        starts = [i for i, e in enumerate(seen) if e['white'] == flips[j]['white']][:4] if seen else []
        for i in starts:
            values = [None] * j + pair(flips[j:], seen[i:])
            good = [v for v in values if v is not None and v >= 0]
            bad = sum(v is not None and v < 0 for v in values) + sum(v is None for v in values[j:])
            if len(good) < max(3, len(flips) - 8):
                continue
            key = statistics.pstdev(good) + 1000 * bad
            if best is None or key < best[0]:
                best = (key, values)
    if not best:
        return [None] * len(flips)
    # A tap can still miss one flip (the headset dozing mid-run). Re-pair each
    # flip with the same-colour edge nearest the run's typical latency; edges
    # of one colour are at least 1.6 s apart, so a +-0.5 s window is unique.
    typical = statistics.median(v for v in best[1] if v is not None and v >= 0) / 1000
    out = []
    for f in flips:
        near = [e for e in edges if e['white'] == f['white'] and abs(e['t'] - f['t'] - typical) < 0.5]
        out.append(min(((e['t'] - f['t']) * 1000 for e in near), key=lambda v: abs(v / 1000 - typical))
                   if near else None)
    return out


def summary(values):
    v = sorted(x for x in values if x is not None)
    if not v:
        return {'n': 0}
    return {'n': len(v), 'missing': sum(x is None for x in values), 'median_ms': round(statistics.median(v), 1),
            'min_ms': round(v[0], 1), 'max_ms': round(v[-1], 1)}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--frame', default='frame')
    ap.add_argument('--helper', default=os.path.join(HERE, '../../../scripts/obs-headset-source.py'))
    ap.add_argument('--helper-arg', action='append', default=[])
    ap.add_argument('--tap-port', type=int, default=15199)
    ap.add_argument('--obs-port', type=int, default=15099)
    ap.add_argument('--obs', help='obs-websocket URL, e.g. ws://127.0.0.1:4455')
    ap.add_argument('--obs-source', default='Frame')
    ap.add_argument('--obs-setup', help='command run once the stream flows, e.g. to (re)create the Media Source')
    ap.add_argument('--open-after-idr', type=float, help='open the OBS source this many seconds after a keyframe')
    ap.add_argument('--decoder-threads', type=int, default=1)
    ap.add_argument('--duration', type=float, default=40)
    ap.add_argument('--warmup', type=float, default=6)
    ap.add_argument('--label', required=True)
    ap.add_argument('--out', default=os.path.join(HERE, 'runs'))
    ap.add_argument('--no-mirror-tap', action='store_true')
    args = ap.parse_args()

    subprocess.run(['ssh', args.frame, f'mkdir -p {REMOTE}'], check=True)
    files = [os.path.join(HERE, 'marker.py')] + [os.path.join(HERE, '../../../ui', f) for f in
                                                  ('frame_media_player.py', 'frame_media.py', 'frame_splat.py')]
    subprocess.run(['scp', '-q', *files, f'{args.frame}:{REMOTE}/'], check=True)
    clock_before = clock_offset(args.frame)

    stop = threading.Event()
    stats = {'idr': [], 'arrivals': {}, 'datagrams': 0, 'bytes': 0, 'obs_polls': 0, 'obs_errors': 0, 'obs_poll_ms': []}
    taps = {'decoder': Edges('decoder'), 'obs': Edges('obs')}
    decoder = decoder_tap(taps['decoder'], stop, args.decoder_threads)
    threading.Thread(target=tee, args=(args.tap_port, args.obs_port, decoder, stop, stats), daemon=True).start()
    helper = subprocess.Popen([sys.executable, args.helper, '--frame', args.frame, '--port', str(args.tap_port),
                               *args.helper_arg], stderr=subprocess.PIPE, text=True)
    started = time.time()
    while stats['datagrams'] == 0 and time.time() - started < 25:
        time.sleep(0.05)
    first_packet_s = time.time() - started
    if args.open_after_idr is not None:
        # Fix the keyframe phase at which OBS opens: OBS keeps the wait for its
        # first keyframe as latency, so a random phase hides other effects.
        time.sleep(2)
        seen = len(stats['idr'])
        while len(stats['idr']) == seen:
            time.sleep(0.002)
        time.sleep(args.open_after_idr)
    if args.obs_setup:
        subprocess.run(args.obs_setup, shell=True, check=True, stdout=sys.stderr)
    time.sleep(args.warmup)
    obs_thread = None
    if args.obs:
        obs_thread = threading.Thread(target=lambda: asyncio.run(
            obs_poll(args.obs, args.obs_source, taps['obs'], stop, stats)), daemon=True)
        obs_thread.start()
    marker_cmd = f'cd {REMOTE} && exec python3 -u marker.py {args.duration}' + (
        ' --no-mirror-tap' if args.no_mirror_tap else '')
    marker = subprocess.run(['ssh', args.frame, marker_cmd], capture_output=True, text=True,
                            timeout=args.duration + 30)
    time.sleep(3)
    stop.set()
    helper.terminate()
    try:
        helper_err = helper.communicate(timeout=15)[1]
    except subprocess.TimeoutExpired:
        helper.kill()
        helper_err = helper.communicate()[1]
    decoder.stdin.close()
    decoder.wait(timeout=10)
    if obs_thread:
        obs_thread.join(timeout=5)
    clock_after = clock_offset(args.frame)

    offset = (clock_before['offset_s'] + clock_after['offset_s']) / 2
    events = [json.loads(line) for line in marker.stdout.splitlines() if line.startswith('{')]
    for e in events:
        e['t'] -= offset  # host clock
    flips = [e for e in events if e['kind'] == 'flip']
    # When the last byte of each decoded marker change reached this PC.
    arrived = []
    for e in taps['decoder'].events:
        t = stats['arrivals'].get(decoder.pts.get(e.get('frame')))
        if t is not None:
            arrived.append({**e, 't': t})
    mirror = [e for e in events if e['kind'] == 'mirror']
    result = {
        'label': args.label, 'when': time.strftime('%Y-%m-%dT%H:%M:%S%z'), 'helper_args': args.helper_arg,
        'decoder_threads': args.decoder_threads, 'first_packet_s': round(first_packet_s, 3),
        'clock': {'before': clock_before, 'after': clock_after,
                  'drift_ms': (clock_after['offset_s'] - clock_before['offset_s']) * 1000},
        'flips': len(flips), 'busy': sum(e['kind'] == 'busy' for e in events),
        'open_after_idr': args.open_after_idr,
        'idr_interval_s': round(statistics.median(b - a for a, b in zip(stats['idr'], stats['idr'][1:])), 3) if len(stats['idr']) > 2 else None,
        'stats': {**{k: v for k, v in stats.items() if k not in ('obs_poll_ms', 'arrivals', 'idr')},
                  'obs_poll_median_ms': round(statistics.median(stats['obs_poll_ms']), 1) if stats['obs_poll_ms'] else None},
        'latency': {
            'flip_to_mirror': summary(match(flips, mirror)),
            'flip_to_arrived': summary(match(flips, arrived)),
            'flip_to_decoded': summary(match(flips, taps['decoder'].events)),
            'flip_to_obs': summary(match(flips, taps['obs'].events)) if args.obs else None,
        },
        'per_flip_ms': {name: match(flips, ev) for name, ev in
                        (('mirror', mirror), ('decoded', taps['decoder'].events), ('obs', taps['obs'].events))},
        'events': {'arrived': arrived, 'flips': flips, 'mirror': mirror, 'decoded': taps['decoder'].events, 'obs': taps['obs'].events},
        'marker_stderr': marker.stderr[-1000:], 'helper_stderr': helper_err[-1000:],
    }
    os.makedirs(args.out, exist_ok=True)
    path = os.path.join(args.out, f"{time.strftime('%H%M%S')}-{args.label}.json")
    with open(path, 'w') as fh:
        json.dump(result, fh, indent=1)
    print(json.dumps({'path': path, 'latency': result['latency'], 'flips': result['flips'],
                      'busy': result['busy'], 'clock': result['clock']}, indent=1))


if __name__ == '__main__':
    main()
