// Shared by the Windows and Linux doctors. Only a counter read leaves the page.
// Roles, phase labels and Steam Link readings stay in this document.
(() => {
  'use strict';
  const root = document.getElementById('wirelessTraffic');
  const key = new URLSearchParams(location.search).get('key') || '1';
  const phases = ['Pairing', 'Launch', 'Dropout', 'Recovery'];
  const trials = ['Original', 'Baseline', 'Restored'];
  const stages = ['Encode', 'Network', 'Decode'];
  const fields = ['Width', 'Height', 'Video Mbps', 'Stalls', ...stages];
  const samples = new Map();
  let pending = null;
  const get = id => root.querySelector('#wt-' + id);
  const options = values => values.map(v => `<option>${v}</option>`).join('');
  root.innerHTML = `
    <style>
      #wirelessTraffic { margin:16px 0; min-width:0; overflow-wrap:anywhere }
      #wirelessTraffic .choices { display:flex; flex-wrap:wrap; gap:10px; align-items:end; margin:12px 0 }
      #wirelessTraffic label { display:grid; gap:4px; flex:1 1 132px; margin:0; font-size:14px; min-width:0 }
      #wirelessTraffic select,#wirelessTraffic input[type=number] { width:100%; min-width:0; height:40px; min-height:0;
        background:rgba(0,0,0,.25); color:inherit; border:1px solid var(--line,#3a5065); padding:6px; border-radius:4px; font:inherit }
      #wirelessTraffic .scroll { overflow-x:auto; margin:12px 0 }
      #wirelessTraffic table { width:100%; font-size:14px; text-align:left; border-collapse:collapse; font-variant-numeric:tabular-nums }
      #wirelessTraffic td,#wirelessTraffic th { border-bottom:1px solid var(--line,#3a5065); vertical-align:top; padding:8px 10px 8px 0; min-width:96px }
      #wirelessTraffic summary { cursor:pointer; font-weight:600; padding:10px 0 }
      #wirelessTraffic details { border-top:1px solid var(--line,#3a5065); margin-top:14px }
      #wirelessTraffic .check { display:block; margin:10px 0 }
      #wirelessTraffic [hidden] { display:none!important }
    </style>
    <h3>SteamVR stream check</h3>
    <p><strong>Steam route unverified.</strong> These counters cover every app. A busy interface, a default route or a ready adapter cannot identify Steam traffic.</p>
    <p class="sub">Take a three-second sample at each step. Choose the interfaces you recognise after the first read. Repeating a step replaces its sample.</p>
    <div class="choices">
      <label>When<select id="wt-phase">${options(phases)}</select></label>
      <button class="action primary" id="wt-read">Sample traffic</button>
      <button id="wt-clear">Clear session</button>
    </div>
    <p id="wt-status" role="status">No traffic sampled. Read-only, in memory on this page.</p>
    <div id="wt-roles" hidden>
      <div class="choices">
        <label>PC Wi-Fi<select id="wt-wifi"></select></label>
        <label>Dongle candidate<select id="wt-dongle"></select></label>
      </div>
      <p class="sub">Your labels apply to all samples. Select different interfaces. Leave uncertain roles blank.</p>
    </div>
    <div id="wt-history"></div>
    <details id="wt-compare">
      <summary>Compare the same scene in Steam Link</summary>
      <p>Keep the scene and other settings fixed. Record the original bitrate setting. If Steam lets you change it, try Auto or one lower setting as a baseline, then restore the original in Steam.</p>
      <p class="sub">Sample traffic, then enter the active Steam Link readings and visible stalls from those three seconds. Leave missing values blank. Desktop Stats and adapter Mbps cannot supply these values.</p>
      <form id="wt-form" autocomplete="off">
        <div class="choices">
          <label>Bitrate setting<select id="wt-mode" required><option value="">Choose…</option>${options(['Auto','Manual'])}</select></label>
          <label id="wt-limitLabel" hidden>Set Mbps<input type="number" id="wt-limit" min="0.01" step="any" required disabled></label>
        </div>
        <label class="check" id="wt-sameLabel" hidden><input type="checkbox" id="wt-same"> Same scene, only the bitrate setting changed</label>
        <div class="choices" id="wt-measures" hidden>
          <label>Active codec<select id="wt-codec">${options(['Unknown','H.264','HEVC','AV1'])}</select></label>
          ${fields.map((f,i) => `<label>${f}${stages.includes(f) ? ' (ms)' : ''}<input id="wt-f${i}" type="number" min="${i < 2 ? 1 : 0}" step="${[0,1,3].includes(i) ? 1 : 'any'}"></label>`).join('')}
          <label>Limit shown by Steam<select id="wt-bottleneck">${options(['Unknown',...stages,'Capture','Display'])}</select></label>
        </div>
        <button id="wt-trial" class="action primary">Sample original</button>
        <button id="wt-retry" type="button" hidden>Retake sample</button>
      </form>
      <p id="wt-restore" role="status"></p>
      <div id="wt-quality"></div>
    </details>`;

  function table(parent, headers, rows) {
    const wrap = document.createElement('div');
    wrap.className = 'scroll';
    const t = document.createElement('table');
    [headers, ...rows].forEach((row, i) => {
      const tr = document.createElement('tr');
      row.forEach((value, j) => {
        const cell = document.createElement(i && j ? 'td' : 'th');
        cell.textContent = value;
        tr.append(cell);
      });
      t.append(tr);
    });
    wrap.append(t);
    parent.append(wrap);
  }

  function observed(wifi, dongle) {
    if (wifi?.tx == null && dongle?.tx == null) return 'Unavailable';
    if (wifi?.tx && dongle?.tx) return 'Mixed';
    if (wifi?.tx) return dongle?.tx == null ? 'Wi-Fi (dongle unknown)' : 'Wi-Fi';
    if (dongle?.tx) return wifi?.tx == null ? 'Dongle (Wi-Fi unknown)' : 'Dongle';
    return wifi?.tx == null || dongle?.tx == null ? 'Unavailable (partial)' : 'No sends seen';
  }

  function traffic(row, seconds) {
    if (!row || [row.tx, row.rx, row.idle, row.drops, row.errors].every(v => v == null)) return 'Unavailable';
    const rate = bytes => bytes == null ? '—' : bytes ? (bytes * 8 / 1e6 / seconds).toPrecision(3) : '0';
    return `↑ ${rate(row.tx)} ↓ ${rate(row.rx)} Mbps · idle ${row.idle ?? '—'}/3 · drops ${row.drops ?? '—'} · errors ${row.errors ?? '—'}`;
  }

  function renderHistory() {
    const target = get('history');
    target.replaceChildren();
    if (!samples.size) return;
    const wifi = get('wifi').value, dongle = get('dongle').value;
    const selection = [wifi, dongle].filter(Boolean);
    if (wifi && wifi === dongle) {
      target.textContent = 'Choose two different interfaces to compare traffic.';
      return;
    }
    const rows = [];
    for (const [phase, s] of samples) {
      const byId = id => s.interfaces.find(r => r.id === id);
      const label = phase + ' · ' + new Date(s.observedAt).toLocaleTimeString([], {hour12:false});
      if (selection.length) {
        rows.push([label, observed(byId(wifi), byId(dongle)), ...selection.map(id => traffic(byId(id), s.seconds))]);
      } else if (s.interfaces.length) {
        for (const row of s.interfaces) rows.push([label, row.name, traffic(row, s.seconds)]);
      } else rows.push([label, 'Unavailable', 'No visible interfaces']);
    }
    table(target, selection.length ? ['Sample', 'Observed sends', ...[wifi && 'Wi-Fi', dongle && 'Dongle'].filter(Boolean)] :
      ['Sample', 'Interface', 'Observed traffic'], rows);
    const note = document.createElement('p');
    note.className = 'sub';
    note.textContent = '↑ sent · ↓ received · idle counts intervals with no sends. Drops and errors are outbound. These can coincide with stalls but cannot prove a stream stall or bitrate cap. Missing or reset counters show as unavailable (—).';
    target.append(note);
  }

  function refreshRoles() {
    const all = new Map();
    for (const s of samples.values()) for (const r of s.interfaces) all.set(r.id, r);
    get('roles').hidden = !all.size;
    for (const role of ['wifi','dongle']) {
      const select = get(role), previous = select.value;
      select.replaceChildren(new Option('Unassigned', ''));
      for (const r of all.values()) {
        if (role === 'wifi' && !r.wifi) continue;
        const duplicate = [...all.values()].some(other => other.id !== r.id && other.name === r.name);
        const label = r.name + (r.wifi ? ' · wireless' : '') + (duplicate ? ' · ' + r.id.slice(0, 5) : '');
        select.append(new Option(label, r.id));
      }
      select.value = all.has(previous) ? previous : '';
    }
    renderHistory();
  }

  const form = get('form');
  function modeChanged() {
    get('limitLabel').hidden = get('limit').disabled = get('mode').value !== 'Manual';
  }
  function setting() {
    return get('mode').value === 'Manual' ? get('limit').valueAsNumber + ' Mbps' : 'Auto';
  }
  function reading() {
    const values = fields.map((_, i) => get('f' + i).value === '' ? null : get('f' + i).valueAsNumber);
    const [w,h,mbps,stalls,...times] = values;
    const longest = Math.max(...times);
    const unique = times.every(t => t != null) && times.filter(t => t === longest).length === 1;
    return {
      Setting: setting(), Resolution: w && h ? w + ' × ' + h : 'Unknown', Codec: get('codec').value,
      'Video Mbps': mbps, Stalls: stalls, 'Encode ms': times[0], 'Network ms': times[1], 'Decode ms': times[2],
      'Longest stage': unique ? stages[times.indexOf(longest)] : 'Unknown',
      'Steam limit': get('bottleneck').value
    };
  }

  function comparison() {
    const runs = trials.map(p => samples.get(p)?.reading).filter(Boolean);
    const [original, baseline, restored] = runs;
    get('quality').replaceChildren();
    get('sameLabel').hidden = !original;
    get('same').required = !!original;
    form.hidden = !!restored;
    get('trial').textContent = 'Sample ' + (trials[runs.length] || 'original').toLowerCase();
    if (!original) {
      get('restore').textContent = '';
      return;
    }
    get('restore').textContent = restored ? 'You recorded the original setting again. Verify it in Steam.' :
      `Return to ${original.Setting} in Steam after the baseline. This page cannot change settings. Keep the original value before closing or clearing.`;
    const rows = Object.keys(original).map(k => {
      const values = runs.map(r => r[k] ?? 'Unknown');
      if (baseline) {
        const diff = typeof baseline[k] === 'number' && typeof original[k] === 'number' ? baseline[k] - original[k] : null;
        values.push(diff == null ? '—' : (diff > 0 ? '+' : '') + Number(diff.toFixed(2)));
      }
      return [k, ...values];
    });
    table(get('quality'), ['Your readings', ...trials.slice(0, runs.length), ...(baseline ? ['Baseline Δ'] : [])], rows);
    const note = document.createElement('p');
    note.className = 'sub';
    note.textContent = 'Δ compares baseline with original. The longest measured stage alone cannot establish a bottleneck. Only enter a limit Steam explicitly reports.';
    get('quality').append(note);
  }

  function resetTrial() {
    pending = null;
    form.reset();
    get('measures').hidden = get('retry').hidden = true;
    get('mode').disabled = get('same').disabled = get('read').disabled = false;
    modeChanged();
    comparison();
  }
  async function sample(phase) {
    const status = get('status');
    if (get('read').disabled) return;
    const trial = trials.includes(phase);
    const buttons = [get('read'), get('trial'), get('clear'), get('phase'), get('mode'), get('limit'), get('same')];
    buttons.forEach(b => b.disabled = true);
    status.textContent = 'Sampling ' + phase + '…';
    if (trial) get('trial').textContent = 'Sampling…';
    let failure = 'Traffic unavailable. Retry. Earlier samples are unchanged.';
    try {
      const response = await fetch('/api/host/wireless-traffic', {headers:{'X-Frame-UI':key}});
      const s = await response.json();
      if (!response.ok || !Array.isArray(s.interfaces)) {
        if (response.ok && s.error) failure = s.error;
        throw new Error('No traffic sample');
      }
      if (trial) {
        pending = s;
        comparison();
        get('measures').hidden = get('retry').hidden = false;
        get('trial').textContent = 'Save ' + phase.toLowerCase() + ' readings';
      } else {
        samples.set(phase, s);
        refreshRoles();
        if (s.interfaces.some(r => r.tx != null)) {
          get('phase').selectedIndex = Math.min(phases.indexOf(phase) + 1, phases.length - 1);
        }
      }
      status.textContent = phase + ' · ' + s.seconds.toFixed(1) + ' s · ' +
        (s.interfaces.some(r => r.tx != null) ? 'Sample complete. Steam route unverified.' : 'Send counters unavailable. Retry this step.');
    } catch {
      status.textContent = failure;
      if (trial) get('restore').textContent = status.textContent + ' ' + (samples.has('Original') ?
        'Restore ' + samples.get('Original').reading.Setting + ' in Steam afterwards.' : '');
    } finally {
      buttons.forEach(b => b.disabled = false);
      if (pending) {
        for (const id of ['mode','limit','same','read']) get(id).disabled = true;
      } else {
        modeChanged();
        if (trial) get('trial').textContent = 'Sample ' + phase.toLowerCase();
      }
    }
  }

  get('wifi').onchange = get('dongle').onchange = renderHistory;
  get('mode').onchange = modeChanged;
  get('read').onclick = () => sample(get('phase').value);
  form.onsubmit = e => {
    e.preventDefault();
    const phase = trials.find(p => !samples.has(p));
    if (pending) {
      samples.set(phase, {...pending, reading:reading()});
      refreshRoles();
      resetTrial();
      get('status').textContent = phase + ' saved. Steam route unverified.';
      return;
    }
    const original = samples.get('Original')?.reading;
    if (phase === 'Baseline' && setting() === original.Setting) {
      get('restore').textContent = 'Choose a different baseline. Restore ' + original.Setting + ' in Steam afterwards.';
      return;
    }
    if (phase === 'Restored' && setting() !== original.Setting) {
      get('restore').textContent = 'Restore ' + original.Setting + ' in Steam first.';
      return;
    }
    return sample(phase);
  };
  get('retry').onclick = () => {
    resetTrial();
    get('status').textContent = 'Unsaved sample discarded. Choose the setting to try again.';
  };
  get('clear').onclick = () => {
    samples.clear();
    resetTrial();
    get('phase').selectedIndex = 0;
    refreshRoles();
    get('status').textContent = 'Session cleared. No settings changed by Frame Control.';
  };
})();
