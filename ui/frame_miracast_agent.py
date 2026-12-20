#!/usr/bin/env python3
"""Experimental Miracast receiver companion (Linux). Speaks the same loopback
HTTP/WebSocket protocol as frame-mac-view and frame_pc_agent.py, so
frame_macview.MacView's tunnel and panel launcher show the cast in the Frame's
existing viewer (ui/mac-view.html).

The Wi-Fi Direct link is made outside this process (wpa_supplicant P2P; see
docs/miracast-receiver.md). This process only connects *out* to the sender's
RTSP port, receives RTP on one UDP port from that sender's address, and
sends UIBC input back. Nothing listens beyond 127.0.0.1.

Environment: FRAME_MAC_VIEW_TOKEN (from Frame Control) and optionally
FRAME_MIRACAST_SOURCE=IP:PORT, a private, link-local or loopback IPv4 address.
POST /source (master token) changes it, which is how an approved Wi-Fi
Direct sender from frame_miracast_p2p.py is handed over.
"""
import argparse
import base64
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import os
from pathlib import Path
import queue
import socket
import struct
import sys
import threading
import time
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
from frame_pc_agent import Grants, WebSocket, MALFORMED  # noqa: E402
import frame_wfd as wfd  # noqa: E402

SRC = 'display:miracast'
NEGOTIATE_SECONDS = 20
RETRY_SECONDS = 2
IDR_INTERVAL = 0.5
RTP_IDLE_SECONDS = 15


def now_us():
    return time.monotonic_ns() // 1000


def parse_source(text):
    """IP:PORT on a local network only, never a hostname or a public address."""
    host, sep, port = (text or '').rpartition(':')
    if not sep or not port.isdigit() or not 0 < int(port) < 65536:
        raise ValueError('The Miracast sender must be given as IP:PORT, for example 192.168.49.1:7236')
    try:
        ip = ipaddress.IPv4Address(host)
    except ValueError:
        raise ValueError('The Miracast sender must be an IPv4 address, not a name')
    if not (ip.is_private or ip.is_loopback or ip.is_link_local):
        raise ValueError('The Miracast sender must be on a local network')
    return str(ip), int(port)


