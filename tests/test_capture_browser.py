"""Exercise the shipped capture controls with generated pixels and a delayed recorder."""
import sandbox  # noqa: F401
import html
from pathlib import Path
import re
import sys
import tempfile
import unittest

from test_framey_textfield_browser import BROWSER, run_browser

UI = Path(__file__).resolve().parents[1] / 'ui'


@unittest.skipUnless(sys.platform.startswith('linux') and BROWSER, 'Linux Chrome/Chromium required')
class CaptureBrowser(unittest.TestCase):
    def check_page(self, page, script):
        page += '''<pre id="result">pending</pre><script>
        // Let image decode and PNG encoding finish before virtual time jumps to the deadline.
        const tick=setInterval(()=>{},1);
        const check=(ok, reason)=>{if(!ok)throw Error(reason)};
        (async()=>{''' + script + '''})().then(()=>document.getElementById('result').textContent='passed',
            e=>document.getElementById('result').textContent=String(e)).finally(()=>clearInterval(tick));
        </script>'''
        with tempfile.TemporaryDirectory() as home:
            fixture = Path(home) / 'test.html'
            fixture.write_text(page, encoding='utf-8')
            result = run_browser([BROWSER, '--headless', '--disable-gpu', '--disable-background-networking',
                                  '--no-first-run', '--user-data-dir='+str(Path(home)/'profile'), '--dump-dom',
                                  '--window-size=1100,900', '--virtual-time-budget=60000', fixture.as_uri()+'#test'])
        self.assertEqual(result.returncode, 0, result.stderr[-1000:])
        outcome = re.search(r'<pre id="result">([^<]*)</pre>', result.stdout)
        self.assertIsNotNone(outcome)
        self.assertEqual(html.unescape(outcome[1]), 'passed')

    def test_original_and_crop_exports(self):
        index = (UI / 'index.html').read_text(encoding='utf-8')
        page = index[index.index('<div class="page" data-page="capture">'):index.index('<div class="page" data-page="games">')]
        self.check_page('<!doctype html><meta charset="utf-8">'+page+'<script>' +
                        (UI / 'capture-ui.js').read_text(encoding='utf-8')+'</script>', r'''
        const el=id=>document.getElementById(id), canvas=el('canvas');
        const source=document.createElement('canvas');
        source.width=160; source.height=100;
        const ctx=source.getContext('2d');
        ctx.fillStyle='red'; ctx.fillRect(0,0,80,100);
        ctx.fillStyle='blue'; ctx.fillRect(80,0,80,100);
        ctx.fillStyle='lime'; ctx.fillRect(159,99,1,1);
        const png=await new Promise(resolve=>source.toBlob(resolve));
        let saved, fail=true;
        const ui=FrameCaptureUI.mount({startPolling:false,shared:{state:{games:[{appid:620,name:'Portal 2'}]}},
          savesToDevice:()=>true,saveToDevice:files=>saved(files[0]),
          fetch:async url=>{
            if(fail)throw Error('offline');
            check(url==='/api/screenshot?view=headset'||url==='/api/shots/image?id=1%2F620%2Fshot.png',url);
            return {ok:true,blob:async()=>png,headers:new Headers({'X-Capture-Source':'steamvr'})};
          }});
        const save=()=>new Promise(resolve=>{saved=resolve;el('saveBtn').click()});
        const crop=mode=>document.querySelector('[data-eye="'+mode+'"]').click();
        await el('testCapture').onclick();
        check(el('saveBtn').disabled&&!el('testCapture').disabled,'failed test left a stale save');
        fail=false;
        await el('testCapture').onclick();
        check(!el('eyeSeg').hidden&&canvas.width===160&&canvas.height===100,'both eyes by default');
        check((await save()).blob===png,'original bytes');
        crop('right');
        const right=await save(), bitmap=await createImageBitmap(right.blob);
        check(bitmap.width===80&&bitmap.height===100&&right.name.endsWith('-right.png'),'right dimensions');
        ctx.drawImage(bitmap,0,0);
        check(ctx.getImageData(79,99,1,1).data.join()==='0,255,0,255','last pixel lost');
        check(ctx.getImageData(0,0,1,1).data.join()==='0,0,255,255','wrong eye');
        crop('left');
        check(canvas.getContext('2d').getImageData(0,0,1,1).data[0]===255,'left eye');
        crop('both');
        check((await save()).blob===png,'reset original');
        await ui.openShot({id:'1/620/shot.png',file:'shot.png',appid:'620',time:1});
        crop('wide');
        check(el('srcBadge').textContent.includes('Portal 2'),'game attribution');
        check(canvas.height===90&&canvas.width===160&&(await save()).name==='shot-wide.png','crop preview');
        crop('both');
        check((await save()).blob===png,'library original');
        ui.clearViewerState();
        check(el('eyeSeg').hidden&&el('saveBtn').disabled,'reset');
        ''')

    def test_dashboard_dispatches_before_suspension(self):
        page = (UI / 'headset.html').read_text(encoding='utf-8').split('refresh();refreshGames();')[0]
        self.check_page(page + '</script>', r'''
        let state='idle',complete;
        const actions=[];
        window.fetch=async (path,opts)=>{
          check(path==='/api/record','unexpected request');
          if(opts.body){
            actions.push(JSON.parse(opts.body).action);
            check(opts.keepalive,'request could be lost on page exit');
            await new Promise(resolve=>complete=resolve);
          }
          return {ok:true,json:async()=>({state,audio:true})};
        };
        await refreshRecord();
        const pending=byId('record').onclick();
        window.dispatchEvent(new Event('pagehide'));
        check(actions.join()==='start'&&complete,'delayed until another UI turn');
        check(byId('record').disabled&&!byId('recordStatus').textContent.includes('Recording'),'early success');
        state='recording';complete();await pending;
        check(byId('record').textContent==='Stop recording'&&!byId('record').disabled,'no stop');
        const stopping=byId('record').onclick();
        check(actions.join()==='start,stop','wrong action');
        state='saving';complete();await stopping;
        check(byId('record').disabled,'busy');
        state='failed';await refreshRecord();
        check(!byId('record').disabled&&byId('record').textContent==='Start recording','retry');
        ''')
