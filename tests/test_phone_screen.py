"""Offline Android protocol, loopback panel, permissions and teardown."""
import sandbox  # noqa: F401
from contextlib import contextmanager
import hashlib
import http.client
import io
import json
from pathlib import Path
import socket
import struct
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'ui'))
import frame_phone_adb as adb
import frame_phone_screen as phone
import frame_scrcpy
from test_miracast import WsClient


def size(w, h):
    return struct.pack('>III', 1 << 31, w, h)


def packet(flag, data):
    return struct.pack('>QI', flag, len(data)) + data


CONFIG, KEY = 1 << 62, 1 << 61
VIDEO = size(720, 1600) + packet(CONFIG, b'params') + packet(KEY, b'idr') + packet(0, b'delta')
PAIR = dict(action='pair', address='192.168.9.3:37781', code='0'*6)
CONNECT = dict(action='connect', port='38003')


class FakeAndroid:
    """Emulate Android services on dedicated socket pairs, including the two
    localabstract opens, dummy byte, rotation and control channel.
    """
    video_data = VIDEO
    reject = ''

    def __init__(self, directory, stopped):
        self.directory, self.stopped = directory, stopped
        self.launch = self.upload = self.removed = self.video = self.commands = None
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def close(self):
        for stream in (self.video, self.commands):
            if stream:
                stream.close()
        self.closed = True

    def pair(self, address, code):
        assert '%s:%d' % address == PAIR['address'] and code == PAIR['code']
        if self.reject == 'pair':
            raise ConnectionError(str(PAIR))

    def connect(self, address):
        assert address == (PAIR['address'].split(':')[0], int(CONNECT['port']))
        if self.reject == 'connect':
            raise ConnectionError(str(PAIR))

    def push(self, name, data):
        assert data == b'verified'
        self.upload = name
        if self.reject == 'push':
            raise PermissionError(str(PAIR))

    def remove(self, name):
        self.removed = name

    @contextmanager
    def channel(self, service, **kwargs):
        if service.startswith('shell:'):
            self.launch = service
            yield None
            return
        assert service == 'localabstract:scrcpy_' + self.upload.split('-')[-1].split('.')[0]
        local, remote = socket.socketpair()
        remote.settimeout(2)
        with local:
            if self.video is None:
                self.video = remote
                remote.sendall(b'\0h264' + self.video_data)
            else:
                self.commands = remote
            yield local


