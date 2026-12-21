const test = require('node:test');
const assert = require('node:assert/strict');
const { EventEmitter } = require('node:events');
const fs = require('node:fs');
const path = require('node:path');
const { createObsSource, buildSshRouteArgs, validateReceiver } = require('../obs-source');

function fixture(prepare) {
  const states = [], children = [];
  const source = createObsSource({
    prepare: prepare || (async () => ({ executable: 'python', args: ['helper.py'], env: {} })),
    spawn(executable, args, options) {
      const child = new EventEmitter();
      child.stderr = new EventEmitter(); child.stdin = new EventEmitter(); child.stdout = new EventEmitter();
      child.commands = [];
      child.stdin.write = value => child.commands.push(value);
      child.stdin.end = () => { child.stdin.writableEnded = true; };
      children.push({ child, executable, args, options }); return child;
    },
    onState: s => states.push(s),
  });
  return { source, states, children };
}

test('Stop during Python discovery cancels the pending start', async () => {
  let resolve;
  const f = fixture(() => new Promise(r => { resolve = r; }));
  const pending = f.source.start('frame', 15100);
  assert.equal(f.source.status().state, 'starting');
  f.source.stop();
  resolve({ executable: 'python', args: ['helper.py'], env: {} });
  await pending;
  assert.equal(f.children.length, 0);
  assert.equal(f.source.status().state, 'idle');
});

test('late stderr cannot undo Stop; closing allows a fresh start on another port', async () => {
  const f = fixture(); await f.source.start('frame', 15100);
  const { child, args } = f.children[0];
  assert.deepEqual(args.slice(-7), ['--frame', 'frame', '--port', '15100', '--receiver', '127.0.0.1', '--control-stdin']);
  child.stderr.emit('data', Buffer.from('Frame Control OBS stream is '));
  child.stderr.emit('data', Buffer.from('ready\n'));
  assert.equal(f.source.status().state, 'running');
  f.source.stop();
  child.stderr.emit('data', Buffer.from('last ffmpeg warning\n'));
  assert.equal(f.source.status().state, 'stopping');
  child.emit('close', 0, null);
  assert.equal(f.source.status().state, 'idle');
  await f.source.start('other-frame', 15101);
  assert.equal(f.source.status().port, 15101);
  // An old child cannot overwrite the replacement's state.
  child.emit('close', 255, null);
  assert.equal(f.source.status().state, 'starting');
});

test('concurrent starts spawn once and preparation failures are retryable', async () => {
  let attempts = 0;
  const f = fixture(async () => {
    if (++attempts === 1) throw new Error('Python missing');
    return { executable: 'python', args: [], env: {} };
  });
  assert.equal((await f.source.start('frame')).state, 'failed');
  assert.match(f.source.status().error, /Python missing/);
  await Promise.all([f.source.start('frame'), f.source.start('frame')]);
  assert.equal(f.children.length, 1);
});

test('invalid ports and aliases cannot spawn; errors and closed pipes remain visible', async () => {
  const f = fixture();
  for (const port of [0, 1023, 65536, 15099.5, '15100']) {
    await assert.rejects(f.source.start('frame', port), /port/i);
  }
  await assert.rejects(f.source.start('-bad'), /headset/i);
  await assert.rejects(f.source.start(['frame']), /headset/i);
  await assert.rejects(f.source.start({ toString() { return 'frame'; } }), /headset/i);
  assert.equal(f.children.length, 0);
  await f.source.start('frame');
  const { child } = f.children[0];
  child.stdin.emit('error', Object.assign(new Error('closed pipe'), { code: 'EPIPE' }));
  child.stderr.emit('data', Buffer.from('network lost\n'));
  child.emit('close', 255, null);
  assert.equal(f.source.status().state, 'failed');
  assert.match(f.source.status().error, /network lost/);
});

test('an unverified host hides the controls and cannot spawn a relay', async () => {
  let spawned = false;
  const source = createObsSource({ supported: false, prepare: async () => ({}), spawn: () => { spawned = true; } });
  assert.equal(source.status().supported, false);
  await source.start('frame');
  assert.equal(spawned, false);
});

