const test = require('node:test');
const assert = require('node:assert/strict');
const { workspaceFixture, html, ConnectionUI, CaptureUI, StoreUI } = require('./workspace_fixture.cjs');

const deferred = () => {
  let resolve, reject;
  const promise = new Promise((ok, bad) => { resolve = ok; reject = bad; });
  return { promise, resolve, reject };
};

function mountStore(f, extra = {}) {
  const { hooks: extraHooks, ...rest } = extra;
  const storeUI = StoreUI.mount({
    document: f.context.document,
    window: f.context.window,
    location: f.context.location,
    $: f.el,
    esc: f.context.esc,
    shared: f.shared,
    installing: f.context.installing || new Set(),
    api: (...a) => f.context.api(...a),
    act: (...a) => f.context.act(...a),
    runJob: (...a) => f.context.runJob(...a),
    log: (...a) => f.context.log?.(...a),
    toast: (...a) => f.context.toast?.(...a),
    failed: (...a) => f.context.failed?.(...a),
    setTimeout: (...a) => (f.context.setTimeout || setTimeout)(...a),
    clearTimeout: (...a) => (f.context.clearTimeout || clearTimeout)(...a),
    hooks: {
      getPage: () => f.connUI.page,
      getTabDirty: () => f.connUI.tabDirty,
      getWi: () => f.context.wi,
      wiNext: () => f.context.wiNext(),
      sendFiles: files => f.context.sendFiles(files),
      showPage: () => f.context.showPage(),
      selectApps: (...a) => f.connUI.selectApps(...a),
      selectLibrary: (...a) => f.connUI.selectLibrary(...a),
      renderHome: () => f.context.renderHome(),
      loadReports: () => f.context.loadReports?.(),
      ...extraHooks,
    },
    ...rest,
  });
  f.storeUI = storeUI;
  f.context.storeUI = storeUI;
  f.context.gm = storeUI.gm;
  f.context.sourceState = storeUI.sourceState;
  f.context.setGameSource = src => storeUI.setGameSource(src);
  f.context.searchStore = (...a) => storeUI.searchStore(...a);
  f.context.openInstallChooser = () => storeUI.openInstallChooser();
  return storeUI;
}

function mountCapture(f, extra = {}) {
  const { hooks: extraHooks, ...rest } = extra;
  const capUI = CaptureUI.mount({
    document: f.context.document,
    window: f.context.window,
    location: f.context.location,
    $: f.el,
    esc: f.context.esc,
    shared: f.shared,
    api: (...a) => f.context.api(...a),
    fetch: (...a) => f.context.fetch(...a),
    log: (...a) => f.context.log?.(...a),
    toast: (...a) => f.context.toast?.(...a),
    failed: (...a) => f.context.failed?.(...a),
    URL: f.context.URL,
    Image: f.context.Image,
    startPolling: false,
    hooks: {
      getPage: () => f.connUI.page,
      getTabDirty: () => f.connUI.tabDirty,
      showPage: () => f.context.showPage(),
      isCtrlOn: () => !!f.context.ctrl?.on,
      ...extraHooks,
    },
    ...rest,
  });
  f.captureUI = capUI;
  f.context.captureUI = capUI;
  return capUI;
}

function installFixture() {
  const f = workspaceFixture();
  Object.assign(f.context, {
    wi: { queue: [] },
    wiNext() { f.calls.push(['review']); },
    sendFiles: files => f.calls.push(['files', files]),
  });
  mountStore(f);
  return f;
}

test('Add / Install retains cancellation and hands chosen files to the existing transfer flow', () => {
  const f = installFixture(), input = f.el('installFileInput');
  let clicks = 0;
  input.click = () => clicks++;
  f.storeUI.openInstallChooser();
  f.el('installChooseFile').onclick();
  assert.equal(clicks, 1);
  input.files = [];
  input.onchange();
  assert.equal(f.el('installChooser').open, true);
  assert.equal(f.calls.length, 0);
  const files = [{ name: 'game.zip' }, { name: 'player.apk' }];
  input.files = files;
  input.value = 'chosen';
  input.onchange();
  assert.equal(f.el('installChooser').open, false);
  assert.equal(f.context.location.hash, '#transfer');
  assert.equal(input.value, '');
  assert.deepEqual(Array.from(f.calls[0][1]), files);
});

test('chooser destinations reapply explicit views when their hash is already active', () => {
  const cases = [
    ['#appStore', "selectApps('installed')", f => assert.equal(f.el('appStore').hidden, false)],
    ['#linuxApps', "selectApps('browse')", f => assert.equal(f.el('appsLinux').hidden, false)],
    ['#getgames', "selectLibrary('all','installed')", f => assert.equal(f.context.gm.src, 'owned')],
    ['#steamStore', "selectLibrary('all','owned')", f => assert.equal(f.context.gm.src, 'store')],
  ];
  for (const [hash, change, verify] of cases) {
    const f = installFixture();
    f.navigate(hash);
    f.run(change);
    f.storeUI.openInstallChooser();
    let prevented = false;
    f.el('installChooser').onclick({
      target: { closest: () => ({ getAttribute: () => hash }) },
      preventDefault() { prevented = true; },
    });
    assert.equal(prevented, true, hash);
    assert.equal(f.el('installChooser').open, false);
    verify(f);
  }
});

test('download links accept supported direct and manifest forms and reject malformed handoffs', () => {
  for (const [raw, expected] of [
    [' https://example.com/game.zip ', { kind: 'url', target: 'https://example.com/game.zip' }],
    ['frame-control://install?url=https%3A%2F%2Fexample.com%2Fapp.apk', { kind: 'url', target: 'https://example.com/app.apk' }],
    ['frame-control://install?manifest=https%3A%2F%2Fexample.com%2Fgame.json', { kind: 'manifest', target: 'https://example.com/game.json' }],
  ]) {
    assert.deepEqual(StoreUI.installLinkRequest(raw), expected);
  }
  for (const raw of [
    'file:///tmp/app.apk', 'javascript:alert(1)', 'https://user:secret@example.com/a.apk',
    'frame-control://other?url=https://example.com/a.apk', 'frame-control://install/path?url=https://example.com/a.apk',
    'frame-control://install?url=https://example.com/a.apk&manifest=https://example.com/a.json',
    'frame-control://install?url=https://example.com/a.apk&url=https://example.com/b.apk',
    'frame-control://install?manifest=garbage', 'not a URL', 'https://example.com/' + 'x'.repeat(2050),
  ]) {
    assert.throws(() => StoreUI.installLinkRequest(raw));
  }
});

