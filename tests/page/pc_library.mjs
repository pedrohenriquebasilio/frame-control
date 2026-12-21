import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import vm from 'node:vm';

const source = file => readFileSync(new URL('../../ui/' + file, import.meta.url), 'utf8');
const elements = new Map();
const $ = id => {
  if (!elements.has(id)) elements.set(id, {value: '', set textContent(v) { this.innerHTML = v; }, get textContent() { return this.innerHTML; }});
  return elements.get(id);
};
const requests = [];
const api = (...args) => new Promise((resolve, reject) => requests.push({args, resolve, reject}));
const esc = source('index.html').match(/^function esc\(s\).*$/m)[0];
vm.runInNewContext(esc + '\n' + source('pc-library.js'), {$, api});
const panel = $('pcLibrary'), drives = $('pcDrives'), selected = $('pcSelected');
assert.equal(requests.length, 0);
panel.open = true;
const first = panel.ontoggle();
selected.value = 'other-pc';
const data = {computer:'GAME-PC', discovery:'ok', libraries:[
  {path:'/library A', state:'missing', games:[]},
  {path:'/<b>', state:'ok', games:['<img>']},
]};
requests[0].resolve(data);
await first;
selected.oninput();
assert.match($('pcMatch').textContent, /Names differ/);
assert.match(drives.innerHTML, /mount the drive/);
assert.match(drives.innerHTML, /&lt;img&gt;/);
assert.doesNotMatch(drives.innerHTML, /<img>|\/<b>/);
selected.value = 'game-pc.LOCAL.';
selected.oninput();
assert.match($('pcMatch').textContent, /Names match/);
const retry = $('pcRefresh').onclick();
assert.doesNotMatch(drives.innerHTML, /mount the drive/);
requests[1].reject(new Error('unavailable'));
await retry;
assert.match(drives.textContent, /unavailable/);
assert.equal($('pcRefresh').disabled, false);
const stale = $('pcRefresh').onclick();
panel.open = false;
await panel.ontoggle();
assert.equal(selected.value, '');
panel.open = true;
const fresh = panel.ontoggle();
requests[3].resolve({computer:'new', discovery:'not-found', libraries:[]});
await fresh;
requests[2].resolve(data);
await stale;
assert.equal($('pcName').textContent, 'new');
assert.match(drives.textContent, /find a Steam installation/);
for (const {args} of requests) assert.deepEqual(args, ['/api/host/steam-libraries']);
