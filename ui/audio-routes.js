/* Snapshots live only in the mounted Control Center. */
(function (root, factory) {
  if (typeof module === 'object' && module.exports) module.exports = factory();
  else root.FrameAudioRoutes = factory();
})(typeof window === 'object' ? window : globalThis, function () {
  'use strict';
  const markup = `
    <div class="cc-audio-actions">
      <button class="action small" type="button" id="ccBefore">Take before</button>
      <button class="small" type="button" id="ccAfter" disabled>Compare after</button>
      <button class="small" type="button" id="ccClearRoutes" disabled>Reset</button>
    </div>
    <p class="cc-note" id="ccRouteStatus" role="status"></p>
    <div id="ccRoutes"></div>
    <p class="cc-note">Meters show the highest channel’s volume or gain setting. They can’t confirm audible sound or speech. This check never opens the mic or records audio.</p>`;

  function difference(old, current) {
    if (!old) return 'Added';
    if (!current) return 'Removed';
    const changes = [];
    for (const [key, name] of Object.entries({level:'level', muted:'mute', state:'state', port:'port', apps:'app routes'})) {
      if (old[key] == null || current[key] == null) continue;
      if (JSON.stringify(old[key]) !== JSON.stringify(current[key])) changes.push(name);
    }
    return changes.length ? 'Changed · ' + changes.join(', ') : '';
  }

  function mount({get, api, getContext, esc}) {
    const beforeButton = get('ccBefore'), afterButton = get('ccAfter'), clear = get('ccClearRoutes');
    const status = get('ccRouteStatus'), results = get('ccRoutes');
    let before, owner, sequence = 0;

    function reading(device, side, direction, isDefault) {
      const {level, muted, state, port, apps} = device;
      const setting = direction === 'input' ? 'gain' : 'volume';
      const meter = !Number.isFinite(level) || level < 0 ? 'Unknown ' + setting :
        `<meter min="0" max="${Math.max(100,level)}" value="${level}" aria-label="${side} ${direction} ${setting}"></meter> ${level}%`;
      const mute = typeof muted !== 'boolean' ? 'mute unknown' : muted ? 'muted' : 'unmuted';
      const routes = apps == null ? 'Apps unknown' : apps.length ? esc(apps.join(', ')) : 'No app streams';
      return `<div class="route-reading"><b>${side}</b><div>${meter} · ${mute}
        <small>${isDefault ? 'Default · ' : ''}${esc(state || 'State unknown')} · ${esc(port || 'Port unknown')}</small>
        <small>${routes}</small></div></div>`;
    }

    function renderDirection(key, after) {
      const title = key === 'output' ? 'Output' : 'Input';
      const first = before[key], last = after?.[key];
      const a = new Map(first?.devices.map(d => [d.id, d]));
      const b = new Map(last?.devices.map(d => [d.id, d]));
      const ids = new Set([last?.default, first?.default, ...b.keys(), ...a.keys()]);
      // Count each displayed endpoint once, including devices that disappeared.
      const labelCounts = new Map();
      for (const {label} of new Map([...a, ...b]).values()) {
        labelCounts.set(label, (labelCounts.get(label) || 0) + 1);
      }
      const notes = [];
      if (!first) notes.push('Before unknown');
      if (after && !last) notes.push('After unknown');
      if (first && !first.devices.length) notes.push('Before · none reported');
      if (last && !last.devices.length) notes.push('After · none reported');
      if (first?.devices.length && !first.default) notes.push('Before default unknown');
      if (last?.devices.length && !last.default) notes.push('After default unknown');
      if (first?.default && last?.default) notes.push(first.default === last.default ? 'Same default' : 'Default changed');
      const rows = [];
      for (const id of ids) {
        if (!id) continue;
        const old = a.get(id), current = b.get(id), device = current || old;
        const change = first && last ? difference(old, current) : '';
        const identity = labelCounts.get(device.label) > 1 ? ` (${esc(id)})` : '';
        const label = esc(device.label) + identity + (device.monitor ? ' (playback monitor)' : '');
        const row = `<div class="route-endpoint"><strong>${label}</strong>
          ${change ? `<em>${change}</em>` : ''}
          ${old ? reading(old, 'Before', key, first.default === id) : ''}
          ${current ? reading(current, 'After', key, last.default === id) : ''}</div>`;
        const prominent = change || id === first?.default || id === last?.default || old?.apps?.length || current?.apps?.length;
        rows.push(prominent ? row : `<details><summary>${label}</summary>${row}</details>`);
      }
      return `<section class="route-group"><h3>${title}</h3><span>${notes.join(' · ')}</span>${rows.join('')}</section>`;
    }

    function render(after) {
      results.innerHTML = before ? renderDirection('output', after) + renderDirection('input', after) : '';
    }
    function ready(message) {
      beforeButton.disabled = false;
      afterButton.disabled = clear.disabled = !before;
      status.textContent = message;
    }
    function reset(keepDevice = false) {
      sequence++;
      if (!keepDevice || !owner || owner !== getContext().device) {
        before = null;
        owner = null;
      }
      render();
      ready(before ? `Before ${before.time} · Compare again after reconnecting.` : '');
    }
    async function check(compare) {
      if (beforeButton.disabled || (compare && !before)) return;
      const {device, generation} = getContext();
      if (before && owner !== device) return reset();
      const request = ++sequence;
      beforeButton.disabled = afterButton.disabled = true;
      clear.disabled = false;
      render();
      status.textContent = 'Reading audio routes…';
      const stale = () => request !== sequence || generation !== getContext().generation || device !== getContext().device;
      try {
        const data = await api('/api/audio-routes', undefined, device);
        if (stale()) return;
        if (!data.input && !data.output) {
          ready('Input and output unknown. Check the Frame audio service and retry.' + (before ? ' Before kept.' : ''));
          return;
        }
        const time = new Date().toLocaleTimeString();
        if (!compare) {
          before = {...data, time};
          owner = device;
        }
        render(compare ? data : null);
        ready(`Before ${before.time}` + (compare ? ` · After ${time}` : ' · Ready to compare.'));
      } catch {
        if (!stale()) ready('Couldn’t read routes. Reconnect and retry.' + (before ? ' Before kept.' : ''));
      } finally {
        if (request === sequence && stale()) reset(true);
      }
    }
    beforeButton.onclick = () => check(false);
    afterButton.onclick = () => check(true);
    clear.onclick = () => reset();
    return {reset};
  }
  return {markup, mount};
});
