// Standalone Node unit tests for the modularized UI assets (Wave 3 B10a):
// ui/connection-ui.js, ui/capture-ui.js, ui/store-ui.js, ui/input-pad.js, ui/app.css, ui/index.html.
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { webcrypto } = require('node:crypto');

const ConnectionUI = require('../ui/connection-ui.js');
const CaptureUI = require('../ui/capture-ui.js');
const StoreUI = require('../ui/store-ui.js');
const InputPad = require('../ui/input-pad.js');

const ROOT = path.join(__dirname, '..');
const html = fs.readFileSync(path.join(ROOT, 'ui', 'index.html'), 'utf8');
const css = fs.readFileSync(path.join(ROOT, 'ui', 'app.css'), 'utf8');

function mockDom() {
  const elements = new Map();
  const makeClassList = () => {
    const s = new Set();
    return {
      add(k) { s.add(k); },
      remove(k) { s.delete(k); },
      toggle(k, on) { if (on === undefined) on = !s.has(k); on ? s.add(k) : s.delete(k); return on; },
      contains: k => s.has(k),
    };
  };
  const el = id => {
    if (!elements.has(id)) {
      elements.set(id, {
        id, hidden: false, disabled: false, open: false, innerHTML: '', textContent: '', value: '', checked: false,
        dataset: {}, style: {}, classList: makeClassList(), children: [],
        setAttribute(k, v) { this[k] = v; },
        removeAttribute(k) { delete this[k]; },
        querySelector() { return null; },
        querySelectorAll() { return []; },
        append(node) { if (node) node.parentNode = this; },
        prepend(node) { if (node) node.parentNode = this; },
        insertAdjacentHTML(_p, chunk) { this.innerHTML += chunk; },
        scrollIntoView() {},
        showModal() { this.open = true; },
        close() { this.open = false; },
        focus() { this.focused = true; },
        blur() { this.focused = false; },
        addEventListener() {},
        removeEventListener() {},
      });
    }
    return elements.get(id);
  };
  const doc = {
    hidden: false,
    title: '',
    activeElement: null,
    getElementById: el,
    querySelector: () => null,
    querySelectorAll: () => [],
    addEventListener() {},
    body: { addEventListener() {}, append() {} },
  };
  const win = {
    scrollY: 0,
    scrollTo() {},
    addEventListener() {},
    location: { hash: '#apps' },
    history: { pushState(_s, _t, u) { win.location.hash = u; } },
  };
  return { doc, win, el, elements };
}

test('index.html loads app.css and the 4 UMD modules, fixes initial .on state, and drops dead legacy F-Droid markup', () => {
  assert.ok(html.includes('<link rel="stylesheet" href="/app.css">'), 'links external stylesheet');
  assert.ok(!html.includes('<style>'), 'inline <style> block extracted to ui/app.css');
  assert.ok(css.includes(':root {') && css.length > 50000, 'ui/app.css holds extracted styles');
  for (const script of ['/connection-ui.js', '/capture-ui.js', '/store-ui.js', '/input-pad.js']) {
    assert.ok(html.includes(`<script src="${script}"></script>`), `loads ${script}`);
  }
  // Initial active page matches top nav (#apps).
  assert.match(html, /<a href="#apps" class="on"/);
  assert.match(html, /<div class="page on" data-page="apps">/);
  assert.match(html, /<div class="page" data-page="home">/);
  // Dead legacy double-hidden F-Droid markup is removed.
  for (const deadId of ['id="catCount"', 'id="catQ"', 'id="catCat"', 'id="catChips"', 'id="catGrid"', 'id="catMore"']) {
    assert.ok(!html.includes(deadId), `dead legacy markup ${deadId} removed`);
  }
});

