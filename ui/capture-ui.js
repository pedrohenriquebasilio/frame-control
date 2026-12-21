/* Headset view & VR capture, live H.264 streaming, desktop panel picker,
 * Steam screenshots, auto-sync, screen recording, OBS relay, and Steam clips. */
(function (root, factory) {
  if (typeof module === 'object' && module.exports) module.exports = factory();
  else root.FrameCaptureUI = factory();
})(typeof window === 'object' ? window : globalThis, function () {
  'use strict';

  const HINTS = {
    headset: "What the lenses show, composited by SteamVR: the room, floating panels, dashboard and controllers. Live streams it as video (one eye, about 30 fps); Capture takes a still of both eyes. Captures show everything on screen, including anything private.",
    flat: "The app panel in use in the headset, flat and still: it doesn't move as the wearer looks around. Pick another panel to watch it. Control lets you tap or click right where you want on it.",
  };
  const SOURCE_LABEL = { steamvr: "Headset view", gamescope: "Desktop panel", panel: "Desktop", shot: "Screenshot" };
  const STREAM_QUERY = "h=720&fps=30";
  const STREAM_FPS = 30;
  const STEAMVR_APPID = "250820";
  const SHOTS_POLL_MS = 8000;

  function defaultEsc(s) {
    return String(s ?? "").replace(/[&<>"']/g, c => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
    }[c]));
  }

  function startCode(b, i) {
    return b[i] === 0 && b[i + 1] === 0 && b[i + 2] === 1;
  }

  function nalTypes(au) {
    const types = [];
    for (let i = 0; i + 3 < au.length; i++) {
      if (!startCode(au, i)) continue;
      const type = au[i + 3] & 0x1f;
      types.push(type);
      // x264 puts the headers before the first slice. Further slices in
      // this picture cannot change whether it is a keyframe.
      if (type === 1 || type === 5) break;
      i += 3;
    }
    return types;
  }

  function panelKey(p) {
    return p ? `${p.display}/${p.window}` : null;
  }

  function clock(t) {
    return `${Math.floor(t / 60)}:${String(Math.floor(t % 60)).padStart(2, "0")}`;
  }

  function megabytes(n) {
    return n >= 1e9 ? `${(n / 1e9).toFixed(1)} GB` : `${Math.max(1, Math.round(n / 1e6))} MB`;
  }

  function shotTime(t) {
    return new Date(t * 1000).toLocaleString([], { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });
  }

  function syncWhen(t) {
    return new Date(t * 1000).toLocaleString([], { dateStyle: "medium", timeStyle: "short" });
  }

  // A sleeping headset renders a flat near-black frame; sample a grid to spot it.
  function isBlank(ctx, w, h) {
    const px = ctx.getImageData(0, 0, w, h).data;
    let min = 255, max = 0;
    for (let y = 0; y < 16; y++) for (let x = 0; x < 16; x++) {
      const i = (Math.floor((y + .5) * h / 16) * w + Math.floor((x + .5) * w / 16)) * 4;
      const l = (px[i] + px[i + 1] + px[i + 2]) / 3;
      min = Math.min(min, l); max = Math.max(max, l);
    }
    return max - min < 6;
  }

  function mount(deps = {}) {
    const doc = deps.document || (typeof document === "object" ? document : null);
    const win = deps.window || (typeof window === "object" ? window : globalThis);
    const loc = deps.location !== undefined ? deps.location : (win && win.location);
    const $ = deps.$ || (id => (doc ? doc.getElementById(id) : null));
    const esc = deps.esc || defaultEsc;
    const log = deps.log || (() => {});
    const toast = deps.toast || (() => {});
    const api = deps.api || (async () => ({}));
    const act = deps.act || (async (_label, fn) => fn());
    const failed = deps.failed || ((el, e) => { if (el && !e?.stale) el.innerHTML = `<div class="sub">${esc(e?.message || e)}</div>`; });
    const fetchFn = deps.fetch || (typeof fetch === "function" ? fetch : null);
    const URLApi = deps.URL || (typeof URL !== "undefined" ? URL : null);
    const ImageCtor = deps.Image || (typeof Image !== "undefined" ? Image : null);
    const AbortCtl = deps.AbortController || (typeof AbortController !== "undefined" ? AbortController : null);
    const perf = deps.performance || (typeof performance !== "undefined" ? performance : { now: () => Date.now() });
    const nav = deps.navigator || (typeof navigator !== "undefined" ? navigator : {});
    const setTimer = deps.setTimeout || setTimeout;
    const clearTimer = deps.clearTimeout || clearTimeout;
    const setInt = deps.setInterval || setInterval;
    const clearInt = deps.clearInterval || clearInterval;
    const HOST = deps.HOST || { computer: "computer" };
    const getUiKey = typeof deps.getUiKey === "function" ? deps.getUiKey : (() => deps.UI_KEY || "1");
    const savesToDevice = deps.savesToDevice || (() => !!(win.frameApp && win.frameApp.saveImages));
    const saveToDevice = deps.saveToDevice || (async () => {});
    const isTouch = typeof deps.isTouch === "function" ? deps.isTouch
      : (() => typeof matchMedia === "function" ? matchMedia("(hover: none)").matches : false);
    const shared = deps.shared || { state: null, online: null };
    const hooks = deps.hooks || {};

    let view = "headset", eye = "both", live = false, liveTimer = null;
    let lastImg = null, lastSource = null, lastShot = null, viewGen = 0;
    let zoom = 1, panX = 0, panY = 0;
    let liveFailures = 0, liveGen = 0;
    const video = { ctl: null, dec: null, gen: 0, shared: false };
    let obsState = { state: "idle" };
    const desk = { panels: [], focus: null, pick: "", timer: null, loaded: false, shown: null, why: "", error: "", request: 0, watch: 0 };
    const shots = { list: [], sig: null, thumbs: new Map(), loading: null, gen: 0, fill: 0 };
    const autoSync = { s: null, copied: null };
    const rec = { state: "idle", timer: null, request: 0 };
    const clipsState = { list: [], gen: 0, exporting: new Set() };
    let shotsPollInterval = null;
    let autoSyncInterval = null;

    const getPage = () => (hooks.getPage ? hooks.getPage() : "capture");
    const getTabDirty = () => (hooks.getTabDirty ? hooks.getTabDirty() : null);
    const isCtrlOn = () => !!(hooks.isCtrlOn ? hooks.isCtrlOn() : false);
    const ctrlShow = () => { if (hooks.ctrlShow) hooks.ctrlShow(); };

    // ---- View & zoom/pan ----
    function setView(v) {
      const changed = v !== view;
      view = v;
      if (doc?.querySelectorAll) doc.querySelectorAll("[data-view]").forEach(b => b.classList.toggle("on", b.dataset.view === v));
      if ($("viewHint")) $("viewHint").textContent = HINTS[v];
      if ($("panelPick")) $("panelPick").hidden = v !== "flat";
      if (v === "flat") watchPanels(); else clearTimer(desk.timer);
      if (live && changed) { toggleLive(false); toggleLive(true); }
      ctrlShow();
    }

    function setEye(e) {
      eye = e;
      if (lastImg) draw(true);
    }

    function setZoom(z, cx, cy) {
      const viewer = $("viewer");
      if (!viewer) return;
      const v = viewer.getBoundingClientRect();
      z = Math.min(8, Math.max(1, z));
      cx ??= v.width / 2; cy ??= v.height / 2;
      panX = cx - (cx - panX) * z / zoom; panY = cy - (cy - panY) * z / zoom;
      zoom = z;
      if (zoom === 1) panX = panY = 0;
      panX = Math.min(0, Math.max(v.width - v.width * zoom, panX));
      panY = Math.min(0, Math.max(v.height - v.height * zoom, panY));
      if ($("canvas")) $("canvas").style.transform = `translate(${panX}px, ${panY}px) scale(${zoom})`;
      if ($("zoomFit")) $("zoomFit").textContent = zoom === 1 ? "Fit" : `${Math.round(zoom * 100)}%`;
      viewer.classList.toggle("zoomed", zoom > 1);
    }

    function draw(resetZoom = false) {
      const img = lastImg, c = $("canvas");
      if (!img || !c) return;
      const w = img.naturalWidth, h = img.naturalHeight;
      const stereo = lastSource === "steamvr" && w % 2 === 0;
      const library = lastSource === "shot";
      const wide = library && eye === "wide";
      const single = stereo && (eye === "left" || eye === "right");
      const sw = single ? w / 2 : wide ? Math.max(1, Math.min(w, Math.round(h * 16 / 9))) : w;
      const sh = wide ? Math.max(1, Math.min(h, Math.round(w * 9 / 16))) : h;
      const x = single ? (eye === "right" ? sw : 0) : Math.floor((w - sw) / 2);
      const y = Math.floor((h - sh) / 2);
      if ($("eyeSeg")) $("eyeSeg").hidden = !stereo && !library;
      doc?.querySelectorAll?.("[data-eye]").forEach(b => {
        const mode = b.dataset.eye;
        b.hidden = mode === "wide" ? !library || w * 9 === h * 16 : mode !== "both" && !stereo;
        b.classList.toggle("on", mode === eye);
        b.setAttribute("aria-pressed", String(mode === eye));
      });
      if ($("shotSize")) $("shotSize").textContent = `Source ${w} × ${h} · Save ${sw} × ${sh}` +
        (eye === "both" ? (stereo ? " · Both eyes" : " · Original file") : " · PNG crop");
      if (c.width !== sw || c.height !== sh) {
        c.width = sw; c.height = sh;
        if ($("viewer")) $("viewer").style.aspectRatio = `${sw} / ${sh}`;
        resetZoom = true;
      }
      if (resetZoom) setZoom(1);
      const ctx = c.getContext("2d");
      ctx.clearRect(0, 0, sw, sh);
      ctx.drawImage(img, x, y, sw, sh, 0, 0, sw, sh);
      if ($("asleep")) $("asleep").hidden = lastSource !== "steamvr" || !isBlank(ctx, sw, sh);
      c.hidden = false;
      if ($("viewerEmpty")) $("viewerEmpty").hidden = true;
      if ($("zoombar")) $("zoombar").hidden = false;
      if ($("srcBadge")) {
        $("srcBadge").hidden = false;
        $("srcBadge").textContent = lastShot?.label || SOURCE_LABEL[lastSource];
      }
    }

    async function capture() {
      if (video.ctl) toggleLive(false);
      const gen = ++viewGen;
      if (!live) $("viewer")?.classList.add("busy");
      let url = null;
      try {
        let url_ = "/api/screenshot?view=headset";
        let shotPanel = null;
        if (view === "flat") {
          shotPanel = deskPanel() || (await loadPanels(), deskPanel());
          if (!shotPanel) throw new Error(noPanelWhy());
          url_ = `/api/screenshot?view=panel&window=${shotPanel.window}&display=${encodeURIComponent(shotPanel.display)}`;
        }
        const r = await fetchFn(url_, { headers: { "X-Frame-UI": getUiKey() } });
        if (!r.ok) throw new Error((await r.json().catch(() => ({}))).error || `HTTP ${r.status}`);
        const source = r.headers.get("X-Capture-Source") || "gamescope";
        const blob = await r.blob();
        url = URLApi.createObjectURL(blob);
        const img = new ImageCtor();
        await new Promise((ok, bad) => { img.onload = ok; img.onerror = () => bad(new Error("not an image")); img.src = url; });
        if (gen !== viewGen) return true;
        if (!live || source !== lastSource) eye = "both";
        lastImg = img; lastSource = source;
        lastShot = { blob, file: `frame-${view}-${new Date().toISOString().replace(/[:.]/g, "-")}.png` };
        draw(!live);
        desk.shown = source === "panel" ? panelKey(shotPanel) : null;
        if (source === "panel" && $("srcBadge")) $("srcBadge").textContent = `Desktop · ${shotPanel?.name || "panel"}`;
        ctrlShow();
        if ($("stamp")) { $("stamp").hidden = false; $("stamp").textContent = new Date().toLocaleTimeString(); }
        if ($("saveBtn")) $("saveBtn").disabled = false;
        if ($("copyBtn")) $("copyBtn").disabled = false;
        return true;
      } catch (e) {
        if (gen !== viewGen) return false;
        log("Capture failed: " + e.message, "e");
        if (!live) toast("Capture failed: " + e.message, true);
        return false;
      } finally {
        if (url) URLApi.revokeObjectURL(url);
        if (gen === viewGen) $("viewer")?.classList?.remove("busy");
      }
    }

    async function liveLoop(gen = liveGen) {
      if (!live || gen !== liveGen) return;
      const ok = await capture();
      if (gen !== liveGen) return;
      liveFailures = ok ? 0 : liveFailures + 1;
      if (liveFailures >= 5) {
        toggleLive(false);
        toast(view === "flat" ? "Live stopped: couldn't capture the panel." : "Live stopped after 5 failed captures. Is the headset on?", true);
        return;
      }
      if (live) liveTimer = setTimer(() => liveLoop(gen), view === "headset" ? 300 : 700);
    }

    function toggleLive(on) {
      live = on;
      liveGen++;
      liveFailures = 0;
      $("liveBtn")?.classList.toggle("on", live);
      if ($("liveBadge")) $("liveBadge").hidden = !live;
      clearTimer(liveTimer);
      stopVideo();
      if (!live) return;
      if ("VideoDecoder" in win && (view === "headset" || deskPanel())) {
        const started = startVideo();
        const ctl = video.ctl;
        started.catch(e => {
          if (!live || ctl !== video.ctl || e.name === "AbortError") return;
          log("Live video failed: " + e.message, "e");
          toast("Live video failed, using captures instead: " + e.message, true);
          stopVideo();
          liveLoop();
        });
      } else liveLoop();
    }

    async function readObsPreview(obs, signal, onFrame) {
      const id = await obs.openPreview();
      if (id == null) return;
      const close = () => obs.closePreview(id).catch(() => {});
      if (signal.aborted) return close();
      signal.addEventListener("abort", close, { once: true });
      try {
        while (!signal.aborted) {
          const data = await obs.nextFrame(id);
          if (!data || signal.aborted) return;
          onFrame(data);
        }
      } finally {
        signal.removeEventListener("abort", close);
        if (!signal.aborted) close();
      }
    }

    async function startVideo() {
      const gen = ++video.gen, ctl = new AbortCtl();
      video.ctl = ctl;
      if ($("eyeSeg")) $("eyeSeg").hidden = true;
      if (!lastImg) $("viewer")?.classList.add("busy");
      let frames = 0, shown = 0, second = perf.now(), needKey = true, ts = 0;
      const c = $("canvas"), ctx = c.getContext("2d");
      const VideoDecoderCtor = win.VideoDecoder;
      const EncodedVideoChunkCtor = win.EncodedVideoChunk;
      const decoderOptions = {
        output: frame => {
          if (gen !== video.gen) return frame.close();
          if (c.width !== frame.displayWidth || c.height !== frame.displayHeight) {
            c.width = frame.displayWidth; c.height = frame.displayHeight;
            $("viewer").style.aspectRatio = `${c.width} / ${c.height}`;
            setZoom(1);
          }
          ctx.drawImage(frame, 0, 0);
          frame.close();
          if (!shown++) {
            viewGen++;
            lastImg = null; lastSource = "video"; lastShot = null;
            desk.shown = panelKey(panel); ctrlShow();
            $("viewer").classList.remove("busy");
            c.hidden = false; $("viewerEmpty").hidden = true; $("zoombar").hidden = false; $("asleep").hidden = true;
            $("srcBadge").hidden = false; $("srcBadge").textContent = `${video.label} · video`;
            $("stamp").hidden = false; $("saveBtn").disabled = $("copyBtn").disabled = false;
          }
          frames++;
          const now = perf.now();
          if (now - second >= 1000) {
            $("stamp").textContent = `${Math.round(frames * 1000 / (now - second))} fps`;
            frames = 0; second = now;
          }
        },
        error: e => log("Video decoder: " + e.message, "e"),
      };
      let dec = video.dec = new VideoDecoderCtor(decoderOptions);
      const panel = view === "flat" ? deskPanel() : null;
      desk.shown = null;
      video.label = panel ? `Desktop · ${panel.name || "panel"}` : "Headset view";
      const onAU = au => {
        const types = nalTypes(au), key = types.includes(5);
        if (dec.state === "unconfigured") {
          const sps = types.indexOf(7);
          if (sps < 0) return;
          let i = 0, n = -1;
          for (; i + 3 < au.length; i++) if (startCode(au, i) && ++n === sps) break;
          if (i + 6 >= au.length) return;
          const hex = [au[i + 4], au[i + 5], au[i + 6]].map(b => b.toString(16).padStart(2, "0")).join("");
          dec.configure({ codec: `avc1.${hex}`, optimizeForLatency: true });
        }
        if (dec.decodeQueueSize > 3) needKey = true;
        if (needKey && !key) return;
        needKey = false;
        dec.decode(new EncodedVideoChunkCtor({ type: key ? "key" : "delta", timestamp: ts, data: au }));
        ts += 1e6 / STREAM_FPS;
      };
      const obs = win.frameApp?.obs;
      if (view === "headset" && obsState.state === "running" && obsState.transport !== "srt" && obs?.openPreview) {
        // The desktop relay already has this image. Pull one complete video
        // frame at a time and leave the audio and OBS receiver untouched.
        video.shared = true;
        try {
          await readObsPreview(obs, ctl.signal, onAU);
        } catch (e) {
          if (!ctl.signal.aborted) log("OBS preview unavailable: " + e.message, "e");
        }
        if (ctl.signal.aborted) return;
        video.shared = false;
        needKey = true;
        if (dec.state !== "closed") dec.close();
        dec = video.dec = new VideoDecoderCtor(decoderOptions);
      }
      const query = panel ? `src=panel&window=${panel.window}&display=${encodeURIComponent(panel.display)}&${STREAM_QUERY}` : STREAM_QUERY;
      const r = await fetchFn(`/api/stream?${query}`, { headers: { "X-Frame-UI": getUiKey() }, signal: ctl.signal });
      if (!r.ok) throw new Error((await r.json().catch(() => ({}))).error || `HTTP ${r.status}`);
      const reader = r.body.getReader();
      let buf = new Uint8Array(0), scan = 0, auStart = -1;
      for (;;) {
        const { value, done } = await reader.read();
        if (done || gen !== video.gen) break;
        const next = new Uint8Array(buf.length + value.length);
        next.set(buf); next.set(value, buf.length);
        buf = next;
        if (buf.length > 8 << 20) throw new Error("the stream isn't split into frames");
        for (; scan + 3 < buf.length; scan++) {
          if (!startCode(buf, scan) || (buf[scan + 3] & 0x1f) !== 9) continue;
          if (auStart >= 0) onAU(buf.subarray(auStart, scan));
          auStart = scan;
          scan += 3;
        }
        if (auStart > 0) { buf = buf.slice(auStart); scan -= auStart; auStart = 0; }
      }
      if (gen === video.gen && live) throw new Error(shown ? "the stream ended" : "no video arrived");
    }

    function stopVideo() {
      video.gen++;
      if (video.ctl) video.ctl.abort();
      if (video.dec && video.dec.state !== "closed") video.dec.close();
      video.ctl = video.dec = null;
      video.shared = false;
      $("viewer")?.classList?.remove("busy");
      if (lastSource === "video") {
        if ($("srcBadge")) $("srcBadge").textContent = `${video.label || "Headset view"} · video (stopped)`;
        if ($("stamp")) $("stamp").hidden = true;
      }
      if ($("eyeSeg")) $("eyeSeg").hidden = !lastImg || !["steamvr", "shot"].includes(lastSource);
    }

    function clearViewerState() {
      viewGen++;
      lastImg = null; lastShot = null; lastSource = null; eye = "both";
      if ($("eyeSeg")) $("eyeSeg").hidden = true;
      if ($("canvas")) $("canvas").hidden = true;
      if ($("viewerEmpty")) $("viewerEmpty").hidden = false;
      if ($("zoombar")) $("zoombar").hidden = true;
      ["stamp", "srcBadge", "asleep"].forEach(id => { if ($(id)) $(id).hidden = true; });
      if ($("saveBtn")) $("saveBtn").disabled = true;
      if ($("copyBtn")) $("copyBtn").disabled = true;
    }

    async function copyImage(blob) {
      if (win.frameApp?.writeImage) {
        if (!await win.frameApp.writeImage(new Uint8Array(await (await blob).arrayBuffer()))) throw new Error("the app refused the image");
        return { message: "Copied the image" };
      }
      if (!nav.clipboard?.write || !win.ClipboardItem) throw new Error("This browser can't copy images here");
      await nav.clipboard.write([new win.ClipboardItem({ "image/png": Promise.resolve(blob).then(pngBlob) })]);
      return { message: "Copied the image" };
    }

    async function pngBlob(blob) {
      if (blob.type === "image/png") return blob;
      const bmp = await win.createImageBitmap(blob);
      const c = doc.createElement("canvas");
      c.width = bmp.width; c.height = bmp.height;
      c.getContext("2d").drawImage(bmp, 0, 0);
      bmp.close();
      return new Promise((ok, bad) => c.toBlob(b => b ? ok(b) : bad(new Error("couldn't encode the image")), "image/png"));
    }

    function download(blob, name) {
      if (savesToDevice()) return act("Save image", () => saveToDevice([{ blob, name }]));
      const a = doc.createElement("a");
      a.href = URLApi.createObjectURL(blob);
      a.download = name;
      a.click();
      setTimer(() => URLApi.revokeObjectURL(a.href), 1000);
    }

    const original = () => lastShot && eye === "both";
    const copyViewer = () => act("Copy image", () => copyImage(original() ? lastShot.blob
      : new Promise((ok, bad) => $("canvas").toBlob(b => b ? ok(b) : bad(new Error("couldn't encode the image")), "image/png"))));

    function copyText(text) {
      if (!nav.clipboard?.writeText) throw new Error("This browser can't copy here");
      return nav.clipboard.writeText(text);
    }

    // ---- Desktop panel picker ----
    function noPanelWhy() {
      if (desk.error) return "Couldn't list the headset's panels: " + desk.error;
      return desk.why || "No app panel is open in the headset. Open the desktop or an app in the headset, then try again.";
    }

    function deskPanel() {
      const want = desk.pick || desk.focus;
      return desk.panels.find(p => panelKey(p) === want) || (!desk.pick && !desk.focus && desk.panels[0]) || null;
    }

    async function loadPanels() {
      const request = ++desk.request;
      try {
        const before = panelKey(deskPanel());
        const r = await api("/api/panels");
        if (request !== desk.request) return;
        desk.panels = r.panels || []; desk.loaded = true; desk.error = "";
        desk.why = r.why || "";
        desk.focus = r.focus ? `${r.focus_display}/${r.focus}` : null;
        if (desk.pick && !desk.panels.some(p => panelKey(p) === desk.pick)) desk.pick = "";
        renderPanelPick();
        const now = panelKey(deskPanel());
        if (view === "flat" && live && now !== before) { toggleLive(false); toggleLive(true); }
        ctrlShow();
      } catch (e) {
        if (request !== desk.request || e.stale) return;
        if (!e.offline && e.message !== desk.error) log("Couldn't list the headset's panels: " + e.message, "e");
        desk.error = e.message;
        ctrlShow();
      }
    }

    function watchPanels() {
      const watch = ++desk.watch;
      clearTimer(desk.timer);
      if (view !== "flat") return;
      loadPanels().finally(() => {
        if (view === "flat" && watch === desk.watch) {
          desk.timer = setTimer(watchPanels, doc && doc.hidden ? 10000 : 3000);
        }
      });
    }

    function renderPanelPick() {
      const sel = $("panelPick");
      if (!sel) return;
      sel.innerHTML = `<option value="">${desk.focus ? "Panel in use" : "Panel in use (none yet)"}</option>` +
        desk.panels.map(p => `<option value="${esc(panelKey(p))}">${esc(p.name || "Untitled")}${p.focused ? " (in use)" : ""}</option>`).join("");
      sel.value = desk.pick;
    }

    // ---- Steam screenshots & context menu ----
    function shotApp(appid) {
      if (String(appid) === STEAMVR_APPID) return "SteamVR";
      const g = shared.state?.games?.find(x => String(x.appid) === String(appid));
      return g ? g.name : `App ${appid}`;
    }

    async function shotBlob(id, thumb) {
      const r = await fetchFn(`/api/shots/image?id=${encodeURIComponent(id)}${thumb ? "&thumb=1" : ""}`,
        { headers: { "X-Frame-UI": getUiKey() } });
      if (!r.ok) throw new Error((await r.json().catch(() => ({}))).error || `HTTP ${r.status}`);
      return r.blob();
    }

    function shotThumb(id) {
      const thumbs = shots.thumbs;
      if (!thumbs.has(id)) {
        const p = shotBlob(id, true).then(b => URLApi.createObjectURL(b));
        p.catch(() => { if (thumbs.get(id) === p) thumbs.delete(id); });
        thumbs.set(id, p);
      }
      return thumbs.get(id);
    }

    function loadShots(quiet) {
      if (shots.loading) {
        const again = () => loadShots();
        return quiet === true ? shots.loading : shots.loading.then(again, again);
      }
      const p = readShots(quiet === true).finally(() => { if (shots.loading === p) shots.loading = null; });
      return shots.loading = p;
    }

    function resetShots() {
      closeMenu();
      shots.gen++; shots.fill++; shots.loading = null; shots.list = []; shots.sig = null;
      for (const p of shots.thumbs.values()) p.then(u => URLApi.revokeObjectURL(u), () => {});
      shots.thumbs = new Map();
    }

    async function readShots(quiet) {
      const dirty = getTabDirty();
      if (dirty) dirty.shots = false;
      const gen = shots.gen;
      if (!quiet && $("shotsRefresh")) $("shotsRefresh").disabled = true;
      let got;
      try {
        got = await api("/api/shots");
      } catch (e) {
        if (gen === shots.gen) {
          if (dirty && (!quiet || shots.sig === null)) dirty.shots = true;
          if (!quiet) { shots.sig = null; if ($("shotGrid")) failed($("shotGrid"), e); }
        }
        return;
      } finally { if ($("shotsRefresh")) $("shotsRefresh").disabled = false; }
      if (gen !== shots.gen) return;
      ({ shots: shots.list, folder: shots.folder } = got);
      const sig = JSON.stringify(shots.list.map(s => [s.id, s.saved, shotApp(s.appid)]));
      if (sig !== shots.sig) { shots.sig = sig; drawShots(); }
      fillThumbs(quiet);
    }

    async function fillThumbs(quiet) {
      if (!doc) return;
      const run = ++shots.fill;
      if (!quiet) for (const img of doc.querySelectorAll("#shotGrid img[data-failed]")) delete img.dataset.failed;
      for (const img of doc.querySelectorAll("#shotGrid img[data-shot]:not([src])" + (quiet ? ":not([data-failed])" : ""))) {
        const s = shots.list[+img.dataset.shot];
        let url;
        try { url = await shotThumb(s.id); } catch { img.alt = "Preview failed"; img.dataset.failed = 1; }
        if (run !== shots.fill) return;
        if (url) img.src = url;
      }
    }

    function drawShots() {
      const ids = new Set(shots.list.map(s => s.id));
      for (const [id, p] of shots.thumbs) {
        if (!ids.has(id)) { shots.thumbs.delete(id); p.then(u => URLApi.revokeObjectURL(u), () => {}); }
      }
      const unsaved = shots.list.filter(s => !s.saved).length;
      if ($("shotCount")) {
        $("shotCount").textContent = shots.list.length ? `${shots.list.length} on the Frame` + (unsaved && !HOST.mobile ? ` · ${unsaved} not on this ${HOST.computer}` : "") : "";
      }
      if ($("shotsSaveNew")) $("shotsSaveNew").disabled = HOST.mobile ? !shots.list.length : !unsaved;
      if ($("shotGrid")) {
        $("shotGrid").innerHTML = shots.list.length ? shots.list.map((s, i) => `<div class="shot-card" data-card="${i}">
            <img class="thumb" data-shot="${i}" alt="Screenshot from ${esc(shotApp(s.appid))}" title="Open in the viewer (right-click for more)">
            <div class="row"><div class="grow">
                <div class="t">${esc(shotApp(s.appid))}</div>
                <div class="s" title="${esc(new Date(s.time * 1000).toLocaleString())}">${esc(shotTime(s.time))}</div></div>
              <button class="small" data-shot-copy="${i}" title="Copy the image to the clipboard">Copy</button>
              ${s.saved && !HOST.mobile ? `<span class="tag">On ${HOST.computer}</span>` : `<button class="small" data-shot-save="${i}">Save</button>`}
            </div></div>`).join("")
          : `<div class="sub">No screenshots on the Frame yet.</div>`;
      }
    }

    async function openShot(s) {
      if (live) toggleLive(false);
      const gen = ++viewGen;
      $("viewer")?.classList.add("busy");
      let url = null;
      try {
        const blob = await shotBlob(s.id, false);
        url = URLApi.createObjectURL(blob);
        const img = new ImageCtor();
        await new Promise((ok, bad) => { img.onload = ok; img.onerror = () => bad(new Error("not an image")); img.src = url; });
        if (gen !== viewGen) return;
        lastImg = img; lastSource = "shot"; eye = "both";
        lastShot = { blob, file: s.file, label: `Screenshot · ${shotApp(s.appid)}` };
        desk.shown = null;
        draw(true);
        if ($("stamp")) { $("stamp").hidden = false; $("stamp").textContent = new Date(s.time * 1000).toLocaleString(); }
        if ($("saveBtn")) $("saveBtn").disabled = false;
        if ($("copyBtn")) $("copyBtn").disabled = false;
        if (loc) loc.hash = "view";
        if (hooks.showPage) hooks.showPage();
      } catch (e) {
        if (gen === viewGen) toast("Couldn't open the screenshot: " + e.message, true);
      } finally {
        if (url) URLApi.revokeObjectURL(url);
        if (gen === viewGen) $("viewer")?.classList.remove("busy");
      }
    }

    async function saveShots(list, btn) {
      if (!list.length) return;
      if (HOST.mobile && savesToDevice()) {
        return act(`Save ${list.length} screenshot${list.length === 1 ? "" : "s"}`,
          async () => saveToDevice(await Promise.all(list.map(async s => ({ blob: await shotBlob(s.id, false), name: s.file })))), btn);
      }
      const res = await act(`Save ${list.length} screenshot${list.length === 1 ? "" : "s"}`,
        () => api("/api/shots/save", { ids: list.map(s => s.id) }), btn);
      if (res) loadShots();
    }

    const copyShot = (s, btn) => act("Copy screenshot", () => copyImage(shotBlob(s.id, false)), btn);

    function closeMenu(back) {
      if (!doc || !doc.querySelector) return;
      const menu = doc.querySelector(".ctx-menu");
      if (!menu) return;
      menu.remove();
      if (back === true && menu.opener?.isConnected) menu.opener.focus();
    }

    function showMenu(e, items) {
      if (!doc) return;
      closeMenu();
      const menu = doc.createElement("div");
      menu.className = "ctx-menu";
      menu.setAttribute("role", "menu");
      menu.opener = doc.activeElement;
      for (const it of items) {
        if (!it) { menu.append(doc.createElement("hr")); continue; }
        const b = doc.createElement("button");
        b.textContent = it[0];
        b.setAttribute("role", "menuitem");
        b.onclick = () => { closeMenu(); it[1](); };
        menu.append(b);
      }
      (doc.fullscreenElement || doc.body).append(menu);
      const r = menu.getBoundingClientRect();
      menu.style.left = Math.max(4, Math.min(e.clientX, win.innerWidth - r.width - 4)) + "px";
      menu.style.top = Math.max(4, Math.min(e.clientY, win.innerHeight - r.height - 4)) + "px";
      menu.querySelector("button").focus();
    }

    function shouldPollShots() {
      return !(doc && doc.hidden) && !!shared.online && (getPage() === "capture" || !!(autoSync.s && autoSync.s.screenshots));
    }

    // ---- Auto-sync ----
    function renderAutoSync(s) {
      autoSync.s = s;
      if ($("syncShots")) $("syncShots").checked = s.screenshots;
      if ($("syncClips")) $("syncClips").checked = s.clips;
      if ($("syncResume")) $("syncResume").hidden = !(s.paused || s.error);
      const on = s.screenshots || s.clips, lines = [];
      if (s.paused) lines.push(s.paused);
      else if (s.error) lines.push(`Last problem: ${s.error}`);
      if (s.running || s.pending) lines.push("Copying…");
      if (s.copied_time) lines.push(`Last copied ${s.copied} file${s.copied === 1 ? "" : "s"} on ${syncWhen(s.copied_time)}.`);
      if (on && s.checked) lines.push(`Last checked ${syncWhen(s.checked)}.`);
      if (on && s.waiting) lines.push(`${s.waiting} clip${s.waiting === 1 ? " is" : "s are"} still being written; copied once Steam finishes.`);
      for (const [key, kind, label] of [["screenshots", "shots", "screenshots"], ["clips", "clips", "Steam clips"]]) {
        const since = s.sinceByKind?.[kind] ?? s.since;
        if (s[key] && since) lines.push(`Copying new ${label} since ${syncWhen(since)}.`);
      }
      if ($("syncStatus")) $("syncStatus").textContent = lines.length ? lines.join(" ") : "Off.";
      for (const [id, key, what] of [["shotsSyncNote", "screenshots", "New screenshots"], ["clipsSyncNote", "clips", "New Steam clips"]]) {
        if ($(id)) {
          $(id).hidden = !s[key] || !!HOST.mobile;
          $(id).innerHTML = s.paused ? `${esc(s.paused)} <a href="#autoSync">Settings</a>`
            : `${what} are copied to this ${esc(HOST.computer)} automatically${s.copied_time ? `; last copy ${esc(syncWhen(s.copied_time))}` : ""}. <a href="#autoSync">Change</a>`;
        }
      }
      if (autoSync.copied !== null && s.copied_time !== autoSync.copied) {
        if (getPage() === "capture") { loadShots(true); if (!HOST.mobile) loadClips(); }
        else {
          const dirty = getTabDirty();
          if (dirty) { dirty.shots = true; dirty.clips = true; }
        }
      }
      autoSync.copied = s.copied_time;
    }

    async function loadAutoSync() {
      try { renderAutoSync(await api("/api/autosync")); } catch {}
    }

    async function setAutoSync(body, label) {
      try { renderAutoSync(await api("/api/autosync", body)); }
      catch (e) { toast(`${label} failed: ${e.message}`, true); loadAutoSync(); }
    }

    // ---- Recording & OBS relay ----
    function showRec(s) {
      const was = rec.state;
      rec.state = s.state;
      const busy = ["starting", "recording", "stopping", "saving"].includes(s.state);
      const b = $("recBtn");
      if (b) {
        b.textContent = s.state === "recording" ? "Stop" : "Record";
        b.classList.toggle("on", s.state === "recording");
        b.disabled = busy && s.state !== "recording";
      }
      const line = $("recStatus");
      if (line) {
        line.textContent = s.state === "recording" ? `Recording ${clock(s.elapsed || 0)} (stops by itself at ${clock(s.limit)})` +
          (s.audio ? "" : ". No sound: the Frame's audio couldn't be read, so this is video only.")
          : s.state === "starting" ? "Starting the recording…"
          : s.state === "stopping" ? "Stopping the recording…"
          : s.state === "saving" ? `Copying the recording to this ${HOST.computer}…`
          : s.state === "saved" ? s.message
          : s.state === "failed" ? `Recording failed: ${s.error}` : "";
        line.hidden = !line.textContent;
      }
      if (was !== s.state && was !== "idle" && s.state === "saved") { log(s.message, "ok"); toast(s.message); }
      if (was !== s.state && was !== "idle" && was !== "starting" && s.state === "failed") {
        const msg = line ? line.textContent : `Recording failed: ${s.error}`;
        log(msg, "e"); toast(msg, true);
      }
      clearTimer(rec.timer);
      if (busy) rec.timer = setTimer(pollRec, 1000);
    }

    async function pollRec() {
      if (HOST.mobile) return;
      clearTimer(rec.timer);
      const request = ++rec.request;
      try {
        const s = await api("/api/record");
        if (request === rec.request) showRec(s);
      } catch {
        if (request === rec.request && rec.state !== "idle") rec.timer = setTimer(pollRec, 3000);
      }
    }

    // ---- Steam clips ----
    async function loadClips() {
      if (HOST.mobile) return;
      const dirty = getTabDirty();
      if (dirty) dirty.clips = false;
      const gen = clipsState.gen;
      if ($("clipsRefresh")) $("clipsRefresh").disabled = true;
      let got;
      try { got = await api("/api/clips"); }
      catch (e) {
        if (gen === clipsState.gen) {
          if (dirty) dirty.clips = true;
          if ($("clipList")) failed($("clipList"), e);
        }
        return;
      } finally { if ($("clipsRefresh")) $("clipsRefresh").disabled = false; }
      if (gen !== clipsState.gen) return;
      clipsState.list = got.clips;
      drawClips();
    }

    function resetClips() {
      clipsState.gen++; clipsState.list = [];
      if ($("clipCount")) $("clipCount").textContent = "";
      if ($("clipList")) $("clipList").innerHTML = `<div class="sub">Loading…</div>`;
    }

    function drawClips() {
      const list = clipsState.list;
      if ($("clipCount")) $("clipCount").textContent = list.length ? `${list.length} on the Frame` : "";
      if ($("clipList")) {
        $("clipList").innerHTML = list.length ? list.map((c, i) => `<div class="item"><div class="grow">
            <div class="t">${esc(c.appid ? shotApp(c.appid) : "Steam recording")} · ${c.kind === "clip" ? "Clip" : "Background recording"}</div>
            <div class="s" title="${esc(new Date(c.time * 1000).toLocaleString())}">${esc([shotTime(c.time), c.duration ? clock(c.duration) : "",
              megabytes(c.size), c.gaps ? `${c.gaps} pieces missing` : ""].filter(Boolean).join(" · "))}</div></div>
            ${c.saved ? `<span class="tag">On ${HOST.computer}</span>` : ""}
            <button class="small" data-clip-export="${i}"${clipsState.exporting.has(c.id) ? " disabled" : ""}>${c.saved ? "Export again" : "Export"}</button>
          </div>`).join("")
          : `<div class="sub">No Steam clips or background recordings on the Frame.</div>`;
      }
    }

    async function exportClip(c, btn) {
      const label = `Export ${c.file}`;
      clipsState.exporting.add(c.id); if (btn) btn.disabled = true;
      log(label + "…"); toast(label + "…");
      try {
        const { job } = await api("/api/clips/export", { id: c.id });
        for (let misses = 0; ;) {
          await new Promise(ok => setTimer(ok, 1500));
          let j;
          try { j = await api(`/api/job?id=${encodeURIComponent(job)}`); misses = 0; }
          catch (e) { if (++misses >= 20 || /no such job/.test(e.message)) throw e; continue; }
          if (!j.done) continue;
          if (j.error) throw new Error(j.error);
          log(j.message, "ok"); toast(j.message);
          break;
        }
      } catch (e) {
        log(`${label} failed: ${e.message}`, "e"); toast(`${label} failed: ${e.message}`, true);
      } finally { clipsState.exporting.delete(c.id); loadClips(); }
    }

    function bindEvents() {
      if ($("zoomIn")) $("zoomIn").onclick = () => setZoom(zoom * 1.5);
      if ($("zoomOut")) $("zoomOut").onclick = () => setZoom(zoom / 1.5);
      if ($("zoomFit")) $("zoomFit").onclick = () => setZoom(1);
      if ($("fullBtn")) {
        $("fullBtn").onclick = () => {
          if (doc?.fullscreenElement) return doc.exitFullscreen();
          if ($("viewer")?.requestFullscreen && !isTouch()) return $("viewer").requestFullscreen().catch(() => $("viewer").classList.toggle("immersive"));
          $("viewer")?.classList.toggle("immersive");
          setZoom(1);
        };
      }
      if (doc?.addEventListener) {
        doc.addEventListener("fullscreenchange", () => { setZoom(1); closeMenu(); });
        doc.addEventListener("keydown", e => {
          const menu = doc.querySelector?.(".ctx-menu");
          if (menu) {
            if (e.key === "Escape" || e.key === "Tab") { e.preventDefault(); return closeMenu(true); }
            if (e.key !== "ArrowDown" && e.key !== "ArrowUp") return;
            e.preventDefault();
            const items = [...menu.querySelectorAll("button")];
            const at = items.indexOf(doc.activeElement), step = e.key === "ArrowDown" ? 1 : -1;
            items[at < 0 ? (step > 0 ? 0 : items.length - 1) : (at + step + items.length) % items.length].focus();
            return;
          }
          if (getPage() !== "capture" || /INPUT|TEXTAREA|SELECT/.test(doc.activeElement?.tagName || "") || e.metaKey || e.ctrlKey) return;
          if (isCtrlOn() && doc.activeElement === $("viewer")) return;
          if (e.key === "c") return $("ctrlBtn")?.click();
          if ($("canvas")?.hidden) return;
          if (e.key === "+" || e.key === "=") setZoom(zoom * 1.5);
          else if (e.key === "-") setZoom(zoom / 1.5);
          else if (e.key === "0") setZoom(1);
          else if (e.key === "f") $("fullBtn")?.click();
        });
        doc.addEventListener("pointerdown", e => { if (!e.target?.closest?.(".ctx-menu")) closeMenu(); }, true);
        doc.addEventListener("visibilitychange", () => { if (shouldPollShots()) loadShots(true); });
      }
      if ($("viewer")?.addEventListener) {
        $("viewer").addEventListener("wheel", e => {
          if ($("canvas")?.hidden || isCtrlOn()) return;
          e.preventDefault();
          const v = $("viewer").getBoundingClientRect();
          setZoom(zoom * Math.exp(-e.deltaY * 0.002), e.clientX - v.left, e.clientY - v.top);
        }, { passive: false });
      }
      if ($("canvas")?.addEventListener) {
        $("canvas").addEventListener("dblclick", e => {
          if (isCtrlOn()) return;
          const v = $("viewer").getBoundingClientRect();
          setZoom(zoom > 1 ? 1 : 2.5, e.clientX - v.left, e.clientY - v.top);
        });
        $("canvas").addEventListener("pointerdown", e => {
          if (zoom === 1 || isCtrlOn()) return;
          const start = { x: e.clientX - panX, y: e.clientY - panY };
          $("viewer").classList.add("panning");
          $("canvas").setPointerCapture(e.pointerId);
          const move = ev => { panX = ev.clientX - start.x; panY = ev.clientY - start.y; setZoom(zoom); };
          const up = () => { $("viewer").classList.remove("panning"); $("canvas").removeEventListener("pointermove", move); };
          $("canvas").addEventListener("pointermove", move);
          $("canvas").addEventListener("pointerup", up, { once: true });
        });
        $("canvas").oncontextmenu = e => {
          if (isCtrlOn() || $("saveBtn")?.disabled) return;
          e.preventDefault();
          showMenu(e, [["Copy image", copyViewer], ["Save image", () => $("saveBtn").click()]]);
        };
      }
      if ($("shotBtn")) $("shotBtn").onclick = () => capture();
      if ($("testCapture")) $("testCapture").onclick = async () => {
        if (live) toggleLive(false);
        clearViewerState();
        setView("headset");
        if (loc) loc.hash = "view";
        hooks.showPage?.();
        $("testCapture").disabled = true;
        try { await capture(); } finally { $("testCapture").disabled = false; }
      };
      if ($("liveBtn")) $("liveBtn").onclick = () => toggleLive(!live);
      if ($("saveBtn")) {
        $("saveBtn").onclick = () => {
          if (original()) return download(lastShot.blob, lastShot.file);
          const name = lastShot ? lastShot.file.replace(/\.[^.]+$/, `-${eye}.png`)
            : `frame-${view}-${new Date().toISOString().replace(/[:.]/g, "-")}.png`;
          $("canvas").toBlob(b => {
            if (!b) return toast("Couldn't encode the image", true);
            download(b, name);
          }, "image/png");
        };
      }
      if ($("copyBtn")) $("copyBtn").onclick = copyViewer;
      if (doc?.querySelectorAll) {
        doc.querySelectorAll("[data-view]").forEach(b => b.onclick = () => setView(b.dataset.view));
        doc.querySelectorAll("[data-eye]").forEach(b => b.onclick = () => setEye(b.dataset.eye));
      }
      if ($("panelPick")) {
        $("panelPick").onchange = () => {
          desk.pick = $("panelPick").value;
          ctrlShow();
          if (live) { toggleLive(false); toggleLive(true); } else if (lastImg || lastSource) capture();
        };
      }
      if ($("shotGrid")) {
        $("shotGrid").onclick = e => {
          const img = e.target.closest("img[data-shot]");
          if (img) return openShot(shots.list[+img.dataset.shot]);
          const c = e.target.closest("[data-shot-copy]");
          if (c) return copyShot(shots.list[+c.dataset.shotCopy], c);
          const b = e.target.closest("[data-shot-save]");
          if (b) saveShots([shots.list[+b.dataset.shotSave]], b);
        };
        $("shotGrid").oncontextmenu = e => {
          const card = e.target.closest("[data-card]");
          if (!card) return;
          e.preventDefault();
          const s = shots.list[+card.dataset.card];
          const items = [
            ["Open in viewer", () => openShot(s)],
            ["Copy image", () => copyShot(s)],
          ];
          if (!s.saved || HOST.mobile) items.push(null, [`Save to ${HOST.computer}`, () => saveShots([s])]);
          else {
            items.push(null);
            items.push([`Show in ${!HOST.fileManager || HOST.fileManager === "your file manager" ? "folder" : HOST.fileManager}`,
              () => act("Show screenshot", () => api("/api/open", { what: "shot", id: s.id }))]);
            items.push(["Copy file path", () => act("Copy file path", async () => {
              await copyText(s.localPath);
              return { message: "Copied the file path" };
            })]);
          }
          items.push(null, ["Copy file name", () => act("Copy file name", async () => {
            await copyText(s.file);
            return { message: "Copied " + s.file };
          })]);
          showMenu(e, items);
        };
      }
      if (win?.addEventListener) {
        win.addEventListener("blur", closeMenu);
        win.addEventListener("scroll", closeMenu, true);
      }
      if ($("shotsRefresh")) $("shotsRefresh").onclick = () => loadShots();
      if ($("shotsSaveNew")) $("shotsSaveNew").onclick = e => saveShots(shots.list.filter(s => !s.saved), e.currentTarget);
      if ($("shotsFolder")) $("shotsFolder").onclick = e => act($("shotsFolder").textContent, () => api("/api/open", { what: "shots" }), e.currentTarget);
      if ($("syncShots")) $("syncShots").onchange = e => setAutoSync({ action: "settings", screenshots: e.target.checked }, "Saving");
      if ($("syncClips")) $("syncClips").onchange = e => setAutoSync({ action: "settings", clips: e.target.checked }, "Saving");
      if ($("syncNow")) $("syncNow").onclick = async e => { const r = await act("Copy everything now", () => api("/api/autosync", { action: "now" }), e.currentTarget); if (r) renderAutoSync(r); };
      if ($("syncResume")) $("syncResume").onclick = async e => { const r = await act("Resume copying", () => api("/api/autosync", { action: "resume" }), e.currentTarget); if (r) renderAutoSync(r); };
      if ($("recBtn")) {
        $("recBtn").onclick = async e => {
          const start = rec.state !== "recording";
          rec.request++;
          showRec({ state: start ? "starting" : "stopping" });
          clearTimer(rec.timer);
          const res = await act(start ? "Start recording" : "Stop recording",
            () => api("/api/record", { action: start ? "start" : "stop" }), e.currentTarget);
          if (res) showRec(res); else pollRec();
        };
      }
      if (win.frameApp?.obs && $("obsControl")) {
        const obs = win.frameApp.obs;
        const wrap = $("obsControl"), button = $("obsBtn"), status = $("obsStatus");
        let revision = 0;
        const port = $("obsPort"), input = $("obsUrl");
        const destLan = $("obsDestLan"), destLocal = $("obsDestLocal"), receiver = $("obsReceiver");
        const transport = $("obsTransport"), copyUrl = $("obsCopyUrl");
        const direct = () => destLan.checked && transport.value !== "udp";
        // Restore the destination, but never opt back into cleartext LAN output.
        transport.value = "srt";
        let key;
        // Remember where the streamer sends so they need not retype the IP.
        const RECEIVER_KEY = "frameControl.obsReceiver";
        let storage = null;
        try { storage = deps.localStorage !== undefined ? deps.localStorage : win.localStorage || null; } catch { storage = null; }
        try {
          const saved = JSON.parse(storage?.getItem(RECEIVER_KEY) || "null");
          if (saved && typeof saved.ip === "string") receiver.value = saved.ip;
          if (saved?.mode === "lan") { destLan.checked = true; destLocal.checked = false; }
        } catch { /* storage unavailable or corrupt: start from defaults */ }
        const saveReceiver = () => {
          const ip = receiver.value.trim();
          if (!/^[0-9.]{0,15}$/.test(ip)) return;
          try { storage?.setItem(RECEIVER_KEY, JSON.stringify({ mode: destLan.checked ? "lan" : "local", ip })); } catch { /* ignore */ }
        };
        port.oninput = () => {
          const lan = destLan.checked;
          input.hidden = direct();
          input.value = direct() ? "" : `udp://${lan ? "0.0.0.0" : "127.0.0.1"}:${port.value}`;
          copyUrl.textContent = direct() ? "Copy private SRT URL" : "Copy URL";
          copyUrl.disabled = direct() && port.disabled && !key;
          $("obsReceiverRow").hidden = $("obsUrlNote").hidden = !lan;
          $("obsLanWarning").hidden = !lan || direct();
          $("obsSrtHint").hidden = !direct();
          $("obsUdpHint").hidden = direct();
        };
        destLan.onchange = destLocal.onchange = transport.onchange = () => {
          key = undefined;
          if (!destLan.checked) transport.value = "srt";
          port.oninput();
          saveReceiver();
        };
        receiver.onchange = () => { key = undefined; saveReceiver(); };
        port.onchange = () => { key = undefined; };
        port.oninput();
        copyUrl.onclick = e => act("Copy OBS URL", async () => {
          if (!port.reportValidity()) return;
          if (!direct()) return copyText(input.value);
          // Keep the private URL out of the DOM, storage, status and telemetry.
          const passphrase = key || Array.from(win.crypto.getRandomValues(new Uint8Array(32)),
            b => b.toString(16).padStart(2, "0")).join("");
          await copyText(`srt://0.0.0.0:${port.value}?mode=listener&pbkeylen=32&enforced_encryption=1&passphrase=${passphrase}`);
          key = passphrase;
        }, e.currentTarget);
        $("obsCopyFormat").onclick = e => act("Copy OBS format", () => copyText("mpegts"), e.currentTarget);
        const showObs = next => {
          if (!next) return;
          revision++;
          const wasRunning = obsState.state === "running" && obsState.transport !== "srt";
          obsState = next;
          const running = next.state === "running" && next.transport !== "srt";
          if (live && video.ctl && view === "headset" && obs.openPreview &&
              wasRunning !== running && video.shared !== running) {
            toggleLive(true);
          }
          wrap.hidden = !next.supported;
          const active = next.state === "starting" || next.state === "running";
          button.textContent = active ? "Stop OBS source" : "Start OBS source";
          button.disabled = next.state === "stopping";
          transport.disabled = port.disabled = destLan.disabled = destLocal.disabled = receiver.disabled = active || next.state === "stopping";
          if (port.disabled && next.port) {
            port.value = next.port;
            if (next.receiver) {
              const lan = next.receiver !== "127.0.0.1";
              destLan.checked = lan; destLocal.checked = !lan;
              if (lan) {
                receiver.value = next.receiver;
                transport.value = next.transport || "udp";
              }
            }
          }
          port.oninput();
          status.textContent = next.state === "starting" ? "Connecting to the Frame and waiting for video…"
            : next.state === "running" && next.transport === "srt" ? `Sending ${next.alias} view and sound directly to ${next.receiver}:${next.port} over encrypted SRT`
            : next.state === "running" ? `Sending ${next.alias} view and sound to udp://${next.receiver || "127.0.0.1"}:${next.port || 15099}`
            : next.state === "stopping" ? "Stopping the OBS source…"
            : next.state === "failed" ? next.error : "";
        };
        obs.onState(showObs);
        obs.status().then(next => { if (!revision) showObs(next); }).catch(() => {});
        button.onclick = async e => {
          const before = revision;
          const stopping = obsState.state === "starting" || obsState.state === "running";
          if (!stopping && !port.reportValidity()) return;
          const target = destLan.checked ? receiver.value.trim() : "127.0.0.1";
          if (!stopping && destLan.checked) { receiver.value = target; saveReceiver(); }
          if (!stopping && direct() && !key) {
            status.textContent = "In OBS setup, copy the private SRT URL and open it in OBS first.";
            return;
          }
          const result = await act(stopping ? "Stop OBS source" : "Start OBS source",
            () => stopping ? obs.stop() : direct() ? obs.start(Number(port.value), target, "srt", key)
              : obs.start(Number(port.value), target), e.currentTarget);
          if (result && revision === before) showObs(result);
        };
      }
      if ($("clipList")) {
        $("clipList").onclick = e => {
          const b = e.target.closest("[data-clip-export]");
          if (b) exportClip(clipsState.list[+b.dataset.clipExport], b);
        };
      }
      if ($("clipsRefresh")) $("clipsRefresh").onclick = () => loadClips();
      if ($("videosFolder")) $("videosFolder").onclick = e => act($("videosFolder").textContent, () => api("/api/open", { what: "videos" }), e.currentTarget);
      if (deps.startPolling !== false) {
        shotsPollInterval = setInt(() => { if (shouldPollShots()) loadShots(true); }, SHOTS_POLL_MS);
        autoSyncInterval = setInt(() => {
          const s = autoSync.s;
          if (!(doc && doc.hidden) && s && (s.screenshots || s.clips || s.pending || s.running)) loadAutoSync();
        }, 20000);
        if (shotsPollInterval && typeof shotsPollInterval.unref === "function") shotsPollInterval.unref();
        if (autoSyncInterval && typeof autoSyncInterval.unref === "function") autoSyncInterval.unref();
      }
    }

    function destroy() {
      clearTimer(liveTimer); liveTimer = null;
      clearTimer(desk.timer); desk.timer = null;
      clearTimer(rec.timer); rec.timer = null;
      clearInt(shotsPollInterval); shotsPollInterval = null;
      clearInt(autoSyncInterval); autoSyncInterval = null;
      stopVideo();
    }

    if (deps.bind !== false) bindEvents();

    return {
      HINTS, SOURCE_LABEL, STREAM_QUERY, STREAM_FPS, STEAMVR_APPID, SHOTS_POLL_MS,
      video, desk, shots, autoSync, rec, clipsState,
      get view() { return view; },
      set view(v) { view = v; },
      get eye() { return eye; },
      set eye(v) { eye = v; },
      get live() { return live; },
      set live(v) { live = !!v; },
      get viewGen() { return viewGen; },
      set viewGen(v) { viewGen = v; },
      bumpViewGen() { return ++viewGen; },
      get lastImg() { return lastImg; },
      set lastImg(v) { lastImg = v; },
      get lastSource() { return lastSource; },
      set lastSource(v) { lastSource = v; },
      get lastShot() { return lastShot; },
      set lastShot(v) { lastShot = v; },
      setView, setEye, setZoom, draw, isBlank, capture, liveLoop, toggleLive,
      startVideo, stopVideo, clearViewerState,
      copyViewer, copyImage, pngBlob, download, copyText, closeMenu, showMenu,
      panelKey, noPanelWhy, deskPanel, loadPanels, watchPanels, renderPanelPick,
      shotApp, shotBlob, shotThumb, loadShots, resetShots, readShots, fillThumbs, shotTime, drawShots, openShot, saveShots, copyShot, shouldPollShots,
      syncWhen, renderAutoSync, loadAutoSync, setAutoSync,
      clock, showRec, pollRec,
      loadClips, resetClips, megabytes, drawClips, exportClip,
      destroy,
    };
  }

  return {
    HINTS,
    SOURCE_LABEL,
    STREAM_QUERY,
    STREAM_FPS,
    STEAMVR_APPID,
    SHOTS_POLL_MS,
    startCode,
    nalTypes,
    panelKey,
    clock,
    megabytes,
    shotTime,
    syncWhen,
    isBlank,
    mount,
    create: mount,
  };
});