class Link:
    """One RTSP session at a time with the sender, reconnecting after it ends."""
    def __init__(self, agent, source):
        self.agent, self.source = agent, source
        self.stop_event = threading.Event()
        self.send_lock = threading.Lock()
        self.tcp = self.session = self.uibc = None
        self.uibc_port = 0
        self.peer = None
        self.last_idr = 0.0

    def run(self):
        while not self.stop_event.is_set():
            source = self.source
            if not source:
                self.agent.set_state('waiting', 'Waiting for an approved sender')
                self.stop_event.wait(0.5)
                continue
            try:
                self._session(source)
            except (OSError, wfd.ProtocolError) as e:
                if self.source == source:
                    self.agent.set_state('waiting', 'Waiting for the sender at %s:%d (%s)' % (*source, e))
            self._close()
            if self.source == source:
                self.stop_event.wait(RETRY_SECONDS)

    def retarget(self, source):
        """Ends any session with the old sender; the run loop picks up the new one."""
        self.source = source  # the session loop sees this within 0.5 s and tears down

    def _send(self, data):
        if data:
            with self.send_lock:
                if self.tcp:
                    self.tcp.sendall(data)

    def _session(self, source):
        tcp = socket.create_connection(source, timeout=5)
        udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            # The sender emits a keyframe as a burst of RTP datagrams. Give
            # the receiver room to drain that burst while the viewer draws.
            udp.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 2 * 1024 * 1024)
            udp.bind((tcp.getsockname()[0], 0))
            udp.settimeout(0.5)
            session = wfd.SinkSession(udp.getsockname()[1])
            with self.send_lock:
                self.tcp, self.session = tcp, session
            self.agent.set_state('negotiating', 'Connected to the sender; negotiating')
            parser = wfd.Parser()
            deadline = time.monotonic() + NEGOTIATE_SECONDS
            receiver = None
            self.peer = source[0]
            tcp.settimeout(0.5)
            last_rtsp = time.monotonic()
            while not self.stop_event.is_set() and self.source == source:
                if session.state != 'playing' and time.monotonic() > deadline:
                    raise wfd.ProtocolError('the sender did not finish negotiating')
                if receiver and time.monotonic() - last_rtsp > session.negotiated.timeout + 10:
                    raise wfd.ProtocolError('the sender stopped answering')
                try:
                    data = tcp.recv(65536)
                except socket.timeout:
                    continue
                if not data:
                    raise wfd.ProtocolError('the sender closed the connection')
                last_rtsp = time.monotonic()
                for msg in parser.feed(data):
                    for out in session.receive(msg):
                        self._send(out)
                    for event in session.events:
                        if event[0] == 'playing' and receiver is None:
                            self.agent.playing(event[1])
                            receiver = threading.Thread(target=self._receive, args=(udp, session), daemon=True)
                            receiver.start()
                        elif event[0] == 'uibc':
                            self._uibc(event[1])
                        elif event[0] == 'lpcm':
                            self.agent.notify_viewers(dict(t='lpcm', enabled=event[1]))
                        elif event[0] == 'closed':
                            self.agent.set_state('waiting', 'Session ended: ' + event[1])
                            return
                    session.events.clear()
        finally:
            if (self.stop_event.is_set() or self.source != source) and session_is_playing(self.session):
                try:
                    self._send(self.session.teardown())
                except OSError:
                    pass
            udp.close()

    def _uibc(self, port):
        # M15 can turn sending off and back on over the same TCP connection.
        # Revoke local control before switching capabilities or destinations.
        self.agent.revoke_control()
        if self.uibc and self.session.negotiated.uibc_port != self.uibc_port:
            self.uibc.close()
            self.uibc = None
        if port and not self.uibc:
            try:
                self.uibc = socket.create_connection((self.peer, port), timeout=1)
                self.uibc.settimeout(.2)
                self.uibc_port = port
            except OSError as e:
                self.agent.note('Input back to the sender is unavailable: %s' % e)
        self.agent.set_input(self.session.negotiated.devices if self.uibc and port else frozenset())

    def _receive(self, udp, session):
        demux = wfd.Demuxer()
        self.agent.demux = demux
        last = time.monotonic()
        waiting = False
        while not self.stop_event.is_set() and self.session is session:
            try:
                if bool(demux.pending) != waiting:
                    waiting = bool(demux.pending)
                    udp.settimeout(demux.REORDER_SECONDS if waiting else .5)
                data, addr = udp.recvfrom(65536)
                if addr[0] != self.peer:
                    self.agent.count('foreign')
                    continue
                last = time.monotonic()
                units = demux.push(data, last)
            except socket.timeout:
                if time.monotonic() - last > RTP_IDLE_SECONDS:
                    self.agent.note('No video from the sender for %d s' % RTP_IDLE_SECONDS)
                    last = time.monotonic()
                units = demux.drain()
            except OSError:
                return
            for au in units:
                if isinstance(au, wfd.AudioBlock):
                    if session.negotiated.lpcm:
                        self.agent.deliver_audio(au)
                else:
                    self.agent.deliver(au)
            if demux.lost:
                self.request_idr()

    def request_idr(self):
        session = self.session
        if session and time.monotonic() - self.last_idr >= IDR_INTERVAL:
            self.last_idr = time.monotonic()
            try:
                self._send(session.request_idr())
            except OSError:
                pass

    def _close(self):
        self.agent.revoke_control()
        with self.send_lock:
            tcp, self.tcp, self.session = self.tcp, None, None
        for s in (tcp, self.uibc):
            if s:
                try:
                    s.close()
                except OSError:
                    pass
        self.uibc = None
        self.agent.ended()

    def stop(self):
        self.stop_event.set()


def session_is_playing(session):
    return session is not None and session.state == 'playing'