@unittest.skipUnless(sys.platform.startswith('linux'), 'SteamOS session')
class Session(unittest.TestCase):
    def setUp(self):
        self.receiver = phone.Receiver()
        self.prepare = patch.object(adb, 'prepare', return_value=b'verified')
        self.prepare.start()
        self.addCleanup(self.prepare.stop)
        self.fake = patch.object(adb, 'Debugger', FakeAndroid)
        self.fake.start()
        self.addCleanup(self.fake.stop)
        self.addCleanup(self.receiver.shutdown)

    def wait(self, state):
        for _ in range(150):
            response = self.receiver.action({'action':'status'})
            self.assertNotIn(PAIR['address'], str(response))
            self.assertNotIn(PAIR['code'], str(response))
            if response['state'] == state:
                return response
            time.sleep(.02)
        self.fail(response)

    def start(self):
        self.receiver.action({'action':'start'})
        self.wait('ready')
        self.device = self.receiver.session.debugger

    def pair(self):
        body = dict(PAIR)
        self.receiver.action(body)
        self.assertEqual(body, {'action':'pair'})
        self.wait('paired')

    def watch(self, **opts):
        self.start()
        self.pair()
        self.receiver.action(dict(CONNECT, **opts))
        self.wait('playing')
        url = urlsplit(self.receiver.action({'action':'view'})['url'])
        self.assertEqual(url.hostname, '127.0.0.1')
        path = '/stream?codec=h264&t=' + url.fragment
        for expected, target in [(403, path+'x'), (101, path), (403, path)]:
            client = WsClient(url.port, target)
            self.addCleanup(client.sock.close)
            self.assertEqual(client.status, expected)
            if expected == 101:
                self.ws = client
        self.info = self.ws.recv()

    def check_cleanup(self):
        self.assertTrue(self.device.closed)
        self.assertFalse(self.device.directory.exists())
        self.assertEqual(self.device.removed, self.device.upload)
        self.assertIsNone(self.receiver.session.ticket)
        self.assertIsNone(self.receiver.session.pair_address)

    def test_control_rotation_release_and_stop_during_stalled_video(self):
        self.watch(control=True)
        self.assertTrue(self.info['input'])
        self.assertIn('control=true', self.device.launch)
        self.assertIn('clipboard_autosync=false', self.device.launch)
        self.assertIn('audio=false', self.device.launch)
        self.assertNotIn(PAIR['address'], self.device.launch)
        key, delta = self.ws.recv(), self.ws.recv()
        self.assertEqual((key[0], key[17:], delta[0], delta[17:]), (1, b'paramsidr', 0, b'delta'))
        self.ws.send(dict(t='m', e='down', x=.5, y=.25))
        self.ws.send(dict(t='m', e='move', x=1, y=1))
        def touch():
            return struct.unpack('>BBqIIHHHII', adb.exact(self.device.commands, 32))
        self.assertEqual(touch(), (2, 0, -2, 359, 399, 720, 1600, 65535, 0, 0))
        self.assertEqual(touch()[1:5], (2, -2, 719, 1599))
        self.device.video.sendall(size(1600, 720) + packet(CONFIG, b'new') + packet(KEY, b'key'))
        self.assertEqual(touch()[1:8], (1, -2, 719, 1599, 720, 1600, 0))
        self.assertEqual(self.ws.recv()[17:], b'newkey')
        self.ws.send(dict(t='wheel', x=0, y=0, dx=0, dy=100))
        self.assertEqual(struct.unpack('>BIIHHhhI', adb.exact(self.device.commands, 21)),
                         (3, 0, 0, 1600, 720, 0, -2000, 0))
        self.receiver.action({'action':'stop'})
        self.wait('off')
        self.check_cleanup()

    def test_view_only_has_no_control_socket_and_disconnect_ends_session(self):
        self.watch(control='true')
        self.assertFalse(self.info['input'])
        self.assertIn('control=false', self.device.launch)
        self.assertIsNone(self.device.commands)
        self.ws.send(dict(t='m', e='down', x=.2, y=.2))
        self.ws.sock.close()
        self.wait('off')
        self.check_cleanup()

    def test_rejected_or_interrupted_pair_connect_push_are_private(self):
        for reject, text in [('pair','Pairing failed'), ('connect','Could not connect'), ('push','Could not mirror')]:
            with self.subTest(reject=reject):
                self.start()
                self.device.reject = reject
                self.receiver.action(dict(PAIR))
                if reject != 'pair':
                    self.wait('paired')
                    self.receiver.action(dict(CONNECT))
                self.assertIn(text, self.wait('error')['message'])
                self.check_cleanup()
        self.watch()
        self.assertFalse(self.info['input'])
        self.assertEqual(self.ws.recv()[17:], b'paramsidr')
        self.receiver.action({'action':'stop'})
        self.wait('off')
        self.check_cleanup()

    def test_expired_setup_releases_private_key(self):
        with patch.object(phone, 'SETUP_TIMEOUT', 0):
            self.receiver.action({'action':'start'})
            self.assertIn('expired', self.wait('error')['message'])

    def test_losing_panel_contact_ends_video(self):
        self.watch()
        self.ws.recv()
        self.receiver.session.last_poll = time.monotonic() - phone.PANEL_TIMEOUT - 1
        self.device.video.sendall(packet(KEY, b'next'))
        # A status request from the test would renew the panel heartbeat.
        self.receiver.session.worker.join(2)
        self.wait('error')
        self.check_cleanup()

    def test_stop_while_waiting_for_panel_and_no_second_session(self):
        self.start()
        self.pair()
        self.receiver.action(dict(CONNECT))
        self.wait('playing')
        with self.assertRaises(ValueError):
            self.receiver.action({'action':'start'})
        self.receiver.shutdown()
        self.wait('off')
        self.check_cleanup()

    def test_wrong_order_invalid_addresses_and_codes(self):
        with self.assertRaises(ValueError):
            self.receiver.action(dict(CONNECT))
        self.start()
        for address in ('localhost:33333','127.0.0.1:44444','8.8.8.8:44444','10.1.1.1:5555',
                        '10.1.1.1:1234; id','172.32.0.2:32777','169.254.1.1:30003','10.9.1.2:99999'):
            with self.assertRaises(ValueError):
                self.receiver.action(dict(PAIR, address=address))
        for code in (None, [], '１２３４５６', '0'*6+'\n', '0'*5):
            with self.assertRaises(ValueError):
                self.receiver.action(dict(PAIR, code=code))
        self.pair()
        with self.assertRaises(ValueError):
            self.receiver.action(dict(PAIR))
        with self.assertRaises(ValueError):
            self.receiver.action(dict(CONNECT, port=PAIR['address'].split(':')[1]))
        self.receiver.shutdown()
        self.wait('off')
        self.check_cleanup()


