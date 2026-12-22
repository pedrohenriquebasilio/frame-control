const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const wizard = require("../ui/setup-wizard.js");
const connection = require("../ui/connection-ui.js");

function makeDom() {
  const elements = new Map();
  const listeners = {};
  function makeClassList() {
    const set = new Set();
    return {
      add(k) { set.add(k); },
      remove(k) { set.delete(k); },
      toggle(k, on) { if (on === undefined) on = !set.has(k); on ? set.add(k) : set.delete(k); return on; },
      contains(k) { return set.has(k); },
    };
  }
  function makeEl(id, tag = "div") {
    const el = {
      id,
      tagName: tag.toUpperCase(),
      hidden: false,
      disabled: false,
      open: false,
      value: "",
      textContent: "",
      className: "",
      dataset: {},
      classList: makeClassList(),
      _innerHTML: "",
      set innerHTML(html) {
        this._innerHTML = html;
        for (const m of html.matchAll(/\bid="([^"]+)"/g)) {
          if (!elements.has(m[1])) {
            const child = makeEl(m[1]);
            if (m[1] === "setupAlias") child.value = "frame";
            if (m[1] === "setupPort") child.value = "22";
            elements.set(m[1], child);
          }
        }
      },
      get innerHTML() { return this._innerHTML; },
      setAttribute(k, v) { this[k] = v; },
      showModal() { this.open = true; },
      close() {
        this.open = false;
        listeners[this.id + "-close"]?.();
      },
      focus() {},
      addEventListener(k, fn) { listeners[this.id + "-" + k] = fn; },
      appendChild(node) { if (node && node.id) elements.set(node.id, node); return node; },
    };
    if (id) elements.set(id, el);
    return el;
  }
  const head = makeEl("__head", "head");
  const body = makeEl("__body", "body");
  const document = {
    head,
    body,
    getElementById(id) { return elements.get(id) || null; },
    createElement(tag) { return makeEl("", tag); },
  };
  return { document, elements, listeners };
}

function makeStorage() {
  const map = new Map();
  return {
    getItem(k) { return map.has(k) ? map.get(k) : null; },
    setItem(k, v) { map.set(k, String(v)); },
    removeItem(k) { map.delete(k); },
  };
}

test("validation helpers accept valid inputs and reject unsafe values", () => {
  assert.equal(wizard.validateAlias("frame").ok, true);
  assert.equal(wizard.validateAlias("").alias, "frame");
  assert.equal(wizard.validateAlias("-bad").ok, false);
  assert.equal(wizard.validateAlias("bad alias").ok, false);

  assert.equal(wizard.validatePort("").port, 22);
  assert.equal(wizard.validatePort("2222").port, 2222);
  assert.equal(wizard.validatePort("0").ok, false);
  assert.equal(wizard.validatePort("70000").ok, false);
  assert.equal(wizard.validatePort("abc").ok, false);

  assert.deepEqual(wizard.validateHost("192.168.1.40"), { ok: true, host: "192.168.1.40", embeddedPort: null, error: null });
  assert.deepEqual(wizard.validateHost("192.168.1.40:2222"), { ok: true, host: "192.168.1.40", embeddedPort: 2222, error: null });
  assert.deepEqual(wizard.validateHost("[fe80::1]:2222"), { ok: true, host: "fe80::1", embeddedPort: 2222, error: null });
  assert.deepEqual(wizard.validateHost("[fe80::1%en0]"), { ok: true, host: "fe80::1%en0", embeddedPort: null, error: null });
  assert.equal(wizard.validateHost("").ok, false);
  assert.equal(wizard.validateHost("192.168.1.1:99999").ok, false);
  assert.equal(wizard.validateHost("[fe80::1]:0").ok, false);
  assert.equal(wizard.validateHost("[fe80::1]:70000").ok, false);
  assert.equal(wizard.validateHost("[192.168.1.1]:22").ok, false);
  assert.equal(wizard.validateHost("-oProxyCommand=x").ok, false);
});

test("candidateRows escapes untrusted text and highlights selected candidate", () => {
  const html = wizard.candidateRows([
    { host: "192.168.1.42", ip: "192.168.1.42", port: 22, devkit_reachable: true, advertised: true, login: "<script>", rtt_ms: 5 },
  ], "192.168.1.42");
  assert.match(html, /Devkit ready/);
  assert.match(html, /Selected/);
  assert.doesNotMatch(html, /<script>/);
  assert.match(html, /&lt;script&gt;/);
});

// A search result, and what the user did with the address field between two searches.
const found = (n, more = {}) => ({ host: `192.168.1.${n}`, ip: `192.168.1.${n}`, port: 22, source: "mdns", advertised: true, ssh_reachable: true, devkit_reachable: true, prefill: true, ...more });
const asleep = { ssh_reachable: false, devkit_reachable: false };
const scanned = { source: "scan", advertised: false, prefill: false };
const between = {
  "nothing": () => {},
  "the headset named": get => { get("setupAlias").value = "second"; get("setupAlias").oninput(); },
  "another address typed": get => { get("setupHost").value = "10.0.0.9"; get("setupHost").oninput(); },
  "the address cleared": get => { get("setupHost").value = ""; get("setupHost").oninput(); },
  "a row selected": get => get("setupCandidates").onclick({ target: { closest: () => ({ dataset: { swHost: "192.168.1.60", swPort: "2222" } }) } }),
};
async function searchTwice(first, action, second) {
  const { document } = makeDom();
  const get = id => document.getElementById(id);
  const sent = [];
  let candidates = first;
  const ctrl = wizard.mount({ document, storage: makeStorage(), api: async (path, body) => { sent.push(body); return { candidates, hint: "none" }; } });
  const now = () => [get("setupHost").value, get("setupPort").value, get("setupPairBtn").disabled, get("setupDiscoverMsg").textContent];
  await ctrl.open({ reason: "menu", autoDiscover: false });
  await ctrl.discover();
  const before = now();
  between[action](get);
  candidates = second;
  await ctrl.discover();
  return { before, after: now(), sent, rows: get("setupCandidates").innerHTML };
}

