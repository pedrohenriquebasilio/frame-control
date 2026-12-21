// The draft never enters padType or its live keyboard queue.
(function (root, factory) {
  if (typeof module === 'object' && module.exports) module.exports = factory();
  else root.FrameDictation = factory();
})(typeof window === 'object' ? window : globalThis, function () {
  function mount({ $, api, window, document, voice, micAccess, startRecording, transcribe }) {
    const panel = $('dictation'), talk = $('dictTalk'), download = $('dictDownload');
    const status = $('dictStatus'), review = $('dictReview'), field = $('dictDraft');
    const target = $('dictTarget'), check = $('dictCheck'), insert = $('dictInsert'), discard = $('dictDiscard');
    let generation = 0, token = null, held = null, sending = false;

    function invalidate() {
      token = null;
      target.textContent = 'No verified field';
      insert.disabled = true;
    }

    function reset(message = '') {
      generation++;
      held = null;
      recorder.cancel();
      invalidate();
      field.value = '';
      review.hidden = true;
      talk.hidden = false;
      sending = field.disabled = discard.disabled = check.disabled = false;
      status.textContent = message;
    }

    async function prepare(fetchModel = false) {
      const gen = ++generation;
      talk.hidden = download.hidden = true;
      status.textContent = 'Checking local speech model…';
      try {
        let model = await api('/api/voice', fetchModel ? { action: 'download' } : undefined);
        while (gen === generation && model.status === 'downloading') {
          status.textContent = 'Downloading the speech model…';
          await new Promise(resolve => window.setTimeout(resolve, 500));
          if (gen !== generation) return;
          model = await api('/api/voice');
        }
        if (gen !== generation) return;
        if (model.status !== 'ready') throw Error();
        talk.hidden = false;
        status.textContent = 'Release to review.';
      } catch {
        if (gen !== generation) return;
        download.hidden = false;
        status.textContent = 'The local model is required. Download once from Hugging Face.';
      }
    }

    async function identify() {
      const gen = ++generation;
      invalidate();
      check.disabled = true;
      status.textContent = 'Checking the focused field…';
      const result = await api('/api/dictation', { action: 'check' }).catch(() => null);
      if (gen !== generation) return;
      check.disabled = false;
      if (result?.status !== 'ready' || !result.token || !result.target) {
        status.textContent = 'Couldn’t verify a safe field. Focus a supported text field and check again.';
        return;
      }
      target.textContent = result.target;
      token = result.token;
      field.oninput();
    }

    field.oninput = () => {
      const multiline = /[\x00-\x1f\x7f-\x9f\u2028\u2029]/.test(field.value);
      insert.disabled = sending || !token || !field.value.trim() || multiline;
      if (token) status.textContent = multiline ? 'Use a single line of text.'
        : field.value.length === field.maxLength ? 'Reached the character limit. Check the ending.'
        : 'Review the field and your words before inserting.';
    };
    insert.onclick = async () => {
      if (insert.disabled || !token || sending) return;
      const gen = ++generation;
      const body = { action: 'insert', token, text: field.value };
      token = null;
      sending = field.disabled = insert.disabled = check.disabled = discard.disabled = true;
      status.textContent = 'Rechecking the field and inserting…';
      const result = await api('/api/dictation', body).catch(() => null);
      if (gen !== generation) return;
      if (result?.status === 'inserted') return reset('Inserted. Nothing was submitted.');
      sending = field.disabled = check.disabled = discard.disabled = false;
      invalidate();
      status.textContent = result?.status === 'changed'
        ? 'Field changed or review expired. Check the field again.'
        : 'Insertion unconfirmed. Look in the app before trying again.';
    };

    const recorder = voice.mount({
      button: talk, field, status, micAccess, startRecording, transcribe, maxSeconds: 30,
      // Only the separate Download button can start a model download.
      api: (path, body) => body ? Promise.reject(Error('Reopen dictation to download the model.')) : api(path),
      onPhase(phase) {
        if (phase === 'recording') {
          talk.textContent = 'Listening…';
          status.textContent = 'Release to review.';
        } else if (phase === 'idle') {
          talk.textContent = 'Hold to talk';
          held = null;
          if (field.value) {
            review.hidden = false;
            talk.hidden = true;
            identify();
          }
        }
      },
    });

    function press(source) {
      if (held !== null || talk.hidden || recorder.state.phase !== 'idle') return;
      held = source;
      recorder.start();
    }
    function release(source) {
      if (held !== source) return;
      held = null;
      if (recorder.state.phase === 'recording') recorder.stop();
      else if (recorder.state.phase === 'preparing') reset('Hold until listening starts, then speak.');
    }

    talk.onclick = null;
    talk.onpointerdown = e => {
      if (e.button !== 0 || !e.isPrimary) return;
      talk.setPointerCapture(e.pointerId);
      press(e.pointerId);
    };
    talk.onpointerup = e => release(e.pointerId);
    talk.onlostpointercapture = talk.onpointercancel = e => { if (held === e.pointerId) reset(); };
    talk.onkeydown = e => {
      if (e.key !== ' ' && e.key !== 'Enter') return;
      e.preventDefault();
      if (!e.repeat) press(e.key);
    };
    talk.onkeyup = e => release(e.key);
    talk.onblur = () => { if (held !== null) reset(); };
    check.onclick = identify;
    download.onclick = () => prepare(true);
    discard.onclick = () => reset();
    panel.onkeydown = e => {
      if (e.key === 'Escape' && !sending && (held !== null || recorder.state.phase !== 'idle' || !review.hidden)) {
        e.preventDefault();
        reset('Discarded.');
      }
    };
    panel.ontoggle = () => { if (panel.open) prepare(); else reset(); };
    panel.hidden = false;
    const close = () => { panel.open = false; reset(); };
    window.addEventListener('pagehide', close);
    window.addEventListener('blur', () => { if (recorder.state.phase !== 'idle') reset(); });
    document.addEventListener('visibilitychange', () => { if (document.hidden) close(); });
    new window.MutationObserver(() => { if ($('pad').hidden) close(); })
      .observe($('pad'), { attributes: true, attributeFilter: ['hidden'] });
    return { reset: close };
  }
  return { mount };
});