test('ConnectionUI exports pure helpers, idle polling backoff, comfort gating, and tab_viewed telemetry', () => {
  assert.equal(ConnectionUI.asClause('Wi-Fi dropped'), 'wi-Fi dropped');
  assert.equal(ConnectionUI.sameSubnet('192.168.1.5', '192.168.1.20'), true);
  assert.equal(ConnectionUI.sameSubnet('192.168.1.5', '10.0.0.2'), false);
  assert.equal(ConnectionUI.primaryPage('devices'), 'settings');
  assert.equal(ConnectionUI.primaryPage('capture'), 'tools');

  const { doc, win, el } = mockDom();
  const scheduled = [];
  const telemetry = [];
  const shared = { state: null, stateReceivedAt: null, stateRead: { valid: false, error: null }, online: true, devGen: 1, statusReady: true, telemetryReady: false, volTimer: null };
  const ui = ConnectionUI.mount({
    document: doc,
    window: win,
    location: win.location,
    history: win.history,
    $: el,
    shared,
    setTimeout: (fn, ms) => { scheduled.push(ms); return scheduled.length; },
    clearTimeout() {},
    pageEvent: (ev, props) => telemetry.push([ev, props]),
    startPolling: false,
  });

  // Status polling schedule: 30s online, 8s offline.
  shared.online = true;
  ui.schedule();
  assert.equal(scheduled.at(-1), 30000);
  shared.online = false;
  ui.schedule();
  assert.equal(scheduled.at(-1), 8000);

  // PR #926 comfort idle polling backoff: stops off-view when idle, 5s when active, 30s when hidden.
  shared.online = true;
  scheduled.length = 0;
  ui.comfortActive = false;
  ui.scheduleComfortPoll();
  assert.equal(scheduled.length, 0, 'idle comfort polling stops off-view');
  ui.comfortActive = true;
  ui.scheduleComfortPoll();
  assert.equal(scheduled.at(-1), 5000, 'active comfort polls every 5s when visible');
  doc.hidden = true;
  ui.scheduleComfortPoll();
  assert.equal(scheduled.at(-1), 30000, 'comfort polling backs off to 30s when hidden');

  // tab_viewed telemetry queues until telemetryReady and deduplicates.
  doc.hidden = false;
  win.location.hash = '#games';
  ui.showPage();
  assert.deepEqual(telemetry, []);
  shared.telemetryReady = true;
  ui.flushPendingTabs();
  assert.deepEqual(telemetry, [['tab_viewed', { tab: 'games' }]]);
  ui.showPage();
  assert.equal(telemetry.length, 1);

  ui.destroy();
});

test('CaptureUI exports pure helpers and mounts cleanly in Node', () => {
  assert.equal(CaptureUI.panelKey({ display: ':0', window: '0x123' }), ':0/0x123');
  assert.equal(CaptureUI.panelKey(null), null);
  assert.equal(CaptureUI.clock(125), '2:05');
  assert.equal(CaptureUI.megabytes(2.5e9), '2.5 GB');
  assert.equal(CaptureUI.megabytes(5e6), '5 MB');
  assert.deepEqual(CaptureUI.nalTypes(new Uint8Array([0, 0, 1, 0x67, 0, 0, 1, 0x68, 0, 0, 1, 0x65])), [7, 8, 5]);

  const { doc, win, el } = mockDom();
  const shared = { state: null, online: true };
  let page = 'apps';
  const ui = CaptureUI.mount({
    document: doc,
    window: win,
    $: el,
    shared,
    startPolling: false,
    hooks: { getPage: () => page },
  });
  ui.autoSync.s = { screenshots: false, clips: false };
  assert.equal(ui.shouldPollShots(), false);
  page = 'capture';
  assert.equal(ui.shouldPollShots(), true);
  ui.showRec({ state: 'recording', elapsed: 65, limit: 300, audio: true });
  assert.equal(el('recBtn').textContent, 'Stop');
  assert.match(el('recStatus').textContent, /Recording 1:05/);
  ui.destroy();
});

