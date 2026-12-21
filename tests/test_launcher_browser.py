"""Launcher UI, disposable data only."""
import sandbox  # noqa: F401
from pathlib import Path
import sys
import tempfile
import unittest

from test_framey_textfield_browser import BROWSER, run_browser


@unittest.skipUnless(sys.platform.startswith('linux') and BROWSER, 'Needs Linux Chrome or Chromium')
class LauncherBrowser(unittest.TestCase):
    def test_menu_checks_and_stale_device(self):
        ui = Path(__file__).resolve().parents[1] / 'ui'
        source = (ui / 'index.html').read_text(encoding='utf-8')
        start = source.index('<section class="panel" id="apps">')
        page = '<meta charset="utf-8"><pre id="result">pending</pre>'
        page += source[start:source.index('</section>', start)] + '</section><script>'
        page += """
          const $ = id => document.getElementById(id);
          let hidden = false, conflict = false, calls = 0;
          window.connDevice = "A";
          const api = async (url, body, device) => {
            if (url !== "/api/launcher" || device !== "A") throw Error("Wrong target");
            const file = "Puzzle.desktop";
            if (body.action === "list") return {rows: [
              {file, name:"<img src=x>", vr:!hidden, kde:true, revision:"v"+calls,
               action:hidden ? "undo" : "hide", updated:hidden},
              {file:"Other.desktop", problem:"Visibility conflict"}
            ]};
            if (body.file !== file || body.revision !== "v"+calls || body.action !== (hidden?"undo":"hide"))
              throw Error("Wrong edit");
            if (conflict) throw Error("Shortcut changed");
            calls++;
            hidden = !hidden;
            return {message:"Checked"};
          };
        """
        page += (ui / 'launcher.js').read_text(encoding='utf-8')
        page += """
          async function test() {
            const check = $("launcherCheck"), list = $("launcherRows");
            const action = () => list.querySelector("button");
            await check.onclick();
            if (list.querySelector("img") || list.querySelectorAll("button").length !== 1
                || action().textContent !== "Hide in VR") throw Error("Unsafe list");
            await action().onclick();
            if (!hidden || !list.textContent.includes("absent") || !list.textContent.includes("keeps")
                || action().textContent !== "Undo") throw Error("Hide");
            await action().onclick();
            if (hidden || calls !== 2) throw Error("Undo");
            conflict = true;
            await action().onclick();
            if (action() || check.disabled || !$("launcherStatus").textContent.includes("changed")) throw Error("Conflict");
            await check.onclick();
            window.connDevice = "B";
            await action().onclick();
            if (list.children.length || calls !== 2) throw Error("Stale device");
            $("result").textContent = "passed";
          }
          test().catch(e => $("result").textContent = e.message);
        </script>"""
        with tempfile.TemporaryDirectory() as folder:
            document = Path(folder) / 'fixture.html'
            document.write_text(page, encoding='utf-8')
            run = run_browser([BROWSER, '--headless', '--disable-gpu', '--no-first-run', '--disable-background-networking',
                               '--user-data-dir=' + str(Path(folder) / 'profile'), '--virtual-time-budget=5000',
                               '--dump-dom', document.as_uri()])
        self.assertEqual(run.returncode, 0, run.stderr[-1000:])
        self.assertIn('<pre id="result">passed</pre>', run.stdout[:300])