// Pairing still has to be approved on the headset, so the first one is offered as selected.
// The server marks what may be filled in, always the first here. This test passes on the wizard of
// v0.4.80 too, which fills in the first.
test("announced and saved devices: the first is filled in, and a rescan leaves the address alone", async () => {
  const one = "Found a Steam Frame on your network. Select it below or edit the IP.";
  const lists = {
    "none": [[], null, "none"],
    "one": [[found(50)], "192.168.1.50", one],
    "one, asleep": [[found(50, asleep)], "192.168.1.50", one],
    "one, SSH only": [[found(50, { devkit_reachable: false })], "192.168.1.50", one],
    "another": [[found(60)], "192.168.1.60", one],
    "two": [[found(50), found(60)], "192.168.1.50", "Found 2 candidates on your network."],
    "two, the other first": [[found(60), found(50)], "192.168.1.60", "Found 2 candidates on your network."],
    "a saved one and an announced one asleep": [[found(50, { source: "saved", advertised: false }), found(60, asleep)], "192.168.1.50", "Found 2 candidates on your network."],
    "one with a custom port": [[found(50, { port: 2222 })], "192.168.1.50", one, "2222"],
  };
  for (const [a, [first, host, message, port = "22"]] of Object.entries(lists)) {
    for (const action of Object.keys(between)) {
      for (const [b, [second, host2, message2, port2 = "22"]] of Object.entries(lists)) {
        const state = `${a}, then ${action}, then ${b}`;
        const { before, after, sent } = await searchTwice(first, action, second);
        assert.deepEqual(before, [host || "", host ? port : "22", !host, message], state);
        const kept = { "another address typed": ["10.0.0.9", before[1]], "the address cleared": ["", before[1]], "a row selected": ["192.168.1.60", "2222"] }[action]
          || [before[0], before[1]];
        const [h, p] = kept[0] ? kept : [host2 || "", host2 ? port2 : kept[1]];
        assert.deepEqual(after, [h, p, !h, message2], state);
        assert.deepEqual(sent[1], { port: Number(kept[1]), ...(kept[0] ? { host: kept[0] } : {}) }, state);
      }
    }
  }
});

test("a device the server doesn't mark is never filled in, and can be selected", async () => {
  const lists = {
    "one": [found(60, scanned)],
    "two": [found(60, scanned), found(70, scanned)],
    "one on a custom port": [found(60, { ...scanned, port: 2222 })],
    "one, SSH off": [found(60, { ...scanned, ssh_reachable: false })],
    "a last IP": [found(60, { source: "saved", advertised: false, prefill: false })],
    "an announced IPv6 address": [found(60, { host: "fd00::60", ip: "fd00::60", prefill: false })],
  };
  for (const [a, first] of Object.entries(lists)) {
    for (const action of Object.keys(between)) {
      for (const [b, second] of Object.entries(lists)) {
        const state = `${a}, then ${action}, then ${b}`;
        const { before, after, rows } = await searchTwice(first, action, second);
        assert.deepEqual(before, ["", "22", true, "Select your headset below, or wake it and rescan."], state);
        const chosen = { "another address typed": ["10.0.0.9", "22"], "a row selected": ["192.168.1.60", "2222"] }[action] || ["", "22"];
        assert.deepEqual(after.slice(0, 3), [...chosen, !chosen[0]], state);
        for (const row of second) assert.ok(rows.includes(`data-sw-host="${row.host}" data-sw-port="${row.port}"`), state);
      }
    }
  }
  // Wherever it is in the list, only the marked one is filled in.
  const { before } = await searchTwice([found(60, scanned), found(70, { prefill: false }), found(50, asleep)], "nothing", []);
  assert.deepEqual(before.slice(0, 2), ["192.168.1.50", "22"]);
});

test("of two rows for one IP, only the port that is set shows as selected", () => {
  const rows = [found(50, { port: 2222 }), found(50)];
  for (const [host, port] of [["192.168.1.50", "22"], ["192.168.1.50:2222", "22"], ["192.168.1.50", "2222"]]) {
    const html = wizard.candidateRows(rows, host, port);
    const selected = [...html.matchAll(/data-sw-port="(\d+)" aria-pressed="true"/g)].map(m => m[1]);
    assert.deepEqual(selected, [host.includes(":") ? "2222" : port]);
  }
});

test("2-step wizard discovers headset, polls waiting_for_pairing_mode, and completes pairing", async () => {
  const { document } = makeDom();
  const calls = [];
  let pairCount = 0;
  let pairedResult = null;
  const api = async (endpoint, body) => {
    calls.push([endpoint, body]);
    if (endpoint === "/api/setup/discover") {
      return {
        candidates: [{ prefill: true, host: "192.168.1.42", ip: "192.168.1.42", port: 22, devkit_reachable: true, ssh_reachable: true, rtt_ms: 4 }],
      };
    }
    if (endpoint === "/api/setup/pair-devkit") {
      pairCount += 1;
      if (pairCount === 1) {
        return { ok: false, status: "waiting_for_pairing_mode", retry_after_ms: 10, message: "Open Pair new host" };
      }
      return { ok: true, status: "paired", alias: body.alias, host: body.host, device: { id: "new" }, route_generation: 1, ssh_verified: true };
    }
    throw new Error("unexpected endpoint " + endpoint);
  };

  const ctrl = wizard.mount({
    document,
    api,
    onPaired: res => { pairedResult = res; },
    sleep: async () => {},
    storage: makeStorage(),
  });

  await ctrl.open({ reason: "menu", autoDiscover: false });
  assert.equal(document.getElementById("setupWizardDlg").open, true);

  await ctrl.discover();
  assert.equal(document.getElementById("setupHost").value, "192.168.1.42");
  assert.equal(document.getElementById("setupStep1Badge").textContent, "✓");

  const res = await ctrl.pair();
  assert.equal(res.ok, true);
  assert.equal(pairCount, 2);
  assert.equal(pairedResult.alias, "frame");
  assert.equal(document.getElementById("setupDoneBtn").textContent, "Later");
  ctrl.connectionChanged({ phase: "connected", device: { id: "new" }, via: { host: res.host }, route_generation: 1 }, true);
  assert.equal(document.getElementById("setupDoneBtn").textContent, "Later");
  ctrl.connectionChanged({ phase: "connected", device: { id: "new" }, via: { host: res.host },
    route_generation: 1, status_id: 'fresh' }, { status_id: 'fresh' });
  assert.equal(document.getElementById("setupStep2Badge").textContent, "✓");
  assert.equal(document.getElementById("setupDoneBtn").textContent, "Done");
});

test("paired but asleep: retry the connection without another registration, finish only after status", async () => {
  const { document } = makeDom();
  const get = id => document.getElementById(id);
  const device = { id: "new", name: "Steam Frame" };
  const calls = [];
  const ctrl = wizard.mount({ document, api: async (path, body) => {
    calls.push(body.action || path);
    return { ok: true, device, route_generation: 1, ssh_verified: false };
  }});
  await ctrl.open({ host: "192.0.2.40", autoDiscover: false });
  await get("setupPairBtn").onclick();
  assert.equal(get("setupStep2Badge").textContent, "2");
  assert.notEqual(get("setupPairStatus").className, "sw-status ok");
  ctrl.connectionChanged({ phase: "failed", device, route_generation: 1, error: { message: "No response." } });
  assert.match(get("setupPairStatus").textContent, /wake/i);
  assert.equal(get("setupPairBtn").textContent, "Retry connection");
  await get("setupPairBtn").onclick();
  assert.deepEqual(calls, ["/api/setup/pair-devkit", "retry"]);
  assert.equal(get("setupHost").value, "192.0.2.40");
  ctrl.connectionChanged({ phase: "connected", device: { id: "old" }, route_generation: 1 }, true);
  assert.notEqual(get("setupDoneBtn").textContent, "Done");
  ctrl.connectionChanged({ phase: "connected", device, route_generation: 1 });
  assert.notEqual(get("setupDoneBtn").textContent, "Done");
  ctrl.connectionChanged({ phase: "connected", device, via: { host: '192.0.2.40' }, route_generation: 1,
    status_id: 'live' }, { status_id: 'live' });
  assert.equal(get("setupDoneBtn").textContent, "Done");
  ctrl.connectionChanged({ phase: "failed", device, route_generation: 1, error: { message: "Disconnected" } });
  assert.equal(get("setupDoneBtn").textContent, "Later");
});

