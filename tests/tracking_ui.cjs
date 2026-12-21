const test = require('node:test');
const assert = require('node:assert/strict');
require('../ui/tracking-ui.js');

function mount(api) {
  const nodes = {};
  const $ = id => nodes[id] ||= {
    innerHTML: '', hidden: true,
    set textContent(text) { this.innerHTML = text; }
  };
  return { $, ...FrameTrackingUI.attach({$, api, esc: String}) };
}

function snapshot() {
  return {appVersion:'1.2', vr:{version:'2.3', devices:[{slot:1, kind:'controller', state:'tracked'}],
    pairs:[], room:101}, xr:{version:'2.3', eye:true, hand:true, timing:true}};
}

test('missing trackers take priority over room warnings and mixed calibration is unknown', async () => {
  const data = snapshot();
  const {$} = mount(async () => data);
  const check = () => $('trackingCheck').onclick();
  const report = () => $('trackingReport').innerHTML;
  await check();
  assert.match(report(), /Frame Control 1.2 · SteamVR 2.3/);
  assert.match(report(), /None visible/);
  assert.match(report(), /power, pairing/);
  assert.match(report(), /Left and right eyelid state.*unavailable/);
  assert.doesNotMatch(report(), /repeating room setup/);
  data.vr.devices.push({slot:2, kind:'tracker', state:'tracked'});
  await check();
  assert.match(report(), /incomplete/);
  data.vr.pairs = [{controller:1, tracker:2, mm:12}];
  await check();
  assert.match(report(), /12 mm/);
  assert.match(report(), /base station may have moved/);
  assert.match(report(), /Mixed-device calibration is unavailable/);
  data.vr.devices.push({slot:3, kind:'tracker', state:'tracked'});
  await check();
  assert.match(report(), /incomplete/);
  data.vr.devices.pop();
  data.vr.room = null;
  data.xr = {hand:false, eye:null};
  await check();
  assert.match(report(), /room status in SteamVR/);
  assert.match(report(), /Hand tracking · unsupported/);
  assert.match(report(), /gaze · API unavailable/);
  assert.ok($('handTest').hidden);
});

test('manual, single run, cleared on failure and reset, late reply ignored', async () => {
  const calls = [];
  let response;
  const {$, reset} = mount(async (path, body) => {
    calls.push([path, body]);
    return body.action === 'check' ? snapshot() : response();
  });
  assert.deepEqual(calls, []);
  await $('trackingCheck').onclick();
  assert.deepEqual(calls, [['/api/tracking', {action:'check'}]]);
  assert.equal($('handTest').hidden, false);
  const run = () => $('handStart').onclick();
  const report = () => $('handReport').innerHTML;
  response = () => ({xr:{intervalMs:40,hands:[{firstMs:0, drops:1, lastGapMs:750, meanStepMm:2}, {firstMs:null}]}});
  await run();
  assert.deepEqual(calls[1], ['/api/tracking', {action:'hands', consent:true}]);
  assert.match(report(), /already present.*Drops · 1.*750 ms.*2 mm.*Never detected/);
  response = () => { throw Error('offline'); };
  await run();
  assert.equal(report(), 'Check failed. offline');
  assert.equal($('handStart').disabled, false);
  response = () => ({xr:{problem:'No focus'}});
  await run();
  assert.match(report(), /No focus/);
  let finish;
  response = () => new Promise(resolve => { finish = resolve; });
  const pending = run();
  assert.equal($('handStart').disabled, true);
  reset();
  finish({xr:{problem:'Old headset'}});
  await pending;
  assert.equal(report(), '');
  assert.ok($('handTest').hidden);
  await $('trackingCheck').onclick();
  $('trackingReset').onclick();
  assert.equal($('trackingReport').innerHTML, '');
});