function obsFixture() {
  const { doc, win, el } = mockDom();
  const streams = [], chunks = [], closed = [], readers = new Map();
  let update, sequence = 0;
  const obs = {
    status: async () => ({ state: 'idle', supported: true }),
    onState(fn) { update = fn; },
    async openPreview() { return ++sequence; },
    nextFrame(id) { return new Promise(resolve => readers.set(id, resolve)); },
    async closePreview(id) { closed.push(id); readers.get(id)?.(null); },
  };
  win.frameApp = { obs };
  win.VideoDecoder = class {
    constructor() { this.reset(); }
    reset() { this.state = 'unconfigured'; }
    configure() { this.state = 'configured'; }
    decode(chunk) { chunks.push(chunk); }
    close() { this.state = 'closed'; }
  };
  win.EncodedVideoChunk = class { constructor(init) { Object.assign(this, init); } };
  el('canvas').getContext = () => ({});
  const ui = CaptureUI.mount({ document: doc, window: win, $: el, startPolling: false,
    fetch(url, { signal }) {
      streams.push({ url, signal });
      return new Promise((_, reject) => signal.addEventListener('abort', () => reject(signal.reason)));
    },
  });
  const state = value => update({ state: value, supported: true, port: 15099, alias: 'frame' });
  return { ui, obs, state, streams, chunks, closed, readers };
}

test('OBS can send to a remembered LAN receiver and locks the choice while running', async () => {
  const { doc, win, el } = mockDom();
  const saved = new Map([['frameControl.obsReceiver', JSON.stringify({ mode: 'lan', ip: '192.168.1.20' })]]);
  const localStorage = { getItem: k => saved.get(k) ?? null, setItem: (k, v) => saved.set(k, v) };
  const starts = [];
  let update;
  win.frameApp = { obs: {
    status: async () => ({ state: 'idle', supported: true }),
    onState(fn) { update = fn; },
    async start(port, receiver) { starts.push([port, receiver]); return { state: 'starting', supported: true, port, receiver, alias: 'frame' }; },
  } };
  el('obsPort').value = '15099';
  el('obsPort').reportValidity = () => true;
  const ui = CaptureUI.mount({ document: doc, window: win, $: el, startPolling: false, localStorage });
  await new Promise(setImmediate);
  assert.equal(el('obsDestLan').checked, true);
  assert.equal(el('obsReceiver').value, '192.168.1.20');
  assert.equal(el('obsTransport').value, 'srt');
  assert.equal(el('obsLanWarning').hidden, true);
  el('obsTransport').value = 'udp';
  el('obsTransport').onchange();
  assert.equal(el('obsUrl').value, 'udp://0.0.0.0:15099');
  assert.equal(el('obsLanWarning').hidden, false);
  await el('obsBtn').onclick({ currentTarget: el('obsBtn') });
  assert.deepEqual(starts, [[15099, '192.168.1.20']]);
  assert.equal(el('obsReceiver').disabled, true);
  assert.equal(el('obsDestLocal').disabled, true);
  update({ state: 'running', supported: true, port: 15099, receiver: '192.168.1.20', alias: 'frame' });
  assert.equal(el('obsStatus').textContent, 'Sending frame view and sound to udp://192.168.1.20:15099');
  update({ state: 'idle', supported: true, port: 15099, receiver: '192.168.1.20', alias: 'frame' });
  el('obsDestLan').checked = false; el('obsDestLocal').checked = true;
  el('obsDestLocal').onchange();
  assert.equal(el('obsUrl').value, 'udp://127.0.0.1:15099');
  assert.equal(el('obsLanWarning').hidden, true);
  assert.deepEqual(JSON.parse(saved.get('frameControl.obsReceiver')), { mode: 'local', ip: '192.168.1.20' });
  await el('obsBtn').onclick({ currentTarget: el('obsBtn') });
  assert.deepEqual(starts[1], [15099, '127.0.0.1']);
  ui.destroy();
});

