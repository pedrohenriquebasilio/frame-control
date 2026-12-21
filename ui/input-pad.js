/* Remote keyboard, mouse, trackpad, and live-view touch/pointer Control input.
 * Events go to the Frame through gamescope (ui/frame_touch.py) and KDE Connect. */
(function (root, factory) {
  if (typeof module === 'object' && module.exports) module.exports = factory();
  else root.FrameInputPad = factory();
})(typeof window === 'object' ? window : globalThis, function () {
  'use strict';

  const EVDEV = {
    Escape: 1, Minus: 12, Equal: 13, Backspace: 14, Tab: 15, BracketLeft: 26, BracketRight: 27, Enter: 28,
    ControlLeft: 29, Semicolon: 39, Quote: 40, Backquote: 41, ShiftLeft: 42, Backslash: 43, Comma: 51, Period: 52,
    Slash: 53, ShiftRight: 54, NumpadMultiply: 55, AltLeft: 56, Space: 57, CapsLock: 58, F11: 87, F12: 88,
    IntlBackslash: 86, NumpadEnter: 96, ControlRight: 97, NumpadDivide: 98, AltRight: 100, Home: 102, ArrowUp: 103,
    PageUp: 104, ArrowLeft: 105, ArrowRight: 106, End: 107, ArrowDown: 108, PageDown: 109, Insert: 110, Delete: 111,
    MetaLeft: 125, MetaRight: 126, ContextMenu: 127, NumpadSubtract: 74, NumpadAdd: 78, NumpadDecimal: 83,
  };
  [..."qwertyuiop"].forEach((c, i) => EVDEV["Key" + c.toUpperCase()] = 16 + i);
  [..."asdfghjkl"].forEach((c, i) => EVDEV["Key" + c.toUpperCase()] = 30 + i);
  [..."zxcvbnm"].forEach((c, i) => EVDEV["Key" + c.toUpperCase()] = 44 + i);
  [..."1234567890"].forEach((c, i) => EVDEV["Digit" + c] = 2 + i);
  for (let i = 1; i <= 10; i++) EVDEV["F" + i] = 58 + i;
  [[7, 71], [8, 72], [9, 73], [4, 75], [5, 76], [6, 77], [1, 79], [2, 80], [3, 81], [0, 82]].forEach(([n, k]) => EVDEV["Numpad" + n] = k);

  const CTRL_BUTTONS = ["left", "middle", "right"];  // MouseEvent.button 0, 1, 2
  const TAP_MOVE = 8, HOLD_MS = 550, TOUCH_SPEED = 1.6, SCROLL_SPEED = 2;

  const PAD_STATES = {
    off: "", starting: "Connecting…", installing: "Setting up (first time only)…",
    pairing: "Pairing with KDE Connect…", waiting: "Waiting for queued text…", ready: "On",
  };
  // KDE Connect's specialKey numbers (plugins/mousepad in its source).
  const PAD_SPECIAL = {
    Backspace: 1, Tab: 2, ArrowLeft: 4, ArrowUp: 5, ArrowRight: 6, ArrowDown: 7, PageUp: 8,
    PageDown: 9, Home: 10, End: 11, Enter: 12, Delete: 13, Escape: 14,
    ...Object.fromEntries(Array.from({ length: 12 }, (_, i) => [`F${i + 1}`, 21 + i])),
  };
  const PAD_MODIFIERS = [["ctrlKey", [29, 97]], ["altKey", [56, 100]], ["shiftKey", [42, 54]], ["metaKey", [125, 126]]];
  const PAD_MODIFIER_CODES = new Set(PAD_MODIFIERS.flatMap(([, codes]) => codes));
  const PAD_SHORTCUTS = {
    copy: [29, 46], paste: [29, 47], terminalCopy: [29, 42, 46], terminalPaste: [29, 42, 47],
    undo: [29, 44], switch: [56, 15], terminal: [29, 56, 20], super: [125],
  };
  const PAD_SPEED = 1.6, PAD_SCROLL_STEP = 18;

  const isMoveEvent = e => ("fx" in e || "dx" in e) && !("button" in e) && !("key" in e);
  const isRelease = e => ("button" in e || "key" in e) && e.down === false;
  const padRelease = e => e.singlerelease || (e.keyCode && e.down === false);
  const isMove = e => Object.keys(e).every(k => k === "dx" || k === "dy");

  function ctrlKeepable(events) {
    const out = [];
    let move = null;
    for (const e of events) {
      if (isMoveEvent(e)) { if ("fx" in e) move = e; continue; }
      if (move && "button" in e && e.down !== false) out.push(move);
      move = null;
      out.push(e);
    }
    if (move) out.push(move);
    return out;
  }

  function padKey(e) {
    const mods = {
      ...(e.ctrlKey ? { ctrl: true } : {}),
      ...(e.altKey ? { alt: true } : {}),
      ...(e.metaKey ? { super: true } : {}),
    };
    if (PAD_SPECIAL[e.key]) return { specialKey: PAD_SPECIAL[e.key], ...mods, ...(e.shiftKey ? { shift: true } : {}) };
    if (e.key && e.key.length === 1) {
      if (Object.keys(mods).length) {
        return {
          key: /^Key[A-Z]$/.test(e.code) ? e.code.slice(3).toLowerCase() : e.key,
          ...mods,
          ...(e.shiftKey ? { shift: true } : {}),
        };
      }
      return { key: e.key };
    }
    return null;
  }

  function mount(deps = {}) {
    const doc = deps.document || (typeof document === "object" ? document : null);
    const win = deps.window || (typeof window === "object" ? window : globalThis);
    const nav = deps.navigator || (typeof navigator !== "undefined" ? navigator : { platform: "" });
    const perf = deps.performance || (typeof performance !== "undefined" ? performance : { now: () => Date.now() });
    const $ = deps.$ || (id => (doc ? doc.getElementById(id) : null));
    const toast = deps.toast || (() => {});
    const api = deps.api || (async () => ({}));
    const setTimer = deps.setTimeout || setTimeout;
    const clearTimer = deps.clearTimeout || clearTimeout;
    const raf = deps.requestAnimationFrame || (typeof requestAnimationFrame === "function" ? requestAnimationFrame : (fn => setTimer(fn, 0)));
    const caf = deps.cancelAnimationFrame || (typeof cancelAnimationFrame === "function" ? cancelAnimationFrame : clearTimer);
    const matchMediaFn = deps.matchMedia || (typeof matchMedia === "function" ? matchMedia : (() => ({ matches: false })));
    const clientPreferences = deps.clientPreferences || { ready: Promise.resolve(), get: () => null, set: () => {} };
    const shared = deps.shared || { devGen: 0 };
    const hooks = deps.hooks || {};

    const IS_MAC = deps.IS_MAC !== undefined ? deps.IS_MAC : /^Mac/.test(nav.platform || "");
    const TOUCH = deps.TOUCH !== undefined ? deps.TOUCH : !!matchMediaFn("(hover: none)").matches;

    const getView = () => (hooks.getView ? hooks.getView() : "headset");
    const getLive = () => !!(hooks.getLive ? hooks.getLive() : false);
    const getDesk = () => (hooks.getDesk ? hooks.getDesk() : { panels: [], focus: null, shown: null, pick: "", loaded: false, error: "" });
    const panelKey = p => (hooks.panelKey ? hooks.panelKey(p) : (p ? `${p.display}/${p.window}` : null));
    const deskPanel = () => (hooks.deskPanel ? hooks.deskPanel() : null);
    const noPanelWhy = () => (hooks.noPanelWhy ? hooks.noPanelWhy() : "No app panel is open in the headset.");
    const loadPanels = () => (hooks.loadPanels ? hooks.loadPanels() : undefined);
    const watchPanels = () => (hooks.watchPanels ? hooks.watchPanels() : undefined);
    const setZoom = z => { if (hooks.setZoom) hooks.setZoom(z); };

    // ---- Control on the live view ----
    const ctrl = {
      on: false, queue: [], sending: false, state: "off", message: "", move: null, rel: [0, 0], raf: 0,
      held: new Set(), keys: new Set(), pointers: new Map(), g: null, retry: null, retryAt: 0,
    };
    let ctrlWarned = false;

    function ctrlMode() {
      return getView() === "flat" ? "abs" : "rel";
    }

    function ctrlTarget() {
      if (ctrlMode() === "rel") return { ok: true };
      const desk = getDesk();
      const p = deskPanel();
      if (!p) return { why: desk.loaded || desk.error ? noPanelWhy() : "Finding the headset's panels…" };
      if (!desk.focus) return { why: "Nobody's using a panel in the headset yet. Taps work once one is in use." };
      if (panelKey(p) !== desk.focus) return { why: "Only the panel in use takes taps. Pick “Panel in use” to control it." };
      if (desk.shown !== desk.focus) {
        return {
          why: getLive() ? "Waiting for the picture of the panel in use…"
            : "The panel in use has changed. Press Capture or Live to see it first.",
        };
      }
      return { ok: true, panel: p };
    }

    function ctrlShow() {
      const v = $("viewer"), b = $("ctrlBadge");
      $("ctrlBtn")?.classList.toggle("on", ctrl.on);
      v?.classList.toggle("control", ctrl.on);
      v?.classList.toggle("rel", ctrl.on && ctrlMode() === "rel");
      if ($("ctrlKeys")) $("ctrlKeys").hidden = !ctrl.on;
      if (b) b.hidden = !ctrl.on;
      if (!ctrl.on || !b) return;
      const t = ctrlTarget();
      let text = ctrlMode() === "abs" ? `Tap or click to use ${t.panel ? t.panel.name || "the panel" : "the panel"}`
        : "Drag to move the pointer, tap to click, two fingers to scroll";
      let warn = false;
      if (!t.ok) { text = t.why; warn = true; }
      else if (ctrl.state === "error") { text = ctrl.message || "Control isn't working"; warn = true; }
      else if (ctrl.state === "starting") text = "Connecting…";
      b.textContent = text;
      b.classList.toggle("warn", warn);
    }

    function ctrlToggle(on) {
      if (!on) ctrlRelease();
      ctrl.on = on;
      if (on) {
        setZoom(1);
        ctrlPoll(0);
        if (getView() === "flat" && !getDesk().loaded) watchPanels();
        if (!TOUCH) $("viewer")?.focus({ preventScroll: true });
      }
      if (win.frameApp && win.frameApp.captureKeys) win.frameApp.captureKeys(on && doc?.activeElement === $("viewer"));
      ctrlShow();
    }

    async function ctrlPoll(n, gen = shared.devGen) {
      if (!ctrl.on || gen !== shared.devGen) return;
      try {
        const r = await api(n ? "/api/touch" : "/api/touch?start=1");
        if (gen !== shared.devGen) return;
        ctrl.state = r.state; ctrl.message = r.message || "";
      } catch (e) { if (gen !== shared.devGen) return; ctrl.state = "error"; ctrl.message = e.message; }
      if (!ctrl.on) return;
      ctrlShow();
      if (ctrl.state !== "ready" && ctrl.state !== "error" && n < 30) return setTimer(() => ctrlPoll(n + 1, gen), 500);
      if (ctrl.state === "ready") return ctrlFlush();
      if (ctrl.state !== "error") {
        ctrl.state = "error"; ctrl.message = "The Frame didn't answer. Turn Control off and on to try again.";
        ctrlShow();
      }
    }

    function ctrlReset() {
      clearTimer(ctrl.retry); caf(ctrl.raf);
      if (ctrl.g?.timer) clearTimer(ctrl.g.timer);
      ctrl.on = false; ctrl.queue = []; ctrl.sending = false; ctrl.state = "off"; ctrl.message = "";
      ctrl.move = null; ctrl.rel = [0, 0]; ctrl.raf = 0; ctrl.retryAt = 0;
      ctrl.held.clear(); ctrl.keys.clear(); ctrl.pointers.clear(); ctrl.g = null;
      const desk = getDesk();
      desk.panels = []; desk.focus = null; desk.shown = null; desk.pick = ""; desk.loaded = false; desk.error = "";
      win.frameApp?.captureKeys?.(false);
      ctrlShow();
    }

    function ctrlAim(e) {
      if (ctrlMode() !== "abs" || e.down === false) return e;
      const p = ctrlTarget().panel;
      return p ? { ...e, window: p.window, display: p.display } : null;
    }

    function ctrlSend(events) {
      ctrl.queue.push(...events.map(e => isMoveEvent(e) ? e : ctrlAim(e)).filter(Boolean));
      if (ctrl.queue.length > 300) {
        const q = ctrlKeepable(ctrl.queue), keep = new Set();
        q.forEach((e, i) => { if (isRelease(e) || i >= q.length - 200) keep.add(i); });
        for (const i of [...keep]) if (i > 0 && "button" in q[i] && q[i].down !== false && "fx" in q[i - 1]) keep.add(i - 1);
        ctrl.queue = q.filter((e, i) => keep.has(i));
      }
      ctrlFlush();
    }

    async function ctrlFlush() {
      if (ctrl.sending || !ctrl.queue.length) return;
      const wait = (ctrl.retryAt || 0) - Date.now();
      if (wait > 0) {
        clearTimer(ctrl.retry);
        ctrl.retry = setTimer(ctrlFlush, wait);
        return;
      }
      ctrl.sending = true;
      const gen = shared.devGen;
      let n = 0, chars = 0;
      while (n < ctrl.queue.length && n < 200 && (n === 0 || chars + (ctrl.queue[n].text?.length || 0) <= 100)) {
        chars += ctrl.queue[n].text?.length || 0;
        n++;
      }
      const batch = ctrl.queue.splice(0, n);
      let again = 0;
      try {
        const r = await api("/api/touch", { events: batch });
        if (gen !== shared.devGen) return;
        ctrl.state = r.state; ctrl.message = r.message || "";
        if (r.stale) loadPanels();
        if (!r.sent && r.state === "error") {
          ctrl.queue.unshift(...batch.filter(isRelease));
          again = 2000;
        } else if (!r.sent) {
          ctrl.queue.unshift(...ctrlKeepable(batch));
          again = 300;
        }
      } catch (e) {
        if (gen !== shared.devGen) return;
        ctrl.state = "error"; ctrl.message = e.message;
        ctrl.queue.unshift(...batch.filter(isRelease));
        again = 1000;
      } finally {
        if (gen !== shared.devGen) return;
        ctrl.sending = false;
        ctrlShow();
        clearTimer(ctrl.retry);
        ctrl.retryAt = again ? Date.now() + again : 0;
        if (again) { if (ctrl.queue.length) ctrl.retry = setTimer(ctrlFlush, again); }
        else if (ctrl.queue.length) ctrlFlush();
      }
    }

    function ctrlSchedule() {
      if (!ctrl.raf) ctrl.raf = raf(ctrlFlushMoves);
    }

    function ctrlFlushMoves() {
      ctrl.raf = 0;
      const out = [];
      if (ctrl.move) { out.push(ctrl.move); ctrl.move = null; }
      if (ctrl.rel[0] || ctrl.rel[1]) { out.push({ dx: Math.round(ctrl.rel[0]), dy: Math.round(ctrl.rel[1]) }); ctrl.rel = [0, 0]; }
      if (out.length) ctrlSend(out);
    }

    function ctrlMoveTo(fx, fy) {
      const p = ctrlTarget().panel;
      if (!p) return;
      ctrl.move = { fx, fy, window: p.window, display: p.display };
      ctrlSchedule();
    }

    function ctrlMoveBy(dx, dy) {
      ctrl.rel[0] += dx; ctrl.rel[1] += dy; ctrlSchedule();
    }

    function ctrlButton(name, down) {
      ctrlFlushMoves();
      if (down) ctrl.held.add(name); else ctrl.held.delete(name);
      ctrlSend([ctrlAim({ button: name, down })]);
    }

    function ctrlKeyEvent(code, down) {
      ctrlFlushMoves();
      if (down) ctrl.keys.add(code); else ctrl.keys.delete(code);
      ctrlSend([ctrlAim({ key: code, down })]);
    }

    function ctrlClick(name = "left") {
      ctrlButton(name, true); ctrlButton(name, false);
    }

    function ctrlRelease() {
      for (const b of [...ctrl.held]) ctrlButton(b, false);
      for (const k of [...ctrl.keys]) ctrlKeyEvent(k, false);
      if (ctrl.g && ctrl.g.timer) clearTimer(ctrl.g.timer);
      ctrl.pointers.clear(); ctrl.g = null;
    }

    function ctrlFraction(e) {
      const c = $("canvas"), r = c.getBoundingClientRect();
      const scale = Math.min(r.width / c.width, r.height / c.height);
      const w = c.width * scale, h = c.height * scale;
      const x = (e.clientX - r.left - (r.width - w) / 2) / w, y = (e.clientY - r.top - (r.height - h) / 2) / h;
      return x >= 0 && x <= 1 && y >= 0 && y <= 1 ? [x, y] : null;
    }

    function ctrlMouse(e) {
      if (ctrlMode() === "abs") {
        const f = ctrlFraction(e);
        if (f) ctrlMoveTo(...f);
      } else if (e.type === "pointermove" && (e.movementX || e.movementY)) {
        ctrlMoveBy(e.movementX * 1.5, e.movementY * 1.5);
      }
    }

    function ctrlAimedAt() {
      return ctrlMode() === "abs" ? panelKey(ctrlTarget().panel) : "headset";
    }

    function ctrlSameTarget(g) {
      return g.target && g.target === ctrlAimedAt();
    }

    function centroid() {
      const ps = [...ctrl.pointers.values()];
      return { x: ps.reduce((a, p) => a + p.x, 0) / ps.length, y: ps.reduce((a, p) => a + p.y, 0) / ps.length };
    }

    function ctrlTouchDown(e) {
      ctrl.pointers.set(e.pointerId, { x: e.clientX, y: e.clientY });
      if (ctrl.pointers.size === 1) {
        const g = ctrl.g = { kind: "maybe", x: e.clientX, y: e.clientY, e, target: ctrlAimedAt() };
        g.timer = setTimer(() => {
          if (ctrl.g !== g || g.kind !== "maybe" || !ctrlSameTarget(g)) return;
          g.kind = "held";
          if (ctrlMode() === "abs") {
            const f = ctrlFraction(g.e);
            if (!f) return;
            ctrlMoveTo(...f);
          }
          ctrlClick("right");
          nav.vibrate?.(10);
        }, HOLD_MS);
      } else if (ctrl.pointers.size === 2) {
        if (ctrl.g?.timer) clearTimer(ctrl.g.timer);
        if (ctrl.held.has("left")) ctrlButton("left", false);
        ctrl.g = { kind: "scroll", ...centroid() };
      }
    }

    function ctrlTouchMove(e) {
      const prev = ctrl.pointers.get(e.pointerId);
      if (!prev || !ctrl.g) return;
      const g = ctrl.g, dx = e.clientX - prev.x, dy = e.clientY - prev.y;
      ctrl.pointers.set(e.pointerId, { x: e.clientX, y: e.clientY });
      if (g.kind === "scroll") {
        const c = centroid();
        ctrlSend([{ scroll: [-(c.x - g.x) * SCROLL_SPEED, -(c.y - g.y) * SCROLL_SPEED] }]);
        g.x = c.x; g.y = c.y;
        return;
      }
      if (g.kind === "maybe" && Math.hypot(e.clientX - g.x, e.clientY - g.y) > TAP_MOVE) {
        clearTimer(g.timer);
        if (!ctrlSameTarget(g)) { g.kind = "done"; return; }
        if (ctrlMode() === "abs") {
          const f = ctrlFraction(g.e);
          if (f) { ctrlMoveTo(...f); ctrlButton("left", true); }
          g.kind = "drag";
        } else g.kind = "move";
      }
      if (g.kind === "drag") { const f = ctrlFraction(e); if (f) ctrlMoveTo(...f); }
      else if (g.kind === "move") ctrlMoveBy(dx * TOUCH_SPEED, dy * TOUCH_SPEED);
    }

    function ctrlTouchUp(e) {
      const g = ctrl.g;
      ctrl.pointers.delete(e.pointerId);
      if (!g) return;
      if (g.kind === "scroll") g.kind = "done";
      if (g.kind === "maybe" && !ctrlSameTarget(g)) g.kind = "done";
      if (g.kind === "maybe" && ctrl.pointers.size === 0) {
        clearTimer(g.timer);
        if (ctrlMode() === "abs") { const f = ctrlFraction(g.e); if (!f) { ctrl.g = null; return; } ctrlMoveTo(...f); }
        ctrlClick("left");
      } else if (g.kind === "drag") ctrlButton("left", false);
      if (ctrl.pointers.size === 0) ctrl.g = null;
    }

    function ctrlTouchCancel(e) {
      ctrl.pointers.delete(e.pointerId);
      if (ctrl.g?.timer) clearTimer(ctrl.g.timer);
      if (ctrl.held.has("left")) ctrlButton("left", false);
      if (ctrl.g) ctrl.g.kind = "done";
      if (ctrl.pointers.size === 0) ctrl.g = null;
    }

    function ctrlKey(e, down) {
      if (!ctrl.on || doc?.activeElement !== $("viewer") || (down && !ctrlTarget().ok)) return;
      let code = EVDEV[e.code];
      if (IS_MAC && (e.code === "MetaLeft" || e.code === "MetaRight")) code = 29;
      if (!code) return;
      e.preventDefault();
      e.stopPropagation();
      if (down && e.repeat && [29, 42, 54, 56, 97, 100, 125, 126].includes(code)) return;
      if (!down && !ctrl.keys.has(code)) return;
      ctrlKeyEvent(code, down);
    }

    function ctrlTap(code) {
      ctrlKeyEvent(code, true); ctrlKeyEvent(code, false);
    }

    function ctrlText(text) {
      const plain = text.replace(/[^\x20-\x7e\n\t]/g, "");
      if (plain !== text && !ctrlWarned) {
        ctrlWarned = true;
        toast("Control types plain letters, numbers and symbols. For accents and emoji, use Keyboard and trackpad below.");
      }
      for (const part of plain.match(/[\s\S]{1,100}/g) || []) ctrlSend([{ text: part }]);
    }

    // ---- Keyboard and trackpad ----
    const pad = { state: "off", queue: [], sending: false, poll: null, captured: false, keys: new Set(), queued: 0, held: false, noLock: false };
    const touches = new Map();
    let gesture = null;

    function padShow(status) {
      pad.state = status.state || "off";
      pad.queued = status.queued || 0;
      const ready = pad.state === "ready";
      const busy = !ready && pad.state !== "off" && pad.state !== "error";
      if ($("padState")) $("padState").textContent = pad.state === "error" ? "" : PAD_STATES[pad.state] || "";
      if ($("padOn")) {
        $("padOn").hidden = ready || busy;
        $("padOn").textContent = pad.state === "error" ? "Try again" : "Turn on";
      }
      $("padArea")?.classList.toggle("off", !ready);
      if ($("padBody")) $("padBody").hidden = pad.state === "off";
      if ($("padIntro")) $("padIntro").hidden = pad.state !== "off";
      if ($("padSendShortcut")) $("padSendShortcut").disabled = !ready || !!pad.queued;
      if ($("padHint")) {
        $("padHint").textContent = pad.state === "error" ? status.message || "Couldn't reach the Frame."
          : !ready ? (busy ? PAD_STATES[pad.state] : "Turn on to use this as a trackpad for the Frame.")
          : TOUCH ? "Drag to move the pointer · tap to click · two fingers to scroll · two-finger tap to right-click"
          : pad.captured ? "Your mouse and keyboard now control the Frame. Press Esc to stop."
          : "Click here to use your mouse and keyboard on the Frame (Esc to stop), or drag like a trackpad.";
      }
      clearTimer(pad.poll);
      if (ready && pad.queue.length) padFlush();
      if (busy || status.queued) {
        const gen = shared.devGen;
        pad.poll = setTimer(async () => {
          const nextStatus = await api("/api/input").catch(e => ({ state: "error", message: e.message }));
          if (gen === shared.devGen) padShow(nextStatus);
        }, 1000);
      }
    }

    async function padStart() {
      if (typing) return;
      clientPreferences.set("padUsed", "1");
      const gen = shared.devGen;
      padShow({ state: "starting" });
      const status = await api("/api/input?start=1").catch(e => ({ state: "error", message: e.message }));
      if (gen === shared.devGen) padShow(status);
    }

    function padSend(event) {
      const releasing = padRelease(event);
      if (typing && !releasing) return;
      const room = pad.queue.length < 200 || releasing;
      const reconnecting = ["starting", "pairing", "installing", "waiting"].includes(pad.state) && room;
      const release = releasing && pad.state !== "off";
      if (pad.state !== "ready" && !(reconnecting && !isMove(event)) && !release) return;
      const last = pad.queue[pad.queue.length - 1];
      if (last && isMove(last) && isMove(event)) { last.dx = (last.dx || 0) + (event.dx || 0); last.dy = (last.dy || 0) + (event.dy || 0); }
      else pad.queue.push(event);
      padFlush();
    }

    function padKeep(events) {
      pad.queue = [...events, ...pad.queue].filter(e => !isMove(e)).filter((e, i) => i < 200 || padRelease(e));
    }

    // One shot, separate from live Control and padFlush's retry queue.
    const printable = /^[ -~]{1,500}$/;
    let preview = null, focusRun = 0, expiry, typing = false;
    function setTyping(active) {
      typing = active;
      $("padBody").inert = active;
      $("padOn").disabled = active;
    }

    function resetFocus(message = "") {
      focusRun++;
      clearTimer(expiry);
      preview = null;
      if (!$("focusCheck")) return;
      $("focusCheck").disabled = false;
      $("focusSafe").checked = false;
      $("focusActions").hidden = true;
      $("focusStatus").textContent = message;
    }

    function focusButtons() {
      const safe = preview && $("focusSafe").checked;
      $("focusTest").disabled = !safe;
      const text = $("clipText").value;
      $("focusType").disabled = !safe || !printable.test(text);
      if ($("focusLimit")) $("focusLimit").hidden = !text || printable.test(text);
    }

    async function focusAction(action) {
      const check = action === "check";
      const body = { action };
      if (typing || $("focusCheck").disabled) return;
      if (!check) {
        if (!preview || !$("focusSafe").checked) return;
        if (preview.device !== win.connDevice) return resetFocus("Headset changed. Check focus again.");
        if (pad.captured || pad.held || touches.size || pad.keys.size || padKeyboardBusy() || ctrl.on || ctrl.sending || ctrl.queue.length) {
          return resetFocus("Stop capture and Live Control, wait for queued keys, then check focus again.");
        }
        body.preview = preview.token;
        body.safeField = true;
        if (action === "type") {
          body.text = $("clipText").value;
          if (!printable.test(body.text)) return;
        }
      }
      resetFocus(check ? "Checking the headset…" : "Checking focus again and typing…");
      $("focusCheck").disabled = true;
      const seq = focusRun, device = win.connDevice;
      if (!check) setTyping(true);
      try {
        const r = await api("/api/input/focus", body, device);
        if (seq !== focusRun) return;
        if (device !== win.connDevice) return resetFocus("Headset changed. Check focus again.");
        if (r.state === "sent") return resetFocus("Keys sent to gamescope. Check the field in the headset before continuing.");
        if (r.state === "changed") return resetFocus("Focus changed. Nothing typed. Check focus again.");
        if (r.state === "partial") return resetFocus("Focus changed during typing. Check for partial text before retrying.");
        if (!check || !r.surface) throw new Error();
        const labels = {
          desktop: "Desktop · use Ctrl+V, or Ctrl+Shift+V in a terminal.",
          steam: "Steam · Game Mode · type directly if paste fails.",
          android: r.preview ? "Lepton · " + r.package + " · Android text field, no clipboard."
            : "Lepton · no ordinary Android text field verified. Select a text field and check again.",
          viewer: "Stream viewer · PC focus is separate. Use Keyboard check inside the Windows viewer.",
          control: "Frame Control · select a field outside this panel first.",
          other: "Another app · direct typing unavailable. Select Desktop, Steam or Lepton.",
          unknown: "No unambiguous panel in focus. Point at a field in the headset and check again.",
        };
        const where = r.display ? " Panel " + r.window + " on " + r.display + "." : "";
        resetFocus((labels[r.surface] || labels.unknown) + where);
        if (r.preview) {
          preview = { token: r.preview, device };
          $("focusActions").hidden = false;
          focusButtons();
          expiry = setTimer(() => resetFocus("Preview expired. Check focus again."), 60000);
        }
      } catch {
        if (seq === focusRun) resetFocus(check ? "Couldn’t check focus. Reconnect and try again."
          : "Typing unconfirmed. Check for partial text and wait for earlier input before checking focus again.");
      } finally {
        if (!check) setTyping(false);
      }
    }

    function padReset() {
      resetFocus();
      if ($("clipText")) $("clipText").value = "";
      clearTimer(pad.poll); pad.poll = null;
      pad.queue = []; pad.sending = false; pad.held = false; pad.captured = false;
      pad.keys.clear();
      touches.clear(); gesture = null;
      const padType = $("padType");
      if (padType) { padType.value = ""; padType.blur?.(); }
      win.frameApp?.captureKeys?.(false);
      if (doc && doc.pointerLockElement === $("padArea")) doc.exitPointerLock?.();
      $("padArea")?.classList.remove("captured");
      padShow({ state: "off" });
    }

    async function padFlush() {
      if (pad.sending || !pad.queue.length || pad.state !== "ready") return;
      pad.sending = true;
      const gen = shared.devGen;
      const events = pad.queue.splice(0, 200);
      try {
        const status = await api("/api/input", { events });
        if (gen !== shared.devGen) return;
        if (status.focusBusy) {
          // Another client is typing. Don't replay a stale Tab or click.
          pad.queue = [...events, ...pad.queue].filter(padRelease);
          toast(status.message, true);
          return;
        }
        if (!status.sent) padKeep(events);
        if (status.state !== "ready" || status.queued) padShow(status);
      } catch (e) {
        if (gen !== shared.devGen) return;
        padKeep(events);
        padShow({ state: "error", message: e.message });
      } finally {
        if (gen === shared.devGen) {
          pad.sending = false;
          if (pad.queue.length) padFlush();
        }
      }
    }

    function padKeyState(code, down) {
      if (pad.keys.has(code) === down) return;
      padSend({ keyCode: code, down });
      if (down) pad.keys.add(code); else pad.keys.delete(code);
    }

    function padReleaseKeys() {
      const held = [...pad.keys].reverse();
      for (const code of held.filter(c => !PAD_MODIFIER_CODES.has(c))) padKeyState(code, false);
      for (const code of held.filter(c => PAD_MODIFIER_CODES.has(c))) padKeyState(code, false);
    }

    function padStopCapture() {
      padReleaseKeys();
      if (pad.held) { padSend({ singlerelease: true }); pad.held = false; }
      pad.captured = false;
      win.frameApp?.captureKeys?.(false);
      if (doc && doc.pointerLockElement === $("padArea")) doc.exitPointerLock?.();
      $("padArea")?.classList.remove("captured");
    }

    function padPhysicalKey(e, down) {
      const code = EVDEV[e.code];
      if (!code || (!down && !pad.keys.has(code))) return;
      if (down && (!pad.captured || pad.state !== "ready" || e.isComposing)) return;
      if (code === 1 && down) { padStopCapture(); return; }
      e.preventDefault(); e.stopImmediatePropagation();
      if (down) {
        for (const [flag, codes] of PAD_MODIFIERS) {
          if (codes.includes(code)) continue;
          if (e[flag] && !codes.some(c => pad.keys.has(c))) padKeyState(codes[0], true);
          else if (!e[flag]) for (const c of codes) if (pad.keys.has(c)) padKeyState(c, false);
        }
      }
      padKeyState(code, down);
      if (!down && (code === 125 || code === 126) && !e.metaKey) {
        for (const held of [...pad.keys]) if (!PAD_MODIFIER_CODES.has(held)) padKeyState(held, false);
      }
    }

    function padKeyboardBusy() {
      if (typing) return true;
      if (!pad.queued && !pad.sending && !pad.queue.length) return false;
      if ($("padHint")) $("padHint").textContent = "Wait for queued input to finish before capturing keys or sending a shortcut.";
      return true;
    }

    function padShortcut(name) {
      const codes = PAD_SHORTCUTS[name] || (/^F([1-9]|1[0-2])$/.test(name) ? [EVDEV[name]] : null);
      if (!codes || pad.state !== "ready" || padKeyboardBusy()) return;
      codes.forEach(code => padSend({ keyCode: code, down: true }));
      [...codes].reverse().forEach(code => padSend({ keyCode: code, down: false }));
    }

    function padLift(e) {
      if (!touches.delete(e.pointerId) || touches.size || !gesture) return;
      const quick = perf.now() - gesture.start < 250 && gesture.moved < 10;
      if (quick) padSend(gesture.fingers >= 2 ? { rightclick: true } : { singleclick: true });
      gesture = null;
    }

    function padText(text) {
      if (/[\r\n\t]/.test(text)) {
        toast("Use the Desktop clipboard for multiple lines or tabs. No keys sent.", true);
        return;
      }
      const chars = Array.from(text);
      for (let at = 0; at < chars.length; at += 500) padSend({ key: chars.slice(at, at + 500).join("") });
    }

    function padCaret() {
      const padType = $("padType");
      if (padType) raf(() => padType.setSelectionRange?.(1, 1));
    }

    function initFromPreferences() {
      return clientPreferences.ready.then(async () => {
        const gen = shared.devGen;
        const status = await api("/api/input").catch(() => ({ state: "off" }));
        if (gen !== shared.devGen) return;
        if (status.state === "off" && clientPreferences.get("padUsed") === "1") padStart();
        else padShow(status);
      });
    }

    function bindEvents() {
      if ($("ctrlBtn")) $("ctrlBtn").onclick = () => ctrlToggle(!ctrl.on);
      if ($("viewer")) {
        $("viewer").tabIndex = 0;
        $("viewer").addEventListener("focus", () => { if (ctrl.on && win.frameApp?.captureKeys) win.frameApp.captureKeys(true); });
        $("viewer").addEventListener("blur", () => { ctrlRelease(); if (win.frameApp?.captureKeys) win.frameApp.captureKeys(false); });
        $("viewer").addEventListener("wheel", e => {
          if (!ctrl.on || !ctrlTarget().ok) return;
          e.preventDefault();
          const unit = e.deltaMode === 1 ? 40 : e.deltaMode === 2 ? 800 : 1;
          ctrlSend([{ scroll: [e.deltaX * unit, e.deltaY * unit] }]);
        }, { passive: false });
        $("viewer").addEventListener("keydown", e => ctrlKey(e, true));
        $("viewer").addEventListener("keyup", e => ctrlKey(e, false));
      }
      const canvasEl = $("canvas");
      if (canvasEl?.addEventListener) {
        canvasEl.addEventListener("pointerdown", e => {
          if (!ctrl.on) return;
          e.preventDefault();
          $("viewer")?.focus({ preventScroll: true });
          try { canvasEl.setPointerCapture(e.pointerId); } catch {}
          if (!ctrlTarget().ok) return ctrlShow();
          if (e.pointerType === "touch") return ctrlTouchDown(e);
          if (ctrlMode() === "abs" && !ctrlFraction(e)) return;
          ctrlMouse(e);
          ctrlButton(CTRL_BUTTONS[e.button] || "left", true);
        });
        canvasEl.addEventListener("pointermove", e => {
          if (!ctrl.on || !ctrlTarget().ok) return;
          if (e.pointerType === "touch") return ctrlTouchMove(e);
          ctrlMouse(e);
        });
        for (const type of ["pointerup", "pointercancel"]) {
          canvasEl.addEventListener(type, e => {
            if (!ctrl.on) return;
            if (e.pointerType === "touch") return type === "pointercancel" ? ctrlTouchCancel(e) : ctrlTouchUp(e);
            if (type === "pointercancel") return [...ctrl.held].forEach(b => ctrlButton(b, false));
            const name = CTRL_BUTTONS[e.button] || "left";
            if (ctrl.held.has(name)) ctrlButton(name, false);
          });
        }
        canvasEl.addEventListener("contextmenu", e => { if (ctrl.on) e.preventDefault(); });
      }
      if ($("ctrlType")?.addEventListener) {
        $("ctrlType").addEventListener("beforeinput", e => {
          if (e.isComposing) return;
          e.preventDefault();
          if (!ctrlTarget().ok) return ctrlShow();
          if (e.inputType === "insertLineBreak" || e.inputType === "insertParagraph") return ctrlTap(28);
          if (e.inputType === "deleteContentBackward") return ctrlTap(14);
          if (e.inputType === "deleteContentForward") return ctrlTap(111);
          const text = e.data ?? e.dataTransfer?.getData("text/plain") ?? "";
          if (text) ctrlText(text);
        });
        $("ctrlType").addEventListener("compositionend", e => { if (e.data) ctrlText(e.data); $("ctrlType").value = ""; });
      }
      if ($("ctrlKeys")?.addEventListener) {
        $("ctrlKeys").addEventListener("click", e => {
          const k = e.target.closest("[data-ctrl-key]"), c = e.target.closest("[data-ctrl-click]");
          if (!ctrlTarget().ok) return ctrlShow();
          if (k) ctrlTap(+k.dataset.ctrlKey);
          if (c) ctrlClick(c.dataset.ctrlClick);
        });
      }

      // Pad bindings
      if ($("focusCheck")) {
        $("focusCheck").onclick = () => focusAction("check");
        $("focusTest").onclick = () => focusAction("test");
        $("focusType").onclick = () => focusAction("type");
        $("focusSafe").onchange = focusButtons;
        $("clipText").oninput = focusButtons;
        win.addEventListener?.("hashchange", () => resetFocus());
      }
      if ($("padOn")) $("padOn").onclick = padStart;
      if ($("padSendShortcut")) $("padSendShortcut").onclick = () => padShortcut($("padShortcut").value);
      const padArea = $("padArea");
      if (padArea?.addEventListener) {
        padArea.addEventListener("pointerdown", e => {
          if (pad.state === "off" || pad.state === "error") { padStart(); return; }
          if (pad.state !== "ready") return;
          if (e.pointerType === "mouse") {
            if (pad.captured) return;
            if (e.button === 0 && !pad.noLock && padArea.requestPointerLock) {
              if (!padKeyboardBusy()) padArea.requestPointerLock();
              return;
            }
            if (e.button === 1 || e.button === 2) { padSend(e.button === 2 ? { rightclick: true } : { middleclick: true }); return; }
            if (e.button !== 0) return;
          }
          try { padArea.setPointerCapture(e.pointerId); } catch {}
          touches.set(e.pointerId, { x: e.clientX, y: e.clientY });
          if (touches.size === 1) gesture = { start: perf.now(), moved: 0, fingers: 1, scroll: 0 };
          else if (gesture) gesture.fingers = Math.max(gesture.fingers, touches.size);
          e.preventDefault();
        });
        padArea.addEventListener("pointermove", e => {
          if (pad.captured) { padSend({ dx: e.movementX, dy: e.movementY }); return; }
          const t = touches.get(e.pointerId);
          if (!t || !gesture) return;
          const dx = e.clientX - t.x, dy = e.clientY - t.y;
          t.x = e.clientX; t.y = e.clientY;
          gesture.moved += Math.abs(dx) + Math.abs(dy);
          if (touches.size >= 2) {
            if (e.pointerId !== touches.keys().next().value) return;
            gesture.scroll += dy;
            while (Math.abs(gesture.scroll) >= PAD_SCROLL_STEP) {
              const up = gesture.scroll > 0;
              padSend({ scroll: true, dy: up ? 1 : -1 });
              gesture.scroll -= up ? PAD_SCROLL_STEP : -PAD_SCROLL_STEP;
            }
          } else if (gesture.fingers === 1) {
            padSend({ dx: dx * PAD_SPEED, dy: dy * PAD_SPEED });
          }
        });
        padArea.addEventListener("pointerup", padLift);
        padArea.addEventListener("pointercancel", e => { touches.delete(e.pointerId); if (!touches.size) gesture = null; });
        padArea.addEventListener("mousedown", e => {
          if (!pad.captured) return;
          if (e.button === 0) { padSend({ singlehold: true }); pad.held = true; }
          else if (e.button === 1) padSend({ middleclick: true });
          else if (e.button === 2) padSend({ rightclick: true });
        });
        padArea.addEventListener("mouseup", e => { if (pad.held && e.button === 0) { padSend({ singlerelease: true }); pad.held = false; } });
        padArea.addEventListener("contextmenu", e => e.preventDefault());
        padArea.addEventListener("wheel", e => {
          if (pad.state !== "ready") return;
          e.preventDefault();
          if (e.deltaY) padSend({ scroll: true, dy: e.deltaY > 0 ? -1 : 1 });
        }, { passive: false });
      }
      const padType = $("padType");
      if (padType?.addEventListener) {
        padType.addEventListener("beforeinput", e => {
          if (e.inputType === "insertCompositionText") return;
          e.preventDefault();
          if (pad.state === "off" || pad.state === "error") padStart();
          const text = e.data ?? e.dataTransfer?.getData("text/plain") ?? "";
          if (/^insert(Text|ReplacementText|FromPaste|FromDrop)$/.test(e.inputType) && text) padText(text);
          else if (e.inputType === "deleteContentBackward") padSend({ specialKey: 1 });
          else if (e.inputType === "deleteWordBackward") padSend({ specialKey: 1, ctrl: true });
          else if (e.inputType === "deleteContentForward") padSend({ specialKey: 13 });
          else if (e.inputType === "deleteWordForward") padSend({ specialKey: 13, ctrl: true });
          else if (e.inputType === "insertLineBreak" || e.inputType === "insertParagraph") padSend({ specialKey: 12 });
        });
        padType.addEventListener("compositionend", e => { if (e.data) padText(e.data); padType.value = " "; padCaret(); });
        padType.addEventListener("keydown", e => {
          if (e.isComposing) return;
          if (e.getModifierState?.("AltGraph")) return;
          if (e.ctrlKey || e.altKey || e.metaKey) {
            const event = padKey(e);
            if (event) {
              e.preventDefault(); e.stopPropagation();
              if (pad.state === "off" || pad.state === "error") padStart();
              padSend(event);
            }
            return;
          }
          const special = PAD_SPECIAL[e.key];
          if (!special || e.key === "Backspace" || e.key === "Delete" || e.isComposing) return;
          e.preventDefault();
          padSend(padKey(e));
        });
        padType.addEventListener("focus", () => { padType.value = " "; padCaret(); if (pad.state === "off") padStart(); });
        padType.addEventListener("blur", () => { padType.value = ""; });
        padType.addEventListener("input", e => {
          if (e.isComposing) return;
          if (padType.value !== " ") padType.value = " ";
          padCaret();
        });
        padType.addEventListener("click", padCaret);
      }
      const padKeysEl = doc?.querySelector?.("#pad .pad-keys");
      if (padKeysEl?.addEventListener) {
        padKeysEl.addEventListener("click", e => {
          const b = e.target.closest("button");
          if (!b) return;
          if (b.dataset.padClick) padSend({ [b.dataset.padClick]: true });
          else if (b.dataset.padKey) padSend({ specialKey: +b.dataset.padKey });
        });
      }
      if (doc?.addEventListener) {
        doc.addEventListener("visibilitychange", () => { if (doc.hidden) { ctrlRelease(); padStopCapture(); } });
        doc.addEventListener("pointerlockerror", () => { pad.noLock = true; });
        doc.addEventListener("pointerlockchange", () => {
          pad.captured = doc.pointerLockElement === $("padArea");
          win.frameApp?.captureKeys?.(pad.captured);
          if (!pad.captured) padStopCapture();
          $("padArea")?.classList.toggle("captured", pad.captured);
          padShow({ state: pad.state });
        });
      }
      if (win?.addEventListener) {
        win.addEventListener("keydown", e => padPhysicalKey(e, true), true);
        win.addEventListener("keyup", e => padPhysicalKey(e, false), true);
        win.addEventListener("blur", () => { ctrlRelease(); padStopCapture(); });
        win.addEventListener("pagehide", padStopCapture);
      }
    }

    function destroy() {
      resetFocus();
      clearTimer(ctrl.retry); ctrl.retry = null;
      caf(ctrl.raf); ctrl.raf = 0;
      if (ctrl.g?.timer) clearTimer(ctrl.g.timer);
      clearTimer(pad.poll); pad.poll = null;
    }

    if (deps.bind !== false) bindEvents();

    return {
      EVDEV, CTRL_BUTTONS, TAP_MOVE, HOLD_MS, TOUCH_SPEED, SCROLL_SPEED,
      PAD_STATES, PAD_SPECIAL, PAD_MODIFIERS, PAD_MODIFIER_CODES, PAD_SHORTCUTS, PAD_SPEED, PAD_SCROLL_STEP,
      IS_MAC, TOUCH,
      ctrl, pad, touches,
      ctrlMode, ctrlTarget, ctrlShow, ctrlToggle, ctrlPoll, ctrlReset,
      isMoveEvent, isRelease, ctrlKeepable, ctrlSend, ctrlFlush,
      ctrlMoveTo, ctrlMoveBy, ctrlSchedule, ctrlFlushMoves, ctrlAim,
      ctrlButton, ctrlKeyEvent, ctrlClick, ctrlRelease, ctrlFraction, ctrlMouse,
      ctrlTouchDown, ctrlAimedAt, ctrlSameTarget, centroid, ctrlTouchMove, ctrlTouchUp, ctrlTouchCancel,
      ctrlKey, ctrlTap, ctrlText,
      padShow, padStart, isMove, padSend, padKeep, padReset, padFlush,
      padKey, padKeyState, padReleaseKeys, padStopCapture, padPhysicalKey, padKeyboardBusy, padShortcut,
      padLift, padText, padCaret, initFromPreferences,
      destroy,
    };
  }

  return {
    EVDEV,
    CTRL_BUTTONS,
    TAP_MOVE,
    HOLD_MS,
    TOUCH_SPEED,
    SCROLL_SPEED,
    PAD_STATES,
    PAD_SPECIAL,
    PAD_MODIFIERS,
    PAD_MODIFIER_CODES,
    PAD_SHORTCUTS,
    PAD_SPEED,
    PAD_SCROLL_STEP,
    isMoveEvent,
    isRelease,
    isMove,
    ctrlKeepable,
    padKey,
    mount,
    create: mount,
  };
});
