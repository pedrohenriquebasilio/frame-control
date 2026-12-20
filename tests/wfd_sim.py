#!/usr/bin/env python3
"""A deterministic simulated Miracast source for tests and demos: the source
side of RTSP M1-M16 (Miracast Specification v2.3, 6.4), MPEG-TS over RTP, a
UIBC listener that records what the sink sends, and fault switches.

    python3 tests/wfd_sim.py --port 7236 [--ffmpeg]   # serve until Ctrl-C

With --ffmpeg, video is a real H.264 stream sent by ffmpeg's own rtp_mpegts
muxer (an independent implementation); without it, synthetic access units
from this file's muxer. With --av-clip, repeat a 1080p30 Annex B clip with
AUDs and a stereo test tone. --impair drops and reorders real RTP packets.
"""
import argparse
import math
import re
import socket
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'ui'))
import frame_wfd as wfd  # noqa: E402

VIDEO_PID, AUDIO_PID, PMT_PID = 0x1011, 0x1100, 0x0100

# Distinct tones on the two channels, exactly 10 ms in network byte order.
TONE = b''.join(struct.pack('!hh', *(round(4096 * math.sin(2 * math.pi * f * i / 48000))
                                    for f in (500, 800))) for i in range(480))


def crc32_mpeg(data):
    crc = 0xffffffff
    for b in data:
        crc ^= b << 24
        for _ in range(8):
            crc = (crc << 1) ^ 0x04c11db7 if crc & 0x80000000 else crc << 1
            crc &= 0xffffffff
    return crc


class Muxer:
    """Minimal MPEG-TS: PAT, PMT (H.264 + LPCM), one PES per access unit."""
    def __init__(self):
        self.cc = {}

    def _packets(self, pid, payload, pusi):
        out = []
        first = True
        while payload or first:
            chunk = payload[:184]
            payload = payload[184:]
            cc = self.cc.get(pid, -1) + 1 & 0x0f
            self.cc[pid] = cc
            head = bytes([0x47, (0x40 if pusi and first else 0) | pid >> 8, pid & 0xff])
            if len(chunk) < 184:
                stuff = 184 - len(chunk)
                if stuff == 1:
                    adapt = bytes([0])
                else:
                    adapt = bytes([stuff - 1, 0]) + b'\xff' * (stuff - 2)
                out.append(head + bytes([0x30 | cc]) + adapt + chunk)
            else:
                out.append(head + bytes([0x10 | cc]) + chunk)
            first = False
        return out

    def _section(self, table_id, ext, body):
        sec = bytes([table_id]) + (0xb000 | (len(body) + 9)).to_bytes(2, 'big') + ext.to_bytes(2, 'big') + b'\xc1\x00\x00' + body
        return b'\x00' + sec + crc32_mpeg(sec).to_bytes(4, 'big')

    def tables(self):
        pat = self._section(0, 1, (1).to_bytes(2, 'big') + (0xe000 | PMT_PID).to_bytes(2, 'big'))
        streams = bytes([0x1b]) + (0xe000 | VIDEO_PID).to_bytes(2, 'big') + b'\xf0\x00'
        streams += bytes([0x83]) + (0xe000 | AUDIO_PID).to_bytes(2, 'big') + b'\xf0\x04\x83\x02\x46\x2f'
        pmt = self._section(2, 1, (0xe000 | VIDEO_PID).to_bytes(2, 'big') + b'\xf0\x00' + streams)
        return self._packets(0, pat, True) + self._packets(PMT_PID, pmt, True)

    def pes(self, au, pts, pid=VIDEO_PID):
        p = pts & 0x1ffffffff
        stamp = bytes([0x21 | (p >> 29 & 0x0e), p >> 22 & 0xff, (p >> 14 & 0xfe) | 1, p >> 7 & 0xff, (p << 1 & 0xfe) | 1])
        header = b'\x00\x00\x01\xe0\x00\x00\x80\x80\x05' + stamp
        if pid == AUDIO_PID:
            header = b'\x00\x00\x01\xbd' + struct.pack('!H', 10 + len(au)) + b'\x81\x80\x07' + stamp + b'\xff\xff'
        return self._packets(pid, header + au, True)

    def lpcm(self, pts):
        return self.pes(b'\xa0\x06\x00\x11' + TONE, pts, AUDIO_PID)


