"""Run the shipped desktop recovery controls in Chrome with synthetic headset responses."""
import sandbox  # noqa: F401
from pathlib import Path
import re
import sys
import tempfile
import unittest

from test_framey_textfield_browser import BROWSER, run_browser


def fixture():
    source = (Path(__file__).resolve().parents[1] / 'ui/index.html').read_text(encoding='utf-8')

    def block(start, end):
        pos = source.index(start)
        return source[pos:source.index(end, pos)]

    panel = block('<section class="panel" id="backup"', '</section>').replace('id="backup" hidden', 'id="backup"')
    return '<meta charset="utf-8">' + panel + '''</section><pre id="result">pending</pre>
    <script>
    const $ = id => document.getElementById(id);
    const devGen = 1, connUI = {link:{s:{phase:'connected',status_id:'first',device:{id:'a',name:'Living room'}}}};
    window.connDevice = 'a';
    const game = {mode:'game', configured:'gamescope-wayland.desktop', can_preview:true};
    const desktop = {mode:'desktop', configured:'plasmawayland.desktop', selector:'steamosctl'};
    const preview = {...game, can_preview:false, preview:{id:'a'.repeat(32),seconds:170}};
    let state = game, consent = true;
    const calls = [];
    window.confirm = () => consent;
    const api = async (path, body, device) => {
      calls.push({...body, device});
      if (path !== '/api/backup' || device !== 'a') throw Error('wrong destination');
      if (body.action === 'session') return state;
      if (!body.confirm || body.attempt !== 'first') throw Error('missing confirmation or attempt');
      if (body.action === 'desktop-preview') return state = preview;
      if (body.action === 'desktop-revert' && body.preview === preview.preview.id) return state = game;
      if (body.action === 'gamemode') {state = {...game, configured:desktop.configured}; return {message:'Switch requested'};}
      throw Error('unexpected request');
    };
    ''' + block('// ---- Backup and recovery kit', '// ---- Mac in the headset:')


@unittest.skipUnless(sys.platform.startswith('linux') and BROWSER, 'Needs Linux Chrome or Chromium')
class DesktopRecoveryBrowser(unittest.TestCase):
    def test_preview_and_recovery(self):
        page = fixture() + '''
        const check = () => $('sessionCheck').onclick();
        const boot = () => $('sessionBoot').textContent;
        const mode = () => $('sessionState').textContent;
        function expect(ok, message) { if (!ok) throw Error(message); }
        async function exercise() {
          await check();
          expect(!sessionPreview.disabled && /Game Mode/.test(boot()), 'not ready');
          consent = false;
          await sessionPreview.onclick();
          expect(calls.length === 1, 'cancel launched preview');
          consent = true;
          await sessionPreview.onclick();
          expect(!sessionRevert.hidden && /170s/.test(sessionTimer.textContent), 'no timer');
          connUI.link.s.phase = 'failed';
          backupConnection();
          expect(sessionRevert.hidden && !boot() && !sessionTimer.textContent, 'old preview survived disconnect');
          connUI.link.s.phase = 'connected';
          await check();
          expect(!sessionRevert.hidden, 'cannot recover preview after reconnect');
          await sessionRevert.onclick();
          expect(sessionRevert.hidden && !sessionPreview.disabled && state === game, 'manual revert');
          let tick, recheck;
          window.setInterval = fn => { tick = fn; };
          window.setTimeout = fn => { recheck = fn; };
          await sessionPreview.onclick();
          state = game;
          const start = Date.now();
          Date.now = () => start + 180000;
          tick();
          expect(sessionRevert.hidden && /Time up/.test(sessionTimer.textContent), 'stale close at expiry');
          recheck();
          await Promise.resolve();
          expect(sessionRevert.hidden && !sessionTimer.textContent, 'expired preview');
          state = {...game, can_preview:false, nested_desktop:true};
          await check();
          expect(/dashboard/.test(mode()) && sessionPreview.disabled && sessionGame.disabled, 'ordinary panel');
          state = {...desktop, selector:null};
          await check();
          expect(sessionGame.disabled && /recovery steps/.test(mode()), 'no switch command');
          state = {mode:'unknown', configured:'unrecognized.desktop'};
          await check();
          expect(sessionGame.disabled && sessionPreview.disabled && /Unknown/.test(boot()), 'uncertain state');
          state = {...desktop, configured:'plasma-steamos-wayland-oneshot.desktop'};
          await check();
          expect(/one login/.test(boot()), 'one-shot startup');
          state = desktop;
          await check();
          expect(!sessionGame.disabled && /Desktop Mode/.test(boot()), 'missing return');
          await sessionGame.onclick();
          expect(/Check again/.test(mode()) && !boot(), 'claimed a successful switch');
          await check();
          expect(/Game Mode/.test(mode()) && /Desktop Mode/.test(boot()), 'confused session with startup');
          const count = calls.length;
          window.confirm = () => { connUI.link.s.status_id = 'second'; return true; };
          await sessionPreview.onclick();
          expect(calls.length === count, 'reconnected during consent');
          $('result').textContent = 'pass';
        }
        exercise().catch(error => $('result').textContent = error.message);
        </script>'''
        with tempfile.TemporaryDirectory() as folder:
            document = Path(folder) / 'fixture.html'
            document.write_text(page, encoding='utf-8')
            run = run_browser([BROWSER, '--headless', '--disable-gpu', '--no-first-run', '--disable-background-networking',
                               '--user-data-dir=' + str(Path(folder) / 'profile'), '--dump-dom', document.as_uri()])
        self.assertEqual(run.returncode, 0, run.stderr[-2000:])
        result = re.search(r'<pre id="result">([^<]*)</pre>', run.stdout)
        self.assertIsNotNone(result, run.stderr[-2000:])
        self.assertEqual(result.group(1), 'pass')