test("a key warning opens the existing review for that headset only, without losing setup", async () => {
  const { document } = makeDom();
  const get = id => document.getElementById(id);
  const checked = [];
  const device = { id: "new" };
  const failed = { phase: "failed", device, route_generation: 1, error: { hostkey: { state: "changed" }, message: "Key changed" } };
  const ctrl = wizard.mount({ document, api: async () => ({ ok: true, device, route_generation: 1 }), onCheckKey: id => checked.push(id) });
  await ctrl.open({ host: "192.0.2.40", autoDiscover: false });
  await ctrl.pair();
  ctrl.connectionChanged({ ...failed, device: { id: "other" } });
  assert.equal(get("setupCheckKeyBtn").hidden, true);
  ctrl.connectionChanged(failed);
  assert.equal(get("setupCheckKeyBtn").hidden, false);
  await get("setupCheckKeyBtn").onclick();
  assert.deepEqual(checked, ["new"]);
  assert.equal(get("setupWizardDlg").open, true);
  get("setupHost").value = "192.0.2.41";
  get("setupHost").oninput();
  ctrl.connectionChanged(failed);
  assert.equal(get("setupCheckKeyBtn").hidden, true);
  assert.equal(get("setupPairBtn").textContent, "Pair with Headset");
  assert.equal(get("setupPairStatus").hidden, true);
});

test("key review ignores a replaced scan, stale submit, Escape and a late trust response", async () => {
  const { document } = makeDom();
  const get = id => document.getElementById('trust' + id);
  document.body.innerHTML = ['Title', 'Text', 'Keys', 'Msg', 'How', 'Go', 'Cancel', 'Form', 'Dlg', 'Cmd']
    .map(id => `<div id="trust${id}"></div>`).join('');
  const scans = [], submissions = [];
  const ui = connection.mount({ document, window: {}, bind: false, api: async (path, body) => {
    if (!body) return { devices: ui.dv.list, active: 'B', networks: [] };
    if (body.action === 'identity-scan') return new Promise((resolve, reject) => scans.push({
      finish: () => resolve({ scan: { type: 'ssh-ed25519', host: body.id, fingerprint: `key-${body.id}` } }), reject,
    }));
    return new Promise(resolve => submissions.push({ body, resolve }));
  } });
  ui.dv.list = ['A', 'B'].map(id => ({ id, name: `Headset ${id}` }));
  const event = { preventDefault() {} };
  try {
    const first = ui.openTrust('A');
    get('Cancel').onclick();
    const second = ui.openTrust('B');
    scans[1].finish(); await second;
    scans[0].finish(); await first;
    assert.match(get('Keys').innerHTML, /key-B/);
    const oldSubmit = get('Form').onsubmit;
    const saving = oldSubmit(event);
    assert.deepEqual(submissions[0].body, { action: 'identity-trust', id: 'B', fingerprint: 'key-B' });
    const replaced = ui.openTrust('A');
    submissions[0].resolve({ ok: true }); await saving;
    assert.equal(get('Dlg').open, true);
    assert.equal(get('Go').disabled, true);
    const current = ui.openTrust('B');
    scans[3].finish(); await current;
    scans[2].reject(Error('stale error')); await replaced;
    assert.doesNotMatch(get('Text').textContent, /stale error/);
    await oldSubmit(event);
    const escaped = get('Form').onsubmit;
    get('Dlg').close();
    await escaped(event);
    assert.equal(submissions.length, 1);
    const changed = ui.openTrust('B');
    ui.onConnection({ phase: 'failed', device: { id: 'B' } });
    ui.onConnection({ phase: 'failed', device: { id: 'A' } });
    scans[4].finish(); await changed;
    assert.equal(get('Dlg').open, false);
    assert.equal(get('Go').disabled, true);
  } finally { ui.destroy(); }
});

test("a live link alone is not a usable connection; the page must read headset status", async () => {
  const { document } = makeDom();
  const device = { id: "new", name: "Steam Frame" };
  const ctrl = wizard.mount({ document, api: async () => ({ ok: true, device, route_generation: 1 }) });
  const get = id => document.getElementById(id);
  let available = false;
  const ui = connection.mount({ document, window: { frameSetupWizard: ctrl }, bind: false,
    api: async path => {
      if (path === "/api/devices") return { devices: [], networks: [] };
      if (!available) throw Error("Headset not ready");
      return { status_id: 'live', sample: { hostname: "steamframe" } };
    } });
  try {
    await ctrl.open({ host: "192.0.2.40", autoDiscover: false });
    await ctrl.pair();
    ui.onConnection({ device, route_generation: 1, phase: "failed", error: { auth: "denied" } });
    assert.equal(get("setupPairAgainBtn").hidden, false);
    ui.onConnection({ device, route_generation: 1, phase: "connected", status_id: 'live', via: { host: '192.0.2.40' } });
    await ui.refresh();
    assert.equal(get("setupDoneBtn").textContent, "Later");
    assert.equal(get("setupPairBtn").textContent, "Retry connection");
    available = true;
    await ui.refresh();
    assert.equal(get("setupDoneBtn").textContent, "Done");
    ui.onConnection({ device, route_generation: 1, phase: "failed", error: { hostkey: { state: "missing" } } });
    assert.equal(get("setupCheckKeyBtn").hidden, false);
    assert.equal(get("setupDoneBtn").textContent, "Later");
  } finally {
    ui.destroy();
  }
});

