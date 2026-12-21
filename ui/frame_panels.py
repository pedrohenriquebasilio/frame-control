"""Panel switcher. Runs on the Frame, either piped over SSH or installed with
--open for its loopback-only headset page. Uses Valve's shipped vrcmd and
Chromium, not an overlay app. Spatial layout limitations: docs/panels.md.
"""
import argparse
import hashlib
import hmac
import json
import os
from pathlib import Path
import queue
import re
import secrets
import signal
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

VRCMD = '/opt/steamvr/bin/linuxarm64/vrcmd'
PANEL_ID = 2000999030
PANEL_KEY = 'valve.steam.desktopgame.' + str(PANEL_ID)
KEY = re.compile(r'[A-Za-z0-9_.:-]{1,200}\Z')


class PanelError(Exception):
    pass


class PanelChanged(PanelError):
    """Refresh the list before requesting focus again."""


class MissingPrerequisite(PanelError):
    """Something the headset needs installed first: what to do, not a fault."""
    NEEDS = ('chromium',)

    def __init__(self, message, needs):
        super().__init__(message)
        self.needs = needs


def run(args):
    try:
        p = subprocess.run(args, capture_output=True, text=True, encoding='utf-8', errors='replace',
                           timeout=10, env={**os.environ, 'DISPLAY': ':0', 'LC_ALL': 'C.UTF-8'})
    except (OSError, subprocess.TimeoutExpired) as e:
        raise PanelError('The panel service did not answer: ' + str(e))
    if p.returncode:
        raise PanelError((p.stderr or p.stdout).strip()[-400:] or 'Panel command failed')
    return p.stdout


def parse_overlays(text):
    """Only main dashboard panels, never their thumbnails, layers or cursors.
    BUILD_ID 20261103.6153824 puts the flags and handle on the main line.
    On 20260925.6191901 they were on the following line.
    """
    if not isinstance(text, str) or '---- OVERLAYS ----' not in text:
        raise PanelError('SteamVR did not return its panel list. Is the headset awake?')
    panels = []
    for line in text.splitlines():
        m = re.fullmatch(r"'([^']+)' -- '(.*)', (.*?) VROverlayType_Dashboard_Main"
                         r"(?:\s+flags=0x[0-9a-fA-F]+\b.*)?\s*", line)
        if m and KEY.fullmatch(m[1]):
            panels.append({'key': m[1], 'title': 'Panel switcher' if m[1] == PANEL_KEY else m[2] or m[1],
                           'visible': 'not_visible' not in m[3]})
    return panels


def state():
    return {'panels': parse_overlays(run([VRCMD, '--overlays']))}


def revision(panel):
    """A short-lived check on the displayed title, never a saved identity."""
    return hashlib.sha256((panel['key'] + '\0' + panel['title']).encode()).hexdigest()


def focus(key, expected=None):
    if not isinstance(key, str) or not KEY.fullmatch(key):
        raise PanelError('Choose an open panel.')
    matches = [p for p in state()['panels'] if p['key'] == key]
    if not matches:
        raise PanelChanged('That panel has closed. Refresh the list.')
    if len(matches) != 1 or (expected is not None and revision(matches[0]) != expected):
        raise PanelChanged('That panel changed. Refresh and check it before reopening.')
    run([VRCMD, '--showdashboard', key])
    # vrcmd acknowledges dispatch, not final focus (a game or the user can
    # switch again). Do not report a focus success without observing it.
    return {'requested': key, 'message': 'Asked SteamVR to show the panel.'}


