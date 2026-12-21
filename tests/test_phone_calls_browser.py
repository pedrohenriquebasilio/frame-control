"""Exercise the shipped panel controls offline, with a simulated loopback API."""
import sandbox  # noqa: F401
import html
from pathlib import Path
import re
import sys
import tempfile
import unittest

from test_framey_textfield_browser import BROWSER, run_browser

UI = Path(__file__).resolve().parents[1]/'ui'


@unittest.skipUnless(sys.platform.startswith('linux') and BROWSER, 'Linux Chrome/Chromium required')
class CallPanel(unittest.TestCase):
    def test_opt_in_incoming_controls_audio_and_teardown(self):
        self.exercise_calls(glance=False)

    def test_glance_keeps_call_controls_reachable_after_answer(self):
        self.exercise_calls(glance=True)

    def exercise_calls(self, glance):
        page = (UI/'headset.html').read_text()
        self.assertIn('<script src="/phone-calls.js"></script>', page)
        page = page.split('refresh();refreshGames();')[0] + '</script>'
        page = page.replace('<head>', """<head><meta http-equiv="Content-Security-Policy"
            content="default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'">""", 1)
        page += '<script>const glance = ' + ('true' if glance else 'false') + ';</script>'
        page += '<script>' + (UI/'headset-glance.js').read_text() + '</script>'
        page += r'''<pre id="result">pending</pre><script>
        const actions = [];
        let nextState = 'ready', route = 'available';
        window.fetch = async (path, opts) => {
          if (path === '/api/headset/glance') return {ok:true, json:async () => ({})};
          const {action, session, token} = JSON.parse(opts.body);
          if (path !== '/api/headset/calls' || opts.headers['X-Frame-UI'] !== 'test-key'
              || (action !== 'enable' && session !== 'enabled')) throw Error('bad request');
          actions.push(action);
          const data = {state:nextState, session:'enabled', token:'single', audio:route};
          if (action === 'disable') return {ok:true, json:async () => ({state:'off'})};
          if (action !== 'enable' && action !== 'status') {
            if (token !== 'single') throw Error('missing call token');
            data.state = 'requested';
          }
          return {ok:true, json:async () => data};
        };
        </script><script>''' + (UI/'phone-calls.js').read_text() + r'''</script><script>
        (async () => {
          const wait = ms => new Promise(resolve => setTimeout(resolve, ms));
          const visible = id => byId('call'+id).getBoundingClientRect().height > 0;
          const check = (ok, reason) => { if (!ok) throw Error(reason); };
          const click = async id => {
            check(visible(id) && !byId('call'+id).disabled, 'missing '+id);
            byId('call'+id).click();
            await wait(5);
          };
          try {
            await wait(1600);
            check(!actions.length && !visible('Answer'), 'started without opt-in');
            await click('Enable');
            const phonePanel = byId('phonePanel');
            if (glance) byId('glanceOpen').click();
            else phonePanel.showModal();
            nextState = 'incoming';
            window.scrollTo(0, document.body.scrollHeight);
            await wait(1600);
            check(visible('Decline') && !visible('Hangup') && byId('callStatus').textContent === 'Incoming call'
              && getComputedStyle(byId('calls')).position === 'fixed', 'incoming indicator');
            const reachable = id => {
              const b = byId(id).getBoundingClientRect();
              return document.elementFromPoint(b.x+b.width/2, b.y+b.height/2) === byId(id);
            };
            check(reachable('callAnswer') && reachable('callDecline'), 'phone screen obscures incoming call');
            await click('Decline');
            await wait(650);
            nextState = 'active';
            await click('Answer');
            check(!visible('Answer') && !visible('Hangup'), 'premature confirmation');
            check(reachable('callStatus') && byId('callStatus').textContent==='Waiting for the phone…',
              'answer request hidden');
            await wait(650);
            check(reachable('callHangup') && reachable('callAudio'), 'active call controls hidden');
            if (glance) check(getComputedStyle(byId('glanceMute')).visibility==='hidden',
              'covered volume controls still interactive');
            route = 'linked';
            await click('Audio');
            await wait(650);
            check(!visible('Audio') && byId('callStatus').textContent.includes('speakers connected'), 'audio status');
            check(reachable('callHangup'), 'phone screen obscures hangup');
            if (!glance) phonePanel.close();
            await wait(5);
            check(!phonePanel.contains(byId('calls')), 'call controls left inside closed dialog');
            nextState = 'ready';
            await click('Hangup');
            await wait(650);
            if (glance) {
              check(!visible('Status') && reachable('glanceMute'), 'glance did not recover');
              byId('glanceClose').click();
            }
            await click('Disable');
            const count = actions.length;
            await wait(1600);
            check(actions.length === count && visible('Enable') && !visible('Hangup'), 'still polling');
            await click('Enable');
            window.dispatchEvent(new Event('pagehide'));
            check(actions.filter(a=>a!=='status').join(',') ===
              'enable,decline,answer,audio,hangup,disable,enable,disable', actions.join(','));
            byId('result').textContent = 'passed';
          } catch(e) { byId('result').textContent = String(e); }
        })();
        </script></body></html>'''
        with tempfile.TemporaryDirectory() as home:
            fixture = Path(home)/'panel.html'
            fixture.write_text(page, encoding='utf-8')
            result = run_browser([BROWSER, '--headless', '--disable-gpu', '--disable-background-networking',
                                  '--no-first-run', '--user-data-dir='+str(Path(home)/'profile'), '--dump-dom',
                                  '--window-size=1200,800', '--virtual-time-budget=10000', fixture.as_uri()+'#test-key'])
        self.assertEqual(result.returncode, 0, result.stderr[-1000:])
        outcome = re.search(r'<pre id="result">([^<]*)</pre>', result.stdout)
        self.assertIsNotNone(outcome)
        self.assertEqual(html.unescape(outcome[1]), 'passed')
