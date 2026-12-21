// A snapshot on demand, including while the selected headset is unreachable.
(function (root, factory) {
  if (typeof module === 'object' && module.exports) module.exports = factory();
  else root.FrameChargeHistory = factory();
})(globalThis, function () {
  'use strict';
  const when = at => new Date(at * 1000).toLocaleString();
  const charge = row => Number.isFinite(row.percent) ? `${row.percent}%` : 'Charge unavailable';
  const reading = row => `${charge(row)} · ${row.status || 'State unavailable'}`;
  const names = {poweroff:'Shutdown', suspend:'Sleep', reboot:'Restart'};
  const outcomes = {
    terminal:'requested · terminal opened for confirmation',
    submitted:'requested · command submitted',
    accepted:'command returned success',
    failed:'command failed',
    timeout:'command timed out · outcome unknown',
  };

  function describe(row) {
    if (row.request) return ['request', `${names[row.request]} ${outcomes[row.outcome]}`, when(row.at)];
    if (!row.before) return ['reading', reading(row), when(row.at)];
    const observation = row.reboot ? 'New boot observed'
      : row.sleeps > 0 ? `Sleep and resume observed × ${row.sleeps}`
      : row.sleeps === 0 ? 'No increase in suspend count' : 'Sleep status unknown';
    const interval = `${when(row.before.at)} → ${when(row.at)}`;
    return ['gap', `Gap · ${charge(row.before)} → ${reading(row)}`,
      `${observation} · ${interval}${row.clockChanged ? ' · Clock changed' : ''}`];
  }

  function mount({document, api, $, closeDevPop, host, name}) {
    const dialog = $('chargeDialog'), list = $('chargeEvents'), latest = $('chargeLatest');
    const clear = $('chargeClear'), reload = $('chargeReload');
    let sequence = 0;
    async function load(action) {
      const current = ++sequence;
      clear.disabled = reload.disabled = true;
      list.replaceChildren();
      latest.textContent = 'Reading local history…';
      $('chargeShutdown').textContent = '';
      try {
        const data = await api('/api/charge-history', {action});
        if (!dialog.open || current !== sequence) return;
        const events = data.events.slice().reverse();
        const last = data.last;
        latest.textContent = last ? `Last seen · ${reading(last)} · ${when(last.at)}` : 'No charge readings saved yet.';
        if (data.gap) latest.textContent += ' · Gap since this reading';
        if (data.unsaved) latest.textContent += ' · Recent history could not be saved';
        const shutdown = events.find(e => e.request === 'poweroff' && ['terminal','submitted'].includes(e.outcome));
        $('chargeShutdown').textContent = shutdown ? `Last shutdown request here · ${when(shutdown.at)}`
          : 'No shutdown request from Frame Control in this history.';
        for (const event of events) {
          const [kind, title, detail] = describe(event);
          const item = document.createElement('li'), note = document.createElement('small');
          item.className = kind;
          item.textContent = title;
          note.textContent = detail;
          item.append(note);
          list.append(item);
        }
        clear.disabled = !last && !events.length;
      } catch (error) {
        if (current !== sequence) return;
        if (error.stale) return dialog.close();
        latest.textContent = error.message;
        clear.disabled = false;
      } finally {
        if (current === sequence) reload.disabled = false;
      }
    }
    document.addEventListener('click', event => {
      if (!event.target.closest('[data-charge-history]')) return;
      closeDevPop();
      $('chargeScope').textContent = `${name()} · Last 100 changes stored on ${host.mobile ? 'this Frame' : 'this computer'}.`;
      dialog.showModal();
      load('read');
    });
    $('chargeClose').onclick = () => dialog.close();
    reload.onclick = () => load('read');
    clear.onclick = () => {
      if (confirm('Clear local charge and sleep history for this headset? New readings will still be saved.')) load('clear');
    };
  }
  return {describe, mount};
});
