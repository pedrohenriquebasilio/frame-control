// Decky, the VR panel and Optional VR software after a switch: nothing read from the old headset, or agreed for it, may
// change the new one. The page's own tools, request function and connection code, with a minimal DOM and a made-up server.
const test = require('node:test');
const assert = require('node:assert/strict');
const { webcrypto } = require('node:crypto');
const { html, ConnectionUI, workspaceFixture } = require('./workspace_fixture.cjs');

const part = (from, to) => {
  const start = html.indexOf(from), end = html.indexOf(to, start);
  assert.ok(start >= 0 && end > start, from);
  return html.slice(start, end);
};
// Nothing here waits for a clock: one turn runs everything that isn't held on purpose.
const settle = () => new Promise(resolve => setImmediate(resolve));

class Node {
  constructor(tag = 'div') { Object.assign(this, { tag, children: [], textContent: '', checked: false, value: '', disabled: false, hidden: false }); }
  append(...nodes) { this.children.push(...nodes); }
  replaceChildren(...nodes) { this.children = nodes; this.textContent = ''; }
  querySelectorAll(tag) { return this.children.flatMap(node => node instanceof Node ? [...(node.tag === tag ? [node] : []), ...node.querySelectorAll(tag)] : []); }
}

const INFO = {
  '/api/decky': { frameOS: 'SteamOS', variant: 'vr', arch: 'aarch64', cef: true, managed: true, running: true, version: '1',
    plugins: [{ name: 'Clock', storeId: 5, version: '1', sha256: 'a'.repeat(64) }], upstreamPlugins: [] },
  '/api/headset': { os: 'SteamOS', arch: 'aarch64', variant: 'vr', managed: true, running: true, version: '1', overlayRegistered: true },
};
const STORE = [{ id: 5, name: 'Clock', version: '2', description: '', sha256: 'b'.repeat(64) }, { id: 6, name: 'Notes', version: '1', description: '', sha256: 'c'.repeat(64) }];