class Viewer:
    def __init__(self, agent, ws, key):
        self.agent, self.ws, self.key = agent, ws, key
        self.queue = queue.Queue(maxsize=14)
        self.audio = False
        self.need_key = True
        self.closed = threading.Event()
        self.writer = threading.Thread(target=self._write, daemon=True)

    def offer(self, frame, key):
        if self.need_key and not key:
            return False
        try:
            self.queue.put_nowait(frame)
            self.need_key = False
            return True
        except queue.Full:
            self.need_key = True
            return False

    def offer_audio(self, frame):
        # Reserve the original eight video slots even during audio bursts.
        if self.queue.qsize() >= 6:
            return False
        self.queue.put_nowait(frame)
        return True

    def _write(self):
        while not self.closed.is_set():
            try:
                frame = self.queue.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                self.ws.send(frame, 2)
            except OSError:
                break
        self.close()

    def close(self, reason=None):
        if reason and not self.closed.is_set():
            try:
                self.ws.send(dict(t='close', reason=reason))
            except OSError:
                pass
        self.closed.set()
        self.ws.close()


class Agent:
    def __init__(self, token, page, source):
        self.page = page
        self.lock = threading.RLock()
        self.grants = Grants(token)
        self.viewers = {}
        self.next_id = 1
        self.state, self.message = 'waiting', 'Waiting for the sender'
        self.negotiated = None
        self.input_lock = threading.RLock()
        self.devices = frozenset()
        self.generation = 0
        self.controller = self.mapper = None
        self.demux = wfd.Demuxer()
        self.seq = 0
        self.counts = dict(frames=0, keyframes=0, dropped=0, foreign=0, decoded=0,
                           audio_blocks=0, audio_dropped=0, viewer_dropped=0)
        self.link = Link(self, source)

    def set_state(self, state, message):
        with self.lock:
            self.state, self.message = state, message

    def note(self, message):
        with self.lock:
            self.message = message

    def count(self, name, n=1):
        with self.lock:
            self.counts[name] += n

    def playing(self, negotiated):
        with self.lock:
            self.state = 'playing'
            self.message = 'Receiving %dx%d at %d fps' % (negotiated.width, negotiated.height, negotiated.fps)
            self.negotiated = negotiated

    def input_info(self):
        with self.input_lock:
            return dict(input=bool(self.devices), devices=sorted(self.devices), generation=self.generation)

    def set_input(self, devices):
        with self.input_lock:
            self.devices = devices
            self.generation += 1
            info = self.input_info()
        self.notify_viewers(dict(t='uibc', **info))

    def notify_viewers(self, message):
        with self.lock:
            viewers = list(self.viewers.values())
        for v in viewers:
            if message['t'] == 'lpcm':
                v.audio = False
            try:
                v.ws.send(message)
            except OSError:
                v.close()

    def ended(self):
        with self.lock:
            was = self.negotiated is not None
            self.negotiated = None
            if self.state == 'playing':
                self.state = 'waiting'
            viewers = list(self.viewers.values())
            self.grants.revoke(SRC)
        if was:
            for v in viewers:
                v.close('the sender stopped casting')

    def source(self, src):
        with self.lock:
            if src != SRC or not self.negotiated:
                raise ValueError('Nothing is casting to the receiver yet')
            n = self.negotiated
            return dict(src=SRC, title='Miracast sender', app='Miracast', w=n.width, h=n.height)

    def displays(self):
        with self.lock:
            return [self.source(SRC)] if self.negotiated else []

    def deliver(self, au):
        with self.lock:
            self.seq = (self.seq + 1) & 0xffffffff
            frame = struct.pack('!BQII', 1 if au.key else 0, now_us(), self.seq, 0) + au.data
            self.counts['frames'] += 1
            self.counts['keyframes'] += au.key
            viewers = list(self.viewers.values())
        missed = [v for v in viewers if not v.offer(frame, au.key)]
        if missed:
            self.count('dropped', len(missed))
            if any(v.need_key for v in missed):
                self.link.request_idr()

    def deliver_audio(self, block):
        with self.lock:
            self.counts['audio_blocks'] += 1
            viewers = [v for v in self.viewers.values() if v.audio]
        if viewers:
            # Miracast-only flag 2, MPEG 90 kHz PTS, then one 10 ms block.
            frame = struct.pack('!BQ', 2, block.pts) + block.data
            for v in viewers:
                if not v.offer_audio(frame):
                    self.count('audio_dropped')

    def release(self, viewer):
        with self.input_lock:
            if self.controller is viewer and self.mapper:
                packets = self.mapper.release()
                self.controller = self.mapper = None
                if packets and self.link.uibc:
                    try:
                        self.link.uibc.sendall(b''.join(packets))
                    except OSError:
                        pass

    def revoke_control(self):
        with self.input_lock:
            self.release(self.controller)
            self.devices = frozenset()

    def control(self, viewer, message):
        with self.input_lock:
            n = self.negotiated
            if message.get('enabled') is not True:
                self.release(viewer)
            elif (n and self.devices and not self.controller and not viewer.closed.is_set()
                  and message.get('generation') == self.generation):
                self.controller = viewer
                self.mapper = wfd.InputMapper(n.width, n.height, self.devices)
            return dict(t='control', enabled=self.controller is viewer, generation=self.generation)

    def handle_input(self, viewer, m):
        with self.input_lock:
            if viewer is not self.controller or viewer.closed.is_set():
                return
            packets = self.mapper.handle(m)
            if not packets:
                return
            try:
                self.link.uibc.sendall(b''.join(packets))
                return
            except OSError:
                self.controller = self.mapper = None
                self.devices = frozenset()
        self.set_input(frozenset())

    def status(self):
        with self.lock:
            n, d = self.negotiated, self.demux
            return dict(version=1, host='miracast', screen=True, accessibility=True, selecting=False,
                        selectionError='', finished=[],
                        streams=[dict(id=i, src=SRC, title='Miracast sender') for i in self.viewers],
                        miracast=dict(state=self.state, message=self.message, input=bool(self.devices),
                                      control=self.controller is not None, lpcm=bool(n and n.lpcm),
                                      gaps=d.gaps, missing=d.missing, reordered=d.reordered, late=d.late,
                                      video_gaps=d.video_gaps, audio_gaps=d.audio_gaps, discarded=d.discarded,
                                      mode='%dx%d@%d' % (n.width, n.height, n.fps) if n else '', **self.counts))

    def stop(self, src=None):
        with self.lock:
            self.grants.revoke(src)
            viewers = list(self.viewers.values())
        for v in viewers:
            v.close('stopped')
        return {'closed': len(viewers)}