PAGE = '''<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Panel switcher [fc-panels]</title>
<style>body{background:#101b27;color:#eee;font:24px system-ui;margin:36px;max-width:1000px}
h1{font-size:36px}button{font:inherit;padding:16px 24px;border:1px solid #546574;border-radius:10px;
background:#23384b;color:white;cursor:pointer}button:focus-visible{outline:4px solid #66c0f4}
#panels{display:grid;gap:14px;margin:24px 0}#panels button{text-align:left}p{color:#bac8d5}</style>
<h1>Panel switcher</h1><p>Choose a panel to show it. Open this panel again from Steam's dashboard.</p>
<button id="refresh">Refresh</button> <button id="close">Close switcher</button>
<p id="status" role="status"></p><div id="panels"></div>
<script>
let token=location.hash.slice(1);
try{token=token||sessionStorage.getItem('panelKey')||'';
if(token)sessionStorage.setItem('panelKey',token);}catch(_){}
history.replaceState(null,'',location.pathname);
async function api(path,body){const r=await fetch(path,{method:body?'POST':'GET',
headers:{'X-Panel-Key':token,'Content-Type':'application/json'},body:body?JSON.stringify(body):undefined});
const s=await r.json();if(!r.ok)throw Error(s.error||'Panel request failed');return s;}
const status=document.getElementById('status');
let refreshGeneration=0;
async function refresh(){const current=++refreshGeneration;try{const s=await api('/panels');if(current!==refreshGeneration)return;
const list=document.getElementById('panels');list.replaceChildren();
for(const p of s.panels){const b=document.createElement('button');b.textContent=p.title;
b.onclick=async()=>{b.disabled=true;try{const r=await api('/focus',{key:p.key});status.textContent=r.message;}
catch(e){status.textContent=e.message;}finally{b.disabled=false;}};list.append(b);}
status.textContent=s.panels.length?'':'No open panels.';}catch(e){if(current===refreshGeneration)status.textContent=e.message;}}
document.getElementById('refresh').onclick=refresh;
document.getElementById('close').onclick=async()=>{try{await api('/close',{});window.close();}catch(e){status.textContent=e.message;}};
refresh();
</script></html>'''