function page() {
  const f = workspaceFixture(), c = f.context, own = new Map(), changes = [], questions = [], held = [];
  const $ = id => {
    if (!/^(decky|headset)/.test(id)) return f.el(id);
    if (!own.has(id)) own.set(id, new Node());
    return own.get(id);
  };
  let server = 'A', moves = 0;
  const p = { $, changes, questions, held, reads: [], hold: false, holdStatus: false, refusals: null, info: structuredClone(INFO),
    get server() { return server; }, set server(id) { server = id; moves++; }, move() { moves++; }, during: () => {}, after: () => {},
    fail: false, holdJob: null, timers: [] };
  Object.assign(c, {
    $, crypto: webcrypto, setTimeout: fn => p.timers.push(fn), sessionStorage: { getItem: () => null, setItem() {}, removeItem() {} },
    installing: new Set(), queued: new Set(), jobsRunning: 0, showJobs() {}, log() {}, toast() {}, loadQueue() {}, setOnline() {},
    // Like Chrome's: other windows can switch meanwhile, but this page hears of it only once the question is closed.
    confirm: text => { questions.push(text); p.during(); p.heard = settle().then(() => p.after()); return true; },
    // As the server answers: only for the headset it's on, and a read only if nothing moved meanwhile.
    fetch: async (path, options) => {
      const named = options.headers['X-Frame-Device'], body = options.body && JSON.parse(options.body);
      if (body) {
        const refused = !!named && named !== p.server;
        changes.push({ path, action: body.action, on: refused ? 'nobody' : p.server });
        if (refused) await p.refusals;
        return refused ? { ok: false, status: 409, json: async () => ({ error: 'switched headsets' }) }
          : { ok: true, json: async () => ({ job: body.requestId || 'job' }) };
      }
      if (path.startsWith('/api/job?')) { await p.holdJob; return { ok: true, json: async () => ({ done: true, message: 'done', result: {} }) }; }
      const no = { ok: false, status: 409, json: async () => ({ error: 'the connection changed' }) }, before = moves;
      const reply = { ...p.info[path], frameOS: 'SteamOS of ' + p.server, os: 'SteamOS of ' + p.server,
        utilities: [{ id: 7, name: 'App of ' + p.server, status: '', source: '', note: '', free: false, owned: true, canInstall: true }] };
      p.reads.push(path);
      if (named && named !== p.server) return no;
      if (p.hold) await new Promise(resolve => held.push(resolve));
      if (p.fail) return { ok: false, status: 502, json: async () => ({ error: 'timed out' }) };
      return moves === before ? { ok: true, json: async () => reply } : no;
    },
  });
  c.document.createElement = tag => new Node(tag);
  c.esc = String;
  f.run('const UI_KEY = "1", resetPixelCheck = () => {}; let devGen = 0;' + part('const HEADSET_FREE =', '// What a panel shows')
    + part('function failed(', 'function setOnline(') + part('async function loadUtilities(', '// ---- battery ----')
    + part('async function runJob(', 'async function runTransferJob(')
    + part('function deckyCompatibilityText(', "window.addEventListener('message', event =>"));
  const shared = { get devGen() { return f.run('devGen'); }, set devGen(value) { c.next = value; f.run('devGen = next'); }, stateRead: {} };
  const hooks = { forgetHeadsetTools: () => f.run("typeof forgetHeadsetTools === 'function' && forgetHeadsetTools()"),
    loadDecky: () => c.loadDecky(), loadHeadsetPanel: () => c.loadHeadsetPanel(),
    readHeadsetTool: tool => f.run('typeof readHeadsetTool') === 'function' && c.readHeadsetTool(tool) };
  const ui = ConnectionUI.mount({ window: c.window, document: c.document, location: c.location, $: f.el, bind: false, startPolling: false,
    api: async path => {
      if (path === '/api/devices') return { devices: [] };
      if (p.holdStatus) await new Promise(resolve => (p.status ??= []).push(resolve));
      return { hostname: 'x' };
    }, shared, hooks });
  // As Link numbers them: each attempt to connect counts, and only a switch or an edited headset is a new route.
  let route = 0, attempt = 0, on = null;
  p.connect = (id, phase = 'connected') => {
    if (phase === 'connecting') { attempt++; if (id !== on) { on = id; route++; } }
    ui.onConnection({ phase, now: 1, route_generation: route, attempt, via: { kind: 'lan' }, device: { id, name: 'Frame ' + id } });
  };
  p.edited = () => { route++; };
  // As the server says it: connecting on a new route, then connected on it.
  p.arrive = id => { p.connect(id, 'connecting'); p.connect(id); };
  p.switchTo = id => { p.server = id; p.arrive(id); };
  p.open = tool => { c.location.hash = '#' + tool; ui.showPage(); };
  p.store = () => { c.catalog = STORE; f.run('deckyCatalog = catalog; showDeckyStore()'); };
  p.tick = () => { for (const id of ['deckyAck', 'headsetAck']) { $(id).checked = true; $(id).onchange(); } };
  p.ui = ui;
  p.arrive('A');
  return p;
}
const named = (node, text) => node.querySelectorAll('button').find(button => button.textContent === text);

// Every button of both tools that changes a headset: which tool, how to find it, and what the headset must be like for it.
const BUTTONS = [
  ['decky', 'Install Decky', p => p.$('deckyInstall'), info => { info['/api/decky'].managed = false; }],
  ['decky', 'Update Decky', p => p.$('deckyUpdate')],
  ['decky', 'Remove Decky', p => p.$('deckyRemove')],
  ['decky', 'Remove an installed plugin', p => named(p.$('deckyManagedList'), 'Remove plugin')],
  ['decky', 'Install a plugin', p => named(p.$('deckyStoreList').children[1], 'Install')],
  ['decky', 'Update a plugin', p => named(p.$('deckyStoreList').children[0], 'Update')],
  ['decky', 'Remove a plugin from the store list', p => named(p.$('deckyStoreList').children[0], 'Remove')],
  ['headsetPanel', 'Install the VR panel', p => p.$('headsetInstall'), info => { info['/api/headset'].managed = false; }],
  ['headsetPanel', 'Update the VR panel', p => p.$('headsetUpdate')],
  ['headsetPanel', 'Show the VR panel', p => p.$('headsetOpen')],
  ['headsetPanel', 'Close the VR panel', p => p.$('headsetClose')],
  ['headsetPanel', 'Remove the VR panel', p => p.$('headsetRemove')],
];