test('SRT copies a private listener URL, keeps its passphrase out of the DOM and storage, and starts explicitly', async () => {
  const { doc, win, el } = mockDom();
  win.crypto = webcrypto;
  const starts = [], copies = [], saved = [];
  win.frameApp = { obs: {
    status: async () => ({ state: 'idle', supported: true }),
    onState() {},
    async start(port, receiver, transport, key, recover) {
      starts.push([port, receiver, transport, key, recover]);
      return { state: 'running', supported: true, port, receiver, transport, alias: 'frame' };
    },
  } };
  el('obsPort').value = '15111';
  el('obsPort').reportValidity = () => true;
  const ui = CaptureUI.mount({ document: doc, window: win, $: el, startPolling: false,
    navigator: { clipboard: { writeText: async value => copies.push(value) } },
    localStorage: { getItem: () => null, setItem: (_, value) => saved.push(value) },
  });
  await new Promise(setImmediate);
  assert.equal(el('obsUrl').value, 'udp://127.0.0.1:15111');
  el('obsDestLan').checked = true;
  el('obsDestLan').onchange();
  el('obsReceiver').value = '192.168.1.30';
  el('obsReceiver').onchange();
  assert.equal(el('obsSrtHint').hidden, false);
  assert.equal(el('obsUrl').hidden, true);
  const click = id => el(id).onclick({ currentTarget: el(id) });
  await click('obsBtn');
  assert.equal(starts.length, 0);
  await click('obsCopyUrl');
  const url = new URL(copies[0]);
  assert.equal(url.protocol, 'srt:');
  assert.equal(url.host, '0.0.0.0:15111');
  assert.equal(url.searchParams.get('mode'), 'listener');
  assert.equal(url.searchParams.get('pbkeylen'), '32');
  assert.equal(url.searchParams.get('enforced_encryption'), '1');
  const key = url.searchParams.get('passphrase');
  assert.match(key, /^[a-f0-9]{64}$/);
  await click('obsBtn');
  assert.deepEqual(starts, [[15111, '192.168.1.30', 'srt', key, false]]);
  assert.equal(el('obsTransport').disabled, true);
  assert.match(el('obsStatus').textContent, /encrypted SRT/);
  assert.ok(!JSON.stringify([el('obsUrl').value, el('obsStatus').textContent, saved]).includes(key));
  ui.destroy();
});

test('Live joins a running OBS source without opening SSH and detaches independently', async () => {
  const f = obsFixture();
  f.state('running');
  f.ui.toggleLive(true);
  await Promise.resolve();
  f.readers.get(1)(new Uint8Array([0, 0, 1, 9, 0xf0, 0, 0, 1, 0x67, 66, 0, 31, 0, 0, 1, 0x65]));
  await Promise.resolve();
  assert.equal(f.chunks[0].type, 'key');
  f.ui.toggleLive(false);
  assert.deepEqual(f.closed, [1]);
  assert.equal(f.streams.length, 0);
  f.ui.destroy();
});

test('starting OBS replaces the Live stream, stopping OBS restores it, and panels stay separate', async () => {
  const f = obsFixture();
  f.ui.toggleLive(true);
  f.state('starting');
  assert.equal(f.streams[0].signal.aborted, false);
  f.state('running');
  await Promise.resolve();
  assert.equal(f.streams[0].signal.aborted, true);
  assert.equal(f.readers.size, 1);
  f.state('stopping');
  f.state('idle');
  await Promise.resolve();
  assert.deepEqual(f.closed, [1]);
  assert.equal(f.streams.length, 2);
  assert.equal(f.ui.live, true);
  f.ui.toggleLive(false);
  f.ui.view = 'flat';
  f.ui.desk.panels = [{ display: ':0', window: '0x123' }];
  f.ui.toggleLive(true);
  f.state('running');
  assert.match(f.streams[2].url, /src=panel/);
  assert.equal(f.streams[2].signal.aborted, false);
  f.ui.destroy();
});

test('a lost OBS preview falls back to Live while a cancelled late preview stays off', async () => {
  const f = obsFixture();
  f.state('running');
  f.ui.toggleLive(true);
  await Promise.resolve();
  f.readers.get(1)(null);
  await new Promise(setImmediate);
  f.state('failed');
  assert.equal(f.streams.length, 1);
  assert.equal(f.streams[0].signal.aborted, false);
  f.ui.toggleLive(false);
  f.state('running');
  f.ui.toggleLive(true);
  f.ui.toggleLive(false);
  await Promise.resolve();
  assert.deepEqual(f.closed, [1, 2]);
  assert.equal(f.streams.length, 1);
  f.ui.destroy();
});