class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, *args):
        pass  # URLs contain credentials

    def reply(self, data, status=200, content='application/json'):
        if not isinstance(data, bytes):
            data = json.dumps(data).encode()
        self.send_response(status)
        self.send_header('Content-Type', content)
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Connection', 'close')
        self.end_headers()
        self.wfile.write(data)
        self.close_connection = True

    def do_GET(self):
        self.dispatch('GET')

    def do_POST(self):
        self.dispatch('POST')

    def dispatch(self, method):
        agent = self.server.agent
        url = urlsplit(self.path)
        q = {k: v[-1] for k, v in parse_qs(url.query).items()}
        try:
            if method == 'GET' and url.path == '/ping':
                return self.reply(b'frame-mac-view', content='text/plain')
            if method == 'GET' and url.path == '/view':
                return self.reply(agent.page.read_bytes(), content='text/html; charset=utf-8')
            if method == 'GET' and url.path == '/stream':
                return self.stream(q)
            if not agent.grants.master(q.get('k', self.headers.get('X-Token'))):
                return self.reply({'error': 'forbidden'}, 403)
            if method == 'GET' and url.path == '/status':
                return self.reply(agent.status())
            if method == 'GET' and url.path in ('/windows', '/displays'):
                return self.reply(dict(windows=[], displays=agent.displays(), screen=True))
            if method == 'POST' and url.path == '/ticket':
                agent.source(q.get('src'))
                with agent.lock:
                    return self.reply({'ticket': agent.grants.ticket(q['src'])})
            if method == 'POST' and url.path == '/source':
                source = parse_source(q['addr']) if q.get('addr') else None
                agent.link.retarget(source)
                return self.reply({'source': '%s:%d' % source if source else None})
            if method == 'POST' and url.path == '/close':
                return self.reply(agent.stop(q.get('src')))
            return self.reply({'error': 'not found'}, 404)
        except ValueError as e:
            self.reply({'error': str(e)}, 400)
        except (OSError, ConnectionError):
            self.close_connection = True

    def stream(self, q):
        agent = self.server.agent
        with agent.lock:
            key = agent.grants.redeem(q.get('src'), q)
            if not key:
                return self.reply({'error': 'forbidden'}, 403)
            try:
                agent.source(q.get('src'))
            except ValueError as e:
                return self.reply({'error': str(e)}, 400)
            if q.get('codec', 'h264') != 'h264':
                return self.reply({'error': 'Miracast sends H.264 only'}, 400)
            if self.headers.get('Upgrade', '').lower() != 'websocket' or self.headers.get('Sec-WebSocket-Version') != '13':
                return self.reply({'error': 'expected WebSocket'}, 400)
            wskey = self.headers.get('Sec-WebSocket-Key', '')
            try:
                if len(base64.b64decode(wskey, validate=True)) != 16:
                    raise ValueError
            except ValueError:
                return self.reply({'error': 'Bad WebSocket key'}, 400)
            if len(agent.viewers) >= 4:
                return self.reply({'error': 'At most four viewers may watch the cast'}, 400)
            accept = base64.b64encode(hashlib.sha1((wskey + '258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode()).digest()).decode()
            self.send_response(101)
            self.send_header('Upgrade', 'websocket')
            self.send_header('Connection', 'Upgrade')
            self.send_header('Sec-WebSocket-Accept', accept)
            self.end_headers()
            viewer = Viewer(agent, WebSocket(self), key)
            ident = agent.next_id
            agent.next_id += 1
            agent.viewers[ident] = viewer
            n = agent.negotiated
        self.close_connection = True
        try:
            viewer.ws.send(dict(t='hello', r=key))
            viewer.ws.send(dict(t='info', src=SRC, title='Miracast sender', app='Miracast', codec='h264',
                                **agent.input_info(), aspect=n.width / n.height, warm=0, lpcm=n.lpcm,
                                inputMessage='View only. The sender did not enable compatible input.'))
            viewer.writer.start()
            agent.link.request_idr()
            while not viewer.closed.is_set():
                m = viewer.ws.receive()
                if not isinstance(m, dict):
                    continue
                t = m.get('t')
                if t == 'ping':
                    viewer.ws.send(dict(t='pong', c=m.get('c', 0), a=now_us()))
                elif t == 'ack':
                    with agent.lock:
                        agent.grants.ack(key)
                elif t == 'key-frame':
                    viewer.need_key = True
                    agent.link.request_idr()
                elif t == 'fd':
                    reports = m.get('f')
                    if isinstance(reports, list):
                        agent.count('decoded', len(reports))
                    if type(m.get('drop')) is int and 0 < m['drop'] <= 1000:
                        agent.count('viewer_dropped', m['drop'])
                elif t == 'audio':
                    viewer.audio = m.get('enabled') is True and n.lpcm
                elif t == 'control':
                    viewer.ws.send(agent.control(viewer, m))
                elif t in ('m', 'wheel', 'k', 'release'):
                    try:
                        agent.handle_input(viewer, m)
                    except MALFORMED:
                        pass
        except (OSError, ConnectionError, ValueError):
            pass
        finally:
            agent.release(viewer)
            viewer.close()
            with agent.lock:
                agent.viewers.pop(ident, None)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('command', choices=['serve'])
    parser.add_argument('--port', type=int, default=0)
    parser.add_argument('--page', type=Path, required=True)
    parser.add_argument('--exit-on-eof', action='store_true')
    args = parser.parse_args()
    token = os.environ.get('FRAME_MAC_VIEW_TOKEN')
    if not token:
        raise SystemExit('Frame Control must provide a private token')
    try:
        given = os.environ.get('FRAME_MIRACAST_SOURCE')
        source = parse_source(given) if given else None
    except ValueError as e:
        raise SystemExit(str(e))
    server = ThreadingHTTPServer(('127.0.0.1', args.port), Handler)
    server.daemon_threads = True
    agent = server.agent = Agent(token, args.page, source)
    threading.Thread(target=agent.link.run, daemon=True).start()
    if args.exit_on_eof:
        def eof():
            sys.stdin.buffer.read()
            agent.link.stop()
            agent.stop()
            server.shutdown()
        threading.Thread(target=eof, daemon=True).start()
    print('listening on 127.0.0.1:%d' % server.server_port, flush=True)
    try:
        server.serve_forever()
    finally:
        agent.link.stop()
        agent.stop()
        server.server_close()


if __name__ == '__main__':
    main()