for (const startup of [true, false]) test(`re-pairing the same ID ignores stale success and failure ${startup ? 'before' : 'after'} the first link event`, async () => {
  const html = fs.readFileSync(path.join(__dirname, '../ui/index.html'), 'utf8');
  const start = html.indexOf('window.frameSetupWizard = FrameSetupWizard.mount(');
  for (const late of ['success', 'failure']) {
    const { document } = makeDom();
    const window = {}, reads = [], rendered = [];
    document.body.innerHTML = '<button id="offRetry"></button>';
    const retry = document.getElementById('offRetry');
    const device = { id: 'existing', name: 'Frame' };
    const done = () => document.getElementById('setupDoneBtn').textContent;
    let address = '192.0.2.10';
    const api = async (path, body) => {
      if (path === '/api/status') return new Promise((resolve, reject) => reads.push({ address, resolve, reject }));
      if (path === '/api/setup/pair-devkit') {
        address = body.host;
        return { ok: true, device, route_generation: 2 };
      }
      return { active: device.id, devices: [device], networks: [] };
    };
    const ui = connection.mount({ document, window, api, bind: false, render: sample => rendered.push(sample.hostname) });
    try {
      vm.runInNewContext(html.slice(start, html.indexOf('\n});', start) + 4), {
        document, window, api, FrameSetupWizard: wizard, connUI: ui, HOST: {}, log() {},
        loadDevices: ui.loadDevices, retryNow: ui.retryNow,
      });
      if (!startup) ui.onConnection({ device, phase: 'connected', attempt: 1, route_generation: 1 });
      const old = ui.refresh();
      await window.frameSetupWizard.open({ host: '192.0.2.41', autoDiscover: false });
      await window.frameSetupWizard.pair();
      ui.onConnection({ device, phase: 'connecting', attempt: 2, route_generation: 2 });
      assert.equal(retry.disabled, false);
      ui.onConnection({ device, phase: 'connected', attempt: 2, status_id: 'fresh', route_generation: 2, via: { host: 'frame.local', ip: address } });
      const fresh = ui.refresh();
      assert.deepEqual(reads.map(read => read.address), ['192.0.2.10', '192.0.2.41']);
      if (late === 'success') {
        reads[0].resolve({ hostname: 'OLD-HEADSET' }); await old;
        assert.equal(done(), 'Later');
        assert.equal(ui.refresh(), fresh);
        assert.equal(retry.disabled, true);
      }
      reads[1].resolve({ status_id: 'fresh', sample: { hostname: 'NEW-HEADSET' } }); await fresh;
      if (late === 'failure') {
        reads[0].reject(Error('stale failure')); await old;
      }
      assert.deepEqual(rendered, ['NEW-HEADSET']);
      assert.equal(retry.disabled, false);
      assert.equal(ui.shared.stateRead.valid, true);
      assert.equal(done(), 'Done');
    } finally { ui.destroy(); }
  }
});

test('Done belongs to one successful attempt on the approved target, not a still-online alias', async () => {
  const { document } = makeDom();
  const window = {}, reads = [];
  const device = { id: 'same', name: 'Frame', port: 22, user: 'steamos' };
  const done = () => document.getElementById('setupDoneBtn').textContent;
  const api = async path => {
    if (path === '/api/setup/pair-devkit') return { ok: true, device, host: 'frame.local', port: 22, user: 'steamos', route_generation: 1 };
    if (path === '/api/status') return new Promise((resolve, reject) => reads.push({ resolve, reject }));
    return { active: device.id, devices: [device], networks: [] };
  };
  const ui = connection.mount({ document, window, api, bind: false });
  const ctrl = window.frameSetupWizard = wizard.mount({ document, api, onActivated: ui.pairedDevice });
  const event = (attempt, host = 'frame.local') => ui.onConnection({ device, phase: 'connected', attempt,
    route_generation: 1, status_id: 'read-' + attempt, via: { host, ip: host === 'frame.local' ? '192.0.2.41' : host } });
  try {
    await ctrl.open({ host: 'frame.local', autoDiscover: false });
    await ctrl.pair();
    event(2);
    reads[0].resolve({ status_id: 'read-2', sample: { hostname: 'Frame' } }); await ui.refresh();
    assert.equal(done(), 'Done');
    event(3);
    assert.equal(done(), 'Later');
    const stale = ui.refresh();
    event(4, '192.0.2.10');
    reads[1].resolve({ status_id: 'read-3', sample: { hostname: 'Stale' } }); await stale;
    reads[2].resolve({ status_id: 'read-4', sample: { hostname: 'Old address' } }); await ui.refresh();
    assert.equal(done(), 'Later');
    assert.match(document.getElementById('setupPairStatus').textContent, /retry/i);
    event(5);
    reads[3].reject(Error('not ready')); await ui.refresh();
    assert.equal(done(), 'Later');
    const fresh = ui.refresh();
    reads[4].resolve({ status_id: 'read-5', sample: { hostname: 'Frame' } }); await fresh;
    assert.equal(done(), 'Done');
  } finally { ui.destroy(); }
});

test('a gap in connection events cannot confirm setup with a different or unproven status', async () => {
  const { document } = makeDom();
  const device = { id: 'existing', name: 'Frame', port: 22, user: 'steamos' };
  const window = {}, rendered = [], requests = [];
  const get = id => document.getElementById('setup' + id);
  const target = '192.0.2.41';
  const snapshot = (attempt, host) => ({ device, phase: 'connected', route_generation: 1,
    attempt, via: { host }, status_id: 'read-' + attempt });
  let result = { status_id: 'read-4', sample: { hostname: 'wrong' } };
  const api = async (path, body, id, attempt) => {
    if (path === '/api/status') {
      requests.push([id, attempt]);
      return result;
    }
    if (path === '/api/setup/pair-devkit') return { ok: true, device, host: target,
      user: device.user, port: device.port, route_generation: 1 };
    return { active: device.id, devices: [device], networks: [] };
  };
  const ui = connection.mount({ document, window, api, bind: false, render: sample => rendered.push(sample.hostname) });
  const ctrl = window.frameSetupWizard = wizard.mount({ document, api, onActivated: ui.pairedDevice });
  try {
    await ctrl.open({ host: target, autoDiscover: false });
    await ctrl.pair();
    ui.onConnection(snapshot(3, target));
    await ui.refresh();
    assert.equal(get('DoneBtn').textContent, 'Later');
    assert.equal(get('WizardDlg').open, true);
    assert.deepEqual(requests, [[device.id, 'read-3']]);
    for (result of [{ hostname: 'no proof' }, { stale: true }]) {
      await ui.refresh();
      assert.equal(get('DoneBtn').textContent, 'Later');
    }
    assert.deepEqual(rendered, []);
    result = { status_id: 'read-4', sample: { hostname: 'old' } };
    ui.onConnection(snapshot(4, '192.0.2.10'));
    await ui.refresh();
    assert.equal(get('DoneBtn').textContent, 'Later');
    result = { status_id: 'read-5', sample: { hostname: 'approved' } };
    ui.onConnection(snapshot(5, target));
    await ui.refresh();
    assert.equal(get('DoneBtn').textContent, 'Done');
    assert.deepEqual(rendered, ['old', 'approved']);
    result = { stale: true };
    await ui.refresh();
    assert.equal(get('DoneBtn').textContent, 'Later');
    get('DoneBtn').onclick();
    assert.equal(get('WizardDlg').open, false);
    assert.notEqual(ctrl.state.connection?.phase, 'connected');
  } finally { ui.destroy(); }
});