test('link form queues a review only, with inline errors and a bounded waiting queue', () => {
  const f = installFixture(), submit = () => f.el('installLinkForm').onsubmit({ preventDefault() {} });
  f.storeUI.openInstallChooser();
  f.el('installUrl').value = 'invalid';
  submit();
  assert.equal(f.el('installChooser').open, true);
  assert.equal(f.el('installLinkError').hidden, false);
  assert.equal(f.context.wi.queue.length, 0);
  assert.equal(f.calls.length, 0);
  f.el('installUrl').value = 'https://example.com/game.zip';
  submit();
  assert.equal(f.el('installChooser').open, false);
  assert.equal(f.context.wi.queue.length, 1);
  assert.deepEqual(f.calls, [['review']]);
  f.context.wi.queue = Array(5).fill({ kind: 'url', target: 'https://example.com/game.zip' });
  f.storeUI.openInstallChooser();
  submit();
  assert.equal(f.el('installChooser').open, true);
  assert.equal(f.context.wi.queue.length, 5);
  assert.match(f.el('installLinkError').textContent, /Finish or close/);
});

test('link review checks metadata but starts no download before the existing confirmation', async () => {
  const f = installFixture(), writes = [];
  Object.assign(f.context, {
    log() {},
    gb: n => String(n),
    api: async (path, body) => {
      writes.push({ path, body });
      return { id: 'plan-1', name: 'Game', host: 'example.com', linkHost: 'example.com', file: 'game.zip', kindLabel: 'PC game', size: 100 };
    },
  });
  f.el('wiGo').focus = () => {};
  f.el('wiDlg').addEventListener = () => {};
  const start = html.indexOf('const wi ='), end = html.indexOf('async function wiPoll(', start);
  f.run(html.slice(start, end));
  f.run("wi.queue.push({kind:'url',target:'https://example.com/game.zip'})");
  await f.run('wiNext()');
  assert.equal(writes.length, 1);
  assert.equal(writes[0].path, '/api/webinstall/check');
  assert.equal(f.el('wiDlg').open, true);
  assert.equal(f.el('wiGo').disabled, false);
  const cancel = html.indexOf('$("wiCancel").onclick = async () =>');
  f.run(html.slice(cancel, html.indexOf('// Escape', cancel)));
  await f.el('wiCancel').onclick();
  assert.equal(f.el('wiDlg').open, false);
  assert.equal(writes.length, 1);
});

