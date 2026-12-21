"""Offline checks for the controller-dockable view, its probes and output actions."""
import sandbox  # noqa: F401
import html
import http.client
import json
from pathlib import Path
import re
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from test_framey_textfield_browser import BROWSER, run_browser

UI = Path(__file__).resolve().parents[1] / 'ui'
sys.path.insert(0, str(UI))
import frame_status
import server


class GlanceEndpoint(unittest.TestCase):
    def test_relative_steps_are_fixed_and_local_only(self):
        with patch.object(server, 'ssh') as ssh:
            with patch.object(server, 'HEADSET_RUNTIME', False), self.assertRaises(server.Failure):
                server.set_volume({'step': -5})
            with patch.object(server, 'HEADSET_RUNTIME', True):
                for body in ({'step': 20}, {'step': '-5'}, {'step': -5, 'muted': True},
                             {'step': 5, 'level': 1}):
                    with self.assertRaises(server.Failure):
                        server.set_volume(body)
                ssh.assert_not_called()
                server.set_volume({'step': -5})
                ssh.assert_called_once_with('wpctl set-volume @DEFAULT_AUDIO_SINK@ 5%-')
                ssh.reset_mock()
                server.set_volume({'step': 5})
                ssh.assert_called_once_with('wpctl set-volume --limit 1.0 @DEFAULT_AUDIO_SINK@ 5%+')

    def test_local_only_authenticated_read_and_existing_volume_action(self):
        with server.LoopbackServer(('127.0.0.1', 0), server.Handler) as httpd, \
             patch.object(server, 'UI_KEY', 'fixture'), patch.object(server, 'ssh') as ssh, \
             patch.object(frame_status, 'run', return_value='Volume: 0.40 [MUTED]') as run, \
             patch.object(frame_status, 'battery', return_value=None) as battery:
            worker = threading.Thread(target=httpd.serve_forever, kwargs={'poll_interval': .01})
            worker.start()

            def request(path='/api/headset/glance', key='fixture', body=None):
                conn = http.client.HTTPConnection(*httpd.server_address, timeout=3)
                try:
                    conn.request('POST' if body else 'GET', path, json.dumps(body) if body else None,
                                 {'X-Frame-UI': key, 'Content-Type': 'application/json'})
                    response = conn.getresponse()
                    return response.status, response.read()
                finally:
                    conn.close()

            try:
                self.assertEqual(request('/headset-glance.js')[1], (UI / 'headset-glance.js').read_bytes())
                with patch.object(server, 'HEADSET_RUNTIME', False):
                    self.assertEqual(request()[0], 400)
                with patch.object(server, 'HEADSET_RUNTIME', True):
                    self.assertEqual(request(key='wrong')[0], 403)
                    battery.assert_not_called()
                    code, data = request()
                    self.assertEqual(code, 200)
                    self.assertEqual(json.loads(data), {'battery': None, 'volume': {'level': .4, 'muted': True}})
                    run.assert_called_once_with('wpctl', 'get-volume', '@DEFAULT_AUDIO_SINK@')
                    ssh.assert_not_called()
                    self.assertEqual(request('/api/volume', body={'level': .45})[0], 200)
                    ssh.assert_called_once_with('wpctl set-volume @DEFAULT_AUDIO_SINK@ 0.45')
            finally:
                httpd.shutdown()
                worker.join()

    def test_removing_gauge_never_substitutes_a_headphone_battery(self):
        gauge = '/sys/class/power_supply/max1720x_bat_7-36'
        phones = '/sys/class/power_supply/headphones'
        system = '/sys/class/power_supply/system'
        files = {gauge+'/type': 'Battery', gauge+'/capacity': '0', gauge+'/status': 'Charging',
                 phones+'/type': 'Battery', phones+'/capacity': '83', phones+'/scope': 'Device'}
        with patch.object(server, 'HEADSET_RUNTIME', True), patch.object(frame_status, 'run', return_value=''), \
             patch.object(frame_status.glob, 'glob', return_value=[phones, gauge, system]), \
             patch.object(frame_status, 'read', side_effect=files.get) as read:
            self.assertEqual(server.headset_glance(), {'battery': {'percent': 0, 'status': 'Charging'},
                                                       'volume': None})
            files[gauge+'/present'] = '0'
            self.assertIsNone(server.headset_glance()['battery'])
            del files[phones+'/scope']
            self.assertIsNone(server.headset_glance()['battery'])
            files.update({system+'/type': 'Battery', system+'/scope': 'System', system+'/capacity': '44'})
            self.assertEqual(server.headset_glance()['battery']['percent'], 44)
            self.assertNotIn(phones+'/capacity', [c.args[0] for c in read.call_args_list])
            files[gauge+'/present'] = '1'
            files[gauge+'/capacity'] = '102'
            self.assertIsNone(server.headset_glance()['battery']['percent'])
            files[gauge+'/capacity'] = '62'
            self.assertEqual(server.headset_glance()['battery']['percent'], 62)