class Boundaries(unittest.TestCase):
    def test_adb_pair_requires_a_positive_reply_for_the_selected_phone(self):
        debugger = adb.Debugger(Path('.'), threading.Event())
        address = adb.endpoint(PAIR['address'])
        success = ('Successfully paired to ' + PAIR['address'] + ' [guid=fixture]').encode()
        for reply in (b'FAIL', b'0012failed to pair now', b'%04x' % len(success) + success):
            a, b = socket.socketpair()
            with a, b, patch.object(debugger, 'channel', return_value=b):
                a.sendall(reply)
                a.shutdown(socket.SHUT_WR)
                if reply.endswith(success):
                    debugger.pair(address, PAIR['code'])
                else:
                    with self.assertRaises(ConnectionError):
                        debugger.pair(address, PAIR['code'])
        with patch.object(debugger, 'query', return_value=success.replace(b'37781', b'37782')):
            with self.assertRaises(ConnectionError):
                debugger.pair(address, PAIR['code'])

    def test_reject_oversized_packet_and_invalid_session(self):
        for data in (size(0, 1), size(12, 13)+struct.pack('>QI', KEY, 1<<31), packet(KEY, b'no size')):
            a, b = socket.socketpair()
            with a, b, self.assertRaises(ValueError):
                a.sendall(data)
                next(frame_scrcpy.Screen(b, None).frames())

    def test_download_and_cache_are_digest_checked_before_use(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp)
            sha = hashlib.sha256(b'original').hexdigest()
            (cache / sha).write_bytes(b'replaced')
            with patch.object(adb, 'urlopen', return_value=io.BytesIO(b'bad')), self.assertRaises(ValueError):
                adb.verified('fixture', sha, cache)
            with patch.object(adb, 'urlopen', return_value=io.BytesIO(b'original')):
                self.assertEqual(adb.verified('fixture', sha, cache), b'original')
            with patch.object(adb, 'urlopen', side_effect=AssertionError):
                self.assertEqual(adb.verified('fixture', sha, cache), b'original')

    def test_plaintext_adbd_cannot_receive_commands(self):
        with socket.socket() as listener, socket.socket() as remote, socket.socket() as client:
            for sock in (listener, remote):
                sock.bind(('127.0.0.1', 0))
                sock.listen()
                sock.settimeout(2)
            t = threading.Thread(target=adb.tls_bridge, args=(listener,remote.getsockname(),threading.Event()))
            t.start()
            client.connect(listener.getsockname())
            client.settimeout(2)
            with remote.accept()[0] as phone_side:
                phone_side.settimeout(2)
                hello = b'CNXN' + bytes(20)
                client.sendall(hello)
                self.assertEqual(adb.exact(phone_side, 24), hello)
                phone_side.sendall(hello)
                self.assertEqual(client.recv(1), b'')
            t.join(2)
            self.assertFalse(t.is_alive())

    def test_headset_only_and_requires_panel_key(self):
        import server
        with server.LoopbackServer(('127.0.0.1', 0), server.Handler) as httpd:
            t = threading.Thread(target=httpd.serve_forever, daemon=True)
            t.start()
            try:
                for local, key, expected in [(False, 'private', 403), (True, '', 403), (True, '1', 403),
                                             (True, 'private', 200)]:
                    with patch.object(server, 'HEADSET_RUNTIME', local), patch.object(server, '_phone_screen', None), \
                            patch.object(server, 'UI_KEY', key or 'private'):
                        conn = http.client.HTTPConnection('127.0.0.1', httpd.server_port, timeout=3)
                        conn.request('POST', '/api/headset/phone-screen', json.dumps({'action':'status'}),
                                     {'X-Frame-UI':server.UI_KEY} if key else {})
                        response = conn.getresponse()
                        self.assertEqual(response.status,expected)
                        response.read()
                        conn.close()
            finally:
                httpd.shutdown()


