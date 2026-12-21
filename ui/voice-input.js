// Voice input for a text field: press the microphone, speak, press it again, and the words
// are added to the field. Speech becomes text on this computer (ui/voice-worker.js runs
// Whisper); the first press downloads the speech model once (ui/frame_voice.py). Desktop
// app only: the page asks the app for microphone access first (macOS asks the user).
(function (root, factory) {
  if (typeof module === 'object' && module.exports) module.exports = factory();
  else root.FrameVoiceInput = factory();
})(typeof window === 'object' ? window : globalThis, function () {
  const RATE = 16000;   // what Whisper takes
  const MAX_SECONDS = 120;

  const mb = bytes => `${Math.round(bytes / 1e6)} MB`;

  // The microphone at 16 kHz mono, collected until stop() hands back the samples.
  async function record(getUserMedia, AudioContextClass) {
    const stream = await getUserMedia({ audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true } });
    let ctx;
    const chunks = [];
    try {
      ctx = new AudioContextClass({ sampleRate: RATE });
      const code = 'registerProcessor("frame-capture", class extends AudioWorkletProcessor {'
        + ' process(i) { if (i[0] && i[0][0]) this.port.postMessage(i[0][0].slice()); return true; } })';
      const url = URL.createObjectURL(new Blob([code], { type: 'text/javascript' }));
      try { await ctx.audioWorklet.addModule(url); } finally { URL.revokeObjectURL(url); }
      const node = new AudioWorkletNode(ctx, 'frame-capture');
      node.port.onmessage = e => chunks.push(e.data);
      ctx.createMediaStreamSource(stream).connect(node);
    } catch (e) {
      stream.getTracks().forEach(t => t.stop());
      ctx?.close();
      throw e;
    }
    return {
      async stop() {
        stream.getTracks().forEach(t => t.stop());
        await ctx.close();
        const out = new Float32Array(chunks.reduce((n, c) => n + c.length, 0));
        let at = 0;
        for (const c of chunks) { out.set(c, at); at += c.length; }
        return out;
      },
    };
  }

  function mount({
    button,
    field,
    status,
    api,
    micAccess,                  // () => Promise<boolean>: the app's microphone permission
    startRecording,             // () => Promise<{stop(): Promise<Float32Array>}>
    transcribe,                 // (Float32Array) => Promise<string>
    sleep = ms => new Promise(resolve => setTimeout(resolve, ms)),
    setTimer = (fn, ms) => setTimeout(fn, ms),
    clearTimer = id => clearTimeout(id),
    maxSeconds = MAX_SECONDS,
    onPhase = () => {},
  }) {
    // gen changes when the card closes: anything still on its way (the model, the microphone,
    // a transcription) is then dropped instead of carrying on behind the closed card.
    const state = { phase: 'idle', recording: null, timer: null, gen: 0 };

    function set(phase, text = '', label = phase === 'recording' ? 'Stop' : phase === 'idle' ? 'Speak' : 'Working…') {
      state.phase = phase;
      status.textContent = text;
      button.textContent = label;
      button.setAttribute('aria-pressed', phase === 'recording' ? 'true' : 'false');
      // Not disabled while busy: a disabled button loses focus, and the same key must stop it.
      button.setAttribute('aria-disabled', phase === 'preparing' || phase === 'transcribing' ? 'true' : 'false');
      onPhase(phase);
    }

    async function ensureModel(gen) {
      let s = await api('/api/voice');
      if (s.status === 'ready') return;
      if (s.status !== 'downloading') s = await api('/api/voice', { action: 'download' });
      while (s.status === 'downloading') {
        if (gen !== state.gen) return;  // the download goes on; only this wait stops
        set('preparing', `Getting voice input ready: downloading the speech model, ${mb(s.done || 0)} of ${mb(s.bytes)} (once only)…`);
        await sleep(500);
        s = await api('/api/voice');
      }
      if (s.status !== 'ready') throw new Error(s.error || "Couldn't get the speech model.");
    }

    // As much of text as fits in room UTF-16 units, cut between whole characters as people
    // see them: never half an emoji (a lone surrogate gets the report refused) or a flag.
    function fitWhole(text, room) {
      let out = '';
      const parts = typeof Intl === 'object' && Intl.Segmenter
        ? Array.from(new Intl.Segmenter(undefined, { granularity: 'grapheme' }).segment(text), g => g.segment)
        : Array.from(text);
      for (const part of parts) {
        if (out.length + part.length > room) break;
        out += part;
      }
      return out;
    }

    // Adds the words at the cursor, within the field's maxlength (setting .value skips it).
    // Returns false when only part of it, or nothing, fitted.
    function insert(text) {
      const before = field.value.slice(0, field.selectionStart ?? field.value.length);
      const after = field.value.slice(field.selectionEnd ?? field.value.length);
      const lead = before && !/\s$/.test(before) ? ' ' : '';
      const max = field.maxLength > 0 ? field.maxLength : Infinity;
      const room = max - before.length - after.length - lead.length;
      if (room <= 0) return false;
      const fits = text.length <= room;
      const added = fits ? text : fitWhole(text, room);
      if (!added) return false;
      field.value = before + lead + added + after;
      const at = (before + lead + added).length;
      field.selectionStart = field.selectionEnd = at;
      field.dispatchEvent?.(new Event('input', { bubbles: true }));
      return fits;
    }

    async function start() {
      const gen = state.gen;
      set('preparing', 'Getting voice input ready…');
      try {
        await ensureModel(gen);
        if (gen !== state.gen) return;
        if (!(await micAccess())) {
          if (gen === state.gen) set('idle', "Frame Control isn't allowed to use the microphone. Allow it in your system's privacy settings, then try again.");
          return;
        }
        if (gen !== state.gen) return;
        const recording = await startRecording();
        if (gen !== state.gen) { recording.stop().catch(() => {}); return; }
        state.recording = recording;
      } catch (e) {
        if (gen !== state.gen) return;
        const name = e && e.name;
        set('idle', name === 'NotFoundError' ? 'No microphone found.'
          : name === 'NotAllowedError' ? "Frame Control isn't allowed to use the microphone. Allow it in your system's privacy settings, then try again."
          : (e && e.message) || "Voice input didn't start.");
        return;
      }
      set('recording', 'Listening… press Stop when you’re done.');
      state.timer = setTimer(() => { if (state.phase === 'recording') stop(); }, maxSeconds * 1000);
    }

    async function stop() {
      const gen = state.gen;
      clearTimer(state.timer);
      const recording = state.recording;
      state.recording = null;
      set('transcribing', 'Turning your words into text, on this computer…');
      try {
        const audio = await recording.stop();
        if (gen !== state.gen) return;
        if (audio.length < RATE / 2) { set('idle', "That was too short to catch anything. Try again."); return; }
        const text = (await transcribe(audio)).trim();
        if (gen !== state.gen) return;
        if (!text || /^\[?\(?\s*(blank_audio|silence|music)\s*\)?\]?$/i.test(text)) {
          set('idle', "Didn't catch any words. Try again a little closer to the microphone.");
          return;
        }
        set('idle', insert(text) ? 'Added. Check it, then send.'
          : `Not all of it fitted: the field holds ${field.maxLength} characters.`);
        field.focus?.();
      } catch (e) {
        if (gen !== state.gen) return;
        set('idle', `Couldn't turn that into text: ${(e && e.message) || e}`);
      }
    }

    button.onclick = () => {
      if (state.phase === 'idle') start();
      else if (state.phase === 'recording') stop();
    };
    set('idle');

    // Stops listening without keeping anything (the card closed or was sent), including a
    // start or a transcription still under way.
    function cancel() {
      state.gen++;
      clearTimer(state.timer);
      state.timer = null;
      if (state.recording) state.recording.stop().catch(() => {});
      state.recording = null;
      if (state.phase !== 'idle') set('idle');
    }

    return { state, start, stop, cancel };
  }

  // The worker that runs Whisper, started on first use and kept for the visit.
  function workerTranscriber(WorkerClass, url = '/voice-worker.js') {
    let worker = null, next = 0;
    const waiting = new Map();
    return audio => {
      if (!worker) {
        worker = new WorkerClass(url, { type: 'module' });
        worker.onmessage = ({ data }) => {
          const p = waiting.get(data.id);
          if (!p) return;
          waiting.delete(data.id);
          if (data.error) p.reject(new Error(data.error)); else p.resolve(data.text || '');
        };
        worker.onerror = e => {
          for (const p of waiting.values()) p.reject(new Error((e && e.message) || 'speech-to-text stopped'));
          waiting.clear();
          worker = null;
        };
      }
      const id = ++next;
      return new Promise((resolve, reject) => {
        waiting.set(id, { resolve, reject });
        worker.postMessage({ id, audio }, [audio.buffer]);
      });
    };
  }

  return { mount, record, workerTranscriber, RATE, MAX_SECONDS };
});