test('StoreUI exports Flatpak quick picks, First-Day Essentials, Steam & source helpers, and mounts cleanly', () => {
  assert.ok(Array.isArray(StoreUI.QUICK) && StoreUI.QUICK.length >= 6);
  assert.ok(Array.isArray(StoreUI.FIRST_DAY_ITEMS) && StoreUI.FIRST_DAY_ITEMS.length >= 3);
  assert.equal(StoreUI.STEAM_TAG_LIMIT, 5);
  assert.deepEqual(StoreUI.installLinkRequest('https://example.com/a.apk'), { kind: 'url', target: 'https://example.com/a.apk' });
  assert.throws(() => StoreUI.installLinkRequest('javascript:alert(1)'));
  assert.equal(StoreUI.price({ final: 1999, initial: 1999, discount: 0, currency: '' }), '19.99');
  assert.equal(StoreUI.decodeLenient('abc%20def%ZZ'), 'abc def%ZZ');

  const { doc, win, el } = mockDom();
  const shared = { state: null, stateRead: { valid: true, error: null }, online: true, devGen: 1 };
  const ui = StoreUI.mount({
    document: doc,
    window: win,
    location: win.location,
    $: el,
    shared,
    bind: false,
  });
  ui.renderFirstDay({ hostname: 'Frame', flatpaks: [{ id: StoreUI.FIRST_DAY_ITEMS[0].flatpak }] });
  assert.equal(el('firstDayCard').hidden, false);
  assert.match(el('firstDayList').innerHTML, /Installed/);
  ui.destroy();
});

test('InputPad exports EVDEV/key helpers and mounts cleanly in Node', async () => {
  assert.deepEqual(InputPad.padKey({ code: 'KeyA', key: 'a' }), { key: 'a' });
  assert.deepEqual(InputPad.padKey({ code: 'Enter', key: 'Enter' }), { specialKey: 12 });
  assert.equal(InputPad.padKey({ code: 'Unknown', key: 'Dead' }), null);
  assert.deepEqual(
    InputPad.ctrlKeepable([{ dx: 5, dy: 5 }, { fx: 0.2, fy: 0.3 }, { fx: 0.4, fy: 0.5 }, { button: 1, down: true }]),
    [{ fx: 0.4, fy: 0.5 }, { button: 1, down: true }],
  );

  const { doc, win, el } = mockDom();
  const sent = [];
  const ui = InputPad.mount({
    document: doc,
    window: win,
    $: el,
    api: async (p, body) => { sent.push({ p, body }); return { state: 'on' }; },
    bind: false,
  });
  ui.pad.state = 'ready';
  ui.padSend({ specialKey: 12 });
  await Promise.resolve();
  assert.equal(sent.length, 1);
  assert.equal(sent[0].p, '/api/input');
  assert.deepEqual(sent[0].body.events, [{ specialKey: 12 }]);
  ui.destroy();
});

test('CaptureUI binds URLApi.revokeObjectURL receiver when revoking shot thumbnails', async () => {
  const { doc, win, el } = mockDom();
  const revoked = [];
  const URLApi = {
    tag: 'mock-url',
    revokeObjectURL(url) {
      assert.equal(this, URLApi, 'revokeObjectURL must preserve URLApi receiver');
      revoked.push(url);
    },
  };
  const ui = CaptureUI.mount({
    document: doc,
    window: win,
    $: el,
    URL: URLApi,
    shared: { state: null, online: true },
    startPolling: false,
  });
  ui.shots.thumbs.set('s1', Promise.resolve('blob:one'));
  ui.shots.thumbs.set('s2', Promise.resolve('blob:two'));
  ui.shots.list = [{ id: 's1', appid: 0, time: 1700000000, saved: false }];
  ui.drawShots();
  await Promise.resolve();
  assert.deepEqual(revoked, ['blob:two']);
  ui.resetShots();
  await Promise.resolve();
  assert.deepEqual(revoked, ['blob:two', 'blob:one']);
  ui.destroy();
});