class Rtp:
    def __init__(self, sock, addr):
        self.sock, self.addr, self.seq = sock, addr, 1000
        self.skip = set()  # sequence numbers to drop, to simulate loss

    def send(self, packets, ts, swap=False, drop=False):
        datagrams = []
        for i in range(0, len(packets), 7):
            self.seq = (self.seq + 1) & 0xffff
            if self.seq in self.skip or (drop and i == 7):
                continue
            head = bytes([0x80, 33]) + self.seq.to_bytes(2, 'big') + (ts & 0xffffffff).to_bytes(4, 'big') + b'\x12\x34\x56\x78'
            datagrams.append(head + b''.join(packets[i:i + 7]))
        if swap and len(datagrams) >= 3:
            datagrams[1], datagrams[2] = datagrams[2], datagrams[1]
        for data in datagrams:
            self.sock.sendto(data, self.addr)


def av_stream(rtp, frames, impair=False):
    """Pace video at 30 Hz and audio at 100 Hz on the same 90 kHz clock."""
    mux = Muxer()
    tick = 0
    while True:
        pts = 90000 + tick * 300
        yield tick / 300
        if tick % 10 == 0:
            i = tick // 10
            video = (mux.tables() if i % 10 == 0 else []) + mux.pes(frames[i % len(frames)], pts)
            rtp.send(video, pts, swap=impair and i % 10 == 4, drop=impair and i % 60 == 25)
        if tick % 3 == 0:
            rtp.send(mux.lpcm(pts), pts, drop=impair and tick % 600 == 360)
        tick += min(10 - tick % 10, 3 - tick % 3)


def read_clip(path):
    frames = re.split(rb'(?=\x00\x00\x00\x01\x09)', Path(path).read_bytes())
    if frames[0] or len(frames) < 3:
        raise ValueError('Expected an Annex B stream with an access unit delimiter before each frame')
    return frames[1:]


def synthetic_aus(n, gop=10):
    """Annex B access units; every gop-th is an IDR with SPS and PPS."""
    sps = b'\x00\x00\x00\x01\x67\x42\xc0\x1f\x8c\x8d\x40'
    pps = b'\x00\x00\x00\x01\x68\xce\x3c\x80'
    out = []
    for i in range(n):
        body = bytes([i & 0xff]) * (50 + i % 400)
        if i % gop == 0:
            out.append((sps + pps + b'\x00\x00\x00\x01\x65' + body, True))
        else:
            out.append((b'\x00\x00\x00\x01\x41' + body, False))
    return out