test('only the current preview can pull frames and a stalled viewer recovers at a keyframe', async () => {
  const { source, children } = fixture();
  await source.start('frame');
  const { child } = children[0];
  assert.equal(source.openPreview(), null);
  child.stderr.emit('data', Buffer.from('Frame Control OBS stream is ready'));
  const first = source.openPreview();
  const pending = source.nextFrame(first);
  const id = source.openPreview();
  assert.equal(await pending, null);
  source.closePreview(first);
  assert.equal(await source.nextFrame(first), null);
  assert.deepEqual(child.commands, ['1', '0', '1']);

  function send(counter, type) {
    const data = Buffer.from([0, 0, 1, 0xe0, 0, 12, 0x80, 0, 0, 0, 0, 1, 9, 0, 0, 1, type, counter]);
    const packet = Buffer.alloc(188);
    packet.set([0x47, 0x41, 0, 0x30 | counter, 183 - data.length]);
    data.copy(packet, 188 - data.length);
    child.stdout.emit('data', packet);
  }
  send(0, 0x65);
  for (let i = 1; i < 6; ++i) send(i, 0x41);
  send(6, 0x65);
  assert.equal((await source.nextFrame(id)).at(-1), 6);
  const last = source.nextFrame(id);
  source.stop();
  assert.equal(await last, null);
  assert.equal(child.stdin.writableEnded, true);
  assert.deepEqual(child.commands, ['1', '0', '1', '0']);
});

