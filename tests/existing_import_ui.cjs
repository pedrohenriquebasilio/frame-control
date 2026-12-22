const test = require('node:test');
const assert = require('node:assert/strict');
const { workspaceFixture, StoreUI } = require('./workspace_fixture.cjs');

const deferred = () => {
  let resolve, reject;
  const promise = new Promise((ok, bad) => { resolve = ok; reject = bad; });
  return { promise, resolve, reject };
};

function setup(apiImpl, confirmImpl = () => true) {
  const f = workspaceFixture();
  const logs = [], toasts = [];
  f.context.api = apiImpl;
  f.context.act = async (_label, work) => work();
  f.context.log = (m, t) => logs.push([m, t]);
  f.context.toast = (m, e) => toasts.push([m, e]);
  const storeUI = StoreUI.mount({
    document: f.context.document,
    window: f.context.window,
    location: f.context.location,
    $: f.el,
    esc: f.context.esc,
    shared: f.shared,
    installing: new Set(),
    api: (...a) => f.context.api(...a),
    act: (...a) => f.context.act(...a),
    confirm: confirmImpl,
    log: f.context.log,
    toast: f.context.toast,
    hooks: {
      getTabDirty: () => f.connUI.tabDirty,
      getWorkspace: () => f.connUI.workspace,
      renderHome: () => f.context.renderHome(),
      showPage: () => f.context.showPage(),
      selectApps: (...a) => f.connUI.selectApps(...a),
      selectLibrary: (...a) => f.connUI.selectLibrary(...a),
    },
  });
  return { f, storeUI, logs, toasts };
}

test('import-existing scan, selection, cancel, import, and filtering in Installed library', async () => {
  const calls = [];
  const sampleReport = {
    scan_token: 'tok-1',
    target: { key: 'headset:aaaaaaaaaaaaaaaa', headset_id: 'aaaaaaaaaaaaaaaa', device_id: 'dev-a' },
    steam_account: '111111',
    steam_account_state: 'active',
    steam_running: true,
    warnings: [],
    candidates: [
      {
        id: 'imp_0000000000000001',
        kind: 'android_shortcut',
        category: 'android',
        name: 'External VR Player',
        source_label: 'Android / Lepton shortcut',
        package: 'org.ext.vrplayer',
        vr: true,
        launcher: { method: 'steam_shortcut', appid: 3200000001, game_id: '13743895380736802816', steam_account: '111111' },
        launch_supported: true,
        launch_note: 'Safe open via existing Steam shortcut',
        recommended: true,
        notes: [],
      },
      {
        id: 'imp_0000000000000002',
        kind: 'flatpak',
        category: 'flatpak',
        name: 'VLC',
        source_label: 'Flatpak (user)',
        flatpak_id: 'org.videolan.VLC',
        vr: false,
        launcher: { method: 'none' },
        launch_supported: false,
        launch_note: 'Reference only — no Steam shortcut',
        recommended: false,
        already_visible_in: 'Apps → Linux apps',
        notes: [],
      },
    ],
    already_managed: [{ name: 'FC App', source_label: 'Frame Control Android', status: 'already_managed', reason: 'Already managed.' }],
    skipped: [{ name: 'Broken App', source_label: 'Steam shortcut', status: 'stale', reason: 'Target launcher missing.' }],
  };
  const importedItem = {
    ...sampleReport.candidates[0],
    imported: true,
    running: false,
    status: 'ready',
    status_label: 'Ready to open',
    status_detail: 'Opens via existing Steam shortcut without altering files.',
  };

  const { f, storeUI } = setup(async (path, body) => {
    calls.push([path, body]);
    if (path === '/api/imported' && body?.action === 'scan') return sampleReport;
    if (path === '/api/imported' && body?.action === 'import') {
      return { message: 'Imported 1 existing app by reference.', imported: [importedItem], skipped: [], items: [importedItem] };
    }
    return { apps: [], imported: [importedItem] };
  });

  // Open modal -> scans and pre-selects only recommended candidate
  await storeUI.openExistingImport();
  assert.equal(f.el('existingImportDlg').open, true);
  assert.equal(storeUI.existingScan.selected.size, 1);
  assert.equal(storeUI.existingScan.selected.has('imp_0000000000000001'), true);
  assert.equal(f.el('existingImportGo').disabled, false);
  assert.match(f.el('existingImportSkippedSummary').textContent, /\(2\)/);

  // Cancel leaves library untouched
  storeUI.closeExistingImport();
  assert.equal(f.el('existingImportDlg').open, false);
  assert.equal(storeUI.importedApps.length, 0);

  // Re-open and confirm import
  await storeUI.openExistingImport();
  await storeUI.confirmExistingImport();
  assert.equal(f.el('existingImportDlg').open, false);
  assert.equal(storeUI.importedApps.length, 1);
  assert.match(f.el('andApps').innerHTML, /External VR Player/);
  assert.match(f.el('libSummary').textContent, /1 imported/);

  // Filter by Imported chip
  storeUI.libState.filter = 'imported';
  storeUI.renderLibrary();
  assert.equal(f.el('libFilterLabel').textContent, 'Imported');
  assert.match(f.el('andApps').innerHTML, /External VR Player/);

  // Search filter
  storeUI.libState.q = 'nonexistent';
  storeUI.renderLibrary();
  assert.match(f.el('andApps').innerHTML, /Nothing matches/);
});