class SimSource:
    """One sink session. Faults: 'refuse-setup', 'bad-mode', 'no-uibc',
    'close-after-m3', 'gap', 'idr-without-sps'."""
    def __init__(self, host='127.0.0.1', port=0, mode_bit=7, faults=(), ffmpeg=False, uibc=True, av_clip=None):
        self.clip = read_clip(av_clip) if av_clip else None
        self.listener = socket.create_server((host, port))
        self.host, self.port = host, self.listener.getsockname()[1]
        self.mode_bit, self.faults, self.ffmpeg = mode_bit, set(faults), ffmpeg
        self.uibc_listener = socket.create_server((host, 0)) if uibc and 'no-uibc' not in self.faults else None
        self.uibc_packets, self.idr_requests, self.log = [], 0, []
        self.sent_aus = []
        self.m3_reply = {}
        self.done = threading.Event()
        self.playing = threading.Event()
        self.teardown_event = threading.Event()
        self.sink = None
        self.cseq = 0
        self.thread = threading.Thread(target=self._serve, daemon=True)

    def start(self):
        self.thread.start()
        if self.uibc_listener:
            threading.Thread(target=self._uibc, daemon=True).start()
        return self

    def stop(self):
        self.teardown_event.set()
        self.done.wait(5)
        for s in (self.listener, self.uibc_listener):
            if s:
                s.close()

    def _uibc(self):
        try:
            conn, _ = self.uibc_listener.accept()
        except OSError:
            return
        with conn:
            self._record_input(conn)

    def _record_input(self, conn):
        buf = b''
        while True:
            try:
                data = conn.recv(4096)
            except OSError:
                return
            if not data:
                return
            buf += data
            while len(buf) >= 4:
                length = int.from_bytes(buf[2:4], 'big')
                if length < 4:
                    return
                if len(buf) < length:
                    break
                self.uibc_packets.append(buf[:length])
                buf = buf[length:]

    # RTSP helpers
    def _send_request(self, method, uri, headers=(), body=b''):
        self.cseq += 1
        self.sink.sendall(wfd._wire('%s %s RTSP/1.0' % (method, uri), [('CSeq', self.cseq), *headers], body))
        return self.cseq

    def _reply(self, msg, status=200, headers=()):
        self.sink.sendall(wfd._wire('RTSP/1.0 %d OK' % status, [('CSeq', msg.cseq), *headers]))

    def _next(self, parser, timeout=10):
        self.sink.settimeout(timeout)
        while True:
            if self.pending:
                return self.pending.pop(0)
            data = self.sink.recv(65536)
            if not data:
                raise ConnectionError('sink closed')
            self.pending += parser.feed(data)

    def _expect_response(self, parser, cseq):
        while True:
            msg = self._next(parser)
            if not msg.is_request and msg.cseq == cseq:
                return msg
            self._handle_async(msg)

    def _handle_async(self, msg):
        if msg.is_request and msg.method == 'SET_PARAMETER' and b'wfd_idr_request' in msg.body:
            self.idr_requests += 1
            self._reply(msg)
        elif msg.is_request and msg.method == 'TEARDOWN':
            self._reply(msg)
            self.log.append('teardown-from-sink')
            self.teardown_event.set()
        elif msg.is_request:
            self._reply(msg)

    def _serve(self):
        self.pending = []
        try:
            self.sink, peer = self.listener.accept()
            parser = wfd.Parser()
            # M1
            r = self._expect_response(parser, self._send_request('OPTIONS', '*', [('Require', wfd.WFD)]))
            assert r.status == 200 and wfd.WFD in r.headers.get('public', ''), r
            # M2
            m2 = self._next(parser)
            assert m2.method == 'OPTIONS'
            self._reply(m2, headers=[('Public', wfd.WFD + ', SETUP, TEARDOWN, PLAY, PAUSE, GET_PARAMETER, SET_PARAMETER')])
            # M3
            names = 'wfd_video_formats\r\nwfd_audio_codecs\r\nwfd_client_rtp_ports\r\nwfd_uibc_capability\r\nintel_friendly_name\r\n'
            r = self._expect_response(parser, self._send_request('GET_PARAMETER', 'rtsp://localhost/wfd1.0', body=names))
            self.m3_reply = wfd.parameters(r.body)
            if 'close-after-m3' in self.faults:
                self.sink.close()
                return
            rtp_port = int(self.m3_reply['wfd_client_rtp_ports'].split()[1])
            # M4
            cea = 1 << self.mode_bit if 'bad-mode' not in self.faults else 0x3
            m4 = ('wfd_video_formats: 00 00 02 04 %08X 00000000 00000000 00 0000 0000 00 none none\r\n' % cea +
                  'wfd_audio_codecs: LPCM 00000002 00\r\n'
                  'wfd_presentation_URL: rtsp://%s/wfd1.0/streamid=0 none\r\n' % self.host +
                  'wfd_client_rtp_ports: RTP/AVP/UDP;unicast %d 0 mode=play\r\n' % rtp_port)
            if self.uibc_listener:
                m4 += ('wfd_uibc_capability: input_category_list=GENERIC, HIDC;generic_cap_list=Mouse, SingleTouch;'
                       'hidc_cap_list=Keyboard/USB;port=%d\r\nwfd_uibc_setting: enable\r\n' % self.uibc_listener.getsockname()[1])
            if self.ffmpeg or 'video-only' in self.faults:
                m4 = m4.replace('LPCM 00000002 00', 'none')
            r = self._expect_response(parser, self._send_request('SET_PARAMETER', 'rtsp://localhost/wfd1.0', body=m4))
            self.log.append('m4:%d' % r.status)
            if r.status != 200:
                return
            # M5
            r = self._expect_response(parser, self._send_request('SET_PARAMETER', 'rtsp://localhost/wfd1.0',
                                                                 body='wfd_trigger_method: SETUP\r\n'))
            m6 = self._next(parser)
            assert m6.method == 'SETUP', m6
            assert 'client_port=%d' % rtp_port in m6.headers.get('transport', '')
            if 'refuse-setup' in self.faults:
                self._reply(m6, 400)
                self.log.append('refused-setup')
                return
            self._reply(m6, headers=[('Session', 'sim42;timeout=30'),
                                     ('Transport', 'RTP/AVP/UDP;unicast;client_port=%d;server_port=19000' % rtp_port)])
            m7 = self._next(parser)
            assert m7.method == 'PLAY' and m7.headers.get('session') == 'sim42', m7
            self._reply(m7)
            self.playing.set()
            sink_ip = self.sink.getpeername()[0]
            udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            udp.bind((self.host, 0))
            streamer = threading.Thread(target=self._stream, args=(udp, (sink_ip, rtp_port)), daemon=True)
            streamer.start()
            last_keepalive = time.monotonic()
            while not self.teardown_event.is_set():
                try:
                    self.sink.settimeout(0.2)
                    data = self.sink.recv(65536)
                    if not data:
                        self.log.append('sink-closed')
                        break
                    self.pending += parser.feed(data)
                    while self.pending:
                        self._handle_async(self.pending.pop(0))
                except socket.timeout:
                    pass
                if time.monotonic() - last_keepalive > 2:
                    self._send_request('GET_PARAMETER', 'rtsp://localhost/wfd1.0')  # M16
                    last_keepalive = time.monotonic()
            if 'teardown-from-sink' not in self.log:
                # Source-triggered teardown (M5 TEARDOWN), then the sink's M8.
                self._send_request('SET_PARAMETER', 'rtsp://localhost/wfd1.0', body='wfd_trigger_method: TEARDOWN\r\n')
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    try:
                        msg = self._next(parser, timeout=1)
                    except (socket.timeout, ConnectionError):
                        break
                    if msg.is_request and msg.method == 'TEARDOWN':
                        self._reply(msg)
                        self.log.append('teardown-from-trigger')
                        break
            self.stream_stop = True
            udp.close()
        except (OSError, AssertionError, ConnectionError, ValueError, KeyError) as e:
            self.log.append('error:%r' % e)
        finally:
            if self.sink:
                self.sink.close()
            self.done.set()

    stream_stop = False

    def _stream(self, udp, addr):
        if self.ffmpeg:
            return self._stream_ffmpeg(addr)
        rtp, mux = Rtp(udp, addr), Muxer()
        if self.clip:
            start = time.monotonic()
            try:
                for offset in av_stream(rtp, self.clip, 'impair' in self.faults):
                    delay = start + offset - time.monotonic()
                    # A descheduled test sender must not dump a backlog of
                    # old frames in a single burst when it runs again.
                    if delay < -.033:
                        start -= delay
                    if self.stream_stop or self.teardown_event.wait(max(0, delay)):
                        return
            except OSError:
                return
        if 'gap' in self.faults:
            rtp.skip = {1030}
        aus = synthetic_aus(10_000)
        for i, (au, key) in enumerate(aus):
            if self.stream_stop or self.teardown_event.is_set():
                return
            if 'idr-without-sps' in self.faults and key and i:
                au = au[au.index(b'\x00\x00\x00\x01\x65'):]
            pts = 90000 + i * 3000
            packets = (mux.tables() if i % 10 == 0 else []) + mux.pes(au, pts)
            if i % 5 == 0:
                packets += mux.lpcm(pts)
            self.sent_aus.append((au, key))
            try:
                rtp.send(packets, pts)
            except OSError:
                return
            time.sleep(1 / 60)

    def _stream_ffmpeg(self, addr):
        cmd = ['ffmpeg', '-nostdin', '-v', 'error', '-re', '-f', 'lavfi', '-i', 'testsrc2=size=1920x1080:rate=30',
               '-c:v', 'libx264', '-preset', 'ultrafast', '-tune', 'zerolatency', '-profile:v', 'high',
               '-bf', '0', '-g', '30', '-pix_fmt', 'yuv420p', '-f', 'rtp_mpegts', 'rtp://%s:%d' % addr]
        proc = subprocess.Popen(cmd)
        while not (self.stream_stop or self.teardown_event.is_set()):
            time.sleep(0.2)
        proc.terminate()
        proc.wait(5)


