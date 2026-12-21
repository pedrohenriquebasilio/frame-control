#!/usr/bin/env python3
"""Frame Control's Windows/Linux host. Same ticket, H.264/JPEG, timing and
input protocol as frame-mac-view; serves the same ui/mac-view.html.

Only loopback is bound. Frame Control owns the master token, the Frame gets
one-source tickets and reconnect keys. Native libraries are bundled.
"""
import argparse
import base64
import ctypes as C
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import os
import queue
from pathlib import Path
import secrets
import socket
import struct
import sys
import threading
import time
from urllib.parse import parse_qs, urlsplit

from frame_pc_capture import Native, Controller, Windows, WindowsInput, PortalInput, Encoded, GATE, dimensions, pipeline
from frame_stream_stats import Stats


# Viewer fields are untrusted JSON: float('x'), int(None), m['t'] missing.
MALFORMED = (ValueError, TypeError, KeyError, OverflowError)
WINDOW_CAPTURE_UNAVAILABLE = 'Individual windows are unavailable in this build. Choose a whole screen instead.'


class Grants:
    """Caller holds the agent lock, including replacement and Stop."""
    def __init__(self, token):
        self.token, self.tickets, self.keys = token, {}, {}

    def master(self, key):
        return isinstance(key, str) and secrets.compare_digest(key, self.token)

    def ticket(self, src):
        self.tickets = {k: v for k, v in self.tickets.items() if v[1] > time.monotonic()}
        if len(self.tickets) >= 128:
            raise ValueError('Too many pending viewers')
        ticket = secrets.token_urlsafe(24)
        self.tickets[ticket] = (src, time.monotonic()+60, None)
        return ticket

    def redeem(self, src, q):
        if self.master(q.get('k')):
            key = secrets.token_urlsafe(24)
            self.keys[key] = src
            return key
        ticket = q.get('t')
        entry = self.tickets.get(ticket) if isinstance(ticket, str) else None
        if entry and entry[0] == src and entry[1] > time.monotonic():
            key = entry[2] or secrets.token_urlsafe(24)
            self.tickets[ticket] = (src, entry[1], key)
            self.keys[key] = src
            return key
        key = q.get('r')
        return key if isinstance(key, str) and key and self.keys.get(key) == src else None

    def ack(self, key):
        self.tickets = {k: v for k, v in self.tickets.items() if v[2] != key}

    def revoke(self, src=None):
        self.tickets = {k: v for k, v in self.tickets.items() if src is not None and v[0] != src}
        self.keys = {k: v for k, v in self.keys.items() if src is not None and v != src}


class WebSocket:
    def __init__(self, handler):
        self.sock, self.reader = handler.connection, handler.rfile
        self.lock = threading.Lock()
        self.closed = False
        self.sock.settimeout(5)
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)

    def send(self, data, opcode=1):
        if not isinstance(data, bytes):
            data = json.dumps(data, separators=(',', ':')).encode()
        n = len(data)
        head = bytes([0x80 | opcode, n]) if n < 126 else bytes([0x80 | opcode, 126]) + struct.pack('!H', n) if n <= 65535 else bytes([0x80 | opcode, 127]) + struct.pack('!Q', n)
        with self.lock:
            if self.closed:
                raise ConnectionError('Viewer disconnected')
            self.sock.sendall(head + data)

    def exact(self, n):
        data = self.reader.read(n)
        if len(data) != n:
            raise ConnectionError('Viewer disconnected')
        return data

    def receive(self):
        a, b = self.exact(2)
        opcode, size = a & 15, b & 127
        if a & 0x70 or not a & 0x80 or not b & 0x80 or opcode not in (1, 8, 9, 10):
            raise ValueError('Unsupported WebSocket frame')
        if size == 126:
            size = struct.unpack('!H', self.exact(2))[0]
        elif size == 127:
            size = struct.unpack('!Q', self.exact(8))[0]
        if size > 65536 or (opcode >= 8 and size > 125):
            raise ValueError('WebSocket message too large')
        mask = self.exact(4)
        data = bytes(v ^ mask[i % 4] for i, v in enumerate(self.exact(size)))
        if opcode == 8:
            raise ConnectionError('Viewer closed')
        if opcode == 9:
            self.send(data, 10)
        if opcode != 1:
            return {}
        message = json.loads(data)
        if not isinstance(message, dict):
            raise ValueError('Expected an input object')
        return message

    def close(self):
        self.closed = True
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass


