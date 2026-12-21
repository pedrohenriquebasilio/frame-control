"""Exercise the shared VR tools panel, status request and connection updates offline."""
import sandbox  # noqa: F401
import html
from pathlib import Path
import re
import sys
import tempfile
import unittest

from test_framey_textfield_browser import BROWSER, run_browser


@unittest.skipUnless(sys.platform.startswith('linux') and BROWSER, 'Needs Linux Chrome or Chromium')
class CompareViews(unittest.TestCase):
    def test_samples_belong_to_one_setup(self):
        ui = Path(__file__).resolve().parents[1] / 'ui'
        source = (ui / 'index.html').read_text(encoding='utf-8')

        def block(start, end):
            pos = source.index(start)
            return source[pos:source.index(end, pos)]

        page = '<meta charset="utf-8"><pre id="result">pending</pre><select id="devSel"></select>'
        page += block('<section class="panel" id="vrTools"', '</section>') + '</section>'
        page += '<script>' + (ui / 'connection-ui.js').read_text(encoding='utf-8')
        page += block('let devGen = 0;', '// What a panel shows')
        page += """
          const $ = id => document.getElementById(id), HOST = {}, UI_KEY = 'fixture';
          const connUI = FrameConnectionUI.mount({startPolling:false, api:async () => ({devices:[]})});
          Object.defineProperty(connUI.shared, 'devGen', {get:()=>devGen, set:v=>devGen=v});
          const connect = (id, generation, attempt) => connUI.onConnection({
            device:{id, name:id}, now:100, route_generation:generation, status_id:attempt,
            phase:'connected', stages:[], via:{kind:'lan'}});
          const calls = [];
          let answer;
          window.fetch = async (path, opts) => {
            calls.push([path, opts]);
            const data = await answer;
            return {ok:true, json:async()=>data};
          };
        """
        page += (ui / 'vr-compare.js').read_text(encoding='utf-8')
        page += block('window.frameVrComparison =', '</script>')
        page += """
          const check = (ok, message) => { if (!ok) throw Error(message); };
          const result = () => $('vrResult').textContent;
          const table = () => $('vrReadings').textContent;
          const values = row => [...$('vrReadings').rows[row].cells].slice(1).map(c=>c.textContent).join('/');
          const sample = ms => ({hostname:'Frame', ip:'192.0.2.1', time:1730000000,
            performance:{frameMs:ms, gpuMs:4, compositorFps:90, appFps:null}});
          const read = (view, ms, status_id='one') => {
            answer = {sample:sample(ms), status_id};
            return $('vr'+view).onclick();
          };
          async function run() {
            connect('A',1,'one');
            $('vrRoute').value = 'Wi-Fi';
            $('vrRoute').onchange();
            check($('vrGame').disabled && !calls.length, 'missing host');
            $('vrHost').value = 'fixture PC';
            $('vrHost').oninput();
            await read('Desktop',16);
            check(values(1)==='—/—/16.00' && values(6)==='—/—/—', 'desktop without game');
            await read('Game',11);
            await read('Dashboard',23);
            check(values(1)==='11.00/23.00/16.00' && values(6)==='0.00/+12.00/+5.00', 'comparison');
            check($('vrCompare').textContent.includes('leave game quality unchanged'), 'menu-only guidance');
            check(calls.length===3 && calls.every(([path,opts]) => path==='/api/status' && !opts.method &&
              !opts.body && opts.headers['X-Frame-Device']==='A' && opts.headers['X-Frame-Attempt']==='one'),
              'expected one pinned GET per sample');
            answer = {sample:{...sample(null), performance:{frameMs:0, appFps:-1, gpuMs:Infinity,
              compositorCpuMs:'10', compositorFps:NaN}}, status_id:'one'};
            await $('vrDashboard').onclick();
            check(values(1)==='11.00/N/A/16.00' && values(6)==='0.00/—/+5.00' &&
              values(3)==='4.00/N/A/4.00' && /unavailable/.test(result()), 'unsupported values');
            answer = Promise.reject(Error('offline'));
            await $('vrDesktop').onclick();
            check(!table().includes('16.00') && /try again/.test(result()), 'failed resample');
            await read('Desktop',14);
            check(values(1)==='11.00/N/A/14.00', 'retry');
            let release;
            answer = new Promise(resolve=>release=resolve);
            const old = $('vrGame').onclick();
            check($('vrDesktop').disabled, 'overlap');
            $('vrReset').click();
            await read('Game',12);
            release({sample:sample(99), status_id:'one'});
            await old;
            check(values(1)==='12.00/—/—', 'late read after reset');
            $('vrHost').value = 'new PC';
            $('vrHost').oninput();
            check(!table().includes('12.00'), 'host change');
            await read('Game',12);
            $('vrRoute').value = 'local';
            $('vrRoute').onchange();
            check(!table().includes('12.00'), 'route change');
            await read('Game',12);
            answer = new Promise(resolve=>release=resolve);
            const late = $('vrDesktop').onclick();
            connect('A',1,'two');
            release({sample:sample(91), status_id:'one'});
            await late;
            check(values(1)==='—/—/—', 'same headset reconnect during a read');
            await read('Game',10,'two');
            connect('B',2,'three');
            check(!table().includes('10.00'), 'headset change');
            await read('Game',13,'two');
            check(!table().includes('13.00') && /changed/.test(result()), 'wrong attempt');
            answer = {stale:true};
            await $('vrGame').onclick();
            check(/changed/.test(result()), 'stale route');
            HOST.mobile = true;
            answer = sample(15);
            await $('vrGame').onclick();
            check(values(1)==='15.00/—/—' && !calls.at(-1)[1].headers['X-Frame-Attempt'], 'local Frame');
            answer = {...sample(15), ip:'192.0.2.2'};
            await $('vrDesktop').onclick();
            check(!table().includes('15.00') && /network changed/.test(result()), 'network change');
            await $('vrDesktop').onclick();
            check(values(1)==='—/—/15.00', 'fresh comparison on new network');
          }
          run().then(()=>$('result').textContent='passed', e=>$('result').textContent=e.stack);
        </script>"""
        with tempfile.TemporaryDirectory() as folder:
            document = Path(folder) / 'fixture.html'
            document.write_text(page, encoding='utf-8')
            run = run_browser([BROWSER, '--headless', '--disable-gpu', '--no-first-run', '--disable-background-networking',
                               '--user-data-dir=' + str(Path(folder) / 'profile'), '--virtual-time-budget=12000',
                               '--dump-dom', document.as_uri()])
        self.assertEqual(run.returncode, 0, run.stderr[-2000:])
        result = re.search(r'<pre id="result">([^<]*)</pre>', run.stdout)
        self.assertIsNotNone(result, run.stderr[-2000:])
        self.assertEqual(html.unescape(result.group(1)), 'passed')