test('failed and empty rescans clear the previous selection and guidance', async () => {
  const { f, storeUI } = setup(async () => ({
    scan_token: 'first', candidates: [{ id: 'one', name: 'Player', recommended: true }],
  }));
  await storeUI.openExistingImport();
  assert.equal(f.el('existingImportGo').disabled, false);

  f.context.api = async () => { throw new Error('Disconnected'); };
  await storeUI.scanExistingApps();
  assert.match(f.el('existingImportError').textContent, /Disconnected/);
  assert.match(f.el('existingImportStatus').textContent, /Rescan/);
  assert.equal(f.el('existingImportSelectionNote').textContent, '');
  assert.equal(f.el('existingImportGo').disabled, true);
  assert.equal(f.el('existingImportList').innerHTML, '');

  f.context.api = async () => ({ scan_token: 'second', candidates: [] });
  await storeUI.scanExistingApps();
  assert.equal(f.el('existingImportError').hidden, true);
  assert.match(f.el('existingImportStatus').textContent, /0 ready/);
  assert.equal(f.el('existingImportSelectionNote').textContent, '');
  assert.equal(f.el('existingImportGo').disabled, true);
});

test('headset switch mid-scan discards stale discovery results and closes modal', async () => {
  const pending = deferred();
  const { f, storeUI } = setup(async (path, body) => {
    if (path === '/api/imported' && body?.action === 'scan') return pending.promise;
    return { apps: [], imported: [] };
  });

  const scanPromise = storeUI.openExistingImport();
  assert.equal(f.el('existingImportDlg').open, true);
  assert.equal(storeUI.existingScan.busy, true);

  // Simulate switching headsets while scan is still in flight
  f.shared.devGen++;
  storeUI.clearOnSwitch();
  assert.equal(f.el('existingImportDlg').open, false);

  pending.resolve({
    scan_token: 'stale-tok',
    candidates: [{ id: 'imp_1111111111111111', name: 'Old Headset App', recommended: true }],
  });
  await scanPromise;
  assert.equal(storeUI.existingScan.token, null);
  assert.equal(storeUI.importedApps.length, 0);
});

test('imported details modal hides Open for wrong_account/stale items and respects remove confirmation cancel', async () => {
  let removed = 0;
  let confirmAnswer = false;
  const { f, storeUI } = setup(async (path, body) => {
    if (path === '/api/imported' && body?.action === 'remove') {
      removed++;
      return { message: 'Removed reference only.' };
    }
    return { apps: [], imported: [] };
  }, () => confirmAnswer);

  storeUI.importedApps = [{
    id: 'imp_aaaaaaaaaaaaaaaa',
    kind: 'shortcut',
    category: 'shortcut',
    name: 'Other Account Shortcut',
    source_label: 'Steam non-Steam shortcut',
    launcher: { method: 'steam_shortcut', appid: 3200000099, steam_account: '111111' },
    steam_account: '111111',
    status: 'wrong_account',
    status_label: 'Different Steam account',
    status_detail: 'Belongs to Steam account #111111.',
    launch_supported: false,
    notes: [],
  }];
  storeUI.renderLibrary();
  assert.doesNotMatch(f.el('andApps').innerHTML, /data-imp="launch"/);

  storeUI.openInstalledImported('imp_aaaaaaaaaaaaaaaa');
  assert.equal(f.el('installedDetail').open, true);
  assert.match(f.el('installedDetailBody').innerHTML, /Different Steam account/);
  assert.doesNotMatch(f.el('installedDetailBody').innerHTML, /data-imp="launch"/);
  assert.match(f.el('installedDetailBody').innerHTML, /Remove reference/);

  // Cancelling remove confirmation does not call backend or drop item
  const removeBtn = {
    dataset: { imp: 'remove', impId: 'imp_aaaaaaaaaaaaaaaa', name: 'Other Account Shortcut' },
    disabled: false,
    textContent: 'Remove reference…',
    closest(sel) { return sel === '[data-imp]' ? this : null; },
  };
  await f.listeners['body-click']({ target: removeBtn });
  assert.equal(removed, 0);
  assert.equal(storeUI.importedApps.length, 1);

  // Confirming remove calls /api/imported remove and removes reference from UI
  confirmAnswer = true;
  await f.listeners['body-click']({ target: removeBtn });
  assert.equal(removed, 1);
  assert.equal(storeUI.importedApps.length, 0);
  assert.equal(f.el('installedDetail').open, false);
});

