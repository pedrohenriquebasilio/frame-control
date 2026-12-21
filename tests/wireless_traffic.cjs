// Execute the shared production script without a browser, adapter or headset.
const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync(require.resolve('../ui/wireless-traffic.js'), 'utf8');

class Element {
  constructor(text='', value='') {
    this.textContent = text;
    this.value = value;
    this.children = [];
  }
  append(child) { this.children.push(child); }
  replaceChildren(...nodes) { this.children = nodes; this.textContent = ''; }
  get valueAsNumber() { return Number(this.value); }
  get text() { return [this.textContent, ...this.children.map(c => c.text)].join(' '); }
}

function doctor() {
  const root = new Element(), elements = {}, requests = [], answers = [];
  const get = id => elements[id] ||= new Element();
  root.querySelector = selector => get(selector.slice(4));
  get('form').reset = () => { for (let i=0; i<7; i++) get('f'+i).value = ''; };
  vm.runInNewContext(source, {
    document:{getElementById:()=>root, createElement:()=>new Element()},
    URLSearchParams, location:{search:'?key=fixture'}, Option:Element,
    fetch:async (path,opts) => {
      requests.push([path,opts.headers['X-Frame-UI'],opts.body]);
      const answer = answers.shift();
      if (!answer) throw Error('private error');
      return {ok:true, json:async()=>answer};
    }
  });
  return {get, answers, requests, submit:()=>get('form').onsubmit({preventDefault(){}})};
}
const sample = (tx,other) => ({seconds:3, observedAt:'2026-01-01T17:00:00Z', interfaces:[
  {id:'a', name:'<img src=unsafe>', wifi:true, tx, rx:0, idle:tx?0:3},
  {id:'b', name:'USB', wifi:true, tx:other, rx:0, idle:other?0:3}
]});

test('explicit reads only, labels by identity, partial drop, failed read and retry',async()=>{
  const {get,answers,requests} = doctor();
  assert.equal(requests.length,0);
  const read = phase => {get('phase').value = phase; return get('read').onclick();};
  answers.push(sample(3e6,0),sample(0,6e6),sample(0,undefined),null,sample(2,3));
  const pending = read('Pairing');
  assert.equal(get('read').disabled,true);
  await pending;
  assert.deepEqual(requests[0],['/api/host/wireless-traffic','fixture',undefined]);
  assert.match(get('history').text,/<img src=unsafe>/);
  get('wifi').value = get('dongle').value = 'a';
  get('wifi').onchange();
  assert.match(get('history').text,/different interfaces/);
  get('dongle').value = 'b';
  get('dongle').onchange();
  assert.match(get('history').text,/Wi-Fi.*↑ 8.00/);
  await read('Launch');
  assert.match(get('history').text,/Launch.*Dongle.*↑ 16.0/);
  await read('Dropout');
  assert.match(get('history').text,/Dropout.*Unavailable \(partial\)/);
  const prior = get('history').text;
  await read('Recovery');
  assert.match(get('status').text,/Retry/);
  assert.equal(get('history').text,prior);
  await read('Recovery');
  assert.match(get('history').text,/Recovery.*Mixed/);
  assert.match(get('status').text,/Steam route unverified/);
  get('clear').onclick();
  assert.equal(get('history').text,'');
});

test('missing byte counters preserve measured drops and errors, including zero',async()=>{
  const {get,answers} = doctor();
  answers.push({...sample(), interfaces:[
    {id:'a', name:'Radio', wifi:true, drops:3, errors:6},
    {id:'b', name:'USB', wifi:true, errors:0},
    {id:'c', name:'Offline', wifi:true}
  ]});
  get('phase').value = 'Dropout';
  await get('read').onclick();
  const partial = /↑ — ↓ — Mbps · idle —\/3 · drops 3 · errors 6/;
  assert.match(get('history').text,partial);
  assert.match(get('history').text,/drops — · errors 0/);
  assert.match(get('history').text,/Offline Unavailable/);
  get('wifi').value = 'a';
  get('wifi').onchange();
  assert.match(get('history').text,partial);
  assert.match(get('history').text,/Dropout.*Unavailable/);
});

test('same scene, restore guard, actual vs set Mbps, missing and tied stages, no uploads',async()=>{
  const {get,requests,answers,submit} = doctor();
  answers.push(sample(3,0),sample(3,0),sample(3,0));
  get('mode').value='Manual'; get('limit').value='120';
  get('codec').value='HEVC'; get('bottleneck').value='Unknown';
  await submit();
  for (const [i,value] of [2048,2000,95,2,3,14,4].entries()) get('f'+i).value=String(value);
  await submit();
  assert.match(get('quality').text,/2048 × 2000.*HEVC.*Network.*Steam limit Unknown/);
  assert.equal(get('same').required,true);
  await submit();
  assert.equal(requests.length,1,'reject unchanged baseline');
  get('mode').value='Auto';
  await submit();
  for (const [i,value] of [2048,2000,70,0,4,4,3].entries()) get('f'+i).value=String(value);
  await submit();
  assert.match(get('quality').text,/Video Mbps 95 70 -25.*Stalls 2 0 -2.*Longest stage Network Unknown/);
  await submit();
  assert.match(get('restore').text,/Restore 120 Mbps/);
  assert.equal(requests.length,2);
  get('mode').value='Manual'; get('limit').value='120';
  await submit(); await submit();
  assert.match(get('quality').text,/Original Baseline Restored.*Stalls 2 0 Unknown/);
  assert.equal(get('form').hidden,true);
  assert.deepEqual(requests,Array(3).fill(['/api/host/wireless-traffic','fixture',undefined]));
  get('clear').onclick();
  assert.equal(get('quality').text,'');
  assert.equal(get('form').hidden,false);
});
