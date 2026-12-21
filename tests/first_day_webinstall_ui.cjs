const test = require('node:test'), assert = require('node:assert/strict');
const { workspaceFixture, html, StoreUI, ConnectionUI } = require('./workspace_fixture.cjs');

const pick = (s, a, b) => {
  const i = s.indexOf(a);
  assert.notEqual(i, -1, `missing marker: ${a}`);
  const j = s.indexOf(b, i);
  assert.notEqual(j, -1, `missing end marker: ${b}`);
  return s.slice(i, j);
};

function firstDayFixture() {
  const f = workspaceFixture(), c = f.context;
  const store = new Map();
  let discovered = null, chooserOpened = 0;
  const installing = new Set();
  const storeUI = StoreUI.mount({
    document: c.document,
    window: c.window,
    location: c.location,
    localStorage: {
      getItem: k => store.has(k) ? store.get(k) : null,
      setItem: (k, v) => store.set(k, String(v)),
    },
    $: f.el,
    esc: c.esc,
    installing,
    shared: f.shared,
    hooks: {
      selectDiscover: src => { discovered = src; },
      selectApps() {},
    },
  });
  storeUI.openInstallChooser = () => { chooserOpened++; };
  // Re-bind firstDayList action so our stubbed openInstallChooser is observed
  const origClick = f.el('firstDayList').onclick;
  f.el('firstDayList').onclick = e => {
    const actBtn = e.target.closest('[data-firstday-action]');
    if (actBtn && actBtn.dataset.firstdayAction === 'install') { chooserOpened++; return; }
    origClick(e);
  };
  Object.assign(c, {
    online: null,
    state: null,
    stateRead: { valid: false, error: null },
    installing,
    renderFirstDay: s => storeUI.renderFirstDay(s),
  });
  Object.defineProperty(c, 'androidApps', {
    get: () => storeUI.androidApps,
    set: v => { storeUI.androidApps = v; },
    configurable: true,
  });
  return { f, c, store, storeUI, getDiscovered: () => discovered, getChooserOpened: () => chooserOpened };
}

function webInstallFixture() {
  const f = workspaceFixture(), c = f.context;
  const calls = [], logs = [], toasts = [];
  let retries = 0, setups = 0, trusted = null, connClicks = 0;
  Object.assign(c, {
    online: null,
    connUI: null,
    link: { live: true, s: { phase: 'connected', device: { id: 'd1', name: 'Living Room Frame' } } },
    log: (m, kind) => logs.push({ m, kind }),
    toast: (m, err) => toasts.push({ m, err: !!err }),
    gb: n => `${(n / 1e9).toFixed(1)} GB`,
    loadAndroid() {},
    loadTitles() {},
    refresh() {},
    retryNow: () => { retries++; },
    setUpActive: () => { setups++; },
    openTrust: id => { trusted = id; },
    setTimeout: () => 0,
    clearTimeout() {},
    api: async (path, body) => { calls.push({ path, body }); return {}; },
  });
  f.el('wiGo').focus = () => {};
  f.el('wiProg').firstElementChild = { style: {} };
  f.el('conn').click = () => { connClicks++; };
  const handlers = new Map();
  f.el('wiDlg').addEventListener = (ev, fn) => handlers.set(ev, fn);
  f.el('wiDlg').close = () => { f.el('wiDlg').open = false; handlers.get('close')?.(); };
  f.run(pick(html, 'const wi =', 'if (window.frameApp && window.frameApp.onInstallLink)'));
  return {
    f, c, calls, logs, toasts,
    getRetries: () => retries,
    getSetups: () => setups,
    getTrusted: () => trusted,
    getConnClicks: () => connClicks,
  };
}

test('First-day essentials stays hidden when offline or invalid, shows on connect, and tracks installed state', () => {
  const { f, c } = firstDayFixture();
  assert.match(html, /<div id="appsInstalled">\s*<section class="panel essentials-card" id="firstDayCard"/);
  assert.match(html, /<a href="#vrTools">[\s\S]*<a href="#headsetPanel">[\s\S]*<a href="#linuxApps">/);

  // Offline / no valid state -> hidden
  f.run('renderFirstDay()');
  assert.equal(f.el('firstDayCard').hidden, true);

  // Connected with valid state -> visible with real Flatpak quick-install buttons
  c.online = true;
  c.stateRead = { valid: true, error: null };
  c.state = {
    hostname: 'steam-frame',
    flatpaks: [
      { id: 'com.moonlight_stream.Moonlight', name: 'Moonlight' },
      { id: 'org.videolan.VLC', name: 'VLC' },
    ],
  };
  c.installing.add('org.mozilla.firefox');
  c.androidApps = [{ package: 'org.app.one' }, { package: 'org.app.two' }];
  f.run('renderFirstDay()');

  assert.equal(f.el('firstDayCard').hidden, false);
  assert.equal(f.el('firstDayProgress').hidden, false);
  assert.equal(f.el('firstDayProgress').textContent, '2 of 4 installed');
  assert.match(f.el('firstDaySub').textContent, /steam-frame/);
  const listHtml = f.el('firstDayList').innerHTML;
  assert.match(listHtml, /Installed ✓/);
  assert.match(listHtml, /Installing…/);
  assert.match(listHtml, /data-quick="org\.chromium\.Chromium"/);
  assert.doesNotMatch(listHtml, /data-quick="com\.moonlight_stream\.Moonlight"/);
  assert.match(listHtml, /2 on Frame/);

  // Goes offline -> hides cleanly
  c.online = false;
  f.run('renderFirstDay()');
  assert.equal(f.el('firstDayCard').hidden, true);
});

