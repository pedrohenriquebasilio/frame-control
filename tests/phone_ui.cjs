// Phone notifications card (ui/phone-ui.js): escaping and when it polls. Run: node --test tests/phone_ui.cjs
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const PhoneUI = require('../ui/phone-ui.js');

const ROOT = path.join(__dirname, '..');
const html = fs.readFileSync(path.join(ROOT, 'ui/index.html'), 'utf8');

function fakePage() {
  const els = {};
  const el = () => ({ textContent: '', innerHTML: '', hidden: false, value: 'full', disabled: false, handlers: {},
    addEventListener(kind, fn) { this.handlers[kind] = fn; } });
  for (const id of ['phoneToggle', 'phonePrivacy', 'phoneStatus', 'phoneCounts', 'phoneError', 'phoneRequests', 'phonePhones', 'phoneTest']) els[id] = el();
  const timers = [];
  const calls = [];
  const env = { hash: '#comfort', online: true, reply: { enabled: false, privacy: 'full', phones: [], pairingRequests: [] } };
  const card = PhoneUI.mount({
    document: { getElementById: id => els[id], querySelectorAll: () => [] },
    api: async (url, body) => {
      calls.push([url, body]);
      if (env.reply instanceof Error) throw env.reply;
      return env.reply;
    },
    online: () => env.online,
    location: { get hash() { return env.hash; } },
    setTimer: (fn, ms) => { timers.push([fn, ms]); return timers.length; },
    clearTimer: () => {},
  });
  return { els, timers, calls, env, card };
}

test('the card is on the tools page with its script', () => {
  assert.match(html, /<section class="panel" id="phone"/);
  assert.match(html, /<a href="#phone"><span>Phone notifications<\/span>/);
  assert.ok(html.indexOf('<script src="/phone-ui.js"></script>') < html.indexOf('FramePhoneUI.mount('));
  const Connection = require('../ui/connection-ui.js');
  assert.equal(Connection.SECTION_PAGE.phone, 'tools');
  assert.equal(Connection.TOOL_TITLES.phone, 'Phone notifications');
});

test('everything a phone names is escaped', () => {
  const evil = '<img src=x onerror=alert(1)>"\'';
  const s = { enabled: true, pairingRequests: [{ id: 'a"b', name: evil, key: evil }],
    phones: [{ id: 'c"d', name: evil, reachable: true }] };
  for (const out of [PhoneUI.requestsHtml(s), PhoneUI.phonesHtml(s)]) {
    assert.ok(!out.includes('<img'), out);
    assert.ok(out.includes('&lt;img src=x onerror=alert(1)&gt;&quot;&#39;'));
    assert.ok(out.includes('data-device="a&quot;b"') || out.includes('data-device="c&quot;d"'));
  }
  assert.match(PhoneUI.requestsHtml(s), /Key: /);
});

test('offline or unreachable phones get no unpair; off shows nothing about phones', () => {
  const s = { enabled: true, phones: [{ id: 'p', name: 'Pixel', reachable: false }], pairingRequests: [] };
  assert.match(PhoneUI.phonesHtml(s), /data-phone-action="unpair" data-device="p" disabled/);
  assert.equal(PhoneUI.phonesHtml({ ...s, enabled: false }), '');
  assert.equal(PhoneUI.requestsHtml({ enabled: false, pairingRequests: [{ id: 'x', name: 'x', key: 'k' }] }), '');
  assert.match(PhoneUI.statusText({ enabled: false }), /^Off\./);
  assert.match(PhoneUI.statusText({ enabled: true, worker: true, daemon: true, name: 'Steam Frame', shown: 2, skipped: 1 }),
    /pair with “Steam Frame”/);
});

test('polls every 3 s only while the card is open and the Frame is online', async () => {
  const { timers, calls, env, card } = fakePage();
  await card.refresh();
  assert.deepEqual([calls.length, timers.length], [0, 0], 'closed: no requests, no timer');
  env.hash = '#phone';
  env.online = false;
  await card.refresh();
  assert.deepEqual([calls.length, timers.length], [0, 1], 'offline: waits without asking');
  env.online = true;
  await timers.at(-1)[0]();
  assert.deepEqual(calls, [['/api/phone', { action: 'status' }]]);
  assert.equal(timers.at(-1)[1], PhoneUI.POLL_MS);
  assert.equal(PhoneUI.POLL_MS, 3000);
  env.hash = '#tools';
  await timers.at(-1)[0]();
  assert.equal(calls.length, 1, 'closed again: stops');
  assert.equal(timers.length, 2);
});

