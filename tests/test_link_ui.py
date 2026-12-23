"""The connection pill, the offline banner and the Devices tab's selection: the page's own
functions from ui/connection-ui.js and styles from ui/app.css, run in Node against a minimal DOM (#87)."""
import sandbox  # noqa: F401  (first: keeps tests off real data and services)
import json
import pathlib
import re
import shutil
import subprocess
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
PAGE = (ROOT / "ui/index.html").read_text(encoding="utf-8")
CSS = (ROOT / "ui/app.css").read_text(encoding="utf-8")
CONN_UI_SRC = (ROOT / "ui/connection-ui.js").read_text(encoding="utf-8")
CONN_UI_PATH = str(ROOT / "ui/connection-ui.js")


def between(text, start, end):
    return text[text.index(start):text.index(end)]


SETUP = f"""
const assert = require('node:assert/strict');
const ConnectionUI = require({json.dumps(CONN_UI_PATH)});
const elements = new Map();
const $ = id => {{
  if (!elements.has(id)) elements.set(id, {{id, textContent: '', innerHTML: '', title: '', hidden: true, value: '', dataset: {{}}, contains: () => false, querySelectorAll: () => [], querySelector: () => ({{}})}});
  return elements.get(id);
}};
let refuse = false;
const shared = {{ online: false, state: null, devGen: 0 }};
const ui = ConnectionUI.mount({{
  document: {{ hidden: false, querySelectorAll: () => [], querySelector: () => null }},
  window: {{}},
  $,
  act: async (_label, fn) => refuse ? undefined : fn(),
  api: async () => ({{ ok: true }}),
  shared,
  bind: false,
  startPolling: false,
}});
ui.link.live = true;
// Freeze serverNow() at 1000 by setting link.offset = Date.now()/1000 - 1000.
ui.link.offset = Date.now() / 1000 - 1000;
const STAGES = [{{id: 'find', label: 'Finding the headset', state: 'done'}},
                {{id: 'identity', label: "Checking the headset's identity", state: 'failed'}}];
const changed = {{phase: 'failed', retry_at: 1012, device: {{id: 'd1', name: 'Office Frame'}}, network: {{name: 'Home'}},
  stages: STAGES, probes: [{{host: 'frame.local', detail: 'SSH identity changed'}}],
  error: {{stage: 'identity', short: 'SSH identity changed', hostkey: {{state: 'changed'}},
          message: 'This address answered with a different SSH identity from the one saved for Office Frame. '
                 + 'If not, a different device may be answering here.'}}}};
"""