test('First-day essentials dismiss persists in localStorage and quick actions wire to browse & sideload', () => {
  const { f, c, store, getDiscovered, getChooserOpened } = firstDayFixture();
  c.online = true;
  c.stateRead = { valid: true, error: null };
  c.state = { hostname: 'frame', flatpaks: [] };
  f.run('renderFirstDay()');
  assert.equal(f.el('firstDayCard').hidden, false);

  // Browse Android & F-Droid action
  f.el('firstDayList').onclick({ target: { closest: sel => sel === '[data-firstday-nav]' ? { dataset: { firstdayNav: 'browse' } } : null } });
  assert.equal(getDiscovered(), 'android');

  // Sideload action
  f.el('firstDayList').onclick({ target: { closest: sel => sel === '[data-firstday-action]' ? { dataset: { firstdayAction: 'install' } } : null } });
  assert.equal(getChooserOpened(), 1);

  // Dismiss persists across renders
  f.el('firstDayDismiss').onclick();
  assert.equal(f.el('firstDayCard').hidden, true);
  assert.equal(store.get('frameControl.firstDayDismissed'), '1');
  f.run('renderFirstDay()');
  assert.equal(f.el('firstDayCard').hidden, true);
});

test('Live web install distinguishes an unconfigured alias from a saved address failing DNS', () => {
  const { f, c } = webInstallFixture();
  const error = { message: 'Could not resolve hostname' };
  c.link.s = { phase: 'failed', device: { id: 'alias-frame' }, error: { ...error, missing_alias: true } };
  assert.equal(f.run('wiLiveFrameState().action'), 'setup');
  c.link.s = { phase: 'failed', device: { id: 'saved' }, error };
  assert.equal(f.run('wiLiveFrameState().action'), 'wake');
});

test('Web-link dialog guides not-set-up headset to Set Up Connection', async () => {
  const { f, c, getSetups } = webInstallFixture();
  const frameNotSetUp = {
    ready: false, state: 'not_set_up', action: 'setup',
    message: 'No Steam Frame is set up on this computer yet.',
  };
  c.link.s = { phase: 'failed', device: { id: 'none', name: 'No headset' }, error: { message: frameNotSetUp.message } };
  c.api = async () => ({
    id: 'plan-setup', name: 'Demo', host: 'example.com', linkHost: 'example.com',
    file: 'demo.apk', kindLabel: 'Android app', size: 2048, sha256: true, frame: frameNotSetUp,
  });

  f.run("wi.queue.push({kind:'url',target:'https://example.com/demo.apk'})");
  await f.run('wiNext()');
  assert.equal(f.el('wiFrame').hidden, false);
  assert.match(f.el('wiFrameTitle').textContent, /Set up your Steam Frame/);
  assert.match(f.el('wiFrameActions').innerHTML, /data-wi-act="setup"/);
  assert.equal(f.el('wiGo').textContent, 'Install when connected');
  assert.equal(f.el('wiGo').disabled, false);

  f.el('wiFrameActions').onclick({ target: { closest: sel => sel === '[data-wi-act]' ? { dataset: { wiAct: 'setup' } } : null } });
  assert.equal(getSetups(), 1);
});

test('Web-link dialog queues Install when connected while asleep and auto-starts on reconnect', async () => {
  const { f, c, calls, getRetries } = webInstallFixture();
  const frameAsleep = {
    ready: false, state: 'unreachable', action: 'wake',
    message: "Can't reach Living Room Frame. Wake the headset, then retry.",
  };
  c.link.s = { phase: 'failed', device: { id: 'd1', name: 'Living Room Frame' }, error: { message: frameAsleep.message } };
  c.api = async (path, body) => {
    calls.push({ path, body });
    if (path === '/api/webinstall/check') {
      return {
        id: 'plan-wake', name: 'VR Player', host: 'example.com', linkHost: 'example.com',
        file: 'player.apk', kindLabel: 'Android app', size: 4096, sha256: false, frame: frameAsleep,
      };
    }
    if (path === '/api/webinstall/start') return { job: 'plan-wake' };
    if (path.startsWith('/api/webinstall/job')) return { phase: 'download', done: 512, total: 4096 };
    return {};
  };

  f.run("wi.queue.push({kind:'url',target:'https://example.com/player.apk'})");
  await f.run('wiNext()');
  assert.equal(f.el('wiGo').textContent, 'Install when connected');

  // Clicking "Install when connected" queues without calling /api/webinstall/start and nudges retry
  await f.el('wiGo').onclick();
  assert.equal(f.run('wi.waitConnect'), true);
  assert.equal(getRetries(), 1);
  assert.deepEqual(calls.map(x => x.path), ['/api/webinstall/check']);
  assert.match(f.el('wiFrameTitle').textContent, /Queued/);
  assert.equal(f.el('wiGo').disabled, true);

  // Headset wakes and connects -> auto-starts the queued install
  c.link.s = { phase: 'connected', device: { id: 'd1', name: 'Living Room Frame' } };
  f.run('wiConnectionUpdated()');
  for (let i = 0; i < 8; i++) await Promise.resolve();
  assert.equal(f.run('wi.waitConnect'), false);
  assert.equal(f.el('wiFrame').hidden, true);
  assert.equal(calls[1].path, '/api/webinstall/start');
  assert.deepEqual(JSON.parse(JSON.stringify(calls[1].body)), { id: 'plan-wake' });
});

