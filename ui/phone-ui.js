// Frame Control phone notifications card (Tools → Phone notifications).
//
// Turns the on-Frame worker (ui/frame_phone.py, through /api/phone) on and off,
// lists phones asking to pair (approve after comparing the key) and paired
// phones. Polls every 3 s, only while the card is open and the Frame is online:
// a KDE Connect pairing request expires after about 30 s. Everything a phone
// names (its name, id, key) is escaped before it reaches the page.
(function (root, factory) {
  if (typeof module === 'object' && module.exports) module.exports = factory();
  else root.FramePhoneUI = factory();
})(typeof window === 'object' ? window : globalThis, function () {
  'use strict';
  const POLL_MS = 3000;

  function esc(value) {
    return String(value ?? '').replace(/[&<>"']/g, ch => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[ch]);
  }

  function statusText(s) {
    if (!s.enabled) return "Off. Turn on to pair an Android phone.";
    const parts = [s.worker ? "On." : "Starting…"];
    const phones = s.phones || [];
    if (!s.daemon) {
      parts.push("Waiting for KDE Connect on the Frame. Frame Control retries automatically.");
    } else if (!phones.length && s.name) {
      parts.push(`In the KDE Connect app on your phone, pair with “${s.name}”.`);
    } else {
      if (s.name) parts.push(`KDE Connect name: ${s.name}.`);
      if (phones.some(p => !p.reachable)) {
        parts.push("Check Wi-Fi and open KDE Connect on the disconnected phone. If it drops out when locked, check Android’s battery restrictions for KDE Connect.");
      }
      if (phones.some(p => p.reachable)) {
        parts.push("Missing alerts? Check KDE Connect’s notification access on Android. Call alerts also need Phone permission.");
      }
    }
    return parts.join(" ");
  }

  function requestsHtml(s) {
    const asks = (s.enabled && s.pairingRequests) || [];
    if (!asks.length) return '';
    return '<h3>Pairing requests</h3><p class="hint">Approve only if the key matches the one your phone shows.</p>'
      + asks.map(r => `<div class="item"><div class="grow"><div class="t">${esc(r.name)}</div>`
        + `<div class="s">Key: ${esc(r.key)}</div></div>`
        + `<button class="small action" data-phone-action="accept" data-device="${esc(r.id)}" data-key="${esc(r.key)}"${/^[\da-f]{8}$/i.test(r.key) ? '' : ' disabled'}>Approve</button>`
        + `<button class="small" data-phone-action="reject" data-device="${esc(r.id)}">Reject</button></div>`).join('');
  }

  function phonesHtml(s) {
    if (!s.enabled || s.daemon === false) return '';
    const phones = s.phones || [];
    if (!phones.length) return '<div class="sub">No paired phones yet.</div>';
    return '<h3>Paired phones</h3>' + phones.map(p => `<div class="item"><div class="grow"><div class="t">${esc(p.name)}</div>`
      + `<div class="s">${p.reachable ? 'Connected' : 'Not connected'}</div></div>`
      + `<button class="small" data-phone-action="ring" data-device="${esc(p.id)}"${p.reachable ? '' : ' disabled'}>Find my phone</button>`
      + `<button class="small" data-phone-action="unpair" data-device="${esc(p.id)}"${p.reachable ? ''
        : ' disabled title="Connect the phone first: KDE Connect on the Frame can hang unpairing a phone that\'s away"'}>Unpair</button></div>`).join('');
  }

  function mount(deps) {
    const { document, api, online, location } = deps;
    const setTimer = deps.setTimer || setTimeout;
    const clearTimer = deps.clearTimer || clearTimeout;
    const $ = id => document.getElementById(id);
    let last = null, timer = null, busy = false, sequence = 0, pendingPrivacy = null;

    function showError(message) {
      $('phoneError').hidden = !message;
      $('phoneError').textContent = message || '';
    }

    function show(s) {
      if (!online()) return unavailable();
      last = s;
      $('phoneToggle').disabled = $('phonePrivacy').disabled = false;
      $('phoneToggle').textContent = s.enabled ? 'Turn off' : 'Turn on';
      if (s.enabled) pendingPrivacy = null;
      $('phonePrivacy').value = pendingPrivacy || (s.privacy === 'app' ? 'app' : 'full');
      $('phoneStatus').textContent = statusText(s);
      $('phoneCounts').hidden = !s.enabled;
      $('phoneCounts').textContent = `Shown ${s.shown || 0}, skipped ${s.skipped || 0}.`
        + (s.restarts ? ` KDE Connect restarts: ${s.restarts}.` : '');
      showError(s.enabled && s.error);
      $('phoneRequests').innerHTML = requestsHtml(s);
      $('phonePhones').innerHTML = phonesHtml(s);
      $('phoneTest').disabled = !s.enabled;
    }

    function unavailable(e) {
      last = null;
      $('phoneStatus').textContent = e && !e.offline ? 'Could not check phone status. Retrying…' : 'Waiting for the Frame…';
      $('phoneCounts').hidden = true;
      $('phoneRequests').innerHTML = $('phonePhones').innerHTML = '';
      $('phoneToggle').disabled = $('phonePrivacy').disabled = $('phoneTest').disabled = true;
      showError(e && !e.offline && e.message);
    }

    async function run(body) {
      if (busy || !last) return;
      ++sequence;
      busy = true;
      const controls = [...document.querySelectorAll('#phone button, #phone select')];
      const previous = controls.map(el => el.disabled);
      controls.forEach(el => { el.disabled = true; });
      let result, error;
      try {
        result = await api('/api/phone', body);
      } catch (e) {
        error = e;
      } finally {
        busy = false;
        controls.forEach((el, i) => { el.disabled = previous[i]; });
      }
      if (error && (error.offline || error.stale)) return unavailable();
      show(result || last);
      if (error) showError(error.message);
    }

    const open = () => location.hash === '#phone';

    async function tick() {
      timer = null;
      if (!open()) return;
      if (!busy && !online()) {
        ++sequence;
        unavailable();
      } else if (!busy) {
        const mine = ++sequence;
        try {
          const state = await api('/api/phone', { action: 'status' });
          if (mine === sequence && open()) show(state);
        } catch (e) {
          if (mine === sequence && open()) unavailable(e);
        }
      }
      if (open() && !timer) timer = setTimer(tick, POLL_MS);
    }

    function refresh() {
      if (timer) clearTimer(timer);
      timer = null;
      return tick();
    }

    $('phoneToggle').addEventListener('click', () => run(last && last.enabled
      ? { action: 'disable' } : { action: 'enable', privacy: $('phonePrivacy').value }));
    $('phonePrivacy').addEventListener('change', () => {
      if (last && last.enabled) run({ action: 'options', privacy: $('phonePrivacy').value });
      else pendingPrivacy = $('phonePrivacy').value;
    });
    $('phoneTest').addEventListener('click', () => run({ action: 'test' }));
    for (const id of ['phoneRequests', 'phonePhones']) {
      $(id).addEventListener('click', e => {
        const button = e.target.closest('button[data-phone-action]');
        if (button && !button.disabled) {
          const { phoneAction: action, device, key } = button.dataset;
          return run({ action, device, ...(action === 'accept' ? { key } : {}) });
        }
      });
    }
    return { refresh, state: () => last };
  }

  return { mount, statusText, requestsHtml, phonesHtml, esc, POLL_MS };
});
