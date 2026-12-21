// Exercise the production viewer and its WebSocket messages in each host mode.
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import vm from 'node:vm';

const page = readFileSync(new URL('../../ui/mac-view.html', import.meta.url), 'utf8');
const script = page.match(/<script>([\s\S]*?)<\/script>/)[1];

async function open(host) {
  const messages = [], blocks = [], elements = {}, events = {};
  let ws;
  const document = {
    addEventListener(name, fn) { events[name] = fn; },
    getElementById(id) {
      return elements[id] ??= {
        hidden: true, width: 16, height: 9, getContext: () => ({}),
        getBoundingClientRect: () => ({left: 0, top: 0, width: 160, height: 90}),
        addEventListener(name, fn) { this['on' + name] = fn; if (name !== 'focus' && name !== 'blur') this[name] = fn; },
        focus() { document.activeElement = this; this.onfocus?.(); },
        blur() { document.activeElement = null; this.onblur?.(); },
        setAttribute(name, value) { this[name] = value; },
      };
    },
    createElement: () => ({getContext: () => null}),
  };
  class Socket {
    constructor() { ws = this; this.readyState = 1; }
    send(data) { messages.push(JSON.parse(data)); }
  }
  class AudioContext {
    currentTime = 1;
    state = 'running';
    async resume() {}
    async close() { this.state = 'closed'; }
    createBuffer(n, count, rate) {
      assert.deepEqual([n, count, rate], [2, 480, 48000]);
      const channels = [new Float32Array(count), new Float32Array(count)];
      return {channels, getChannelData: i => channels[i]};
    }
    createBufferSource() {
      return {connect() {}, start(when) { blocks.push({when, channels: this.buffer.channels}); }};
    }
  }
  const ctx = vm.createContext({
    URLSearchParams, location: {search: '?codec=jpeg&src=display:' + host + '&host=' + host},
    document, window: {}, WebSocket: Socket, AudioContext, performance: {now: () => 10},
    addEventListener(name, fn) { events[name] = fn; },
    requestAnimationFrame() {}, setTimeout() {}, setInterval() {}, clearTimeout() {}, clearInterval() {},
  });
  vm.runInContext(script, ctx);
  await Promise.resolve();
  const control = m => ws.onmessage({data: JSON.stringify(m)});
  const info = {t: 'info', input: true, generation: 1, devices: ['keyboard', 'mouse'], lpcm: true};
  control(info);
  const key = (extra = {}) => events.keydown({target: elements.c, code: 'KeyA', key: 'private fixture',
    isTrusted: true, preventDefault() {}, ...extra});
  return {ws, messages, events, elements, blocks, key, control, info};
}

for (const host of ['mac', 'windows']) {
  const {elements, key, messages} = await open(host);
  assert.equal(elements.castTools.hidden, true);
  assert.equal(elements.switchWindow.hidden, false);
  key({key: 'a', shiftKey: true});
  assert.equal(messages[0].key, 'a');
  assert.deepEqual(messages[0].mods, ['shift']);
}

{
  const {elements, key, messages, control, info, events} = await open('windows');
  const {keyboardTools, keyboardCheck, probeResult, probeField, keyboardProbe} = elements;
  assert.equal(keyboardTools.hidden, true);
  control({...info, keyboardCheck: true});
  assert.equal(keyboardTools.hidden, false);
  keyboardCheck.click();
  assert.deepEqual(messages, [{t: 'release'}]);
  key({target: probeField});
  key({target: probeField, code: 'Enter'});
  key({target: probeField, code: 'KeyX', isTrusted: false});
  key({target: probeField, code: 'KeyX', ctrlKey: true});
  key({target: probeField, code: 'KeyX'});
  assert.equal(probeField.value, 'x');
  assert.equal(messages.length, 2);
  const id = messages.at(-1).id;
  assert.deepEqual(messages.at(-1), {t: 'keyboard-check', id});
  control({t: 'keyboard-check', id, enabled: false, focus: 'elsewhere'});
  assert.match(probeResult.textContent, /PC replied.*disabled.*outside/);
  probeField.blur();
  assert.match(probeResult.textContent, /lost focus/);
  probeField.focus();
  assert.match(probeResult.textContent, /Press X/);
  events.blur();
  assert.equal(keyboardProbe.hidden, true);
  assert.equal(probeField.value, '');
  keyboardCheck.click();
  control({t: 'keyboard-check', id, enabled: true, focus: 'window'});
  assert.doesNotMatch(probeResult.textContent, /PC replied/);
  keyboardCheck.click();
  key({key: 'a'});
  assert.equal(messages.at(-1).t, 'k');
}

