// Stay inside the existing SteamVR panel. Only the wearer chooses where it docks.
(() => {
  const panel = byId('glance'), open = byId('glanceOpen'), close = byId('glanceClose');
  const note = byId('glanceNote'), hint = note.textContent;
  const down = byId('glanceDown'), up = byId('glanceUp'), mute = byId('glanceMute');
  const states = ['Charging', 'Discharging', 'Full', 'Not charging'];
  const interval = 3000, maxAge = 6000;
  let next, expiry, request, audio, sampledAt;

  function show(sample) {
    const battery = sample?.battery, percent = battery?.percent, volume = sample?.volume;
    byId('glanceCharge').textContent = Number.isInteger(percent) && percent >= 0 && percent <= 100
      ? percent + '%' : '—';
    byId('glancePower').textContent = states.includes(battery?.status) ? battery.status : 'Unavailable';
    audio = Number.isFinite(volume?.level) && volume.level >= 0 && typeof volume.muted === 'boolean'
      ? volume : null;
    byId('glanceLevel').textContent = audio ? Math.round(audio.level * 100) + '%' : '—';
    byId('glanceSound').textContent = !audio ? 'Unavailable' : audio.muted ? 'Muted' : 'Unmuted';
    mute.textContent = audio?.muted ? 'Unmute' : 'Mute';
    mute.disabled = !audio;
    down.disabled = !audio || audio.level <= 0 || audio.level > 1;
    up.disabled = !audio || audio.level >= 1;
  }

  function stop() {
    clearTimeout(next);
    clearTimeout(expiry);
    request?.abort();
    request = null;
    show(null);
    note.textContent = hint;
  }

  async function refresh(change) {
    if (panel.hidden || document.hidden) return;
    clearTimeout(next);
    request?.abort();
    const current = request = new AbortController();
    const timeout = setTimeout(() => current.abort(), interval);
    let message = hint;
    try {
      if (change) {
        down.disabled = up.disabled = mute.disabled = true;
        note.textContent = 'Updating output…';
        await api('/api/volume', change, current.signal);
        if (current !== request || current.signal.aborted) return;
      }
      const started = Date.now();
      const sample = await api('/api/headset/glance', undefined, current.signal);
      if (current !== request) return;
      const age = Date.now() - started;
      if (current.signal.aborted || age < 0 || age >= maxAge) throw Error('Stale reading');
      sampledAt = started;
      clearTimeout(expiry);
      expiry = setTimeout(() => show(null), maxAge - age);
      show(sample);
    } catch {
      if (current !== request) return;
      show(null);
      message = change ? 'Output change unconfirmed' : 'Readings unavailable';
    } finally {
      clearTimeout(timeout);
      if (current === request) {
        note.textContent = message;
        request = null;
        next = setTimeout(() => refresh(), interval);
      }
    }
  }

  function adjust(step) {
    if (!audio || panel.hidden || document.hidden) return;
    const age = Date.now() - sampledAt;
    if (age < 0 || age >= maxAge) {
      show(null);
      return refresh();
    }
    return refresh(step === 0 ? {muted: !audio.muted}
      : {level: Math.max(0, Math.min(100, Math.round(audio.level * 100) + step)) / 100});
  }

  down.onclick = () => adjust(-5);
  up.onclick = () => adjust(5);
  mute.onclick = () => adjust(0);
  open.hidden = false;
  open.onclick = () => {
    panel.hidden = false;
    close.focus();
    refresh();
  };
  close.onclick = () => {
    stop();
    panel.hidden = true;
    open.focus();
  };
  window.addEventListener('keydown', event => {
    if (event.key === 'Escape' && !panel.hidden) close.click();
  });
  document.addEventListener('visibilitychange', () => {
    if (document.hidden) stop();
    else if (!panel.hidden) refresh();
  });
  window.addEventListener('pagehide', () => {
    stop();
    panel.hidden = true;
  });
})();