test('activation replaces an ordinary in-flight poll and ignores its delayed error', async () => {
  const { document } = makeDom();
  const window = {}, reads = [];
  const device = { id: 'same', name: 'Frame' };
  let activate;
  const api = async (path, body, id, proof) => {
    if (path === '/api/setup/pair-devkit') return { ok: true, device, route_generation: null };
    if (body?.action === 'use') return new Promise(resolve => { activate = resolve; });
    if (path === '/api/status') return new Promise((resolve, reject) => reads.push({ resolve, reject, proof }));
    return { active: device.id, devices: [device], networks: [] };
  };
  const ui = connection.mount({ document, window, api, bind: false });
  const ctrl = window.frameSetupWizard = wizard.mount({ document, api, onActivated: ui.pairedDevice });
  try {
    await ctrl.open({ host: 'frame.local', autoDiscover: false });
    await ctrl.pair();
    const retry = document.getElementById('setupPairBtn').onclick();
    ui.onConnection({ device, phase: 'connected', attempt: 3, route_generation: 2,
      status_id: 'current', via: { host: 'frame.local' } });
    const previous = ui.refresh();
    activate({ active: device.id, route_generation: 2 });
    await retry;
    assert.deepEqual(reads.map(read => read.proof), [undefined, 'current']);
    reads[1].resolve({ status_id: 'current', sample: { hostname: 'Frame' } });
    await ui.refresh();
    reads[0].reject(Error('obsolete failure'));
    await previous;
    assert.equal(ui.shared.state.hostname, 'Frame');
    assert.equal(document.getElementById('setupDoneBtn').textContent, 'Done');
  } finally { ui.destroy(); }
});

test('a saved pairing waits for activation, then a fresh sample from that route', async () => {
  const { document } = makeDom();
  const get = id => document.getElementById('setup' + id);
  const device = { id: 'same-id', name: 'Frame' };
  const calls = [], attempts = [];
  const ctrl = wizard.mount({ document, api: async (path, body) => {
    calls.push(body.action || path);
    if (path === '/api/setup/pair-devkit') return { ok: true, status: 'paired', device, route_generation: null, pairing_id: 'saved' };
    assert.deepEqual(body, { action: 'use', id: device.id, pairing_id: 'saved' });
    return new Promise((resolve, reject) => attempts.push({ resolve, reject }));
  } });
  const connected = generation => ctrl.connectionChanged({ device, phase: 'connected', via: { host: 'frame.local' },
    route_generation: generation, status_id: 'saved' }, { status_id: 'saved' });
  await ctrl.open({ host: 'frame.local', autoDiscover: false });
  await ctrl.pair();
  connected(3);
  assert.equal(get('DoneBtn').textContent, 'Later');
  assert.match(get('PairStatus').textContent, /saved.*finish.*retry/i);
  assert.equal(get('PairBtn').disabled, false);
  const refused = get('PairBtn').onclick();
  connected(3);
  assert.equal(get('DoneBtn').textContent, 'Later');
  attempts[0].reject(Error('Work in progress'));
  await refused;
  connected(3);
  assert.match(get('PairStatus').textContent, /Work in progress/);
  assert.equal(get('DoneBtn').textContent, 'Later');
  const retry = get('PairBtn').onclick();
  connected(4);
  assert.equal(get('DoneBtn').textContent, 'Later');
  attempts[1].resolve({ active: device.id, route_generation: 4 });
  await retry;
  connected(3);
  ctrl.connectionChanged({ device, phase: 'connected', route_generation: 4 });
  assert.equal(get('DoneBtn').textContent, 'Later');
  connected(4);
  assert.equal(get('DoneBtn').textContent, 'Done');
  connected(5);
  assert.equal(get('DoneBtn').textContent, 'Later');
  assert.deepEqual(calls, ['/api/setup/pair-devkit', 'use', 'use']);
});

test('closing or editing a saved pairing leaves the next setup independent of its late retry', async () => {
  for (const close of [true, false]) {
    const { document } = makeDom();
    const get = id => document.getElementById('setup' + id);
    const device = { id: 'existing', name: 'Frame' };
    const activations = [], requests = [];
    let finish;
    const ctrl = wizard.mount({ document, onActivated: (...args) => activations.push(args), api: async (path, body) => {
      requests.push(body.pairing_id || body.host);
      if (path === '/api/devices') return new Promise(resolve => { finish = resolve; });
      return { ok: true, device, host: body.host, route_generation: null, pairing_id: 'saved-' + body.host };
    } });
    await ctrl.open({ host: '192.0.2.41', autoDiscover: false });
    await ctrl.pair();
    const retry = get('PairBtn').onclick();
    if (close) {
      ctrl.close();
      await ctrl.open({ host: '192.0.2.80', autoDiscover: false });
    } else {
      get('Host').value = '192.0.2.80';
      get('Host').oninput();
    }
    await ctrl.pair();
    finish({ active: device.id, route_generation: 2 });
    await retry;
    ctrl.connectionChanged({ device, phase: 'connected', route_generation: 2, via: { host: '192.0.2.41' } }, true);
    assert.deepEqual(activations, []);
    assert.deepEqual(requests, ['192.0.2.41', 'saved-192.0.2.41', '192.0.2.80']);
    assert.equal(get('DoneBtn').textContent, 'Later');
    assert.match(get('PairStatus').textContent, /saved.*retry/i);
  }
});

test('a delayed activation rechecks an already connected route without clearing a newer selection', async () => {
  for (const switched of [false, true]) {
    const { document } = makeDom();
    const window = {}, reads = [];
    const device = { id: 'saved', name: 'Frame' };
    const get = id => document.getElementById('setup' + id);
    let activate;
    const api = async (path, body) => {
      if (path === '/api/setup/pair-devkit') return { ok: true, device, route_generation: null };
      if (body?.action === 'use') return new Promise(resolve => { activate = resolve; });
      if (path === '/api/status') return new Promise(resolve => reads.push(resolve));
      return { active: device.id, devices: [device], networks: [] };
    };
    const ui = connection.mount({ document, window, api, bind: false });
    const ctrl = window.frameSetupWizard = wizard.mount({ document, api, onActivated: ui.pairedDevice });
    try {
      await ctrl.open({ host: 'frame.local', autoDiscover: false });
      await ctrl.pair();
      const retry = get('PairBtn').onclick();
      ui.onConnection({ device, phase: 'connected', attempt: 1, status_id: 'active', route_generation: 4, via: { host: 'frame.local' } });
      reads[0]({ hostname: 'Steam Frame' });
      await ui.refresh();
      assert.equal(get('DoneBtn').textContent, 'Later');
      if (switched) {
        ui.onConnection({ device: { id: 'other', name: 'Other' }, phase: 'connected', attempt: 2, status_id: 'other', route_generation: 5 });
        reads[1]({ hostname: 'Other' });
        await ui.refresh();
      }
      activate({ active: device.id, route_generation: 4 });
      await retry;
      assert.equal(get('DoneBtn').textContent, 'Later');
      if (switched) {
        assert.equal(ui.shared.state?.hostname, 'Other');
        assert.match(get('PairStatus').textContent, /Select Frame in Devices/);
      } else {
        reads[1]({ status_id: 'active', sample: { hostname: 'Alternate route' } });
        await ui.refresh();
        assert.equal(get('DoneBtn').textContent, 'Done');
      }
    } finally { ui.destroy(); }
  }
});

