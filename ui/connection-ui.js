/* Connection status, SSE event stream, device switching, comfort/status polling,
 * and workspace tab routing / lazy-loading / telemetry orchestration.
 * Uses the shared page's guarded api() helper and UMD/DI module pattern. */
(function (root, factory) {
  if (typeof module === 'object' && module.exports) module.exports = factory();
  else root.FrameConnectionUI = factory();
})(typeof window === 'object' ? window : globalThis, function () {
  'use strict';

  const PAGES = ["apps", "games", "tools", "settings"];
  const SECONDARY_PAGES = ["home", "capture", "devices", "control"];
  const SECTION_PAGE = {
    library: "games", discover: "apps", android: "apps", view: "capture", shots: "capture", device: "home",
    steamPipewire: "tools", vrTools: "tools", travel: "tools", comfort: "tools", phone: "tools", assistant: "tools", pad: "tools",
    sideloaded: "games", getgames: "games", steamStore: "games", androidLibrary: "apps", appStore: "apps", linuxApps: "apps",
    display: "settings", androidSettings: "settings", transfer: "tools", media: "tools",
    artworkSettings: "settings", autoSync: "settings", power: "settings", macview: "tools", privacy: "settings",
    panels: "tools", storage: "tools", wireless: "tools", powerReport: "tools", backup: "tools",
    extensions: "tools", decky: "tools", headsetPanel: "tools",
  };
  const DEFAULT_TOOL_TITLES = {
    steamPipewire: "Steam desktop sharing", transfer: "Send to Frame", media: "Media player",
    artworkSettings: "Library artwork", autoSync: "Copy to this computer",
    pad: "Type on the headset", panels: "Panel switcher", vrTools: "VR tools",
    travel: "Travel mode", comfort: "Family & comfort", phone: "Phone notifications", androidSettings: "App display & reports",
    power: "Remote & power", macview: "Mac in the headset", privacy: "Privacy & updates",
    storage: "Game storage", wireless: "Wireless Adapter doctor", powerReport: "Power & heat report",
    backup: "Backup & recovery", extensions: "Extensions", decky: "Decky Loader",
    headsetPanel: "Frame Control in VR",
  };
  const STAGE_ICON = { done: "✓", failed: "✕", pending: "", active: "", skipped: "–" };
  const KIND_TAG = { lan: "LAN", mdns: "mDNS", tailscale: "Tailscale", manual: "Other" };
  const PRIVATE_V4 = /^(10\.|192\.168\.|172\.(1[6-9]|2\d|3[01])\.)\d{1,3}\.\d{1,3}(\.\d{1,3})?$/;
  const HOST_KEY_FILE = { "ssh-ed25519": "ed25519", "ssh-rsa": "rsa", "ssh-dss": "dsa" };

  function defaultEsc(s) {
    return String(s ?? "").replace(/[&<>"']/g, c => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
    }[c]));
  }

  function sameSubnet(a, b) {
    return !!a && !!b && a.split(".").slice(0, 3).join(".") === b.split(".").slice(0, 3).join(".");
  }

  function activeStage(s) {
    return (s.stages || []).find(x => x.state === "active") || (s.stages || []).filter(x => x.state === "failed").pop();
  }

  function netLabel(s) {
    const n = s.network;
    if (s.via && s.via.kind === "tailscale") return "Tailscale";
    return n ? n.name : "Checking the network";
  }

  function viaText(v) {
    return v ? v.host + (v.ip && v.ip !== v.host ? ` (${v.ip})` : "") : "";
  }

  function failureReason(s) {
    const err = s.error || {};
    if (err.short) return err.short;
    const st = (s.stages || []).find(x => x.id === err.stage);
    return st ? `${st.label} failed` : "Not connected";
  }

  function asClause(text) {
    const t = String(text || "").trim().replace(/[.\s]+$/, "");
    return /^[A-Z][a-z]/.test(t) ? t[0].toLowerCase() + t.slice(1) : t;
  }

  function primaryPage(next) {
    return next === "capture" ? "tools" : SECONDARY_PAGES.includes(next) ? "settings" : next;
  }

  // Desktop-only low-battery comfort: consumes existing status, never polls.
  class DesktopBatteryAlert {
    constructor() {
      this.pending = null;
      this.latched = false;
      this.lastAlert = -Infinity;
    }
    invalidate() { this.pending = null; }
    sample(b, now) {
      // Require actual drain as well as driver state: plugged-in idle can report Discharging.
      const valid = Number.isFinite(b?.percent) && b.percent >= 0 && b.percent <= 100 &&
        ["Charging", "Discharging", "Full", "Not charging"].includes(b.status);
      const low = valid && b.percent <= 15 && b.status === "Discharging" &&
        Number.isFinite(b.watts) && b.watts < -0.5;
      const recovered = valid && b.percent >= 20;
      const condition = low ? "low" : recovered ? "recovered" : null;
      if (!condition) { this.invalidate(); return false; }
      if (!this.pending || this.pending.condition !== condition || now - this.pending.at > 90000 || now < this.pending.at) {
        this.pending = { condition, at: now };
        return false;
      }
      if (now - this.pending.at < 20000) return false;
      if (recovered) this.latched = false;
      if (!low || this.latched || now - this.lastAlert < 600000) return false;
      this.latched = true;
      this.lastAlert = now;  // latch even when system delivery fails; never retry on each refresh
      return true;
    }
  }

  function mount(deps = {}) {
    const doc = deps.document || (typeof document === "object" ? document : null);
    const win = deps.window || (typeof window === "object" ? window : globalThis);
    const loc = deps.location !== undefined ? deps.location : (win && win.location);
    const hist = deps.history || (win && win.history);
    const $ = deps.$ || (id => (doc ? doc.getElementById(id) : null));
    const esc = deps.esc || defaultEsc;
    const log = deps.log || (() => {});
    const toast = deps.toast || (() => {});
    const api = deps.api || (async () => ({}));
    const act = deps.act || (async (_label, fn) => fn());
    const failed = deps.failed || ((el, e) => { if (el && !e?.stale) el.innerHTML = `<div class="sub">${esc(e?.message || e)}</div>`; });
    const confirmFn = deps.confirm || (typeof confirm === "function" ? (msg => confirm(msg)) : (() => true));
    const perf = deps.performance || (typeof performance !== "undefined" ? performance : { now: () => Date.now() });
    const cssEscape = deps.cssEscape || (typeof CSS !== "undefined" && CSS.escape ? (v => CSS.escape(v)) : (v => String(v).replace(/["\\]/g, "\\$&")));
    const setTimer = deps.setTimeout || setTimeout;
    const clearTimer = deps.clearTimeout || clearTimeout;
    const setInt = deps.setInterval || setInterval;
    const clearInt = deps.clearInterval || clearInterval;
    const raf = deps.requestAnimationFrame || (typeof requestAnimationFrame === "function" ? requestAnimationFrame : (fn => fn()));
    const fetchFn = deps.fetch || (typeof fetch === "function" ? fetch : null);
    const AbortCtl = deps.AbortController || (typeof AbortController !== "undefined" ? AbortController : null);
    const TextDec = deps.TextDecoder || (typeof TextDecoder !== "undefined" ? TextDecoder : null);
    const NotificationCtor = deps.Notification !== undefined ? deps.Notification : (typeof Notification !== "undefined" ? Notification : undefined);
    const HOST = deps.HOST || { computer: "computer" };
    const getUiKey = typeof deps.getUiKey === "function" ? deps.getUiKey : (() => deps.UI_KEY || "1");
    const scroller = deps.scroller || (() => ({ scrollTop: 0, scrollTo() {} }));
    const scrollToY = deps.scrollToY || (() => {});
    const closeDevPop = deps.closeDevPop || (() => {});
    const renderStatus = deps.render || (() => {});
    const renderPerformance = deps.renderPerformance || (() => {});
    const pageEvent = deps.pageEvent || (() => {});
    const checkContactPrompt = deps.checkContactPrompt || (() => {});
    const hooks = deps.hooks || {};

    const shared = deps.shared || {
      state: null,
      stateReceivedAt: null,
      stateRead: { valid: false, error: null },
      online: null,
      devGen: 0,
      statusReady: false,
      telemetryReady: false,
      volTimer: null,
      jobsRunning: 0,
      runningGames: [],
      runningSeq: 0,
      titlesSeq: 0,
    };

    const TOOL_TITLES = { ...DEFAULT_TOOL_TITLES, ...(deps.TOOL_TITLES || {}) };
    const workspace = { source: "all", scope: "installed", apps: "installed", scroll: new Map(), key: null, hash: null, y: 0, tool: null };
    const tabDirty = { titles: true, owned: true, android: true, imported: true, displays: true, shots: true, clips: true };
    const tabsSeen = new Set();
    const tabsPending = new Set();
    let page = "apps";

    const link = { s: null, offset: 0, live: false, phase: null, device: null, rev: -1, lastData: 0, reload: false };
    const dv = { list: [], sel: null, data: null, found: null, editing: null };
    const cd = { editing: null, editDev: null, session: 0, sig: "", phase: null };
    let devicesSeq = 0;

    let refreshing = null, pollTimer = null;
    let comfortBusy = false, comfortSeen = new Set(), comfortSession = null, comfortHydrated = false, comfortActive = false;
    let comfortRevision = 0, comfortChanging = 0, drainOnly = false;
    let comfortGeneration = null;
    let comfortTimer = null;
    let retryInterval = null;

    const desktopBattery = new DesktopBatteryAlert();

    const sleep = ms => new Promise(ok => setTimer(ok, ms));
    const serverNow = deps.serverNow || (() => Date.now() / 1000 - link.offset);

    function ago(t) {
      if (!t) return "never";
      const s = Math.max(0, serverNow() - t);
      return s < 60 ? "just now" : s < 3600 ? `${Math.round(s / 60)} min ago` : s < 86400 ? `${Math.round(s / 3600)} h ago`
        : `${Math.round(s / 86400)} d ago`;
    }

    function secs(a, b) {
      return a && b ? `${Math.max(0, b - a).toFixed(1)} s` : a ? `${Math.max(0, serverNow() - a).toFixed(0)} s` : "";
    }

    function routeLabel(s) {
      if (s.via && s.via.kind === "tailscale") return "Tailscale";
      const named = s.network && dv.data && dv.data.networks.find(x => x.id === s.network.id && x.name);
      return named ? named.name : "this network";
    }

    // ---- Connection status & polling ----
    function setConn(ok, text) {
      if (win.connPill && win.connPill()) return;
      const el = $("conn");
      if (el) el.innerHTML = `<span class="dot ${ok ? "on" : "off"}"></span><span>${esc(text)}</span>`;
    }

    function setOnline(ok, why) {
      const was = shared.online;
      shared.online = ok;
      if (!ok && link.phase === 'connected') win.frameSetupWizard?.connectionChanged(link.s, false);
      win.frameControlCenter?.connection(ok);
      renderHome();
      if (hooks.renderFirstDay) hooks.renderFirstDay();
      if (hooks.wiConnectionUpdated) hooks.wiConnectionUpdated();
      if (HOST.mobile && $("mobileConnectionStatus")) {
        $("mobileConnectionStatus").textContent = ok
          ? "Connected to the Frame serving this session."
          : "The Frame is disconnected. Retry or check its address in connection setup.";
      }
      if ($("offline")) $("offline").hidden = ok;
      if (!ok) {
        desktopBattery.invalidate();
        renderDrain(null);
        if ($("offMsg")) $("offMsg").textContent = why || "Can't reach the Frame";
        setConn(false, "Offline");
        if ($("battChip")) $("battChip").hidden = true;
        closeDevPop();
        if ($("nowState")) $("nowState").textContent = "Waiting for the Frame…";
        if (was !== false) { log(why || "Can't reach the Frame", "e"); schedule(); }
        if (win.connBanner) win.connBanner();
      } else if (was === false) {
        log("Connected to the Frame again", "ok");
        reloadAll();
      }
      // The headset answered after not answering (or for the first time in this visit).
      if (ok && was !== true && hooks.onOnline) hooks.onOnline();
    }

    function reloadAll() {
      markTabsDirty();
      loadActiveTab();
    }

    function schedule() {  // every 30 s while connected, every 8 s while not
      clearTimer(pollTimer);
      pollTimer = setTimer(() => {
        if (doc && doc.hidden) schedule(); else refresh();
      }, shared.online === false ? 8000 : 30000);
      if (pollTimer && typeof pollTimer.unref === "function") pollTimer.unref();
    }

    function finishRefresh() {
      refreshing = null;
      if ($("refreshAll")) $("refreshAll").disabled = false;
      if ($("offRetry")) $("offRetry").disabled = false;
      schedule();
    }

    function invalidateStatus() {
      shared.devGen++;
      shared.state = null;
      shared.stateReceivedAt = null;
      shared.stateRead = { valid: false, error: null };
      shared.online = null;
      if (refreshing) finishRefresh();
      resetComfort();
      desktopBattery.invalidate();
      win.frameControlCenter?.reset();
    }

    function pairedDevice(id, generation) {
      if (link.s?.route_generation >= generation) {
        win.frameSetupWizard?.connectionChanged(link.s);
        if (link.s.route_generation === generation && link.s.device?.id === id && link.s.phase === 'connected') {
          if (refreshing) invalidateStatus();
          refresh();
        }
        return;
      }
      closeTrust();
      invalidateStatus();
    }

    function refresh() {
      if (refreshing) return refreshing;
      const generation = shared.devGen;
      const route = link.s;
      const setup = win.frameSetupWizard?.state;
      const verify = setup?.open && setup.connection?.generation != null && route?.phase === 'connected';
      if ($("refreshAll")) $("refreshAll").disabled = true;
      if ($("offRetry")) $("offRetry").disabled = true;
      refreshing = (async () => {
        try {
          const result = verify
            ? await api("/api/status", undefined, route.device.id, route.status_id)
            : await api("/api/status");
          if (generation !== shared.devGen) return;
          if (verify && (!route.status_id || result?.status_id !== route.status_id ||
              link.s?.status_id !== route.status_id || !result.sample)) {
            win.frameSetupWizard?.connectionChanged(route, null);
            return;
          }
          const sample = verify ? result.sample : result;
          shared.state = sample;
          shared.stateReceivedAt = Date.now();
          shared.stateRead = { valid: true, error: null };
          renderStatus(shared.state);
          setConn(true, shared.state.hostname);
          setOnline(true);
          if (verify && link.s?.phase === 'connected' && route.attempt === link.s.attempt) {
            win.frameSetupWizard?.connectionChanged(route, result);
          }
          syncComfortPolling(shared.state);
        } catch (e) {
          if (generation !== shared.devGen || e.stale) return;
          desktopBattery.invalidate();
          renderPerformance(null);
          shared.stateRead = { valid: false, error: e };
          if (!e.offline) win.frameSetupWizard?.connectionChanged(link.s, false);
          renderHome();
          win.frameControlCenter?.unavailable(e);
          if (!e.offline) { setConn(false, "Error"); log("Status failed: " + e.message, "e"); }
          if (!shared.state) ["games", "flatpaks"].forEach(id => { if ($(id)) failed($(id), e); });
        } finally {
          if (generation === shared.devGen) finishRefresh();
        }
      })();
      return refreshing;
    }

    async function refreshAfterAudio() {
      // A request already underway may contain pre-command audio. Preserve normal
      // poll deduplication, but drain it before requesting the command's readback.
      if (refreshing) await refreshing;
      return refresh();
    }

    // ---- Comfort polling & notifications ----
    async function localNotification(message, request = false) {
      try {
        if (win.frameApp?.notify) await win.frameApp.notify(message, request);
        else {
          if (!NotificationCtor && !("Notification" in win)) throw new Error("This browser has no notifications; use the Frame Control app.");
          const N = NotificationCtor || win.Notification;
          const permission = request ? await N.requestPermission() : N.permission;
          if (permission !== "granted") throw new Error("Notifications are off. Enable them in system settings.");
          new N("Frame Control", { body: message });
        }
        if ($("comfortNotificationStatus")) $("comfortNotificationStatus").hidden = true;
      } catch (e) {
        if ($("comfortNotificationStatus")) {
          $("comfortNotificationStatus").hidden = false;
          $("comfortNotificationStatus").textContent = "Notifications aren't available on this device. Check system notification settings, then use Enable / test notifications. Headset reminders continue during an active session.";
        }
        throw e;
      }
    }

    function renderDrain(alert) {
      if (!$("drainNotice")) return;
      $("drainNotice").hidden = !alert;
      if (!alert) return;
      const text = alert.message + (alert.failed ? " SteamVR notification could not be confirmed." : "");
      if ($("drainMessage").textContent !== text) $("drainMessage").textContent = text;
      $("drainDismiss").onclick = () => changeComfort("Dismiss battery warning",
        { action: "dismiss", id: alert.id }, $("drainDismiss"));
    }

    function renderComfort(s) {
      // Switching away and back also starts a new history snapshot for that headset.
      const firstSnapshot = !comfortHydrated || comfortGeneration !== shared.devGen;
      comfortGeneration = shared.devGen;
      comfortHydrated = true;
      if ($("sessionStart")) $("sessionStart").disabled = !!s.active;
      for (const id of ["sessionMinutes", "breakMinutes", "stillMinutes", "batteryAlert", "heatAlert"]) {
        if ($(id)) $(id).disabled = !!s.active;
      }
      drainOnly = !!(s.active && s.monitor);
      if ($("drainStart")) {
        $("drainStart").disabled = !!s.active && !drainOnly;
        $("drainStart").textContent = drainOnly ? "Stop monitoring" : "Monitor without a timer";
      }
      if ($("sessionCancel")) $("sessionCancel").disabled = !s.active || drainOnly;
      renderDrain(s.drainWarning);
      if (s.id !== comfortSession) {
        comfortSession = s.id;
        comfortSeen.clear();
        // A finished session's settings (a one-minute test, say) mustn't replace the defaults.
        if (s.active && s.options && !drainOnly) {
          for (const [key, value] of Object.entries(s.options)) {
            const el = $(key === "minutes" ? "sessionMinutes" : key);
            if (!el) continue;
            if (el.type === "checkbox") el.checked = value; else el.value = value;
          }
        }
      }
      // When the running session ends, the form goes back to the page's defaults for the next one.
      if (comfortActive && !s.active) {
        for (const id of ["sessionMinutes", "breakMinutes", "stillMinutes", "batteryAlert", "heatAlert"]) {
          const el = $(id);
          if (!el) continue;
          if (el.type === "checkbox") el.checked = el.defaultChecked; else el.value = el.defaultValue;
        }
      }
      comfortActive = !!s.active;
      let statusText = s.error || (drainOnly ? "Monitoring plugged-in drain · No timer" : s.active
        ? `${Math.ceil(s.remaining / 60)} min until Steam Home · ${s.activity == null ? "activity unknown" : s.activity === 3 ? "headset in standby" : "monitoring"}`
        : "No session running.");
      if (s.active && s.unavailable?.length) {
        statusText += " · No readings: " + s.unavailable.join(", ");
      }
      if ($("comfortStatus") && $("comfortStatus").textContent !== statusText) $("comfortStatus").textContent = statusText;
      let latest = null;
      for (const e of s.events || []) {
        if (comfortSeen.has(e.id)) continue;
        comfortSeen.add(e.id);
        // Historical events remain visible but never produce a burst on reconnect.
        if (!firstSnapshot && s.time - e.time >= 0 && s.time - e.time < 30 && !["started", "cancelled"].includes(e.kind)) {
          latest = e.message;
          log(e.message); toast(e.message, e.kind === "error");
          localNotification(e.message).catch(() => {});  // the notification status keeps the failure visible
        }
      }
      // Keep only the server's bounded history; a new page seeds it without replay.
      comfortSeen = new Set((s.events || []).map(e => e.id));
      if (latest !== null && $("comfortAnnouncement")) $("comfortAnnouncement").textContent = latest;
      const at = t => new Date(t * 1000).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
      const history = (s.events || []).slice(-3).map(e => `${at(e.time)} ${e.message}`).join(" · ");
      if ($("comfortEvents") && $("comfortEvents").textContent !== history) $("comfortEvents").textContent = history;
    }

    async function changeComfort(label, body, button) {
      // A status request already in flight describes the state before this action.
      const revision = ++comfortRevision, generation = shared.devGen;
      comfortChanging++;
      try {
        const result = await act(label, () => api("/api/comfort", body), button);
        if (result && revision === comfortRevision && generation === shared.devGen) {
          renderComfort(result);
          scheduleComfortPoll();
        }
      } finally { comfortChanging--; }
    }

    function comfortViewOpen() {
      return !!loc && loc.hash === "#comfort";
    }

    function comfortShouldPoll() {
      return comfortActive || comfortViewOpen();
    }

    function scheduleComfortPoll(delay) {
      if (comfortTimer) {
        clearTimer(comfortTimer);
        comfortTimer = null;
      }
      const standalone = !loc;
      const hidden = !!(doc && doc.hidden);
      const open = comfortViewOpen();
      if (!standalone && !comfortActive && !open) return;
      if (!standalone && hidden && !comfortActive) return;
      const ms = delay ?? (hidden ? 30000 : 5000);
      comfortTimer = setTimer(pollComfort, ms);
    }

    async function pollComfort(forceArg) {
      const force = forceArg === true;
      if (comfortTimer) {
        clearTimer(comfortTimer);
        comfortTimer = null;
      }
      const standalone = !loc;
      const hidden = !!(doc && doc.hidden);
      const open = !standalone && loc.hash === "#comfort";
      if (!standalone && !force && !comfortActive && !open) return;
      if (!standalone && !force && hidden && !comfortActive) return;
      // Not while the Frame can't be reached: each poll would be another ssh attempt waiting to
      // time out, and the banner already says why. Status checks bring it back (setOnline).
      if (shared.online === false) {
        const message = "Session status appears when the Frame is connected.";
        if ($("comfortStatus") && $("comfortStatus").textContent !== message) $("comfortStatus").textContent = message;
      } else if (!comfortBusy && !comfortChanging) {
        comfortBusy = true;
        const revision = comfortRevision, generation = shared.devGen;
        try {
          const result = await api("/api/comfort", { action: "status" });
          if (revision === comfortRevision && generation === shared.devGen) renderComfort(result);
        } catch (e) {
          if (!e.stale && revision === comfortRevision && generation === shared.devGen) {
            renderDrain(null);
            const message = "Session status unavailable: " + e.message;
            if ($("comfortStatus") && $("comfortStatus").textContent !== message) $("comfortStatus").textContent = message;
          }
        } finally {
          if (generation === shared.devGen) comfortBusy = false;
        }
        if (generation !== shared.devGen) return;
      }
      scheduleComfortPoll();
    }

    function resetComfort() {
      if (comfortTimer) { clearTimer(comfortTimer); comfortTimer = null; }
      comfortBusy = false;
      comfortActive = false;
      drainOnly = false;
      if ($("drainStart")) {
        $("drainStart").disabled = false;
        $("drainStart").textContent = "Monitor without a timer";
      }
      renderDrain(null);
      comfortHydrated = false;
      comfortSession = null;
      comfortSeen.clear();
      for (const id of ["sessionMinutes", "breakMinutes", "stillMinutes", "batteryAlert", "heatAlert"]) {
        const el = $(id);
        if (!el) continue;
        el.disabled = false;
        if (el.type === "checkbox") el.checked = el.defaultChecked; else el.value = el.defaultValue;
      }
      if ($("sessionStart")) $("sessionStart").disabled = false;
      if ($("sessionCancel")) $("sessionCancel").disabled = true;
      if ($("comfortEvents")) $("comfortEvents").textContent = "";
      if ($("comfortAnnouncement")) $("comfortAnnouncement").textContent = "";
      if ($("comfortStatus")) $("comfortStatus").textContent = "Checking session…";
      if (comfortViewOpen()) scheduleComfortPoll();
    }

    function syncComfortPolling(s) {
      if (!s) return;
      if (s.comfortActive === true) {
        if (!comfortTimer && !comfortBusy) pollComfort(true);
      } else if (s.comfortActive === false && !comfortActive && !comfortViewOpen()) {
        if (comfortTimer) { clearTimer(comfortTimer); comfortTimer = null; }
        if (!comfortHydrated) {
          const idleMsg = "No session running.";
          if ($("comfortStatus") && $("comfortStatus").textContent !== idleMsg) $("comfortStatus").textContent = idleMsg;
        }
      }
    }

    function syncComfortForPage(tool) {
      if (tool === "comfort") {
        if (!comfortBusy && (!comfortTimer || !comfortHydrated)) pollComfort();
      } else if (!comfortActive && comfortTimer) {
        clearTimer(comfortTimer);
        comfortTimer = null;
      }
    }

    function handleComfortVisibility() {
      if (!doc) return;
      if (doc.hidden) {
        if (comfortActive) scheduleComfortPoll(30000);
        else if (comfortTimer) { clearTimer(comfortTimer); comfortTimer = null; }
      } else if (comfortShouldPoll()) {
        if (!comfortBusy) pollComfort();
      }
    }

    function desktopBatterySample(b) {
      const alertEl = $("desktopBatteryAlert");
      if (!alertEl?.checked || HOST.mobile || !win.frameApp?.notify || (doc && doc.hidden) ||
          (comfortActive && !drainOnly && $("batteryAlert")?.checked)) {
        desktopBattery.invalidate();
        return;
      }
      if (!desktopBattery.sample(b, perf.now())) return;
      const message = `Frame battery is low (${b.percent}%) and draining. Consider charging or taking a break.`;
      if ($("desktopBatteryStatus")) $("desktopBatteryStatus").textContent = message;
      toast(message);
      // Desktop bridge only: never prompt or send a phone/browser push from a status refresh.
      const generation = shared.devGen;
      win.frameApp.notify(message, false).catch(() => {
        if (generation !== shared.devGen || !$("desktopBatteryAlert")?.checked) return;
        if ($("desktopBatteryStatus")) {
          $("desktopBatteryStatus").textContent = message + " System notification delivery was not confirmed. Check system settings or use Enable / test notifications below.";
        }
      });
    }

    // ---- Workspace routing, lazy tab loading, and tab_viewed telemetry ----
    function recordTabViewed(tab) {
      if (!tab || tabsSeen.has(tab)) return;
      if (!shared.telemetryReady) { tabsPending.add(tab); return; }
      tabsSeen.add(tab);
      pageEvent("tab_viewed", { tab });
    }

    function flushPendingTabs() {
      if (!shared.telemetryReady) return;
      for (const tab of tabsPending) {
        tabsPending.delete(tab);
        recordTabViewed(tab);
      }
    }

    function markTabsDirty() {
      for (const k of Object.keys(tabDirty)) tabDirty[k] = true;
    }

    function loadActiveTab() {
      const gm = hooks.getGm ? hooks.getGm() : null;
      if (page === "games") {
        if (workspace.scope === "installed") {
          if (tabDirty.titles && hooks.loadTitles) { tabDirty.titles = false; hooks.loadTitles(); }
          if (["all", "sideloaded"].includes(workspace.source) && tabDirty.imported && hooks.loadImported) {
            tabDirty.imported = false;
            hooks.loadImported();
          }
        }
        if (workspace.scope === "owned" && tabDirty.owned && hooks.loadOwned) { tabDirty.owned = false; hooks.loadOwned(); }
        if (workspace.scope === "store" && tabDirty.owned) {
          if (hooks.searchStore && gm && (!gm.country || gm.error || (!gm.browseLoaded && !gm.storeQ)) && !gm.loading) hooks.searchStore();
          else if (hooks.loadOwned) { tabDirty.owned = false; hooks.loadOwned(); }
        }
      } else if (page === "apps") {
        if ((workspace.apps === "installed" || workspace.apps === "browse") && tabDirty.android && hooks.loadAndroid) {
          tabDirty.android = false;
          tabDirty.imported = false;
          hooks.loadAndroid();
        }
      } else if (page === "home") {
        if (tabDirty.android && hooks.loadAndroid) {
          tabDirty.android = false;
          tabDirty.imported = false;
          hooks.loadAndroid();
        }
      } else if (page === "capture") {
        if (tabDirty.shots && hooks.loadShots) { tabDirty.shots = false; hooks.loadShots(); }
        if (tabDirty.clips && hooks.loadClips) { tabDirty.clips = false; hooks.loadClips(); }
      } else if (page === "settings") {
        if (workspace.tool === "androidSettings" && tabDirty.displays && hooks.loadDisplays) { tabDirty.displays = false; hooks.loadDisplays(); }
      } else if (page === "tools") {
        if (workspace.tool === "comfort") syncComfortForPage("comfort");
      }
    }

    function saveWorkspaceScroll() {
      if (workspace.key) workspace.scroll.set(workspace.key, workspace.y);
    }

    function restoreWorkspaceScroll(key, section) {
      const y = workspace.scroll.get(key);
      raf(() => {
        // A second navigation can win before the next frame.
        if (workspace.key !== key) return;
        if (section) section.scrollIntoView({ behavior: "instant", block: "start" });
        else if (y !== undefined) scrollToY(y);
        else scrollToY(0);
        workspace.y = scroller().scrollTop;
      });
    }

    function selectLibrary(source = workspace.source, scope = workspace.scope, restore = true) {
      if (restore) saveWorkspaceScroll();
      workspace.source = ["all", "steam", "sideloaded"].includes(source) ? source : "all";
      workspace.scope = ["installed", "owned", "store"].includes(scope) ? scope : "installed";
      const installed = workspace.scope === "installed", store = workspace.scope === "store";
      if ($("library")) $("library").hidden = !installed || !["all", "steam"].includes(workspace.source);
      if ($("sideloaded")) $("sideloaded").hidden = !installed || !["all", "sideloaded"].includes(workspace.source);
      if ($("librarySources")) $("librarySources").hidden = !installed;
      if ($("libraryStoreSearch")) $("libraryStoreSearch").hidden = store;
      if ($("libraryOwned")) $("libraryOwned").hidden = installed || store;
      if ($("steamDiscover")) $("steamDiscover").hidden = !store;
      if (doc?.querySelectorAll) {
        doc.querySelectorAll("[data-library-source]").forEach(b => b.setAttribute("aria-pressed", String(b.dataset.librarySource === workspace.source)));
        doc.querySelectorAll("[data-scope]").forEach(b => b.setAttribute("aria-pressed", String(b.dataset.scope === workspace.scope)));
      }
      const gm = hooks.getGm ? hooks.getGm() : null;
      if (!installed) {
        const host = $(store ? "steamDiscover" : "libraryOwned");
        if (host && $("getgames")) host.append($("getgames"));
        const src = store ? "store" : "owned";
        if (gm && gm.src !== src && hooks.setGameSource) hooks.setGameSource(src);
      }
      if (workspace.scope === "installed") {
        if (tabDirty.titles && hooks.loadTitles) { tabDirty.titles = false; hooks.loadTitles(); }
        if (["all", "sideloaded"].includes(workspace.source) && tabDirty.imported && hooks.loadImported) {
          tabDirty.imported = false;
          hooks.loadImported();
        }
      }
      if (workspace.scope === "owned" && tabDirty.owned && hooks.loadOwned) { tabDirty.owned = false; hooks.loadOwned(); }
      if (workspace.scope === "store" && tabDirty.owned) {
        if (hooks.searchStore && gm && (!gm.country || gm.error || (!gm.browseLoaded && !gm.storeQ)) && !gm.loading) hooks.searchStore();
        else if (hooks.loadOwned) { tabDirty.owned = false; hooks.loadOwned(); }
      }
      if ($("getgames")) $("getgames").hidden = installed;
      if ($("steamScopeTitle")) $("steamScopeTitle").textContent = store ? "Steam store" : "Owned, not installed";
      if (restore) { workspace.key = `games:${workspace.scope}:${workspace.source}`; restoreWorkspaceScroll(workspace.key); }
    }

    function selectApps(view = workspace.apps, restore = true) {
      if (restore) saveWorkspaceScroll();
      workspace.apps = ["installed", "browse", "linux"].includes(view) ? view : "installed";
      if ($("appsInstalled")) $("appsInstalled").hidden = workspace.apps !== "installed";
      if ($("androidLibrary")) $("androidLibrary").hidden = workspace.apps !== "installed";
      if ($("appStore")) $("appStore").hidden = workspace.apps !== "browse";
      if ($("appBrowseHeading")) $("appBrowseHeading").hidden = workspace.apps !== "browse";
      if ($("appsLinux")) $("appsLinux").hidden = workspace.apps !== "linux";
      if (doc?.querySelectorAll) {
        doc.querySelectorAll("[data-app-view]").forEach(b => b.setAttribute("aria-pressed", String(b.dataset.appView === workspace.apps)));
      }
      if (restore) {
        if ((workspace.apps === "installed" || (workspace.apps === "browse" && tabDirty.android)) && hooks.loadAndroid) {
          tabDirty.android = false;
          tabDirty.imported = false;
          hooks.loadAndroid();
        }
        workspace.key = `apps:${workspace.apps}`;
        restoreWorkspaceScroll(workspace.key);
      }
    }

    function selectDiscover(source = "android") {
      if (loc) loc.hash = source === "steam" ? "steamStore" : "appStore";
      showPage();
    }

    function showPage(e) {
      saveWorkspaceScroll();
      const id = loc ? loc.hash.slice(1) : "", previousPage = page;
      const next = PAGES.includes(id) || SECONDARY_PAGES.includes(id) ? id : SECTION_PAGE[id] || "apps";
      if (next !== page && page === "capture") {
        if (hooks.bumpViewGen) hooks.bumpViewGen();
        $("viewer")?.classList.remove("busy");
        if (hooks.getLive && hooks.getLive() && hooks.toggleLive) hooks.toggleLive(false);
      }
      page = next;
      if (id === "library") workspace.scope = "installed";
      if (id === "sideloaded") { workspace.source = "sideloaded"; workspace.scope = "installed"; }
      if (id === "getgames") workspace.scope = "owned";
      if (id === "steamStore") workspace.scope = "store";
      if (["discover", "android", "appStore"].includes(id)) workspace.apps = "browse";
      if (id === "androidLibrary") workspace.apps = "installed";
      if (id === "linuxApps") workspace.apps = "linux";
      if (doc?.querySelectorAll) {
        doc.querySelectorAll(".page").forEach(p => p.classList.toggle("on", p.dataset.page === page));
        doc.querySelectorAll("#nav a").forEach(a => {
          const selected = a.getAttribute("href") === "#" + primaryPage(page);
          a.classList.toggle("on", selected);
          if (selected) a.setAttribute("aria-current", "page"); else a.removeAttribute("aria-current");
        });
      }
      const titlesWereDirty = tabDirty.titles;
      if (page === "games") selectLibrary(workspace.source, workspace.scope, false);
      // Another computer may have added or removed a title: phones have no Refresh button. Only
      // on navigating here (e: the hashchange); at startup the first load is already on its way.
      if (e && page === "games" && previousPage !== "games") {
        if (!titlesWereDirty && workspace.scope === "installed" && hooks.loadTitles) { tabDirty.titles = false; hooks.loadTitles(); }
        if (hooks.loadRunning) hooks.loadRunning().catch(() => {});
      }
      if (page === "apps") {
        selectApps(workspace.apps, false);
        if (((workspace.apps === "installed" && (tabDirty.android || previousPage !== "apps" || id === "androidLibrary")) ||
             (workspace.apps === "browse" && tabDirty.android)) && hooks.loadAndroid) {
          tabDirty.android = false;
          tabDirty.imported = false;
          hooks.loadAndroid();
        }
      }
      if (page === "home" && tabDirty.android && hooks.loadAndroid) {
        tabDirty.android = false;
        tabDirty.imported = false;
        hooks.loadAndroid();
      }
      if (page === "capture" && shared.statusReady) {
        if (tabDirty.shots && hooks.loadShots) { tabDirty.shots = false; hooks.loadShots(); }
        if (tabDirty.clips && hooks.loadClips) { tabDirty.clips = false; hooks.loadClips(); }
      }
      const previousTool = workspace.tool;
      const tool = id === "display" ? "androidSettings" : TOOL_TITLES[id] ? id : null;
      workspace.tool = tool;
      Object.keys(TOOL_TITLES).forEach(key => { if ($(key)) $(key).hidden = key !== tool; });
      for (const kind of ["tools", "settings"]) {
        const activeTool = page === kind ? tool : null;
        if ($(kind === "tools" ? "toolDirectory" : "settingsDirectory")) $(kind === "tools" ? "toolDirectory" : "settingsDirectory").hidden = !!activeTool;
        if ($(kind === "tools" ? "toolWorkspace" : "settingsWorkspace")) $(kind === "tools" ? "toolWorkspace" : "settingsWorkspace").hidden = !activeTool;
        if ($(kind === "tools" ? "toolBack" : "settingsBack")) $(kind === "tools" ? "toolBack" : "settingsBack").hidden = !activeTool;
        if ($(kind === "tools" ? "toolTitle" : "settingsTitle")) $(kind === "tools" ? "toolTitle" : "settingsTitle").textContent = TOOL_TITLES[activeTool] || (kind === "tools" ? "Tools" : "Settings");
        if ($(kind === "tools" ? "toolSubtitle" : "settingsSubtitle")) $(kind === "tools" ? "toolSubtitle" : "settingsSubtitle").hidden = !!activeTool;
        // Moving the panel again would drop focus inside it (a second showPage follows every shortcut).
        const host = $(kind === "tools" ? "toolWorkspace" : "settingsWorkspace");
        if (activeTool && host && $(activeTool) && $(activeTool).parentNode !== host) host.append($(activeTool));
      }
      if (tool === "steamPipewire" && hooks.loadSteamPipewire) hooks.loadSteamPipewire();
      if (tool === "macview" && hooks.loadMacView) hooks.loadMacView();
      if (tool === "panels" && hooks.loadPanelSwitcher) hooks.loadPanelSwitcher();
      if (tool === "extensions" && hooks.loadExtensions) hooks.loadExtensions();
      if (tool === "decky" && hooks.loadDecky) hooks.loadDecky();
      if (tool === "headsetPanel" && hooks.loadHeadsetPanel) hooks.loadHeadsetPanel();
      if (tool === "backup" && hooks.loadBackups) hooks.loadBackups();
      if (tool === "storage" && hooks.loadStorage) hooks.loadStorage();
      if (tool === "powerReport" && hooks.loadPower) hooks.loadPower();
      if (tool === "androidSettings") {
        if ($("repNew")) {
          $("repNew").hidden = false;
          $("androidSettings")?.prepend($("repNew"));
        }
        if ((tabDirty.displays || previousTool !== "androidSettings") && hooks.loadDisplays) {
          tabDirty.displays = false;
          hooks.loadDisplays();
        }
      }
      if (shared.statusReady) {
        syncComfortForPage(tool);
      }
      if (doc) {
        doc.title = `${tool ? TOOL_TITLES[tool] : page === "home" ? "Frame activity" : page[0].toUpperCase() + page.slice(1)} · Frame Control`;
      }
      recordTabViewed(page);
      workspace.hash = loc ? loc.hash : "";
      workspace.key = page === "games" ? `games:${workspace.scope}:${workspace.source}` : page === "apps" ? `apps:${workspace.apps}` : tool ? `${page}:${tool}` : page;
      const section = ["view", "shots", "device", "display"].includes(id) ? $(id) : null;
      restoreWorkspaceScroll(workspace.key, section);
    }

    function showNow(to) {
      if (loc && loc.hash !== "#" + to && hist?.pushState) hist.pushState(null, "", "#" + to);
      else if (loc && loc.hash !== "#" + to) loc.hash = "#" + to;
      showPage();
    }

    function typeOnHeadset() {
      showNow("pad");
      const padState = hooks.getPadState ? hooks.getPadState() : "off";
      if ((padState === "off" || padState === "error") && hooks.padStart) hooks.padStart();
      $("padType")?.focus({ preventScroll: true });
    }

    function renderHome(sample = shared.state) {
      if (!$("homeTitle")) return;
      const valid = sample && shared.stateRead.valid && shared.online !== false;
      $("homeTitle").textContent = valid ? "Ready when you are" : shared.online === false ? "Reconnect your Frame" : "Let's connect";
      $("homeReadiness").textContent = valid
        ? `${sample.hostname || "Steam Frame"} connected${sample.battery?.percent != null ? ` · ${sample.battery.percent}% battery` : ""}`
        : shared.online === false ? "Check the connection to see current activity and open apps." : "Checking your headset…";
      const androidApps = hooks.getAndroidApps ? hooks.getAndroidApps() : [];
      const running = valid ? androidApps.filter(a => a.running) : [];
      $("homeActivity").textContent = running.length ? `${running.length} app${running.length === 1 ? "" : "s"} running` : valid ? "Choose what to open next" : "Current activity unavailable";
      $("homeActivityNote").textContent = running.length ? "Android apps currently running on this Frame." : valid ? "Open Apps or Games to choose what to use next." : "Connect your Frame to read its current state.";
      $("homeRunning").innerHTML = running.map(a => `<button data-app-details="${esc(a.package)}">${esc(a.label || a.package)} <small>View app →</small></button>`).join("");
      const gm = hooks.getGm ? hooks.getGm() : null;
      const d = valid && gm ? gm.dl : null;
      const taskCount = shared.jobsRunning + (d ? 1 : 0);
      $("homeJobs").textContent = taskCount ? `${taskCount} task${taskCount === 1 ? "" : "s"} in progress` : "No active tasks";
      $("homeDownload").textContent = valid && d ? `${d.paused ? "Paused" : "Downloading"} ${gm.byId?.get(d.appid)?.name || d.appid} · ${d.percent ?? 0}%` : "Install progress stays here while you explore.";
    }

    // ---- Connection pill, banner, dialog, SSE stream & Devices tab ----
    function renderPill() {
      const s = link.s;
      if (!link.live || !s) return false;
      const dev = s.device ? s.device.name : "Frame";
      let dot = "wait", word, via, detail;
      if (s.phase === "connected") {
        dot = "on"; word = "Connected"; via = routeLabel(s);
        detail = `connected via ${viaText(s.via)}` + (s.via && s.via.rtt_ms != null ? `, ${s.via.rtt_ms} ms` : "");
      } else if (s.phase === "failed") {
        dot = "off"; word = "Offline";
        const left = s.retry_at ? Math.max(0, Math.ceil(s.retry_at - serverNow())) : null;
        via = left != null ? `retrying in ${left} s` : "";
        detail = s.error ? s.error.message : "not connected";
      } else {
        word = "Connecting…";
        const st = activeStage(s);
        via = st ? st.label.toLowerCase() : "";
        detail = via || "connecting";
      }
      if ($("conn")) {
        $("conn").innerHTML = `<span class="dot ${dot}"></span><span class="pt"><b>${esc(dev)}</b><span>${esc(word)}` +
          `${via ? `<span class="via"> · ${esc(via)}</span>` : ""}</span></span>`;
        $("conn").title = `${dev}: ${detail.replace(/[.\s]+$/, "")}. Click to see or change its addresses.`;
      }
      return true;
    }

    function renderBanner() {
      const s = link.s;
      if (!link.live || !s) return;
      if ($("offDetails")) $("offDetails").hidden = false;
      // A changed host key: never accepted by itself. The person checks the new key and decides.
      const hk = s.phase === "failed" && s.error && s.error.hostkey && s.device ? s.device.id : null;
      if ($("offTrust")) {
        $("offTrust").hidden = !hk;
        if (hk) $("offTrust").onclick = () => openTrust(hk);
      }
      if (s.phase === "failed" && s.error) {
        if ($("offline")) $("offline").hidden = false;
        if ($("offMsg")) $("offMsg").textContent = s.error.message;
        const tried = (s.probes || []).map(p => `${p.host}: ${asClause(p.detail)}`).join("; ");
        const left = s.retry_at ? Math.max(0, Math.ceil(s.retry_at - serverNow())) : null;
        if ($("offDetail")) {
          $("offDetail").textContent = `${s.device ? s.device.name : "Frame"} on ${netLabel(s)}. ${tried ? "Tried " + tried + ". " : ""}` +
            (left != null ? `Trying again in ${left} s.` : "");
        }
      } else if (s.phase === "connecting" && shared.online === false) {
        const st = activeStage(s);
        if ($("offDetail")) {
          $("offDetail").textContent = `Trying again: ${st ? asClause(st.label) + (st.detail ? " (" + st.detail + ")" : "") : "connecting"}…`;
        }
      }
    }

    function lanOffer(s, d) {
      const ip = shared.state && shared.state.ip, n = s.network || {};
      if (!d || d.transient || !ip || !PRIVATE_V4.test(ip) || ip === n.local_ip || !sameSubnet(ip, n.local_ip)) return null;
      if (d.addresses.some(a => a.host === ip) || (s.probes || []).some(p => p.ip === ip && p.kind !== "tailscale")) return null;
      const named = dv.data && dv.data.networks.find(x => x.id === n.id && x.name);
      return { ip, label: named ? named.name : n.ssid || "" };
    }

    function activeDevice() {
      const s = link.s;
      return s && s.device ? dv.list.find(x => x.id === s.device.id) : null;
    }

    function testQuietly(id) {
      api("/api/devices", { action: "test", id }).catch(() => {});
    }

    function renderConnAddrs() {
      const s = link.s, d = activeDevice(), list = $("connAddrs");
      if (!list) return;
      const offer = s && lanOffer(s, d);
      if ($("connOffer")) $("connOffer").hidden = !offer;
      if (offer && $("connOffer")) {
        const key = JSON.stringify([d.id, offer.ip, offer.label]);
        if ($("connOffer").dataset.key !== key) {
          $("connOffer").dataset.key = key;
          $("connOffer").innerHTML = `<div class="grow">The Frame is at <b>${esc(offer.ip)}</b> on this network. Add it, and
            Frame Control tries it first here, reaching the headset directly.</div>
            <button class="small action" id="connOfferAdd">Add ${esc(offer.ip)}</button>`;
          $("connOfferAdd").onclick = e => devAction(`Add ${offer.ip}`, {
            action: "address-add", id: d.id, host: offer.ip,
            kind: "lan", label: offer.label, first: true,
          }, e.currentTarget).then(res => res && testQuietly(d.id));
        }
      } else if ($("connOffer")) {
        $("connOffer").dataset.key = "";
      }
      if ($("connAdd")) $("connAdd").hidden = !d || !!d.transient;
      if (!d) { list.innerHTML = `<div class="sub">Loading…</div>`; cd.sig = ""; return; }
      if (d.transient) {
        list.innerHTML = `<div class="sub">This headset isn't set up in Frame Control yet, so ssh's own settings decide where it goes.
          Set Up Connection adds its addresses here.</div>`;
        cd.sig = "";
        return;
      }
      const probes = new Map((s.probes || []).map(p => [p.host, p]));
      const tested = new Map((((s.tests || {})[d.id] || {}).rows || []).map(r => [r.host, r]));
      const inUse = s.phase === "connected" && s.via ? s.via.host : null;
      const sig = JSON.stringify([d.id, d.addresses, [...probes.values(), ...tested.values()].map(p => [p.host, p.state, p.ssh, p.detail]), cd.editing, inUse]);
      if (sig === cd.sig || (cd.editing && $("ceHost") && cd.editDev === d.id && d.addresses.some(a => a.host === cd.editing))) return;
      cd.sig = sig;
      const held = doc && list.contains(doc.activeElement) && doc.activeElement.closest("[data-host]");
      const refocus = cd.refocus ? [cd.refocus, "[data-ed]"]
        : held ? [held.dataset.host, ["[data-mv='-1']", "[data-mv='1']", "[data-ed]", "[data-rm]"].find(q => doc.activeElement.matches(q))] : null;
      cd.refocus = null;
      list.innerHTML = d.addresses.map((a, i) => {
        if (cd.editing === a.host && cd.editDev === d.id) return `<div class="item addr"><div class="addr-edit conn-edit">
          <input type="text" id="ceHost" value="${esc(a.host)}" maxlength="253" aria-label="Address">
          <input type="text" id="ceLabel" value="${esc(a.label)}" maxlength="60" placeholder="Label" aria-label="Label">
          <button class="small action" id="ceSave">Save</button><button class="small" id="ceCancel">Cancel</button></div></div>`;
        const p = probes.get(a.host), t = tested.get(a.host);
        const result = a.host === inUse ? `<span class="res-ok">In use${p && p.detail ? " · " + esc(p.detail.toLowerCase()) : ""}</span>`
          : t ? `<span class="res-${esc(t.ssh || t.state)}">${esc(t.detail)}${t.ssh === "checking" ? " · checking SSH…" : ""}</span>`
          : p ? `<span class="res-${esc(p.state)}">${esc(p.detail)}</span>`
          : a.last_ok ? `Worked ${esc(ago(a.last_ok))}` : "Not tried on this network";
        return `<div class="item addr" data-host="${esc(a.host)}">
          <div class="grow"><div class="t">${esc(a.host)} <span class="tag">${esc(KIND_TAG[a.kind] || a.kind)}</span>${a.label ? ` <span class="sub">${esc(a.label)}</span>` : ""}</div>
            <div class="s">${result}</div></div>
          <button class="small" data-mv="-1" title="Try earlier" aria-label="Move ${esc(a.host)} up"${i ? "" : " disabled"}>↑</button>
          <button class="small" data-mv="1" title="Try later" aria-label="Move ${esc(a.host)} down"${i < d.addresses.length - 1 ? "" : " disabled"}>↓</button>
          <button class="small" data-ed>Edit</button><button class="small danger" data-rm>Remove</button></div>`;
      }).join("") || `<div class="sub">No addresses yet. Add the Frame's IP address below.</div>`;
      if (refocus) {
        const row = list.querySelector(`[data-host="${cssEscape(refocus[0])}"]`);
        const again = row && refocus[1] && row.querySelector(refocus[1]);
        if (row) (again && !again.disabled ? again : row.querySelector("[data-ed]")).focus();
      }
      list.querySelectorAll("[data-host]").forEach(row => {
        const host = row.dataset.host;
        row.querySelectorAll("[data-mv]").forEach(b => b.onclick = () =>
          devAction("Move " + host, { action: "address-move", id: d.id, host, delta: +b.dataset.mv }, b));
        row.querySelector("[data-ed]").onclick = () => {
          cd.editing = host; cd.editDev = d.id; cd.session++; renderConnAddrs(); $("ceHost").focus();
        };
        row.querySelector("[data-rm]").onclick = e => {
          if (host === inUse && !confirmFn(`${host} is how Frame Control is reaching the headset now. Remove it?`)) return;
          devAction(`Remove ${host}`, { action: "address-remove", id: d.id, host }, e.currentTarget);
        };
      });
      if ($("ceSave")) {
        const host = cd.editing, a = d.addresses.find(x => x.host === host), session = cd.session;
        let saving = false;
        const save = async e => {
          e.preventDefault();
          if (saving) return;
          const newHost = $("ceHost").value.trim(), label = $("ceLabel").value;
          if (!newHost) return $("ceHost").focus();
          saving = true;
          const res = await devAction(`Save ${host}`, { action: "address-update", id: d.id, host, newHost, kind: a.kind, label }, $("ceSave"));
          saving = false;
          if (res) testQuietly(d.id);
          if (!res || cd.session !== session) return;
          cd.editing = null; cd.sig = ""; cd.refocus = newHost;
          renderConnAddrs();
        };
        $("ceSave").onclick = save;
        [$("ceHost"), $("ceLabel")].forEach(i => i.onkeydown = e => { if (e.key === "Enter") save(e); if (e.key === "Escape") { e.preventDefault(); $("ceCancel").click(); } });
        $("ceCancel").onclick = () => { cd.editing = null; cd.session++; cd.sig = ""; cd.refocus = host; renderConnAddrs(); };
      }
    }

    function renderConnDlg() {
      const s = link.s;
      if (!s || !$("connDlg")?.open) return;
      $("connTitle").textContent = s.device ? s.device.name : "Connection";
      const connected = s.phase === "connected", isFailed = s.phase === "failed";
      $("connDot").className = "dot " + (connected ? "on" : isFailed ? "off" : "wait");
      $("connState").textContent = connected ? `Connected via ${routeLabel(s)}` : isFailed ? "Offline" : "Connecting…";
      $("connWhy").textContent = connected ? viaText(s.via) + (s.via && s.via.rtt_ms != null ? ` · answered in ${s.via.rtt_ms} ms` : "")
        : isFailed ? (s.error ? s.error.message : "Not connected")
        : `${s.reason || "Connecting"}…`;
      if (s.phase !== cd.phase) { $("connMore").open = !connected; cd.phase = s.phase; }
      $("connRetryBtn").hidden = !isFailed && !connected;
      $("connRetryBtn").classList.toggle("action", isFailed);
      $("connRetryBtn").textContent = isFailed ? "Retry now" : "Reconnect";
      $("connRetryBtn").title = isFailed ? "" : "Try the addresses again, in order";
      $("connSetup").hidden = connected;
      const n = s.network || {}, ts = n.tailscale || {};
      const facts = [["Network", n.ssid || n.name || "—"],
        ["This computer", n.local_ip || "—"], ["Router", n.gateway || "No default route"],
        ["Tailscale", ts.up ? `On${ts.ip ? " · " + ts.ip : ""}` : ts.installed ? "Installed, not running" : "Not installed"]];
      $("connNet").innerHTML = facts.map(([k, v]) => `<dt>${esc(k)}</dt><dd>${esc(v)}</dd>`).join("");
      $("connStages").innerHTML = (s.stages || []).map(st => `<li class="${st.state}"><span class="ic">${STAGE_ICON[st.state] || ""}</span>
        <span class="lb">${esc(st.id === "login" && s.device && s.device.user ? "Logging in as " + s.device.user : st.label)}</span>
        <span class="tm">${esc(st.state === "pending" ? "" : secs(st.started, st.ended))}</span>
        ${st.detail ? `<span class="dt">${esc(st.detail)}</span>` : ""}</li>`).join("") +
        (s.phase === "connected" ? `<li class="done"><span class="ic">✓</span><span class="lb">Connected</span><span class="tm"></span>
          <span class="dt">${esc(`via ${netLabel(s)}, ${viaText(s.via)}` + (s.via && s.via.rtt_ms != null ? `, ${s.via.rtt_ms} ms` : ""))}</span></li>` : "");
      renderConnAddrs();
      const left = s.phase === "failed" && s.retry_at ? Math.max(0, Math.ceil(s.retry_at - serverNow())) : null;
      $("connRetry").textContent = left != null ? `Trying again in ${left} s` : s.finished && s.phase === "connected" ? `Connected ${ago(s.finished)}` : "";
    }

    function onConnection(s) {
      const prev = link.s;
      link.s = s; link.live = !s.local; link.lastData = Date.now();
      link.offset = Date.now() / 1000 - s.now;
      if (!link.live) return;
      const devId = s.device && s.device.id;
      const routeChanged = prev && s.route_generation !== prev.route_generation;
      const newAttempt = win.frameSetupWizard?.state?.open && (s.attempt !== prev?.attempt || s.status_id !== prev?.status_id);
      const changed = routeChanged || newAttempt || s.phase !== link.phase || devId !== link.device;
      win.connDevice = devId || null;
      win.connName = s.device ? s.device.name : null;
      if (link.device !== null && devId !== link.device) {
        closeTrust();
        log(`Now using ${s.device.name}`, "ok");
        invalidateStatus();
        if ($("desktopBatteryAlert")) $("desktopBatteryAlert").checked = false;
        // Keep the cooldown across switches, but a new headset can start its own charge episode.
        desktopBattery.latched = false;
        if ($("desktopBatteryStatus")) $("desktopBatteryStatus").textContent = "Off. Headset changed; enable for this headset if wanted.";
        markTabsDirty();
        if (hooks.padReset) hooks.padReset();
        if (hooks.ctrlReset) hooks.ctrlReset();
        if (hooks.getLive && hooks.getLive() && hooks.toggleLive) hooks.toggleLive(false);
        clearTimer(shared.volTimer); shared.volTimer = null;
        if (hooks.clearViewerState) hooks.clearViewerState();
        // Lists and their buttons (Remove, Launch…) were the other headset's: clear them
        // before anyone clicks one, until the new headset's arrive.
        ["games", "titleList", "andApps", "flatpaks", "shotGrid", "gmGrid", "panelList"].forEach(id => {
          if ($(id)) $(id).innerHTML = `<div class="wait">Waiting for ${esc(s.device.name)}</div>`;
        });
        const disp = hooks.getDisp ? hooks.getDisp() : null;
        if (disp) { disp.list = []; disp.port = null; disp.seq++; }
        if (hooks.clearStoreOnSwitch) hooks.clearStoreOnSwitch();
        win.frameCustomArtwork?.close();
        if (hooks.resetShots) hooks.resetShots();
        if (hooks.resetClips) hooks.resetClips();
        renderHome();
        shared.titlesSeq++;
        shared.runningSeq++;
        if ($("storageResult")) $("storageResult").textContent = "Headset changed. Open Game storage or Refresh to read this headset.";
        shared.runningGames = [];
        if ($("nowRunning")) $("nowRunning").hidden = true;
        if ($("runningList")) $("runningList").innerHTML = "";
        ["titleDlg", "apkAltDlg", "pwDlg", "repDlg"].forEach(id => { if ($(id) && $(id).open) $(id).close(); });
        const wi = hooks.getWi ? hooks.getWi() : null;
        const preserveQueuedWi = wi && wi.open && wi.waitConnect && (!prev?.device || prev.device.id === "none" || !!prev.device.transient);
        if ($("wiDlg")?.open && (!wi || (!wi.job && !wi.starting && !preserveQueuedWi))) $("wiDlg").close();
        if ($("dispSel")) { $("dispSel").innerHTML = "<option>Loading…</option>"; $("dispSel").disabled = true; }
        if ($("dispCtl")) $("dispCtl").hidden = true;
        link.reload = true;     // everything on the page was the other headset's
        if ($("battChip")) $("battChip").hidden = true;
        closeDevPop();
      } else if (routeChanged || (refreshing && changed && win.frameSetupWizard?.state?.open)) {
        if (routeChanged) closeTrust();
        invalidateStatus();
      }
      // After the other headset's status is cleared: the dialog's offer reads it.
      renderPill(); renderConnDlg();
      win.frameSetupWizard?.connectionChanged(s);
      if (changed) {
        if (s.phase === "connected") {
          log(`Connected to ${s.device.name} via ${viaText(s.via)} on ${netLabel(s)}`, "ok");
          if ($("offline")) $("offline").hidden = true;
          const reload = link.reload;
          link.reload = false;
          const generation = shared.devGen;
          refresh().then(() => {
            if (generation !== shared.devGen) return;
            if (reload) reloadAll();
            checkContactPrompt();
          });
        } else if (s.phase === "failed" && s.error) {
          setOnline(false, s.error.message);
        } else if (s.phase === "connecting" && prev && prev.phase === "connected") {
          log(`${s.reason || "Reconnecting"}; reconnecting…`);
        }
      }
      renderBanner();
      if (hooks.renderFirstDay) hooks.renderFirstDay();
      if (hooks.wiConnectionUpdated) hooks.wiConnectionUpdated();
      const netId = s.network ? s.network.id || s.network.gateway || "" : null;
      if (s.devices_rev !== link.rev || devId !== link.device || (netId !== null && netId !== link.net)) {
        link.rev = s.devices_rev; link.net = netId;
        loadDevices();
      }
      link.phase = s.phase; link.device = devId;
      const problem = s.phase === "failed" && s.error ? (s.error.hostkey ? "hostkey" : s.error.auth || "") : "";
      if (problem !== link.problem) { link.problem = problem; renderDevices(); }
      if (page === "devices") renderTests();
    }

    async function watchConnection() {
      for (;;) {
        const ctl = AbortCtl ? new AbortCtl() : { signal: undefined, abort() {} };
        const watchdog = setInt(() => { if (Date.now() - link.lastData > 40000) ctl.abort(); }, 5000);
        try {
          link.lastData = Date.now();
          if (!fetchFn) throw new Error("fetch unavailable");
          const r = await fetchFn("/api/connection/events", { headers: { "X-Frame-UI": getUiKey() }, signal: ctl.signal });
          if (!r.ok || !r.body) throw new Error(`HTTP ${r.status}`);
          const reader = r.body.getReader(), dec = new TextDec();
          let buf = "";
          for (;;) {
            const { value, done } = await reader.read();
            if (done) break;
            link.lastData = Date.now();
            buf += dec.decode(value, { stream: true });
            let i;
            while ((i = buf.indexOf("\n\n")) >= 0) {
              const chunk = buf.slice(0, i); buf = buf.slice(i + 2);
              if (chunk.startsWith("data: ")) onConnection(JSON.parse(chunk.slice(6)));
            }
          }
        } catch {
          try { onConnection(await api("/api/connection")); } catch {}
        } finally { clearInt(watchdog); }
        if (link.s && link.s.local) return;
        await sleep(2000);
      }
    }

    async function retryNow() {
      try { await api("/api/devices", { action: "retry" }); } catch (e) { toast(e.message, true); }
    }

    async function setUpHeadset(alias, host) {
      return act(`Set Up Connection for ${alias}`, () => api("/api/devices", { action: "setup", alias, ...(host ? { host } : {}) }));
    }

    function openSetupWizard(alias, opts = {}) {
      if (HOST.mobile && win.frameApp && win.frameApp.setUpConnection) return win.frameApp.setUpConnection();
      if ($("connDlg")?.open) $("connDlg").close();
      if (win.frameSetupWizard) return win.frameSetupWizard.open({ alias: alias || "frame", ...opts });
      return setUpHeadset(alias || "frame", opts.host);
    }

    function setUpActive() {
      const s = link.s;
      return openSetupWizard(s && s.device ? s.device.alias : "frame");
    }

    // ---- Devices tab ----
    async function loadDevices() {
      if (!link.live) return;
      const seq = ++devicesSeq;
      let data;
      try { data = await api("/api/devices"); } catch (e) { if (seq === devicesSeq && $("devList")) failed($("devList"), e); return; }
      if (seq !== devicesSeq) return;
      dv.data = data;
      dv.list = dv.data.devices;
      if (trustReview && trustReview.target !== trustTarget(trustReview.id)) closeTrust();
      if (!dv.list.some(d => d.id === dv.sel)) dv.sel = dv.data.active;
      const sel = $("devSel");
      if (sel) {
        sel.hidden = dv.list.length < 2;
        sel.innerHTML = dv.list.map(d => `<option value="${esc(d.id)}"${d.active ? " selected" : ""}>${esc(d.name)}</option>`).join("");
      }
      if (win.frameApp && win.frameApp.devicesChanged) {
        win.frameApp.devicesChanged(dv.list.map(d => ({ id: d.id, name: d.name, alias: d.alias, active: !!d.active })));
      }
      renderDevices();
    }

    async function useDevice(id) {
      const d = dv.list.find(x => x.id === id);
      if (!d || d.active) return;
      const res = await act(`Switch to ${d.name}`, () => api("/api/devices", { action: "use", id }));
      if (!res) {  // refused (an install is running): show the headset still in use
        const current = dv.list.find(x => x.active);
        if (current && $("devSel")) $("devSel").value = current.id;
        return;
      }
      // The Devices tab shows the headset now in use, not the one it was showing before.
      if (dv.sel !== id) { dv.sel = id; dv.found = null; dv.editing = null; renderDevices(); }
    }

    async function devAction(label, body, btn) {
      const res = await act(label, () => api("/api/devices", body), btn);
      if (res) loadDevices();
      return res;
    }

    function deviceStatus(d) {
      const s = link.s;
      if (d.active && s) {
        return s.phase === "connected" ? ["on", `Connected via ${routeLabel(s)}`]
          : s.phase === "failed" ? ["off", s.error ? s.error.short || s.error.message : "Offline", s.error && s.error.message] : ["", "Connecting…"];
      }
      const last = Math.max(0, ...d.addresses.map(a => a.last_ok || 0));
      return ["", d.transient ? "Not set up in Frame Control" : last ? `Last connected ${ago(last)}` : "Not connected yet"];
    }

    function renderDevices() {
      if (!dv.data) return;
      const focus = doc?.activeElement?.closest?.("[data-dev-details], [data-use]");
      const focusedId = focus?.dataset.devDetails || focus?.dataset.use;
      const focusedAction = focus?.dataset.devDetails ? "data-dev-details" : "data-use";
      if ($("devCount")) $("devCount").textContent = dv.list.length;
      if ($("devList")) {
        $("devList").innerHTML = dv.list.map(d => {
          const [dot, text, full] = deviceStatus(d);
          return `<div class="item dev-item${d.id === dv.sel ? " sel" : ""}" data-dev="${esc(d.id)}">
            <button class="dev-details grow" data-dev-details="${esc(d.id)}" aria-pressed="${d.id === dv.sel}" aria-label="Details for ${esc(d.name)}"><span class="dot ${dot}"></span><span><span class="t">${esc(d.name)} ${d.active ? '<span class="tag">In use</span>' : ''}</span>
            <span class="s"${full ? ` title="${esc(full)}"` : ''}>${esc(text)}</span></span></button>
            ${d.active ? "" : `<button class="small" data-use="${esc(d.id)}">Use this headset</button>`}</div>`;
        }).join("") || `<div class="sub">No headsets yet. Add one to get started.</div>`;
        $("devList").querySelectorAll("[data-dev]").forEach(el => el.onclick = e => {
          if (e.target.closest("[data-use]")) return useDevice(e.target.closest("[data-use]").dataset.use);
          if (e.target.closest("[data-dev-details]")) {
            dv.sel = el.dataset.dev; dv.found = null; dv.editing = null; renderDevices();
          }
        });
        if (focusedId) [...$("devList").querySelectorAll(`[${focusedAction}]`)].find(b => (b.dataset.devDetails || b.dataset.use) === focusedId)?.focus();
      }
      const n = dv.data.network;
      if ($("netNow")) {
        $("netNow").textContent = n ? `${n.name}${n.gateway && !n.name.includes(n.gateway) ? ` (router ${n.gateway})` : ""}${n.tailscale && n.tailscale.up ? " · Tailscale on" : ""}` : "Checking…";
      }
      if ($("netName") && (!doc || doc.activeElement !== $("netName"))) {
        const known = n && dv.data.networks.find(x => x.id === n.id);
        $("netName").value = known ? known.name || "" : "";
        $("netName").disabled = $("netSave").disabled = !(n && n.id);
      }
      renderDetail();
      renderConnDlg();
    }

    function renderDetail() {
      const d = dv.list.find(x => x.id === dv.sel), el = $("devDetail");
      if (!el) return;
      if (!d) { el.innerHTML = `<div class="sub">Pick a headset.</div>`; return; }
      if (doc && el.contains(doc.activeElement) && doc.activeElement.matches("input, select") && el.dataset.dev === d.id) {
        renderTests(); return;
      }
      el.dataset.dev = d.id;
      if (d.transient) {
        el.innerHTML = `<div class="shelf-head"><h2>${esc(d.name)}</h2></div>
          <div class="sub">This is the <code>${esc(d.alias)}</code> SSH alias, which Set Up Connection hasn't configured, so
            ssh's own settings decide where it goes. Run Set Up Connection to manage its addresses here.</div>
          <div class="row" style="margin-top:14px"><button class="action small" id="dvSetup">Set Up Connection…</button></div>`;
        $("dvSetup").onclick = () => openSetupWizard(d.alias);
        return;
      }
      const kinds = Object.entries(dv.data.kinds);
      const kindSel = (id, v) => `<select id="${id}">${kinds.map(([k, label]) => `<option value="${k}"${k === v ? " selected" : ""}>${esc(label)}</option>`).join("")}</select>`;
      const rows = d.addresses.map((a, i) => dv.editing === a.host ? `<div class="item addr"><div class="addr-edit">
          <input type="text" id="edHost" value="${esc(a.host)}" maxlength="253" aria-label="Address">${kindSel("edKind", a.kind)}
          <input type="text" id="edLabel" value="${esc(a.label)}" maxlength="60" placeholder="Label" aria-label="Label">
          <button class="small action" id="edSave">Save</button><button class="small" id="edCancel">Cancel</button></div></div>`
        : `<div class="item addr" data-host="${esc(a.host)}">
          <div class="grow"><div class="t">${esc(a.host)} <span class="tag">${esc(KIND_TAG[a.kind] || a.kind)}</span>${a.label ? ` <span class="sub">${esc(a.label)}</span>` : ""}</div>
            <div class="s">${a.network_names.length ? "Worked on " + esc(a.network_names.join(", ")) : "Hasn't worked on any network yet"}
              · last OK ${esc(ago(a.last_ok))}${a.last_rtt_ms != null ? ` (${esc(a.last_rtt_ms)} ms)` : ""}</div>
            <div class="s test" data-test="${esc(a.host)}"></div></div>
          <button class="small" data-mv="-1" title="Try earlier"${i ? "" : " disabled"}>↑</button>
          <button class="small" data-mv="1" title="Try later"${i < d.addresses.length - 1 ? "" : " disabled"}>↓</button>
          <button class="small" data-ed>Edit</button><button class="small danger" data-rm>Remove</button></div>`).join("");
      const err = d.active && link.s && link.s.phase === "failed" ? link.s.error : null;
      const problem = err && err.hostkey ? `<div class="item dev-problem" role="alert"><div class="grow"><div class="t">${err.hostkey.state === "missing"
            ? "Its saved SSH identity is missing" : "Its SSH identity has changed"}</div>
            <div class="s">${esc(err.message)}</div></div><button class="small action" id="dvTrustNow">Check the new key…</button></div>`
        : err && err.auth === "denied" ? `<div class="item dev-problem" role="alert"><div class="grow"><div class="t">The headset didn't accept this computer's key</div>
            <div class="s">Set Up Connection pairs this computer with it again. On the headset, Developer Mode must be on.</div></div>
            <button class="small action" id="dvPair">Set Up Connection…</button></div>` : "";
      el.innerHTML = `<div class="shelf-head"><h2>${esc(d.name)}</h2>${d.active ? '<span class="count">In use</span>' : ""}<span class="spacer"></span>
          ${d.active ? "" : `<button class="small action" id="dvUse">Use this headset</button>`}</div>${problem}
        <form class="dev-name" id="dvNameForm">
          <label>Name<input type="text" id="dvName" value="${esc(d.name)}" maxlength="60"></label>
          <button class="small" type="submit">Rename</button></form>
        <h3>Addresses <span class="h3-note">tried all at once; the first in the list wins a tie</span></h3>
        <div class="list" id="dvAddrs">${rows || '<div class="sub">No addresses yet: add one, or find it below.</div>'}</div>
        <form class="addr-add" id="dvAdd">
          <input type="text" id="adHost" maxlength="253" placeholder="IP address or host name" aria-label="New address">
          <input type="text" id="adLabel" maxlength="60" placeholder="Label, e.g. Office" aria-label="Label">
          <button class="small" type="submit">Add</button></form>
        <div class="row" style="margin-top:14px">
          <button class="small action" id="dvTest"${d.addresses.length ? "" : " disabled"}>Test now</button>
          <button class="small" id="dvTs">Find on Tailscale</button>
          <button class="small" id="dvMdns">Find on this network</button>
          <span class="spacer"></span>
          <button class="small danger" id="dvRemove">Remove headset…</button></div>
        <div class="found" id="dvFound"></div>
        <details class="adv"${dv.adv ? " open" : ""}><summary>Advanced</summary>
          <form class="dev-form" id="dvForm">
            <label>SSH alias<input type="text" value="${esc(d.alias)}" readonly title="Terminal: ssh ${esc(d.alias)}"></label>
            <label>User<input type="text" id="dvUser" value="${esc(d.user)}" maxlength="64"></label>
            <label>Port<input type="text" id="dvPort" value="${esc(d.port)}" maxlength="5" inputmode="numeric"></label>
          </form>
          <div class="row" style="margin-top:10px"><button class="small" id="dvSave">Save</button>
            <span class="sub">In Terminal it's <code>ssh ${esc(d.alias)}</code>. User and port are written to its block in <code>~/.ssh/config</code> too.</span></div>
          <div class="row" style="margin-top:14px"><button class="small" id="dvTrust" title="After reinstalling SteamOS the headset shows a new identity">Check its key…</button>
            <span class="sub">Identity: ${d.pinned ? "saved. A different device answering at one of these addresses is refused."
              : d.identity_lost ? "the saved key is missing or can't be read, so nothing is trusted until you check its key."
              : "not saved yet; the next connection saves it."}</span></div>
          <div class="hint">SteamOS 0.5.6 stopped publishing mDNS names. If a <code>.local</code> name stops working, Frame Control tries its last known IP on the same network. Find on this network checks nearby IPs; you can also enter the headset's IP above or use its SSH alias. A found SSH port is checked against the headset's saved identity before use.</div>
          <div class="hint">An address's kind is worked out from it: <code>.local</code> names are mDNS, <code>100.x</code> and
            <code>.ts.net</code> are Tailscale, and other IPs are this network. Edit an address to set it yourself.</div>
        </details>`;
      el.querySelector(".adv").ontoggle = e => { dv.adv = e.target.open; };
      if ($("dvUse")) $("dvUse").onclick = () => useDevice(d.id);
      const saveDev = btn => devAction(`Save ${d.name}`, {
        action: "update", id: d.id, name: $("dvName").value,
        user: $("dvUser").value, port: $("dvPort").value,
      }, btn);
      $("dvSave").onclick = e => saveDev(e.currentTarget);
      $("dvNameForm").onsubmit = e => { e.preventDefault(); saveDev(e.submitter); };
      $("dvAdd").onsubmit = e => {
        e.preventDefault();
        const host = $("adHost").value.trim();
        if (!host) return $("adHost").focus();
        devAction(`Add ${host}`, { action: "address-add", id: d.id, host, kind: "", label: $("adLabel").value });
      };
      el.querySelectorAll("[data-host]").forEach(row => {
        const host = row.dataset.host;
        row.querySelectorAll("[data-mv]").forEach(b => b.onclick = () =>
          devAction("Move " + host, { action: "address-move", id: d.id, host, delta: +b.dataset.mv }, b));
        row.querySelector("[data-ed]").onclick = () => { dv.editing = host; el.dataset.dev = ""; renderDetail(); $("edHost").focus(); };
        row.querySelector("[data-rm]").onclick = e => devAction(`Remove ${host}`, { action: "address-remove", id: d.id, host }, e.currentTarget);
      });
      if ($("edSave")) {
        const host = dv.editing;
        $("edSave").onclick = async e => {
          dv.editing = null;
          await devAction(`Save ${host}`, {
            action: "address-update", id: d.id, host, newHost: $("edHost").value.trim(),
            kind: $("edKind").value, label: $("edLabel").value,
          }, e.currentTarget);
        };
        $("edCancel").onclick = () => { dv.editing = null; el.dataset.dev = ""; renderDetail(); };
      }
      $("dvTest").onclick = e => devAction(`Test ${d.name}'s addresses`, { action: "test", id: d.id }, e.currentTarget);
      $("dvTs").onclick = e => findOn("tailscale", d, e.currentTarget);
      $("dvMdns").onclick = e => findOn("mdns", d, e.currentTarget);
      $("dvTrust").onclick = () => openTrust(d.id);
      if ($("dvTrustNow")) $("dvTrustNow").onclick = () => openTrust(d.id);
      if ($("dvPair")) $("dvPair").onclick = () => openSetupWizard(d.alias);
      $("dvRemove").onclick = () => askRemove(d);
      renderFound(d);
      renderTests();
    }

    function renderTests() {
      if (!doc) return;
      const d = dv.list.find(x => x.id === dv.sel), t = d && link.s && (link.s.tests || {})[d.id];
      doc.querySelectorAll("#dvAddrs [data-test]").forEach(el => {
        const row = t && t.rows.find(r => r.host === el.dataset.test);
        el.className = "s test" + (row ? ` res-${row.ssh || row.state}` : "");
        el.textContent = row ? `Test: ${row.detail}${row.ssh === "checking" ? " · checking SSH…" : ""}` : "";
      });
    }

    async function findOn(where, d, btn) {
      btn.disabled = true;
      $("dvFound").innerHTML = `<div class="wait">${where === "tailscale" ? "Asking Tailscale for its devices…" : "Looking for headsets on this network…"}</div>`;
      try {
        dv.found = { where, dev: d.id, data: await api(`/api/devices/${where}?id=${encodeURIComponent(d.id)}`) };
      } catch (e) { dv.found = { where, dev: d.id, error: e.message }; }
      finally { btn.disabled = false; }
      if (dv.sel === d.id) renderFound(d);
    }

    function renderFound(d) {
      const f = dv.found, el = $("dvFound");
      if (!el) return;
      if (!f || f.dev !== d.id) { el.innerHTML = ""; return; }
      if (f.error) { el.innerHTML = `<div class="sub">${esc(f.error)}</div>`; return; }
      const add = (host, kind, label, done) => done ? `<span class="sub">Added</span>`
        : `<button class="small" data-add="${esc(host)}" data-kind="${kind}" data-label="${esc(label)}">Add ${esc(host)}</button>`;
      let rows;
      if (f.where === "tailscale") {
        if (!f.data.up) { el.innerHTML = `<div class="sub">${esc(f.data.message)}</div>`; return; }
        rows = f.data.peers.slice(0, 20).map(p => `<div class="item"><span class="dot ${p.online ? "on" : ""}"></span>
          <div class="grow"><div class="t">${esc(p.name)} ${p.likely ? '<span class="tag">Likely</span>' : ""}</div>
          <div class="s">${esc(p.dns)} · ${esc(p.ip || "")} · ${esc(p.os || "?")} · ${p.online ? "online" : "offline"}</div></div>
          ${p.added ? '<span class="sub">Added</span>' : add(p.dns || p.ip, "tailscale", "Tailscale", false) + (p.ip && p.dns ? add(p.ip, "tailscale", "Tailscale IP", false) : "")}</div>`);
      } else {
        rows = f.data.hosts.map(h => `<div class="item"><span class="dot ${h.state === "answered" ? "on" : ""}"></span>
          <div class="grow"><div class="t">${esc(h.host)} ${h.advertised ? '<span class="tag">SteamOS devkit</span>' : ""}</div>
          <div class="s res-${esc(h.state)}">${esc(h.detail)}${h.ip ? " · " + esc(h.ip) : ""}</div></div>
          ${add(h.host, h.host.endsWith(".local") ? "mdns" : "lan", h.host.endsWith(".local") ? "mDNS" : "Local network", h.added)}${h.ip && h.ip !== h.host && !h.ip.includes(":") && !h.added ? add(h.ip, "lan", "", false) : ""}</div>`);
        if (!f.data.tool) rows.push(`<div class="sub">Install Bonjour (Windows) or avahi (Linux) to search for SteamOS devkit services.</div>`);
        rows.push(`<div class="sub">${f.data.scan_requires_pin ? "Enter this headset's IP above to pair it first. The subnet search starts after its SSH identity is saved." : `Checked ${Number(f.data.scanned || 0)} nearby IPs against this headset's saved SSH identity.`} A device may be absent if SSH is off or this computer is on another subnet.</div>`);
      }
      el.innerHTML = `<h3>${f.where === "tailscale" ? "On your tailnet" : "On this network"}</h3>` +
        (rows.length ? `<div class="list">${rows.join("")}</div>` : `<div class="sub">Nothing found.</div>`);
      el.querySelectorAll("[data-add]").forEach(b => b.onclick = async () => {
        const res = await devAction(`Add ${b.dataset.add}`, {
          action: "address-add", id: d.id, host: b.dataset.add,
          kind: b.dataset.kind, label: b.dataset.label,
        }, b);
        if (res && doc) { b.replaceWith(Object.assign(doc.createElement("span"), { className: "sub", textContent: "Added" })); }
      });
    }

    let trustReview = null;

    function trustTarget(id) {
      const device = dv.list.find(item => item.id === id);
      return device && JSON.stringify([device.user, device.port, device.addresses?.map(address => address.host)]);
    }

    function closeTrust() {
      if (!trustReview) return;
      trustReview = null;
      $("trustGo").disabled = true;
      if ($("trustDlg").open) $("trustDlg").close();
    }

    async function openTrust(id) {
      const dialog = $("trustDlg");
      const review = { id, target: trustTarget(id) };
      trustReview = review;
      const current = () => trustReview === review && dialog.open && review.target === trustTarget(id);
      const d = dv.list.find(x => x.id === id);
      const name = d ? d.name : "the headset";
      $("trustTitle").textContent = `Check ${name}'s key`;
      $("trustText").textContent = "Asking the headset for its key…";
      $("trustKeys").innerHTML = ""; $("trustMsg").textContent = "";
      $("trustHow").hidden = true; $("trustGo").disabled = true;
      $("trustCancel").onclick = closeTrust;
      dialog.oncancel = closeTrust;
      dialog.onclose = () => { if (!dialog.open) closeTrust(); };
      $("trustForm").onsubmit = e => e.preventDefault();
      if (!dialog.open) dialog.showModal();
      let res;
      try { res = await api("/api/devices", { action: "identity-scan", id }); }
      catch (e) { if (current()) $("trustText").textContent = e.message; return; }
      if (!current()) return;
      const scan = res.scan;
      const fingerprint = scan.fingerprint;
      const saved = (scan.saved || []).map(k => `${k.type} ${k.fingerprint}`).join("\n")
        || ((scan.recorded || []).length ? `${scan.recorded.join("\n")}\n(recorded; the saved file is missing or unreadable)` : "None");
      $("trustKeys").innerHTML = [["Saved key", saved], ["It shows now", `${scan.type} ${scan.fingerprint}`], ["At", scan.host]]
        .map(([k, v]) => `<dt>${esc(k)}</dt><dd style="white-space:pre-wrap; word-break:break-all"><code>${esc(v)}</code></dd>`).join("");
      if (scan.matches) {
        $("trustText").textContent = `${name} shows the key already saved for it, so there's nothing to change. If it still won't connect, try Test now.`;
        return;
      }
      $("trustText").textContent = scan.recorded_match
        ? `${name} shows the key recorded for it before, but the saved copy is missing or can't be read. Trust it to save it again.`
        : (scan.saved || []).length || (scan.recorded || []).length
        ? `${name} now shows a different SSH key from the one saved. That's expected after SteamOS was reinstalled or reset, or if this is a new headset at the same address. If none of that happened, don't trust it: another device may be answering in its place.`
        : `No key is saved for ${name} yet. Trust this one if it's your headset.`;
      $("trustCmd").textContent = `ssh-keygen -lf /etc/ssh/ssh_host_${HOST_KEY_FILE[scan.type] || "ecdsa"}_key.pub`;
      $("trustHow").hidden = false;
      $("trustGo").disabled = false;
      $("trustForm").onsubmit = async e => {
        e.preventDefault();
        if (!current() || $("trustGo").disabled) return;
        $("trustGo").disabled = true;
        try {
          const result = await api("/api/devices", { action: "identity-trust", id, fingerprint });
          if (!current()) return;
          closeTrust();
          log(result.message, "ok"); toast(result.message);
          loadDevices();
        } catch (error) {
          if (current()) $("trustMsg").textContent = `Not saved. ${error.message} Close this and check the key again.`;
        }
      };
    }

    function askRemove(d) {
      $("rmDevTitle").textContent = `Remove ${d.name}?`;
      $("rmDevText").textContent = `Frame Control forgets this headset, its ${d.addresses.length} address${d.addresses.length === 1 ? "" : "es"} and its saved identity. Its SSH keys stay.`;
      $("rmDevConfigText").textContent = `Also remove the '${d.alias}' entry from ~/.ssh/config (Terminal's ssh ${d.alias} stops working)`;
      $("rmDevConfig").checked = dv.list.filter(x => !x.transient).length === 1; $("rmMsg").textContent = "";
      $("rmDevConfig").parentElement.hidden = !d.managed;
      $("rmCancel").onclick = () => $("rmDevDlg").close();
      $("rmDevForm").onsubmit = async e => {
        e.preventDefault();
        const res = await devAction(`Remove ${d.name}`, { action: "remove", id: d.id, config: $("rmDevConfig").checked }, $("rmGo"));
        if (res) $("rmDevDlg").close();
      };
      $("rmDevDlg").showModal();
    }

    function bindEvents() {
      win.connPill = renderPill;
      win.connBanner = renderBanner;

      if ($("offSetup") && win.frameApp && win.frameApp.setUpConnection) {
        $("offSetup").hidden = false;
        $("offSetup").onclick = () => win.frameApp.setUpConnection();
      }
      if ($("conn")) {
        $("conn").onclick = () => {
          if (!link.live) { if (shared.online === false) refresh(); return; }
          cd.editing = null; cd.sig = ""; cd.phase = null;
          $("connDlg")?.showModal(); renderConnDlg();
          if (!dv.data) loadDevices();
        };
      }
      if ($("offDetails")) $("offDetails").onclick = () => $("conn")?.click();
      if ($("connClose")) $("connClose").onclick = () => $("connDlg")?.close();
      if ($("connDevices")) $("connDevices").onclick = () => { $("connDlg")?.close(); if (loc) loc.hash = "devices"; };
      if ($("connRetryBtn")) $("connRetryBtn").onclick = retryNow;
      if ($("offRetry")) $("offRetry").onclick = () => { if (link.live) retryNow(); else refresh(); };
      if ($("connSetup")) $("connSetup").onclick = setUpActive;
      if ($("connAdd")) {
        $("connAdd").onsubmit = async e => {
          e.preventDefault();
          const d = activeDevice(), host = $("caHost").value.trim();
          if (!d) return;
          if (!host) return $("caHost").focus();
          const res = await devAction(`Add ${host}`, { action: "address-add", id: d.id, host, kind: "", label: $("caLabel").value });
          if (res) { $("caHost").value = ""; $("caLabel").value = ""; testQuietly(d.id); }
        };
      }
      if ($("devSel")) $("devSel").onchange = e => useDevice(e.target.value);
      if ($("netSave")) {
        $("netSave").onclick = e => {
          const n = dv.data && dv.data.network;
          if (n && n.id) devAction("Name this network", { action: "name-network", network: n.id, name: $("netName").value }, e.currentTarget);
        };
      }
      if ($("devAdd")) {
        $("devAdd").onclick = () => {
          const alias = (dv.data && dv.data.nextAlias) || "frame-2";
          if (win.frameSetupWizard) {
            win.frameSetupWizard.open({ alias, host: "", isNew: true });
            return;
          }
          $("addAlias").value = alias;
          $("addHost").value = ""; $("addMsg").textContent = "";
          $("addCancel").onclick = () => $("addDevDlg").close();
          $("addDevDlg").showModal();
          $("addAlias").select();
        };
      }
      if ($("addDevForm")) {
        $("addDevForm").onsubmit = async e => {
          e.preventDefault();
          const alias = $("addAlias").value.trim(), host = $("addHost").value.trim();
          $("addGo").disabled = true;
          try {
            const res = await api("/api/devices", { action: "setup", alias, ...(host ? { host } : {}) });
            log(res.message, "ok"); toast(res.message);
            $("addDevDlg").close();
          } catch (err) { $("addMsg").textContent = err.message; }
          finally { $("addGo").disabled = false; }
        };
      }
      if ($("drainStart")) {
        $("drainStart").onclick = () => changeComfort(drainOnly ? "Stop monitoring" : "Monitor plugged-in drain",
          drainOnly ? { action: "cancel", id: comfortSession } : { action: "monitor" }, $("drainStart"));
      }
      if ($("comfortForm")) {
        $("comfortForm").onsubmit = async e => {
          e.preventDefault();
          await changeComfort("Start session", {
            action: "start", minutes: Number($("sessionMinutes").value), breakMinutes: Number($("breakMinutes").value),
            stillMinutes: Number($("stillMinutes").value), batteryAlert: $("batteryAlert").checked, heatAlert: $("heatAlert").checked,
          }, $("sessionStart"));
        };
      }
      if ($("sessionCancel")) {
        $("sessionCancel").onclick = async () => {
          await changeComfort("Cancel session", { action: "cancel" }, $("sessionCancel"));
        };
      }
      if ($("testNotification")) {
        $("testNotification").onclick = () => act("Test notification", async () => {
          await localNotification("Comfort notifications are enabled on this device.", true);
          return { message: "Test notification sent. Check your device's notification settings if it didn't appear." };
        });
      }
      if ($("desktopBatteryAlert")) {
        $("desktopBatteryAlert").onchange = () => {
          desktopBattery.invalidate();
          if ($("desktopBatteryStatus")) {
            $("desktopBatteryStatus").textContent = $("desktopBatteryAlert").checked
              ? "On. Waiting for two fresh status readings confirming low charge and battery drain."
              : "Off.";
          }
        };
      }
      if (doc?.querySelectorAll) {
        doc.querySelectorAll("[data-go]").forEach(b => b.onclick = () => {
          const to = b.dataset.go;
          if (to === "pad") return typeOnHeadset();
          showNow(to);
        });
      }
      if ($("nowSend")) $("nowSend").onclick = () => $("fileInput")?.click();
      if ($("castBtn")) {
        $("castBtn").onclick = () => {
          showNow("capture");
          if (hooks.setView) hooks.setView("headset");
          if (hooks.getLive && !hooks.getLive() && hooks.toggleLive) hooks.toggleLive(true);
          $("viewer")?.scrollIntoView({ behavior: "smooth", block: "center" });
          $("viewer")?.requestFullscreen?.().catch(() => {});
        };
      }
      if ($("appsInstalled")?.append && $("androidLibrary")) $("appsInstalled").append($("androidLibrary"));
      if ($("appsLinux")?.append && $("apps")) $("appsLinux").append($("apps"));
      for (const target of [win, $("scroll")]) {
        if (target?.addEventListener) {
          target.addEventListener("scroll", () => {
            if (loc && workspace.hash === loc.hash) workspace.y = scroller().scrollTop;
          }, { passive: true });
        }
      }
      if ($("libraryScope")) $("libraryScope").onclick = e => { const b = e.target.closest("[data-scope]"); if (b) selectLibrary(workspace.source, b.dataset.scope); };
      if ($("librarySources")) $("librarySources").onclick = e => { const b = e.target.closest("[data-library-source]"); if (b) selectLibrary(b.dataset.librarySource); };
      if ($("appViews")) $("appViews").onclick = e => { const b = e.target.closest("[data-app-view]"); if (b) selectApps(b.dataset.appView); };
      if ($("homeLog")) $("homeLog").onclick = () => $("drawer")?.classList.toggle("open");
      if ($("closeLog")) $("closeLog").onclick = () => $("drawer")?.classList.remove("open");
      if (win?.addEventListener) {
        win.addEventListener("hashchange", showPage);
        win.addEventListener("hashchange", () => { if (loc && loc.hash === "#devices") loadDevices(); });
      }
      if (doc?.addEventListener) {
        doc.addEventListener("visibilitychange", () => {
          desktopBattery.invalidate();
          if (!doc.hidden && shared.online === false) refresh();
          handleComfortVisibility();
        });
      }
      if (win.frameApp && win.frameApp.onUseDevice) {
        win.frameApp.onUseDevice(id => useDevice(id));
      }
      if (deps.startPolling !== false) {
        retryInterval = setInt(() => {
          if (link.live && link.s && link.s.phase === "failed") {
            renderPill(); renderBanner(); renderConnDlg();
          }
        }, 1000);
        if (retryInterval && typeof retryInterval.unref === "function") retryInterval.unref();
      }
    }

    function destroy() {
      closeTrust();
      clearTimer(pollTimer); pollTimer = null;
      clearTimer(comfortTimer); comfortTimer = null;
      clearInt(retryInterval); retryInterval = null;
    }

    if (deps.bind !== false) bindEvents();

    return {
      PAGES, SECONDARY_PAGES, SECTION_PAGE, TOOL_TITLES,
      link, dv, cd, workspace, tabDirty, tabsSeen, tabsPending, desktopBattery, shared,
      get page() { return page; },
      set page(v) { page = v; },
      get comfortActive() { return comfortActive; },
      set comfortActive(v) { comfortActive = !!v; },
      get comfortHydrated() { return comfortHydrated; },
      get comfortBusy() { return comfortBusy; },
      get comfortTimer() { return comfortTimer; },
      get comfortSession() { return comfortSession; },
      get comfortSeen() { return comfortSeen; },
      ago, secs, routeLabel, netLabel, viaText, failureReason, asClause, activeStage, primaryPage,
      setConn, setOnline, reloadAll, schedule, refresh, refreshAfterAudio,
      localNotification, renderComfort, changeComfort, pollComfort,
      comfortViewOpen, comfortShouldPoll, scheduleComfortPoll, resetComfort,
      syncComfortPolling, syncComfortForPage, handleComfortVisibility, desktopBatterySample,
      recordTabViewed, flushPendingTabs, markTabsDirty, loadActiveTab,
      saveWorkspaceScroll, restoreWorkspaceScroll, selectLibrary, selectApps, selectDiscover,
      showPage, showNow, typeOnHeadset, renderHome,
      renderPill, renderBanner, renderConnDlg, renderConnAddrs, lanOffer, activeDevice, testQuietly,
      onConnection, watchConnection, pairedDevice, retryNow, setUpHeadset, openSetupWizard, setUpActive,
      loadDevices, useDevice, devAction, deviceStatus, renderDevices, renderDetail, renderTests,
      findOn, renderFound, openTrust, closeTrust, askRemove,
      destroy,
    };
  }

  return {
    PAGES,
    SECONDARY_PAGES,
    SECTION_PAGE,
    TOOL_TITLES: DEFAULT_TOOL_TITLES,
    STAGE_ICON,
    KIND_TAG,
    PRIVATE_V4,
    HOST_KEY_FILE,
    DesktopBatteryAlert,
    sameSubnet,
    activeStage,
    netLabel,
    viaText,
    failureReason,
    asClause,
    primaryPage,
    mount,
    create: mount,
  };
});