@unittest.skipUnless(sys.platform.startswith('linux') and BROWSER, 'Linux Chrome/Chromium required')
class GlanceBrowser(unittest.TestCase):
    def test_opt_in_expiry_actions_close_and_recovery(self):
        page = (UI / 'headset.html').read_text(encoding='utf-8')
        self.assertIn('<script src="/headset-glance.js"></script>', page)
        page = page.split('refresh();refreshGames();')[0] + '</script>'
        page += '<script>' + (UI / 'headset-glance.js').read_text(encoding='utf-8') + '</script>'
        page += r'''<pre id="result">pending</pre><script>
        (async () => {
          const wait = ms => new Promise(resolve => setTimeout(resolve, ms));
          const check = (value, reason) => { if (!value) throw Error(reason); };
          const get = name => byId('glance' + name);
          const text = name => get(name).textContent;
          const click = async name => { get(name).click(); await wait(10); };
          const writes = [], good = {battery:{percent:62,status:'Charging'},volume:{level:.98,muted:false}};
          let reads = 0, sample = good, failWrite = false, release, unexpected = false;
          window.fetch = async (path, opts) => {
            if (opts.headers['X-Frame-UI'] !== 'fixture') unexpected = true;
            if (path === '/api/volume' && opts.method === 'POST') {
              const change = JSON.parse(opts.body);
              writes.push(change);
              if (!failWrite && change.step) {
                sample.volume.level = Math.max(0, Math.min(100, sample.volume.level*100 + change.step))/100;
              }
              return {ok:!failWrite, json:async () => ({})};
            }
            if (path !== '/api/headset/glance' || opts.method !== 'GET') unexpected = true;
            reads++;
            if (sample === 'hold') await new Promise(resolve => { release = resolve; });
            const data = sample;
            return {ok:!!data, json:async () => data};
          };
          try {
            await wait(3100);
            check(!reads && !writes.length && get('').hidden, 'started automatically');
            await click('Open');
            check(text('Charge')==='62%' && text('Power')==='Charging' && text('Level')==='98%', 'readings');
            check(!writes.length && reads===1 && !unexpected, 'opening changed state');
            const panel = get('');
            check(panel.scrollWidth<=panel.clientWidth && panel.scrollHeight<=panel.clientHeight, 'clipped');
            sample = {...good, volume:{level:.20, muted:false}};
            await click('Down');
            check(writes[0].step===-5 && !('level' in writes[0]) && text('Level')==='15%',
              'decrease after external volume change: '+JSON.stringify(writes[0]));
            sample = {...good, volume:{level:.98, muted:true}};
            await click('Up');
            check(writes[1].step===5 && get('Up').disabled && text('Mute')==='Unmute', 'clamp/readback');
            sample = {...good, volume:{level:.02, muted:false}};
            await click('Mute');
            check(writes[2].muted===false && text('Sound')==='Unmuted', 'unmute');
            failWrite = true;
            await click('Down');
            check(writes[3].step===-5 && get('Mute').disabled && text('Note').includes('unconfirmed'), 'failed write');
            sample = {battery:{percent:-1,status:'bad'},volume:{level:null,muted:false},headphones:{percent:83}};
            await wait(3050);
            check(text('Charge')==='—' && text('Level')==='—' && !panel.innerText.includes('83'), 'invalid data');
            await click('Mute');
            check(writes.length===4, 'wrote without audio');
            sample = good;
            get('Close').focus();
            await wait(3050);
            check(text('Level')==='98%' && document.activeElement===get('Close'), 'recovery took focus');
            sample = 'hold';
            await wait(6100);
            check(get('Mute').disabled && text('Charge')==='—', 'stale readings');
            await click('Close');
            check(panel.hidden && document.activeElement===get('Open'), 'close');
            sample = null;
            await click('Open');
            check(text('Level')==='—' && text('Note').includes('unavailable'), 'failed read');
            sample = good;
            release();
            await wait(10);
            check(text('Charge')==='—', 'closed session overwrote new one');
            await wait(3050);
            check(text('Charge')==='62%' && !get('Mute').disabled, 'fresh read');
            Object.defineProperty(document, 'hidden', {value:true, configurable:true});
            document.dispatchEvent(new Event('visibilitychange'));
            const paused = reads;
            await wait(3100);
            check(reads===paused && get('Mute').disabled && text('Level')==='—', 'hidden polling');
            delete document.hidden;
            document.dispatchEvent(new Event('visibilitychange'));
            await wait(10);
            check(reads===paused+1 && text('Level')==='98%', 'resume');
            window.dispatchEvent(new KeyboardEvent('keydown',{key:'Escape'}));
            const count = reads;
            await wait(3100);
            check(panel.hidden && count===reads && !unexpected && writes.length===4, 'still active');
            byId('result').textContent = 'passed';
          } catch (e) { byId('result').textContent = String(e); }
        })();
        </script></body></html>'''
        with tempfile.TemporaryDirectory() as home:
            fixture = Path(home) / 'panel.html'
            fixture.write_text(page, encoding='utf-8')
            result = run_browser([BROWSER, '--headless', '--disable-gpu', '--disable-background-networking',
                                  '--no-first-run', '--user-data-dir='+str(Path(home)/'profile'), '--dump-dom',
                                  '--window-size=1200,800', '--virtual-time-budget=32000', fixture.as_uri()+'#fixture'])
        self.assertEqual(result.returncode, 0, result.stderr[-1000:])
        outcome = re.search(r'<pre id="result">([^<]*)</pre>', result.stdout)
        self.assertIsNotNone(outcome)
        self.assertEqual(html.unescape(outcome[1]), 'passed')