@unittest.skipUnless(sys.platform.startswith('linux'), 'SteamOS panel')
class Panel(unittest.TestCase):
    def test_number_pad_only_during_setup_and_viewer_fills_panel(self):
        from test_framey_textfield_browser import BROWSER, run_browser
        if not BROWSER:
            self.skipTest('Chrome or Chromium required')
        html = (ROOT / 'ui/headset.html').read_text()
        script = (ROOT / 'ui/phone-screen.js').read_text()
        self.assertIn('src="/phone-screen.js"', html)
        # Keep the shipped DOM, CSS and event handlers. No backend or network.
        page = html.split('<script>')[0] + """<script>
        const byId=id=>document.getElementById(id);
        async function api(path, body) {
          if(body.action==='view') return {url:'about:blank'};
          if(body.action==='connect' && body.control!==false) throw Error('unexpected input approval');
          return {state:{start:'ready',pair:'paired',connect:'playing',stop:'off'}[body.action]};
        }
        """ + script + """
        (async()=>{
          const click=async id=>{byId(id).click();await Promise.resolve();};
          const visible=id=>byId(id).getBoundingClientRect().height>0;
          await click('phoneOpen');
          if(visible('phoneKeys')) throw Error('premature keypad');
          await click('phoneStart');
          if(!visible('phoneKeys')) throw Error('missing keypad');
          byId('phoneCode').focus();
          byId('phoneKeys').firstElementChild.click();
          if(byId('phoneCode').value.length!==1) throw Error('keypad target');
          await click('phonePair');
          if(byId('phoneCode').value || !visible('phonePort')) throw Error('pairing form');
          await click('phoneConnect');
          if(visible('phoneKeys') || byId('phoneViewer').clientHeight<innerHeight-130) throw Error('viewer size');
          await click('phoneStop');
          if(byId('phonePanel').open || byId('phoneViewer').hasAttribute('src')) throw Error('stop');
          document.body.dataset.result='passed';
        })().catch(e=>document.body.dataset.result=e.message);
        </script></body></html>"""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'panel.html'
            path.write_text(page, encoding='utf-8')
            result = run_browser([BROWSER, '--headless', '--disable-gpu', '--no-first-run',
                                  '--disable-background-networking', '--window-size=1200,800',
                                  '--user-data-dir='+str(path.parent/'profile'), '--dump-dom', path.as_uri()])
        self.assertEqual(result.returncode, 0)
        self.assertIn('data-result="passed"', result.stdout.partition('<body')[2][:80])