for (const exit of ['end', 'blur']) {
  const {elements, key, messages, control, info, events} = await open('windows');
  control({...info, keyboardCheck: true});
  elements.keyboardCheck.click();
  for (const code of ['KeyX', 'KeyB']) key({target: elements.probeField, code});
  if (exit === 'end') elements.keyboardCheck.click();
  else events.blur();
  const up = code => events.keyup({target: elements.c, code, isTrusted: true, preventDefault() {}});
  for (const code of ['KeyX', 'KeyB']) {
    key({code, repeat: true});
    up(code);
  }
  assert.equal(messages.some(m => m.t === 'k'), false, 'probe repeats and releases stay local');
  key({code: 'KeyX', key: 'x'});
  up('KeyX');
  assert.deepEqual(messages.filter(m => m.t === 'k').map(m => m.e), ['down', 'up']);
}

const {ws, messages, events, elements, blocks, key, control, info} = await open('miracast');
const {castControl, castSound, c} = elements;
assert.equal(elements.switchWindow.hidden, true);
const click = {isTrusted: true};
const pointer = () => events.pointerdown({...click, target: c, clientX: 80, clientY: 45, button: 0, preventDefault() {}});
c.focus();
key();
pointer();
castControl.click({isTrusted: false});
assert.deepEqual(messages, []);
castControl.click(click);
assert.deepEqual(messages, [{t: 'control', enabled: true, generation: 1}]);
key(); // waiting for the receiver's grant
assert.equal(messages.length, 1);
control({t: 'control', enabled: true, generation: 1});
key({isComposing: true});
key({isTrusted: false});
key({target: {type: 'password'}});
key({ctrlKey: true, code: 'KeyV'});
key();
pointer();
assert.deepEqual(messages.filter(m => m.t === 'k'), [{t: 'k', e: 'down', code: 'KeyA'}]);
assert.equal(messages.filter(m => m.t === 'm').length, 1);
assert.equal(JSON.stringify(messages).includes('private'), false);
events.blur();
assert.deepEqual(messages.at(-1), {t: 'control', enabled: false});
castControl.click(click);
control({...info, t: 'uibc', generation: 2, devices: ['mouse']});
control({t: 'control', enabled: true, generation: 1});
key();
pointer();
assert.equal(messages.filter(m => ['k', 'm'].includes(m.t)).length, 2);

const lpcm = pts => {
  const data = new ArrayBuffer(1929), v = new DataView(data);
  v.setUint8(0, 2);
  v.setBigUint64(1, BigInt(pts));
  v.setInt16(9, -32768);
  v.setInt16(11, 16384);
  ws.onmessage({data});
};
lpcm(0);
assert.equal(blocks.length, 0);
await castSound.click(click);
lpcm(2 ** 33 - 900);
lpcm(0);
lpcm(1800); // leave 10 ms of silence for one missing block
assert.deepEqual(blocks.map(b => Math.round(b.when * 1000)), [1040, 1050, 1070]);
assert.deepEqual(blocks[0].channels.map(ch => ch[0]), [-1, .5]);
await castSound.click(click);
lpcm(2700);
assert.equal(blocks.length, 3);
control({t: 'lpcm', enabled: false});
assert.equal(castSound.hidden, true);
ws.onclose();
assert.equal(elements.castTools.hidden, true);