test('catalog installs retain progress, failure retry and installed-app handoff', async () => {
  const f = workspaceFixture();
  const offer = { source: 'fdroid', id: 'org.player', package: 'org.player', name: 'Player', downloadable: true, version_code: 42 };
  const writes = [];
  let success = false, refreshes = 0, opened;
  Object.assign(f.context, {
    api: async (path, body) => {
      if (path === '/api/android') { refreshes++; return { apps: [] }; }
      writes.push({ path, body });
      return { job: 'job-1' };
    },
    runJob: async (_label, _key, start, progress) => {
      await start();
      progress({ stage: 'Installing', percent: 75 });
      assert.equal(f.el('detailProgress').value, 75);
      return success ? { package: 'org.player' } : undefined;
    },
  });
  const storeUI = mountStore(f, { bind: false });
  storeUI.sourceState.detail = { app: { id: 'org.player', name: 'Player', package: 'org.player', offers: [offer] }, choice: 0 };
  await storeUI.installStoreApp();
  assert.equal(f.el('detailInstall').textContent, 'Try again');
  assert.match(f.el('detailInstallNote').textContent, /couldn't finish/);
  success = true;
  await storeUI.installStoreApp();
  assert.equal(f.el('detailInstall').textContent, 'Open in Steam');
  assert.equal(refreshes, 1);
  assert.equal(writes.length, 2);
  assert.deepEqual(writes[0], { path: '/api/sources/install', body: { source: 'fdroid', id: 'org.player', version_code: 42 } });

  storeUI.sourceState.jobs.clear();
  storeUI.androidApps = [{ package: 'org.player', label: 'Player', running: false }];
  f.el('appDetail').showModal();
  storeUI.updateInstall();
  assert.equal(f.el('detailInstall').textContent, 'View installed app');
  await storeUI.installStoreApp();
  assert.equal(storeUI.installedPackage, 'org.player');
  assert.equal(f.el('installedDetail').open, true);
  assert.equal(writes.length, 2);
  assert.equal(f.el('appDetail').open, false);
});

test('Steam actions distinguish owned installation, installed play and non-owned store handoff', () => {
  const f = workspaceFixture();
  const storeUI = mountStore(f, { bind: false });
  storeUI.gm.byId = new Map([[1, { installed: false }], [2, { installed: true }]]);
  assert.match(storeUI.gameButtons(1, 'Owned', false), /data-gm="install"/);
  assert.match(storeUI.gameButtons(2, 'Installed', false), /data-launch="2"/);
  for (const free of [false, true]) {
    const output = storeUI.gameButtons(3, 'Store', free);
    assert.match(output, free ? /Get on Steam/ : /View on Steam/);
    assert.doesNotMatch(output, /data-gm="install"/);
  }
  storeUI.gm.dl = { appid: 1, percent: 30 };
  assert.match(storeUI.gameButtons(1, 'Owned', false), /Downloading 30%/);
});

test('Apps Games Tools Settings expose installed, browse, ownership and intentional legacy routes', () => {
  const f = workspaceFixture();
  assert.deepEqual(f.links.map(a => a.getAttribute()), ['#apps', '#games', '#tools', '#settings']);
  f.navigate(''); assert.equal(f.activePage, 'apps'); assert.equal(f.el('androidLibrary').hidden, false); assert.equal(f.el('appStore').hidden, true);
  f.navigate('#games'); assert.equal(f.activePage, 'games'); assert.equal(f.el('getgames').hidden, true); assert.equal(f.el('library').hidden, false); assert.equal(f.el('sideloaded').hidden, false);
  f.navigate('#getgames'); assert.equal(f.el('getgames').hidden, false); assert.equal(f.el('library').hidden, true); assert.equal(f.context.gm.src, 'owned');
  f.navigate('#steamStore'); assert.equal(f.context.gm.src, 'store'); assert.equal(f.el('getgames').hidden, false);
  f.navigate('#appStore'); assert.equal(f.activePage, 'apps'); assert.equal(f.el('appStore').hidden, false); assert.equal(f.el('androidLibrary').hidden, true);
  f.navigate('#linuxApps'); assert.equal(f.activePage, 'apps'); assert.equal(f.el('appsLinux').hidden, false);
  f.navigate('#androidLibrary'); assert.equal(f.el('appsLinux').hidden, true); assert.equal(f.el('androidLibrary').hidden, false);
  f.navigate('#display'); assert.equal(f.activePage, 'settings'); assert.equal(f.el('androidSettings').hidden, false); assert.equal(f.el('settingsDirectory').hidden, true);
  f.navigate('#settings'); assert.equal(f.el('settingsDirectory').hidden, false); assert.equal(f.el('settingsWorkspace').hidden, true);
  for (const [route, page, primary] of [
    ['#devices', 'devices', 'settings'], ['#control', 'control', 'settings'], ['#shots', 'capture', 'tools'],
    ['#view', 'capture', 'tools'], ['#pad', 'tools', 'tools'], ['#comfort', 'tools', 'tools'],
    ['#library', 'games', 'games'], ['#discover', 'apps', 'apps'], ['#privacy', 'settings', 'settings'],
  ]) {
    f.navigate(route);
    assert.equal(f.activePage, page, route);
    assert.equal(f.run('primaryPage(page)'), primary, route);
  }
});

test('app views and game scopes restore separate scroll positions, queries and filters', () => {
  const f = workspaceFixture();
  f.navigate('#appStore'); f.el('sourceQ').value = 'video'; f.scroll(480);
  f.run("selectApps('installed')"); f.el('libQ').value = 'player'; f.scroll(220);
  f.navigate('#games'); f.scroll(160);
  f.navigate('#apps'); assert.equal(f.context.window.scrollY, 220);
  f.run("selectApps('browse')"); assert.equal(f.context.window.scrollY, 480); assert.equal(f.el('sourceQ').value, 'video'); assert.equal(f.el('libQ').value, 'player');
  f.navigate('#games'); assert.equal(f.context.window.scrollY, 160);
  f.run("selectLibrary('steam')"); f.scroll(600);
  f.run("selectLibrary('sideloaded')"); f.scroll(80);
  f.run("selectLibrary('steam')"); assert.equal(f.context.window.scrollY, 600);
  f.context.location.hash = '#apps'; f.scroll(0); f.run('showPage()');
  f.navigate('#games'); assert.equal(f.context.window.scrollY, 600);
});

test('Android browse opens Apps Browse after visiting the Steam store', () => {
  const f = workspaceFixture();
  const storeUI = mountStore(f, { bind: false });
  f.navigate('#steamStore');
  f.navigate('#androidLibrary');
  storeUI.showAndroidTab('browse');
  f.context.showPage();
  assert.equal(f.activePage, 'apps');
  assert.equal(f.el('appStore').hidden, false);
});

test('empty installed library opens Browse even when its route is already in the address bar', () => {
  const f = workspaceFixture();
  let click;
  f.el('andApps').addEventListener = (_name, fn) => { click = fn; };
  const storeUI = mountStore(f);
  f.navigate('#appStore');
  f.connUI.selectApps('installed');
  storeUI.renderLibrary();
  assert.match(f.el('andApps').innerHTML, /data-store-go="browse"/);
  assert.equal(f.el('appStore').hidden, true);
  click({ target: { closest: () => ({ dataset: { storeGo: 'browse' } }) } });
  assert.equal(f.context.location.hash, '#appStore');
  assert.equal(f.el('appStore').hidden, false);
  assert.equal(f.el('appsInstalled').hidden, true);
});

test('owned scope excludes installed games and keeps unknown compatibility visible', () => {
  const f = workspaceFixture();
  const storeUI = mountStore(f, { bind: false });
  const gm = storeUI.gm;
  Object.assign(gm, {
    owned: [
      { id: 1, installed: true, name: 'Installed', frame: 3, sort: 'installed' },
      { id: 2, installed: false, name: 'Owned unknown', frame: 0, sort: 'owned', lastPlayed: 0 },
    ],
    q: '',
    filters: { owned: new Set(['0', '1', '2', '3']) },
    shown: 0,
  });
  storeUI.filterGames();
  assert.deepEqual(Array.from(gm.results, g => g.id), [2]);
});

test('installed load succeeds while optional catalog is unresolved, and errors keep local retry', async () => {
  const f = workspaceFixture(), pending = deferred();
  let result = { apps: [{ package: 'org.example.player', label: 'Player', running: false }] }, fail = false;
  f.context.api = path => path === '/api/android'
    ? (fail ? Promise.reject(Error('Temporary network failure')) : Promise.resolve(result))
    : pending.promise;
  const storeUI = mountStore(f, { bind: false });
  await storeUI.loadAndroid();
  assert.match(f.el('andApps').innerHTML, /Player/);
  assert.equal(f.el('androidLoadError').hidden, true);
  fail = true;
  await storeUI.loadAndroid();
  assert.match(f.el('andApps').innerHTML, /Player/);
  assert.equal(f.el('androidLoadError').hidden, false);
  assert.match(f.el('androidLoadMessage').textContent, /Temporary network failure/);
  fail = false;
  await storeUI.loadAndroid();
  assert.equal(f.el('androidLoadError').hidden, true);
  assert.ok(!html.includes('\nloadAndroid();\n\n// ---- Android display'), 'startup must lazy-load Android via showPage rather than eagerly on script load');
  const navFixture = workspaceFixture();
  navFixture.navigate('');
  assert.equal(navFixture.calls.filter(c => c[0] === 'android').length, 1, 'Apps landing page still loads installed Android apps without waiting for catalog');
});

test('older installed responses cannot replace a newer read', async () => {
  const f = workspaceFixture(), old = deferred(), next = deferred();
  let calls = 0;
  f.context.api = () => ++calls === 1 ? old.promise : next.promise;
  const storeUI = mountStore(f, { bind: false });
  const a = storeUI.loadAndroid(), b = storeUI.loadAndroid();
  next.resolve({ apps: [{ package: 'new', label: 'New' }] });
  await b;
  old.resolve({ apps: [{ package: 'old', label: 'Old' }] });
  await a;
  assert.equal(storeUI.androidApps[0].package, 'new');
});

test('Android Open dispatch is deduplicated while pending and returns to an enabled row', async () => {
  const f = workspaceFixture(), request = deferred(), writes = [];
  Object.assign(f.context, {
    devGen: 1,
    installing: new Set(),
    toast() {},
    act: async (_label, work) => work(),
    api: (path, body) => {
      if (path === '/api/android' && !body) return Promise.resolve({ apps: [] });
      writes.push({ path, body });
      return request.promise;
    },
    loadReports() {},
  });
  mountStore(f);
  const button = { dataset: { and: 'launch', pkg: 'org.example.player', name: 'Player' }, disabled: false, textContent: 'Open' };
  const event = { target: { closest: s => s === '[data-and]' ? button : null } };
  const a = f.listeners['body-click'](event);
  await f.listeners['body-click'](event);
  assert.equal(button.disabled, true);
  assert.equal(button.textContent, 'Wait…');
  assert.equal(button.ariaBusy, 'true');
  assert.equal(writes.length, 1);
  assert.deepEqual(writes[0], { path: '/api/android', body: { action: 'launch', package: 'org.example.player' } });
  request.resolve({ message: 'Opened' });
  await a;
  assert.equal(button.disabled, false);
  assert.equal(button.textContent, 'Open');
  assert.equal(button.ariaBusy, 'false');
});

test('entering Apps Installed refreshes data without clearing cached rows', () => {
  const f = workspaceFixture();
  f.el('andApps').innerHTML = 'cached installed apps';
  f.navigate('#games'); f.navigate('#apps');
  assert.equal(f.calls.filter(c => c[0] === 'android').length, 1);
  f.run("selectApps('installed')");
  assert.equal(f.calls.filter(c => c[0] === 'android').length, 2);
  f.navigate('#settings'); f.navigate('#apps');
  assert.equal(f.calls.filter(c => c[0] === 'android').length, 3);
  assert.equal(f.el('andApps').innerHTML, 'cached installed apps');
});

test('actions from detail synchronize existing rows and stay pending through the follow-up read', async () => {
  for (const action of ['launch', 'stop']) {
    const f = workspaceFixture(), request = deferred(), refresh = deferred();
    let writes = 0, reads = 0;
    const makeButton = pkg => ({ dataset: { and: action, pkg, name: 'Player' }, disabled: false, textContent: action === 'stop' ? 'Stop' : 'Open' });
    const detail = makeButton('org.example.player'), row = makeButton('org.example.player'), other = makeButton('org.other');
    const originalQuery = f.context.document.querySelectorAll;
    f.context.document.querySelectorAll = selector => selector === '[data-and="launch"], [data-and="stop"]' ? [row, detail, other] : originalQuery(selector);
    Object.assign(f.context, {
      devGen: 1,
      installing: new Set(),
      log() {},
      toast() {},
      api: (path, body) => {
        if (path === '/api/android' && !body) { reads++; return refresh.promise; }
        writes++;
        return request.promise;
      },
      loadReports() {},
    });
    const actStart = html.indexOf('async function act('), actEnd = html.indexOf('\nfunction setOnline(', actStart);
    f.run(html.slice(actStart, actEnd));
    const storeUI = mountStore(f);
    f.el('installedDetail').showModal();
    const pending = f.listeners['body-click']({ target: { closest: s => s === '[data-and]' ? detail : null } });
    f.el('installedDetail').close();
    for (const button of [row, detail]) {
      assert.equal(button.disabled, true);
      assert.equal(button.textContent, 'Wait…');
      assert.equal(button.ariaBusy, 'true');
    }
    assert.equal(other.disabled, false);
    await f.listeners['body-click']({ target: { closest: s => s === '[data-and]' ? row : null } });
    assert.equal(writes, 1);
    request.resolve({ message: 'Done' });
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(row.disabled, true);
    assert.equal(detail.disabled, true);
    assert.equal(reads, 1, 'follow-up /api/android read started');
    assert.equal(storeUI.androidPending.size, 1, 'stay pending while refreshed app state is unresolved');
    refresh.resolve({ apps: [{ package: 'org.example.player', label: 'Player', running: action === 'launch' }] });
    await pending;
    assert.doesNotMatch(f.el('andApps').innerHTML, /aria-busy="true"/);
    assert.match(f.el('andApps').innerHTML, action === 'launch' ? />Stop<\/button>/ : />Open<\/button>/);
    assert.equal(detail.disabled, false);
    assert.equal(storeUI.androidPending.size, 0);
  }
});

test('regenerated Android rows and details keep the compact accessible pending state', () => {
  const f = workspaceFixture(), app = { package: 'org.example.player', label: 'Player', running: false };
  const storeUI = mountStore(f, { bind: false });
  storeUI.androidApps = [app];
  storeUI.androidPending.add('org.example.player');
  for (const running of [false, true]) {
    app.running = running;
    const row = storeUI.libCard(storeUI.androidApps[0]);
    storeUI.openInstalledApp('org.example.player');
    assert.match(row, /disabled aria-busy="true">Wait…<\/button>/);
    assert.match(f.el('installedDetailBody').innerHTML, /disabled aria-busy="true">Wait…<\/button>/);
  }
  storeUI.androidPending.clear();
  const row = storeUI.libCard(storeUI.androidApps[0]);
  assert.doesNotMatch(row, /aria-busy="true"/);
  assert.match(row, />Stop<\/button>/);
});

test('explicit Capture section links take priority over saved destination scroll', () => {
  const f = workspaceFixture();
  f.navigate('#capture'); f.scroll(700); f.calls.length = 0;
  f.navigate('#shots'); assert.ok(f.calls.some(c => c[0] === 'section' && c[1] === 'shots'));
  f.calls.length = 0;
  f.navigate('#view'); assert.ok(f.calls.some(c => c[0] === 'section' && c[1] === 'view'));
  f.calls.length = 0;
  f.navigate('#view'); assert.ok(f.calls.some(c => c[0] === 'section' && c[1] === 'view'));
});

test('viewer keyboard shortcuts act only in the Capture workspace', () => {
  const f = workspaceFixture(), events = [];
  f.context.document.activeElement = { tagName: 'BODY' };
  Object.assign(f.context, { ctrl: { on: false } });
  f.el('ctrlBtn').click = () => events.push(['control']);
  f.el('fullBtn').click = () => events.push(['fullscreen']);
  f.el('canvas').hidden = false;
  f.el('canvas').width = 100; f.el('canvas').height = 100;
  f.el('viewer').getBoundingClientRect = () => ({ width: 200, height: 200, left: 0, top: 0 });
  const capUI = mountCapture(f);
  const origSetZoom = capUI.setZoom;
  // Observe zoom via canvas transform or zoomFit disabled state
  const handler = f.listeners['doc-keydown'];
  f.navigate('#capture');
  handler({ key: '+' });
  assert.equal(f.el('zoomFit').disabled, false, 'zoom changed in Capture');
  handler({ key: 'c' }); handler({ key: 'f' });
  assert.equal(events.length, 2);
  f.el('zoomFit').disabled = true;
  f.navigate('#home');
  handler({ key: '+' }); handler({ key: 'c' }); handler({ key: 'f' });
  assert.equal(f.el('zoomFit').disabled, true, 'zoom unchanged outside Capture');
  assert.equal(events.length, 2);
  void origSetZoom;
});

test('late Mac streaming responses cannot reveal a different tool panel', async () => {
  for (const rejects of [false, true]) {
    const f = workspaceFixture(), response = deferred();
    Object.assign(f.context, { api: () => response.promise, clearTimeout() {}, setTimeout() {}, failed() {} });
    f.run('let mvSeq=0,mvTimer=0;');
    const start = html.indexOf('async function loadMacView(restart)'), end = html.indexOf('$("mvRefresh").onclick', start);
    f.run(html.slice(start, end));
    f.context.location.hash = '#macview';
    const pending = f.run('loadMacView()');
    f.navigate('#transfer');
    assert.equal(f.el('macview').hidden, true);
    rejects ? response.reject(Error('Network failed')) : response.resolve({ available: true, streams: [], displays: [], windows: [] });
    await pending;
    assert.equal(f.el('macview').hidden, true);
    assert.equal(f.el('transfer').hidden, false);
  }
});

test('Home task count includes the current Steam download', () => {
  const f = workspaceFixture();
  Object.assign(f.context, { state: { hostname: 'Frame', battery: { percent: 80 } }, stateRead: { valid: true }, online: true });
  f.context.gm.dl = { appid: 1, percent: 42 };
  f.run('renderHome()');
  assert.equal(f.el('homeJobs').textContent, '1 task in progress');
  assert.match(f.el('homeDownload').textContent, /42%/);
});

test('a late screenshot read cannot replace newer navigation or clear a newer viewer request', async () => {
  const f = workspaceFixture(), old = deferred(), newer = deferred();
  let reads = 0;
  Object.assign(f.context, {
    fetch: () => Promise.resolve({ ok: true, blob: () => ++reads === 1 ? old.promise : newer.promise }),
    URL: { createObjectURL: () => 'blob:shot', revokeObjectURL() {} },
    Image: class { set src(_value) { this.naturalWidth = 100; this.naturalHeight = 100; this.onload(); } },
    toast() {},
  });
  f.el('canvas').getContext = () => ({ drawImage() {} });
  f.el('viewer').getBoundingClientRect = () => ({ width: 200, height: 200, left: 0, top: 0 });
  const capUI = mountCapture(f, { bind: false });
  f.navigate('#capture');
  const pending = capUI.openShot({ id: 1, file: 'one.png', time: 1, appid: 0 });
  assert.equal(f.el('viewer').classList.contains('busy'), true);
  f.navigate('#library');
  f.scroll(240);
  assert.equal(f.el('viewer').classList.contains('busy'), false);
  old.resolve({});
  await pending;
  assert.equal(f.activePage, 'games');
  assert.equal(f.context.location.hash, '#library');
  assert.equal(f.context.window.scrollY, 240);
  f.navigate('#capture');
  const first = capUI.openShot({ id: 2, file: 'two.png', time: 1, appid: 0 });
  f.navigate('#home');
  f.navigate('#capture');
  capUI.bumpViewGen();
  f.el('viewer').classList.toggle('busy', true);
  newer.resolve({});
  await first;
  assert.equal(f.activePage, 'capture');
  assert.equal(f.context.location.hash, '#capture');
  assert.equal(f.el('viewer').classList.contains('busy'), true);
});

test('Steam discovery preserves an unsubmitted query across a source change', () => {
  const f = workspaceFixture();
  const storeUI = mountStore(f, { bind: false });
  Object.assign(storeUI.gm, { src: 'store', q: 'owned query', storeDraft: '', storeQ: 'submitted query', owned: [] });
  f.el('gmQ').value = 'unsubmitted search';
  storeUI.setGameSource('owned');
  assert.equal(f.el('gmQ').value, 'owned query');
  storeUI.setGameSource('store');
  assert.equal(f.el('gmQ').value, 'unsubmitted search');
});

test('expanded owned and store results survive source and destination returns', async () => {
  const f = workspaceFixture();
  const storeUI = mountStore(f, { bind: false });
  const gm = storeUI.gm;
  const games = Array.from({ length: 120 }, (_, i) => ({
    id: i + 1,
    name: 'Game ' + String(i + 1).padStart(3, '0'),
    sort: String(i).padStart(3, '0'),
    frame: 3,
    installed: false,
    lastPlayed: 0,
  }));
  Object.assign(gm, {
    owned: games,
    store: games,
    storeQ: 'game',
    storeDraft: 'game',
    country: 'US',
    q: '',
    results: [],
    filters: { owned: new Set(['3']), store: new Set(['3']) },
    seq: 0,
  });
  f.navigate('#getgames');
  storeUI.filterGames();
  storeUI.moreGames();
  f.scroll(7000);
  assert.equal(gm.shown, 96);
  assert.match(f.el('gmGrid').innerHTML, /Game 096/);
  f.navigate('#steamStore');
  storeUI.moreGames();
  f.scroll(6500);
  assert.equal(gm.shown, 98);
  f.navigate('#getgames');
  assert.equal(gm.shown, 96);
  assert.match(f.el('gmGrid').innerHTML, /Game 096/);
  assert.equal(f.context.window.scrollY, 7000);
  f.navigate('#steamStore');
  assert.equal(gm.shown, 98);
  assert.match(f.el('gmGrid').innerHTML, /Game 096/);
  assert.equal(f.context.window.scrollY, 6500);
  storeUI.filterGames();
  assert.equal(gm.shown, 50, 'a deliberate filter change resets expansion');
  const response = deferred();
  f.context.api = () => response.promise;
  f.el('gmQ').value = 'new search';
  const search = storeUI.searchStore();
  f.navigate('#getgames');
  const ownedMarkup = f.el('gmGrid').innerHTML;
  response.resolve({ results: games.slice(0, 60) });
  await search;
  assert.equal(f.el('gmGrid').innerHTML, ownedMarkup, 'a late store response leaves current owned results intact');
  f.navigate('#steamStore');
  assert.equal(gm.shown, 50);
  assert.equal(gm.storeQ, 'new search');
});

test('Home shortcuts show their tool before focusing it, so typing works on the first tap', () => {
  const f = workspaceFixture();
  const buttons = [{ dataset: { go: 'pad' } }];
  let focusedVisible = null;
  const origQuery = f.context.document.querySelectorAll;
  f.context.document.querySelectorAll = s => s === '[data-go]' ? buttons : origQuery(s);
  const ui = ConnectionUI.mount({
    document: f.context.document,
    window: f.context.window,
    location: f.context.location,
    history: { pushState(_, __, url) { f.context.location.hash = url; } },
    $: f.el,
    esc: f.context.esc,
    scroller: () => f.context.scroller(),
    scrollToY: y => f.context.scrollToY(y),
    requestAnimationFrame: fn => f.context.requestAnimationFrame(fn),
    shared: f.shared,
    startPolling: false,
    hooks: {
      getPadState: () => 'on',
      padStart() {},
    },
  });
  let focuses = 0;
  f.el('padType').focus = () => { focuses++; focusedVisible = ui.page === 'tools' && !f.el('pad').hidden; };
  f.context.location.hash = '#home';
  ui.showPage();
  buttons[0].onclick();
  assert.equal(focusedVisible, true);
  assert.equal(focuses, 1);
  assert.equal(f.context.location.hash, '#pad');
  ui.destroy();
});

test('a Home shortcut keeps the destination scroll and loads its tool once, with frames deferred', () => {
  const f = workspaceFixture(), frames = [], events = [];
  const buttons = [{ dataset: { go: 'pad' } }, { dataset: { go: 'macview' } }];
  let hash = f.context.location.hash;
  let ui;
  Object.defineProperty(f.context.location, 'hash', {
    get: () => hash,
    set(v) {
      const next = '#' + String(v).replace(/^#/, '');
      if (next !== hash) { hash = next; events.push(() => ui.showPage({ type: 'hashchange' })); }
    },
  });
  const flush = () => { while (events.length || frames.length) (events.length ? events : frames).shift()(); };
  f.context.requestAnimationFrame = fn => frames.push(fn);
  const origQuery = f.context.document.querySelectorAll;
  f.context.document.querySelectorAll = s => s === '[data-go]' ? buttons : origQuery(s);
  ui = ConnectionUI.mount({
    document: f.context.document,
    window: f.context.window,
    location: f.context.location,
    history: { pushState(_, __, url) { hash = url; } },
    $: f.el,
    esc: f.context.esc,
    scroller: () => f.context.scroller(),
    scrollToY: y => f.context.scrollToY(y),
    requestAnimationFrame: fn => f.context.requestAnimationFrame(fn),
    shared: f.shared,
    startPolling: false,
    hooks: {
      getPadState: () => 'on',
      padStart() {},
      loadMacView: () => f.calls.push(['macview']),
    },
  });
  f.el('padType').focus = () => {};
  hash = '#pad'; ui.showPage(); flush(); f.scroll(320);
  hash = '#home'; ui.showPage(); flush(); f.scroll(150);
  buttons[0].onclick(); flush();
  assert.equal(f.context.window.scrollY, 320);
  hash = '#home'; ui.showPage(); flush(); f.calls.length = 0;
  buttons[1].onclick(); flush();
  assert.equal(f.calls.filter(c => c[0] === 'macview').length, 1);
  ui.destroy();
});

test('Cast keeps the Capture scroll and shows Capture once, with frames deferred', () => {
  const f = workspaceFixture(), frames = [], events = [];
  let hash = f.context.location.hash;
  let ui;
  Object.defineProperty(f.context.location, 'hash', {
    get: () => hash,
    set(v) {
      const next = '#' + String(v).replace(/^#/, '');
      if (next !== hash) { hash = next; events.push(() => ui.showPage({ type: 'hashchange' })); }
    },
  });
  const flush = () => { while (events.length || frames.length) (events.length ? events : frames).shift()(); };
  f.context.requestAnimationFrame = fn => frames.push(fn);
  f.el('viewer').requestFullscreen = () => Promise.resolve();
  let viewSet = null, liveToggled = 0;
  ui = ConnectionUI.mount({
    document: f.context.document,
    window: f.context.window,
    location: f.context.location,
    history: { pushState(_, __, url) { hash = url; } },
    $: f.el,
    esc: f.context.esc,
    scroller: () => f.context.scroller(),
    scrollToY: y => f.context.scrollToY(y),
    requestAnimationFrame: fn => f.context.requestAnimationFrame(fn),
    shared: f.shared,
    startPolling: false,
    hooks: {
      setView(v) { viewSet = v; },
      getLive: () => false,
      toggleLive() { liveToggled++; },
    },
  });
  hash = '#capture'; ui.showPage(); flush(); f.scroll(320);
  hash = '#home'; ui.showPage(); flush(); f.scroll(150);
  f.el('castBtn').onclick(); flush();
  assert.equal(f.context.window.scrollY, 320);
  assert.equal(hash, '#capture');
  assert.equal(viewSet, 'headset');
  assert.equal(liveToggled, 1);
  ui.destroy();
});

test('startup and inactive tabs lazy-load on first visit; reloadAll refreshes only the active view', () => {
  for (const eager of ['\nloadTitles();\n', '\nloadOwned();\n', '\nloadDisplays();\n', '\nloadAndroid();\n']) {
    assert.ok(!html.includes(eager), `must not eagerly call ${eager.trim()} at script startup`);
  }
  assert.ok(!html.includes('refresh().then(() => { loadShots(); loadClips(); pollRec(); pollComfort(); })'),
    'startup refresh must not eagerly load shots, clips, or idle comfort');
  const f = workspaceFixture();
  f.navigate('#apps');
  assert.deepEqual(f.calls.filter(c => ['android', 'titles', 'owned', 'shots', 'clips', 'displays'].includes(c[0])), [['android']]);
  f.calls.length = 0;
  f.context.location.hash = '#games';
  f.run('showPage({type:"hashchange"})');
  assert.deepEqual(f.calls.filter(c => ['android', 'titles', 'owned', 'shots', 'clips', 'displays'].includes(c[0])), [['titles']]);
  f.calls.length = 0;
  f.navigate('#getgames');
  assert.deepEqual(f.calls.filter(c => ['android', 'titles', 'owned', 'shots', 'clips', 'displays'].includes(c[0])), [['owned']]);
  f.calls.length = 0;
  f.navigate('#capture');
  assert.deepEqual(f.calls.filter(c => ['android', 'titles', 'owned', 'shots', 'clips', 'displays'].includes(c[0])), [['shots'], ['clips']]);
  f.calls.length = 0;
  f.navigate('#tools'); f.navigate('#capture');
  assert.deepEqual(f.calls.filter(c => ['shots', 'clips'].includes(c[0])), []);
  f.calls.length = 0;
  f.run('markTabsDirty(); loadActiveTab();');
  assert.deepEqual(f.calls.filter(c => ['android', 'titles', 'owned', 'shots', 'clips', 'displays'].includes(c[0])), [['shots'], ['clips']]);
  f.calls.length = 0;
  f.navigate('#games');
  assert.deepEqual(f.calls.filter(c => ['titles', 'owned'].includes(c[0])), [['owned']]);
  f.run("selectLibrary('all','installed')");
  assert.deepEqual(f.calls.filter(c => ['titles', 'owned'].includes(c[0])), [['owned'], ['titles']]);
  f.calls.length = 0;
  f.navigate('#display');
  assert.deepEqual(f.calls.filter(c => c[0] === 'displays'), [['displays']]);
  f.calls.length = 0;
  f.navigate('#comfort');
  assert.deepEqual(f.calls.filter(c => c[0] === 'comfort-page'), [['comfort-page', 'comfort']]);
  f.calls.length = 0;
  f.navigate('#apps');
  assert.deepEqual(f.calls.filter(c => c[0] === 'comfort-page'), [['comfort-page', null]]);
});

test('screenshots background polling runs only on Capture or with screenshot auto-sync and pauses when hidden', () => {
  const f = workspaceFixture();
  f.context.document.hidden = false;
  f.context.online = true;
  const capUI = mountCapture(f, { bind: false });
  capUI.autoSync.s = { screenshots: false, clips: false };
  f.navigate('#apps');
  assert.equal(capUI.shouldPollShots(), false, 'idle on Apps with auto-sync off');
  f.navigate('#capture');
  assert.equal(capUI.shouldPollShots(), true, 'active on Capture');
  f.context.document.hidden = true;
  assert.equal(capUI.shouldPollShots(), false, 'paused when window is hidden');
  f.context.document.hidden = false;
  f.context.online = false;
  assert.equal(capUI.shouldPollShots(), false, 'paused when offline');
  f.context.online = true;
  f.navigate('#games');
  assert.equal(capUI.shouldPollShots(), false, 'paused off Capture');
  capUI.autoSync.s.screenshots = true;
  assert.equal(capUI.shouldPollShots(), true, 'allowed when screenshot auto-sync is explicitly enabled');
  f.context.document.hidden = true;
  assert.equal(capUI.shouldPollShots(), false, 'auto-sync still pauses when window is hidden');
});

test('showPage emits deduplicated tab_viewed telemetry for all destinations once telemetry is ready', () => {
  const f = workspaceFixture();
  f.navigate('#apps');
  assert.deepEqual(f.calls.filter(c => c[0] === 'telemetry'), []);
  f.run('telemetryReady = true; flushPendingTabs();');
  const sent = () => f.calls.filter(c => c[0] === 'telemetry').map(c => [c[1], c[2].tab]);
  assert.deepEqual(sent(), [['tab_viewed', 'apps']]);
  for (const [hash, expected] of [
    ['#games', 'games'], ['#library', 'games'], ['#tools', 'tools'], ['#pad', 'tools'],
    ['#settings', 'settings'], ['#display', 'settings'], ['#home', 'home'], ['#capture', 'capture'], ['#shots', 'capture'],
    ['#devices', 'devices'], ['#control', 'control'], ['#nowhere', 'apps'], ['#apps', 'apps'],
  ]) {
    f.navigate(hash);
    assert.ok(sent().some(([, tab]) => tab === expected), hash);
  }
  assert.deepEqual(sent(), [
    ['tab_viewed', 'apps'], ['tab_viewed', 'games'], ['tab_viewed', 'tools'], ['tab_viewed', 'settings'],
    ['tab_viewed', 'home'], ['tab_viewed', 'capture'], ['tab_viewed', 'devices'], ['tab_viewed', 'control'],
  ]);
});

test('R3: Store scope and Apps Browse refresh dirty data, and onConnection marks tabs dirty on switch', () => {
  const f = workspaceFixture();
  f.navigate('#linuxApps');
  assert.deepEqual(f.calls.filter(c => c[0] === 'android'), [], 'linux apps view does not eagerly load Android apps');
  f.navigate('#appStore');
  assert.deepEqual(f.calls.filter(c => c[0] === 'android'), [['android']], 'first Apps Browse visit loads Android apps for Installed badges');
  f.calls.length = 0;
  f.navigate('#games'); f.navigate('#appStore');
  assert.deepEqual(f.calls.filter(c => c[0] === 'android'), [], 'clean revisit to Apps Browse does not re-fetch Android apps');
  f.run('markTabsDirty(); loadActiveTab();');
  assert.deepEqual(f.calls.filter(c => c[0] === 'android'), [['android']], 'loadActiveTab refreshes Android apps while on Apps Browse');
  f.calls.length = 0; f.navigate('#linuxApps'); f.run('markTabsDirty()'); f.run("selectApps('browse')");
  assert.deepEqual(f.calls.filter(c => c[0] === 'android'), [['android']]);

  const store = workspaceFixture();
  store.context.searchStore = () => store.calls.push(['searchStore']);
  store.navigate('#steamStore');
  assert.deepEqual(store.calls.filter(c => c[0] === 'searchStore' || c[0] === 'owned'), [['searchStore']]);
  store.calls.length = 0;
  store.context.gm.country = null; store.context.gm.browseLoaded = false; store.context.gm.loading = false;
  store.run('markTabsDirty(); loadActiveTab();');
  assert.deepEqual(store.calls.filter(c => c[0] === 'searchStore' || c[0] === 'owned'), [['searchStore']]);
  store.calls.length = 0;
  store.context.gm.country = 'US'; store.context.gm.browseLoaded = true; store.context.gm.error = '';
  store.run('markTabsDirty(); loadActiveTab();');
  assert.deepEqual(store.calls.filter(c => c[0] === 'searchStore' || c[0] === 'owned'), [['owned']]);
  store.calls.length = 0;
  store.context.gm.error = 'Temporary failure';
  store.run('markTabsDirty(); loadActiveTab();');
  assert.deepEqual(store.calls.filter(c => c[0] === 'searchStore' || c[0] === 'owned'), [['searchStore']]);

  // onConnection marks all tabs dirty immediately alongside resetComfort() when headset changes.
  const conn = workspaceFixture();
  conn.connUI.link.s = { phase: 'connected' };
  conn.connUI.link.device = 'a';
  conn.connUI.link.phase = 'connected';
  conn.connUI.link.rev = 0;
  conn.connUI.comfortActive = true;
  for (const k of Object.keys(conn.connUI.tabDirty)) conn.connUI.tabDirty[k] = false;
  conn.connUI.onConnection({ phase: 'connecting', device: { id: 'b', name: 'B' }, devices_rev: 1, now: 0 });
  assert.equal(conn.connUI.comfortActive, false, 'headset switch resets comfort polling state');
  assert.equal(Object.values(conn.connUI.tabDirty).every(Boolean), true, 'headset switch must mark all tabs dirty immediately');
  conn.connUI.destroy();
});

test('R4 & R5: readShots and loadOwned restore dirty flags on matching-generation errors', async () => {
  // R4: readShots restores tabDirty.shots on quiet failure when shots.sig === null, and on non-quiet failure.
  const f = workspaceFixture();
  let failCalls = 0;
  Object.assign(f.context, {
    failed() { failCalls++; },
    api: () => Promise.reject(Error('offline')),
  });
  const capUI = mountCapture(f, { bind: false });
  await capUI.readShots(true);
  assert.equal(f.connUI.tabDirty.shots, true, 'quiet failure with shots.sig===null must restore tabDirty.shots');
  assert.equal(failCalls, 0, 'quiet failure must not render error card');
  capUI.shots.sig = 'loaded';
  f.connUI.tabDirty.shots = false;
  await capUI.readShots(true);
  assert.equal(f.connUI.tabDirty.shots, false, 'quiet failure with cached shots leaves tabDirty.shots clean');
  assert.equal(failCalls, 0);
  await capUI.readShots(false);
  assert.equal(f.connUI.tabDirty.shots, true, 'non-quiet failure restores tabDirty.shots');
  assert.equal(capUI.shots.sig, null);
  assert.equal(failCalls, 1);
  // Stale generation failure leaves tabDirty.shots untouched.
  const staleShot = deferred();
  f.context.api = () => staleShot.promise;
  const pShot = capUI.readShots(false);
  capUI.shots.gen++;
  f.connUI.tabDirty.shots = false;
  staleShot.reject(Error('old headset'));
  await pShot;
  assert.equal(f.connUI.tabDirty.shots, false, 'stale readShots failure must not dirty new headset');

  // R5: loadOwned restores tabDirty.owned even when gm.owned is already cached, still guarded by devGen.
  const o = workspaceFixture();
  let ownedFailed = 0;
  Object.assign(o.context, {
    clearTimeout() {},
    setTimeout() {},
    log() {},
    failed() { ownedFailed++; },
    api: () => Promise.reject(Error('offline')),
  });
  const storeUI = mountStore(o, { bind: false });
  storeUI.gm.owned = [{ id: 1, name: 'Cached' }];
  o.connUI.tabDirty.owned = false;
  await storeUI.loadOwned();
  assert.equal(o.connUI.tabDirty.owned, true, 'failed loadOwned must restore tabDirty.owned even when gm.owned is populated');
  assert.equal(ownedFailed, 0, 'cached gm.owned must not be replaced by error panel');
  const staleOwned = deferred();
  o.context.api = () => staleOwned.promise;
  const pOwned = storeUI.loadOwned();
  o.context.devGen++;
  o.connUI.tabDirty.owned = false;
  staleOwned.reject(Error('old headset'));
  await pOwned;
  assert.equal(o.connUI.tabDirty.owned, false, 'stale loadOwned failure must not dirty new headset');
});

test('Android launch checks keep the install separate, retry and clear on replacement or device switch', async () => {
  const f = workspaceFixture();
  const app = { package: 'org.example.player', label: 'Player', shortcut: 42, version_code: 7 };
  const runtime = { name: 'Lepton 11', state: 'ready', api: 30, build: 'TEST' };
  let probe = { install: 'Version 7 confirmed', launch: 'Not confirmed', detail: 'No foreground activity' };
  const store = mountStore(f, {
    act: (_, fn) => fn(),
    api: async (path, body) => {
      assert.equal(path, '/api/android');
      if (!body) return { apps: [app], runtimes: [runtime, { name: 'Lepton 14', state: 'missing', appid: 5181730 }] };
      assert.deepEqual(body, { action: 'probe', package: app.package });
      return { probe };
    },
  });
  await store.loadAndroid();
  assert.match(f.el('androidRuntimes').textContent, /Lepton 11 .*API 30 .*TEST.*Lepton 14 .*Download missing/);
  store.openInstalledApp(app.package);
  const details = () => f.el('installedDetailBody').innerHTML;
  const button = { dataset: { and: 'probe', pkg: app.package } };
  const check = () => f.listeners['body-click']({ target: { closest: s => s === '[data-and]' ? button : null } });
  assert.match(details(), /First launch.*Not verified/);
  await check();
  assert.match(details(), /Android install.*Version 7 confirmed/);
  assert.match(details(), /No foreground activity/);
  probe = { install: 'Version 7 confirmed', launch: 'Opened from Steam' };
  await check();
  assert.match(details(), /Opened from Steam/);
  assert.doesNotMatch(details(), /No foreground activity/);
  app.version_code = 8;
  await store.loadAndroid();
  assert.doesNotMatch(details(), /Opened from Steam/);
  store.clearOnSwitch();
  app.version_code = 7;
  await store.loadAndroid();
  store.openInstalledApp(app.package);
  assert.match(details(), /First launch.*Not verified/);
});