test('full-boot wiring of 4 UMD scripts + ui/index.html inline scripts mutates connUI.tabDirty without global tabDirty', async () => {
  const { doc, win, el } = mockDom();
  const origEl = el;
  const richEl = id => {
    const node = origEl(id);
    if (!node._bootPatched) {
      node._bootPatched = true;
      node.firstElementChild = { style: {} };
      node.lastElementChild = { remove() {} };
      node.childElementCount = 0;
      node.tagName = 'DIV';
      node.replaceChildren = () => {};
      node.matches = () => false;
      node.closest = () => null;
      node.querySelector = () => richEl(id + ':child');
      node.getBoundingClientRect = () => ({ left: 0, top: 0, width: 100, height: 100 });
      node.setSelectionRange = () => {};
    }
    return node;
  };
  doc.getElementById = richEl;
  doc.createElement = tag => ({ ...richEl('created:' + tag + ':' + Math.random()), tagName: String(tag).toUpperCase() });
  doc.scrollingElement = { scrollTop: 0, scrollTo() {} };
  doc.documentElement = { style: {}, dataset: {} };
  doc.body.classList = richEl('body').classList;

  const makeStorage = () => {
    const m = new Map();
    return {
      getItem: k => (m.has(k) ? m.get(k) : null),
      setItem: (k, v) => m.set(k, String(v)),
      removeItem: k => m.delete(k),
    };
  };

  let nextTitles = async () => ({ ok: true, status: 200, json: async () => ({ titles: [] }) });
  let nextDisplays = async () => ({ ok: true, status: 200, json: async () => ({ instances: [] }) });
  const okJson = data => ({ ok: true, status: 200, json: async () => data });
  const fetchMock = async (url) => {
    if (url === '/api/titles') return nextTitles();
    if (url === '/api/android/displays') return nextDisplays();
    if (url === '/api/host') return okJson({ os: 'Linux', computer: 'PC', mobile: false });
    if (url === '/api/queue') return okJson({ jobs: [] });
    if (url === '/api/input') return okJson({ state: 'off' });
    if (url === '/api/sync') return okJson({ screenshots: false, clips: false });
    if (url === '/api/record') return okJson({ state: 'idle' });
    if (url === '/api/devices') return okJson({ devices: [] });
    if (url === '/api/telemetry') return okJson({ enabled: false });
    if (url === '/api/comfort') return okJson({ active: false });
    if (url.startsWith('/api/android/sources')) return okJson({ sources: [] });
    if (url.startsWith('/api/android/reports')) return okJson({ reports: [], shared: false });
    if (url.startsWith('/api/android/catalog') || url.startsWith('/api/android/search')) return okJson({ apps: [], total: 0 });
    if (url.startsWith('/api/android/apps') || url === '/api/android') return okJson({ apps: [] });
    if (url.startsWith('/api/sources')) return okJson({ sources: [], items: [], apps: [] });
    if (url.startsWith('/api/meta')) return okJson({ apps: [], available: false });
    if (url === '/api/status') return { ok: false, status: 503, json: async () => ({ error: 'offline', offline: true }) };
    return okJson({});
  };

  class StubEventSource { close() {} addEventListener() {} }
  class StubWebSocket { close() {} addEventListener() {} send() {} }
  class StubImage { set src(_v) {} }

  const ctx = vm.createContext({
    document: doc,
    location: { search: '', hash: '#apps', origin: 'http://127.0.0.1:8765', protocol: 'http:', host: '127.0.0.1:8765' },
    history: win.history,
    navigator: { platform: 'Linux', clipboard: { writeText: async () => {} } },
    localStorage: makeStorage(),
    sessionStorage: makeStorage(),
    fetch: fetchMock,
    URL,
    URLSearchParams,
    Blob,
    EventSource: StubEventSource,
    WebSocket: StubWebSocket,
    Image: StubImage,
    AbortController,
    crypto: webcrypto,
    console,
    getComputedStyle: () => ({ overflowY: 'auto' }),
    matchMedia: () => ({ matches: false, addEventListener() {} }),
    requestAnimationFrame: () => 0,
    cancelAnimationFrame: () => {},
    setTimeout: () => 0,
    clearTimeout: () => {},
    setInterval: () => 0,
    clearInterval: () => {},
    confirm: () => true,
    alert: () => {},
    addEventListener: () => {},
    removeEventListener: () => {},
    scrollY: 0,
    scrollTo: () => {},
    innerHeight: 900,
    innerWidth: 1200,
  });
  ctx.window = ctx;
  ctx.self = ctx;
  ctx.globalThis = ctx;

  // Load the 4 UMD scripts as browser globals (no module/exports).
  for (const rel of ['ui/connection-ui.js', 'ui/capture-ui.js', 'ui/store-ui.js', 'ui/input-pad.js']) {
    const code = fs.readFileSync(path.join(ROOT, rel), 'utf8');
    vm.runInContext(code, ctx, { filename: rel });
  }

  // Execute the two main inline scripts from ui/index.html (core app + 4-module mount).
  const inlineScripts = [...html.matchAll(/<script>([\s\S]*?)<\/script>/g)].map(m => m[1]);
  assert.ok(inlineScripts.length >= 2, 'expected main + mount inline scripts in ui/index.html');
  vm.runInContext(inlineScripts[0], ctx, { filename: 'ui/index.html#main' });
  vm.runInContext(inlineScripts[1], ctx, { filename: 'ui/index.html#mount' });

  // Verify no legacy global tabDirty exists and all 4 controllers mounted.
  assert.equal(vm.runInContext('typeof tabDirty', ctx), 'undefined');
  assert.ok(ctx.frameConnectionUI && ctx.frameConnectionUI.tabDirty, 'connUI.tabDirty mounted');
  assert.ok(ctx.frameCaptureUI && ctx.frameStoreUI && ctx.frameInputPad, 'all 4 UI modules mounted');

  const tabDirty = ctx.frameConnectionUI.tabDirty;

  // loadTitles(): clears connUI.tabDirty.titles on success, restores on failure.
  tabDirty.titles = true;
  nextTitles = async () => ({ ok: true, status: 200, json: async () => ({ titles: [{ id: 'demo', name: 'Demo', runtime_label: 'Proton', target: '' }] }) });
  await vm.runInContext('loadTitles()', ctx);
  assert.equal(tabDirty.titles, false, 'loadTitles() clears connUI.tabDirty.titles on success');

  tabDirty.titles = true;
  nextTitles = async () => ({ ok: false, status: 503, json: async () => ({ error: 'offline', offline: true }) });
  await vm.runInContext('loadTitles()', ctx);
  assert.equal(tabDirty.titles, true, 'loadTitles() restores connUI.tabDirty.titles on failure');

  // loadDisplays(): clears connUI.tabDirty.displays on success, restores on failure.
  tabDirty.displays = true;
  nextDisplays = async () => ({ ok: true, status: 200, json: async () => ({ instances: [] }) });
  await vm.runInContext('loadDisplays()', ctx);
  assert.equal(tabDirty.displays, false, 'loadDisplays() clears connUI.tabDirty.displays on success');

  tabDirty.displays = true;
  nextDisplays = async () => ({ ok: false, status: 503, json: async () => ({ error: 'offline', offline: true }) });
  await vm.runInContext('loadDisplays()', ctx);
  assert.equal(tabDirty.displays, true, 'loadDisplays() restores connUI.tabDirty.displays on failure');

  // Stale loadDisplays() failure must not re-dirty connUI.tabDirty.displays after a newer success.
  let rejectOlder;
  nextDisplays = () => new Promise((_res, rej) => { rejectOlder = rej; });
  const older = vm.runInContext('loadDisplays()', ctx);
  nextDisplays = async () => ({ ok: true, status: 200, json: async () => ({ instances: [] }) });
  const newer = vm.runInContext('loadDisplays()', ctx);
  await newer;
  assert.equal(tabDirty.displays, false);
  rejectOlder(new Error('stale failure'));
  await older;
  assert.equal(tabDirty.displays, false, 'stale loadDisplays() failure must not re-dirty connUI.tabDirty.displays');

  for (let i = 0; i < 6; i++) await new Promise(r => setImmediate(r));
  ctx.frameConnectionUI.destroy();
  ctx.frameCaptureUI.destroy();
  ctx.frameStoreUI.destroy();
  ctx.frameInputPad.destroy();
});