test("only an open, current wizard commits an approval, never a stopped, closed or edited request", async () => {
  for (const action of ["stop", "close", "edit", "continue"]) {
    const { document } = makeDom();
    const get = id => document.getElementById(id);
    const calls = [], notices = [];
    let approve;
    const ctrl = wizard.mount({ document, onLatePair: text => notices.push(text), api: async (path, body) => {
      calls.push(body);
      if (body.approval) return { ok: true, device: { id: "saved" } };
      return new Promise(resolve => { approve = resolve; });
    } });
    await ctrl.open({ host: "192.0.2.40", autoDiscover: false });
    const pending = ctrl.pair();
    if (action === "stop") ctrl.cancelPairing();
    if (action === "close") ctrl.close();
    if (action === "edit") {
      get("setupHost").value = "192.0.2.41";
      get("setupHost").oninput();
    }
    approve({ ok: true, status: "approved", approval: "one-use" });
    await pending;
    assert.equal(calls[0].defer_activation, true);
    assert.equal(get("setupHost").disabled, false);
    assert.equal(get("setupDoneBtn").textContent, "Later");
    if (action === "continue") assert.deepEqual(calls.slice(1), [{ approval: "one-use" }]);
    else {
      assert.equal(calls.length, 1);
      assert.match(notices[0] || get("setupPairStatus").textContent, /approved.*not saved.*revoke/i);
    }
  }
});

test("stop ends the wait, not headset approval; reconcile late answers without reconnecting", async () => {
  const { document } = makeDom();
  const get = id => document.getElementById(id);
  const paired = [];
  let finish;
  const ctrl = wizard.mount({ document, api: () => new Promise(resolve => { finish = resolve; }), onPaired: res => paired.push(res) });
  await ctrl.open({ host: "192.0.2.40", autoDiscover: false });
  assert.match(get("setupWizardDlg").innerHTML, /passwordless SSH access/i);
  assert.match(get("setupWizardDlg").innerHTML, /Remove.*does not revoke/i);
  assert.match(get("setupWizardDlg").innerHTML, /authorized_keys/);
  for (const [result, wording] of [
    [{ ok: true, device: { id: "new" } }, /approved.*saved/i],
    [{ ok: false, status: "refused" }, /refused/i],
    [{ ok: false, status: "timeout" }, /could not confirm/i],
  ]) {
    const pending = get("setupPairBtn").onclick();
    assert.equal(get("setupHost").disabled, true);
    get("setupCancelPairBtn").onclick();
    assert.match(get("setupPairStatus").textContent, /stopped waiting.*decline/i);
    assert.doesNotMatch(get("setupPairStatus").textContent, /cancelled/i);
    finish(result);
    await pending;
    ctrl.connectionChanged({ phase: "connected", device: { id: "new" } }, true);
    assert.match(get("setupPairStatus").textContent, wording);
    assert.equal(get("setupHost").value, "192.0.2.40");
    assert.equal(get("setupHost").disabled, false);
    assert.equal(get("setupPairBtn").disabled, false);
    assert.equal(get("setupDoneBtn").textContent, "Later");
  }
  assert.deepEqual(paired, []);
});

test("a late approval cannot reopen setup or take over a newer headset's result", async () => {
  const { document } = makeDom();
  const get = id => document.getElementById(id);
  const pending = [], paired = [], notices = [];
  const ctrl = wizard.mount({ document, api: () => new Promise(resolve => pending.push(resolve)),
    onPaired: res => paired.push(res.device.id), onLatePair: text => notices.push(text) });
  await ctrl.open({ host: "192.0.2.40", autoDiscover: false });
  const first = ctrl.pair();
  get("setupCancelPairBtn").onclick();
  await ctrl.open({ host: "192.0.2.41", autoDiscover: false });
  const second = ctrl.pair();
  pending[1]({ ok: true, device: { id: "new" }, route_generation: 1 });
  await second;
  ctrl.connectionChanged({ phase: "connected", device: { id: "new" }, route_generation: 1,
    via: { host: '192.0.2.41' }, status_id: 'second' }, { status_id: 'second' });
  pending[0]({ ok: false, status: "superseded" });
  await first;
  assert.match(notices[0], /192\.0\.2\.40.*approved/i);
  assert.equal(get("setupHost").value, "192.0.2.41");
  assert.equal(get("setupDoneBtn").textContent, "Done");
  const third = ctrl.pair();
  ctrl.close();
  pending[2]({ ok: true, device: { id: "late" } });
  await third;
  assert.match(notices[1], /approved.*saved/i);
  assert.equal(get("setupWizardDlg").open, false);
  assert.deepEqual(paired, ["new"]);
});

test("stopping between approval polls does not send another request when the timer fires", async () => {
  const { document } = makeDom();
  let wake, requests = 0;
  const ctrl = wizard.mount({ document, sleep: () => new Promise(resolve => { wake = resolve; }),
    api: async () => ++requests === 1 ? { status: "waiting_for_pairing_mode" } : { ok: true } });
  await ctrl.open({ host: "192.0.2.40", autoDiscover: false });
  const first = ctrl.pair();
  await Promise.resolve();
  ctrl.cancelPairing();
  wake();
  await first;
  assert.equal(requests, 1);
  assert.match(document.getElementById("setupPairStatus").textContent, /Stopped waiting/);
  await ctrl.pair();
  assert.equal(requests, 2);
});

// The terminal's question. answer: what the user does once it's shown.
const turn = () => new Promise(resolve => setImmediate(resolve));
async function pressTerminal(document, answer = "setupTerminalGo") {
  const get = id => document.getElementById(id);
  const pressed = get("setupTerminalBtn").onclick();
  await turn();
  const shown = get("setupTerminalDlg").open && ["User", "Host", "Port"].map(id => get("setupTerminal" + id).textContent);
  if (shown) typeof answer === "function" ? answer(get) : get(answer).onclick();
  await pressed;
  assert.equal(get("setupTerminalDlg").open, false);
  return shown;
}
const target = body => ({ user: "steamos", host: body.host, port: 22 });

