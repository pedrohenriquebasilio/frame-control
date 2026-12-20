// The headset keeps credentials in the active fields only. The viewer gets a
// one-use ticket, never the panel key, phone address or debugging credentials.
(() => {
  const panel = byId('phonePanel'), status = byId('phoneStatus'), stop = byId('phoneStop');
  const address = byId('phoneAddress'), code = byId('phoneCode'), port = byId('phonePort');
  const control = byId('phoneControl'), viewer = byId('phoneViewer'), form = byId('phoneForm');
  const path = '/api/headset/phone-screen';
  const messages = {
    preparing: 'Checking and preparing phone tools…',
    ready: 'Step 1 of 2 · Pair within five minutes',
    pairing: 'Pairing…',
    paired: 'Step 2 of 2 · Connect within five minutes',
    connecting: 'Connecting to your phone…',
    starting: 'Starting scrcpy on the phone…',
    stopping: 'Disconnecting…'
  };
  let field, timer, version = 0, active = false;

  function selectField(next) {
    field = next;
    for (const input of [address, code, port]) input.classList.toggle('selected', input === field);
  }
  for (const input of [address, code, port]) input.onfocus = () => selectField(input);
  for (const digit of [...'123456789.0:', 'Delete']) {
    const button = document.createElement('button');
    button.textContent = digit;
    button.className = 'secondary';
    button.onclick = () => {
      if (!field) return;
      if (digit === 'Delete') field.value = field.value.slice(0, -1);
      else if (field.value.length < field.maxLength && (field === address || /[0-9]/.test(digit))) field.value += digit;
    };
    byId('phoneKeys').append(button);
  }
  function clear() {
    address.value = code.value = port.value = '';
    control.checked = false;
    selectField(null);
    viewer.hidden = true;
    viewer.removeAttribute('src');
    panel.classList.remove('playing');
  }
  function render(s) {
    const ready = s.state === 'ready', paired = s.state === 'paired', playing = s.state === 'playing';
    active = !['off', 'error'].includes(s.state);
    byId('phoneIntro').hidden = active;
    form.hidden = !ready && !paired;
    byId('phonePairForm').hidden = !ready;
    byId('phoneConnectForm').hidden = !paired;
    stop.textContent = active ? 'Stop' : 'Close';
    stop.className = active ? 'danger' : 'secondary';
    status.textContent = playing ? (s.control ? 'Phone · Touch enabled' : 'Phone · View only') :
      (s.message || messages[s.state] || '');
    if (ready && !field) selectField(address);
    if (paired && field !== port) selectField(port);
    if (!active) clear();
    panel.classList.toggle('playing', playing);
    viewer.hidden = !playing;
  }
  async function update(action, body = {}) {
    const request = ++version;
    clearTimeout(timer);
    if (action !== 'status') {
      clear();
      render({state: {start:'preparing', pair:'pairing', connect:'connecting', stop:'stopping'}[action]});
    }
    try {
      const s = await api(path, {action, ...body});
      if (request !== version) return;
      if (s.state === 'playing' && viewer.hidden) {
        const result = await api(path, {action:'view'});
        if (request !== version) return;
        viewer.src = result.url;
      }
      render(s);
      if (!active && s.state === 'off') {
        panel.close();
        byId('phoneOpen').focus();
      }
      if (active) timer = setTimeout(() => update('status'), s.state === 'playing' ? 1500 : 700);
    } catch (error) {
      if (request !== version) return;
      if (error.status === 400 && (action === 'pair' || action === 'connect')) {
        render({state: action === 'pair' ? 'ready' : 'paired'});
        status.textContent = error.message;
        timer = setTimeout(() => update('status'), 5000);
      } else {
        clear();
        render({state:'error', message:'Phone connection interrupted. Stop and try again.'});
        if (action !== 'stop') api(path, {action:'stop'}).catch(() => {});
      }
    }
  }
  byId('phoneOpen').onclick = () => { render({state:'off'}); panel.showModal(); };
  byId('phoneStart').onclick = () => update('start');
  byId('phonePair').onclick = () => update('pair', {address:address.value.trim(), code:code.value});
  byId('phoneConnect').onclick = () => update('connect', {port:port.value.trim(), control:control.checked});
  stop.onclick = () => { if (active) update('stop'); else panel.close(); };
  panel.oncancel = event => { event.preventDefault(); stop.click(); };
  window.addEventListener('pagehide', () => {
    if (active) fetch(path, {method:'POST', keepalive:true, headers:{'X-Frame-UI':key, 'Content-Type':'application/json'},
      body:JSON.stringify({action:'stop'})}).catch(() => {});
    clear();
  });
})();