test('desktop main enables OBS source on Windows and fetches active SSH route', () => {
  const mainSource = fs.readFileSync(path.join(__dirname, '..', 'main.js'), 'utf8');
  assert.match(mainSource, /createObsSource\(\{[\s\S]*supported:\s*true/);
  assert.doesNotMatch(mainSource, /supported:\s*!IS_WIN/);
  assert.match(mainSource, /getApi\(["']\/api\/connection\/route["']\)/);
});

test('verified SSH route options are forwarded to the helper with Windows-safe spawn and teardown', async () => {
  const f = fixture(async () => ({
    executable: 'C:\\Program Files\\Frame Control\\resources\\python\\python.exe',
    args: ['-I', '-u', '-B', '-X', 'utf8', 'scripts/obs-headset-source.py'],
    env: { PATH: 'C:\\Windows\\System32\\OpenSSH' },
    sshOptions: [
      '-o', 'StrictHostKeyChecking=yes',
      '-o', 'HostName=100.64.1.5',
      '-o', 'HostKeyAlias=frame-control-dev1',
      '-o', 'UserKnownHostsFile=~/.ssh/frame-control-hosts/dev1',
      '-o', 'HashKnownHosts=no',
      '-o', 'User=steamos',
      '-p', '2222',
    ],
  }));
  assert.equal(f.source.status().supported, true);
  await f.source.start('frame', 15099);
  assert.equal(f.children.length, 1);
  const { child, executable, args, options } = f.children[0];
  assert.match(executable, /python\.exe$/);
  assert.deepEqual(options.stdio, ['pipe', 'pipe', 'pipe']);
  assert.equal(options.windowsHide, true);
  assert.deepEqual(args, [
    '-I', '-u', '-B', '-X', 'utf8', 'scripts/obs-headset-source.py',
    '--ssh-option', 'StrictHostKeyChecking=yes',
    '--ssh-option', 'HostName=100.64.1.5',
    '--ssh-option', 'HostKeyAlias=frame-control-dev1',
    '--ssh-option', 'UserKnownHostsFile=~/.ssh/frame-control-hosts/dev1',
    '--ssh-option', 'HashKnownHosts=no',
    '--ssh-option', 'User=steamos',
    '--ssh-port', '2222',
    '--preview-stdout',
    '--frame', 'frame',
    '--port', '15099',
    '--receiver', '127.0.0.1',
    '--control-stdin',
  ]);
  f.source.stop();
  assert.equal(child.stdin.writableEnded, true);
  assert.equal(f.source.status().state, 'stopping');
  child.emit('close', 0, null);
  assert.equal(f.source.status().state, 'idle');
});

test('buildSshRouteArgs accepts IPv6 with escaped zone, Windows known_hosts paths, and -o Port', () => {
  assert.deepEqual(
    buildSshRouteArgs([
      '-o', 'HostName=fe80::1%%12',
      '-o', 'UserKnownHostsFile=C:\\Users\\alex\\.ssh\\frame-control-hosts\\dev1',
      '-o', 'HostKeyAlias=frame-control-dev1',
      '-o', 'Port=2200',
    ]),
    [
      '--ssh-option', 'HostName=fe80::1%%12',
      '--ssh-option', 'UserKnownHostsFile=C:\\Users\\alex\\.ssh\\frame-control-hosts\\dev1',
      '--ssh-option', 'HostKeyAlias=frame-control-dev1',
      '--ssh-port', '2200',
    ],
  );
  assert.deepEqual(buildSshRouteArgs([]), []);
  assert.deepEqual(buildSshRouteArgs(undefined), []);
});

test('unsafe or unknown SSH route options fail preparation and never spawn', async () => {
  const badCases = [
    ['-o', 'ProxyCommand=calc.exe'],
    ['-o', 'LocalCommand=id'],
    ['-o', 'PermitLocalCommand=yes'],
    ['-o', 'IdentityFile=~/.ssh/id_ed25519'],
    ['-o', 'ControlPath=/tmp/mux'],
    ['-o', 'StrictHostKeyChecking=no'],
    ['-o', 'StrictHostKeyChecking=off'],
    ['-o', 'HashKnownHosts=invalid'],
    ['-o', 'UserKnownHostsFile=/dev/null'],
    ['-o', 'UserKnownHostsFile=none'],
    ['-o', 'UserKnownHostsFile=NUL'],
    ['-o', 'UserKnownHostsFile=~/.ssh/a b'],
    ['-o', 'UserKnownHostsFile=~/.ssh/../known_hosts'],
    ['-o', 'UserKnownHostsFile=-bad'],
    ['-o', 'HostName=-oProxyCommand=id'],
    ['-o', 'HostName=100.64.1.5%h'],
    ['-o', 'HostName=192.168.1.5%%eth0'],
    ['-o', 'HostName=not::valid::ipv6'],
    ['-o', 'HostName=no-headset.invalid'],
    ['-o', 'HostKeyAlias=-bad'],
    ['-o', 'User=bad user'],
    ['-p', '0'],
    ['-p', '70000'],
    ['-p', '22\nProxyCommand=id'],
    ['-o', 'Port=22', '-p', '22'],
    ['-F', '/tmp/ssh_config'],
    ['-J', 'bastion'],
    ['-o'],
    'HostName=1.2.3.4',
  ];
  for (const sshOptions of badCases) {
    assert.throws(() => buildSshRouteArgs(sshOptions), Error, `Expected rejection for ${JSON.stringify(sshOptions)}`);
  }
  const f = fixture(async () => ({
    executable: 'python',
    args: ['helper.py'],
    env: {},
    sshOptions: ['-o', 'ProxyCommand=whoami'],
  }));
  const res = await f.source.start('frame', 15099);
  assert.equal(res.state, 'failed');
  assert.match(res.error, /Unsupported SSH route option/i);
  assert.equal(f.children.length, 0);
});

test('receiver accepts only canonical private IPv4 addresses', () => {
  for (const ip of ['127.0.0.1', '127.8.9.10', '10.0.0.1', '172.16.0.1', '172.31.255.254',
    '192.168.1.221', '169.254.10.20', '100.64.0.1', '100.127.255.254']) {
    assert.equal(validateReceiver(ip), ip);
  }
  for (const ip of ['8.8.8.8', '1.1.1.1', '172.15.0.1', '172.32.0.1', '100.63.255.255', '100.128.0.1',
    '0.0.0.0', '224.0.0.1', '239.255.255.250', '255.255.255.255', '192.168.001.5', '010.0.0.1', '10.1',
    '192.168.1.5 ', ' 192.168.1.5', '192.168.1.5/24', 'localhost', 'obs-pc.local', '::1', 'fe80::1',
    '::ffff:192.168.1.5', '', null, undefined, 3232235781, ['192.168.1.5']]) {
    assert.throws(() => validateReceiver(ip), /private IPv4 address, e\.g\. 192\.168\.1\.20/, `accepted ${String(ip)}`);
  }
});

test('a LAN receiver reaches the helper argv and the reported state', async () => {
  const f = fixture();
  assert.equal(f.source.status().receiver, '127.0.0.1');
  await f.source.start('frame', 15100, '192.168.1.20');
  const { child, args } = f.children[0];
  assert.deepEqual(args.slice(args.indexOf('--receiver'), args.indexOf('--receiver') + 2), ['--receiver', '192.168.1.20']);
  assert.equal(f.source.status().receiver, '192.168.1.20');
  child.stderr.emit('data', Buffer.from('Frame Control OBS stream is ready\n'));
  assert.deepEqual([f.source.status().state, f.source.status().receiver], ['running', '192.168.1.20']);
  f.source.stop();
  child.emit('close', 0, null);
  await f.source.start('frame', 15100);
  assert.equal(f.source.status().receiver, '127.0.0.1');
});

test('a public or named receiver cannot spawn a relay', async () => {
  const f = fixture();
  for (const receiver of ['8.8.8.8', 'obs-pc.local', '192.168.001.20']) {
    await assert.rejects(f.source.start('frame', 15099, receiver), /private IPv4/);
  }
  assert.equal(f.children.length, 0);
  assert.equal(f.source.status().state, 'idle');
});

test('direct SRT sends the passphrase only to stdin, has no shared preview and fails closed', async () => {
  const f = fixture();
  const receiver = '192.168.1.30', key = 'ab'.repeat(32);
  for (const invalid of [undefined, '', key + '\n', key + 'a', '0'.repeat(63), ['a'.repeat(64)]]) {
    await assert.rejects(f.source.start('frame', 15099, receiver, 'srt', invalid), /SRT/);
  }
  await assert.rejects(f.source.start('frame', 15099, '127.0.0.1', 'srt', key), /private IPv4/);
  await assert.rejects(f.source.start('frame', 15099, receiver, 'udp', key), /transport/);
  await assert.rejects(f.source.start('frame', 15099, receiver, 'other'), /transport/);
  assert.equal(f.children.length, 0);
  await f.source.start('frame', 15099, receiver, 'srt', key);
  const { child, args, options } = f.children[0];
  assert.ok(args.includes('--srt'));
  assert.ok(!args.includes('--preview-stdout'));
  assert.ok(!JSON.stringify([args, options]).includes(key));
  assert.deepEqual(child.commands, [key + '\n']);
  child.stderr.emit('data', Buffer.from('Frame Control OBS stream is ready\n'));
  assert.equal(f.source.status().state, 'running');
  assert.equal(f.source.status().transport, 'srt');
  assert.equal(f.source.openPreview(), null);
  child.stderr.emit('data', Buffer.from('error ' + key));
  child.emit('close', 1, null);
  assert.equal(f.source.status().state, 'failed');
  assert.match(f.source.status().error, /SRT/);
  assert.ok(!JSON.stringify(f.states).includes(key));
  assert.equal(f.children.length, 1);
  await f.source.start('frame');
  assert.equal(f.source.status().transport, 'udp');
  assert.equal(f.source.status().receiver, '127.0.0.1');
});

const stamp = 'ca'.repeat(32);
const ready = 'Frame Control OBS stream is ready\n';
function recovering(t) {
  t.mock.timers.enable({ apis: ['setTimeout', 'Date'] });
  const route = { executable: 'python', routeGeneration: 2, sshOptions: [
    '-o', 'StrictHostKeyChecking=yes', '-o', 'HostName=10.1.1.1', '-o', 'HostKeyAlias=test',
    '-o', 'UserKnownHostsFile=~/.ssh/test', '-o', 'User=steamos', '-p', '22',
  ] };
  let prepare = async () => route;
  const f = fixture(() => prepare());
  const start = () => f.source.start('frame', 15102, '127.0.0.1', 'udp', undefined, true);
  const drop = async () => {
    await start();
    f.source.child.stderr.emit('data', Buffer.from('Frame Control OBS session ' + stamp + '\n' + ready));
    f.source.child.emit('close', 255);
    assert.equal(f.source.status().state, 'reconnecting');
  };
  const tick = async ms => { t.mock.timers.tick(ms); await new Promise(setImmediate); };
  return { ...f, route, start, drop, tick, changePrepare(fn) { prepare = fn; } };
}

test('recovery requires explicit consent, pinned identity, session evidence and initial media', async t => {
  const f = recovering(t);
  for (const [optIn, receiver, output] of [
    [false, '127.0.0.1', ready], [true, '127.0.0.1', ready],
    [true, '127.0.0.1', 'Frame Control OBS session ' + stamp + '\n'],
    [true, '10.1.1.9', ready],
  ]) {
    await f.source.start('frame', 15099, receiver, 'udp', undefined, optIn);
    f.source.child.stderr.emit('data', Buffer.from(output));
    if (output === ready && optIn && receiver === '127.0.0.1') assert.ok(f.source.status().recoveryUnavailable);
    f.source.child.emit('close', 1);
    assert.equal(f.source.status().state, 'failed');
  }
  f.route.sshOptions[1] = 'StrictHostKeyChecking=accept-new';
  assert.equal((await f.start()).state, 'failed');
  await f.tick(100000);
  assert.equal(f.children.length, 4);
});

test('Stop cancels a timer or in-flight route lookup, even with a new session', async t => {
  const f = recovering(t);
  await f.drop();
  await f.source.start('other');
  assert.equal(f.children.length, 1);
  f.source.stop();
  await f.tick(3000);
  assert.equal(f.children.length, 1);
  await f.drop();
  let finish;
  f.changePrepare(() => new Promise(resolve => { finish = resolve; }));
  await f.tick(3000);
  f.source.stop();
  f.changePrepare(async () => f.route);
  await f.source.start('other');
  finish(f.route);
  await f.tick(50000);
  assert.equal(f.children.length, 3);
  assert.equal(f.source.status().alias, 'other');
  assert.equal(f.source.status().retry, 0);
});

test('changed SSH user, address or generation and stale timers block recovery', async t => {
  const f = recovering(t);
  for (const change of [
    () => { f.route.sshOptions[9] = 'User=other'; },
    () => { f.route.sshOptions[3] = 'HostName=10.0.0.2'; },
    () => { f.route.routeGeneration++; },
    () => t.mock.timers.setTime(Date.now() + 100000),
  ]) {
    await f.drop();
    change();
    await f.tick(3000);
    assert.equal(f.source.status().state, 'failed');
    assert.match(f.source.status().error, /route changed|expired/);
  }
  assert.equal(f.children.length, 4);
});

test('recovery reuses encrypted SRT privately, then fails closed on a different Steam session', async t => {
  const f = recovering(t);
  const key = 'db'.repeat(32);
  await f.source.start('frame', 15123, '10.1.1.9', 'srt', key, true);
  f.source.child.stderr.emit('data', Buffer.from('Frame Control OBS session ' + stamp + '\n' + ready));
  f.source.child.emit('close', 1);
  await f.tick(3000);
  const { args, child } = f.children[1];
  assert.ok(args.includes('--srt') && args.includes('10.1.1.9') && args.includes('15123'));
  assert.equal(args[args.indexOf('--recovery-session') + 1], stamp);
  assert.deepEqual(child.commands, [key + '\n']);
  assert.ok(!JSON.stringify(args).includes(key));
  child.stderr.emit('data', Buffer.from('Frame Control OBS session changed\n'));
  child.emit('close', 1);
  await f.tick(30000);
  assert.match(f.source.status().error, /Steam session/);
  assert.equal(f.children.length, 2);
  assert.ok(!JSON.stringify(f.states).includes(key) && !JSON.stringify(f.states).includes(stamp));
});

test('three retries total even if video briefly returns, then a fresh Start resets the budget', async t => {
  const f = recovering(t);
  await f.drop();
  for (const ms of [3000, 10000, 20000]) {
    await f.tick(ms);
    assert.equal(f.source.status().state, 'reconnecting');
    if (ms === 10000) {
      f.source.child.stderr.emit('data', Buffer.from(ready));
      assert.equal(f.source.status().state, 'running');
    }
    f.source.child.emit('close', 1);
  }
  assert.equal(f.source.status().state, 'failed');
  await f.tick(100000);
  assert.equal(f.children.length, 4);
  await f.drop();
  assert.equal(f.source.status().retry, 1);
  f.source.stop();
});

test('Stop closes a retry helper and late readiness cannot restart it', async t => {
  const f = recovering(t);
  await f.drop();
  await f.tick(3000);
  const proc = f.source.child;
  f.source.stop();
  assert.equal(proc.stdin.writableEnded, true);
  proc.stderr.emit('data', Buffer.from(ready));
  proc.emit('close', 255);
  await f.tick(100000);
  assert.equal(f.source.status().state, 'idle');
  assert.equal(f.children.length, 2);
});
