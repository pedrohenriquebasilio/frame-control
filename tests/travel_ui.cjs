// Travel mode card: the real page module with a minimal DOM; no network or headset.
const test = require('node:test');
const assert = require('node:assert/strict');
const T = require('../ui/travel-ui.js');

test('status text and the one button follow the headset state', () => {
  assert.deepEqual([T.describe(null).busy, T.describe(null).text], [true, 'Checking travel mode…']);
  const off = T.describe({on:false, live:false});
  assert.equal(off.text, 'Off. Normal room tracking.');
  assert.deepEqual([off.button, off.next, off.on], ['Turn travel mode on', 'on', false]);
  const on = T.describe({on:true, live:true, worker:true});
  assert.match(on.text, /^On\. Tracking is set for a moving plane, train or car/);
  assert.deepEqual([on.button, on.next, on.on], ['Turn travel mode off', 'off', true]);
  assert.match(T.describe({on:true, live:false}).text, /switched it off after the headset slept; putting it back/);
  const headset = T.describe({on:false, live:true});
  assert.deepEqual([headset.next, headset.on], ['off', true]);
  assert.match(T.describe({on:false, live:false, note:'The headset restarted, so travel mode is off.'}).text, /restarted/);
  assert.match(T.describe({on:true, live:true, error:'Travel mode is not being kept on.'}).text, /not being kept on/);
  const failed = T.describe({error:'Frame offline'});
  assert.deepEqual([failed.text, failed.next], ['Could not check travel mode: Frame offline', 'status']);
});

function page(replies) {
  const els = {}, calls = [], listeners = {};
  const el = id => els[id] ||= {id, textContent:'', disabled:false, attrs:{}, setAttribute(k, v){this.attrs[k]=v;},
    addEventListener(name, cb){this['on'+name]=cb;}};
  const win = {connDevice:'frame', location:{hash:'#travel'}, setTimeout(){return 1;}, clearTimeout(){},
    addEventListener(n, cb){listeners[n]=cb;}};
  const api = async (path, body) => { calls.push([path, body]); const r = replies.shift(); if (r instanceof Error) throw r; return r; };
  const act = async (label, fn) => { try { return await fn(); } catch { return undefined; } };
  const ui = T.attach({$: el, api, act, win, doc:{hidden:false, addEventListener(){}}});
  return {ui, el, calls, win, listeners};
}
const settle = () => new Promise(r => setImmediate(r));

test('opening the card checks status; one click turns it on, the next turns it off', async () => {
  const p = page([{on:false, live:false}, {on:true, live:true, worker:true}, {on:false, live:false}]);
  await settle();
  assert.deepEqual(p.calls, [['/api/travel', {action:'status'}]]);
  assert.equal(p.el('travelToggle').textContent, 'Turn travel mode on');
  assert.equal(p.el('travelToggle').disabled, false);
  await p.el('travelToggle').onclick();
  assert.deepEqual(p.calls[1], ['/api/travel', {action:'on'}]);
  assert.match(p.el('travelStatus').textContent, /^On\./);
  assert.equal(p.el('travelToggle').attrs['aria-pressed'], 'true');
  await p.el('travelToggle').onclick();
  assert.deepEqual(p.calls[2], ['/api/travel', {action:'off'}]);
  assert.equal(p.el('travelStatus').textContent, 'Off. Normal room tracking.');
});

test('a failed change re-checks instead of showing a guess; a reply for another headset is dropped', async () => {
  const p = page([{on:false, live:false}, new Error('SteamVR refused'), {on:false, live:false}]);
  await settle();
  await p.el('travelToggle').onclick();
  await settle();
  assert.deepEqual(p.calls.map(c => c[1].action), ['status', 'on', 'status']);
  assert.equal(p.el('travelStatus').textContent, 'Off. Normal room tracking.');
  let reply;
  const q = page([new Promise(r => { reply = r; })]);
  q.win.connDevice = 'other';  // the user switched headsets while the check was in flight
  reply({on:true, live:true});
  await settle();
  assert.equal(q.el('travelStatus').textContent, '');
});
