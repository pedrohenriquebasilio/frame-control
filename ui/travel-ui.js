/* Travel mode card: one switch for SteamVR's own vehicle tracking (docs/travel-mode.md).
 * Uses the shared page's guarded api()/act(). Shared by desktop, iPhone and Android. */
(function (root, factory) {
  if (typeof module === 'object' && module.exports) module.exports = factory();
  else root.FrameTravelUI = factory();
})(typeof window === 'object' ? window : globalThis, function () {
  'use strict';

  // What the card says for a status reply from /api/travel; pure, so it is tested directly.
  function describe(s) {
    if (!s) return { text: 'Checking travel mode…', button: 'Turn travel mode on', next: 'on', busy: true };
    if (typeof s.on !== 'boolean' || (!s.on && typeof s.live !== 'boolean')) {
      return { text: 'Could not check travel mode' + (s.error ? ': ' + s.error : '.'), button: 'Try again', next: 'status' };
    }
    let text, button, next;
    if (s.on) {
      if (s.live === true) {
        text = 'On. Tracking is set for a moving plane, train or car. Turn it off when you are back on solid ground.';
      } else if (s.live === false) {
        text = s.error ? 'Travel mode is currently off in SteamVR.'
          : 'SteamVR switched it off after the headset slept; putting it back now…';
      } else {
        text = 'Travel mode is enabled in Frame Control. Tracking could not be confirmed.';
      }
      button = 'Turn travel mode off';
      next = 'off';
    } else if (s.live === true) {
      text = s.error ? 'Still on in the headset. Try turning it off again.'
        : 'On in the headset. It turns off when the headset next sleeps.';
      button = 'Turn travel mode off';
      next = 'off';
    } else {
      text = 'Off. Normal room tracking.';
      button = 'Turn travel mode on';
      next = 'on';
    }
    if (s.note && !s.on && s.live === false) text += ' ' + s.note;
    if (s.error) text += ' ' + s.error;
    return { text, button, next, on: s.on || s.live === true };
  }

  function attach({ $, api, act, win = window, doc = document }) {
    const status = $('travelStatus'), button = $('travelToggle');
    if (!status || !button) return null;
    let seq = 0, timer = null, next = 'on', changing = false;

    function render(s) {
      const d = describe(s);
      if (status.textContent !== d.text) status.textContent = d.text;
      button.textContent = d.button;
      button.disabled = !!d.busy;
      button.setAttribute('aria-pressed', d.on ? 'true' : 'false');
      next = d.next;
    }

    async function refresh() {
      // A poll can read the old value before a pending write takes effect.
      if (changing) return;
      const mine = ++seq, device = win.connDevice;
      try {
        const s = await api('/api/travel', { action: 'status' });
        if (mine === seq && device === win.connDevice) render(s);
      } catch (e) {
        if (mine === seq) render({ error: e.message });
      }
    }

    function visible() { return win.location.hash === '#travel' && !doc.hidden; }

    function schedule() {
      if (timer) { win.clearTimeout(timer); timer = null; }
      if (visible()) timer = win.setTimeout(async () => { timer = null; await refresh(); schedule(); }, 15000);
    }

    button.addEventListener('click', async () => {
      if (next === 'status') { render(null); await refresh(); return; }
      const action = next, device = win.connDevice;
      changing = true;
      ++seq;  // discard any status read that started before the click
      const label = action === 'on' ? 'Turn on travel mode' : 'Turn off travel mode';
      const s = await act(label, async () => {
        const r = await api('/api/travel', { action });
        if (r.error || r.live !== (action === 'on')) {
          throw new Error(r.error || 'SteamVR did not confirm the change.');
        }
        return { ...r, message: action === 'on' ? 'Travel mode on' : 'Travel mode off' };
      }, button);
      changing = false;
      if (s && device === win.connDevice) render(s);
      else { render(null); await refresh(); }
    });

    function show() { if (visible()) { refresh(); schedule(); } else schedule(); }
    win.addEventListener('hashchange', show);
    doc.addEventListener('visibilitychange', show);
    show();
    return { refresh, render };
  }

  return { describe, attach };
});