async function ready([tool, title, find, prepare]) {
  const p = page();
  prepare?.(p.info);
  p.open(tool);
  await settle();
  p.store();
  p.tick();
  const button = find(p);
  assert.ok(button && !button.disabled, `${title} works on A to begin with`);
  return { p, button };
}

for (const row of BUTTONS) {
  const [tool, title, find] = row;
  test(`${title}: does nothing on the new headset until it's read and agreed to again`, async () => {
    const { p, button } = await ready(row);
    p.hold = true;  // the new headset is slow to answer
    p.switchTo('B');
    await settle();
    assert.equal(find(p)?.disabled ?? true, true, 'turned off by the switch');
    button.onclick();  // even one that was kept from before
    await settle();
    assert.deepEqual(p.changes, []);
    assert.equal(p.$(tool === 'decky' ? 'deckyAck' : 'headsetAck').checked, false, 'what was ticked was for A');

    p.hold = false;
    p.held.splice(0).forEach(reply => reply());
    await settle();
    assert.match(p.$(tool === 'decky' ? 'deckyState' : 'headsetState').textContent, /SteamOS of B/, 'the open tool reads B by itself');
    p.store();
    p.tick();
    find(p).onclick();
    await settle();
    assert.deepEqual(p.changes.map(change => change.on), ['B'], 'and then works on B');
    p.ui.destroy();
  });

  test(`${title}: works on the headset it was pressed for`, async () => {
    const { p, button } = await ready(row);
    p.server = 'B';  // another window switched, and this page hasn't heard yet
    button.onclick();
    await settle();
    assert.deepEqual(p.changes.map(change => change.on), ['nobody']);
    assert.ok(p.questions.every(text => text.includes(' on Frame A?')), p.questions.join());
    p.ui.destroy();
  });
}

for (const row of BUTTONS.filter(([, title]) => /plugin|Remove/.test(title))) {
  const [tool, title, find] = row;
  for (const first of ['the switch', 'the refusal']) {
    test(`${title}: yes to a question that was open during a switch does nothing on the new headset, which can then be changed (the page hears ${first} first)`, async () => {
      const { p, button } = await ready(row);
      let refuse;
      p.refusals = new Promise(resolve => { refuse = resolve; });
      p.during = () => { p.server = 'B'; };
      p.after = async () => {
        if (first === 'the refusal') { refuse(); await settle(); }
        p.arrive('B');
        await settle();
        refuse();
      };
      button.onclick();
      await p.heard;
      await settle();
      assert.match(p.questions[0], / on Frame A\?/);
      assert.deepEqual(p.changes.map(change => change.on), ['nobody']);

      p.during = p.after = () => {};
      p.store();
      p.tick();
      assert.equal(find(p).disabled, false, 'nothing is left waiting for a change that never started');
      find(p).onclick();
      await settle();
      assert.deepEqual(p.changes.map(change => change.on), ['nobody', 'B']);
      p.ui.destroy();
    });
  }

  test(`${title}: a switch there and back while the question is open changes the headset it named`, async () => {
    const { p, button } = await ready(row);
    p.during = () => { p.server = 'B'; p.server = 'A'; };
    button.onclick();
    await settle();
    assert.match(p.questions[0], / on Frame A\?/);
    assert.deepEqual(p.changes.map(change => change.on), ['A']);
    p.ui.destroy();
  });
}