def main():
    p = argparse.ArgumentParser()
    p.add_argument('--host', default='127.0.0.1')
    p.add_argument('--port', type=int, default=7236)
    mode = p.add_mutually_exclusive_group()
    mode.add_argument('--ffmpeg', action='store_true')
    mode.add_argument('--av-clip', type=Path, help='repeat a 1080p30 Annex B clip with AUDs plus stereo LPCM')
    p.add_argument('--impair', action='store_true', help='swap and drop packets during --av-clip')
    p.add_argument('--seconds', type=float, default=0)
    args = p.parse_args()
    if args.impair and not args.av_clip:
        p.error('--impair requires --av-clip')
    sim = SimSource(args.host, args.port, ffmpeg=args.ffmpeg, av_clip=args.av_clip,
                    faults=['impair'] if args.impair else []).start()
    print('simulated Miracast source on %s:%d' % (sim.host, sim.port), flush=True)
    try:
        if args.seconds:
            sim.playing.wait(60)
            time.sleep(args.seconds)
            sim.teardown_event.set()
        sim.done.wait()
    except KeyboardInterrupt:
        pass
    sim.stop()
    print('log: %s; UIBC packets: %d; IDR requests: %d' % (sim.log, len(sim.uibc_packets), sim.idr_requests))


if __name__ == '__main__':
    main()