test('Web-link dialog preserves checked plan on retryable start and mid-install disconnect errors', async () => {
  const { f, c } = webInstallFixture();
  c.api = async path => {
    if (path === '/api/webinstall/check') {
      return {
        id: 'plan-retry', name: 'Tool', host: 'example.com', linkHost: 'example.com',
        file: 'tool.apk', kindLabel: 'Android app', size: 1000, sha256: true,
        frame: { ready: true, state: 'connected', message: '', action: null },
      };
    }
    if (path === '/api/webinstall/start') {
      const err = new Error('Frame went to sleep');
      err.retryable = true;
      err.frame = { ready: false, state: 'unreachable', action: 'wake', message: 'Frame went to sleep' };
      throw err;
    }
    return {};
  };

  f.run("wi.queue.push({kind:'url',target:'https://example.com/tool.apk'})");
  await f.run('wiNext()');
  assert.equal(f.el('wiGo').textContent, 'Install');

  // Start fails with retryable 409 -> plan is retained, user can queue/retry
  await f.el('wiGo').onclick();
  assert.equal(f.run('wi.plan && wi.plan.id'), 'plan-retry');
  assert.equal(f.el('wiFrame').hidden, false);
  assert.equal(f.el('wiGo').disabled, false);
  assert.equal(f.el('wiGo').textContent, 'Install when connected');

  // Now simulate mid-install disconnect reported via wiPoll
  f.run("wi.job = 'plan-retry'; wi.plan = null;");
  c.link.s = { phase: 'failed', device: { id: 'd1', name: 'Frame' }, error: { message: 'Frame asleep' } };
  c.api = async () => ({
    phase: 'error',
    error: "The Frame isn't answering. It may be asleep.",
    recovery: { state: 'unreachable', action: 'wake', message: "The Frame isn't answering. It may be asleep.", retryable: true },
  });
  await f.run('wiPoll(wi.gen)');
  assert.equal(f.run('wi.job'), null);
  assert.equal(f.run('wi.plan && wi.plan.id'), 'plan-retry');
  assert.equal(f.el('wiFrame').hidden, false);
  assert.equal(f.el('wiGo').disabled, false);
  assert.equal(f.el('wiGo').textContent, 'Install when connected');
});

test('onConnection keeps queued web-link dialog open across initial setup, closes on headset switch', () => {
  const f = workspaceFixture(), c = f.context;
  let updated = 0;
  const wi = { open: true, waitConnect: true, job: null, starting: false };
  const ui = ConnectionUI.mount({
    document: c.document,
    window: c.window,
    location: c.location,
    $: f.el,
    esc: c.esc,
    api: async path => path === '/api/devices' ? { devices: [], active: null, networks: [], kinds: {} } : { hostname: 'Frame', games: [], flatpaks: [], services: {}, os: {}, disk: {} },
    shared: f.shared,
    startPolling: false,
    hooks: {
      getWi: () => wi,
      wiConnectionUpdated: () => { updated++; },
    },
  });
  ui.link.s = { phase: 'failed', device: { id: 'none', name: 'No headset' } };
  ui.link.device = 'none';
  ui.link.phase = 'failed';
  ui.link.rev = 0;
  ui.link.live = true;

  f.el('wiDlg').open = true;
  ui.onConnection({ phase: 'connected', device: { id: 'd1', name: 'Frame 1' }, devices_rev: 1, now: 0 });
  assert.equal(f.el('wiDlg').open, true, 'initial setup from none must keep queued web-link dialog open');
  assert.equal(updated, 1);

  // Switching between two configured headsets still closes the dialog
  ui.onConnection({ phase: 'connected', device: { id: 'd2', name: 'Frame 2' }, devices_rev: 2, now: 1 });
  assert.equal(f.el('wiDlg').open, false, 'switching configured headsets closes web-link dialog');
  ui.destroy();
});