for (const [tool, state] of [['decky', 'deckyState'], ['headsetPanel', 'headsetState']]) {
  test(`${tool}: an answer from the old headset that arrives after a switch is dropped`, async () => {
    const p = page();
    p.hold = true;
    p.open(tool);
    await settle();
    const late = p.held.splice(0);
    assert.equal(late.length, 1);
    p.switchTo('B');
    late.forEach(reply => reply());
    await settle();
    assert.equal(p.$(state).textContent.includes('SteamOS of A'), false);
    p.held.splice(0).forEach(reply => reply());
    await settle();
    assert.match(p.$(state).textContent, /SteamOS of B/);
    p.ui.destroy();
  });

  test(`${tool}: reconnecting to the same headset keeps what was read and ticked`, async () => {
    const p = page();
    p.open(tool);
    await settle();
    p.tick();
    p.arrive('A');
    await settle();
    assert.match(p.$(state).textContent, /SteamOS of A/);
    assert.equal(p.$(tool === 'decky' ? 'deckyAck' : 'headsetAck').checked, true);
    p.ui.destroy();
  });

  const last = p => p.$(state).textContent, count = p => p.reads.filter(path => INFO[path]).length;

  test(`${tool}: another headset's answer never shows, even while the connection's news is cut off`, async () => {
    const p = page();
    p.open(tool);
    await settle();
    p.hold = true;
    p.switchTo('B');  // the page reads B, slowly
    p.server = 'A';   // two switches it doesn't hear of
    p.held.splice(0).forEach(reply => reply());
    await settle();
    assert.doesNotMatch(last(p), /SteamOS of A/);
    p.hold = false;
    p.server = 'B';
    p.arrive('B');    // the news is back
    await settle();
    assert.doesNotMatch(last(p), /SteamOS of A/);
    p.$(tool === 'decky' ? 'deckyRefresh' : 'headsetRefresh').onclick();
    await settle();
    assert.match(last(p), /SteamOS of B/);
    p.ui.destroy();
  });

  test(`${tool}: it's read by itself once after a switch, whatever the connection does then`, async () => {
    for (const how of ['the command fails and the connection drops, again and again', 'its address is edited halfway']) {
      const p = page();
      p.open(tool);
      await settle();
      p.hold = p.holdStatus = true;
      p.switchTo('B');
      await settle();
      assert.equal(count(p), 2, 'A when it was opened, B when it was connected');
      if (how.startsWith('its address')) { p.move(); p.edited(); p.arrive('B'); }
      p.hold = false;
      p.fail = how.startsWith('the command');
      p.held.splice(0).forEach(reply => reply());
      await settle();
      assert.doesNotMatch(last(p), /SteamOS of|Waiting|Checking/, 'it says what went wrong');
      for (let n = 0; n < 5; n++) { p.arrive('B'); p.status.splice(0).forEach(reply => reply()); await settle(); }
      assert.equal(count(p), 2);

      p.fail = false;
      p.$(tool === 'decky' ? 'deckyRefresh' : 'headsetRefresh').onclick();
      await settle();
      assert.match(last(p), /SteamOS of B/, 'Refresh is there');
      p.ui.destroy();
    }
  });

  test(`${tool}: opened while the new headset's status is read, it's read once and keeps its tick`, async () => {
    const p = page();
    p.holdStatus = true;
    p.switchTo('B');
    p.open(tool);
    await settle();
    p.tick();
    p.status.splice(0).forEach(reply => reply());
    await settle();
    assert.equal(count(p), 1);
    assert.match(last(p), /SteamOS of B/);
    assert.equal(p.$(tool === 'decky' ? 'deckyAck' : 'headsetAck').checked, true);
    p.ui.destroy();
  });

  test(`${tool}: opened after a switch but before the new headset is connected, it's read once it is`, async () => {
    const p = page();
    p.server = 'B';
    p.connect('B', 'connecting');
    p.fail = true;
    p.open(tool);
    await settle();
    assert.match(last(p), /timed out/);
    p.fail = false;
    p.connect('B');
    await settle();
    assert.match(last(p), /SteamOS of B/);
    assert.equal(count(p), 2);
    p.ui.destroy();
  });
}