test('direct #sideloaded open loads /api/imported without breaking Android, avoids duplicates after #apps, and guards headset switch', async () => {
  const apiCalls = [];
  const heroic = {
    id: 'imp_bbbbbbbbbbbbbbbb',
    kind: 'shortcut',
    category: 'shortcut',
    name: 'Heroic Games',
    source_label: 'Steam non-Steam shortcut',
    launcher: { method: 'steam_shortcut', appid: 3200000103, steam_account: '111111' },
    steam_account: '111111',
    status: 'ready',
    status_label: 'Ready to open',
    status_detail: 'Opens via existing Steam shortcut.',
    launch_supported: true,
    notes: [],
  };

  let importedResponse = () => Promise.resolve({ items: [heroic], target: { key: 'headset:aaa' } });
  const { f, storeUI } = setup(async (path, body) => {
    apiCalls.push([path, body]);
    if (path === '/api/imported' && !body) return importedResponse();
    if (path === '/api/android' && !body) {
      return { apps: [{ package: 'org.fc.app', label: 'FC App', vr: false, running: false }], imported: [heroic] };
    }
    return { items: [] };
  });
  f.context.loadAndroid = () => storeUI.loadAndroid();
  f.context.loadImported = () => storeUI.loadImported();
  f.el('andApps').innerHTML = '<div class="sub">Loading…</div>';

  // 1. Direct open #sideloaded loads /api/imported (not /api/android) and renders #importedShortcutsList
  f.navigate('#sideloaded');
  await new Promise(r => setImmediate(r));
  assert.equal(apiCalls.filter(([p]) => p === '/api/imported').length, 1);
  assert.equal(apiCalls.filter(([p]) => p === '/api/android').length, 0);
  assert.equal(f.el('importedShortcutsList').hidden, false);
  assert.match(f.el('importedShortcutsList').innerHTML, /Heroic Games/);
  // Android tab remains dirty and #andApps placeholder untouched until Apps is visited
  assert.equal(f.connUI.tabDirty.android, true);
  assert.equal(f.el('andApps').innerHTML, '<div class="sub">Loading…</div>');

  // 2. Visiting #apps loads /api/android; returning to #sideloaded does NOT trigger a duplicate /api/imported read
  apiCalls.length = 0;
  f.navigate('#apps');
  await new Promise(r => setImmediate(r));
  assert.equal(apiCalls.filter(([p]) => p === '/api/android').length, 1);
  assert.equal(f.connUI.tabDirty.android, false);
  assert.equal(f.connUI.tabDirty.imported, false);
  assert.match(f.el('andApps').innerHTML, /FC App/);
  assert.match(f.el('andApps').innerHTML, /Heroic Games/);

  apiCalls.length = 0;
  f.navigate('#sideloaded');
  await new Promise(r => setImmediate(r));
  assert.equal(apiCalls.filter(([p]) => p === '/api/imported').length, 0);
  assert.equal(f.el('importedShortcutsList').hidden, false);
  assert.match(f.el('importedShortcutsList').innerHTML, /Heroic Games/);

  // 3. Stale /api/imported response across headset switch is discarded and new headset reloads cleanly
  const stalePending = deferred();
  importedResponse = () => stalePending.promise;
  f.connUI.markTabsDirty();
  f.connUI.loadActiveTab();
  // Switch headset while previous /api/imported is still in flight
  f.shared.devGen++;
  storeUI.clearOnSwitch();
  assert.equal(f.el('importedShortcutsList').hidden, true);
  assert.equal(storeUI.importedApps.length, 0);

  // Resolve stale Headset A response after switch -> must NOT leak into Headset B!
  stalePending.resolve({ items: [heroic], target: { key: 'headset:aaa' } });
  await new Promise(r => setImmediate(r));
  assert.equal(storeUI.importedApps.length, 0);
  assert.equal(f.el('importedShortcutsList').hidden, true);

  // Now Headset B loads with empty imports, then switch back to Headset A restores Heroic Games
  importedResponse = () => Promise.resolve({ items: [], target: { key: 'headset:bbb' } });
  f.connUI.reloadAll();
  await new Promise(r => setImmediate(r));
  assert.equal(f.el('importedShortcutsList').hidden, true);

  f.shared.devGen++;
  storeUI.clearOnSwitch();
  importedResponse = () => Promise.resolve({ items: [heroic], target: { key: 'headset:aaa' } });
  f.connUI.reloadAll();
  await new Promise(r => setImmediate(r));
  assert.equal(f.el('importedShortcutsList').hidden, false);
  assert.match(f.el('importedShortcutsList').innerHTML, /Heroic Games/);
});

