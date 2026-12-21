// Own one Python relay. Async preparation can be cancelled before a process exists.
const net = require('net');
const { createObsVideo } = require('./obs-video');

const ALIAS = /^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/;
const KEY_ALIAS = /^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/;
const SSH_HOSTNAME = /^[A-Za-z0-9:][A-Za-z0-9.:-]{0,252}(?:%%[A-Za-z0-9._-]{1,32})?$/;
const ALLOWED_SSH_OPTIONS = Object.freeze({
  hostname: 'HostName',
  userknownhostsfile: 'UserKnownHostsFile',
  hostkeyalias: 'HostKeyAlias',
  port: 'Port',
  user: 'User',
  stricthostkeychecking: 'StrictHostKeyChecking',
  hashknownhosts: 'HashKnownHosts',
});
const FORBIDDEN_KNOWN_HOSTS = new Set(['none', '/dev/null', 'nul', 'nul:', '//./nul']);
const BAD_PATH_CHARS = /[\s\x00-\x1f\x7f%"'`;|&$<>]/;
// Private IPv4 ranges an OBS receiver may use. Keep in step with
// scripts/obs-headset-source.py: [network, prefix length].
const RECEIVER_NETWORKS = Object.freeze([
  ['127.0.0.0', 8], ['10.0.0.0', 8], ['172.16.0.0', 12], ['192.168.0.0', 16],
  ['169.254.0.0', 16], ['100.64.0.0', 10],
]);
const RECEIVER_HINT = "Enter the receiving computer's private IPv4 address, e.g. 192.168.1.20.";
const ipv4Number = ip => ip.split('.').reduce((n, part) => n * 256 + Number(part), 0);

function validateReceiver(value) {
  // net.isIPv4 rejects hostnames and short forms; the canonical check rejects
  // leading zeros, so the helper and OBS see exactly the address typed.
  const ok = typeof value === 'string' && net.isIPv4(value)
    && value.split('.').every(part => String(Number(part)) === part)
    && RECEIVER_NETWORKS.some(([base, bits]) =>
      Math.floor(ipv4Number(value) / 2 ** (32 - bits)) === Math.floor(ipv4Number(base) / 2 ** (32 - bits)));
  if (!ok) throw new Error(RECEIVER_HINT);
  return value;
}

function validateSshPort(raw) {
  if (typeof raw === 'number') {
    if (!Number.isInteger(raw) || raw < 1 || raw > 65535) throw new Error(`Invalid SSH port: ${raw}`);
    return raw;
  }
  if (typeof raw !== 'string' || !/^[0-9]{1,5}$/.test(raw)) throw new Error(`Invalid SSH port: ${raw}`);
  const port = Number(raw);
  if (!Number.isInteger(port) || port < 1 || port > 65535) throw new Error(`Invalid SSH port: ${raw}`);
  return port;
}

function validateSshHostname(value) {
  if (typeof value !== 'string' || !SSH_HOSTNAME.test(value)
      || value.includes('..') || value.toLowerCase().endsWith('.invalid')) {
    throw new Error(`Invalid SSH HostName: ${value}`);
  }
  const zoneIdx = value.indexOf('%%');
  const base = zoneIdx === -1 ? value : value.slice(0, zoneIdx);
  if (zoneIdx !== -1 && !base.includes(':')) throw new Error(`Invalid SSH HostName zone: ${value}`);
  if (base.includes(':') && !net.isIPv6(base)) throw new Error(`Invalid SSH IPv6 HostName: ${value}`);
  return value;
}

function validateKnownHostsFile(value) {
  if (typeof value !== 'string' || value.length < 1 || value.length > 512
      || value.startsWith('-') || BAD_PATH_CHARS.test(value)
      || value.split(/[/\\]/).includes('..')) {
    throw new Error(`Invalid SSH UserKnownHostsFile: ${value}`);
  }
  const norm = value.replace(/\\/g, '/').toLowerCase();
  if (FORBIDDEN_KNOWN_HOSTS.has(norm) || norm.endsWith('/dev/null')) {
    throw new Error(`Unsafe SSH UserKnownHostsFile: ${value}`);
  }
  return value;
}

function buildSshRouteArgs(sshOptions = []) {
  if (sshOptions == null) return [];
  if (!Array.isArray(sshOptions) || sshOptions.length % 2 !== 0) {
    throw new Error('Invalid SSH route options.');
  }
  const routeArgs = [];
  const seen = new Set();
  let sshPort = null;
  for (let i = 0; i < sshOptions.length; i += 2) {
    const flag = sshOptions[i];
    const raw = sshOptions[i + 1];
    if (flag === '-p') {
      if (seen.has('Port')) throw new Error('Duplicate SSH route option: Port');
      sshPort = validateSshPort(raw);
      seen.add('Port');
      continue;
    }
    if (flag !== '-o' || typeof raw !== 'string') {
      throw new Error(`Unsupported SSH route flag: ${String(flag)}`);
    }
    const eq = raw.indexOf('=');
    if (eq <= 0) throw new Error(`Malformed SSH route option: ${raw}`);
    const key = raw.slice(0, eq);
    const value = raw.slice(eq + 1);
    if (/[\s\x00-\x1f\x7f]/.test(key)) throw new Error(`Invalid SSH route option name: ${key}`);
    const canonical = Object.prototype.hasOwnProperty.call(ALLOWED_SSH_OPTIONS, key.toLowerCase())
      ? ALLOWED_SSH_OPTIONS[key.toLowerCase()] : null;
    if (!canonical) throw new Error(`Unsupported SSH route option: ${key}`);
    if (seen.has(canonical)) throw new Error(`Duplicate SSH route option: ${canonical}`);
    if (canonical === 'HostName') {
      routeArgs.push('--ssh-option', `HostName=${validateSshHostname(value)}`);
    } else if (canonical === 'UserKnownHostsFile') {
      routeArgs.push('--ssh-option', `UserKnownHostsFile=${validateKnownHostsFile(value)}`);
    } else if (canonical === 'HostKeyAlias') {
      if (!KEY_ALIAS.test(value)) throw new Error(`Invalid SSH HostKeyAlias: ${value}`);
      routeArgs.push('--ssh-option', `HostKeyAlias=${value}`);
    } else if (canonical === 'User') {
      if (!ALIAS.test(value)) throw new Error(`Invalid SSH User: ${value}`);
      routeArgs.push('--ssh-option', `User=${value}`);
    } else if (canonical === 'StrictHostKeyChecking') {
      if (value !== 'yes' && value !== 'accept-new') {
        throw new Error(`Unsupported StrictHostKeyChecking value: ${value}`);
      }
      routeArgs.push('--ssh-option', `StrictHostKeyChecking=${value}`);
    } else if (canonical === 'HashKnownHosts') {
      if (value !== 'no' && value !== 'yes') {
        throw new Error(`Unsupported HashKnownHosts value: ${value}`);
      }
      routeArgs.push('--ssh-option', `HashKnownHosts=${value}`);
    } else if (canonical === 'Port') {
      sshPort = validateSshPort(value);
    }
    seen.add(canonical);
  }
  if (sshPort !== null) routeArgs.push('--ssh-port', String(sshPort));
  return routeArgs;
}

// Total budget per explicit Start, even if a flaky encoder briefly sends data.
const RETRY_MS = [3000, 10000, 20000];
const RECOVERY_WINDOW_MS = 90000;

function createObsSource({ prepare, spawn, onState = () => {}, supported = true }) {
  let child = null, attempt = 0, retryTimer;
  let preview = null, sequence = 0;
  let state = { state: 'idle', alias: '', port: 15099, receiver: '127.0.0.1', transport: 'udp', error: '', supported };
  const status = () => ({ ...state });

  // One renderer pulls complete frames over IPC. A slow or reloaded page
  // cannot build up a backlog of messages or block the UDP relay.
  function closePreview(id) {
    if (!preview || id !== preview.id) return;
    const old = preview;
    preview = null;
    clearTimeout(old.timer);
    old.resolve?.(null);
    if (!old.proc.stdin.destroyed && !old.proc.stdin.writableEnded) old.proc.stdin.write('0');
  }
  function openPreview() {
    if (state.state !== 'running' || state.transport === 'srt' || !child?.stdout) return null;
    if (preview) closePreview(preview.id);
    const id = ++sequence;
    const frames = [];
    let needKey = true;
    const video = createObsVideo((data, key) => {
      if (frames.length >= 3) {
        frames.length = 0;
        needKey = true;
      }
      if (needKey && !key) return;
      needKey = false;
      if (preview.resolve) {
        preview.resolve(data);
        preview.resolve = null;
      } else frames.push(data);
    });
    const timer = setTimeout(() => closePreview(id), 5000);
    timer.unref();
    preview = { id, proc: child, frames, video, timer, resolve: null };
    child.stdin.write('1');
    return id;
  }
  function nextFrame(id) {
    if (!preview || id !== preview.id || preview.resolve) return null;
    preview.timer.refresh();
    if (preview.frames.length) return preview.frames.shift();
    return new Promise(resolve => { preview.resolve = resolve; });
  }
  function set(next, error = '') {
    if (next !== 'running' && preview) closePreview(preview.id);
    state = { ...state, state: next, error };
    if (next === 'idle' || next === 'failed') {
      state.recovery = false;
      state.recoveryUnavailable = false;
      state.retry = 0;
    }
    onState(status()); return status();
  }
  function stop() {
    ++attempt;
    clearTimeout(retryTimer);
    if (!child) return set('idle');
    set('stopping');
    if (child.stdin && !child.stdin.writableEnded) child.stdin.end();
    return status();
  }
  async function start(alias, port = 15099, receiver = '127.0.0.1', transport = 'udp', key, recover = false) {
    if (!supported) return status();
    if (typeof alias !== 'string' || !ALIAS.test(alias)) throw new Error('Select a valid headset first.');
    if (!Number.isInteger(port) || port < 1024 || port > 65535) throw new Error('OBS port must be a whole number from 1024 to 65535.');
    validateReceiver(receiver);
    const direct = transport === 'srt';
    if (direct) {
      if (receiver.startsWith('127.')) throw new Error(RECEIVER_HINT);
      if (typeof key !== 'string' || !/^[0-9a-f]{64}$/.test(key)) throw new Error('Copy the private SRT URL first.');
    } else if (transport !== 'udp' || key !== undefined) {
      throw new Error('Invalid OBS transport.');
    }
    if (child || state.state === 'starting' || state.state === 'reconnecting') return status();
    const id = ++attempt;
    const recovery = recover === true && (direct || receiver === '127.0.0.1');
    state = { ...state, alias, port, receiver, transport, recovery, retry: 0 };
    set('starting');
    return connect({ id, alias, port, receiver, direct, key, recovery });
  }
  async function connect(session) {
    const { id, alias, port, receiver, direct, key, recovery } = session;
    const expired = () => session.deadline != null && Date.now() >= session.deadline;
    const timedOut = () => set('failed', 'OBS recovery expired. Check the headset and start again.');
    if (id !== attempt) return status();
    if (expired()) return timedOut();
    try {
      const { executable, args = [], env, sshOptions = [], routeGeneration } = await prepare(alias);
      if (id !== attempt) return status();
      if (expired()) return timedOut();
      const routeArgs = buildSshRouteArgs(sshOptions);
      if (recovery) {
        const route = JSON.stringify([routeGeneration, routeArgs]);
        if (state.retry && route !== session.route)
          return set('failed', 'Headset or SSH route changed. Check the destination and start again.');
        if (!Number.isInteger(routeGeneration) || !routeArgs.includes('StrictHostKeyChecking=yes') ||
            !['HostName=', 'User=', 'HostKeyAlias=', 'UserKnownHostsFile='].every(prefix =>
              routeArgs.some(arg => arg.startsWith(prefix)))) {
          return set('failed', 'Automatic recovery needs a verified headset. Check Devices or turn off recovery.');
        }
        session.route = route;
        routeArgs.push('--recovery-session', session.stamp || 'start');
      }
      const proc = spawn(executable, [...args, ...routeArgs, direct ? '--srt' : '--preview-stdout',
                                     '--frame', alias, '--port', String(port), '--receiver', receiver, '--control-stdin'],
                         { env, stdio: ['pipe', 'pipe', 'pipe'], windowsHide: true });
      child = proc;
      proc.stdout.on('data', chunk => {
        if (preview?.proc === proc) preview.video.push(chunk);
      });
      proc.stdout.on('error', () => {
        if (preview?.proc === proc) closePreview(preview.id);
      });
      // The helper may exit between a click and closing its control pipe.
      proc.stdin.on('error', () => {});
      if (direct) proc.stdin.write(key + '\n');
      let output = '';
      proc.stderr.on('data', chunk => {
        output = (output + chunk.toString('utf8')).slice(-2048);
        if (child !== proc || id !== attempt || state.state === 'running') return;
        if (recovery && !state.retry && !session.stamp)
          session.stamp = /Frame Control OBS session ([a-f0-9]{64})\r?\n/.exec(output)?.[1];
        if (output.includes('Frame Control OBS stream is ready')) {
          session.deadline = undefined;
          state.recoveryUnavailable = recovery && !session.stamp;
          state.recovery = !!session.stamp;
          set('running');
        }
      });
      proc.once('error', error => {
        if (child !== proc) return;
        child = null; set('failed', `Could not start OBS source: ${error.message}`);
      });
      // close follows stderr EOF, so the final failure message is available.
      proc.once('close', (code, signal) => {
        if (child !== proc) return;
        const stopping = state.state === 'stopping';
        child = null;
        if (stopping) set('idle');
        else if (recovery && output.includes('Frame Control OBS session changed')) {
          set('failed', 'Steam session changed or unavailable. Check the headset and start again.');
        } else if (session.stamp && (state.state === 'running' || state.retry) &&
                   state.retry < RETRY_MS.length) {
          session.deadline ??= Date.now() + RECOVERY_WINDOW_MS;
          if (expired()) return timedOut();
          const delay = RETRY_MS[state.retry];
          state.retry++;
          retryTimer = setTimeout(() => connect(session), delay);
          set('reconnecting');
        } else {
          const message = direct
            ? 'Open the private SRT URL in OBS first. Check SteamVR, SSH, SRT support and the receiver firewall, then start again.'
            : recovery ? 'Check SteamVR and SSH, then start again.'
            : output.trim().split('\n').pop() || 'Check SteamVR and SSH.';
          const reason = state.retry ? 'OBS could not reconnect.' : `OBS source stopped (${signal || code}).`;
          set('failed', `${reason} ${message}`);
        }
      });
      return status();
    } catch (error) {
      if (id !== attempt) return status();
      return set('failed', error.message);
    }
  }
  return { start, stop, status, openPreview, nextFrame, closePreview, get child() { return child; } };
}
module.exports = { createObsSource, buildSshRouteArgs, validateReceiver };