test("unreachable devkit recommends terminal fallback and fallback button invokes callback", async () => {
  const { document } = makeDom();
  let fallbackArgs = null;
  const api = async (endpoint, body) => {
    if (endpoint === "/api/setup/pair-devkit") {
      return { ok: false, status: "unreachable", error: "Devkit not reachable", fallback_recommended: true };
    }
    if (endpoint === "/api/setup/terminal-target") return target(body);
    return { candidates: [] };
  };

  const ctrl = wizard.mount({
    document,
    api,
    onTerminalFallback: args => { fallbackArgs = args; return true; },
    sleep: async () => {},
    storage: makeStorage(),
  });

  await ctrl.open({ alias: "frame-2", host: "10.0.0.9", port: 2222, autoDiscover: false });
  const res = await ctrl.pair();
  assert.equal(res.ok, false);
  assert.equal(ctrl.state.fallbackRecommended, true);
  assert.equal(document.getElementById("setupTerminalBtn").classList.contains("highlight"), true);

  await pressTerminal(document);
  assert.deepEqual(fallbackArgs, { alias: "frame-2", host: "10.0.0.9:2222", port: 2222 });
  assert.equal(document.getElementById("setupPairStatus").className, "sw-status ok");
});

test("embedded host:port and [ipv6]:port send embeddedPort without colliding with collapsed port=22", async () => {
  const { document } = makeDom();
  const calls = [];
  const api = async (endpoint, body) => {
    calls.push([endpoint, body]);
    if (endpoint === "/api/setup/discover") return { candidates: [] };
    return { ok: true, status: "paired", alias: body.alias, host: body.host, message: "Paired!" };
  };
  const ctrl = wizard.mount({ document, api, sleep: async () => {}, storage: makeStorage() });
  await ctrl.open({ autoDiscover: false });
  document.getElementById("setupHost").value = "192.168.1.40:2222";
  assert.equal(document.getElementById("setupPort").value, "22");

  await ctrl.discover();
  assert.deepEqual(calls[0], ["/api/setup/discover", { host: "192.168.1.40", port: 2222 }]);

  await ctrl.pair();
  assert.deepEqual(calls[1], ["/api/setup/pair-devkit", {
    host: "192.168.1.40",
    alias: "frame",
    port: 2222,
    wait_for_pairing_mode: false,
    defer_activation: true,
  }]);

  document.getElementById("setupHost").value = "[fe80::1]:2200";
  await ctrl.pair();
  assert.deepEqual(calls[2], ["/api/setup/pair-devkit", {
    host: "fe80::1",
    alias: "frame",
    port: 2200,
    wait_for_pairing_mode: false,
    defer_activation: true,
  }]);
});

test("terminal fallback never shows green success on falsy/failed callback and normalizes bracketed IPv6", async () => {
  const { document } = makeDom();
  let mode = "undefined";
  const received = [];
  const ctrl = wizard.mount({
    document,
    api: async (endpoint, body) => endpoint === "/api/setup/terminal-target" ? target(body) : { candidates: [] },
    onTerminalFallback: async (args) => {
      received.push(args);
      if (mode === "undefined") return undefined;
      if (mode === "false") return false;
      if (mode === "throw") throw new Error("No terminal available");
      return { message: "Opened Terminal" };
    },
    sleep: async () => {},
    storage: makeStorage(),
  });

  await ctrl.open({ alias: "frame", host: "[fe80::1]:2222", autoDiscover: false });
  await pressTerminal(document);
  assert.deepEqual(received[0], { alias: "frame", host: "fe80::1", port: 2222 });
  assert.equal(document.getElementById("setupPairStatus").className, "sw-status err");

  mode = "false";
  await pressTerminal(document);
  assert.equal(document.getElementById("setupPairStatus").className, "sw-status err");

  mode = "throw";
  await pressTerminal(document);
  assert.equal(document.getElementById("setupPairStatus").className, "sw-status err");
  assert.match(document.getElementById("setupPairStatus").textContent, /No terminal available/);

  mode = "ok";
  await pressTerminal(document);
  assert.equal(document.getElementById("setupPairStatus").className, "sw-status ok");
  assert.equal(document.getElementById("setupPairStatus").textContent, "Opened Terminal");
});

async function wizardWithTerminal(reply = target) {
  const { document } = makeDom();
  const get = id => document.getElementById(id), calls = [], opened = [];
  const ctrl = wizard.mount({ document, storage: makeStorage(), sleep: async () => {},
    api: async (path, body) => {
      calls.push([path, body]);
      return path === "/api/setup/terminal-target" ? reply(body) : { candidates: [] };
    },
    onTerminalFallback: args => { opened.push(args); return true; } });
  await ctrl.open({ autoDiscover: false });
  return { document, get, calls, opened, ctrl };
}

test("the terminal opens for an address only after a yes to that address", async () => {
  const noes = {
    "Cancel": "setupTerminalCancel",
    "Escape": get => get("setupTerminalDlg").close(),
    "closing the wizard": (get, ctrl) => ctrl.close(),
    "Escape in the wizard": get => get("setupWizardDlg").close(),
    "opening the wizard again": (get, ctrl) => { ctrl.open({ autoDiscover: false }); },
    "another address typed": get => { get("setupHost").value = "192.168.1.99"; get("setupHost").oninput(); },
    "another alias typed": get => { get("setupAlias").value = "second"; get("setupAlias").oninput(); },
    "another row selected": get => get("setupCandidates").onclick({ target: { closest: () => ({ dataset: { swHost: "192.168.1.60" } }) } }),
  };
  for (const [what, no] of Object.entries(noes)) {
    const { document, get, calls, opened, ctrl } = await wizardWithTerminal(() => ({ user: "deck", host: "192.168.1.50", port: 2222 }));
    get("setupHost").value = "192.168.1.50:2222";
    let focused = false;
    get("setupTerminalCancel").focus = () => { focused = true; };
    const shown = await pressTerminal(document, typeof no === "function" ? g => no(g, ctrl) : no);
    assert.deepEqual(shown, ["deck", "192.168.1.50", "2222"], what);
    assert.equal(focused, true, what);
    assert.deepEqual(opened, [], what);
    assert.deepEqual(calls, [["/api/setup/terminal-target", { alias: "frame", host: "192.168.1.50:2222" }]], what);
  }
});

test("the question comes back every time, also after an edit, and a yes counts once", async () => {
  const { document, get, opened } = await wizardWithTerminal();
  for (const [host, answer] of [["192.168.1.50", "setupTerminalCancel"], ["192.168.1.50", "setupTerminalGo"], ["192.168.1.50", "setupTerminalCancel"],
    ["192.168.1.60", "setupTerminalGo"], ["192.168.1.60", "setupTerminalGo"]]) {
    get("setupHost").value = host;
    get("setupHost").oninput();
    const count = opened.length;
    assert.deepEqual(await pressTerminal(document, answer), ["steamos", host, "22"]);
    assert.equal(opened.length, count + (answer === "setupTerminalGo"));
    if (opened.length > count) assert.equal(opened.at(-1).host, host);
  }
});