class Handler(BaseHTTPRequestHandler):
    def setup(self):
        super().setup()
        self.connection.settimeout(5)

    def log_message(self, *args):
        pass  # never log the page's access key

    def reply(self, code, value, html=False):
        data = value.encode() if html else json.dumps(value).encode()
        self.send_response(code)
        self.send_header('Content-Type', 'text/html; charset=utf-8' if html else 'application/json')
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('Content-Security-Policy', "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(data)

    def allowed(self):
        host = '127.0.0.1:' + str(self.server.server_port)
        origin = self.headers.get('Origin')
        return (self.headers.get('Host') == host and
                (origin is None or origin == 'http://' + host) and
                hmac.compare_digest(self.headers.get('X-Panel-Key', '').encode(), self.server.key.encode()))

    def do_GET(self):
        if self.path == '/':
            return self.reply(200, PAGE, html=True)  # no data or access key in the page
        if not self.allowed():
            return self.reply(403, {'error': 'Open the switcher from Frame Control.'})
        try:
            if self.path == '/panels':
                return self.reply(200, state())
            self.reply(404, {'error': 'Not found'})
        except PanelError as e:
            self.reply(502, {'error': str(e)})

    def do_POST(self):
        if not self.allowed():
            return self.reply(403, {'error': 'Forbidden'})
        try:
            size = int(self.headers.get('Content-Length', '0'))
            if size > 1024:
                # Windows can reset a connection closed with an unread POST
                # body before the client receives our 400 response. Drain only
                # a bounded rejected body; never buffer an unbounded payload.
                if size <= 64 * 1024:
                    self.rfile.read(size)
                else:
                    self.close_connection = True
                raise ValueError('Invalid request size')
            if size <= 0:
                raise ValueError('Invalid request size')
            body = json.loads(self.rfile.read(size))
            if not isinstance(body, dict):
                raise ValueError('Expected an object')
            if self.path == '/focus':
                return self.reply(200, focus(body.get('key')))
            if self.path == '/close':
                self.server.closing = True
                return self.reply(200, {'closed': True})
            self.reply(404, {'error': 'Not found'})
        except (ValueError, PanelError) as e:
            self.reply(400, {'error': str(e)})


def serve():
    """Own only our Chromium profile and process group. No changes to Steam,
    SteamVR, other Chromium sessions, or global power settings.
    """
    import fcntl  # only on the Frame; module/tests also import on Windows
    folder = Path.home() / '.local/share/frame-control/panels'
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (folder / 'lock').open('w') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print(json.dumps(focus(PANEL_KEY)), flush=True)
            return
        chrome = Path.home() / 'chromium-xr/chrome'
        if chrome.is_file():
            command = [str(chrome)]
            profile = folder / 'chromium'
        elif Path('/usr/bin/chromium').is_file():
            command = ['/usr/bin/chromium']
            profile = folder / 'chromium'
        else:
            try:
                has_flatpak = subprocess.run(['flatpak', 'info', 'org.chromium.Chromium'],
                                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                             timeout=10).returncode == 0
            except (OSError, subprocess.TimeoutExpired):
                has_flatpak = False
            if has_flatpak:
                command = ['flatpak', 'run', 'org.chromium.Chromium']
                profile = Path.home() / '.var/app/org.chromium.Chromium/data/frame-panel-switcher'
            else:
                raise MissingPrerequisite('The headset switcher needs Chromium on the headset: install Chromium '
                                          '(org.chromium.Chromium) from Linux apps, then try again. '
                                          'The companion switcher still works.', 'chromium')
        server = HTTPServer(('127.0.0.1', 0), Handler)
        server.key = secrets.token_urlsafe(32)
        server.closing = False
        server.timeout = .5
        browser = None
        try:
            url = 'http://127.0.0.1:%d/#%s' % (server.server_port, server.key)
            env = {**os.environ, 'DISPLAY': ':0'}
            env.pop('WAYLAND_DISPLAY', None)
            browser = subprocess.Popen([*command, '--ozone-platform=x11',
                                        '--user-data-dir=' + str(profile),
                                        '--no-first-run', '--no-default-browser-check',
                                        '--password-store=basic', '--window-size=1200,800', '--app=' + url],
                                       env=env, start_new_session=True, stdin=subprocess.DEVNULL,
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            def stop(signum, frame):
                server.closing = True
            signal.signal(signal.SIGTERM, stop)
            win = None
            deadline = time.monotonic() + 30
            while not win and time.monotonic() < deadline and browser.poll() is None:
                server.handle_request()  # Chromium must fetch the page before it has a title
                for line in run(['xwininfo', '-root', '-children']).splitlines():
                    m = re.match(r'\s*(0x[0-9a-fA-F]+) .*\[fc-panels\]', line)
                    if m:
                        win = m[1]
                        break
            if not win:
                raise PanelError('The switcher window did not appear within 30 seconds.')
            run(['xprop', '-id', win, '-f', 'STEAM_GAME', '32c', '-set', 'STEAM_GAME', str(PANEL_ID)])
            print(json.dumps({'message': 'Opened the panel switcher in the headset.'}), flush=True)
            # Caller reads exactly one line, then disconnects; no more stdout.
            while not server.closing and browser.poll() is None:
                server.handle_request()
                # Closing the last app window need not exit Chromium.
                if win not in run(['xwininfo', '-root', '-children']):
                    break
        finally:
            server.server_close()
            if browser is not None and browser.poll() is None:
                try:
                    os.killpg(browser.pid, signal.SIGTERM)
                except OSError:
                    pass
                try:
                    browser.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(browser.pid, signal.SIGKILL)
                    except OSError:
                        pass
                    try:
                        browser.wait(timeout=5)
                    except (subprocess.TimeoutExpired, OSError):
                        pass


def _reap_child(proc):
    if proc.poll() is None:
        try:
            proc.terminate()
        except OSError:
            pass
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
            except OSError:
                pass
            try:
                proc.wait(timeout=5)
            except (subprocess.TimeoutExpired, OSError):
                pass


def open_switcher(timeout=35):
    # This command runs from an installed path, never from the SSH stdin copy.
    proc = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), '--serve'],
                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            text=True, encoding='utf-8', errors='replace', start_new_session=True)
    lines = queue.Queue(maxsize=1)

    def read_line():
        try:
            lines.put(proc.stdout.readline())
        except Exception:
            lines.put('')

    line = ''
    try:
        threading.Thread(target=read_line, daemon=True).start()
        try:
            line = lines.get(timeout=timeout)
        except queue.Empty:
            raise PanelError('The headset switcher timed out while starting.')
    except BaseException:
        _reap_child(proc)
        raise
    finally:
        try:
            proc.stdout.close()
        except OSError:
            pass
    if not line:
        _reap_child(proc)
        raise PanelError('The headset switcher could not start.')
    try:
        result = json.loads(line)
    except ValueError:
        _reap_child(proc)
        raise PanelError('The headset switcher could not start.')
    if not isinstance(result, dict):
        _reap_child(proc)
        raise PanelError('The headset switcher could not start.')
    if 'error' in result:
        _reap_child(proc)
        if result.get('needs') in MissingPrerequisite.NEEDS:
            raise MissingPrerequisite(str(result['error']), result['needs'])
        raise PanelError(result['error'])
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--focus')
    parser.add_argument('--expected')
    parser.add_argument('--open', action='store_true')
    parser.add_argument('--serve', action='store_true')
    args = parser.parse_args()
    try:
        if args.serve:
            serve()
        else:
            result = open_switcher() if args.open else focus(args.focus, args.expected) if args.focus else state()
            print(json.dumps(result))
    except PanelChanged as e:
        print(json.dumps({'error': str(e), 'changed': True}), flush=True)
        return 1
    except (PanelError, OSError) as e:
        needs = {'needs': e.needs} if isinstance(e, MissingPrerequisite) else {}
        print(json.dumps({'error': str(e), **needs}), flush=True)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