test('simultaneous A+B account saves render distinct account labels, guard Open, and remove independently', async () => {
  const removedIds = [];
  const { f, storeUI } = setup(async (path, body) => {
    if (path === '/api/imported' && body?.action === 'remove') {
      removedIds.push(body.id);
      return { message: 'Removed reference only.' };
    }
    return { apps: [], imported: [] };
  });

  storeUI.importedApps = [
    {
      id: 'imp_1111111111111111',
      kind: 'flatpak',
      category: 'flatpak',
      name: 'Firefox',
      source_label: 'Flatpak (user)',
      flatpak_id: 'org.mozilla.firefox',
      launcher: { method: 'steam_shortcut', appid: 3200000104, steam_account: '111111' },
      steam_account: '111111',
      status: 'wrong_account',
      status_label: 'Different Steam account',
      status_detail: 'Belongs to Steam account #111111.',
      launch_supported: false,
      notes: [],
    },
    {
      id: 'imp_2222222222222222',
      kind: 'flatpak',
      category: 'flatpak',
      name: 'Firefox',
      source_label: 'Flatpak (user)',
      flatpak_id: 'org.mozilla.firefox',
      launcher: { method: 'steam_shortcut', appid: 3200000222, steam_account: '222222' },
      steam_account: '222222',
      status: 'ready',
      status_label: 'Ready to open',
      status_detail: 'Opens via existing Steam shortcut.',
      launch_supported: true,
      notes: [],
    },
    {
      id: 'imp_3333333333333333',
      kind: 'devkit',
      category: 'devkit',
      name: 'Valve Client Build',
      source_label: 'External Devkit game',
      devkit_id: 'ValveClientBuild',
      launcher: { method: 'devkit', devkit_id: 'ValveClientBuild', appid: 3200000105, steam_account: '111111' },
      steam_account: '111111',
      status: 'wrong_account',
      status_label: 'Different Steam account',
      status_detail: 'Belongs to Steam account #111111.',
      launch_supported: false,
      notes: [],
    },
    {
      id: 'imp_4444444444444444',
      kind: 'devkit',
      category: 'devkit',
      name: 'Valve Client Build',
      source_label: 'External Devkit game',
      devkit_id: 'ValveClientBuild',
      launcher: { method: 'devkit', devkit_id: 'ValveClientBuild', appid: 3200000223, steam_account: '222222' },
      steam_account: '222222',
      status: 'ready',
      status_label: 'Ready to open',
      status_detail: 'Opens via existing Steam Devkit game ID.',
      launch_supported: true,
      notes: [],
    },
  ];
  storeUI.renderLibrary();

  const libHtml = f.el('andApps').innerHTML;
  assert.match(libHtml, /Account #111111/);
  assert.match(libHtml, /Account #222222/);
  // Open button rendered ONLY for account 222222's ready items, never for account 111111's wrong_account items
  assert.match(libHtml, /data-imp="launch" data-imp-id="imp_2222222222222222"/);
  assert.match(libHtml, /data-imp="launch" data-imp-id="imp_4444444444444444"/);
  assert.doesNotMatch(libHtml, /data-imp="launch" data-imp-id="imp_1111111111111111"/);
  assert.doesNotMatch(libHtml, /data-imp="launch" data-imp-id="imp_3333333333333333"/);

  const sideHtml = f.el('importedShortcutsList').innerHTML;
  assert.match(sideHtml, /Account #111111/);
  assert.match(sideHtml, /Account #222222/);

  // Removing account 111111's Firefox leaves account 222222's Firefox intact
  const removeBtn = {
    dataset: { imp: 'remove', impId: 'imp_1111111111111111', name: 'Firefox' },
    disabled: false,
    textContent: 'Remove reference…',
    closest(sel) { return sel === '[data-imp]' ? this : null; },
  };
  await f.listeners['body-click']({ target: removeBtn });
  assert.deepEqual(removedIds, ['imp_1111111111111111']);
  assert.equal(storeUI.importedApps.some(x => x.id === 'imp_1111111111111111'), false);
  assert.equal(storeUI.importedApps.some(x => x.id === 'imp_2222222222222222'), true);
});