test('OBS retries keep Stop available, lock the destination and reset per-session measurements', async () => {
  const { doc, win, el } = mockDom();
  let update, started, stopped = 0;
  const state = (state, retry = 0) => ({ state, supported: true, port: 15099, receiver: '127.0.0.1',
    alias: 'frame', transport: 'udp', recovery: true, retry });
  win.frameApp = { obs: {
    status: async () => ({ state: 'idle', supported: true }),
    onState(fn) { update = fn; },
    async start(...args) { started = args; return state('running'); },
    async stop() { stopped++; return state('idle'); },
  } };
  const ui = CaptureUI.mount({ document: doc, window: win, $: el, startPolling: false });
  await new Promise(setImmediate);
  el('obsPort').value = '15099';
  el('obsPort').reportValidity = () => true;
  const click = () => el('obsBtn').onclick({ currentTarget: el('obsBtn') });
  el('obsRecover').checked = true;
  await click();
  assert.deepEqual(started, [15099, '127.0.0.1', 'udp', undefined, true]);
  el('obsFps').value = '0';
  el('obsCamera').value = '24';
  el('obsMic').value = '18';
  el('obsMic').oninput();
  assert.match(el('obsDelays').textContent, /frame rate/);
  el('obsFps').value = '29.97';
  el('obsFps').oninput();
  assert.equal(el('obsDelays').textContent, 'Camera delay +801 ms · Mic sync offset +601 ms');
  el('obsMic').value = '-1';
  el('obsMic').oninput();
  assert.match(el('obsDelays').textContent, /zero or more/);
  el('obsMic').value = '';
  el('obsMic').oninput();
  assert.equal(el('obsDelays').textContent, 'Camera delay +801 ms');
  update(state('reconnecting', 1));
  assert.equal(el('obsDelays').textContent, '');
  assert.equal(el('obsCamera').value, '');
  assert.equal(el('obsReceiver').disabled, true);
  assert.equal(el('obsRecover').disabled, true);
  assert.equal(el('obsBtn').textContent, 'Stop OBS source');
  assert.equal(el('obsBtn').disabled, false);
  update(state('running', 1));
  assert.match(el('obsStatus').textContent, /sync again/);
  update(state('reconnecting', 2));
  await click();
  assert.equal(stopped, 1);
  assert.equal(el('obsRecover').checked, false);
  assert.equal(el('obsPort').disabled, false);
  el('obsDestLan').checked = true;
  el('obsTransport').value = 'udp';
  el('obsTransport').onchange();
  assert.equal(el('obsRecoveryRow').hidden, true);
  ui.destroy();
});

test('OBS stops when the selected login changes, not on a temporary loss of connection', async () => {
  const { doc, win, el } = mockDom();
  let stops = 0;
  win.frameApp = { obs: { async stop() { stops++; } } };
  const ui = ConnectionUI.mount({ document: doc, window: win, $: el, startPolling: false,
    api: async () => ({ devices: [] }),
  });
  const route = { device: { id: 'frame', name: 'Frame' }, route_generation: 4, phase: 'connecting' };
  ui.onConnection(route);
  ui.onConnection({ ...route, phase: 'failed' });
  assert.equal(stops, 0);
  ui.onConnection({ ...route, route_generation: 5 });
  assert.equal(stops, 1);
  await new Promise(setImmediate);
  ui.destroy();
});
