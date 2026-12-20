#!/usr/bin/env python3
"""Exercise the headset page, loopback media process and real browser decoder.

Run on Linux with Chrome or on the Frame (use --panel there). The simulated
sender, radio pipe and temporary browser profile are owned by this test.
No sudo, Wi-Fi changes, saved credentials, or companion stream.
"""
import argparse
import http.server
import json
import os
from pathlib import Path
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'ui'), str(ROOT / 'tests')]
import frame_miracast_headset as cast  # noqa: E402
import wfd_sim  # noqa: E402

# Only the approval pipe is simulated. Everything downstream uses production code.
PEER = """
import json, sys
print('frame-cast-auth')
assert input() == 'fixture'
print(json.dumps(dict(state='listening')))
print(json.dumps(dict(state='approval', name='Simulated Galaxy', address='02:00:00:00:00:01', request='fixture')))
assert input() == 'accept fixture'
print(json.dumps(dict(state='connected', source=sys.argv[1])))
sys.stdin.read()
print(json.dumps(dict(state='off')))
"""

DRIVE = """
wirelessDisplay();
let phase=0;
setInterval(()=>{
  if(phase===0 && !byId('castEnable').hidden){
    byId('castEnable').click();
    byId('castPassword').value='fixture';
    byId('castStart').click();
    if(byId('castPassword').value)throw Error('field was not cleared');
    phase++;
  }else if(phase===1 && !byId('castApproval').hidden){
    if(!byId('castStatus').textContent.includes('Simulated Galaxy'))throw Error('incorrect peer');
    byId('castAccept').click();
    phase++;
  }
},150);
"""


def main(panel, seconds, source=None):
    if panel:
        import frame_headset_runtime as vr
        if vr.panel_window() or vr.OVERLAY in vr.command(vr.VRCMD, '--overlays'):
            raise SystemExit('Close the existing Frame Control panel before running this check.')
    if source:
        cast.parse_source(source)
    sim = None if source else wfd_sim.SimSource(ffmpeg=True).start()
    receiver = cast.Receiver()
    key = secrets.token_hex(24)
    page = (ROOT / 'ui/headset.html').read_text().split('refresh();refreshGames();')[0] + DRIVE + '</script></body></html>'
    events = []
    cast.start_helper = lambda: subprocess.Popen([sys.executable, '-I', '-u', '-c', PEER,
                                                 source or f'127.0.0.1:{sim.port}'],
                                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0)

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, body, mime):
            self.send_response(200)
            self.send_header('Content-Type', mime)
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            self.reply(page.encode(), 'text/html; charset=utf-8')

        def do_POST(self):
            if self.headers.get('X-Frame-UI') != key or self.path != '/api/headset/cast':
                return self.send_error(403)
            body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            events.append(body['action'])
            data = receiver.action(body)
            self.reply(json.dumps(data).encode(), 'application/json')

    server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    browser = str(Path.home() / 'chromium-xr/chrome') if panel else shutil.which('google-chrome')
    args = ['--ozone-platform=x11'] if panel else ['--headless=new']
    url = f'http://127.0.0.1:{server.server_port}/headset#{key}'
    with tempfile.TemporaryDirectory(prefix='frame-cast-proof-') as profile:
        browser_process = None
        try:
            browser_process = subprocess.Popen([browser, *args, '--user-data-dir=' + profile, '--window-size=1200,800',
                                                '--no-first-run', '--no-default-browser-check', '--password-store=basic',
                                                '--disable-background-networking', '--autoplay-policy=no-user-gesture-required',
                                                '--app=' + url], env={**os.environ, 'DISPLAY': ':0', 'LD_PRELOAD': ''},
                                               start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            deadline = time.monotonic() + 25
            registered = False
            while time.monotonic() < deadline:
                if panel and not registered:
                    win = vr.panel_window()
                    if win:
                        vr.command('xprop', '-id', win, '-f', 'STEAM_GAME', '32c', '-set', 'STEAM_GAME', str(vr.APPID))
                        registered = vr.OVERLAY in vr.command(vr.VRCMD, '--overlays')
                if receiver.view and 'view' in events and (not panel or registered):
                    break
                if browser_process.poll() is not None:
                    raise RuntimeError('browser exited')
                time.sleep(.25)
            if not receiver.view or 'view' not in events:
                raise RuntimeError((events, receiver.state))
            time.sleep(seconds)
            result = receiver.view.receiver()
            print(json.dumps(dict(registered=registered, actions=sorted(set(events)), **result)), flush=True)
            assert not panel or registered
            assert result['decoded'] >= 30 and result['frames'] >= result['decoded']
            receiver.shutdown()
            assert receiver.state['state'] == 'off', receiver.state
        finally:
            server.shutdown()
            server.server_close()
            receiver.shutdown()
            if sim:
                sim.stop()
            if browser_process is not None and browser_process.poll() is None:
                os.killpg(browser_process.pid, signal.SIGTERM)
                browser_process.wait(8)
                time.sleep(.5)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--panel', action='store_true')
    parser.add_argument('--seconds', type=int, default=8)
    parser.add_argument('--source', help='test with an existing simulated sender at private IPv4:port')
    args = parser.parse_args()
    main(args.panel, args.seconds, args.source)
