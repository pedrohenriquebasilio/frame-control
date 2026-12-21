/* Guided 2-step in-app connection & SteamOS Devkit pairing wizard.
 * Uses the shared page's guarded api() helper and keeps Terminal password setup
 * as an explicit fallback when Devkit pairing isn't enabled on the headset. */
(function (root, factory) {
  if (typeof module === 'object' && module.exports) module.exports = factory();
  else root.FrameSetupWizard = factory();
})(typeof window === 'object' ? window : globalThis, function () {
  'use strict';

  const ALIAS_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/;
  const HOST_RE = /^[A-Za-z0-9:][A-Za-z0-9.:-]{0,252}(%[A-Za-z0-9._-]{1,32})?$/;
  const DISMISSED_KEY = 'frameControlSetupWizardDismissed';
  const MAX_POLL_MS = 120000;

  function esc(value) {
    return String(value ?? '').replace(/[&<>"']/g, c => ({
      '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
    }[c]));
  }

  function validateAlias(raw) {
    const alias = String(raw ?? '').trim() || 'frame';
    if (!ALIAS_RE.test(alias)) {
      return {
        ok: false,
        alias,
        error: 'SSH alias must start with a letter or digit and use only letters, digits, dot, dash, or underscore.',
      };
    }
    return { ok: true, alias, error: null };
  }

  function validatePort(raw) {
    const text = String(raw ?? '').trim();
    if (!text) return { ok: true, port: 22, error: null };
    if (!/^\d+$/.test(text)) return { ok: false, port: 22, error: 'SSH port must be a number between 1 and 65535.' };
    const num = Number(text);
    if (!Number.isInteger(num) || num < 1 || num > 65535) {
      return { ok: false, port: 22, error: 'SSH port must be between 1 and 65535.' };
    }
    return { ok: true, port: num, error: null };
  }

  function validateHost(raw) {
    const text = String(raw ?? '').trim();
    if (!text) return { ok: false, host: '', embeddedPort: null, error: "Enter your Steam Frame's IP address or host name." };
    if (/[\s\x00-\x1f\x7f]/.test(text)) {
      return { ok: false, host: text, embeddedPort: null, error: 'Enter a valid IP address or host name without spaces.' };
    }
    let host = text;
    let embeddedPort = null;
    if (text.startsWith('[')) {
      const end = text.indexOf(']');
      if (end <= 1) return { ok: false, host: text, embeddedPort: null, error: 'Enter a valid IPv6 address.' };
      host = text.slice(1, end);
      if (!host.includes(':')) {
        return { ok: false, host: text, embeddedPort: null, error: 'Enter a valid IPv6 address.' };
      }
      const rest = text.slice(end + 1);
      if (rest) {
        if (!/^:\d+$/.test(rest)) {
          return { ok: false, host: text, embeddedPort: null, error: 'Enter a valid IPv6 address and port.' };
        }
        const p = validatePort(rest.slice(1));
        if (!p.ok) return { ok: false, host: text, embeddedPort: null, error: p.error };
        embeddedPort = p.port;
      }
    } else {
      const idx = text.lastIndexOf(':');
      if (idx > 0 && !text.slice(0, idx).includes(':')) {
        const portText = text.slice(idx + 1);
        if (/^\d+$/.test(portText)) {
          const p = validatePort(portText);
          if (!p.ok) return { ok: false, host: text, embeddedPort: null, error: p.error };
          host = text.slice(0, idx);
          embeddedPort = p.port;
        }
      }
    }
    if (!HOST_RE.test(host) || host.includes('..') || (host.includes('%') && !host.split('%')[0].includes(':'))) {
      return { ok: false, host: text, embeddedPort: null, error: `"${text}" doesn't look like a valid IP address or host name.` };
    }
    return { ok: true, host, embeddedPort, error: null };
  }

  function candidateRows(candidates, selectedHost) {
    if (!Array.isArray(candidates) || !candidates.length) return '';
    const parsedSel = selectedHost ? validateHost(selectedHost) : null;
    const selNorm = parsedSel && parsedSel.ok ? parsedSel.host : String(selectedHost || '').trim();
    return candidates.map(c => {
      const addr = c.host || c.ip || '';
      const selected = Boolean(selNorm && selNorm === addr);
      const tags = [];
      if (c.devkit_reachable) tags.push('<span class="tag sw-tag-ok">Devkit ready</span>');
      else if (c.ssh_reachable) tags.push('<span class="tag">SSH open</span>');
      else tags.push('<span class="tag">Not responding</span>');
      if (c.advertised) tags.push('<span class="tag">mDNS</span>');
      const meta = [
        c.ip && c.ip !== addr ? c.ip : '',
        c.login ? `user ${c.login}` : '',
        c.rtt_ms != null ? `${c.rtt_ms} ms` : '',
      ].filter(Boolean).join(' · ');
      return `<button type="button" class="sw-cand${selected ? ' sel' : ''}" data-sw-host="${esc(addr)}" data-sw-port="${esc(c.port || 22)}" aria-pressed="${selected ? 'true' : 'false'}">`
        + `<span class="dot ${c.devkit_reachable || c.ssh_reachable ? 'on' : ''}"></span>`
        + `<span class="sw-cand-body"><span class="sw-cand-top"><strong>${esc(addr)}</strong> ${tags.join(' ')}</span>`
        + (meta ? `<span class="sub">${esc(meta)}</span>` : '')
        + `</span><span class="sw-cand-pick">${selected ? 'Selected' : 'Use'}</span></button>`;
    }).join('');
  }

  function reviewMarkup(plan) {
    const { target, before, after, device, addresses, keys } = plan;
    const rows = [
      [`SSH alias · ${target.alias}`, before.length ? before.find(line => line.trim().startsWith('HostName '))?.trim().slice(9) : 'None',
        target.host],
      ['Devices', device ? `${device.name} · ${device.user} · port ${device.port}` : 'Not saved',
        `${device?.name || (target.alias === 'frame' ? 'Steam Frame' : target.alias)} · ${target.user} · port ${target.port}`],
      ['Addresses', addresses.join(', ') || 'None', [...new Set([target.host, ...addresses])].join(', ')],
    ];
    for (const [name, action] of Object.entries(keys)) {
      rows.push([name, { reuse: 'Key pair', derive: 'Private key only', create: 'None' }[action],
        { reuse: 'Reuse both', derive: 'Add .pub', create: 'Create key pair' }[action]]);
    }
    return `<table><caption>Changes on this computer</caption>
      <thead><tr><th>Setting</th><th>Before</th><th>After</th></tr></thead>
      <tbody>${rows.map(row => '<tr>' + row.map(value => '<td>' + esc(value) + '</td>').join('') + '</tr>').join('')}</tbody></table>
      <details><summary>SSH settings for ${esc(target.alias)} in ~/.ssh/config</summary>
        Before<pre>${esc(before.slice(1, -1).join('\n') || 'No entry')}</pre>
        After<pre>${esc(after.slice(1, -1).join('\n'))}</pre></details>
      <p>Pairing creates missing keys in ~/.ssh and saves these connection details for recovery. After approval, Frame Control saves the headset in Devices and connects when idle. It remembers the headset’s SSH identity in ~/.ssh/frame-control-hosts.</p>
      <p><strong>On the headset</strong> · SteamOS enables SSH and authorizes this computer’s Devkit public key. Pairing leaves Wi-Fi, DNS and Tailscale settings alone.</p>
      <p>${plan.legacy ? 'The existing SSH entry will stay in place.' : 'Before uninstalling, use Devices → Remove to undo the unchanged SSH entry.'} Keys and headset access stay.</p>`;
  }

  const STYLE_TEXT = `
    .setup-dlg { width: min(620px, 94vw); max-height: calc(100dvh - 40px); overflow: auto; }
    .setup-dlg::backdrop { background: rgba(6, 11, 18, .72); backdrop-filter: blur(4px); }
    .sw-head { display: flex; align-items: flex-start; gap: 12px; margin-bottom: 14px; }
    .sw-head h2 { margin: 0; color: var(--bright, #fff); font-size: 20px; }
    .sw-head p { margin: 4px 0 0; }
    .sw-x { margin-left: auto; width: 32px; height: 32px; padding: 0; border-radius: 50%; flex: none;
            font-size: 20px; line-height: 1; display: inline-flex; align-items: center; justify-content: center; }
    .sw-step { background: rgba(14, 20, 27, .55); border: 1px solid rgba(255,255,255,.08);
               border-radius: 8px; padding: 14px 16px; margin-bottom: 12px; }
    .sw-step-head { display: flex; align-items: center; gap: 10px; margin-bottom: 10px; }
    .sw-step-head h3 { margin: 0; font-size: 15px; color: var(--bright, #fff); text-transform: none; letter-spacing: 0; }
    .sw-badge { width: 24px; height: 24px; border-radius: 50%; background: var(--blue, #1a9fff); color: #fff;
                font-size: 12.5px; font-weight: 700; display: inline-flex; align-items: center; justify-content: center; flex: none; }
    .sw-badge.done { background: var(--green, #59bf40); }
    .sw-discover-bar { display: flex; align-items: center; gap: 10px; margin-bottom: 10px; }
    .sw-cands { display: flex; flex-direction: column; gap: 6px; margin-bottom: 12px; }
    .sw-cand { display: flex; align-items: center; gap: 10px; width: 100%; text-align: left; padding: 9px 11px;
               background: rgba(103,112,123,.14); border: 1px solid rgba(255,255,255,.08); border-radius: 6px; cursor: pointer; }
    .sw-cand:hover { background: rgba(103,112,123,.26); }
    .sw-cand.sel { border-color: var(--blue, #1a9fff); background: rgba(26,159,255,.14); }
    .sw-cand-body { flex: 1; min-width: 0; display: flex; flex-direction: column; gap: 2px; }
    .sw-cand-top { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; color: var(--bright, #fff); }
    .sw-cand-pick { font-size: 12px; color: var(--link, #66c0f4); flex: none; }
    .sw-tag-ok { background: rgba(89,191,64,.22) !important; color: #b7f0a8 !important; }
    .sw-field { display: flex; flex-direction: column; gap: 5px; margin-top: 8px; }
    .sw-field input { width: 100%; }
    .sw-adv { margin-top: 10px; border-top: 1px solid rgba(255,255,255,.06); padding-top: 8px; }
    .sw-adv summary { cursor: pointer; color: var(--muted, #8f98a0); font-size: 13px; }
    .sw-adv-grid { display: grid; grid-template-columns: 1.2fr .7fr 1fr; gap: 10px; margin-top: 8px; }
    @media (max-width: 560px) { .sw-adv-grid { grid-template-columns: 1fr; } }
    .sw-status { margin-top: 10px; padding: 10px 12px; border-radius: 6px; font-size: 13px;
                 background: rgba(103,112,123,.16); border: 1px solid rgba(255,255,255,.08); color: var(--text, #dcdedf); }
    .sw-status.ok { background: rgba(89,191,64,.16); border-color: rgba(89,191,64,.45); color: #c7f3bc; }
    .sw-status.warn { background: rgba(217,162,58,.15); border-color: rgba(217,162,58,.45); color: #f6dca4; }
    .sw-status.err { background: rgba(217,65,38,.16); border-color: rgba(217,65,38,.45); color: #f7b8ae; }
    .sw-fallback { margin-top: 12px; padding-top: 10px; border-top: 1px solid rgba(255,255,255,.07);
                   display: flex; flex-wrap: wrap; align-items: center; gap: 10px; justify-content: space-between; }
    .sw-fallback button.highlight { border: 1px solid var(--link, #66c0f4); color: var(--bright, #fff); }
    .sw-review { margin: 10px 0 14px; overflow-wrap: anywhere; }
    .sw-review table { width: 100%; table-layout: fixed; border-collapse: collapse; }
    .sw-review caption { text-align: left; font-weight: 600; }
    .sw-review th, .sw-review td { text-align: left; vertical-align: top; padding: 5px 6px 5px 0; border-bottom: 1px solid #ffffff1a; }
    .sw-review summary { cursor: pointer; color: var(--link, #66c0f4); margin: 8px 0; }
    .sw-review pre { white-space: pre-wrap; margin: 4px 0 8px; }
    .sw-review p { margin: 8px 0 0; }
    .sw-foot { display: flex; align-items: center; justify-content: flex-end; gap: 10px; margin-top: 6px; }
  `;

  function dialogMarkup() {
    return `
      <div class="sw-head">
        <div>
          <h2 id="setupWizardTitle">Connect to your Steam Frame</h2>
          <p class="sub">Approve only a request you started. Approval gives this computer passwordless SSH access to your headset.</p>
          <details class="sub" style="margin-top:6px">
            <summary style="cursor:pointer">What stays after uninstall and how to revoke access</summary>
            Uninstalling the app leaves SSH settings and keys in place. Before uninstalling, remove each headset and select its unchanged SSH entry.
            Terminal setup can save the alias before approval and copy <code>id_ed25519_frame.pub</code> if you use a password.
            <strong>Devices → Remove</strong> forgets it here but does not revoke access.
            To revoke access, first keep another way to sign in. Remove only this computer’s matching public key from <code>~/.ssh/authorized_keys</code> on the headset (Devkit uses <code>~/.ssh/id_rsa_frame_devkit.pub</code>).
          </details>
        </div>
        <button type="button" id="setupCloseX" class="sw-x" aria-label="Close setup wizard">&times;</button>
      </div>

      <div class="sw-status warn" id="setupRecovery" hidden>
        <span id="setupRecoveryText"></span>
        <button type="button" class="small" id="setupDiscard">Forget attempt</button>
      </div>
      <section class="sw-step" aria-labelledby="setupStep1Title">
        <div class="sw-step-head">
          <span class="sw-badge" id="setupStep1Badge">1</span>
          <h3 id="setupStep1Title">Find your Steam Frame</h3>
          <span class="spacer"></span>
          <button type="button" class="small" id="setupRescanBtn">Rescan</button>
        </div>
        <div class="sw-discover-bar">
          <span class="sub" id="setupDiscoverMsg" role="status" aria-live="polite">Looking for your Steam Frame on this network…</span>
        </div>
        <div class="sw-cands" id="setupCandidates"></div>
        <label class="sw-field">
          <span>Headset IP address or host name</span>
          <input type="text" id="setupHost" maxlength="253" autocomplete="off" autocapitalize="none" spellcheck="false"
                 placeholder="e.g. 192.168.1.40 or frame.local">
        </label>
        <p class="sub" style="margin:6px 0 0">Find your IP in Steam Frame Quick Settings (<strong>Settings → Internet</strong>). Make sure your headset is awake and on the same Wi-Fi.</p>
        <details class="sw-adv" id="setupAdvanced">
          <summary>Advanced (alias, port &amp; user)</summary>
          <div class="sw-adv-grid">
            <label class="sw-field">
              <span>SSH alias</span>
              <input type="text" id="setupAlias" maxlength="64" value="frame" autocomplete="off" autocapitalize="none" spellcheck="false">
            </label>
            <label class="sw-field">
              <span>SSH port</span>
              <input type="text" id="setupPort" maxlength="5" value="22" inputmode="numeric" autocomplete="off">
            </label>
            <label class="sw-field">
              <span>User (optional)</span>
              <input type="text" id="setupUser" maxlength="64" placeholder="steamos (auto)" autocomplete="off" autocapitalize="none" spellcheck="false">
            </label>
          </div>
        </details>
      </section>

      <section class="sw-step" aria-labelledby="setupStep2Title">
        <div class="sw-step-head">
          <span class="sw-badge" id="setupStep2Badge">2</span>
          <h3 id="setupStep2Title">Review and pair</h3>
        </div>
        <p id="setupPairHelp" class="sub" style="margin:0 0 10px">On your Steam Frame, turn on <strong>Steam Settings → System → Enable Developer Mode</strong>, then open <strong>Steam Settings → Developer → Pair new host</strong>.</p>
        <div class="sw-review sub" id="setupReview" hidden></div>
        <div class="row" style="gap:10px; align-items:center">
          <button type="button" class="action" id="setupCheckKeyBtn" hidden>Check headset key…</button>
          <button type="button" class="action" id="setupPairBtn">Review changes</button>
          <button type="button" class="small" id="setupPairAgainBtn" hidden>Pair again</button>
          <button type="button" class="small" id="setupCancelPairBtn" hidden>Stop waiting</button>
        </div>
        <div class="sw-status" id="setupPairStatus" role="status" aria-live="polite" hidden></div>
        <div class="sw-fallback" id="setupFallback">
          <span class="sub">Devkit pairing isn't turned on?</span>
          <button type="button" class="small" id="setupTerminalBtn">Pair with SSH password in Terminal instead</button>
        </div>
      </section>

      <div class="sw-foot">
        <button type="button" class="small" id="setupDoneBtn">Later</button>
      </div>
    `;
  }

  function readStorage(storage, key) {
    try { return storage ? storage.getItem(key) : null; } catch { return null; }
  }

  function writeStorage(storage, key, val) {
    try {
      if (!storage) return;
      if (val === null) storage.removeItem(key);
      else storage.setItem(key, val);
    } catch {}
  }

  function mount({
    document,
    api,
    mobile = () => false,
    onPaired = () => {},
    onActivated = () => {},
    onCheckKey = () => {},
    onCloseKey = () => {},
    onLatePair = () => {},
    onTerminalFallback = () => {},
    sleep = ms => new Promise(resolve => setTimeout(resolve, ms)),
    now = () => Date.now(),
    storage = typeof sessionStorage !== 'undefined' ? sessionStorage : null,
  }) {
    const get = id => document.getElementById(id);

    if (document.head && !get('setupWizardStyle')) {
      const style = document.createElement('style');
      style.id = 'setupWizardStyle';
      style.textContent = STYLE_TEXT;
      document.head.appendChild(style);
    }

    let dlg = get('setupWizardDlg');
    if (!dlg) {
      dlg = document.createElement('dialog');
      dlg.id = 'setupWizardDlg';
      dlg.className = 'dlg setup-dlg';
      dlg.setAttribute('aria-labelledby', 'setupWizardTitle');
      document.body.appendChild(dlg);
    }
    dlg.innerHTML = dialogMarkup();

    const state = {
      open: false,
      discovering: false,
      discoverRunId: 0,
      candidates: [],
      pairing: false,
      reviewing: false,
      review: null,
      pending: null,
      refreshPending: false,
      pairRunId: 0,
      connection: null,
      get paired() { return !!state.connection; },
      fallbackRecommended: false,
      firstRunHandled: false,
      openedReason: 'manual',
    };

    function setPairStatus(text, tone = '') {
      const el = get('setupPairStatus');
      if (!el) return;
      if (!text) {
        el.hidden = true;
        el.textContent = '';
        el.className = 'sw-status';
        return;
      }
      el.hidden = false;
      el.textContent = text;
      el.className = 'sw-status' + (tone ? ' ' + tone : '');
    }

    function updateSteps() {
      const hostVal = get('setupHost').value.trim();
      const hostOk = validateHost(hostVal).ok;
      const b1 = get('setupStep1Badge');
      b1.classList.toggle('done', hostOk);
      b1.textContent = hostOk ? '✓' : '1';

      const phase = state.connection?.phase;
      const connected = phase === 'connected';
      const b2 = get('setupStep2Badge');
      b2.classList.toggle('done', connected);
      b2.textContent = connected ? '✓' : '2';
      get('setupStep2Title').textContent = state.paired ? 'Connect to your headset' : 'Review and pair';
      get('setupPairHelp').hidden = state.paired;
      get('setupReview').hidden = !state.review || state.paired;
      if (state.pending) {
        const { alias, host } = state.pending;
        get('setupRecoveryText').textContent = `Setup for ${alias} (${host}) didn’t finish. Access may already be approved. Check Devices or review and pair again. Forgetting this attempt keeps keys and access.`;
      }
      get('setupRecovery').hidden = !state.pending || state.paired || get('setupAlias').value !== state.pending.alias;
      get('setupDiscard').disabled = state.pairing;
      get('setupFallback').hidden = state.paired;
      for (const id of ['setupHost', 'setupAlias', 'setupPort', 'setupUser', 'setupTerminalBtn']) {
        get(id).disabled = state.pairing;
      }
      get('setupCheckKeyBtn').hidden = phase !== 'key';
      get('setupPairBtn').hidden = connected || phase === 'inactive' || phase === 'superseded';
      get('setupPairBtn').disabled = state.pairing || !hostVal || !!state.connection?.retrying;
      get('setupPairBtn').classList.toggle('action', phase !== 'key');
      get('setupPairBtn').textContent = state.pairing ? (state.reviewing ? 'Checking…' : 'Pairing…')
        : state.paired ? 'Retry connection' : state.review ? 'Pair with Headset' : 'Review changes';
      get('setupPairAgainBtn').hidden = phase !== 'denied' && phase !== 'superseded';
      get('setupCancelPairBtn').hidden = !state.pairing || state.reviewing;
      get('setupRescanBtn').disabled = state.discovering || state.pairing;
      get('setupTerminalBtn').classList.toggle('highlight', state.fallbackRecommended && !state.paired);
      get('setupDoneBtn').textContent = connected ? 'Done' : state.review ? 'Cancel' : 'Later';
      get('setupDoneBtn').classList.toggle('action', connected);
    }

    function showConnection(phase, message, tone = '') {
      if (state.connection.phase === phase && get('setupPairStatus').textContent === message) return;
      state.connection.phase = phase;
      setPairStatus(message, tone);
      updateSteps();
    }

    function connectionChanged(snapshot, read) {
      const target = state.connection;
      if (!target || !dlg.open || !snapshot?.device || target.generation == null || target.phase === 'superseded') return;
      if (snapshot.route_generation < target.generation) return;
      if (!target.id || snapshot.device.id !== target.id || snapshot.route_generation !== target.generation) {
        showConnection('inactive', `Paired. Select ${target.name} in Devices to connect to it.`, 'warn');
      } else if (snapshot.phase === 'failed' && snapshot.error?.hostkey) {
        const reason = snapshot.error.hostkey.state === 'missing' ? 'The saved key is missing.' : 'The headset’s key has changed.';
        showConnection('key', `${reason} Compare it with the key on your headset before trusting it.`, 'warn');
      } else if (snapshot.phase === 'failed' && snapshot.error?.auth === 'denied') {
        showConnection('denied', 'The headset didn’t accept this computer’s key. Open Steam Settings → Developer → Pair new host on the headset, then pair again.', 'warn');
      } else if (snapshot.phase === 'failed' || read === false) {
        const reason = snapshot.error?.message || 'No response from the headset.';
        showConnection('failed', `Paired, but not connected. ${reason} Wake your headset and check that it’s on the same network, then retry.`, 'warn');
      } else if (snapshot.phase === 'connected' &&
          ((snapshot.via?.host !== target.host && snapshot.via?.ip !== target.host) ||
           snapshot.device.port !== target.port || snapshot.device.user !== target.user)) {
        showConnection('failed', 'Connected at a different address. Check that your headset is awake and retry the connection.', 'warn');
      } else if (read !== undefined && (!snapshot.status_id || read?.status_id !== snapshot.status_id)) {
        showConnection('waiting', 'Paired. Could not confirm this connection yet. Retry the connection.', 'warn');
      } else if (snapshot.phase === 'connected' && read) {
        target.verifiedAttempt = snapshot.attempt;
        target.verifiedStatusId = read.status_id;
        showConnection('connected', `${target.name} is connected.`, 'ok');
      } else if (snapshot.phase !== 'connected' || target.phase !== 'connected' || target.verifiedAttempt !== snapshot.attempt ||
          target.verifiedStatusId !== snapshot.status_id) {
        showConnection('waiting', 'Paired. Waiting for your headset to respond…');
      }
    }

    function activated(target, generation) {
      target.generation = generation;
      showConnection('waiting', 'Paired. Waiting for your headset to respond…');
      onActivated(target.id, generation);
    }

    async function retryConnection() {
      const target = state.connection;
      if (!target || target.retrying || ['inactive', 'connected', 'superseded'].includes(target.phase)) return;
      target.retrying = true;
      showConnection('waiting', 'Paired. Retrying the connection…');
      try {
        const action = target.generation == null ? 'use' : 'retry';
        const result = await api('/api/devices', { action, id: target.id, pairing_id: target.pairingId ?? null });
        if (state.connection !== target || !dlg.open) return;
        if (result.status === 'superseded') {
          showConnection('superseded', result.message, 'warn');
        } else if (action === 'use') {
          if (result.active !== target.id || !Number.isSafeInteger(result.route_generation)) {
            showConnection('deferred', 'Headset saved, but not active. Check Devices and retry the connection.', 'warn');
            return;
          }
          activated(target, result.route_generation);
        }
      } catch (err) {
        if (state.connection === target && dlg.open && target.phase === 'waiting') {
          showConnection('failed', `Paired, but could not retry. ${err.message}`, 'warn');
        }
      } finally {
        target.retrying = false;
        if (state.connection === target && dlg.open) updateSteps();
      }
    }

    function renderCandidates() {
      const el = get('setupCandidates');
      el.innerHTML = candidateRows(state.candidates, get('setupHost').value);
      updateSteps();
    }

    function cancelDiscovery() {
      state.discoverRunId += 1;
      state.discovering = false;
    }

    async function discover() {
      const runId = ++state.discoverRunId;
      state.discovering = true;
      get('setupDiscoverMsg').textContent = 'Looking for your Steam Frame on this network…';
      updateSteps();
      const typedHost = get('setupHost').value.trim();
      const portCheck = validatePort(get('setupPort').value);
      const hostCheck = typedHost ? validateHost(typedHost) : null;
      const body = { port: portCheck.ok ? portCheck.port : 22 };
      if (hostCheck && hostCheck.ok) {
        body.host = hostCheck.host;
        if (hostCheck.embeddedPort != null) body.port = hostCheck.embeddedPort;
      }
      try {
        const res = await api('/api/setup/discover', body);
        if (runId !== state.discoverRunId) return res;
        state.candidates = Array.isArray(res.candidates) ? res.candidates : [];
        if (state.candidates.length) {
          const best = state.candidates[0];
          if (!get('setupHost').value.trim() && (best.host || best.ip)) {
            get('setupHost').value = best.host || best.ip;
            get('setupPort').value = String(best.port || 22);
          }
          get('setupDiscoverMsg').textContent = state.candidates.length === 1
            ? 'Found a Steam Frame on your network. Select it below or edit the IP.'
            : `Found ${state.candidates.length} candidates on your network.`;
        } else {
          get('setupDiscoverMsg').textContent = res.hint
            || 'No headset found automatically. Enter the IP from Steam Frame Quick Settings (Settings → Internet).';
        }
        renderCandidates();
        return res;
      } catch (err) {
        if (runId !== state.discoverRunId) return null;
        get('setupDiscoverMsg').textContent = err.message || 'Network discovery failed. Enter your headset IP below.';
        return null;
      } finally {
        if (runId === state.discoverRunId) {
          state.discovering = false;
          updateSteps();
        }
      }
    }

    function cancelPairing(silent = false) {
      if (!state.pairing) return;
      state.pairing = false;
      if (!silent) setPairStatus('Stopped waiting. Decline any pending request on the headset. An approval can still save this computer’s key on the headset.', 'warn');
      updateSteps();
    }

    function stoppedResult(runId, host, result) {
      let message;
      if (result?.status === 'approved') message = 'Access was approved on the headset. This pairing was not saved here. Stopping the wait did not revoke access.';
      else if (result?.ok) message = 'Pairing was approved. The headset was saved in Devices. Stopping the wait did not revoke access.';
      else if (result?.status === 'superseded') message = 'Access was approved, but a newer setup or selection took priority. Check Devices for saved headsets.';
      else if (result?.status === 'refused') message = 'The headset refused this request. No pairing was saved.';
      else message = 'Frame Control could not confirm pairing. Decline any pending request on the headset and check Devices.';
      const text = `${host}: ${message}`;
      if (dlg.open && state.pairRunId === runId) setPairStatus(text, 'warn');
      else onLatePair(text);
      return { ok: false, stopped: true };
    }

    async function pair(preview = false) {
      const hostCheck = validateHost(get('setupHost').value);
      if (!hostCheck.ok) {
        setPairStatus(hostCheck.error, 'err');
        get('setupHost').focus?.();
        return { ok: false, error: hostCheck.error };
      }
      const aliasCheck = validateAlias(get('setupAlias').value);
      if (!aliasCheck.ok) {
        setPairStatus(aliasCheck.error, 'err');
        get('setupAdvanced').open = true;
        get('setupAlias').focus?.();
        return { ok: false, error: aliasCheck.error };
      }
      let effectivePort = hostCheck.embeddedPort;
      if (effectivePort == null) {
        const portCheck = validatePort(get('setupPort').value);
        if (!portCheck.ok) {
          setPairStatus(portCheck.error, 'err');
          get('setupAdvanced').open = true;
          get('setupPort').focus?.();
          return { ok: false, error: portCheck.error };
        }
        effectivePort = portCheck.port;
      }
      const userVal = get('setupUser').value.trim();

      const runId = ++state.pairRunId;
      state.pairing = true;
      state.reviewing = preview;
      let review = state.review;
      state.review = null;
      state.connection = null;
      state.fallbackRecommended = false;
      setPairStatus(`Contacting Devkit service on ${hostCheck.host}…`);
      updateSteps();

      const deadline = now() + MAX_POLL_MS;
      try {
        while (state.pairing && runId === state.pairRunId) {
          const payload = {
            host: hostCheck.host,
            alias: aliasCheck.alias,
            port: effectivePort,
            ...(userVal ? { user: userVal } : {}),
            wait_for_pairing_mode: false,
            defer_activation: true,
            ...(preview ? { action: 'preview' } : review ? { review } : {}),
          };
          if (review && !preview) state.refreshPending = true;
          let res = await api('/api/setup/pair-devkit', payload);
          if (preview) {
            if (!state.pairing || !dlg.open || runId !== state.pairRunId) return;
            state.pairing = false;
            if (!res.review) {
              setPairStatus(res.error || 'Could not preview setup. Check the address and try again.', 'err');
            } else {
              get('setupReview').innerHTML = reviewMarkup(res.review);
              state.review = res.review;
              setPairStatus('');
            }
            updateSteps();
            if (state.review) get('setupReview').scrollIntoView?.({ block: 'start' });
            return res;
          }
          if (!state.pairing || !dlg.open || runId !== state.pairRunId) return stoppedResult(runId, hostCheck.host, res);
          if ('interrupted' in res) state.pending = res.interrupted;
          if (res.status === 'approved') {
            get('setupCancelPairBtn').hidden = true;
            setPairStatus('Approved. Saving this headset…');
            res = await api('/api/setup/pair-devkit', { approval: res.approval });
            if (!state.pairing || !dlg.open || runId !== state.pairRunId) return stoppedResult(runId, hostCheck.host, res);
          }

          if (res.ok) {
            state.pairing = false;
            state.pending = null;
            state.refreshPending = false;
            state.connection = { id: res.device?.id, name: res.device?.name || 'Steam Frame',
              pairingId: res.pairing_id, host: res.host || hostCheck.host, port: res.port, user: res.user };
            state.fallbackRecommended = false;
            writeStorage(storage, DISMISSED_KEY, null);
            if (Number.isSafeInteger(res.route_generation)) {
              activated(state.connection, res.route_generation);
            } else {
              showConnection('deferred', 'Headset saved. Wait for the current task to finish, then retry the connection.', 'warn');
            }
            await onPaired(res);
            return res;
          }

          if (res.status === 'waiting_for_pairing_mode') {
            review = res.review || review;
            const leftSec = Math.max(0, Math.ceil((deadline - now()) / 1000));
            if (leftSec <= 0) {
              state.pairing = false;
              state.fallbackRecommended = true;
              setPairStatus('Timed out waiting for Pair new host mode on the headset. Try again or pair with SSH password in Terminal.', 'warn');
              updateSteps();
              return res;
            }
            setPairStatus(
              `Approve pairing on your headset… Open Steam Settings → Developer → Pair new host (${leftSec}s left).`,
              'warn',
            );
            await sleep(Number(res.retry_after_ms) || 2500);
            continue;
          }

          state.pairing = false;
          state.fallbackRecommended = res.fallback_recommended !== false;
          setPairStatus(res.error || 'Devkit pairing did not complete. Try again or use Terminal setup below.', 'err');
          updateSteps();
          return res;
        }
        return { ok: false, stopped: true };
      } catch (err) {
        if (preview && (!state.pairing || !dlg.open || runId !== state.pairRunId)) return;
        if (runId === state.pairRunId && state.paired) {
          showConnection('failed', `Paired, but the connection check failed. ${err.message}`, 'warn');
          return { ok: false, error: err.message };
        }
        if (!state.pairing || !dlg.open || runId !== state.pairRunId) return stoppedResult(runId, hostCheck.host);
        state.pairing = false;
        state.fallbackRecommended = true;
        setPairStatus(err.message || 'Pairing failed. Try again or use Terminal setup below.', 'err');
        updateSteps();
        return { ok: false, error: err.message };
      }
    }

    async function open(opts = {}) {
      if (mobile()) return false;
      const reason = opts.reason || 'manual';
      if (reason === 'first-run') {
        if (state.firstRunHandled || state.open || readStorage(storage, DISMISSED_KEY) === '1') return false;
        state.firstRunHandled = true;
      }
      cancelDiscovery();
      cancelPairing(true);
      if (state.connection) onCloseKey();
      state.pairRunId += 1;
      state.openedReason = reason;
      state.review = null;
      if (state.refreshPending || (reason !== 'first-run' && !opts.host && !opts.isNew)) {
        const opening = state.pairRunId;
        try {
          const status = await api('/api/setup/status');
          if (opening === state.pairRunId) state.pending = status.interrupted || null;
        } catch { /* Manual setup remains available if status failed. */ }
        if (opening !== state.pairRunId) return false;
      }
      if (state.pending) {
        const { alias, host, port, user } = state.pending;
        if (!opts.host && !opts.isNew && (!opts.alias || opts.alias === alias)) {
          opts = { ...opts, host, alias, port, user, autoDiscover: false };
        }
      }
      state.connection = null;
      state.fallbackRecommended = false;
      state.candidates = [];
      setPairStatus('');

      get('setupHost').value = '';
      get('setupAlias').value = 'frame';
      get('setupPort').value = '22';
      get('setupUser').value = '';
      get('setupAdvanced').open = false;
      get('setupCandidates').innerHTML = '';
      get('setupDiscoverMsg').textContent = opts.autoDiscover !== false
        ? 'Looking for your Steam Frame on this network…'
        : 'Click Rescan or enter your headset IP below.';

      if (opts.alias) get('setupAlias').value = opts.alias;
      if (opts.host !== undefined) get('setupHost').value = opts.host || '';
      if (opts.port) get('setupPort').value = String(opts.port);
      if (opts.user !== undefined) get('setupUser').value = opts.user || '';
      if (opts.isNew) get('setupAdvanced').open = true;

      state.open = true;
      if (!dlg.open) dlg.showModal();
      updateSteps();
      if (opts.autoDiscover !== false) discover();
      return true;
    }

    function close() {
      cancelDiscovery();
      cancelPairing(true);
      if (state.openedReason === 'first-run' && !state.paired) {
        writeStorage(storage, DISMISSED_KEY, '1');
      }
      state.open = false;
      state.pairRunId += 1;
      if (dlg.open) dlg.close();
    }

    let firstRunPromise = null;
    async function checkFirstRun() {
      if (mobile() || state.firstRunHandled) return null;
      if (readStorage(storage, DISMISSED_KEY) === '1') {
        state.firstRunHandled = true;
        return null;
      }
      if (firstRunPromise) return firstRunPromise;
      firstRunPromise = (async () => {
        try {
          const status = await api('/api/setup/status');
          state.pending = status?.interrupted || null;
          if (status && !status.local && (status.needs_setup || state.pending) && !state.firstRunHandled) {
            await open({ reason: 'first-run', alias: state.pending?.alias || status.active_alias || 'frame' });
          } else {
            state.firstRunHandled = true;
          }
          return status;
        } catch {
          return null;
        } finally {
          firstRunPromise = null;
        }
      })();
      return firstRunPromise;
    }

    get('setupCloseX').onclick = close;
    get('setupDoneBtn').onclick = close;
    get('setupRescanBtn').onclick = discover;
    get('setupPairBtn').onclick = () => state.paired ? retryConnection() : pair(!state.review);
    get('setupPairAgainBtn').onclick = () => pair(true);
    get('setupDiscard').onclick = async () => {
      const pending = state.pending;
      const runId = state.pairRunId;
      try {
        const result = await api('/api/setup/pair-devkit', { action: 'dismiss', attempt_id: pending.attempt_id });
        if (pending !== state.pending || state.pairing || runId !== state.pairRunId) return;
        if (!result.ok || result.interrupted) {
          state.pending = result.interrupted || pending;
          setPairStatus('The saved attempt changed. Review it before trying again.', 'warn');
          updateSteps();
          return;
        }
        state.pending = null;
        state.refreshPending = false;
        get('setupHost').value = '';
        get('setupAlias').value = 'frame';
        get('setupPort').value = '22';
        get('setupUser').value = '';
        targetChanged();
      } catch (err) { setPairStatus(err.message, 'err'); }
    };
    get('setupCheckKeyBtn').onclick = () => onCheckKey(state.connection.id);
    get('setupCancelPairBtn').onclick = () => cancelPairing(false);
    function targetChanged() {
      state.review = null;
      if (state.connection) onCloseKey();
      cancelPairing(true);
      state.pairRunId += 1;
      state.connection = null;
      state.fallbackRecommended = false;
      setPairStatus('');
      renderCandidates();
    }
    for (const id of ['setupHost', 'setupAlias', 'setupPort', 'setupUser']) get(id).oninput = targetChanged;
    get('setupHost').onkeydown = e => {
      if (e.key === 'Enter' && !state.pairing && get('setupHost').value.trim()) {
        e.preventDefault();
        get('setupPairBtn').click();
      }
    };
    get('setupCandidates').onclick = event => {
      const btn = event.target?.closest?.('[data-sw-host]');
      if (!btn || state.pairing) return;
      get('setupHost').value = btn.dataset.swHost || '';
      get('setupPort').value = btn.dataset.swPort || '22';
      targetChanged();
    };
    get('setupTerminalBtn').onclick = async () => {
      const aliasCheck = validateAlias(get('setupAlias').value);
      if (!aliasCheck.ok) {
        setPairStatus(aliasCheck.error, 'err');
        get('setupAdvanced').open = true;
        return;
      }
      const hostRaw = get('setupHost').value.trim();
      const portCheck = validatePort(get('setupPort').value);
      let hostArg = '';
      let effectivePort = portCheck.ok ? portCheck.port : 22;
      if (hostRaw) {
        const hostCheck = validateHost(hostRaw);
        if (!hostCheck.ok) {
          setPairStatus(hostCheck.error, 'err');
          return;
        }
        hostArg = hostCheck.host;
        if (hostCheck.embeddedPort != null) effectivePort = hostCheck.embeddedPort;
        if (effectivePort !== 22 && !hostArg.includes(':')) {
          hostArg = `${hostArg}:${effectivePort}`;
        }
      }
      cancelPairing(true);
      state.review = null;
      updateSteps();
      state.pairRunId += 1;
      try {
        const res = await onTerminalFallback({
          alias: aliasCheck.alias,
          host: hostArg || undefined,
          port: effectivePort,
        });
        if (res) {
          const msg = (typeof res === 'object' && res.message)
            || `Opened Terminal setup for '${aliasCheck.alias}'. Follow the prompt in the Terminal window.`;
          setPairStatus(msg, 'ok');
        } else {
          setPairStatus('Could not open Terminal setup.', 'err');
        }
      } catch (err) {
        setPairStatus(err.message || 'Could not open Terminal setup.', 'err');
      }
    };
    dlg.addEventListener?.('close', () => {
      if (dlg.open) return;
      if (state.connection) onCloseKey();
      cancelDiscovery();
      cancelPairing(true);
      if (state.openedReason === 'first-run' && !state.paired) {
        writeStorage(storage, DISMISSED_KEY, '1');
      }
      state.open = false;
    });

    return { open, close, discover, pair, cancelPairing, checkFirstRun, connectionChanged, state };
  }

  return { mount, validateAlias, validatePort, validateHost, candidateRows, DISMISSED_KEY };
});