// The jobs behind the buttons: a plugin, Decky itself, and the VR panel.
for (const title of ['Update a plugin', 'Update Decky', 'Update the VR panel']) {
  const row = BUTTONS.find(b => b[1] === title), [tool, , find] = row, state = tool === 'decky' ? 'deckyState' : 'headsetState';
  const ack = tool === 'decky' ? 'deckyAck' : 'headsetAck', count = p => p.reads.filter(path => INFO[path]).length;

  test(`${title}: when it's done, its headset is read again`, async () => {
    const { p, button } = await ready(row);
    button.onclick();
    await p.heard; await settle();
    assert.equal(count(p), 1);
    p.timers.splice(0).forEach(run => run());
    await settle();
    assert.equal(count(p), 2);
    assert.equal(find(p).disabled, false);
    p.ui.destroy();
  });

  test(`${title}: an edited address of the same headset doesn't stop it from being read again`, async () => {
    const { p, button } = await ready(row);
    button.onclick();
    await p.heard; await settle();
    for (const info of Object.values(p.info)) info.version = '2';
    p.edited(); p.arrive('A');  // before the page asks how the job went
    await settle();
    p.timers.splice(0).forEach(run => run());
    await settle();
    assert.equal(count(p), 2);
    assert.match(p.$(state).textContent, new RegExp(tool === 'decky' ? 'Decky 2' : '2'));
    assert.equal(find(p).disabled, false);
    p.ui.destroy();
  });

  for (const end of ['is done', 'is refused']) for (const now of ['B', 'A']) {
    test(`${title}: one that ${end} after a switch ${now === 'B' ? 'to another headset' : 'there and back'} reads nothing`, async () => {
      const { p, button } = await ready(row);
      let release;
      p.holdJob = p.refusals = new Promise(resolve => { release = resolve; });
      if (end === 'is refused') p.server = 'B';
      button.onclick();
      await p.heard; await settle();
      if (end === 'is done') { p.timers.splice(0).forEach(run => run()); await settle(); }  // the page asks how the job went
      p.switchTo('B');
      await settle();
      if (now === 'A') { p.switchTo('A'); await settle(); }
      p.store();
      p.tick();
      const shown = new RegExp('SteamOS of ' + now), before = count(p);
      assert.match(p.$(state).textContent, shown);
      p.fail = true;  // another read now would lose it
      release();
      await settle();
      assert.equal(count(p), before);
      assert.match(p.$(state).textContent, shown);
      assert.equal(p.$(ack).checked, true);
      // Decky keeps an accepted plugin change until its result has been seen on its own headset.
      const kept = title === 'Update a plugin' && end === 'is done' && now === 'B';
      assert.equal(find(p).disabled, kept);
      if (kept) assert.match(p.$('deckyPluginJobState').textContent, /Return to the original headset/);
      p.ui.destroy();
    });
  }
}

test('Optional VR software forgets the old headset, and installs only what was read from the new one', async () => {
  const p = page(), list = p.$('vrUtilities');
  p.$('vrUtilitiesRefresh').onclick();
  await settle();
  assert.match(list.innerHTML, /App of A/);
  p.hold = true;
  p.$('vrUtilitiesRefresh').onclick();  // a second look that is still on its way
  p.switchTo('B');
  assert.doesNotMatch(list.innerHTML, /App of A/);
  assert.doesNotMatch(list.innerHTML, /data-utility/);
  p.hold = false;
  p.held.splice(0).forEach(reply => reply());
  await settle();
  assert.doesNotMatch(list.innerHTML, /App of A/);
  p.$('vrUtilitiesRefresh').onclick();
  await settle();
  assert.match(list.innerHTML, /App of B/);
  const press = () => list.onclick({ target: { closest: () => ({ dataset: { utility: '7' } }) } });
  p.server = 'A';  // another window switched, and this page hasn't heard yet
  await press();
  assert.deepEqual(p.changes.map(change => change.on), ['nobody']);
  p.server = 'B';
  await press();
  assert.deepEqual(p.changes.map(change => change.on), ['nobody', 'B']);
  p.ui.destroy();
});