test("closing or editing while the address is still being checked opens nothing", async () => {
  for (const interrupt of [ctrl => ctrl.close(), (ctrl, get) => get("setupPort").oninput(), ctrl => { ctrl.pair(); }]) {
    let reply;
    const { get, opened, ctrl } = await wizardWithTerminal(() => new Promise(resolve => { reply = resolve; }));
    get("setupHost").value = "192.168.1.50";
    const pressed = get("setupTerminalBtn").onclick();
    await turn();
    assert.equal(get("setupPairStatus").textContent, "Checking the address…");
    await get("setupTerminalBtn").onclick();  // a second press while one is pending does nothing
    interrupt(ctrl, get);
    reply({ user: "steamos", host: "192.168.1.50", port: 22 });
    await pressed;
    await turn();
    assert.deepEqual([opened, get("setupTerminalDlg").open], [[], false]);
    assert.notEqual(get("setupPairStatus").textContent, "Checking the address…");
  }
  // Nor does it open if the address can't be checked.
  const { get, opened } = await wizardWithTerminal(() => { throw new Error("Offline"); });
  get("setupHost").value = "192.168.1.50";
  await get("setupTerminalBtn").onclick();
  assert.deepEqual([opened, get("setupPairStatus").textContent, get("setupPairStatus").className], [[], "Offline", "sw-status err"]);
});

test("a late answer to a stopped pairing is still reported while the terminal's question is up", async () => {
  for (const shown of [false, true]) {
    const { document } = makeDom();
    const get = id => document.getElementById(id), notices = [], opened = [];
    let approve, reply;
    const ctrl = wizard.mount({ document, storage: makeStorage(), sleep: async () => {},
      api: path => new Promise(resolve => { path === "/api/setup/terminal-target" ? reply = resolve : approve = resolve; }),
      onLatePair: text => notices.push(text), onTerminalFallback: args => { opened.push(args); return true; } });
    await ctrl.open({ host: "192.168.1.50", autoDiscover: false });
    const pairing = ctrl.pair();
    get("setupCancelPairBtn").onclick();
    const pressed = get("setupTerminalBtn").onclick();
    if (shown) { reply({ user: "steamos", host: "192.168.1.50", port: 22 }); await turn(); }
    approve({ ok: false, status: "superseded" });
    await pairing;
    assert.match(notices[0], /192\.168\.1\.50.*approved/i);
    if (!shown) { reply({ user: "steamos", host: "192.168.1.50", port: 22 }); await turn(); }
    get("setupTerminalGo").onclick();
    await pressed;
    assert.deepEqual([notices.length, opened.length], [1, 1]);
  }
});

test("without an address the terminal opens at once and looks for the Frame itself", async () => {
  const { document, get, calls, opened, ctrl } = await wizardWithTerminal();
  assert.equal(get("setupTerminalHint").hidden, false);
  assert.equal(await pressTerminal(document), false);
  assert.deepEqual([opened, calls], [[{ alias: "frame", host: undefined, port: 22 }], []]);
  get("setupHost").value = "192.168.1.50";
  get("setupHost").oninput();
  assert.equal(get("setupTerminalHint").hidden, true);
  ctrl.close();
});

test("open resets stale fields/candidates, candidate click resets port, and close cancels in-flight discovery", async () => {
  const { document } = makeDom();
  let resolveDiscover;
  const api = async (endpoint) => {
    if (endpoint === "/api/setup/discover") {
      return new Promise(resolve => { resolveDiscover = resolve; });
    }
    return { ok: true };
  };
  const ctrl = wizard.mount({ document, api, sleep: async () => {}, storage: makeStorage() });

  await ctrl.open({ alias: "frame-2", host: "10.0.0.8", port: 2222, user: "deck", isNew: true, autoDiscover: false });
  assert.equal(document.getElementById("setupAlias").value, "frame-2");
  assert.equal(document.getElementById("setupPort").value, "2222");
  assert.equal(document.getElementById("setupUser").value, "deck");
  assert.equal(document.getElementById("setupAdvanced").open, true);

  // Clicking a port-2222 candidate then a port-22 candidate resets #setupPort unconditionally
  document.getElementById("setupCandidates").onclick({
    target: { closest: () => ({ dataset: { swHost: "10.0.0.9", swPort: "2222" } }) },
  });
  assert.equal(document.getElementById("setupPort").value, "2222");
  document.getElementById("setupCandidates").onclick({
    target: { closest: () => ({ dataset: { swHost: "10.0.0.10", swPort: "22" } }) },
  });
  assert.equal(document.getElementById("setupHost").value, "10.0.0.10");
  assert.equal(document.getElementById("setupPort").value, "22");

  // Re-opening resets all stale fields before applying new opts
  await ctrl.open({ autoDiscover: false });
  assert.equal(document.getElementById("setupAlias").value, "frame");
  assert.equal(document.getElementById("setupHost").value, "");
  assert.equal(document.getElementById("setupPort").value, "22");
  assert.equal(document.getElementById("setupUser").value, "");
  assert.equal(document.getElementById("setupAdvanced").open, false);
  assert.deepEqual(ctrl.state.candidates, []);

  // Closing while discovery is in-flight invalidates runId, clears discovering, and ignores late reply
  const runBefore = ctrl.state.discoverRunId;
  const pending = ctrl.discover();
  assert.equal(ctrl.state.discovering, true);
  ctrl.close();
  assert.equal(ctrl.state.discovering, false);
  assert.ok(ctrl.state.discoverRunId > runBefore + 1);
  resolveDiscover({ candidates: [{ host: "192.168.1.99", ip: "192.168.1.99", port: 22, devkit_reachable: true }] });
  await pending;
  assert.equal(document.getElementById("setupHost").value, "");
  assert.deepEqual(ctrl.state.candidates, []);
});

test("checkFirstRun opens once when needs_setup is true and remembers dismissal", async () => {
  const { document } = makeDom();
  const storage = makeStorage();
  const api = async (endpoint) => {
    if (endpoint === "/api/setup/status") return { local: false, needs_setup: true, active_alias: "frame" };
    return { candidates: [] };
  };
  const ctrl = wizard.mount({ document, api, storage, sleep: async () => {} });
  await ctrl.checkFirstRun();
  assert.equal(document.getElementById("setupWizardDlg").open, true);
  ctrl.close();
  assert.equal(storage.getItem(wizard.DISMISSED_KEY), "1");

  // Second instance in same session respects dismissal
  const dom2 = makeDom();
  const ctrl2 = wizard.mount({ document: dom2.document, api, storage, sleep: async () => {} });
  await ctrl2.checkFirstRun();
  assert.equal(dom2.document.getElementById("setupWizardDlg").open, false);
});

test("inline scripts in ui/index.html parse cleanly with no syntax errors", () => {
  const html = fs.readFileSync(path.join(__dirname, "..", "ui", "index.html"), "utf8");
  assert.match(html, /<script src="\/setup-wizard\.js"><\/script>/);
  const scripts = [...html.matchAll(/<script(?:\s[^>]*)?>([\s\S]*?)<\/script>/g)];
  assert.ok(scripts.length > 0);
  for (let i = 0; i < scripts.length; i++) {
    const code = scripts[i][1].trim();
    if (!code) continue;
    new vm.Script(code, { filename: `ui/index.html#script-${i}` });
  }
});
