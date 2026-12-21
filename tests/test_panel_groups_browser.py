"""Exercise the shipped companion controls without a headset or private panels."""
import sandbox  # noqa: F401
import html
from pathlib import Path
import re
import sys
import tempfile
import unittest

from test_framey_textfield_browser import BROWSER, run_browser


@unittest.skipUnless(sys.platform.startswith('linux') and BROWSER, 'Needs Linux Chrome or Chromium')
class PanelGroupBrowser(unittest.TestCase):
    def test_select_save_reconnect_and_reopen(self):
        ui = Path(__file__).resolve().parents[1] / 'ui'
        source = (ui / 'index.html').read_text(encoding='utf-8')

        def block(start, end):
            pos = source.index(start)
            return source[pos:source.index(end, pos)]

        page = '<meta charset="utf-8"><pre id="result">pending</pre>'
        page += block('<section class="panel" id="panels"', '</section>') + '</section><script>'
        for module in ('connection-ui.js', 'panel-groups.js'):
            page += (ui / module).read_text(encoding='utf-8') + '\n'
        page += block('function esc(', '\n') + '\n' + block('let devGen = 0;', 'async function act(')
        page += """
          const $ = id => document.getElementById(id), UI_KEY = "fixture";
          const one = selector => $("panelList").querySelector(selector);
          const check = (ok, reason) => { if (!ok) throw Error(reason); };
          const tick = () => new Promise(resolve => setTimeout(resolve, 1));
          const desktop = {key:"valve.steam.desktopgame.0", title:"Gamescope", revision:"1"};
          const chat = {key:"valve.steam.desktopgame.42", title:"Discord <img>", revision:"2"};
          const viewer = {key:"valve.steam.desktopgame.2001000012", title:"Screen"};
          const actions = [], saved = {}, group = "Couch <img>";
          let panels = [desktop, chat, viewer];
          window.connDevice = "a";
          window.fetch = async (path, opts) => {
            const b = JSON.parse(opts.body);
            check(opts.headers["X-Frame-Device"] === "a" && b.groups, "device guard");
            if (b.action !== "list") actions.push(b);
            if (b.action === "saveGroup") saved[b.name] = b.keys;
            if (b.action === "deleteGroup") delete saved[b.name];
            return {ok:true,json:async()=>({groups:saved, panels, message:"Requested"})};
          };
        """
        page += block('let panelSeq = 0;', '// ---- Read-only power observation')
        page += """
          const conn = FrameConnectionUI.mount({bind:false, startPolling:false, location:{hash:"#panels"},
            hooks:{loadPanelSwitcher,clearPanelSwitcher}});
          async function run() {
            conn.showPage(); await tick();
            one("[data-new]").click();
            check(!one("img") && document.querySelectorAll("#panelList label").length===2, "source eligibility");
            const input = one("input[type=text]");
            input.value = group;
            document.querySelectorAll("#panelList label").forEach(el=>el.click());
            check(!one("[type=submit]").disabled, "save disabled");
            one("[type=submit]").click(); await tick();
            check(saved[group].join() === [desktop.key,chat.key].join(), "wrong selection");
            check(one("select").value===group && !one("img"), "name or title markup");
            conn.setOnline(false);
            check(!one("button") && !$("panelList").textContent.includes("Discord"), "stale controls");
            panels = [desktop, {...chat,key:"valve.steam.desktopgame.9"}];
            conn.setOnline(true); await tick();
            check(one("[data-reopen]:disabled") && $("panelList").innerText.includes("1 of 2"), "missing match");
            check(!$("panelList").textContent.includes("Discord"), "fell back to a title");
            panels = [{...chat,title:"Chat",revision:"3"},desktop];
            await loadPanelSwitcher();
            check(actions.length===1, "automatic focus");
            one('[data-reopen$=".42"]').click(); await tick();
            check(actions.length===2 && actions[1].action==="reopen" && actions[1].key===chat.key
              && actions[1].revision==="3", "wrong target");
            const choose = async value => {
              const pick = one("select"); pick.value = value;
              pick.dispatchEvent(new Event("change")); await tick();
            };
            await choose(""); await choose(group);
            check(actions.length===2, "select should not steal focus");
            window.confirm = () => true;
            one("[data-delete]").click(); await tick();
            check(!one("[data-reopen]") && !saved[group] && one("[data-panel]"), "delete");
            $("result").textContent = "passed";
          }
          run().catch(e=>$("result").textContent = e.stack);
        </script>"""
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'fixture.html'
            path.write_text(page, encoding='utf-8')
            run = run_browser([BROWSER, '--headless', '--disable-gpu', '--no-first-run', '--disable-background-networking',
                               '--user-data-dir=' + str(Path(folder) / 'profile'), '--virtual-time-budget=12000',
                               '--dump-dom', path.as_uri()])
        self.assertEqual(run.returncode, 0, run.stderr[-2000:])
        result = re.search(r'<pre id="result">([^<]*)</pre>', run.stdout)
        self.assertIsNotNone(result, run.stderr[-2000:])
        self.assertEqual(html.unescape(result.group(1)), 'passed')