@unittest.skipUnless(shutil.which("node"), "Node runs the page's own functions")
class LinkUI(unittest.TestCase):
    def run_page(self, checks):
        script = SETUP + "\n(async () => {\n" + checks + "\n  ui.destroy();\n})().catch(e => { console.error(e); process.exitCode = 1; });"
        r = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=20)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_seven_windows_release_their_requests_and_even_a_hidden_tab_follows_a_switch(self):
        self.run_page(r'''
  const channels = new Set();
  class Channel {
    constructor() { channels.add(this); }
    postMessage(data) {
      for (const other of channels) if (other !== this) queueMicrotask(() => other.onmessage({data}));
    }
    close() { channels.delete(this); }
  }
  let state = {phase: 'connecting', device: {id: 'a', name: 'A'}, version: 1, now: 1000};
  let pending = 0;
  const tabs = Array.from({length: 7}, (_, i) => {
    const timers = new Map(), win = {BroadcastChannel: Channel};
    const tab = ConnectionUI.mount({
      document: {hidden: i === 6}, window: win, $: () => null,
      api: async path => {
        if (path === '/api/devices') return {devices: []};
        assert.equal(path, '/api/connection');
        pending++;
        await Promise.resolve();
        pending--;
        return state;
      },
      setTimeout(fn, ms) { const id = Symbol(); timers.set(id, {fn, ms}); return id; },
      clearTimeout(id) { timers.delete(id); },
      bind: false, startPolling: false,
    });
    return {tab, timers, win, tick() {
      const [id, timer] = [...timers].find(([, timer]) => timer.ms === 1000);
      timers.delete(id);
      return timer.fn();
    }};
  });
  const settle = () => new Promise(resolve => setImmediate(resolve));
  await Promise.all(tabs.map(({tab}) => tab.watchConnection()));
  await settle();
  assert.equal(pending, 0);  // no window keeps a connection open while waiting
  assert.ok(tabs.every(({win, timers}) => win.connDevice === 'a' && timers.size === 1));
  state = {...state, device: {id: 'b', name: 'B'}, version: 2};
  await tabs[0].tick();  // only one visible window polls; the hidden one's timer never fires
  await settle();
  assert.ok(tabs.every(({win, tab}) => win.connDevice === 'b' && tab.shared.devGen === 1));
  assert.equal(pending, 0);
  for (const {tab, timers} of tabs) { tab.destroy(); assert.equal(timers.size, 0); }
  assert.equal(channels.size, 0);
''')

    def test_the_pill_keeps_the_failure_detail_in_its_tooltip(self):
        # The connection redesign keeps the state and retry countdown in the pill,
        # with the full failure explanation in its tooltip and details dialog.
        self.run_page(r'''
  ui.link.s = changed;
  ui.renderPill();
  assert.match($('conn').innerHTML, /<b>Office Frame<\/b><span>Offline<span class="via"> · retrying in 12 s<\/span>/);
  assert.ok($('conn').title.includes(changed.error.message));
  assert.ok(!$('conn').title.includes('..'), $('conn').title);
  // Without a short reason: the stage that failed.
  ui.link.s = {...changed, retry_at: null, error: {stage: 'identity', message: 'Something.'}};
  ui.renderPill();
  assert.match($('conn').innerHTML, /<span>Offline<\/span>/);
  assert.ok($('conn').title.includes('Something.'));
''')

    def test_the_banner_never_doubles_a_full_stop(self):
        # "…may be answering here.." and "…(Developer Mode must be on).." (#87).
        self.run_page(r'''
  ui.link.s = changed;
  ui.renderBanner();
  assert.equal($('offDetail').textContent, 'Office Frame on Home. Tried frame.local: SSH identity changed. Trying again in 12 s.');
  ui.link.s = {...changed, probes: [
    {host: 'frame.local', detail: "The Frame didn't accept this computer's SSH key. Set Up Connection pairs this computer with it again (Developer Mode must be on)."},
    {host: '100.64.0.2', detail: 'No answer'}]};
  ui.renderBanner();
  const text = $('offDetail').textContent;
  assert.ok(!/\.\./.test(text), text);
  assert.ok(text.includes("frame.local: the Frame didn't accept"), text);
  assert.ok(text.includes('must be on); 100.64.0.2: no answer. Trying'), text);
  assert.equal(ConnectionUI.asClause('SSH identity changed.'), 'SSH identity changed');  // abbreviations keep their case
  assert.equal(ConnectionUI.asClause('Answered in 3 ms'), 'answered in 3 ms');
''')

    def test_the_devices_list_keeps_the_whole_message_within_reach(self):
        self.run_page(r'''
  ui.link.s = changed;
  const [dot, text, full] = ui.deviceStatus({active: true, addresses: []});
  assert.equal(dot, 'off');
  assert.equal(text, 'SSH identity changed');
  assert.equal(full, changed.error.message);  // the row's tooltip
''')

    def test_using_a_headset_selects_it(self):
        # After "Use this headset" on Office Frame, the last headset's details stayed on show.
        self.run_page(r'''
  ui.dv.data = { devices: [], networks: [], kinds: {} };
  ui.dv.list = [
    {id: 'd0', name: 'Living Room Frame', active: true, addresses: []},
    {id: 'd1', name: 'Office Frame', active: false, addresses: []},
  ];
  ui.dv.sel = 'd0';
  ui.dv.found = 'x';
  ui.dv.editing = 'y';
  await ui.useDevice('d1');
  assert.equal(ui.dv.sel, 'd1');
  assert.equal(ui.dv.found, null);
  assert.equal(ui.dv.editing, null);
  // Refused (an install is running): the selection stays, and the header shows the one in use.
  ui.dv.list = [
    {id: 'd0', name: 'Living Room Frame', active: true, addresses: []},
    {id: 'd2', name: 'Spare', active: false, addresses: []},
  ];
  ui.dv.sel = 'd0'; refuse = true;
  await ui.useDevice('d2');
  assert.equal(ui.dv.sel, 'd0');
  assert.equal($('devSel').value, 'd0');
''')


class HeaderLayout(unittest.TestCase):
    def test_the_devices_tab_explanation_wraps(self):
        # It was cut to one line with no way to read the rest.
        # More specific than the later .item .s rule: the old equal-specificity
        # rule passed this test while the browser still clipped the explanation.
        self.assertIn(".item.dev-problem .s { white-space: normal; overflow-wrap: anywhere; }", CSS)
        self.assertEqual(len(re.findall(r'<div class="item dev-problem" role="alert">', CONN_UI_SRC)), 2)

    def test_the_header_buttons_dont_give_way(self):
        # Refresh overhung the right edge at 1280 px: the pill (and the headset picker) shrink, not the buttons.
        header = between(PAGE, "<header>", "</header>")
        end = header[header.index('<div class="hdr-end">'):]
        for el in ('id="conn"', 'id="devSel"', 'id="battChip"', 'id="reportBtn"', 'id="refreshAll"'):
            self.assertIn(el, end)
        self.assertIn(".hdr-end > :not(.pill, .devsel) { flex: none; }", CSS)
        self.assertRegex(CSS, r"\.hdr-end \{[^}]*min-width: 0;[^}]*margin-left: auto;")


if __name__ == "__main__":
    unittest.main()