class Session:
    def __init__(self, agent, ws, key, source, query):
        self.agent, self.native, self.ws, self.key, self.source = agent, agent.native, ws, key, source
        self.src = source['src']
        self.codec = query.get('codec', 'h264')
        if self.codec not in ('h264', 'jpeg'):
            raise ValueError('Unsupported codec')
        self.fps = min(120, max(5, int(query.get('fps', 60))))
        bpp = float(query.get('bpp', .1))
        if not math.isfinite(bpp):
            raise ValueError('Invalid bitrate')
        self.w, self.h = dimensions(source['w'], source['h'], min(3840, max(320, int(query.get('max', 1920)))))
        self.bitrate = max(300000, int(self.w*self.h*self.fps*min(.5, max(.02, bpp))))
        self.controller = Controller(self.native.lib, self.fps, self.bitrate)
        self.stats = Stats(self.native.now)
        self.stop_event, self.key_event = threading.Event(), threading.Event()
        self.lock, self.input_lock = threading.RLock(), threading.RLock()
        self.pending, self.last_submit = {}, 0
        self.reconfiguring = False
        self.test_inputs = queue.Queue(maxsize=128)
        self.input = None if self.src == 'test' else WindowsInput(agent.windows, source) if agent.windows else PortalInput(self.native, source)
        self.writer = None
        self.released = False
        self.input_enabled = self.src == 'test' or self.source.get('devices', 3) == 3

    def gate(self, stage, pts, capture, arrived):
        # Exceptions cannot cross a ctypes callback boundary.
        try:
            with self.lock:
                if self.stop_event.is_set() or self.reconfiguring:
                    return -1
                if stage == 1:
                    if pts in self.pending:
                        self.pending[pts]['e0'] = self.native.now()
                    return 1
                if stage == 0:
                    self.stats.captured += 1
                    self.controller.call('capture', arrived)
                now = self.native.now()
                state = self.controller.state()
                if len(self.pending) >= 3 or now-self.last_submit < 1000000/max(1, state['fps']) or not self.controller.call('gate', now, int(stage == 0)):
                    if stage == 0:
                        self.stats.skipped += 1
                    return 0
                self.pending[pts] = dict(cap=capture, arr=arrived, e0=now, tier=state['tier'], br=state['target'])
                self.last_submit = now
                return 1
        except Exception:
            self.stop_event.set()
            return -1

    STALL = 10000000

    def stalled(self, now, opened, captured_at_open):
        """PipeWire and WGC deliver frames only on screen damage, so an idle
        desktop legitimately produces no output. Fail only on evidence of a
        fault: a frame entered the encoder and never came out, or the capture
        never produced its initial frame after the pipeline opened."""
        with self.lock:
            oldest = min((r['e0'] for r in self.pending.values()), default=None)
            captured = self.stats.captured
        if oldest is not None and now-oldest > self.STALL:
            return 'The encoder stopped producing frames; check the video encoder'
        if captured == captured_at_open and now-opened > self.STALL:
            return 'No frames captured for 10 seconds; check capture permissions'
        return None

    def fresh_pipewire(self):
        if 'portal' not in self.source:
            return
        error = C.create_string_buffer(1024)
        fd = self.native.lib.fc_portal_refresh(self.source['portal'], error, len(error))
        if fd < 0:
            raise RuntimeError(error.value.decode(errors='replace'))
        self.source['fd'] = fd

    def produce(self):
        native, capture = self.native.lib, None
        try:
            encoder = "x264enc" if self.src == "test" and self.native.has("x264enc") else self.agent.encoder
            self.fresh_pipewire()
            description = pipeline(self.source, sys.platform, encoder, self.w, self.h, self.fps, self.bitrate, self.codec)
            self.callback = GATE(self.gate)
            error = C.create_string_buffer(1024)
            capture = native.fc_capture_open(description.encode(), self.callback, error, len(error))
            if not capture:
                raise RuntimeError(error.value.decode(errors='replace'))
            last_update = last_stats = self.native.now()
            last_config = opened = last_update
            captured_at_open = self.stats.captured
            applied = (self.w, self.h, self.bitrate)
            wanted = applied
            while not self.stop_event.is_set():
                while not self.test_inputs.empty():
                    event = self.test_inputs.get_nowait()
                    try:
                        native.fc_capture_test(capture, int(event.get('i', 0)) & 0xffffffff)
                        self.stats.input(event)
                    except MALFORMED:
                        pass  # a bad probe field drops the event, not the stream
                output = Encoded()
                result = native.fc_capture_pull(capture, C.byref(output))
                now = self.native.now()
                if result < 0:
                    raise RuntimeError(native.fc_capture_error(capture).decode(errors='replace'))
                if result:
                    with self.lock:
                        # At most three raw frames are in flight; no B-frames.
                        # x264 offsets PTS, so match the FIFO encode order while
                        # retaining the actual pre-encode capture timestamp.
                        raw_pts = next(iter(self.pending), None)
                        record = self.pending.get(raw_pts)
                        if record is None:
                            raise RuntimeError('Encoder changed frame timestamps; timing cannot be matched')
                        data = C.string_at(output.data, output.size)
                        f = self.stats.add(**record, e1=now, snd=now, b=len(data), k=output.key,
                                           w=output.width or self.w, h=output.height or self.h)
                        self.controller.call('sent', f['s'], len(data)+17, now)
                    self.ws.send(struct.pack('!BQII', output.key, max(0, f['cap']), f['s'], f['echo'])+data, 2)
                    with self.lock:
                        f['wire'] = self.native.now()
                        self.pending.pop(raw_pts, None)
                stall = self.stalled(now, opened, captured_at_open)
                if stall:
                    raise RuntimeError(stall)
                if self.key_event.is_set():
                    self.key_event.clear()
                    if self.codec == 'h264':
                        native.fc_capture_key(capture)
                if now-last_update >= 100000:
                    target = self.controller.update(now)
                    state = self.controller.state()
                    w, h = dimensions(self.w, self.h, max(320, int(max(self.w, self.h)*state['scale'])))
                    if target and self.codec == 'h264' and encoder == 'x264enc':
                        native.fc_capture_bitrate(capture, target)
                        self.bitrate = target
                    # Hardware properties are not uniformly mutable in PLAYING.
                    # Drain then reopen the pipeline at a keyframe when its
                    # budget changes materially. The portal fd/session stays
                    # alive, so this does not bypass or repeat user consent.
                    desired_bitrate = target or applied[2]
                    bitrate_change = self.codec == 'h264' and encoder != 'x264enc' and abs(desired_bitrate-applied[2]) > applied[2]*.2
                    if not self.reconfiguring and now-last_config >= 1000000 and ((w, h) != applied[:2] or bitrate_change):
                        wanted = (w, h, desired_bitrate)
                        with self.lock:
                            self.reconfiguring = True
                    last_update = now
                if self.reconfiguring:
                    with self.lock:
                        drained = not self.pending
                    if drained:
                        native.fc_capture_close(capture)
                        capture = None
                        self.fresh_pipewire()
                        description = pipeline(self.source, sys.platform, encoder, wanted[0], wanted[1], self.fps, wanted[2], self.codec)
                        capture = native.fc_capture_open(description.encode(), self.callback, error, len(error))
                        if not capture:
                            raise RuntimeError(error.value.decode(errors='replace'))
                        applied, self.bitrate, last_config = wanted, wanted[2], now
                        opened, captured_at_open = now, self.stats.captured
                        with self.lock:
                            self.reconfiguring = False
                if now-last_stats >= 1000000:
                    self.ws.send(dict(self.stats.summary(), t='stats', bitrate=self.bitrate,
                                      size='%dx%d' % (self.w, self.h), tier=self.controller.state()['tier']))
                    last_stats = now
        except Exception as e:
            try:
                self.ws.send({'t': 'error', 'message': str(e)})
            except OSError:
                pass
        finally:
            self.stop_event.set()
            if capture:
                native.fc_capture_close(capture)
            self.ws.close()

    def keyboard_focus(self):
        """Only compare foreground geometry/identity. Never activate a window."""
        if not isinstance(self.input, WindowsInput):
            return 'unknown'
        host = self.input.host
        hwnd = host.user.GetForegroundWindow()
        if not hwnd:
            return 'unknown'
        if self.src.startswith('window:'):
            return 'window' if self.src == f'window:{hwnd}' else 'elsewhere'
        try:
            x, y, w, h = host.rect(hwnd)
        except RuntimeError:
            return 'unknown'
        left, top, width, height = (self.source[k] for k in ('x', 'y', 'w', 'h'))
        return ('display' if left <= x + w / 2 < left + width and top <= y + h / 2 < top + height
                else 'elsewhere')

    def start(self):
        if self.stop_event.is_set():
            self.controller.close()
            return
        self.ws.send(dict(t='hello', r=self.key))
        self.ws.send(dict(t='info', src=self.src, title=self.source.get('title', self.source.get('name', 'Test pattern')),
                          app='PC', codec=self.codec, input=self.input_enabled,
                          keyboardCheck=isinstance(self.input, WindowsInput),
                          inputMessage='Allow pointer and keyboard control in the host sharing dialog.',
                          aspect=self.w/self.h, warm=0))
        with self.lock:
            if self.stop_event.is_set():
                self.controller.close()
                return
            writer = threading.Thread(target=self.produce, daemon=True)
            writer.start()
            self.writer = writer
        try:
            while not self.stop_event.is_set():
                m = self.ws.receive()
                t = m.get('t')
                if t == 'ping':
                    self.ws.send(dict(t='pong', c=m.get('c', 0), a=self.native.now()))
                elif t == 'ack':
                    with self.agent.lock:
                        self.agent.grants.ack(self.key)
                elif t == 'keyboard-check' and type(m.get('id')) is int:
                    self.ws.send(dict(t='keyboard-check', id=m['id'], enabled=self.input_enabled,
                                      focus=self.keyboard_focus()))
                elif t == 'key-frame':
                    self.key_event.set()
                elif t in ('rx', 'fd', 'clock'):
                    try:
                        self.stats.report(m)
                    except MALFORMED:
                        pass
                    if t == 'rx' and type(m.get('s')) is int:
                        self.controller.call('ack', m['s'] & 0xffffffff, self.native.now())
                elif t in ('m', 'wheel', 'k', 'text', 'release'):
                    with self.input_lock:
                        if self.stop_event.is_set():
                            break
                        if self.input:
                            if not self.input_enabled and t != 'release':
                                continue
                            try:
                                self.input.handle(m)
                                self.stats.input(m)
                            except MALFORMED:
                                pass  # drop a malformed viewer event; keep the session
                            except RuntimeError as e:
                                self.input_enabled = False
                                try:
                                    self.input.release()
                                except RuntimeError:
                                    pass
                                self.ws.send(dict(t='error', message=str(e)))
                        elif m.get('i'):
                            try:
                                self.test_inputs.put_nowait(m)
                            except queue.Full:
                                pass
        finally:
            self.end()
            self.writer.join(6)
            if not self.writer.is_alive():
                self.controller.close()

    def end(self):
        with self.lock:
            self.stop_event.set()
        self.ws.close()
        with self.input_lock:
            if self.input and not self.released:
                self.released = True
                try:
                    self.input.release()
                except (RuntimeError, OSError):
                    pass