test('distinguishes lost Frame, restarting helper and sleeping phone, then recovers', async () => {
  const { els, env, card } = fakePage();
  env.hash = '#phone';
  const connected = { enabled: true, worker: true, daemon: true, name: 'Frame',
    phones: [{ id: 'p', name: 'Pixel', reachable: true }] };
  env.reply = connected;
  await card.refresh();
  assert.match(els.phonePhones.innerHTML, /Connected/);
  assert.doesNotMatch(els.phoneStatus.textContent, /pair with/);
  assert.match(els.phoneStatus.textContent, /notification access/i);
  env.online = false;
  await card.refresh();
  assert.match(els.phoneStatus.textContent, /Waiting for the Frame/);
  assert.equal(els.phonePhones.innerHTML, '');
  assert.ok(els.phoneToggle.disabled && els.phoneTest.disabled && els.phonePrivacy.disabled);
  env.online = true;
  env.reply = new Error('Permission denied');
  await card.refresh();
  assert.equal(els.phoneError.textContent, 'Permission denied');
  assert.equal(els.phonePhones.innerHTML, '');
  env.reply = { enabled: true, worker: true, daemon: false, phones: [] };
  await card.refresh();
  assert.match(els.phoneStatus.textContent, /Waiting for KDE Connect/);
  assert.equal(els.phonePhones.innerHTML, '');
  assert.equal(els.phoneToggle.disabled, false);
  env.reply = { ...connected, restarts: 1, shown: 2, skipped: 1, phones: [{ ...connected.phones[0], reachable: false }] };
  await card.refresh();
  assert.match(els.phoneStatus.textContent, /Wi-Fi/);
  assert.match(els.phoneStatus.textContent, /battery/i);
  assert.match(els.phoneCounts.textContent, /Shown 2, skipped 1.*restart.*1/i);
  assert.match(els.phonePhones.innerHTML, /Not connected/);
  env.reply = connected;
  await card.refresh();
  assert.equal(els.phoneError.hidden, true);
  assert.match(els.phonePhones.innerHTML, /Connected/);
  assert.doesNotMatch(els.phoneCounts.textContent, /restart/i);
  assert.equal(els.phoneTest.disabled, false);
  assert.equal(els.phonePrivacy.disabled, false);
});

test('a poll cannot reset a privacy choice or hide an action error', async () => {
  const { els, env, card, timers } = fakePage();
  env.hash = '#phone';
  await card.refresh();
  els.phonePrivacy.value = 'app';
  els.phonePrivacy.handlers.change();
  await timers.at(-1)[0]();
  assert.equal(els.phonePrivacy.value, 'app');
  env.reply = new Error('Pairing failed');
  await els.phoneToggle.handlers.click();
  assert.equal(els.phoneError.hidden, false);
  assert.equal(els.phoneError.textContent, 'Pairing failed');
  assert.equal(els.phoneTest.disabled, true);
});

test('a late poll cannot overwrite a successful change', async () => {
  const { els, env, card } = fakePage();
  env.hash = '#phone';
  await card.refresh();
  let resolve;
  env.reply = new Promise(done => { resolve = done; });
  const pending = card.refresh();
  env.reply = { enabled: true, worker: true, privacy: 'app' };
  await els.phoneToggle.handlers.click();
  resolve({ enabled: false, privacy: 'full' });
  await pending;
  assert.equal(els.phoneToggle.textContent, 'Turn off');
});

test('buttons send the action and the phone', async () => {
  const { els, calls, env, card } = fakePage();
  env.hash = '#phone';
  await card.refresh();
  els.phonePrivacy.value = 'app';
  await els.phoneToggle.handlers.click();
  assert.deepEqual(calls.at(-1), ['/api/phone', { action: 'enable', privacy: 'app' }]);
  env.reply = { enabled: true, privacy: 'app', phones: [], pairingRequests: [{ id: 'pixel_1', name: 'Pixel', key: '822d5c02' }] };
  await card.refresh();
  assert.equal(els.phoneToggle.textContent, 'Turn off');
  const button = { dataset: { phoneAction: 'accept', device: 'pixel_1', key: '822d5c02' } };
  await els.phoneRequests.handlers.click({ target: { closest: () => button } });
  assert.deepEqual(calls.at(-1), ['/api/phone', { action: 'accept', device: 'pixel_1', key: '822d5c02' }]);
  await els.phoneToggle.handlers.click();
  assert.deepEqual(calls.at(-1), ['/api/phone', { action: 'disable' }]);
});
