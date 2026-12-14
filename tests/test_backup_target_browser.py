"""Restore consent belongs to one connection, backup and selection."""
import sandbox  # noqa: F401
import html
from pathlib import Path
import re
import sys
import tempfile
import unittest

from test_framey_textfield_browser import BROWSER, run_browser


@unittest.skipUnless(sys.platform.startswith('linux') and BROWSER, 'Needs Linux Chrome or Chromium')
class BackupTargetBrowser(unittest.TestCase):
    def test_restore_destination(self):
        ui = Path(__file__).resolve().parents[1] / 'ui'
        source = (ui / 'index.html').read_text(encoding='utf-8')

        def block(start, end):
            pos = source.index(start)
            return source[pos:source.index(end, pos)]

        page = '<meta charset="utf-8"><pre id="result">pending</pre>'
        page += block('<button class="pill" id="conn"', '</select>') + '</select>'
        page += block('<section class="panel" id="backup"', '</section>').replace('id="backup" hidden', 'id="backup"') + '</section>'
        page += '<script>' + (ui / 'connection-ui.js').read_text(encoding='utf-8')
        page += block('function esc(', '\n') + '\n' + block('let devGen = 0;', 'async function act(')
        page += """
          const $ = id => document.getElementById(id), UI_KEY = 'fixture';
          const log = () => {}, toast = () => {}, act = (_, fn) => fn();
          const connUI = FrameConnectionUI.mount({startPolling:false, api:async () => ({devices:[]})});
          Object.defineProperty(connUI.shared, 'devGen', {get:()=>devGen, set:v=>devGen=v});
          const calls = [], issues = [], prompts = [];
          const receipt = {review:'one-review', name:'Copy', coverage:'partial', headset:{name:'Original'}, skipped:[{label:'Old',reason:'Missing'}]};
          const parts = [
            {id:'saves:12', label:'Puzzle', kind:'saves', status:'ok', replace:2},
            {id:'saves:13', label:'Racing', kind:'saves', status:'ok', replace:7},
            {id:'android:com.game', label:'Maze', kind:'android', status:'ok', replace:1},
            {id:'saves:14', label:'Lost', status:'damaged', reason:'Bad archive'}
          ];
          let holdPlan, duringConfirm;
          window.confirm = message => { prompts.push(message); return duringConfirm ? duringConfirm() : true; };
          window.fetch = async (path, opts) => {
            if (path.startsWith('/api/job?')) return {ok:true, json:async()=>({done:true,
              result:{message:'Finished',skipped:[{label:'Maze',reason:'App open'}]}})};
            if (path !== '/api/backup') throw Error(path);
            const body = JSON.parse(opts.body);
            calls.push({...body, target:opts.headers['X-Frame-Device']});
            let answer;
            if (body.action === 'list') answer = {backups:[{...receipt, parts:4}]};
            if (body.action === 'verify') answer = {...receipt, intact:1, parts:[{label:'Puzzle',status:'intact'}]};
            if (body.action === 'plan') answer = holdPlan ? await holdPlan : {...receipt, parts};
            if (body.action === 'restore') answer = {job:'fixture'};
            return {ok:true,json:async()=>answer};
          };
        """
        page += block('// ---- Backup and recovery kit', 'const SESSION_TEXT')
        page += """
          const panel = $('restorePlan');
          const verify = () => $('backupList').onclick({target:document.querySelector('[data-backup-verify]')});
          const review = () => panel.onclick({target:panel.querySelector('[data-backup-plan]')});
          const submit = () => panel.onclick({target:$('restoreStart')});
          const restores = () => calls.filter(c => c.action === 'restore');
          const check = (ok, why) => { if (!ok) issues.push(why); };
          function connect(id, generation, attempt=1, phase='connected') {
            connUI.onConnection({device:{id,name:'Frame '+id}, now:100, route_generation:generation,
              attempt, status_id:'session'+attempt, phase, stages:[], via:{kind:'lan'}});
          }
          async function run() {
            await loadBackups();
            connect('A',1,1,'failed');
            await verify();
            check(panel.textContent.includes('1 of 1') && panel.textContent.includes('Missing'), 'offline verify');
            connect('A',2);
            await review();
            connect('B',3);
            await Promise.resolve();
            if ($('restoreStart')) await submit();
            check(!restores().length && !prompts.length, 'A to B submitted '+JSON.stringify(restores()));
            check(!$('restoreStart') && /review/i.test(panel.textContent), 'missing recovery after switch');
            await review();
            check(calls.at(-1).action === 'plan' && calls.at(-1).target === 'B' && $('restoreStart'), 'fresh plan for B');
            const selector = $('devSel');
            selector.replaceChildren(new Option('Frame A','A'), new Option('Frame B','B'));
            selector.value = 'A';
            selector.dispatchEvent(new Event('change'));
            check(!$('restoreStart'), 'header switch still pending');
            await review();
            check(!$('restoreStart'), 'review with mismatched selector');
            selector.value = 'B';

            const invalid = async (change, why) => {
              await verify(); await review();
              if (!$('restoreStart')) throw Error('No initial plan for '+why);
              change();
              await Promise.resolve();
              check(!$('restoreStart') && !panel.querySelector('[data-restore-part]'), why);
            };
            await invalid(()=>{connect('A',4); connect('B',5)}, 'round trip');
            await invalid(()=>connect('B',6), 'same ID new route');
            await invalid(()=>connect('B',6,2), 'same route reconnect');
            await invalid(()=>connect('B',6,3,'connecting'), 'disconnect');
            connect('B',6,3);

            await verify();
            let release;
            holdPlan = new Promise(resolve=>release=resolve);
            const pending = review();
            holdPlan = null;
            connect('B',6,4);
            release({...receipt,parts});
            await pending;
            check(!$('restoreStart') && /review/i.test(panel.textContent), 'late plan after reconnect');

            await verify();
            holdPlan = new Promise(resolve=>release=resolve);
            const old = review();
            holdPlan = null;
            await verify(); await review();
            release({...receipt,parts:[]});
            await old;
            check(panel.querySelector('input:checked'), 'late plan replaced new review');
            duringConfirm = ()=>new Promise(resolve=>release=resolve);
            const confirming = submit();
            connect('A',7); connect('B',8);
            release(true);
            await confirming;
            check(!restores().length && !$('restoreStart'), 'connection changed during consent');
            await verify(); await review();
            duringConfirm = ()=>{ panel.querySelector('input').click(); return true; };
            await submit();
            check(!restores().length, 'selection changed during consent');

            await verify(); await review();
            duringConfirm = ()=>false;
            await submit();
            check(!restores().length && $('restoreStart'), 'cancel should keep the review');
            duringConfirm = null;
            await verify(); await review();
            check(panel.innerText.includes('Frame B') && panel.innerText.includes('Original'), 'unnamed review');
            const privateBox = panel.querySelector('[data-restore-part="android:com.game"]');
            check(!privateBox.checked && !privateBox.disabled, 'private app selected by default');
            privateBox.click();
            panel.querySelector('[data-restore-part="saves:13"]').click();
            check(/2 selected.*2 files.*1 .*folder/.test(panel.innerText), 'selection totals');
            for (const box of panel.querySelectorAll('input:checked')) box.click();
            check($('restoreStart').disabled, 'empty selection');
            for (const id of ['saves:12','android:com.game']) panel.querySelector('[data-restore-part="'+id+'"]').click();
            connect('B',8);
            let step = 0;
            duringConfirm = () => ++step === 1;
            await submit();
            check(step === 2 && !restores().length && $('restoreStart'), 'private cancel sent a restore');
            duringConfirm = null;
            await submit();
            const prompt = prompts.at(-2), restore = restores().at(-1);
            check(prompts.at(-1).includes('com.game') && prompts.at(-1).includes('Frame B'), 'private app consent');
            check(restore.review === 'one-review' && restore.privateParts.join() === 'android:com.game'
              && calls.filter(c=>c.action==='plan').at(-1).attempt === 'session1', 'missing review binding');
            check(['Frame B','Copy','Puzzle','Maze','2 files','private Android'].every(s=>prompt.includes(s))
              && prompt.includes('\\nPuzzle\\nMaze\\n') && !/Racing|Lost/.test(prompt) && /1 .*folder/.test(prompt), 'wrong consent '+prompt);
            check(restores().length === 1 && restore.target === 'B' && restore.confirm && restore.name === 'Copy'
              && restore.parts.join() === 'saves:12,android:com.game', 'wrong submission');
            check(panel.textContent.includes('App open') && !$('restoreStart'), 'missing partial result');
            $('result').textContent = issues.join(' | ') || 'passed';
          }
          run().catch(e=>$('result').textContent = issues.join(' | ')+' '+e.stack);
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
