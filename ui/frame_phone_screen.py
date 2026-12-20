"""A single phone session owned by the local SteamVR dashboard."""
import base64
import hashlib
from http.server import ThreadingHTTPServer
from pathlib import Path
import queue
import re
import secrets
import socket
import struct
import tempfile
import threading
import time
from urllib.parse import parse_qs, urlsplit

import frame_phone_adb as adb
from frame_pc_agent import Handler, WebSocket
from frame_scrcpy import mirror


PAGE = Path(__file__).with_name('mac-view.html')
SETUP_TIMEOUT = 300
SESSION_TIMEOUT = 4 * 3600
PANEL_TIMEOUT = 30


class PhoneHandler(Handler):
    """Same sandboxed page and WebSocket framing as the wireless display.
    One ticket, one viewer, no master API or reconnect after closing.
    """
    timeout = 5

    def dispatch(self, method):
        session = self.server.session
        url = urlsplit(self.path)
        if method == 'GET' and url.path == '/view':
            return self.reply(PAGE.read_bytes(), content='text/html; charset=utf-8')
        query = parse_qs(url.query)
        if (method != 'GET' or url.path != '/stream' or query.get('codec') != ['h264']
                or self.headers.get('Upgrade', '').lower() != 'websocket'
                or self.headers.get('Sec-WebSocket-Version') != '13'):
            return self.reply({}, 400)
        key = self.headers.get('Sec-WebSocket-Key', '')
        try:
            if len(base64.b64decode(key, validate=True)) != 16:
                raise ValueError
        except ValueError:
            return self.reply({}, 400)
        with session.lock:
            if not session.ticket or query.get('t') != [session.ticket] or session.stop.is_set():
                return self.reply({}, 403)
            session.ticket = None
            ws = session.ws = WebSocket(self)
            screen = session.screen
        self.close_connection = True
        try:
            accept = hashlib.sha1((key + '258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode()).digest()
            self.send_response(101)
            self.send_header('Upgrade', 'websocket')
            self.send_header('Connection', 'Upgrade')
            self.send_header('Sec-WebSocket-Accept', base64.b64encode(accept).decode())
            self.end_headers()
            ws.send(dict(t='info', title='Android phone', codec='h264', input=screen.commands is not None,
                         inputMessage='View only. Stop and reconnect to enable touch.'))
            session.opened.set()
            while not session.stop.is_set():
                msg = ws.receive()
                if msg.get('t') == 'ping':
                    ws.send(dict(t='pong', c=msg.get('c'), a=time.monotonic_ns() // 1000))
                elif msg.get('t') == 'fd' and msg.get('f'):
                    session.decoded.set()
                else:
                    screen.input(msg)
        except (OSError, ValueError, OverflowError, RecursionError):
            pass
        finally:
            if not ws.closed:
                session.cancel()
                ws.close()


class Session:
    def __init__(self):
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.opened = threading.Event()
        self.decoded = threading.Event()
        self.requests = queue.Queue()
        self.ws = self.ticket = self.screen = self.debugger = None
        self.state = 'preparing'
        self.control = False
        self.message = ''
        self.last_poll = time.monotonic()
        self.worker = threading.Thread(target=self.run, daemon=True)

    def cancel(self):
        self.stop.set()
        # Interrupt a blocked read even if the phone has stopped sending.
        screen = self.screen
        if screen:
            try:
                screen.video.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def action(self, body):
        action = body.get('action')
        with self.lock:
            if self.state in ('off', 'error'):
                return {'state': self.state, 'message': self.message}
            if action == 'stop':
                self.cancel()
                if self.state in ('pairing', 'connecting') and self.debugger and not self.screen:
                    # An outstanding ADB host request may wait for the phone
                    # indefinitely. Abort before starting any device services.
                    self.debugger.close()
            if self.stop.is_set():
                return {'state': 'stopping'}
            if action == 'pair' and self.state == 'ready':
                code = body.pop('code', None)
                if not isinstance(code, str) or not re.fullmatch('[0-9]{6}', code):
                    raise ValueError('Enter the six digits from Pair device with pairing code.')
                self.pair_address = adb.endpoint(body.pop('address', None))
                self.state = 'pairing'
                self.requests.put(code)
            elif action == 'connect' and self.state == 'paired':
                port = body.pop('port', None)
                if not isinstance(port, str) or not re.fullmatch('[0-9]{4,5}', port):
                    raise ValueError('Enter the connection port from Wireless debugging.')
                address = adb.endpoint(self.pair_address[0] + ':' + port)
                if address == self.pair_address:
                    raise ValueError('Use the same phone and its separate Wireless debugging connection port.')
                self.control = body.get('control') is True
                self.state = 'connecting'
                self.requests.put(address)
            elif action == 'view' and self.state == 'playing' and self.ticket:
                return {'url': f'http://127.0.0.1:{self.port}/view?host=phone&codec=h264#{self.ticket}'}
            elif action not in ('status', 'start'):
                raise ValueError('The phone session has changed. Check its status and try again.')
            self.last_poll = time.monotonic()
            return {'state': self.state, 'control': self.control, 'message': self.message}

    def wait_for(self, state):
        with self.lock:
            self.state = state
        deadline = time.monotonic() + SETUP_TIMEOUT
        while not self.stop.is_set():
            if time.monotonic() > min(deadline, self.last_poll + PANEL_TIMEOUT):
                break
            try:
                result = self.requests.get(timeout=.2)
                if not self.stop.is_set():
                    return result
            except queue.Empty:
                pass
        raise TimeoutError

    def run(self):
        error = 'Could not prepare the verified phone tools. Check the internet connection and free space.'
        try:
            with tempfile.TemporaryDirectory(prefix='fc-phone-', dir='/tmp') as tmp:
                server = adb.prepare(Path(tmp), self.stop)
                if self.stop.is_set():
                    return
                error = 'Could not start private Android debugging on this Frame.'
                self.debugger = adb.Debugger(Path(tmp), self.stop)
                with self.debugger as debugger:
                    error = 'Phone setup expired. Start again.'
                    code = self.wait_for('ready')
                    error = 'Pairing failed. Check Wi-Fi and try a fresh pairing code.'
                    debugger.pair(self.pair_address, code)
                    del code
                    error = 'Connection expired. Start again.'
                    address = self.wait_for('paired')
                    error = 'Could not connect. Check Wireless debugging, its connection port and the Wi-Fi network.'
                    debugger.connect(address)
                    with self.lock:
                        if self.stop.is_set():
                            return
                        self.state = 'starting'
                    error = 'Could not mirror. Unlock the phone and check that screen capture and debugging are allowed.'
                    with mirror(debugger, server, self.control) as screen:
                        self.screen = screen
                        error = 'Phone video ended. Check the connection and H.264 support, then pair again.'
                        self.play()
        except Exception:
            # Never forward addresses, pairing results, process output or phone data.
            if not self.stop.is_set():
                self.message = error
        finally:
            with self.lock:
                self.ticket = self.screen = self.debugger = None
                self.pair_address = None
                self.state = 'error' if self.message else 'off'
                self.requests = None
                self.ws = None

    def play(self):
        with ThreadingHTTPServer(('127.0.0.1', 0), PhoneHandler) as httpd:
            httpd.session = self
            threading.Thread(target=httpd.serve_forever, args=(.1,), daemon=True).start()
            try:
                with self.lock:
                    self.port = httpd.server_port
                    self.ticket = secrets.token_urlsafe(24)
                    self.state = 'playing'
                start = time.monotonic()
                while not self.opened.wait(.1):
                    if self.stop.is_set():
                        return
                    if time.monotonic() - start > 15:
                        raise TimeoutError
                for seq, (key, frame) in enumerate(self.screen.frames()):
                    if self.stop.is_set():
                        return
                    now = time.monotonic()
                    if (now - self.last_poll > PANEL_TIMEOUT or now - start > SESSION_TIMEOUT
                            or (now - start > 20 and not self.decoded.is_set())):
                        raise TimeoutError
                    header = struct.pack('>BQII', key, time.monotonic_ns() // 1000, seq, 0)
                    self.ws.send(header + frame, 2)
            finally:
                with self.lock:
                    self.ticket = None
                    if self.ws:
                        self.ws.close()
                    self.screen = None
                httpd.shutdown()


class Receiver:
    def __init__(self):
        self.lock = threading.Lock()
        self.session = None

    def action(self, body):
        with self.lock:
            action = body.get('action')
            active = self.session and self.session.worker.is_alive()
            if action == 'start':
                if active:
                    raise ValueError('A phone session is already running.')
                self.session = Session()
                self.session.worker.start()
            elif not active:
                if action == 'stop':
                    self.session = None
                elif action != 'status':
                    raise ValueError('Start a phone session first.')
                if not self.session:
                    return {'state': 'off'}
            return self.session.action(body)

    def shutdown(self):
        with self.lock:
            session = self.session
            if session and session.worker.is_alive():
                session.cancel()
                # Let the worker release touches and remove its server first.
                session.worker.join(1)
                debugger = session.debugger
                if debugger and session.worker.is_alive():
                    debugger.close()
                    session.worker.join(1)
