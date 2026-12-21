const { test } = require('node:test');
const assert = require('node:assert/strict');
const voice = require('../ui/voice-input.js');
const dictation = require('../ui/dictation.js');
const tick = () => new Promise(resolve => setImmediate(resolve));

function setup({ model = 'ready', permission = true, transcribe = async () => 'A sample sentence.' } = {}) {
  const elements = {}, calls = [], events = {};
  const $ = id => elements[id] ||= { value: '', maxLength: 1000, setAttribute() {}, setPointerCapture() {} };
  const window = {
    addEventListener(name, fn) { events[name] = fn; },
    MutationObserver: class { constructor(fn) { events.hidden = fn; } observe() {} },
  };
  const results = [];
  let stops = 0, starts = 0;
  const controller = dictation.mount({
    $, window, document: window, voice, transcribe,
    api: async (path, body) => {
      calls.push([path, body]);
      if (path === '/api/voice') {
        if (body) model = 'ready';
        return { status: model };
      }
      return results.length ? results.shift() : { status: 'ready', token: 'once', target: 'Notes · Draft' };
    },
    micAccess: async () => permission,
    startRecording: async () => {
      starts++;
      return { async stop() { stops++; return new Float32Array(16000); } };
    },
  });
  const panel = $('dictation'), talk = $('dictTalk');
  async function open() { panel.open = true; panel.ontoggle(); await tick(); }
  async function press() { talk.onpointerdown({ button: 0, isPrimary: true, pointerId: 4 }); await tick(); }
  async function release() { talk.onpointerup({ pointerId: 4 }); await tick(); }
  return { $, open, press, release, calls, controller, results, events, talk, counts: () => [starts, stops] };
}

test('explicit download, hold, edit and one insert only, with no live keys', async () => {
  const t = setup({ model: 'missing' }), { $ } = t;
  assert.deepEqual(t.calls, []);
  await t.open();
  assert.deepEqual(t.calls, [['/api/voice', undefined]]);
  assert.equal(t.talk.hidden, true);
  await $('dictDownload').onclick();
  assert.deepEqual(t.calls[1], ['/api/voice', { action: 'download' }]);
  assert.deepEqual(t.counts(), [0, 0]);
  await t.press();
  assert.deepEqual(t.counts(), [1, 0]);
  await t.release();
  assert.deepEqual(t.counts(), [1, 1]);
  assert.equal($('dictDraft').value, 'A sample sentence.');
  assert.equal($('dictTarget').textContent, 'Notes · Draft');
  assert.deepEqual(t.calls.slice(2), [['/api/voice', undefined], ['/api/dictation', { action: 'check' }]]);
  $('dictDraft').value = 'first\nsecond';
  $('dictDraft').oninput();
  assert.equal($('dictInsert').disabled, true);
  $('dictDraft').value = 'Corrected.';
  $('dictDraft').oninput();
  t.results.push({ status: 'inserted' });
  await Promise.all([$('dictInsert').onclick(), $('dictInsert').onclick()]);
  assert.deepEqual(t.calls.slice(4), [['/api/dictation', { action: 'insert', token: 'once', text: 'Corrected.' }]]);
  assert.equal($('dictDraft').value, '');
  assert.equal(t.talk.hidden, false);
});

test('no target, changed target and lost reply keep the draft and require another check', async () => {
  const t = setup(), { $ } = t;
  t.results.push({ status: 'unavailable' });
  await t.open(); await t.press(); await t.release();
  for (const status of ['changed', 'unknown']) {
    assert.equal($('dictInsert').disabled, true);
    await $('dictCheck').onclick();
    assert.equal($('dictInsert').disabled, false);
    t.results.push({ status });
    await $('dictInsert').onclick();
    assert.equal($('dictDraft').value, 'A sample sentence.');
    assert.equal($('dictInsert').disabled, true);
  }
  $('dictDiscard').onclick();
  assert.equal($('dictDraft').value, '');
  assert.equal($('dictReview').hidden, true);
});

test('blur, closing, switching headsets and late transcripts cannot insert or keep listening', async () => {
  let resolve;
  const t = setup({ transcribe: () => new Promise(r => { resolve = r; }) });
  await t.open();
  await t.press(); t.events.blur();
  await t.press(); t.$('pad').hidden = true; t.events.hidden();
  assert.deepEqual(t.counts(), [2, 2]);
  t.$('pad').hidden = false;
  await t.open(); await t.press(); await t.release();
  t.controller.reset();
  resolve('Too late.'); await tick();
  assert.equal(t.$('dictDraft').value, '');
  assert.ok(t.calls.every(([path]) => path === '/api/voice'));
});

test('denial and release while permission is pending leave the microphone off', async () => {
  const denied = setup({ permission: false });
  await denied.open(); await denied.press();
  assert.match(denied.$('dictStatus').textContent, /privacy settings/);
  assert.deepEqual(denied.counts(), [0, 0]);
  let resolve;
  const t = setup({ permission: new Promise(r => { resolve = r; }) });
  await t.open();
  t.talk.onkeydown({ key: ' ', preventDefault() {} });
  await tick();
  t.talk.onkeyup({ key: ' ' });
  resolve(true); await tick();
  assert.deepEqual(t.counts(), [0, 0]);
});

test('Escape cancels an active hold and releases its microphone', async () => {
  const t = setup();
  await t.open(); await t.press();
  t.$('dictation').onkeydown({ key: 'Escape', preventDefault() {} });
  await t.release();
  assert.deepEqual(t.counts(), [1, 1]);
  assert.ok(t.calls.every(([path]) => path === '/api/voice'));
  await t.press(); await t.release();
  assert.equal(t.$('dictDraft').value, 'A sample sentence.');
});

test('recording setup releases the microphone even when AudioContext construction fails', async () => {
  let stopped = false;
  const stream = { getTracks: () => [{ stop() { stopped = true; } }] };
  class Unavailable { constructor() { throw Error('unavailable'); } }
  await assert.rejects(voice.record(async () => stream, Unavailable), /unavailable/);
  assert.equal(stopped, true);
});