class Agent:
    def __init__(self, native, token, page):
        self.native, self.page = native, page
        self.lock = threading.RLock()
        self.grants = Grants(token)
        self.sessions, self.sources = {}, {}
        self.next_id, self.selecting, self.selection_error = 1, False, ''
        self.windows = Windows() if sys.platform == 'win32' else None
        self.wgc = bool(self.windows) and all(native.has_property('d3d11screencapturesrc', p)
                                            for p in ('capture-api', 'window-handle', 'show-border'))
        self.window_capture_reason = WINDOW_CAPTURE_UNAVAILABLE if self.windows and not self.wgc else ''
        self.encoder = 'mfh264enc' if self.windows else 'vah264enc' if native.has('vah264enc') else 'x264enc'
        self.shutting_down = False
        self.selection_generation = 0

    def lists(self):
        if self.windows:
            windows, displays = self.windows.sources()
            if not self.wgc:
                windows = []
            for source in windows + displays:
                source['capture_api'] = 'wgc' if self.wgc else 'dxgi'
            self.sources = {s['src']: s for s in windows + displays}
            return windows, displays
        return [{k: v for k, v in s.items() if k not in ('portal', 'fd', 'node')} for s in self.sources.values()], []

    def source(self, src):
        if not isinstance(src, str) or not src:
            raise ValueError('Choose a window or screen on this computer first')
        if src == 'test':
            return dict(src='test', title='Test pattern', w=1280, h=720)
        if self.window_capture_reason and src.startswith('window:'):
            raise ValueError(self.window_capture_reason)
        self.lists()
        if src not in self.sources:
            raise ValueError('Choose a window or screen on this computer first')
        return dict(self.sources[src])

    def select(self):
        with self.lock:
            if self.windows or self.selecting or self.shutting_down:
                return
            if len(self.sources) >= 8:
                raise ValueError('Stop a panel before sharing another source')
            generation = self.selection_generation
            def choose():
                portal = None
                try:
                    error = C.create_string_buffer(1024)
                    portal = self.native.lib.fc_portal_select(error, len(error))
                    with self.lock:
                        if not portal:
                            self.selection_error = error.value.decode(errors='replace')
                        elif self.shutting_down or generation != self.selection_generation:
                            self.native.lib.fc_portal_close(portal)
                            portal = None
                        else:
                            fd, node, w, h, devices = [self.native.lib.fc_portal_value(portal, i) for i in range(5)]
                            src = 'window:' + secrets.token_hex(8)
                            self.sources[src] = dict(src=src, title='Shared window or screen', app='Linux portal',
                                                     w=w, h=h, fd=fd, node=node, portal=portal, devices=devices)
                            portal = None
                except Exception as e:
                    with self.lock:
                        if portal:
                            try:
                                self.native.lib.fc_portal_close(portal)
                            except Exception:
                                pass
                        self.selection_error = str(e) or type(e).__name__
                finally:
                    with self.lock:
                        self.selecting = False
            thread = threading.Thread(target=choose, daemon=True)
            self.selecting, self.selection_error = True, ''
            try:
                thread.start()
            except Exception:
                self.selecting = False
                raise

    def stop(self, src=None):
        with self.lock:
            if src is None:
                self.selection_generation += 1
            self.grants.revoke(src)
            sessions = [s for s in self.sessions.values() if src is None or s.src == src]
            for session in sessions:
                try:
                    session.ws.send(dict(t='close'))
                except OSError:
                    pass
                session.end()
        for session in sessions:
            if session.writer and session.writer is not threading.current_thread():
                session.writer.join(6)
        # The capture is stopped before releasing its PipeWire fd/session.
        with self.lock:
            if not self.windows:
                for key, source in list(self.sources.items()):
                    if src is None or key == src:
                        if any(s.src == key and s.writer and s.writer.is_alive() for s in sessions):
                            continue
                        self.native.lib.fc_portal_close(source['portal'])
                        self.sources.pop(key, None)
        return {'closed': len(sessions)}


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
            if method == 'POST' and url.path == '/close':
                return self.reply(agent.stop(q.get('src')))
            with agent.lock:
                windows, displays = agent.lists()
                if method == 'GET' and url.path == '/status':
                    data = dict(version=1, host='windows' if agent.windows else 'linux', screen=True,
                                windowCaptureReason=agent.window_capture_reason,
                                accessibility=True, selecting=agent.selecting, selectionError=agent.selection_error,
                                encoder=agent.encoder, finished=[], streams=[dict(id=i, src=s.src,
                                    title=s.source.get('title', ''), stats=s.stats.summary(), controller=s.controller.state())
                                    for i, s in agent.sessions.items() if not s.stop_event.is_set()])
                elif method == 'GET' and url.path in ('/windows', '/displays'):
                    data = dict(windows=windows, displays=displays, screen=True)
                elif method == 'POST' and url.path == '/ticket':
                    agent.source(q.get('src'))
                    data = {'ticket': agent.grants.ticket(q['src'])}
                elif method == 'POST' and url.path == '/permissions':
                    agent.select()
                    data = {'selecting': agent.selecting}
                elif method == 'GET' and url.path == '/stats':
                    data = dict(now=agent.native.now(), streams=[dict(id=i, src=s.src, controller=s.controller.state(),
                         events=list(s.controller.events), **s.stats.snapshot(max(0, int(q.get('since', 0))), max(0, int(q.get('settle', 1500000)))))
                         for i, s in agent.sessions.items() if q.get('id', str(i)) == str(i) and not s.stop_event.is_set()])
                elif method == 'POST' and url.path == '/bench':
                    data = {'sent': 0}
                    for s in agent.sessions.values():
                        if s.src == q.get('src'):
                            m = {k: v for k, v in q.items() if k not in ('k', 'src')}
                            for k in ('x', 'y', 'interval'):
                                if k in m:
                                    val = float(m[k])
                                    if not math.isfinite(val):
                                        raise ValueError('Invalid benchmark parameter')
                                    m[k] = val
                            s.ws.send(dict(m, t='bench'))
                            data['sent'] += 1
                else:
                    return self.reply({'error': 'not found'}, 404)
            self.reply(data)
        except (ValueError, RuntimeError) as e:
            self.reply({'error': str(e)}, 400)
        except (OSError, ConnectionError):
            self.close_connection = True

    def stream(self, query):
        agent = self.server.agent
        ident = None
        session = None
        try:
            with agent.lock:
                key = agent.grants.redeem(query.get('src'), query)
                if not key:
                    return self.reply({'error': 'forbidden'}, 403)
                source = agent.source(query.get('src'))
                if self.headers.get('Upgrade', '').lower() != 'websocket' or self.headers.get('Sec-WebSocket-Version') != '13':
                    return self.reply({'error': 'expected WebSocket'}, 400)
                wskey = self.headers.get('Sec-WebSocket-Key', '')
                if len(base64.b64decode(wskey, validate=True)) != 16:
                    raise ValueError('Bad WebSocket key')
                if len(agent.sessions) >= 8:
                    raise ValueError('At most eight panels may be open')
                # Stop can revoke and close only a registered session. Register
                # under the same lock as redemption, before any capture starts.
                session = Session(agent, WebSocket(self), key, source, query)
                for old in list(agent.sessions.values()):
                    if old.key == key or old.src == source['src']:
                        if old.key != key:
                            agent.grants.keys.pop(old.key, None)
                            try:
                                old.ws.send(dict(t='close'))
                            except OSError:
                                pass
                        old.end()
                        if old.writer:
                            old.writer.join(6)
                            if old.writer.is_alive():
                                raise ValueError('The previous capture is still stopping; retry shortly')
                ident = agent.next_id
                agent.next_id += 1
                agent.sessions[ident] = session
                # The registered session also owns failures while the upgrade
                # response is written, before its capture thread exists.
                accept = base64.b64encode(hashlib.sha1((wskey+'258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode()).digest()).decode()
                self.send_response(101)
                self.send_header('Upgrade', 'websocket')
                self.send_header('Connection', 'Upgrade')
                self.send_header('Sec-WebSocket-Accept', accept)
                self.end_headers()
            session.start()
        except (OSError, ValueError, RuntimeError):
            if ident is None:
                raise  # validation failures still receive their HTTP error
        finally:
            if ident is not None:
                session.end()
                if session.writer:
                    session.writer.join(6)
                if not session.writer or not session.writer.is_alive():
                    session.controller.close()
                with agent.lock:
                    agent.sessions.pop(ident, None)
                self.close_connection = True
            elif session is not None:
                session.controller.close()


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
    native = Native()
    server = ThreadingHTTPServer(('127.0.0.1', args.port), Handler)
    agent = server.agent = Agent(native, token, args.page)
    if args.exit_on_eof:
        def eof():
            sys.stdin.buffer.read()
            with agent.lock:
                agent.shutting_down = True
            agent.stop()
            server.shutdown()
        threading.Thread(target=eof, daemon=True).start()
    print('listening on 127.0.0.1:%d' % server.server_port, flush=True)
    try:
        server.serve_forever()
    finally:
        agent.shutting_down = True
        agent.stop()
        server.server_close()


if __name__ == '__main__':
    try:
        main()
    except (OSError, RuntimeError, AttributeError) as e:
        raise SystemExit('PC streaming helper: ' + str(e))
