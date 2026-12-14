"""Exercise the backup panel in an isolated browser with a synthetic API."""
import sandbox  # noqa: F401
import html
from pathlib import Path
import re
import sys
import tempfile
import unittest

from test_framey_textfield_browser import BROWSER, run_browser


@unittest.skipUnless(sys.platform.startswith('linux') and BROWSER, 'Needs Linux Chrome or Chromium')
class BackupBrowser(unittest.TestCase):
    def test_receipt_privacy_and_verify_before_restore(self):
        source = (Path(__file__).resolve().parents[1] / 'ui/index.html').read_text(encoding='utf-8')
        panel = source.index('<section class="panel" id="backup"')
        script = source.index('// ---- Backup and recovery kit')
        page = source[panel:source.index('</section>', panel) + len('</section>')].replace('id="backup" hidden', 'id="backup"')
        page += '''<pre id="result">pending</pre><script>
          const $ = id => document.getElementById(id);
          const devGen = 0, connUI = {link:{s:{local:true, phase:'connected'}}};
          const receipt = {name:'fixture', parts:2, coverage:'partial', saved:[{label:'Game', files:1}],
            skipped:[{label:'Game', path:'<missing>.sav', reason:'Retry'}], unknown:[{label:'App', reason:'Unavailable'}]};
          const calls = [];
          let warning = '', damaged = false, onlyIntact = true;
          window.confirm = message => { warning = message; return false; };
          const log = () => {}, toast = () => {}, act = (label, work) => work();
          const api = async (path, body) => {
            calls.push(body.action);
            if (body.action === 'preview') return {parts:[], android:[], excluded:[], unknown:[{label:'Steam', path:'userdata', reason:'Check access'}]};
            if (body.action === 'list') return {backups:[receipt, {name:'empty', parts:0, coverage:'empty'}]};
            if (body.action === 'verify' && onlyIntact) return {...receipt, intact:1, parts:[{label:'Game', status:'intact'}],
              unknown:[{label:'Game', reason:'File count differs from the receipt'}]};
            if (body.action === 'verify') return {...receipt, intact:damaged ? 0 : 1, parts:[
              {label:'Game', status:damaged ? 'damaged' : 'intact'}, {label:'Lost', status:'damaged', reason:'Checksum mismatch'}]};
            if (body.action === 'plan') return {...receipt, parts:[
              {id:'saves:linux', label:'Game', status:'ok'}, {id:'saves:1', label:'Lost', status:'damaged'}]};
            throw Error(body.action);
          };
        '''
        page += source[source.index('function esc('):source.index('\n', source.index('function esc('))] + '\n'
        page += source[script:source.index('const SESSION_TEXT', script)]
        page += '''
          async function check() {
            if (backupKinds().join() !== 'saves,settings') throw Error('Android on by default');
            document.querySelector('[value="android"]').click();
            $('backupStart').click();
            if (!warning.includes('unencrypted') || !warning.includes('sign-ins') || calls.length) throw Error('consent');
            await $('backupPreview').onclick({currentTarget:$('backupPreview')});
            const estimate = $('backupSummary').textContent;
            if (!/estimate/i.test(estimate) || !/check access/i.test(estimate) || !/receipt/i.test(estimate)) throw Error('preview');
            await loadBackups();
            const list = $('backupList');
            if (!['Partial copy','<missing>.sav','Unavailable','Nothing saved'].every(value => list.innerText.includes(value) || list.textContent.includes(value))) throw Error('receipt');
            if (list.querySelector('missing') || list.querySelectorAll('button').length !== 1) throw Error('empty or unsafe receipt');
            const verify = list.querySelector('[data-backup-verify]');
            verify.click(); await Promise.resolve();
            const plan = $('restorePlan');
            if (!plan.textContent.includes('1 of 1') || !plan.querySelector('details').open || !/before resetting/i.test(plan.textContent)) throw Error('partial warning');
            if (!plan.textContent.includes('File count differs') || /contents match/i.test(plan.textContent)) throw Error('misleading verification');
            onlyIntact = false;
            verify.click(); await Promise.resolve();
            if (!plan.textContent.includes('1 of 2') || !plan.textContent.includes('does not test recovery') || $('restoreStart')) throw Error('verification');
            plan.querySelector('[data-backup-plan]').click(); await Promise.resolve();
            if (!plan.querySelector('[data-restore-part="saves:1"]').disabled || !$('restoreStart')) throw Error('restore choices');
            damaged = true;
            verify.click(); await Promise.resolve();
            if (plan.querySelector('[data-backup-plan], #restoreStart') || !plan.textContent.includes('0 of 2')) throw Error('damaged copy');
            $('result').textContent = calls.join();
          }
          check().catch(error => $('result').textContent = error.message);
        </script>'''
        with tempfile.TemporaryDirectory() as folder:
            document = Path(folder) / 'fixture.html'
            document.write_text('<meta charset="utf-8">' + page, encoding='utf-8')
            run = run_browser([BROWSER, '--headless', '--disable-gpu', '--no-first-run', '--disable-background-networking',
                               '--user-data-dir=' + str(Path(folder) / 'profile'), '--dump-dom', document.as_uri()])
        self.assertEqual(run.returncode, 0, run.stderr[-2000:])
        result = re.search(r'<pre id="result">([^<]*)</pre>', run.stdout)
        self.assertIsNotNone(result, run.stderr[-2000:])
        self.assertEqual(html.unescape(result.group(1)), 'preview,list,verify,verify,plan,verify')
