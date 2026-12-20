// The VR panel owns the opt-in. No probing or microphone request on page load.
(() => {
  const path = '/api/headset/calls', panel = byId('calls'), status = byId('callStatus');
  const buttons = {
    enable: byId('callEnable'), disable: byId('callDisable'), answer: byId('callAnswer'),
    decline: byId('callDecline'), audio: byId('callAudio'), hangup: byId('callHangup'),
  };
  const audio = {
    available: 'Choose Frame audio here or on your phone.',
    connecting: 'Connecting Bluetooth audio…',
    linked: 'Frame mic and speakers connected.',
    unverified: 'Mic or speaker connection unconfirmed. Check audio on your phone.',
    unavailable: 'Choose audio on your phone.',
  };
  const labels = {
    off: 'Controls off. Use your phone to end a call or switch audio.',
    ready: 'Connected. Incoming calls will appear here.',
    incoming: 'Incoming call',
    requested: 'Waiting for the phone…',
    other: 'Manage this call on your phone.',
  };
  let session, token, timer, revision = 0;

  // A modal phone screen makes controls outside the dialog inert, even
  // when they have a higher z-index. Keep one set of controls and handlers.
  const phonePanel = byId('phonePanel'), home = panel.nextElementSibling;
  function placeControls() {
    const inDialog = phonePanel.open && panel.classList.contains('inCall');
    if (inDialog && panel.parentNode !== phonePanel) phonePanel.append(panel);
    if (!inDialog && panel.parentNode === phonePanel) home.before(panel);
  }
  new MutationObserver(placeControls).observe(phonePanel, {attributes:true, attributeFilter:['open']});

  function show(result) {
    const state = result.state;
    session = result.session;
    token = result.token;
    panel.classList.toggle('ringing', state === 'incoming');
    panel.classList.toggle('inCall', ['incoming', 'requested', 'active'].includes(state));
    placeControls();
    const label = state === 'active' ? 'In call · ' + audio[result.audio] : result.message || labels[state];
    if (status.textContent !== label) status.textContent = label;
    buttons.enable.hidden = !!session;
    buttons.disable.hidden = !session;
    buttons.answer.hidden = buttons.decline.hidden = state !== 'incoming';
    buttons.hangup.hidden = state !== 'active';
    buttons.audio.hidden = state !== 'active' || result.audio !== 'available';
    for (const button of Object.values(buttons)) button.disabled = false;
  }

  async function update(action) {
    clearTimeout(timer);
    const current = ++revision, body = {action};
    if (session) body.session = session;
    if (token && !['status', 'disable'].includes(action)) body.token = token;
    if (action !== 'status') {
      for (const button of Object.values(buttons)) button.disabled = true;
      status.textContent = action === 'enable' ? 'Checking Bluetooth…' : labels.requested;
    }
    try {
      const result = await api(path, body);
      if (current !== revision) return;
      show(result);
      if (session) timer = setTimeout(() => update('status'), result.state === 'requested' ? 600 : 1500);
    } catch {
      if (current === revision) show({state: 'off', message: 'Controls unavailable. Check your phone.'});
    }
  }

  for (const [action, button] of Object.entries(buttons)) button.onclick = () => update(action);
  window.addEventListener('pagehide', () => {
    clearTimeout(timer);
    revision++;
    if (session) {
      fetch(path, {method: 'POST', keepalive: true, headers: {'X-Frame-UI': key, 'Content-Type': 'application/json'},
        body: JSON.stringify({action: 'disable', session})}).catch(() => {});
    }
    show({state: 'off'});
  });
})();
