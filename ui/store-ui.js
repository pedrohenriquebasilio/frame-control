/* Android / SideQuest / GitHub / F-Droid store, Steam owned & store catalog,
 * installed Android apps, Quest/Meta import, install queue, Flatpak ARM64 quick
 * installs, First-Day Essentials onboarding card, and Add/Install chooser. */
(function (root, factory) {
  if (typeof module === 'object' && module.exports) module.exports = factory();
  else root.FrameStoreUI = factory();
})(typeof window === 'object' ? window : globalThis, function () {
  'use strict';

  const QUICK = [
    ["Remmina", "org.remmina.Remmina"],
    ["Moonlight", "com.moonlight_stream.Moonlight"],
    ["Firefox", "org.mozilla.firefox"],
    ["Chromium", "org.chromium.Chromium"],
    ["VLC", "org.videolan.VLC"],
    ["Vesktop", "dev.vencord.Vesktop"],
    ["Jellyfin", "org.jellyfin.JellyfinDesktop"],
    ["RetroArch", "org.libretro.RetroArch"],
    ["Flatseal", "com.github.tchx84.Flatseal"]
  ];

  const CDN = "https://cdn.cloudflare.steamstatic.com/steam/apps";
  const FLABEL = { 3: "Frame Verified", 2: "Playable", 1: "Unsupported", 0: "Frame Unknown" };
  const FCLASS = { 3: "v-works", 2: "v-maybe", 1: "v-no", 0: "f-0" };

  // Same live-verified ID allowlist as frame_store.SEARCH_TAGS; the server validates every request.
  const STEAM_TAGS = {"21978": "VR", "4182": "Singleplayer", "3859": "Multiplayer", "1752": "Rhythm", "1774": "Shooter", "19": "Action", "492": "Indie", "1664": "Puzzle", "21": "Adventure", "1773": "Arcade", "1685": "Co-op", "3843": "Online Co-Op", "3841": "Local Co-Op", "7368": "Local Multiplayer", "599": "Simulation", "9": "Strategy", "122": "RPG", "597": "Casual", "699": "Racing", "701": "Sports", "1667": "Horror", "1663": "FPS", "1621": "Music", "1625": "Platformer", "1695": "Open World", "3810": "Sandbox", "1662": "Survival", "1742": "Story Rich", "3834": "Exploration", "1654": "Relaxing", "1716": "Roguelike", "3959": "Roguelite", "3839": "First-Person", "1697": "Third Person", "3942": "Sci-fi", "1684": "Fantasy", "1775": "PvP", "6730": "PvE", "493": "Early Access", "7481": "Controller"};
  const STEAM_TAG_LIMIT = 5;

  const FIRST_DAY_STORAGE_KEY = "frameControl.firstDayDismissed";
  const FIRST_DAY_ITEMS = [
    { id: "moonlight", kind: "flatpak", flatpak: "com.moonlight_stream.Moonlight", name: "Moonlight", desc: "Stream PC games to a floating panel" },
    { id: "vlc", kind: "flatpak", flatpak: "org.videolan.VLC", name: "VLC", desc: "Play local videos and network media" },
    { id: "firefox", kind: "flatpak", flatpak: "org.mozilla.firefox", name: "Firefox", desc: "Desktop web browser on the Frame" },
    { id: "chromium", kind: "flatpak", flatpak: "org.chromium.Chromium", name: "Chromium", desc: "Web apps and WebXR in the headset" },
    { id: "android-browse", kind: "nav", target: "browse", name: "Android & F-Droid store", desc: "Browse VR, emulator and panel APKs", cta: "Browse" },
    { id: "sideload", kind: "action", action: "install", name: "Sideload an APK or game", desc: "Install a file, SideQuest backup or catalog", cta: "Add & install" },
  ];

  // The store's categories (ui/apk_sources/_categories.py): what a Frame is good for, not F-Droid's phone-centred list.
  const STORE_CATS = [
    ["", "Home", "Android apps for your Frame", "VR games, emulators, video and reading apps that work in a panel. Free, from open sources.", '<path d="M4 11.5 12 5l8 6.5V19a1 1 0 0 1-1 1h-4.5v-5h-5v5H5a1 1 0 0 1-1-1z"/>'],
    ["vr", "VR", "Made for headsets", "OpenXR games and experiences that fill the room, not a panel.", '<path d="M3.5 8.5A1.5 1.5 0 0 1 5 7h14a1.5 1.5 0 0 1 1.5 1.5v6A1.5 1.5 0 0 1 19 16h-3.5l-2-2.5h-3l-2 2.5H5a1.5 1.5 0 0 1-1.5-1.5z"/><circle cx="8" cy="11.5" r="1.5"/><circle cx="16" cy="11.5" r="1.5"/>'],
    ["games", "Games", "Play in a panel", "Puzzle, strategy, card and action games that play well on a big floating screen.", '<path d="M7 9h10a4 4 0 0 1 3.9 4.9l-.6 2.6a2 2 0 0 1-3.4.9L14.5 15h-5l-2.4 2.4a2 2 0 0 1-3.4-.9l-.6-2.6A4 4 0 0 1 7 9z"/><path d="M8 11.5v3M6.5 13h3"/><circle cx="15.5" cy="12" r=".6" fill="currentColor"/><circle cx="17" cy="13.6" r=".6" fill="currentColor"/>'],
    ["emulators", "Emulators", "Classic games, big screen", "RetroArch, Dolphin, PPSSPP and friends. Bring your own games.", '<rect x="4" y="5" width="16" height="11" rx="1.5"/><path d="M9 20h6M12 16v4"/><path d="M8 10.5h3M9.5 9v3"/><circle cx="15" cy="10.5" r=".8" fill="currentColor"/>'],
    ["watch", "Watch & listen", "Your own cinema", "Video players, streaming front-ends, music and podcasts.", '<rect x="3.5" y="5.5" width="17" height="11" rx="1.5"/><path d="m10.5 8.5 4 2.5-4 2.5z" fill="currentColor"/><path d="M8 20h8"/>'],
    ["read", "Read & learn", "Books, news and more", "E-book and comic readers, news, dictionaries and learning apps.", '<path d="M12 7c-2-1.5-5-2-8-1.5v12c3-.5 6 0 8 1.5 2-1.5 5-2 8-1.5v-12c-3-.5-6 0-8 1.5zM12 7v12"/>'],
    ["create", "Create", "Make something", "Drawing, photo editing, music and recording.", '<path d="m14.5 5.5 4 4L9 19H5v-4z"/><path d="m12.5 7.5 4 4"/>'],
    ["work", "Work", "Get things done", "Notes, tasks, documents, calendars and calculators.", '<rect x="4" y="7" width="16" height="12" rx="1.5"/><path d="M9 7V5.5A1.5 1.5 0 0 1 10.5 4h3A1.5 1.5 0 0 1 15 5.5V7M4 12h16"/>'],
    ["web", "Web & chat", "Stay connected", "Browsers, email, messaging and social apps.", '<circle cx="12" cy="12" r="8"/><path d="M4 12h16M12 4c2.5 2.5 2.5 13.5 0 16M12 4c-2.5 2.5-2.5 13.5 0 16"/>'],
    ["tools", "Tools", "Handy utilities", "File managers, passwords, remote access and developer tools.", '<path d="M14.5 6.5a4 4 0 0 0-5.3 5.3L4.5 16.5l3 3 4.7-4.7a4 4 0 0 0 5.3-5.3l-2.4 2.4-2.6-.4-.4-2.6z"/>'],
  ];

  const GLYPH_VR = `<svg viewBox="0 0 48 48" fill="none" stroke="currentColor" stroke-width="2.4" aria-hidden="true"><rect x="5" y="15" width="38" height="20" rx="8"/><circle cx="17" cy="25" r="3.5"/><circle cx="31" cy="25" r="3.5"/></svg>`;
  const GLYPH_APP = `<svg viewBox="0 0 48 48" fill="none" stroke="currentColor" stroke-width="2.4" aria-hidden="true"><rect x="8" y="8" width="13" height="13" rx="3.5"/><rect x="27" y="8" width="13" height="13" rx="3.5"/><rect x="8" y="27" width="13" height="13" rx="3.5"/><rect x="27" y="27" width="13" height="13" rx="3.5"/></svg>`;
  const RUNS = {
    works: ["✓ Works on the Frame", "works"],
    ready: ["Should install", "ready"],
    unknown: ["Not checked yet", "unknown"],
    blocked: ["May not run", "blocked"],
    warning: ["Reported not working", "warning"],
    issues: ["Reported issues", "issues"],
  };
  const META_VERDICT = {
    works: ["v-works", "Works on Frame"],
    maybe: ["v-maybe", "Works with problems"],
    no: ["v-no", "Doesn't work"],
  };

  function defaultEsc(s) {
    return String(s ?? "").replace(/[&<>"']/g, c => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
    }[c]));
  }

  function defaultGb(n) {
    return n >= 1e12 ? (n / 1e12).toFixed(2) + " TB" : n >= 1e9 ? (n / 1e9).toFixed(1) + " GB" : (n / 1e6).toFixed(0) + " MB";
  }

  function defaultDur(s) {
    const d = Math.floor(s / 86400), h = Math.floor(s % 86400 / 3600), m = Math.floor(s % 3600 / 60);
    return d ? `${d}d ${h}h` : h ? `${h}h ${m}m` : `${m}m`;
  }

  function regionalPriceText(value) {
    return String(value).replace(/\s+/g, " ").trim().replace(/([^\d\s.,-])(?=\d)/g, "$1 ");
  }

  function price(p, esc = defaultEsc) {
    if (!p || !Number.isFinite(p.final ?? p.initial) || (p.final ?? p.initial) < 0) return "Price unavailable";
    const f = n => {
      try { return regionalPriceText(new Intl.NumberFormat("en", { style: "currency", currency: p.currency }).format(n / 100)); }
      catch { return `${(n / 100).toFixed(2)} ${p.currency || ""}`; }
    };
    const fin = p.final ?? p.initial ?? 0;
    const finalText = p.final_formatted || f(fin), originalText = p.initial_formatted || f(p.initial);
    return p.initial > fin ? `<s>${esc(regionalPriceText(originalText))}</s>${esc(regionalPriceText(finalText))}` : esc(regionalPriceText(finalText));
  }

  function steamArt(g, extra = "", esc = defaultEsc) {
    const src = g.image || `${CDN}/${g.id}/header.jpg`;
    return `<span class="steam-art ${extra}"><span aria-hidden="true">${esc(g.name)}</span><img loading="lazy" src="${esc(src)}" alt="" data-fallback="${CDN}/${g.id}/header.jpg" onerror="if(this.dataset.fallback){const next=this.dataset.fallback;delete this.dataset.fallback;if(this.src!==next){this.src=next;return;}}this.hidden=true"></span>`;
  }

  function steamType(g) {
    return ({ game: "Game", dlc: "DLC", demo: "Demo", music: "Soundtrack", package: "Package", bundle: "Bundle" })[g.type] || "Steam title";
  }

  function steamPrice(g, esc = defaultEsc) {
    if (g.free === true) return "Free to play";
    const discount = g.price?.discount_percent ?? g.discount_percent;
    const badge = Number.isInteger(discount) && discount > 0 && discount <= 100 ? `<span class="steam-discount" aria-label="${discount}% off">−${discount}%</span>` : "";
    if (g.price && (g.price.final != null || g.price.initial != null)) return badge + price(g.price, esc);
    if (g.price_text) return badge + `${g.original_price_text ? `<s>${esc(regionalPriceText(g.original_price_text))}</s>` : ""}${esc(regionalPriceText(g.price_text))}`;
    return "Price unavailable";
  }

  function steamMedia(g) {
    const movies = (g.movies || []).filter(m => m.sources?.some(s => /^https:\/\//.test(s.url)));
    return [...movies.map(m => ({ ...m, kind: "movie" })), ...(g.screenshots || []).filter(s => /^https:\/\//.test(s)).map((url, i) => ({ kind: "image", url, thumbnail: url, name: `Screenshot ${i + 1}` }))];
  }

  const storeCat = id => STORE_CATS.find(c => c[0] === (id || "")) || STORE_CATS[0];
  const catIcon = id => `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linejoin="round" stroke-linecap="round" aria-hidden="true">${storeCat(id)[4]}</svg>`;
  const storeName = s => String(s || "").replace(/ \(demo\)$/i, "");
  const storeHue = name => [...String(name)].reduce((n, c) => (n * 31 + c.charCodeAt(0)) >>> 0, 7) % 360;
  const storeInitial = name => [...String(name || "?")][0].toUpperCase();
  const storeText = text => String(text || "").replace(/<[^>]*>/g, " ").replace(/&nbsp;/g, " ");
  const storeOpenSource = o => o.open_source === true || /^(MIT|Apache|[AL]?GPL|BSD|MPL|ISC|CC0|Unlicense)/i.test(o.license || "");
  const storeKind = o => o.vr ? "VR" : o.vr === false ? "Flat-screen app" : "Android app";
  const storePickEligible = o => o.verdict?.tone !== "blocked" && o.compat_report?.verdict !== "no";

  function sourcePage(url) {
    try { const u = new URL(url); return ["https:", "http:"].includes(u.protocol) ? u.href : ""; }
    catch { return ""; }
  }

  function storeImage(path, alt, eager = false, esc = defaultEsc) {
    return /^\/source-image\/[\w-]+$/.test(path || "") ? `<img src="${esc(path)}" alt="${esc(alt)}" loading="${eager ? "eager" : "lazy"}" decoding="async">` : "";
  }

  function storeArt(o, cls = "", eager = false, path = null, alt = null, extra = "", esc = defaultEsc) {
    const art = o.artwork || {}, label = alt || `${o.name} artwork`, fallback = `<span class="art-glyph">${o.vr ? GLYPH_VR : GLYPH_APP}</span>`;
    const valid = u => /^\/source-image\/[\w-]+$/.test(u || "");
    if (!path && !valid(art.banner) && (art.screenshots || []).some(valid)) {
      const shots = art.screenshots.filter(valid).slice(0, 3);
      return `<span class="store-art shots ${cls}" style="--hue:${storeHue(o.name)}" role="img" aria-label="${esc(label)}">${fallback}${shots.map(u => storeImage(u, "", eager, esc)).join("")}${extra}</span>`;
    }
    if (!path && !valid(art.banner) && valid(art.icon)) {
      return `<span class="store-art icon-art ${cls}" style="--hue:${storeHue(o.name)}" role="img" aria-label="${esc(label)}">${fallback}<img class="art-backdrop" src="${esc(art.icon)}" alt="" loading="${eager ? "eager" : "lazy"}" decoding="async"><img class="art-mark" src="${esc(art.icon)}" alt="" loading="${eager ? "eager" : "lazy"}" decoding="async">${extra}</span>`;
    }
    const image = path || art.banner || art.screenshots?.[0];
    const under = !path && valid(art.icon)
      ? `<img class="art-wash" src="${esc(art.icon)}" alt="" loading="lazy" decoding="async"><img class="art-icon" src="${esc(art.icon)}" alt="" loading="lazy" decoding="async">`
      : fallback;
    return `<span class="store-art ${cls}${image ? "" : " no-image"}" style="--hue:${storeHue(o.name)}">${under}${storeImage(image, label, eager, esc)}${extra}</span>`;
  }

  function storeIcon(o, esc = defaultEsc) {
    return `<span class="store-icon" style="--hue:${storeHue(o.name)}" aria-hidden="true">${esc(storeInitial(o.name))}${storeImage(o.artwork?.icon, "", false, esc)}</span>`;
  }

  function sourceMark(s, esc = defaultEsc) {
    const name = storeName(s);
    return `<span class="offer-mark" style="--hue:${storeHue(name)}" aria-hidden="true">${esc(name === "SideQuest" ? "SQ" : name === "F-Droid" ? "Fd" : name.slice(0, 2))}</span>`;
  }

  function sourceDescription(s) {
    const kinds = {
      fdroid: "Free and open-source Android apps",
      itch: "Games from independent developers",
      github: "Releases straight from the developers",
      sidequest: "VR games and apps. Its terms don't allow searching it from here, so browse it on its website.",
    };
    return s.description || kinds[s.kind] || "Apps from this repository";
  }

  function sourceToken(s, esc = defaultEsc) {
    const t = s.token;
    if (!t) return "";
    const note = t.rejected ? "GitHub rejected this token, so searches continue without it. Replace or clear it."
      : t.from === "env" ? "Using the token from FRAME_GITHUB_TOKEN."
      : t.set ? "A token is saved."
      : "Optional: a token raises GitHub's limit of 60 requests an hour.";
    return `<form class="source-token" data-token="${esc(s.id)}"><input name="token" type="password" autocomplete="off" spellcheck="false" aria-label="${esc(storeName(s.name))} access token" placeholder="${t.set ? "Replace access token" : "Access token"}"><button class="small">Save</button>${t.from === "saved" ? `<button type="button" class="small" data-clear-token="${esc(s.id)}">Clear</button>` : ""}</form><small>${esc(note)}</small>`;
  }

  function storeRuns(o, esc = defaultEsc) {
    const [text, cls] = RUNS[o.verdict?.tone] || RUNS.unknown;
    const report = o.compat_report, extra = o.verdict?.tone === "blocked" && ["no", "maybe"].includes(report?.verdict);
    return `<span class="store-compat-badges"><span class="runs ${cls}" title="${esc(o.verdict?.label || "Not yet checked on the Frame")}">${text}</span>${extra ? `<span class="runs warning">${report.verdict === "no" ? "Reported not working" : "Reported issues"}</span>` : ""}</span>`;
  }

  function storeReportDetails(o, esc = defaultEsc) {
    const report = o.compat_report;
    return report ? `<div class="detail-verdict ${report.verdict === "works" ? "works" : "warning"}"><strong>Saved compatibility reports</strong>${report.lines.map(line => `<p>${esc(line)}</p>`).join("")}<p>Reports can cover other versions or runtimes. You can still try installing unless this build has a compatibility blocker.</p></div>` : "";
  }

  function detailBadges(o, esc = defaultEsc) {
    return `<span class="store-badge">${storeKind(o)}</span>${storeRuns(o, esc)}<span class="store-badge">Free</span>${storeOpenSource(o) ? '<span class="store-badge">Open source</span>' : ""}`;
  }

  function storeEmpty(message, esc = defaultEsc) {
    return `<div class="store-empty"><svg viewBox="0 0 120 100" fill="none" aria-hidden="true"><rect x="18" y="25" width="60" height="55" rx="12" fill="currentColor" opacity=".08"/><rect x="29" y="18" width="60" height="55" rx="12" stroke="currentColor" opacity=".35"/><circle cx="61" cy="43" r="15" stroke="currentColor" stroke-width="3"/><path d="m72 55 17 18M17 12v10m-5-5h10m79-4v10m-5-5h10" stroke="currentColor" stroke-width="3" stroke-linecap="round"/></svg><h2>${message ? "Couldn't load apps" : "A little further to explore."}</h2><p>${message ? esc(message) : "No apps found this time. Try a different name, another category, or turn on phone-only apps."}</p><button class="action" id="storeReset">${message ? "Try again" : "Back to the store"}</button></div>`;
  }

  function questSize(bytes) {
    if (bytes == null) return "";
    if (bytes >= 1073741824) return `${(bytes / 1073741824).toFixed(1)} GB`;
    if (bytes >= 1048576) return `${Math.round(bytes / 1048576)} MB`;
    return `${Math.max(1, Math.round(bytes / 1024))} KB`;
  }

  // Percent-decode what decodes; keep any byte sequence that isn't UTF-8 as typed.
  function decodeLenient(s) {
    return s.replace(/(?:%[0-9a-f]{2})+/gi, run => {
      const b = run.match(/%[0-9a-f]{2}/gi);
      let out = "", i = 0;
      while (i < b.length) {
        const v = parseInt(b[i].slice(1), 16);
        const n = v < 0x80 ? 1 : v >= 0xC2 && v < 0xE0 ? 2 : v >= 0xE0 && v < 0xF0 ? 3 : v >= 0xF0 && v < 0xF5 ? 4 : 0;
        if (n) { try { out += decodeURIComponent(b.slice(i, i + n).join("")); i += n; continue; } catch {} }
        out += b[i]; i++;
      }
      return out;
    });
  }

  // Moves a login typed into the address into the login fields.
  function moveLogin(form) {
    const el = form.elements;
    el.url.value = el.url.value.replace(/^[\u0000- ]+|[\u0000- ]+$/g, "").replace(/[\t\n\r]/g, "");
    let u;
    if (el.url.value.includes("@") && el.url.value.includes("\\")) return false;
    try { u = new URL(el.url.value); } catch { return !el.url.value.includes("@"); }
    if (!u.username && !u.password) return true;
    const user = decodeLenient(u.username), pass = decodeLenient(u.password);
    u.username = ""; u.password = ""; el.url.value = u.href;
    if (!el.username.value) el.username.value = user;
    if (!el.password.value) el.password.value = pass;
    el.username.closest("details").open = true;
    return true;
  }

  function installLinkRequest(raw) {
    const value = String(raw || "").trim();
    if (value.length > 4096) throw new Error("That link is too long. Paste a direct download or Frame Control install link.");
    let link;
    try { link = new URL(value); } catch { throw new Error("Paste a complete https:// download link or Frame Control install link."); }
    let kind = "url", target = value;
    if (link.protocol === "frame-control:") {
      const keys = [...new Set(link.searchParams.keys())];
      if (link.hostname !== "install" || !["", "/"].includes(link.pathname) || keys.length !== 1 || !["url", "manifest"].includes(keys[0]) || link.searchParams.getAll(keys[0]).length !== 1) {
        throw new Error("This Frame Control install link is not valid.");
      }
      kind = keys[0]; target = link.searchParams.get(kind);
      try { link = new URL(target); } catch { throw new Error("The install link needs a complete download URL."); }
    }
    if (!target || target.length > 2048 || !["https:", "http:"].includes(link.protocol) || link.username || link.password) {
      throw new Error("Use a public download URL without a username or password.");
    }
    return { kind, target };
  }

  function mount(deps = {}) {
    const doc = deps.document || (typeof document === "object" ? document : null);
    const win = deps.window || (typeof window === "object" ? window : globalThis);
    const loc = deps.location !== undefined ? deps.location : (win && win.location);
    const storage = deps.localStorage !== undefined ? deps.localStorage : (typeof localStorage !== "undefined" ? localStorage : null);
    const $ = deps.$ || (id => (doc ? doc.getElementById(id) : null));
    const esc = deps.esc || defaultEsc;
    const gb = deps.gb || defaultGb;
    const dur = deps.dur || defaultDur;
    const log = deps.log || (() => {});
    const toast = deps.toast || (() => {});
    const api = deps.api || (async () => ({}));
    const act = deps.act || (async (_label, fn) => fn());
    const failed = deps.failed || ((el, e) => { if (el && !e?.stale) el.innerHTML = `<div class="sub">${esc(e?.message || e)}</div>`; });
    const runJob = deps.runJob || (async (_label, _key, start) => start());
    const confirmFn = deps.confirm || (typeof confirm === "function" ? (msg => confirm(msg)) : (() => true));
    const scroller = deps.scroller || (() => ({ scrollTop: 0, scrollTo() {} }));
    const scrollToY = deps.scrollToY || (() => {});
    const setTimer = deps.setTimeout || setTimeout;
    const clearTimer = deps.clearTimeout || clearTimeout;
    const matchMediaFn = deps.matchMedia || (typeof matchMedia === "function" ? matchMedia : (() => ({ matches: false })));
    const consoleObj = deps.console || console;
    const installing = deps.installing || new Set();
    const queued = deps.queued || new Set();
    const shared = deps.shared || { state: null, stateRead: { valid: false }, online: null, devGen: 0 };
    const hooks = deps.hooks || {};

    const getTabDirty = () => (hooks.getTabDirty ? hooks.getTabDirty() : null);
    const getWorkspace = () => (hooks.getWorkspace ? hooks.getWorkspace() : { source: "all", scope: "installed", apps: "installed" });
    const renderHome = () => { if (hooks.renderHome) hooks.renderHome(); };
    const showPage = () => { if (hooks.showPage) hooks.showPage(); };
    const refresh = () => (hooks.refresh ? hooks.refresh() : Promise.resolve());
    const renderStatus = s => { if (hooks.render) hooks.render(s); };
    const selectLibrary = (...a) => { if (hooks.selectLibrary) hooks.selectLibrary(...a); };
    const selectApps = (...a) => { if (hooks.selectApps) hooks.selectApps(...a); };
    const selectDiscover = (...a) => { if (hooks.selectDiscover) hooks.selectDiscover(...a); };
    const openReport = (...a) => { if (hooks.openReport) hooks.openReport(...a); };
    const loadReports = () => { if (hooks.loadReports) hooks.loadReports(); };
    const setTelemetry = (...a) => (hooks.setTelemetry ? hooks.setTelemetry(...a) : Promise.resolve());
    const sendFiles = (...a) => { if (hooks.sendFiles) hooks.sendFiles(...a); };
    const getWi = () => (hooks.getWi ? hooks.getWi() : { queue: [] });
    const wiNext = () => { if (hooks.wiNext) hooks.wiNext(); };

    // ---- Install queue ----
    let queueTimer = null;
    async function loadQueue() {
      clearTimer(queueTimer);
      let jobs;
      try { ({ jobs } = await api("/api/queue")); } catch { jobs = null; }
      if (jobs) {
        if ($("installQueue")) $("installQueue").hidden = !jobs.length;
        if ($("queueCount")) $("queueCount").textContent = jobs.length ? `${jobs.length}` : "";
        if ($("queueList")) {
          $("queueList").innerHTML = jobs.map(j => `<div class="item"><div class="grow"><div class="t">${esc(j.label)}</div>
            <div class="s">${esc(j.queued ? j.stage || "Queued" : `${j.stage || "Starting"}${j.percent != null ? ` · ${Math.round(j.percent)}%` : ""}`)}</div></div>
            ${j.queued ? `<button class="small" data-unqueue="${esc(j.job)}">Remove</button>` : `<span class="tag">Installing</span>`}</div>`).join("");
        }
      }
      if (!jobs || jobs.length) queueTimer = setTimer(loadQueue, 2000);
    }

    // ---- Flatpak install ----
    function installFlatpak(id) {
      if (installing.has(id)) return;
      const msg = $("fpMsg");
      if (msg) { msg.textContent = `Checking and installing ${id}…`; msg.className = "hint"; }
      toast(`Installing ${id}. This can take a few minutes…`);
      const done = runJob(
        `Install ${id}`,
        id,
        () => api("/api/flatpak", { action: "install", id }),
        () => {},
        e => { if (msg) { msg.textContent = e.message; msg.className = "hint err"; } }
      ).then(res => {
        if (res && msg) { msg.textContent = res.message || `Installed ${id}`; msg.className = "hint"; }
        return refresh();
      });
      if (shared.state) renderStatus(shared.state);
      return done;
    }

    // ---- First-day essentials onboarding card ----
    let firstDayHidden = false;
    function firstDayDismissed() {
      if (firstDayHidden) return true;
      try { return storage?.getItem(FIRST_DAY_STORAGE_KEY) === "1"; } catch { return false; }
    }
    function dismissFirstDay() {
      firstDayHidden = true;
      try { storage?.setItem(FIRST_DAY_STORAGE_KEY, "1"); } catch {}
      renderFirstDay();
    }
    function renderFirstDay(sample = shared.state) {
      const card = $("firstDayCard");
      if (!card) return;
      const connected = shared.online !== false && !!(sample && shared.stateRead.valid);
      if (!connected || firstDayDismissed()) { card.hidden = true; return; }
      const have = new Set((sample.flatpaks || []).map(f => f.id));
      const flatpakItems = FIRST_DAY_ITEMS.filter(item => item.kind === "flatpak");
      const installedCount = flatpakItems.filter(item => have.has(item.flatpak)).length;
      const androidCount = Array.isArray(androidApps) ? androidApps.length : 0;
      const prog = $("firstDayProgress");
      if (prog) {
        prog.hidden = installedCount === 0;
        prog.textContent = `${installedCount} of ${flatpakItems.length} installed`;
      }
      const sub = $("firstDaySub");
      if (sub) {
        sub.textContent = installedCount === flatpakItems.length
          ? "All starter Linux apps are installed. Browse Android apps or sideload anytime."
          : `Quick installs and tools for ${sample.hostname || "your connected Frame"}.`;
      }
      if ($("firstDayList")) {
        $("firstDayList").innerHTML = FIRST_DAY_ITEMS.map(item => {
          if (item.kind === "flatpak") {
            const done = have.has(item.flatpak);
            const busy = installing.has(item.flatpak);
            const control = done
              ? `<span class="essentials-badge done" aria-label="${esc(item.name)} installed">Installed ✓</span>`
              : busy
                ? `<button type="button" class="small" disabled>Installing…</button>`
                : `<button type="button" class="small action" data-quick="${esc(item.flatpak)}">Install</button>`;
            return `<div class="essentials-item${done ? " done" : ""}" data-firstday-item="${esc(item.id)}">
              <div class="grow"><div class="t">${esc(item.name)}</div><div class="s">${esc(item.desc)}</div></div>
              <div class="essentials-act">${control}</div>
            </div>`;
          }
          if (item.kind === "nav") {
            const hasAndroid = androidCount > 0;
            const badge = hasAndroid ? `<span class="essentials-badge done">${androidCount} on Frame</span>` : "";
            return `<div class="essentials-item${hasAndroid ? " done" : ""}" data-firstday-item="${esc(item.id)}">
              <div class="grow"><div class="t">${esc(item.name)}</div><div class="s">${esc(item.desc)}</div></div>
              <div class="essentials-act">${badge}<button type="button" class="small" data-firstday-nav="${esc(item.target)}">${esc(item.cta)}</button></div>
            </div>`;
          }
          return `<div class="essentials-item" data-firstday-item="${esc(item.id)}">
            <div class="grow"><div class="t">${esc(item.name)}</div><div class="s">${esc(item.desc)}</div></div>
            <div class="essentials-act"><button type="button" class="small" data-firstday-action="${esc(item.action)}">${esc(item.cta)}</button></div>
          </div>`;
        }).join("");
      }
      card.hidden = false;
    }

    // ---- Add / Install chooser ----
    function openInstallChooser() {
      if ($("installLinkError")) $("installLinkError").hidden = true;
      if ($("installChooser") && !$("installChooser").open) $("installChooser").showModal();
    }

    // ---- Steam games: owned & store ----
    const gm = {
      src: "owned", owned: null, byId: new Map(), country: null, dl: null, q: "", storeDraft: "",
      filters: { owned: new Set(["3", "2", "0", "1"]), store: new Set(["3", "2", "0", "1"]) },
      results: [], shown: 0, shownBySource: { owned: 0, store: 0 }, store: [], storeQ: null, poll: null, seq: 0,
      type: "all", sort: "relevance", vr: "all", price: "any", discount: false, tags: [], hidef2p: false,
      catalog: false, mediaIndex: 0, start: 0, total: null, pageSize: 50, hasMore: false, browseLoaded: false,
      loading: false, error: "", detail: null, detailSeq: 0,
    };
    let gmTimer = null;
    let steamHls = null, steamMediaSeq = 0, steamHlsLoad = null;

    async function loadOwned() {
      const dirty = getTabDirty();
      if (dirty) dirty.owned = false;
      const generation = shared.devGen;
      if ($("gmReload")) $("gmReload").disabled = true;
      try {
        const r = await api("/api/steam/owned");
        if (generation !== shared.devGen) return;
        gm.owned = r.games; gm.country = r.country || gm.country; gm.dl = r.download;
        gm.byId = new Map(gm.owned.map(g => [g.id, g]));
      } catch (e) {
        if (generation !== shared.devGen) return;
        if (dirty) dirty.owned = true;
        if (!gm.owned && $("gmGrid")) failed($("gmGrid"), e);
        if (!e.offline) log("Steam library: " + e.message, "e");
        clearTimer(gm.poll);
        if (gm.dl) gm.poll = setTimer(loadOwned, 15000);
        return;
      } finally { if (generation === shared.devGen && $("gmReload")) $("gmReload").disabled = false; }
      const d = gm.dl, name = d && gm.byId.get(d.appid)?.name;
      if ($("gmDl")) {
        $("gmDl").textContent = d ? `${d.paused ? "Paused" : "Downloading"} ${name || d.appid} · ${d.percent ?? 0}%` +
          (d.eta > 0 && !d.paused ? ` · ${dur(d.eta)} left` : "") : "";
      }
      clearTimer(gm.poll);
      if (d) gm.poll = setTimer(loadOwned, doc && doc.hidden ? 30000 : 5000);
      renderChips(); filterGames(true); renderHome();
      if ($("steamDetail")?.open && gm.detail && $("steamDetailActions")) {
        $("steamDetailActions").innerHTML = gameButtons(gm.detail.id, gm.detail.name, gm.detail.free === true, true);
      }
    }

    function renderChips() {
      const counts = {};
      (gm.src === "owned" ? gm.owned || [] : gm.store).forEach(g => counts[g.frame] = (counts[g.frame] || 0) + 1);
      if ($("gmChips")) {
        $("gmChips").innerHTML = [3, 2, 0, 1].map(k => `<button class="chip vchip ${FCLASS[k]}" data-f="${k}"
          aria-pressed="${gm.filters[gm.src].has(String(k))}">${FLABEL[k]} (${(counts[k] || 0).toLocaleString()})</button>`).join("");
      }
    }

    function renderSteamTagOptions() {
      if (!$("gmTagQ") || !$("gmTagOptions")) return;
      const q = $("gmTagQ").value.trim().toLowerCase();
      const matches = Object.entries(STEAM_TAGS).filter(([, name]) => name.toLowerCase().includes(q)).sort((a, b) => a[1].localeCompare(b[1]));
      $("gmTagOptions").innerHTML = matches.map(([id, name]) => `<label><input type="checkbox" data-steam-tag="${id}" ${gm.tags.includes(id) ? "checked" : ""} ${gm.tags.length >= STEAM_TAG_LIMIT && !gm.tags.includes(id) ? "disabled" : ""}> ${esc(name)}</label>`).join("") || '<span class="sub">No matching tags.</span>';
    }

    function renderSteamFilters() {
      const active = [];
      if (gm.type !== "all") active.push(gm.type === "game" ? "Games" : "DLC");
      if (gm.vr !== "all") active.push(gm.vr === "required" ? "VR only" : "VR supported");
      if (gm.price !== "any") active.push(gm.price === "free" ? "Free" : `Up to ${gm.price} (${gm.country || "Steam region"})`);
      if (gm.discount) active.push("On sale");
      if (gm.hidef2p) active.push("Hide free-to-play");
      if (gm.tags.length) active.push(`Tags: ${gm.tags.map(id => STEAM_TAGS[id]).join(" + ")}`);
      if (gm.sort !== "relevance") active.push(`Sort: ${({ name: "Name A–Z", price: "Price: low to high", reviews: "User reviews", released: "Release date" })[gm.sort]}`);
      if ($("gmActiveFilters")) $("gmActiveFilters").hidden = gm.src !== "store" || !active.length;
      if ($("gmFilterSummary")) $("gmFilterSummary").textContent = active.length ? `Catalog filters · ${active.join(" · ")}` : "Catalog filters · None";
      if ($("gmClearFilters")) $("gmClearFilters").hidden = !active.length;
      if ($("gmTagSummary")) $("gmTagSummary").textContent = gm.tags.length ? `Tags · ${gm.tags.length} selected` : "Tags · Any";
      if ($("gmTagHint")) $("gmTagHint").textContent = `Match all selected tags · ${gm.tags.length} of ${STEAM_TAG_LIMIT} selected`;
      for (const [id, value] of [["gmType", gm.type], ["gmVR", gm.vr], ["gmPrice", gm.price], ["gmSort", gm.sort]]) {
        if ($(id)) $(id).value = value;
      }
      if ($("gmDiscount")) $("gmDiscount").checked = gm.discount;
      if ($("gmHideF2P")) $("gmHideF2P").checked = gm.hidef2p;
      if (doc) {
        doc.querySelectorAll("[data-steam-tag]").forEach(input => {
          input.checked = gm.tags.includes(input.dataset.steamTag);
          input.disabled = gm.tags.length >= STEAM_TAG_LIMIT && !input.checked;
        });
      }
    }

    function steamOwnership(id) {
      const installed = shared.state?.games?.find(g => String(g.appid) === String(id));
      return gm.byId.get(id) || (installed && { ...installed, installed: true });
    }

    function gameButtons(id, name, free, detail = false) {
      const g = steamOwnership(id), d = gm.dl;
      const metadata = gm.detail && String(gm.detail.id) === String(id) ? gm.detail : gm.store.find(item => String(item.id) === String(id));
      const nativeVROnly = g?.vrOnly || metadata?.vrOnly || metadata?.categories?.includes("VR Only");
      const key = String(id).match(/^(sub|bundle)_(\d+)$/);
      const storeUrl = key ? `https://store.steampowered.com/${key[1]}/${key[2]}/` : `https://store.steampowered.com/app/${id}/`;
      const open = `<button class="small" data-gm="store" data-id="${id}" data-name="${esc(name)}" title="Open the Steam store page in the headset">Store in headset</button>`;
      if (d && d.appid === id) return `<span class="tag">${d.paused ? "Paused" : "Downloading"} ${d.percent ?? 0}%</span>`;
      if (g && g.installed) return (detail ? `<span class="tag">Installed</span>` : "") +
        `<button class="play small" data-launch="${id}" data-name="${esc(name)}">▶ Play</button>` +
        (detail && !nativeVROnly ? `<button class="small" data-mod="${id}" data-name="${esc(name)}" title="Flat-to-VR mod for Unreal Engine games">VR mod</button>` : "");
      if (g) return `<button class="action small" data-gm="install" data-id="${id}" data-name="${esc(name)}">Install on Frame</button>`;
      return `<a class="steam-primary" href="${storeUrl}" target="_blank" rel="noopener" title="Opens Steam in your browser; purchases happen there">${free ? "Get on Steam" : "View on Steam"} ↗</a>${detail && !key ? open : ""}`;
    }

    function moreGames(count = 48) {
      const next = gm.results.slice(gm.shown, gm.shown + count);
      if ($("gmGrid")) {
        $("gmGrid").insertAdjacentHTML("beforeend", next.map(g => {
          const own = gm.byId.get(g.id), d = gm.dl && gm.dl.appid === g.id ? gm.dl : null;
          if (gm.src === "store") return `<article class="cat-card game-card">
            <button class="steam-art-link" data-steam-detail="${g.id}" aria-label="Details for ${esc(g.name)}">${steamArt(g, "", esc)}</button><div class="steam-result-info"><button class="steam-title" data-steam-detail="${g.id}" aria-label="Details for ${esc(g.name)}">${esc(g.name)}</button>
            <div class="steam-result-meta"><span>${steamType(g)}</span>${g.release ? `<time>${esc(g.release)}</time>` : ""}${g.review_summary ? `<span class="steam-reviews" title="${esc(g.review_summary)}">${esc(g.review_summary.split("\n")[0])}</span>` : ""}<span class="${FCLASS[g.frame] ?? FCLASS[0]}" title="${g.frame ? "Valve’s Steam Frame compatibility rating" : "Frame compatibility has not been confirmed"}">${FLABEL[g.frame] ?? FLABEL[0]}</span><span>${own ? (own.installed ? "Installed on Frame" : "In your library") : (gm.owned ? "Not in your library" : "Ownership not checked")}</span></div></div>
            <div class="steam-price price">${steamPrice(g, esc)}</div>
            ${d ? `<div class="bar"><i style="width:${d.percent ?? 0}%"></i></div>` : ""}
            <div class="row">${gameButtons(g.id, g.name, g.free === true)}</div></article>`;
          const sub = gm.src === "owned"
            ? [g.minutes ? `${(g.minutes / 60).toFixed(g.minutes < 600 ? 1 : 0)} h played` : "Never played", g.vrOnly ? "VR only" : g.vr ? "VR" : "",
              g.installed && g.size ? gb(g.size) : ""].filter(Boolean).join(" · ")
            : `<span class="price">${own ? "In your library" : price(g.price, esc)}</span>${g.metascore ? ` · Metacritic ${esc(g.metascore)}` : ""}`;
          return `<div class="cat-card game-card">
            ${steamArt(g, "", esc)}
            <div class="top"><div style="min-width:0"><div class="t">${esc(g.name)}</div><div class="s">${sub}</div></div>
              <span class="vbadge ${FCLASS[g.frame] ?? FCLASS[0]}">${FLABEL[g.frame] ?? FLABEL[0]}</span></div>
            ${d ? `<div class="bar"><i style="width:${d.percent ?? 0}%"></i></div>` : ""}
            <div class="row">${gameButtons(g.id, g.name, gm.src === "store" && !g.price)}</div>
          </div>`;
        }).join(""));
      }
      gm.shown += next.length;
      gm.shownBySource[gm.src] = gm.shown;
      if ($("gmMore")) $("gmMore").hidden = gm.shown >= gm.results.length;
    }

    function filterGames(keepScroll) {
      const y = scroller().scrollTop;
      const store = gm.src === "store";
      renderSteamFilters();
      if ($("gmGrid")) {
        $("gmGrid").classList.toggle("steam-results", store);
        $("gmGrid").setAttribute("aria-busy", String(store && !!gm.loading));
      }
      if ($("gmScope")) $("gmScope").textContent = "";
      if (gm.src === "owned") {
        if (!gm.owned) return;
        const terms = gm.q.toLowerCase().split(/\s+/).filter(Boolean);
        gm.results = gm.owned.filter(g => !g.installed && gm.filters.owned.has(String(g.frame)) && terms.every(t => g.name.toLowerCase().includes(t)));
        gm.results.sort((a, b) => (b.installed - a.installed) || (b.lastPlayed - a.lastPlayed) || a.sort.localeCompare(b.sort));
        if ($("gmCount")) $("gmCount").textContent = `${gm.results.length.toLocaleString()} of ${gm.owned.length.toLocaleString()} owned`;
      } else {
        gm.results = gm.store.filter(g => gm.filters.store.has(String(g.frame)) && (gm.catalog || gm.storeQ || gm.type === "all" || !gm.type || g.type === gm.type) &&
          (gm.catalog || gm.storeQ || !gm.vr || gm.vr === "all" || (g.categories || []).some(c => gm.vr === "required" ? c === "VR Only" : /VR Only|VR Supported/.test(c))));
        if (!gm.catalog && !gm.storeQ) {
          if (gm.sort === "name") gm.results.sort((a, b) => a.name.localeCompare(b.name));
          if (gm.sort === "price") gm.results.sort((a, b) => (a.free ? 0 : a.price?.final ?? Infinity) - (b.free ? 0 : b.price?.final ?? Infinity));
          if (gm.sort === "released") gm.results.sort((a, b) => (Date.parse(b.release) || 0) - (Date.parse(a.release) || 0));
          if (gm.sort === "reviews") {
            const positive = g => Number(g.review_summary?.match(/(\d+)%/)?.[1] ?? -1);
            gm.results.sort((a, b) => positive(b) - positive(a));
          }
        }
        const total = gm.total ?? gm.store.length, start = gm.start || 0;
        if ($("gmCount")) $("gmCount").textContent = (gm.catalog || gm.storeQ) ? `${total.toLocaleString()} results` : `${gm.store.length} starting points`;
        if ($("gmScope")) {
          $("gmScope").innerHTML = (gm.catalog || gm.storeQ)
            ? `${gm.store.length ? `${start + 1}–${start + gm.store.length}` : "0"} of ${total.toLocaleString()} Steam results${gm.storeQ ? ` for “${esc(gm.storeQ)}”` : " across the catalog"}. All store controls apply before pagination. Prices and limits use your Steam region (${esc(gm.country)}). Frame rating filters apply to this page (${gm.results.length} shown).${gm.storeQ && gm.discount ? " Steam can return loose matches when a title search is combined with On sale, including unrelated titles. Counts and ordering are supplied by Steam; remove On sale to compare." : ""}`
            : "Explore VR · A small selection of starting points, not a ranking or personalized recommendations. Search above for other titles. Availability and prices come from Steam.";
        }
      }
      if ($("gmPager")) $("gmPager").hidden = !store || !(gm.catalog || gm.storeQ);
      if ($("gmPrev")) $("gmPrev").disabled = gm.loading || !(gm.start > 0);
      if ($("gmNext")) $("gmNext").disabled = gm.loading || !gm.hasMore;
      if ($("gmPageLabel")) $("gmPageLabel").textContent = `Page ${Math.floor((gm.start || 0) / (gm.pageSize || 50)) + 1} of ${Math.max(1, Math.ceil((gm.total || 0) / (gm.pageSize || 50)))}`;
      const n = Math.max(store && gm.pageSize ? gm.pageSize : 48, keepScroll ? gm.shown : 0);
      if ($("gmGrid")) $("gmGrid").innerHTML = "";
      gm.shown = 0; moreGames(n);
      if (!gm.results.length && $("gmGrid")) {
        $("gmGrid").innerHTML = `<div class="sub">${store
          ? "Nothing matches this selection. Try more compatibility ratings on this page, the next page, or a different type or search."
          : "Nothing matches. Try turning on more ratings above."}</div>`;
      }
      if (store && gm.loading && $("gmCount")) $("gmCount").textContent = "Searching Steam…";
      if (store && gm.loading && $("gmGrid")) $("gmGrid").innerHTML = '<div class="sub" role="status">Loading Steam titles…</div>';
      if (store && gm.error && $("gmGrid")) $("gmGrid").innerHTML = `<div class="sub" role="alert">${esc(gm.error)} <button class="small" data-steam-retry>Try again</button></div>`;
      if (keepScroll) scrollToY(y);
    }

    async function searchStore(start = 0, query = $("gmQ")?.value) {
      const seq = ++gm.seq;
      const q = String(query || "").trim().slice(0, 100);
      if (arguments.length < 2) gm.storeDraft = q;
      gm.catalog = !!(q || (gm.type && gm.type !== "all") || (gm.sort && gm.sort !== "relevance") || (gm.vr && gm.vr !== "all") || (gm.price && gm.price !== "any") || gm.discount || gm.hidef2p || gm.tags.length);
      gm.store = []; gm.storeQ = q || null; gm.start = start; gm.total = null; gm.hasMore = false; gm.loading = true; gm.error = "";
      if (gm.src === "store") { renderChips(); filterGames(); }
      try {
        if (!gm.country) await loadOwned();
        if (seq !== gm.seq) return;
        if (!gm.country) throw Error("Couldn't read your Steam store region. Connect your Frame, then try again.");
        const path = gm.catalog ? `/api/steam/search?q=${encodeURIComponent(q)}&cc=${gm.country}&start=${start}&type=${gm.type}&sort=${gm.sort}&vr=${gm.vr || "all"}&price=${gm.price || "any"}&discount=${gm.discount ? "1" : "0"}&tags=${encodeURIComponent(gm.tags.join(","))}&hidef2p=${gm.hidef2p ? "1" : "0"}` : `/api/steam/browse?cc=${gm.country}`;
        const r = await api(path);
        if (seq !== gm.seq) return;
        gm.store = r.results; gm.total = r.total ?? r.results.length; gm.start = r.start ?? start; gm.pageSize = r.page_size || 50; gm.hasMore = !!r.has_more;
        if (!gm.catalog) gm.browseLoaded = true;
        gm.shownBySource.store = 0;
      } catch (e) {
        if (seq !== gm.seq) return;
        gm.error = e.message;
      } finally {
        if (seq === gm.seq) {
          gm.loading = false;
          if (gm.src === "store") { renderChips(); filterGames(); }
        }
      }
    }

    function setGameSource(src) {
      if ($("gmQ")) {
        if (gm.src === "owned") gm.q = $("gmQ").value;
        else gm.storeDraft = $("gmQ").value;
      }
      gm.shownBySource[gm.src] = gm.shown;
      gm.src = src;
      gm.shown = gm.shownBySource[src] || 0;
      if (doc?.querySelectorAll) doc.querySelectorAll("[data-src]").forEach(b => b.classList.toggle("on", b.dataset.src === src));
      if ($("gmQ")) {
        $("gmQ").placeholder = src === "owned" ? "Filter your games…" : "Search the Steam store…";
        $("gmQ").setAttribute("aria-label", src === "owned" ? "Filter owned games" : "Search the Steam store");
        $("gmQ").value = src === "owned" ? gm.q : gm.storeDraft;
      }
      if ($("gmSearchButton")) $("gmSearchButton").hidden = src !== "store";
      if ($("gmStoreControls")) $("gmStoreControls").hidden = src !== "store";
      if ($("gmRatingFilters")) $("gmRatingFilters").open = src !== "store";
      if ($("libraryStoreSearch")) $("libraryStoreSearch").hidden = src === "store";
      renderChips(); filterGames(true);
      if (src === "store" && !gm.browseLoaded && !gm.storeQ && !gm.loading) searchStore();
    }

    function stopSteamMedia() {
      ++steamMediaSeq;
      if (steamHls) { steamHls.destroy(); steamHls = null; }
      const video = $("steamTrailer");
      if (video?.pause) { video.pause(); video.removeAttribute("src"); video.load(); }
    }

    function loadSteamHls() {
      if (deps.loadSteamHls) return deps.loadSteamHls();
      if (win.Hls) return Promise.resolve(win.Hls);
      if (!steamHlsLoad) {
        steamHlsLoad = new Promise((resolve, reject) => {
          const script = doc.createElement("script"); script.src = "/steam-hls.js";
          script.onload = () => win.Hls ? resolve(win.Hls) : reject(Error("Trailer player unavailable"));
          script.onerror = () => { script.remove(); steamHlsLoad = null; reject(Error("Trailer player could not load")); };
          doc.head.append(script);
        });
      }
      return steamHlsLoad;
    }

    async function selectSteamMedia(index, focus = false) {
      const items = steamMedia(gm.detail || {});
      stopSteamMedia();
      if (!items.length) return;
      const seq = steamMediaSeq;
      gm.mediaIndex = (Number(index) + items.length) % items.length;
      const item = items[gm.mediaIndex];
      if ($("steamMediaLabel")) $("steamMediaLabel").textContent = `${gm.mediaIndex + 1} / ${items.length} · ${item.name}`;
      if (doc?.querySelectorAll) doc.querySelectorAll("[data-steam-media]").forEach(b => b.setAttribute("aria-pressed", String(Number(b.dataset.steamMedia) === gm.mediaIndex)));
      if ($("steamMediaError")) $("steamMediaError").textContent = "";
      if (item.kind === "image") {
        if ($("steamMediaStage")) $("steamMediaStage").innerHTML = `<img src="${esc(item.url)}" alt="${esc((gm.detail?.name || "") + " " + item.name)}">`;
      } else {
        const sources = item.sources.filter(s => /^https:\/\//.test(s.url));
        if ($("steamMediaStage")) $("steamMediaStage").innerHTML = `<video id="steamTrailer" controls playsinline preload="none" ${/^https:\/\//.test(item.thumbnail || "") ? `poster="${esc(item.thumbnail)}"` : ""} aria-label="${esc(item.name)}"></video>`;
        const video = $("steamTrailer");
        const unavailable = () => { if (seq === steamMediaSeq && $("steamMediaError")) $("steamMediaError").textContent = "Trailer playback unavailable here. Open the Steam page to watch it."; };
        video?.addEventListener?.("error", unavailable);
        try {
          const direct = sources.find(s => s.type !== "application/vnd.apple.mpegurl" && video?.canPlayType(s.type));
          const hls = sources.find(s => s.type === "application/vnd.apple.mpegurl");
          if (direct) video.src = direct.url;
          else if (hls && video?.canPlayType(hls.type)) video.src = hls.url;
          else if (hls) {
            const Hls = await loadSteamHls();
            if (seq !== steamMediaSeq) return;
            if (!Hls.isSupported()) return unavailable();
            const player = steamHls = new Hls({ maxBufferLength: 10, maxMaxBufferLength: 20, enableWorker: false });
            player.on(Hls.Events.ERROR, (_, data) => { if (data.fatal) unavailable(); });
            player.loadSource(hls.url); player.attachMedia(video);
          } else unavailable();
        } catch { unavailable(); }
      }
      if (focus && doc) {
        const selected = doc.querySelector(`[data-steam-media="${gm.mediaIndex}"]`);
        selected?.focus(); selected?.scrollIntoView({ block: "nearest", inline: "nearest" });
      }
    }

    function steamMediaViewer(g) {
      const items = steamMedia(g);
      if (!items.length) return `${steamArt(g, "steam-detail-art", esc)}<p class="sub">Media unavailable from Steam.</p>`;
      return `<div class="steam-media-stage" id="steamMediaStage"></div>
        <div class="steam-media-controls"><button type="button" data-steam-media-step="-1" aria-label="Previous media">←</button><span id="steamMediaLabel" aria-live="polite"></span><button type="button" data-steam-media-step="1" aria-label="Next media">→</button></div>
        <div class="steam-detail-gallery" aria-label="Select trailer or screenshot">${items.map((m, i) => `<button type="button" data-steam-media="${i}" aria-label="Show ${m.kind === "movie" ? "trailer: " : ""}${esc(m.name)}" aria-pressed="false">${/^https:\/\//.test(m.thumbnail || "") ? `<img loading="lazy" src="${esc(m.thumbnail)}" alt="">` : ""}${m.kind === "movie" ? '<span class="steam-trailer-badge" aria-hidden="true">▶</span>' : ""}</button>`).join("")}</div><p class="sub" id="steamMediaError" role="status"></p><a href="https://store.steampowered.com/app/${g.id}/" target="_blank" rel="noopener">Media on Steam ↗</a>`;
    }

    function renderSteamDetail(g, note = "") {
      stopSteamMedia();
      const own = steamOwnership(g.id), base = g.base_game;
      const vr = (g.categories || []).filter(c => /VR|Controller/.test(c)).join(" · ");
      const vrRequirement = (g.requirements?.minimum || "").split("\n").find(line => /^VR Support:/i.test(line));
      const reviewText = (g.review_summaries || []).length
        ? g.review_summaries.map(r => `${r.label} ${r.rating} · ${r.description}`).join("\n")
        : g.review_summary || "Steam user reviews unavailable.";
      if ($("steamDetailBody")) {
        $("steamDetailBody").innerHTML = `<h1 id="steamDetailTitle">${esc(g.name)}</h1>
          <div class="steam-detail-top"><div>${steamMediaViewer(g)}</div>
          <div><div class="steam-result-meta"><span>${steamType(g)}</span><span class="${FCLASS[g.frame] ?? FCLASS[0]}" title="${g.frame ? "Valve’s Steam Frame compatibility rating" : "Frame compatibility has not been confirmed"}">${FLABEL[g.frame] ?? FLABEL[0]}</span><span>${own ? (own.installed ? "Installed on Frame" : "In your library") : (gm.owned ? "Not in your library" : "Ownership not checked")}</span></div>
          <p class="price">${steamPrice(g, esc)}</p>${vr || vrRequirement ? `<p>${esc([vr, vrRequirement].filter(Boolean).join(" · "))}</p>` : ""}<p class="steam-reviews">${esc(reviewText)}</p>
          <p>${esc(storeText(g.description || "No description available from Steam. Open its Steam page for more information."))}</p>
          ${base ? `<p>DLC requires the base game${base.name ? `: ${esc(base.name)}` : ""}. Check Steam for requirements.</p>` : g.type === "dlc" ? "<p>This is additional content. Check Steam for the required base game.</p>" : ""}
          <p class="sub">${g.frame === 0 || g.frame == null ? "Frame compatibility has not been confirmed. Unknown does not mean supported." : "Compatibility is Valve’s Steam Frame rating."}</p>
          <div class="row" id="steamDetailActions">${gameButtons(g.id, g.name, g.free === true, true)}</div><p role="status">${esc(note)}</p></div></div>
          ${g.tags?.length ? `<p class="sub">Popular user tags from Steam</p><div class="steam-tags">${g.tags.map(t => `<span class="store-badge">${esc(t)}</span>`).join("")}</div>` : '<p class="sub">User tags unavailable from Steam.</p>'}
          <details class="steam-about"><summary>About this game</summary><p>${esc(g.about || "Full description unavailable from Steam. Open its Steam page for more information.")}</p></details>
          <dl><dt>DLC</dt><dd>${Number.isInteger(g.dlc_count) ? `${g.dlc_count} downloadable content items listed by Steam` : "Count unavailable from Steam"}</dd><dt>VR / features</dt><dd>${esc(g.categories?.join(" · ") || "Unavailable from Steam")}</dd><dt>Developer</dt><dd>${esc(g.developers?.join(", ") || "Unavailable")}</dd><dt>Publisher</dt><dd>${esc(g.publishers?.join(", ") || "Unavailable")}</dd><dt>Release date</dt><dd>${esc(g.release || "Unavailable")}</dd><dt>Genres</dt><dd>${esc(g.genres?.join(", ") || "Unavailable")}</dd>${g.metascore ? `<dt>Metacritic</dt><dd>${esc(g.metascore)}</dd>` : ""}</dl>
          <details><summary>PC / VR system requirements from Steam</summary><div class="steam-requirements">${esc(g.requirements?.minimum || "Minimum requirements unavailable from Steam.")}</div>${g.requirements?.recommended ? `<div class="steam-requirements">${esc(g.requirements.recommended)}</div>` : ""}<p class="sub">PC requirements describe the Steam release; use the separate Frame rating for headset compatibility.</p></details>
          <p class="sub">Purchases happen on Steam in your browser or headset. Install downloads an owned title to the Frame with Steam’s default options; answer license prompts in the headset. After a purchase, use Refresh library.</p>`;
      }
      selectSteamMedia(gm.mediaIndex || 0);
    }

    async function openSteamDetail(id) {
      const installed = shared.state?.games?.find(g => String(g.appid) === String(id));
      const g = gm.store.find(item => String(item.id) === String(id)) || gm.byId.get(+id) || (installed && { ...installed, id: Number(id), type: "unknown" });
      if (!g) return;
      const seq = ++gm.detailSeq;
      gm.detail = g; gm.mediaIndex = 0;
      renderSteamDetail(g, typeof g.id === "number" ? "Loading current Steam details…" : "Open Steam for full package details.");
      if ($("steamDetail") && !$("steamDetail").open) $("steamDetail").showModal();
      if (typeof g.id !== "number") return;
      try {
        if (!gm.country) await loadOwned();
        if (seq !== gm.detailSeq || !$("steamDetail")?.open) return;
        if (!gm.country) throw Error("Couldn't read your Steam store region");
        const r = await api(`/api/steam/details?appid=${id}&cc=${gm.country}`);
        if (seq !== gm.detailSeq || !$("steamDetail")?.open) return;
        gm.detail = { ...g, ...r.game };
        renderSteamDetail(gm.detail);
      } catch (e) {
        if (seq === gm.detailSeq && $("steamDetail")?.open) renderSteamDetail(g, `Couldn't refresh details: ${e.message}. You can still open Steam.`);
      }
    }

    // ---- Discover apps (Android / SideQuest / GitHub / F-Droid store) ----
    const sourceState = { vr: null, installable: false, source: "", category: "", phone: false, apps: [], sources: [], request: 0, detail: null, detailRequest: 0, jobs: new Map(), retry: null };
    let storeSearchTimer = null;

    async function loadSources() {
      try {
        const { sources } = await api("/api/sources"); sourceState.sources = sources;
        if ($("sourceFilter")) {
          $("sourceFilter").innerHTML = `<option value="">All sources</option>` + sources.filter(s => s.enabled && !s.page_only).map(s => `<option value="${esc(s.id)}">${esc(storeName(s.name))}</option>`).join("");
          $("sourceFilter").value = sourceState.source;
        }
        if ($("sourcesList")) {
          $("sourcesList").innerHTML = sources.map(s => `<div class="source-setting">${sourceMark(s.name, esc)}<div class="grow"><strong>${esc(storeName(s.name))}</strong><p>${esc(sourceDescription(s))}</p><small>${esc(({ official: "Official store", community: "Community", user: "Added by you" })[s.trust] || "Community")}${s.login ? " · Uses a login" : ""}</small>${sourceToken(s, esc)}${s.builtin === false ? `<button class="small" data-remove="${esc(s.id)}" aria-label="Remove ${esc(s.name)}">Remove</button>` : ""}</div>${s.page_only ? `<a class="source-web" href="${esc(sourcePage(s.url))}" target="_blank" rel="noopener" title="Its apps can't be searched from here">Website ↗</a>` : `<input class="source-toggle" role="switch" type="checkbox" aria-label="Enable ${esc(storeName(s.name))}" data-enable="${esc(s.id)}" ${s.enabled ? "checked" : ""}>`}</div>`).join("") || `<p class="store-notice">Your sources will appear here when they are available.</p>`;
        }
      } catch (e) { if ($("sourceError")) $("sourceError").textContent = e.message; }
    }

    function storeCard(app) {
      const i = sourceState.apps.indexOf(app), o = app.offers[0], c = app.category || o.category;
      return `<button class="store-card" data-app="${i}" aria-label="${esc(app.name)}: ${esc(o.verdict?.label || "not yet checked on the Frame")}">${storeArt(o, "", false, null, null, o.vr ? '<span class="store-vr">VR</span>' : "", esc)}<span class="store-card-content"><span class="store-card-title">${storeIcon(o, esc)}<strong>${esc(app.name)}</strong></span><span class="store-summary">${esc(storeText(app.summary) || "From " + storeName(o.source_name))}</span><span class="store-card-foot"><span class="store-cat">${esc(o.phone_only ? "Phone app" : c ? storeCat(c)[1] : storeKind(o))}</span>${storeRuns(o, esc)}</span></span></button>`;
    }

    function storeRow(title, subtitle, apps, category) {
      return apps.length ? `<section class="store-row"><div class="store-row-head"><h2>${esc(title)}</h2><p>${esc(subtitle)}</p>${category !== undefined ? `<button class="see-all" data-cat="${esc(category)}">See all ›</button>` : ""}</div><div class="store-shelf">${apps.slice(0, 12).map(storeCard).join("")}</div></section>` : "";
    }

    function renderCats() {
      if ($("storeCats")) {
        if (!$("storeCats").children.length) {
          $("storeCats").innerHTML = STORE_CATS.map(([id, label]) => `<button data-cat="${id}" aria-pressed="false">${catIcon(id)}<span>${esc(label)}</span></button>`).join("");
        }
        $("storeCats").querySelectorAll("[data-cat]").forEach(b => b.setAttribute("aria-pressed", String(b.dataset.cat === sourceState.category)));
      }
      const [, label, eyebrow, blurb] = storeCat(sourceState.category);
      if ($("storeHeading")) {
        $("storeHeading").hidden = !sourceState.category;
        $("storeHeading").innerHTML = `<div class="store-eyebrow">${esc(sourceState.category ? eyebrow : "Android apps for your Frame")}</div><h1>${esc(sourceState.category ? label : "Apps & VR")}</h1><p>${esc(blurb)}</p>${sourceState.category === "emulators" ? '<p><a href="https://github.com/saphid/frame-control/blob/main/docs/emulators.md" target="_blank" rel="noopener noreferrer">Set up an emulator and your own games →</a></p>' : ""}`;
      }
    }

    function renderStore() {
      const apps = sourceState.apps, q = ($("sourceQ")?.value || "").trim();
      const browsing = !q && !sourceState.category && !sourceState.installable && !sourceState.source;
      renderCats();
      if ($("searchCount")) $("searchCount").textContent = browsing ? "" : `${apps.length} ${apps.length === 1 ? "app" : "apps"}${q ? ` for “${q}”` : ""}${sourceState.category ? ` in ${storeCat(sourceState.category)[1]}` : ""}`;
      if (!$("searchGrid")) return;
      if (!apps.length) { $("searchGrid").innerHTML = storeEmpty(null, esc); return; }
      if (!browsing) { $("searchGrid").innerHTML = `<div class="store-grid">${apps.map(storeCard).join("")}</div>`; return; }
      const ok = apps.filter(a => storePickEligible(a.offers[0])), shown = new Set();
      const day = Math.floor(Date.now() / 864e5), heroes = ok.filter(a => a.offers[0].vr && a.offers[0].artwork?.banner);
      const featured = heroes[day % (heroes.length || 1)] || ok.find(a => a.offers[0].artwork?.banner) || ok[0];
      if (!featured) { $("searchGrid").innerHTML = storeEmpty(null, esc); return; }
      const o = featured.offers[0];
      shown.add(featured);
      const take = list => { const out = list.filter(a => !shown.has(a)).slice(0, 12); out.forEach(a => shown.add(a)); return out; };
      const rows = STORE_CATS.slice(1).map(([id, label, eyebrow]) => storeRow(label, eyebrow, take(ok.filter(a => a.category === id)), id)).join("");
      const recent = take([...ok].filter(a => a.offers[0].updated && a.offers[0].artwork?.icon).sort((a, b) => String(b.offers[0].updated).localeCompare(String(a.offers[0].updated))));
      const canInstall = o.downloadable && o.verdict?.tone !== "blocked";
      $("searchGrid").innerHTML = `<div class="store-hero" data-app="${apps.indexOf(featured)}">${storeArt(o, "", true, null, null, "", esc)}<div class="hero-copy"><span class="hero-meta">${o.vr ? '<span class="store-vr">VR</span>' : ""}<span class="store-eyebrow">Featured</span></span><strong>${esc(featured.name)}</strong><span class="hero-sum">${esc(storeText(featured.summary))}</span><span class="hero-runs">${storeRuns(o, esc)}</span><span class="hero-actions">${canInstall ? `<button class="action" data-hero-install="${apps.indexOf(featured)}">Install on the Frame</button>` : ""}<button class="hero-details" data-app="${apps.indexOf(featured)}">Details</button></span></div></div>` + rows + storeRow("Recently updated", "Fresh from their creators", recent);
    }

    function storeChips() {
      renderCats();
      if ($("storeFits")) $("storeFits").checked = sourceState.installable;
      if ($("storePhone")) $("storePhone").checked = sourceState.phone;
    }

    function storeCategory(id) {
      sourceState.category = id || "";
      if ($("sourceQ")) $("sourceQ").value = "";
      storeChips();
      searchSources();
      $("android")?.scrollIntoView?.({ block: "start", behavior: "smooth" });
    }

    async function searchSources(quiet) {
      const request = ++sourceState.request;
      if ($("searchGrid")) {
        $("searchGrid").setAttribute("aria-busy", "true");
        if (!quiet) $("searchGrid").innerHTML = `<div class="store-grid" role="status" aria-label="Finding apps">${Array.from({ length: 8 }, () => '<div class="store-skeleton" aria-hidden="true"></div>').join("")}</div>`;
      }
      const params = new URLSearchParams({ q: $("sourceQ")?.value || "", source: sourceState.source, installable: String(sourceState.installable), category: sourceState.category, phone: String(sourceState.phone) });
      if (sourceState.vr !== null) params.set("vr", String(sourceState.vr));
      try {
        const result = await api("/api/search?" + params);
        if (request !== sourceState.request) return;
        sourceState.apps = result.apps;
        const unavailable = result.sources.filter(s => s.status === "error" || s.status === "timed out").map(s => storeName(s.name));
        const loading = result.sources.filter(s => s.status === "loading").map(s => storeName(s.name));
        const notes = [];
        if (loading.length) notes.push(`Still fetching ${loading.join(" and ")}; more results will appear in a moment.`);
        if (unavailable.length) notes.push(`${unavailable.join(" and ")} ${unavailable.length === 1 ? "isn't" : "aren't"} responding right now. You can still explore the other sources.`);
        result.sources.filter(s => s.status === "limited").forEach(s => notes.push(`${s.error}.`));
        const stale = result.sources.filter(s => s.stale).map(s => storeName(s.name));
        if (stale.length) notes.push(`Showing saved listings from ${stale.join(" and ")} while ${stale.length === 1 ? "it refreshes" : "they refresh"}.`);
        if ($("sourceStatus")) { $("sourceStatus").textContent = notes.join(" "); $("sourceStatus").hidden = !notes.length; }
        clearTimer(sourceState.retry);
        if (loading.length) sourceState.retry = setTimer(() => { if (request === sourceState.request) searchSources(true); }, 6000);
        renderStore(); await loadSources();
      } catch (e) {
        if (request === sourceState.request) {
          if ($("searchGrid")) $("searchGrid").innerHTML = '<div class="lib-empty"><h2>App shelves unavailable</h2><p>Your installed apps are still in Apps.</p><button data-retry-sources>Retry shelves</button></div>';
          if ($("sourceStatus")) { $("sourceStatus").hidden = false; $("sourceStatus").textContent = e.message; }
        }
      } finally { if (request === sourceState.request) $("searchGrid")?.setAttribute("aria-busy", "false"); }
    }

    function currentOffer() {
      return sourceState.detail?.app.offers[sourceState.detail.choice];
    }

    function renderAppDetailBody() {
      const restoreOfferFocus = doc?.activeElement?.name === "storeOffer";
      const d = sourceState.detail; if (!d) return;
      const o = currentOffer(), images = o.artwork?.screenshots || [], pageUrl = sourcePage(o.page);
      if ($("detailBody")) {
        $("detailBody").innerHTML = storeArt(o, "detail-banner", true, null, null, "", esc) + `<div class="detail-content"><div class="detail-heading">${storeIcon(o, esc)}<div><h1 id="detailTitle">${esc(o.name)}</h1><p>${esc(o.developer || o.author || "From " + storeName(o.source_name))}</p></div></div><div class="store-badges">${detailBadges(o, esc)}</div><div class="detail-layout"><div><div class="detail-gallery" id="detailGallery" aria-label="App screenshots" tabindex="0">${images.map((p, i) => storeArt(o, "", false, p, `${o.name} screenshot ${i + 1}`, "", esc)).join("")}</div>${images.length ? `<div class="gallery-controls"><span>${images.length} screenshots · scroll to explore</span><div><button data-gallery="-1" aria-label="Previous screenshot">←</button> <button data-gallery="1" aria-label="Next screenshot">→</button></div></div>` : ""}<h2>About this app</h2><div class="detail-description">${esc(storeText(o.description || o.summary || "Discover this app on its developer's page."))}</div>${pageUrl ? `<p><a href="${esc(pageUrl)}" target="_blank" rel="noopener noreferrer">The developer's page ↗</a></p>` : ""}<details class="detail-technical"><summary>Technical details</summary><dl><dt>Package</dt><dd>${esc(o.package || "Unknown")}</dd><dt>Version</dt><dd>${esc(o.version || "Unknown")} (${esc(o.version_code ?? "unknown")})</dd><dt>Android API</dt><dd>${esc(o.min_sdk ?? "Unknown")}</dd><dt>Architecture</dt><dd>${esc(o.abis?.join(", ") || "Unknown / no native code")}</dd><dt>Updated</dt><dd>${esc(o.updated || "Unknown")}</dd><dt>Compatibility</dt><dd>${(o.fit?.reasons || []).map(esc).join(" · ") || "No known installation blockers"}</dd></dl></details></div><aside class="detail-buy"><div class="detail-price">Free</div><p class="detail-small">No purchase needed.</p><p class="detail-verdict ${esc(o.verdict?.tone || "unknown")}">${esc(o.verdict?.label || "Not yet checked on the Frame")}</p>${storeReportDetails(o, esc)}<button id="detailInstall" class="action store-primary">Install</button><progress id="detailProgress" max="100" hidden aria-label="Installation progress"></progress><p id="detailInstallNote" class="detail-small" role="status" aria-live="polite"></p><h2>Get it from</h2><div id="detailOffers">${d.app.offers.map((v, j) => `<label class="offer-choice"><input type="radio" name="storeOffer" value="${j}" ${j === d.choice ? "checked" : ""}><span>${sourceMark(v.source_name, esc)}</span><span><strong>${esc(storeName(v.source_name))}${j === 0 ? " · Recommended" : ""}</strong><small>${v.verified === true ? "✓ Verified download" : "Verification not provided"}</small><small>${esc(v.version ? "v" + v.version : "Latest release")}${v.size != null ? " · " + (v.size / 1048576).toFixed(0) + " MB" : ""}</small></span></label>`).join("")}</div></aside></div></div>`;
      }
      updateInstall();
      if (restoreOfferFocus && doc) doc.querySelector("#detailOffers input:checked")?.focus();
    }

    function renderAppDetail() {
      try { renderAppDetailBody(); return true; }
      catch (e) {
        consoleObj.error("App details failed to render", e);
        const name = sourceState.detail?.app?.name;
        if ($("detailBody")) {
          $("detailBody").innerHTML = `<div class="store-empty detail-error" role="alert"><h2 id="detailTitle">${name ? `We couldn't show ${esc(name)}` : "We couldn't show this app"}</h2><p>Something went wrong opening its page. Close this and try again, or pick another app.</p><button class="action" data-close="appDetail">Close</button></div>`;
        }
        return false;
      }
    }

    function updateInstall() {
      const o = currentOffer();
      if (!o || !$("detailInstall")) return;
      const job = sourceState.jobs.get(`${o.source}:${o.id}`), blocked = o.verdict?.tone === "blocked", pageUrl = sourcePage(o.page), b = $("detailInstall");
      if (!job && o.package && androidApps.some(app => app.package === o.package)) {
        b.disabled = false; b.textContent = "View installed app";
        if ($("detailProgress")) $("detailProgress").hidden = true;
        if ($("detailInstallNote")) $("detailInstallNote").textContent = "Already on this Frame. Open its details to launch it or manage its settings.";
        $("detailOffers")?.querySelectorAll("input").forEach(input => input.disabled = false);
        return;
      }
      b.disabled = !!(job && !job.done) || !!job?.addingData || (blocked && !job?.result) || (!o.downloadable && !pageUrl);
      b.textContent = job?.result?.game_data ? (job.addingData ? "Adding game data…" : "Add game data") : job?.result ? "Open in Steam" : job && !job.done ? (job.stage || "Downloading") + (job.percent != null ? ` ${Math.round(job.percent)}%` : "…") : blocked ? "Not compatible" : o.downloadable ? (job?.error ? "Try again" : "Install on the Frame") : "Get from the creator ↗";
      if ($("detailProgress")) {
        $("detailProgress").hidden = !job || job.done;
        if (job?.percent != null) $("detailProgress").value = job.percent; else $("detailProgress").removeAttribute("value");
      }
      if ($("detailInstallNote")) {
        $("detailInstallNote").textContent = job?.result?.game_data ? (job.dataError || "Installed. It also needs its game data: open it once on the Frame, then choose Add game data.") : job?.result ? "Steam shortcut added. Test on Frame in Installed apps verifies first launch." : job?.error || (job && !job.done ? "Installing. You can close this and keep browsing." : o.verdict?.tone === "works" ? "Adds to your Steam library." : "Compatibility can vary. Adds to your Steam library.");
      }
      $("detailOffers")?.querySelectorAll("input").forEach(input => input.disabled = !!job && !job.done);
    }

    async function openStoreApp(index, install = false) {
      const app = sourceState.apps[index]; if (!app) return;
      sourceState.detail = { app: { ...app, offers: app.offers.map(o => ({ ...o })) }, choice: 0 };
      const shown = renderAppDetail();
      if ($("appDetail")) {
        if (!$("appDetail").open) $("appDetail").showModal();
        $("appDetail").scrollTop = 0;
      }
      if (shown) {
        const o = currentOffer(), job = sourceState.jobs.get(`${o.source}:${o.id}`);
        if (install && (!job || job.done && !job.result)) installStoreApp();
        await loadOfferDetails();
      }
    }

    async function loadOfferDetails() {
      const d = sourceState.detail, o = currentOffer(), request = ++sourceState.detailRequest;
      try {
        const detail = await api("/api/sources/details?" + new URLSearchParams({ source: o.source, id: o.id }));
        if (request !== sourceState.detailRequest || d !== sourceState.detail) return;
        const artwork = { icon: detail.artwork?.icon || o.artwork?.icon, banner: detail.artwork?.banner || o.artwork?.banner, screenshots: detail.artwork?.screenshots?.length ? detail.artwork.screenshots : o.artwork?.screenshots || [] };
        d.app.offers[d.choice] = { ...o, ...detail, artwork }; renderAppDetail();
      } catch {
        const note = $("detailInstallNote");
        if (d === sourceState.detail && note) note.textContent = "Some app details couldn't be refreshed. You can still view this listing.";
      }
    }

    async function installStoreApp() {
      const gen = shared.devGen, o = currentOffer(); if (!o) return;
      const key = `${o.source}:${o.id}`, existing = sourceState.jobs.get(key);
      if (!existing && o.package && androidApps.some(app => app.package === o.package)) {
        $("appDetail")?.close(); openInstalledApp(o.package); return;
      }
      if (existing?.result?.game_data) {
        let error = ""; existing.addingData = true; existing.dataError = ""; updateInstall();
        const added = await runJob(`Add game data for ${o.name}`, `${key}:data`, () => api("/api/sources", { action: "game-data", package: existing.result.package }), j => { if (gen === shared.devGen) error = j.error || ""; });
        if (gen !== shared.devGen) return;
        Object.assign(existing, { addingData: false, dataError: added ? "" : error || "We couldn't add the game data. Try again." });
        if (added) existing.result = { ...existing.result, game_data: false };
        updateInstall(); return;
      }
      if (existing?.result) { await act(`Open ${o.name}`, () => api("/api/android", { action: "launch", package: existing.result.package }), $("detailInstall")); return; }
      if (!o.downloadable) { const url = sourcePage(o.page); if (url) win.open(url, "_blank", "noopener,noreferrer"); return; }
      if (existing && !existing.done) return;
      const jobState = { stage: "Downloading", percent: null, done: false }; sourceState.jobs.set(key, jobState); updateInstall();
      const result = await runJob(`Install ${o.name}`, key, () => api("/api/sources/install", { source: o.source, id: o.id, version_code: o.version_code ?? null }), j => {
        if (gen !== shared.devGen) return;
        Object.assign(jobState, { stage: j.stage || "Downloading", percent: j.percent ?? null, error: j.error });
        updateInstall();
      });
      if (gen !== shared.devGen) return;
      if (result === null) { sourceState.jobs.delete(key); updateInstall(); return; }
      Object.assign(jobState, { done: true, result, error: result ? null : jobState.error || "We couldn't finish the installation. Try again." });
      updateInstall();
      if (result) loadAndroid();
    }

    async function changeSource(body) {
      if ($("sourceError")) $("sourceError").textContent = "Saving your sources…";
      try { const result = await api("/api/sources", body); if ($("sourceError")) $("sourceError").textContent = result.message; await loadSources(); await searchSources(); }
      catch (e) { if ($("sourceError")) $("sourceError").textContent = e.message; await loadSources(); }
    }

    async function addSource(body) {
      if ($("sourceError")) $("sourceError").textContent = "Checking the repository. Large ones can take a minute…";
      let error = "";
      const result = await runJob("Add repository", `repo:${body.url}`, () => api("/api/sources", body).catch(e => { error = e.message; throw e; }), j => { error = j.error || ""; });
      if ($("sourceError")) $("sourceError").textContent = result ? result.message : error || "We couldn't add that repository.";
      if (result) { $("addSource")?.reset(); sourceState.source = ""; await loadSources(); await searchSources(); }
    }

    function showAndroidTab(tab) {
      const target = tab === "browse" ? "#appStore" : "#androidLibrary";
      if (loc && loc.hash === target) showPage(); else if (loc) loc.hash = target;
    }

    // ---- Installed Android apps & imported references library ----
    let androidApps = [], runtimes = [];
    const launchChecks = new Map();

    function runtimeLabel(tool) {
      if (!tool) return "Runtime not checked";
      if (tool.state === "ready") return `${tool.name} · API ${tool.api}${tool.build ? " · " + tool.build : ""}`;
      return `${tool.name} · ${tool.state === "missing" ? "Download missing" : "Unavailable"} (Steam app ${tool.appid})`;
    }

    function checkKey(a) {
      return [a.package, a.installed, a.version_code, a.shortcut].join("/");
    }

    async function testLaunch(a) {
      const gen = shared.devGen, key = checkKey(a);
      launchChecks.set(key, { install: "Checking Android…", launch: "Waiting for Steam…" });
      if (installedPackage === a.package && $("installedDetail")?.open) openInstalledApp(a.package);
      await act(`Test ${a.label || a.package}`, async () => {
        try {
          const reply = await api("/api/android", { action: "probe", package: a.package });
          if (gen === shared.devGen) launchChecks.set(key, reply.probe);
          return reply;
        } catch (e) {
          if (gen === shared.devGen) launchChecks.set(key, { detail: e.message });
          throw e;
        }
      });
      if (gen === shared.devGen) loadReports();
    }
    let importedApps = [];
    let importedMeta = { target: null, steam_account: null, steam_account_state: null, steam_running: null };
    let androidSeq = 0, importedSeq = 0, installedPackage = null, installedImportedId = null;
    let androidLoaded = false;
    let androidInFlight = null, importedInFlight = null;
    let latestTitleIds = new Set();
    const androidPending = new Set();
    const importedPending = new Set();
    const libState = { filter: "all", q: "" };
    const existingScan = { seq: 0, token: null, report: null, selected: new Set(), busy: false, importing: false, error: "" };

    const SKIPPED_STATUS_LABEL = {
      already_managed: "Already in Frame Control",
      already_imported: "Already imported",
      other_account: "Other Steam account",
      stale: "Target missing",
      ambiguous: "Ambiguous",
      unsupported: "Unsupported",
    };

    function libCard(a) {
      const pkg = esc(a.package), name = a.label || a.package;
      const o = { name, artwork: a.store_art || {} };
      const pending = androidPending.has(a.package);
      return `<article class="lib-card${a.running ? " running" : ""}" data-pkg="${pkg}">
        ${storeIcon(o, esc)}<button class="lib-name" data-app-details="${pkg}"><strong>${esc(name)}</strong><small>${a.running ? "Lepton running" : "Added to Steam"}${a.vr && !a.flatscreen ? " · VR" : " · Flat-screen"}</small></button>
        <button class="${a.running ? "stop" : "play"}" data-and="${a.running ? "stop" : "launch"}" data-pkg="${pkg}" data-name="${esc(name)}" ${pending ? 'disabled aria-busy="true"' : ""}>${pending ? "Wait…" : a.running ? "Stop" : "Open"}</button>
        <button class="lib-overflow" data-app-details="${pkg}" aria-label="More for ${esc(name)}">⋯</button></article>`;
    }

    function importedAccountLabel(item) {
      if (!item?.steam_account) return "";
      if (item.status === "wrong_account") return `Account #${item.steam_account}`;
      const shared = importedApps.some(other =>
        other && other.id !== item.id && other.steam_account && other.steam_account !== item.steam_account
        && (
          (item.flatpak_id && other.flatpak_id === item.flatpak_id)
          || (item.devkit_id && other.devkit_id === item.devkit_id)
          || (item.name && other.name === item.name)
        )
      );
      return shared ? `Account #${item.steam_account}` : "";
    }

    function importedLibCard(item) {
      const id = esc(item.id), name = item.name || item.package || item.id;
      const o = { name, artwork: {} };
      const pending = importedPending.has(item.id);
      const stale = ["missing", "stale", "wrong_account", "account_unconfirmed", "ambiguous", "unsupported"].includes(item.status);
      const canOpen = Boolean(item.launch_supported && item.status === "ready");
      const acctBit = importedAccountLabel(item);
      const subBits = ["Imported", item.source_label || "External app"];
      if (acctBit) subBits.push(acctBit);
      subBits.push(item.status_label || (canOpen ? "Ready to open" : "Reference only"));
      if (item.vr === true) subBits.push("VR");
      const primary = canOpen
        ? `<button class="play" data-imp="launch" data-imp-id="${id}" data-name="${esc(name)}" ${pending ? 'disabled aria-busy="true"' : ""}>${pending ? "Wait…" : "Open"}</button>`
        : `<button class="small imp-details" data-imp-details="${id}">Details</button>`;
      return `<article class="lib-card imported${item.running ? " running" : ""}${stale ? " stale" : ""}" data-imp-card="${id}">
        ${storeIcon(o, esc)}<button class="lib-name" data-imp-details="${id}"><strong>${esc(name)}</strong><small>${esc(subBits.join(" · "))}</small></button>
        ${primary}
        <button class="lib-overflow" data-imp-details="${id}" aria-label="More for ${esc(name)}">⋯</button></article>`;
    }

    function openInstalledApp(pkg) {
      const a = androidApps.find(app => app.package === pkg);
      if (!a) return;
      const runtime = runtimes.find(t => t.api === (a.lepton_api ?? 30));
      const check = launchChecks.get(checkKey(a));
      installedPackage = pkg;
      installedImportedId = null;
      const name = a.label || a.package, data = `data-pkg="${esc(pkg)}" data-name="${esc(name)}"`, pending = androidPending.has(pkg);
      if ($("installedDetailBody")) {
        $("installedDetailBody").innerHTML = `<span class="eyebrow">Installed on this Frame</span><h2 id="installedTitle">${esc(name)}</h2><p>${a.running ? "Lepton running" : "Added to Steam"}${a.vr && !a.flatscreen ? " · VR" : " · Flat-screen"}</p>
          <div class="row"><button class="${a.running ? "stop" : "play"}" data-and="${a.running ? "stop" : "launch"}" ${data} ${pending ? 'disabled aria-busy="true"' : ""}>${pending ? "Wait…" : a.running ? "Stop" : "Open"}</button><a href="#display" class="workspace-link" data-installed-display>Display settings</a></div>
          ${(a.vr_issues || []).length ? `<p class="hint">${esc(a.vr_issues.join(" "))}</p>` : ""}
          <h3>Launch check</h3><dl class="facts" aria-live="polite">
            <dt>Runtime</dt><dd>${esc(runtimeLabel(runtime))}</dd>
            <dt>Steam shortcut</dt><dd>${a.shortcut ? "#" + esc(a.shortcut) : "Missing · reinstall this APK"}</dd>
            <dt>Android install</dt><dd>${esc(check?.install || "Not verified")}</dd>
            <dt>First launch</dt><dd>${esc(check?.launch || "Not verified")}</dd>
          </dl>
          ${check?.detail ? `<p class="hint">${esc(check.detail)}</p>` : ""}
          <button class="small" style="margin-top:12px" data-and="probe" ${data} ${pending || a.running ? "disabled" : ""}>Test on Frame</button>
          <p class="hint">${a.running ? "Stop the app before testing a fresh launch." : "Opens the Steam shortcut and checks the app in Android for 20 seconds."}</p>
          <h3>App information</h3><dl class="facts"><dt>Package</dt><dd>${esc(pkg)}</dd><dt>Version</dt><dd>${esc(a.version || "Unknown")}</dd><dt>Source</dt><dd>${esc(a.source || "Sideloaded APK")}</dd></dl>
          <h3>Compatibility &amp; maintenance</h3><div class="detail-actions"><button data-and="artwork" ${data}>Custom artwork…${(a.custom_artwork || []).length ? ` (${a.custom_artwork.length})` : ""}</button><button data-and="rate" ${data} data-ver="${esc(a.version)}" data-src="${esc(a.source || "")}">Report how it worked</button>${a.art_missing ? `<button data-and="refresh-art" ${data}>Add artwork</button>` : ""}<button class="danger" data-and="remove" ${data}>Remove app &amp; data…</button></div>`;
      }
      if ($("installedDetail") && !$("installedDetail").open) $("installedDetail").showModal();
    }

    function openInstalledImported(id) {
      const item = importedApps.find(x => x.id === id);
      if (!item) return;
      installedImportedId = id;
      installedPackage = null;
      const name = item.name || item.id;
      const pending = importedPending.has(id);
      const canOpen = Boolean(item.launch_supported && item.status === "ready");
      const launcher = item.launcher || {};
      const launcherDesc = launcher.method === "steam_shortcut"
        ? `Steam shortcut #${launcher.appid}`
        : launcher.method === "devkit"
          ? `Steam Devkit (${launcher.devkit_id})`
          : "None (reference only)";
      const facts = [
        ["Source", item.source_label || "External app"],
        ["Status", item.status_label || (canOpen ? "Ready to open" : "Reference only")],
        ["Trusted launcher", launcherDesc],
      ];
      if (item.package) facts.push(["Package", item.package]);
      if (item.flatpak_id) facts.push(["Flatpak ID", item.flatpak_id]);
      if (item.devkit_id) facts.push(["Devkit ID", item.devkit_id]);
      if (item.version) facts.push(["Version", item.version]);
      if (item.steam_account) facts.push(["Steam account", `#${item.steam_account}`]);
      if (item.location) facts.push(["Location on Frame", item.location]);
      const notes = [item.status_detail, ...(item.notes || [])].filter(Boolean);
      if ($("installedDetailBody")) {
        $("installedDetailBody").innerHTML = `<span class="eyebrow">Imported reference · original files unchanged</span><h2 id="installedTitle">${esc(name)}</h2>
          <p>${esc(item.status_label || (canOpen ? "Ready to open" : "Reference only"))}${item.vr === true ? " · VR" : item.vr === false ? " · Flat-screen" : ""}</p>
          <div class="row">
            ${canOpen ? `<button class="play" data-imp="launch" data-imp-id="${esc(id)}" data-name="${esc(name)}" ${pending ? 'disabled aria-busy="true"' : ""}>${pending ? "Wait…" : "Open"}</button>` : ""}
            <button type="button" class="small" data-imp="refresh" data-imp-id="${esc(id)}" ${pending ? "disabled" : ""}>Refresh status</button>
          </div>
          ${notes.map(n => `<p class="hint">${esc(n)}</p>`).join("")}
          <h3>Reference details</h3><dl class="facts">${facts.map(([k, v]) => `<dt>${esc(k)}</dt><dd>${esc(v)}</dd>`).join("")}</dl>
          <h3>Reference management</h3><div class="detail-actions"><button type="button" class="danger" data-imp="remove" data-imp-id="${esc(id)}" data-name="${esc(name)}" ${pending ? "disabled" : ""}>Remove reference…</button></div>
          <p class="hint">Removing this reference deletes only the entry in Frame Control. The app, its original launcher, and its saves stay untouched on the Frame.</p>`;
      }
      if ($("installedDetail") && !$("installedDetail").open) $("installedDetail").showModal();
    }

    function renderImportedShortcuts(titles) {
      if (Array.isArray(titles)) {
        latestTitleIds = new Set(titles.map(t => t && t.id).filter(Boolean));
      }
      const box = $("importedShortcutsList");
      if (!box) return;
      const items = importedApps.filter(item =>
        item.category === "shortcut" || item.category === "native"
        || (item.category === "devkit" && !latestTitleIds.has(item.devkit_id))
      );
      if (!items.length) {
        box.hidden = true;
        box.innerHTML = "";
        return;
      }
      box.hidden = false;
      box.innerHTML = `<div class="imported-shortcuts-head">Imported shortcuts &amp; external apps</div>` + items.map(item => {
        const id = esc(item.id), name = item.name || item.id;
        const canOpen = Boolean(item.launch_supported && item.status === "ready");
        const pending = importedPending.has(item.id);
        return `<div class="item" data-imp-shortcut="${id}">
          <div class="grow"><div class="t">${esc(name)}</div>
            <div class="s">${esc([item.source_label, importedAccountLabel(item), item.status_label].filter(Boolean).join(" · "))}</div></div>
          <span class="tag">Imported</span>
          ${canOpen ? `<button class="play small" data-imp="launch" data-imp-id="${id}" data-name="${esc(name)}" ${pending ? 'disabled aria-busy="true"' : ""}>${pending ? "Wait…" : "Open"}</button>` : ""}
          <button type="button" class="small" data-imp-details="${id}">Details</button>
        </div>`;
      }).join("");
    }

    function renderLibrary() {
      const q = libState.q.trim().toLowerCase(), f = libState.filter;
      const shownManaged = f === "imported" ? [] : androidApps.filter(a =>
        (f === "all" || (f === "vr" ? a.vr && !a.flatscreen : f === "flat" ? !(a.vr && !a.flatscreen) : a.running))
        && (!q || `${a.label} ${a.package}`.toLowerCase().includes(q)));
      const shownImported = importedApps.filter(item =>
        (f === "all" || f === "imported" || (f === "vr" ? item.vr === true : f === "flat" ? item.vr !== true : item.running))
        && (!q || `${item.name} ${item.package || ""} ${item.source_label || ""} ${item.flatpak_id || ""} ${item.devkit_id || ""} ${item.steam_account || ""} ${item.location || ""}`.toLowerCase().includes(q)));
      const total = androidApps.length + importedApps.length;
      const vr = androidApps.filter(a => a.vr && !a.flatscreen).length + importedApps.filter(i => i.vr === true).length;
      const running = androidApps.filter(a => a.running).length + importedApps.filter(i => i.running).length;
      const summaryBits = [`${androidApps.length} installed`];
      if (importedApps.length) summaryBits.push(`${importedApps.length} imported`);
      if (running) summaryBits.push(`${running} running`);
      if (vr) summaryBits.push(`${vr} VR`);
      if ($("libSummary")) $("libSummary").textContent = summaryBits.join(" · ");
      if ($("andCount")) $("andCount").textContent = String(total);
      if ($("libFilterLabel")) $("libFilterLabel").textContent = f === "all" ? "Filters" : ({ vr: "VR", flat: "Flat-screen", running: "Running", imported: "Imported" })[f];
      $("libFilters")?.querySelectorAll("[data-lib]").forEach(b => b.setAttribute("aria-pressed", b.dataset.lib === f));
      if ($("andApps")) {
        const cards = [...shownManaged.map(libCard), ...shownImported.map(importedLibCard)];
        $("andApps").innerHTML = cards.length ? cards.join("")
          : total ? `<div class="lib-empty"><h2>Nothing matches</h2><p>Try another filter.</p></div>`
          : `<div class="lib-empty"><h2>No Android apps yet</h2><p>Find VR games, emulators and video apps in the store, drop an .apk on Send to Frame, or import apps already sideloaded on this Frame.</p><div class="lib-empty-actions"><button class="action" data-store-go="browse">Open the store</button><button type="button" data-import-existing>Import existing apps</button></div></div>`;
      }
      renderImportedShortcuts();
    }

    function updateExistingImportSelection() {
      const n = existingScan.selected.size;
      const go = $("existingImportGo");
      if (go) {
        go.disabled = existingScan.busy || existingScan.importing || n === 0 || !existingScan.token;
        go.textContent = existingScan.importing ? "Importing…" : n ? `Import selected (${n})` : "Import selected";
      }
      const note = $("existingImportSelectionNote");
      if (note) {
        note.textContent = !existingScan.report?.candidates?.length ? "" : n ? `${n} selected · reference only (no files modified)` : "Select one or more apps to add by reference.";
      }
    }

    function renderExistingImport() {
      const report = existingScan.report;
      const list = $("existingImportList");
      const status = $("existingImportStatus");
      const warnBox = $("existingImportWarnings");
      const errBox = $("existingImportError");
      const skipWrap = $("existingImportSkippedWrap");
      const skipList = $("existingImportSkipped");
      const skipSummary = $("existingImportSkippedSummary");
      if (list) list.setAttribute("aria-busy", String(existingScan.busy));
      if ($("existingImportScan")) $("existingImportScan").disabled = existingScan.busy || existingScan.importing;
      if (errBox) {
        errBox.hidden = !existingScan.error;
        errBox.textContent = existingScan.error;
      }
      if (existingScan.busy) {
        if (status) status.textContent = "Scanning this Frame (read-only)…";
        if (warnBox) warnBox.hidden = true;
        if (skipWrap) skipWrap.hidden = true;
        if ($("existingImportSelectRec")) $("existingImportSelectRec").hidden = true;
        if ($("existingImportSelectNone")) $("existingImportSelectNone").hidden = true;
        if (list) list.innerHTML = '<div class="sub">Checking Steam shortcuts, Android/Lepton installs, Devkit games and Flatpak apps…</div>';
        updateExistingImportSelection();
        return;
      }
      if (!report) {
        if (status) status.textContent = existingScan.error ? "Choose Rescan to try again." : "";
        if (list) list.innerHTML = "";
        if (warnBox) warnBox.hidden = true;
        if (skipWrap) skipWrap.hidden = true;
        updateExistingImportSelection();
        return;
      }
      const cands = report.candidates || [];
      const managed = report.already_managed || [];
      const skipped = report.skipped || [];
      const acctText = report.steam_account
        ? `Steam account #${report.steam_account}${report.steam_running ? "" : " (Steam closed)"}`
        : report.steam_account_state === "ambiguous"
          ? "Multiple Steam accounts (start Steam to confirm)"
          : "No Steam shortcut account detected";
      if (status) {
        status.textContent = `${acctText} · ${cands.length} ready to import${managed.length ? ` · ${managed.length} already in Frame Control` : ""}${skipped.length ? ` · ${skipped.length} skipped` : ""}`;
      }
      const warnings = report.warnings || [];
      if (warnBox) {
        warnBox.hidden = !warnings.length;
        warnBox.innerHTML = warnings.map(w => `<p>${esc(w)}</p>`).join("");
      }
      if ($("existingImportSelectRec")) $("existingImportSelectRec").hidden = !cands.length;
      if ($("existingImportSelectNone")) $("existingImportSelectNone").hidden = !cands.length;
      if (list) {
        if (!cands.length) {
          list.innerHTML = `<div class="sub">No additional external sideloaded apps found to import on this Frame.</div>`;
        } else {
          list.innerHTML = cands.map(c => {
            const checked = existingScan.selected.has(c.id);
            const badges = [
              `<span class="existing-badge">${esc(c.source_label)}</span>`,
              c.launch_supported ? `<span class="existing-badge">Safe open</span>` : `<span class="existing-badge ref">Reference only</span>`,
            ];
            if (c.already_visible_in) badges.push(`<span class="existing-badge ref">Also in ${esc(c.already_visible_in)}</span>`);
            if (c.vr === true) badges.push(`<span class="existing-badge">VR</span>`);
            const details = [c.package || c.flatpak_id || c.devkit_id || "", c.launch_note || "", c.location || ""].filter(Boolean).join(" · ");
            const extraNotes = (c.notes || []).filter(n => !n.startsWith("Reference only —"));
            return `<label class="existing-cand">
              <input type="checkbox" data-existing-id="${esc(c.id)}" ${checked ? "checked" : ""} ${existingScan.importing ? "disabled" : ""}>
              <span class="existing-cand-body">
                <span class="existing-cand-top"><strong>${esc(c.name)}</strong>${badges.join("")}</span>
                <div class="existing-cand-meta">${esc(details)}</div>
                ${extraNotes.map(n => `<div class="existing-cand-meta">${esc(n)}</div>`).join("")}
              </span>
            </label>`;
          }).join("");
        }
      }
      const allNonImportable = [...managed, ...skipped];
      if (skipWrap && skipList && skipSummary) {
        skipWrap.hidden = !allNonImportable.length;
        skipSummary.textContent = `Already in Frame Control & skipped (${allNonImportable.length})`;
        skipList.innerHTML = allNonImportable.map(item => {
          const label = SKIPPED_STATUS_LABEL[item.status] || item.status || "Skipped";
          const warnCls = ["ambiguous", "unsupported", "stale", "other_account"].includes(item.status) ? " warn" : " ref";
          return `<div class="item"><div class="grow">
            <div class="t">${esc(item.name)} <span class="existing-badge${warnCls}">${esc(label)}</span></div>
            <div class="s">${esc([item.source_label, item.reason].filter(Boolean).join(" · "))}</div>
          </div></div>`;
        }).join("");
      }
      updateExistingImportSelection();
    }

    function closeExistingImport() {
      existingScan.seq++;
      existingScan.busy = false;
      existingScan.importing = false;
      existingScan.selected.clear();
      if ($("existingImportDlg")?.open) $("existingImportDlg").close();
    }

    async function scanExistingApps() {
      const seq = ++existingScan.seq;
      const gen = shared.devGen;
      existingScan.busy = true;
      existingScan.error = "";
      existingScan.token = null;
      existingScan.report = null;
      existingScan.selected.clear();
      renderExistingImport();
      try {
        const res = await api("/api/imported", { action: "scan" });
        if (seq !== existingScan.seq || gen !== shared.devGen || !$("existingImportDlg")?.open) return;
        existingScan.busy = false;
        existingScan.token = res.scan_token || null;
        existingScan.report = res;
        existingScan.selected = new Set((res.candidates || []).filter(c => c.recommended).map(c => c.id));
        renderExistingImport();
      } catch (e) {
        if (seq !== existingScan.seq || gen !== shared.devGen || e.stale) return;
        existingScan.busy = false;
        existingScan.error = `Couldn't scan this Frame: ${e.message}`;
        renderExistingImport();
      }
    }

    function openExistingImport() {
      if ($("installChooser")?.open) $("installChooser").close();
      existingScan.error = "";
      existingScan.importing = false;
      if ($("existingImportDlg") && !$("existingImportDlg").open) $("existingImportDlg").showModal();
      return scanExistingApps();
    }

    async function confirmExistingImport() {
      if (existingScan.busy || existingScan.importing || !existingScan.token || !existingScan.selected.size) return;
      const gen = shared.devGen;
      const ids = [...existingScan.selected];
      existingScan.importing = true;
      existingScan.error = "";
      renderExistingImport();
      try {
        const res = await api("/api/imported", { action: "import", scan_token: existingScan.token, ids });
        if (gen !== shared.devGen) return;
        existingScan.importing = false;
        importedSeq++;
        importedApps = Array.isArray(res.items) ? res.items : importedApps;
        if (res.target) importedMeta.target = res.target;
        const dirty = getTabDirty();
        if (dirty) dirty.imported = false;
        closeExistingImport();
        if (res.message) { log(res.message, "ok"); toast(res.message); }
        renderLibrary();
        renderHome();
        renderFirstDay();
      } catch (e) {
        if (gen !== shared.devGen || e.stale) return;
        existingScan.importing = false;
        existingScan.error = e.message;
        renderExistingImport();
      }
    }

    async function refreshImportedApps(openId = null) {
      const gen = shared.devGen;
      const res = await act("Refresh imported apps", () => api("/api/imported", { action: "refresh" }));
      if (!res || gen !== shared.devGen) return;
      importedSeq++;
      const dirty = getTabDirty();
      if (dirty) dirty.imported = false;
      importedApps = Array.isArray(res.items) ? res.items : [];
      importedMeta = {
        target: res.target || null,
        steam_account: res.steam_account || null,
        steam_account_state: res.steam_account_state || null,
        steam_running: res.steam_running ?? null,
      };
      if (androidLoaded) renderLibrary();
      else renderImportedShortcuts();
      if ($("installedDetail")?.open && (openId || installedImportedId)) {
        const targetId = openId || installedImportedId;
        if (importedApps.some(x => x.id === targetId)) openInstalledImported(targetId);
        else $("installedDetail").close();
      }
    }

    async function loadImported() {
      const dirty = getTabDirty();
      if (dirty) dirty.imported = false;
      const gen = shared.devGen;
      if (androidInFlight && androidInFlight.gen === gen) {
        return androidInFlight.promise;
      }
      if (importedInFlight && importedInFlight.gen === gen) {
        return importedInFlight.promise;
      }
      const seq = ++importedSeq;
      const promise = (async () => {
        try {
          const res = await api("/api/imported");
          if (seq !== importedSeq || gen !== shared.devGen) return;
          importedApps = Array.isArray(res.items) ? res.items : [];
          importedMeta = {
            target: res.target || null,
            steam_account: res.steam_account || null,
            steam_account_state: res.steam_account_state || null,
            steam_running: res.steam_running ?? null,
          };
          if (androidLoaded) renderLibrary();
          else renderImportedShortcuts();
          if ($("installedDetail")?.open && installedImportedId) {
            if (importedApps.some(x => x.id === installedImportedId)) openInstalledImported(installedImportedId);
            else $("installedDetail").close();
          }
        } catch (e) {
          if (seq !== importedSeq || gen !== shared.devGen || e.stale) return;
          if (dirty) dirty.imported = true;
        } finally {
          if (importedInFlight && importedInFlight.seq === seq) importedInFlight = null;
        }
      })();
      importedInFlight = { seq, gen, promise };
      return promise;
    }

    async function loadAndroid() {
      const dirty = getTabDirty();
      if (dirty) { dirty.android = false; dirty.imported = false; }
      const seq = ++androidSeq;
      const impSeq = ++importedSeq;
      const gen = shared.devGen;
      $("andApps")?.setAttribute("aria-busy", "true");
      const promise = (async () => {
        try {
          const result = await api("/api/android");
          if (seq !== androidSeq || gen !== shared.devGen) return;
          androidApps = Array.isArray(result.apps) ? result.apps : [];
          runtimes = Array.isArray(result.runtimes) ? result.runtimes : [];
          if ($("androidRuntimes")) $("androidRuntimes").textContent = runtimes.map(runtimeLabel).join("  •  ") || "Could not check Lepton. Retry when connected.";
          androidLoaded = true;
          if (impSeq === importedSeq) {
            if (Array.isArray(result.imported)) importedApps = result.imported;
            if (result.imported_meta && typeof result.imported_meta === "object") importedMeta = result.imported_meta;
            if (result.imported_error && dirty) dirty.imported = true;
          }
          if (metaLib.connected) renderMetaApps();
          if ($("andCount")) $("andCount").textContent = String(androidApps.length + importedApps.length);
          if ($("androidLoadError")) {
            $("androidLoadError").hidden = !result.imported_error;
            if (result.imported_error && $("androidLoadMessage")) {
              $("androidLoadMessage").textContent = `Imported apps couldn't be checked: ${result.imported_error}`;
            }
          }
          renderLibrary();
          renderHome();
          renderFirstDay();
          if ($("appDetail")?.open) updateInstall();
          if ($("installedDetail")?.open) {
            if (installedPackage && androidApps.some(a => a.package === installedPackage)) openInstalledApp(installedPackage);
            else if (installedImportedId && importedApps.some(x => x.id === installedImportedId)) openInstalledImported(installedImportedId);
            else $("installedDetail").close();
          }
        } catch (e) {
          if (seq !== androidSeq || gen !== shared.devGen || e.stale) return;
          if (dirty) {
            dirty.android = true;
            if (impSeq === importedSeq) dirty.imported = true;
          }
          if ($("androidLoadError")) $("androidLoadError").hidden = false;
          if ($("androidLoadMessage")) $("androidLoadMessage").textContent = `Couldn't refresh installed apps: ${e.message}`;
          if (!androidApps.length && !importedApps.length && $("andApps")) $("andApps").innerHTML = '<p class="sub">Installed apps will appear after a successful refresh.</p>';
        } finally {
          if (seq === androidSeq) $("andApps")?.setAttribute("aria-busy", "false");
          if (androidInFlight && androidInFlight.seq === seq) androidInFlight = null;
        }
      })();
      androidInFlight = { seq, gen, promise };
      return promise;
    }

    async function offerTest(m) {
      if (!m.package || !confirmFn(`${m.label || m.package} was added to Steam. Test it now?\n\nFrame Control opens the Steam shortcut `
        + "and checks the app in Android after 20 seconds. The app stays open.")) return;
      toast(`Testing ${m.label || m.package}: launching it and watching for 20 s…`);
      await testLaunch(m);
    }

    // ---- Import from Quest ----
    const quest = { serial: null };
    async function loadQuest() {
      if ($("questScan")) $("questScan").disabled = true;
      if ($("questState")) $("questState").textContent = "Looking for your Quest…";
      if ($("questApps")) $("questApps").innerHTML = "";
      let d;
      try { d = await api("/api/quest"); }
      catch (e) { if ($("questState")) $("questState").textContent = e.message; return; }
      finally { if ($("questScan")) $("questScan").disabled = false; }
      quest.serial = d.quest ? d.quest.serial : null;
      if ($("questCount")) $("questCount").textContent = d.quest ? `${d.apps.length} app${d.apps.length === 1 ? "" : "s"}` : "";
      if (!d.quest) { if ($("questState")) $("questState").textContent = d.guidance || "No Quest found."; return; }
      if ($("questState")) $("questState").textContent = `${d.quest.model || "Quest"} connected (${d.quest.serial}). Games that use Meta's licence check install with a warning: they may quit or hang on the Frame.`;
      const installed = new Set(androidApps.map(a => a.package));
      if ($("questApps")) {
        $("questApps").innerHTML = d.apps.length ? d.apps.map(a => {
          const bits = [a.split ? `split APK (${a.apks.length} files)` : "single APK"];
          if (a.obb != null) bits.push(`OBB ${questSize(a.obb)}`);
          if (a.data != null) bits.push(`Android/data ${questSize(a.data)}`);
          if (a.meta) bits.push("Meta app: needs Meta's services");
          return `<div class="item"><div class="grow"><div class="t">${esc(a.package)}</div><div class="s">${esc(bits.join(" · "))}</div></div>
            ${installed.has(a.package) ? `<span class="tag">On the Frame</span>` : ""}
            <button class="small" data-quest-import="${esc(a.package)}"${installing.has("quest:" + a.package) ? " disabled" : ""}>${queued.has("quest:" + a.package) ? "Queued" : installed.has(a.package) ? "Import again" : "Import"}</button></div>`;
        }).join("") : `<div class="sub">No games or apps you installed are on this Quest.</div>`;
      }
    }

    // ---- My Meta library ----
    const metaLib = { apps: [], results: new Map(), connected: false };
    let metaDisconnecting = false;
    function metaShareNote(s) {
      const box = $("metaShare");
      if (!box) return;
      if (!metaLib.connected || !s) { box.hidden = true; return; }
      box.hidden = false;
      box.innerHTML = s.shared ? "Test results are shared with the compatibility database (Privacy settings)."
        : s.blocked ? `Test results are saved on this computer only (${esc(s.blocked)}).`
        : `Test results are saved on this computer only. <button class="small" id="metaShareOn">Share test results</button>`;
      const on = $("metaShareOn");
      if (on) {
        on.onclick = async () => {
          if (!confirmFn("Share compatibility results?\n\nYour test results (package, version, whether it ran, and why not) go to "
            + "Frame Control's shared compatibility database, so everyone sees better verdicts. Never your token, "
            + "account or game files. You can turn it off in Privacy settings.")) return;
          await setTelemetry({ compat: true });
          loadMeta();
        };
      }
    }
    function renderMeta(d) {
      metaLib.connected = !!d.connected;
      if ($("metaConnectBox")) $("metaConnectBox").hidden = metaLib.connected;
      for (const id of ["metaDisconnect", "metaRefresh", "metaOlderBox"]) {
        if ($(id)) $(id).hidden = !metaLib.connected;
      }
      if ($("metaState")) {
        $("metaState").textContent = metaLib.connected
          ? `Connected${d.user && d.user.name ? ` as ${d.user.name}` : ""}.` : "Off. Nothing is sent to Meta until you connect.";
      }
      metaShareNote(d.sharing);
    }
    function renderMetaApps() {
      if ($("metaCount")) $("metaCount").textContent = metaLib.connected ? `${metaLib.apps.length} app${metaLib.apps.length === 1 ? "" : "s"}` : "";
      if (!metaLib.connected) { if ($("metaApps")) $("metaApps").innerHTML = ""; return; }
      const installed = new Set(androidApps.map(a => a.package));
      if ($("metaApps")) {
        $("metaApps").innerHTML = metaLib.apps.length ? metaLib.apps.map(a => {
          const bits = [a.size ? questSize(a.size) : "", a.data_files ? `OBB ${questSize(a.data_size)}` : "",
            a.version ? `v${a.version}${a.version_code != null ? ` (${a.version_code})` : ""}` : "",
            a.min_sdk != null ? `minimum API ${a.min_sdk}` : "", a.package || "package unknown"];
          const line = bits.filter(Boolean).join(" · ");
          const problem = a.problem ? `<div class="s v-no" title="${esc(a.problem)}">${esc(a.problem)}</div>` : "";
          const incompatible = a.incompatible ? `<div class="s v-no" title="${esc(a.incompatible)}">Not compatible with the Frame: ${esc(a.incompatible)}</div>` : "";
          const skipped = (a.skipped_files || []).length
            ? `<div class="s v-maybe" title="${esc(a.skipped_files.join("\n"))}">Not installed: ${a.skipped_files.length} required data file${a.skipped_files.length === 1 ? "" : "s"} (${esc(a.skipped_files.join(", "))}); the game may not run without ${a.skipped_files.length === 1 ? "it" : "them"}.</div>` : "";
          const v = a.verdict && META_VERDICT[a.verdict.verdict];
          const verdict = v ? `<div class="s ${v[0]}" title="${esc((a.verdict.lines || []).join("\n"))}">Community: ${v[1]}</div>` : "";
          const r = metaLib.results.get(a.package);
          const result = r ? `<div class="s">${esc(r)}</div>` : "";
          const busy = installing.has("meta:" + a.id) ? " disabled" : "", waits = queued.has("meta:" + a.id);
          const on = installed.has(a.package);
          const can = a.package && !a.problem && !a.incompatible;
          return `<div class="item"><div class="grow"><div class="t">${esc(a.title)}</div><div class="s" title="${esc(line)}">${esc(line)}</div>${problem}${incompatible}${skipped}${verdict}${result}</div>
            ${on ? `<span class="tag">On the Frame</span>` : ""}
            ${waits ? `<span class="tag">Queued</span>` : ""}
            ${can ? `<button class="small" data-meta-install="${esc(a.id)}"${busy}>${on ? "Install again" : "Install"}</button>
            <button class="small" data-meta-install="${esc(a.id)}" data-test="1"${busy} title="Install, start it, watch it for about 30 s and record whether it ran">Install and test</button>` : ""}
            ${on ? `<button class="small" data-meta-test="${esc(a.package)}"${busy} title="Start it again, watch it for about 30 s and record whether it ran">Test again</button>` : ""}</div>`;
        }).join("") : `<div class="sub">No Quest apps in this Meta account.</div>`;
      }
    }
    async function loadMeta(refreshFlag = false) {
      let d;
      try { d = await api("/api/meta"); } catch (e) { if ($("metaState")) $("metaState").textContent = e.message; return; }
      renderMeta(d);
      if (!d.connected) { metaLib.apps = []; renderMetaApps(); return; }
      if ($("metaState")) $("metaState").textContent += " Reading your library…";
      try { d = await api(`/api/meta?library=1${refreshFlag ? "&refresh=1" : ""}`); }
      catch (e) { if ($("metaState")) $("metaState").textContent = e.message; return; }
      renderMeta(d);
      metaLib.apps = d.apps || [];
      renderMetaApps();
    }

    function clearOnSwitch() {
      sourceState.jobs.clear(); sourceState.detail = null; sourceState.detailRequest++;
      $("appDetail")?.close();
      gm.loading = false; gm.error = ""; gm.browseLoaded = false; gm.detail = null; gm.detailSeq++;
      $("steamDetail")?.close();
      gm.country = null; gm.dl = null; clearTimer(gm.poll);
      gm.start = 0; gm.total = null; gm.hasMore = false; gm.storeDraft = ""; gm.owned = null; gm.byId = new Map();
      gm.results = []; gm.store = []; gm.storeQ = null; gm.shown = 0; gm.shownBySource = { owned: 0, store: 0 }; gm.seq++;
      androidApps = []; importedApps = []; importedMeta = { target: null, steam_account: null, steam_account_state: null, steam_running: null };
      runtimes = []; launchChecks.clear();
      if ($("androidRuntimes")) $("androidRuntimes").textContent = "";
      androidLoaded = false; latestTitleIds.clear();
      androidSeq++; importedSeq++; androidInFlight = null; importedInFlight = null;
      androidPending.clear(); importedPending.clear();
      installedPackage = null; installedImportedId = null;
      existingScan.seq++; existingScan.token = null; existingScan.report = null; existingScan.selected.clear(); existingScan.busy = false; existingScan.importing = false; existingScan.error = "";
      $("installedDetail")?.close();
      $("existingImportDlg")?.close();
      renderImportedShortcuts();
    }

    function bindEvents() {
      if ($("queueList")) {
        $("queueList").addEventListener("click", async e => {
          const b = e.target.closest("[data-unqueue]");
          if (!b) return;
          b.disabled = true;
          try { const d = await api("/api/queue", { action: "remove", job: b.dataset.unqueue }); toast(d.message); }
          catch (err) { toast(err.message, true); }
          loadQueue();
        });
      }
      if ($("fpInstall")) $("fpInstall").onclick = () => { const id = $("fpId").value.trim(); if (id) { installFlatpak(id); $("fpId").value = ""; } };
      if ($("fpId")) $("fpId").addEventListener("keydown", e => { if (e.key === "Enter") $("fpInstall")?.click(); });
      if ($("firstDayDismiss")) $("firstDayDismiss").onclick = dismissFirstDay;
      if ($("firstDayList")) {
        $("firstDayList").onclick = e => {
          const nav = e.target.closest("[data-firstday-nav]");
          if (nav) {
            if (nav.dataset.firstdayNav === "browse") {
              if (hooks.selectDiscover) selectDiscover("android");
              else { if (loc) loc.hash = "appStore"; selectApps("browse"); }
            }
            return;
          }
          const actBtn = e.target.closest("[data-firstday-action]");
          if (actBtn && actBtn.dataset.firstdayAction === "install") openInstallChooser();
        };
      }
      if ($("installChooserClose")) $("installChooserClose").onclick = () => $("installChooser")?.close();
      if ($("installChooser")) {
        $("installChooser").onclick = e => {
          const link = e.target.closest("a[href]");
          if (!link) return;
          $("installChooser").close();
          if (loc && loc.hash === link.getAttribute("href")) { e.preventDefault(); showPage(); }
        };
      }
      if (doc?.querySelectorAll) doc.querySelectorAll("[data-open-install]").forEach(b => b.onclick = openInstallChooser);
      if ($("installChooseFile")) $("installChooseFile").onclick = () => $("installFileInput")?.click();
      if ($("installFileInput")) {
        $("installFileInput").onchange = () => {
          const files = [...$("installFileInput").files];
          if (!files.length) return;
          $("installChooser")?.close(); if (loc) loc.hash = "transfer";
          sendFiles(files); $("installFileInput").value = "";
        };
      }
      if ($("installLinkForm")) {
        $("installLinkForm").onsubmit = e => {
          e.preventDefault();
          try {
            const request = installLinkRequest($("installUrl").value);
            const wi = getWi();
            if (wi.queue.length >= 5) throw new Error("Finish or close an install link before adding another.");
            wi.queue.push(request); $("installChooser")?.close(); wiNext();
          } catch (error) {
            if ($("installLinkError")) { $("installLinkError").hidden = false; $("installLinkError").textContent = error.message; }
          }
        };
      }

      // Steam bindings
      if ($("steamDetailBody")) {
        $("steamDetailBody").onclick = e => {
          const media = e.target.closest("[data-steam-media]"), step = e.target.closest("[data-steam-media-step]");
          if (media) selectSteamMedia(Number(media.dataset.steamMedia));
          if (step) selectSteamMedia((gm.mediaIndex || 0) + Number(step.dataset.steamMediaStep), true);
        };
      }
      if ($("steamDetail")) $("steamDetail").addEventListener("close", () => { stopSteamMedia(); gm.detailSeq++; gm.detail = null; });
      if ($("gmSrc")) $("gmSrc").onclick = e => { const b = e.target.closest("[data-src]"); if (b) setGameSource(b.dataset.src); };
      if ($("gmQ")) {
        $("gmQ").oninput = e => {
          if (gm.src !== "owned") { gm.storeDraft = e.target.value; return; }
          gm.q = e.target.value;
          clearTimer(gmTimer); gmTimer = setTimer(() => { if (gm.src === "owned") filterGames(); }, 150);
        };
      }
      if ($("gmSearch")) $("gmSearch").onsubmit = e => { e.preventDefault(); if (gm.src === "store") searchStore(); else filterGames(); };
      if ($("gmType")) $("gmType").onchange = e => { gm.type = e.target.value; searchStore(0, gm.storeQ || ""); };
      if ($("gmVR")) $("gmVR").onchange = e => { gm.vr = e.target.value; searchStore(0, gm.storeQ || ""); };
      if ($("gmSort")) $("gmSort").onchange = e => { gm.sort = e.target.value; searchStore(0, gm.storeQ || ""); };
      if ($("gmPrice")) $("gmPrice").onchange = e => { gm.price = e.target.value; searchStore(0, gm.storeQ || ""); };
      if ($("gmDiscount")) $("gmDiscount").onchange = e => { gm.discount = e.target.checked; searchStore(0, gm.storeQ || ""); };
      if ($("gmHideF2P")) $("gmHideF2P").onchange = e => { gm.hidef2p = e.target.checked; searchStore(0, gm.storeQ || ""); };
      if ($("gmTagQ")) $("gmTagQ").oninput = renderSteamTagOptions;
      if ($("gmTagOptions")) {
        $("gmTagOptions").onchange = e => {
          const id = e.target.dataset.steamTag;
          if (!Object.hasOwn(STEAM_TAGS, id)) return;
          if (e.target.checked) {
            if (!gm.tags.includes(id) && gm.tags.length < STEAM_TAG_LIMIT) gm.tags.push(id);
          } else gm.tags = gm.tags.filter(tag => tag !== id);
          searchStore(0, gm.storeQ || "");
        };
      }
      if ($("gmTags")) $("gmTags").onkeydown = e => { if (e.key === "Escape") { $("gmTags").open = false; $("gmTagSummary")?.focus(); e.stopPropagation(); } };
      if ($("gmClearFilters")) {
        $("gmClearFilters").onclick = () => {
          Object.assign(gm, { type: "all", vr: "all", price: "any", sort: "relevance", discount: false, hidef2p: false, tags: [] });
          if ($("gmTagQ")) $("gmTagQ").value = "";
          renderSteamTagOptions();
          searchStore(0, gm.storeQ || "");
        };
      }
      renderSteamTagOptions();
      if ($("gmGrid")) $("gmGrid").onclick = e => { if (e.target.closest("[data-steam-retry]")) searchStore(gm.start || 0, gm.storeQ || ""); };
      if ($("gmPrev")) $("gmPrev").onclick = () => searchStore(Math.max(0, gm.start - gm.pageSize), gm.storeQ);
      if ($("gmNext")) $("gmNext").onclick = () => searchStore(gm.start + gm.pageSize, gm.storeQ);
      if ($("libraryStoreSearch")) {
        $("libraryStoreSearch").onsubmit = e => {
          e.preventDefault();
          const q = $("libraryStoreQ").value.trim();
          if (!q) return;
          gm.storeQ = q; gm.storeDraft = q;
          selectLibrary(getWorkspace().source, "store");
          if ($("gmQ")) $("gmQ").value = q;
          searchStore();
        };
      }
      if ($("gmReload")) $("gmReload").onclick = loadOwned;
      if ($("gmMore")) $("gmMore").onclick = () => moreGames();
      if ($("gmChips")) {
        $("gmChips").onclick = e => {
          const b = e.target.closest("[data-f]"); if (!b) return;
          const f = gm.filters[gm.src];
          f.has(b.dataset.f) ? f.delete(b.dataset.f) : f.add(b.dataset.f);
          b.setAttribute("aria-pressed", f.has(b.dataset.f)); filterGames();
        };
      }

      // Store & Android bindings
      if (doc?.addEventListener) {
        doc.addEventListener("error", e => {
          if (!e.target?.matches?.(".store-art img, .store-icon img")) return;
          const img = e.target;
          if (!img.dataset.retried) {
            img.dataset.retried = "1"; setTimer(() => { img.src = img.getAttribute("src").split("?")[0] + "?retry=1"; }, 1500); return;
          }
          const art = img.closest(".store-art"); img.remove();
          if (art && !art.querySelector("img")) {
            art.classList.remove("icon-art", "shots");
            if (!art.querySelector(".art-glyph")) art.insertAdjacentHTML("afterbegin", `<span class="art-glyph">${GLYPH_APP}</span>`);
          }
        }, true);
        doc.addEventListener("click", e => {
          doc.querySelectorAll(".lib-more[open]").forEach(d => { if (!d.contains(e.target)) d.open = false; });
        });
      }
      if ($("sourceQ")) $("sourceQ").oninput = () => { clearTimer(storeSearchTimer); storeSearchTimer = setTimer(searchSources, 300); };
      if ($("sourceSearch")) $("sourceSearch").onsubmit = e => { e.preventDefault(); clearTimer(storeSearchTimer); searchSources(); };
      if ($("sourceFilter")) $("sourceFilter").onchange = e => { sourceState.source = e.target.value; searchSources(); };
      if ($("storeCats")) $("storeCats").onclick = e => { const b = e.target.closest("[data-cat]"); if (b) storeCategory(b.dataset.cat); };
      if ($("storeFits")) $("storeFits").onchange = e => { sourceState.installable = e.target.checked; searchSources(); };
      if ($("storePhone")) $("storePhone").onchange = e => { sourceState.phone = e.target.checked; searchSources(); };
      if ($("searchGrid")) {
        $("searchGrid").onclick = e => {
          if (e.target.closest("[data-retry-sources]")) return searchSources();
          const c = e.target.closest("[data-cat]"); if (c) return storeCategory(c.dataset.cat);
          const h = e.target.closest("[data-hero-install]"); if (h) { openStoreApp(+h.dataset.heroInstall, true); return; }
          const b = e.target.closest("[data-app]"); if (b) openStoreApp(+b.dataset.app);
          if (e.target.closest("#storeReset")) {
            if ($("sourceQ")) $("sourceQ").value = "";
            sourceState.vr = null; sourceState.installable = false; sourceState.phone = false; sourceState.category = ""; sourceState.source = "";
            if ($("sourceFilter")) $("sourceFilter").value = "";
            storeChips(); searchSources();
          }
        };
      }
      if ($("detailBody")) {
        $("detailBody").onclick = e => {
          if (e.target.closest("[data-close]")) return $("appDetail")?.close();
          if (e.target.closest("#detailInstall")) installStoreApp();
          const b = e.target.closest("[data-gallery]");
          if (b && $("detailGallery")) {
            $("detailGallery").scrollBy({ left: +b.dataset.gallery * $("detailGallery").clientWidth * 0.86, behavior: matchMediaFn("(prefers-reduced-motion: reduce)").matches ? "instant" : "smooth" });
          }
        };
        $("detailBody").onchange = e => {
          if (e.target.name === "storeOffer") { sourceState.detail.choice = +e.target.value; renderAppDetail(); loadOfferDetails(); }
        };
      }
      if ($("sourcesOpen")) $("sourcesOpen").onclick = () => { loadSources(); $("sourcesDialog")?.showModal(); };
      if ($("sourcesList")) {
        $("sourcesList").onchange = e => { if (e.target.matches("[data-enable]")) changeSource({ action: "enable", source: e.target.dataset.enable, enabled: e.target.checked }); };
        $("sourcesList").onclick = e => {
          const b = e.target.closest("[data-remove]"); if (b) changeSource({ action: "remove", source: b.dataset.remove });
          const c = e.target.closest("[data-clear-token]"); if (c) changeSource({ action: "clear-token", source: c.dataset.clearToken });
        };
        $("sourcesList").onsubmit = e => {
          const f = e.target.closest("[data-token]"); if (!f) return;
          e.preventDefault();
          const token = f.elements.token.value.trim(); f.reset();
          if (token) changeSource({ action: "set-token", source: f.dataset.token, token });
        };
      }
      if ($("addSource")) {
        $("addSource").onsubmit = e => {
          e.preventDefault();
          if (!moveLogin(e.target)) {
            if ($("sourceError")) $("sourceError").textContent = "That address isn't valid. Put the username and password in the login fields below, not in the address.";
            return;
          }
          const f = new FormData(e.target), url = f.get("url"), username = f.get("username"), password = f.get("password");
          addSource({ action: "add", url, fingerprint: f.get("fingerprint"), ...(username ? { username, password } : {}) });
        };
      }
      if (doc) {
        doc.querySelectorAll("[data-close]").forEach(b => b.onclick = () => $(b.dataset.close)?.close());
        doc.querySelectorAll("[data-store-tab]").forEach(button => button.onclick = () => {
          showAndroidTab(button.dataset.storeTab);
          if (button.dataset.storeTab === "library") loadAndroid();
        });
      }
      if ($("appDetail")) $("appDetail").addEventListener("close", () => { sourceState.detailRequest++; });
      if ($("libFilters")) $("libFilters").onclick = e => { const b = e.target.closest("[data-lib]"); if (b) { libState.filter = b.dataset.lib; if ($("libFilterMenu")) $("libFilterMenu").open = false; renderLibrary(); } };
      if ($("libQ")) $("libQ").oninput = e => { libState.q = e.target.value; renderLibrary(); };
      if ($("andApps")) $("andApps").addEventListener("click", e => { if (e.target.closest("[data-store-go]")) showAndroidTab("browse"); });
      if ($("runtimeRetry")) $("runtimeRetry").onclick = loadAndroid;
      if ($("androidRetry")) $("androidRetry").onclick = loadAndroid;
      if ($("existingImportClose")) $("existingImportClose").onclick = closeExistingImport;
      if ($("existingImportCancel")) $("existingImportCancel").onclick = closeExistingImport;
      if ($("existingImportScan")) $("existingImportScan").onclick = scanExistingApps;
      if ($("existingImportGo")) $("existingImportGo").onclick = confirmExistingImport;
      if ($("existingImportSelectRec")) {
        $("existingImportSelectRec").onclick = () => {
          const cands = existingScan.report?.candidates || [];
          existingScan.selected = new Set(cands.filter(c => c.recommended).map(c => c.id));
          renderExistingImport();
        };
      }
      if ($("existingImportSelectNone")) {
        $("existingImportSelectNone").onclick = () => {
          existingScan.selected.clear();
          renderExistingImport();
        };
      }
      if ($("existingImportList")) {
        $("existingImportList").onchange = e => {
          const id = e.target?.dataset?.existingId;
          if (!id) return;
          if (e.target.checked) existingScan.selected.add(id);
          else existingScan.selected.delete(id);
          updateExistingImportSelection();
        };
      }
      if ($("existingImportDlg")) {
        $("existingImportDlg").addEventListener("cancel", () => {
          existingScan.seq++;
          existingScan.busy = false;
          existingScan.importing = false;
          existingScan.selected.clear();
        });
      }

      if (doc?.body?.addEventListener) {
        doc.body.addEventListener("click", async e => {
          const details = e.target.closest?.("[data-steam-detail]");
          if (details) return openSteamDetail(details.dataset.steamDetail);
          const gmBtn = e.target.closest?.("[data-gm]");
          if (gmBtn) {
            const action = gmBtn.dataset.gm, appid = gmBtn.dataset.id, name = gmBtn.dataset.name;
            const res = await act(action === "install" ? `Install ${name}` : `Open ${name} in the headset store`,
              () => api("/api/steam", { action, appid }), gmBtn);
            if (action === "install" && res) loadOwned();
            return;
          }
          if (e.target.closest?.("[data-import-existing]")) {
            openExistingImport();
            return;
          }
          const impDet = e.target.closest?.("[data-imp-details]");
          if (impDet) {
            openInstalledImported(impDet.dataset.impDetails);
            return;
          }
          const impBtn = e.target.closest?.("[data-imp]");
          if (impBtn) {
            const id = impBtn.dataset.impId, action = impBtn.dataset.imp, name = impBtn.dataset.name || id;
            if (importedPending.has(id)) return;
            const actionGeneration = shared.devGen;
            if (action === "remove") {
              if (!confirmFn(`Remove ${name} from Frame Control?\n\nOnly the reference in Frame Control is removed. The app, its original launcher, and its saves stay on the Frame.`)) return;
            }
            importedPending.add(id);
            impBtn.disabled = true;
            const originalLabel = impBtn.textContent;
            if (action === "launch") { impBtn.textContent = "Wait…"; impBtn.ariaBusy = "true"; }
            try {
              if (action === "refresh") {
                await refreshImportedApps(id);
              } else if (action === "remove") {
                const res = await act(`Remove reference for ${name}`, () => api("/api/imported", { action: "remove", id }), impBtn);
                if (res && actionGeneration === shared.devGen) {
                  importedSeq++;
                  importedApps = importedApps.filter(x => x.id !== id);
                  if (installedImportedId === id) { installedImportedId = null; $("installedDetail")?.close(); }
                  if (androidLoaded) renderLibrary();
                  else renderImportedShortcuts();
                  renderHome();
                  renderFirstDay();
                }
              } else if (action === "launch") {
                await act(`Open ${name}`, () => api("/api/imported", { action: "launch", id }), null);
                if (actionGeneration === shared.devGen) {
                  if (androidLoaded) await loadAndroid();
                  else await loadImported();
                }
              }
            } finally {
              impBtn.disabled = false;
              if (action === "launch") { impBtn.textContent = originalLabel; impBtn.ariaBusy = "false"; }
              if (actionGeneration === shared.devGen) {
                importedPending.delete(id);
                if (androidLoaded) renderLibrary();
                else renderImportedShortcuts();
                if ($("installedDetail")?.open && installedImportedId && importedApps.some(x => x.id === installedImportedId)) {
                  openInstalledImported(installedImportedId);
                }
              }
            }
            return;
          }
          const appDet = e.target.closest?.("[data-app-details]");
          if (appDet) openInstalledApp(appDet.dataset.appDetails);
          if (e.target.closest?.("[data-installed-display]")) $("installedDetail")?.close();

          const b = e.target.closest?.("[data-and]");
          if (!b) return;
          const pkg = b.dataset.pkg, action = b.dataset.and;
          if (androidPending.has(pkg)) return;
          if (action === "rate") {
            $("installedDetail")?.close();
            openReport({ package: pkg, version: b.dataset.ver, label: b.dataset.name, source: b.dataset.src });
            return;
          }
          if (action === "artwork") {
            $("installedDetail")?.close();
            win.frameCustomArtwork?.open({ kind: "android", id: pkg, name: b.dataset.name || pkg });
            return;
          }
          const actionGeneration = shared.devGen;
          androidPending.add(pkg);
          b.disabled = true;
          const originalLabel = b.textContent;
          const primaryAction = action === "launch" || action === "stop";
          if (primaryAction) {
            for (const button of new Set([b, ...doc.querySelectorAll('[data-and="launch"], [data-and="stop"]')])) {
              if (button.dataset.pkg !== pkg) continue;
              button.disabled = true; button.textContent = "Wait…"; button.ariaBusy = "true";
            }
          }
          try {
            if (action === "install") {
              if (installing.has(pkg)) return;
              toast(`Installing ${b.dataset.name}. The first time takes a minute…`);
              const done = runJob(`Install ${b.dataset.name}`, pkg, () => api("/api/android", { action, package: pkg }));
              b.outerHTML = `<span class="tag">Installing…</span>`;
              const res = await done;
              if (res && res.app) await offerTest(res.app);
            } else if (action === "remove") {
              if (!confirmFn(`Remove ${b.dataset.name} and its data from the Frame?`)) return;
              await act(`Remove ${b.dataset.name}`, () => api("/api/android", { action, package: pkg }), b);
            } else if (action === "refresh-art") {
              await runJob(`Add Steam artwork for ${b.dataset.name}`, "art-" + pkg, () => api("/api/android", { action, package: pkg }));
            } else if (action === "probe") {
              const app = androidApps.find(a => a.package === pkg);
              if (app) await testLaunch(app);
            } else {
              await act(`${action[0].toUpperCase() + action.slice(1)} ${pkg}`, () => api("/api/android", { action, package: pkg }), primaryAction ? null : b);
            }
            await loadAndroid();
          } finally {
            b.disabled = false;
            if (primaryAction) { b.textContent = originalLabel; b.ariaBusy = "false"; }
            if (actionGeneration === shared.devGen) {
              androidPending.delete(pkg); renderLibrary();
              if ($("installedDetail")?.open && androidApps.some(a => a.package === installedPackage)) openInstalledApp(installedPackage);
            }
          }
        });
      }

      // Quest & Meta bindings
      if ($("questScan")) $("questScan").onclick = loadQuest;
      if ($("questApps")) {
        $("questApps").addEventListener("click", e => {
          const b = e.target.closest("[data-quest-import]");
          if (!b) return;
          const pkg = b.dataset.questImport, key = "quest:" + pkg;
          if (installing.has(key)) return;
          b.disabled = true; b.textContent = "Queued";
          const bar = $("questProgress");
          runJob(`Import ${pkg} from Quest`, key,
            () => api("/api/quest", { action: "import", package: pkg, serial: quest.serial, data: $("questData").checked, allowDowngrade: $("questOlder").checked }),
            j => {
              if (j.queued || j.done) return;
              b.textContent = "Importing…"; bar.hidden = false; bar.dataset.owner = key;
              if (j.stage) $("questState").textContent = `${pkg}: ${j.stage}`; bar.value = j.percent ?? 0;
            })
            .then(r => {
              if (bar.dataset.owner === key) bar.hidden = true;
              if (r && r.app) { b.textContent = "Imported"; $("questState").textContent = r.message || `Imported ${pkg}`; loadAndroid(); }
              else {
                b.disabled = false; b.textContent = "Import";
                if (r !== null) $("questState").textContent = `${pkg} wasn't imported; the reason is in the message log below.`;
              }
            });
        });
      }

      const metaSignInOk = !!(win.frameApp && win.frameApp.meta && win.frameApp.meta.signIn);
      if ($("metaSignInRow")) $("metaSignInRow").hidden = !metaSignInOk;
      if ($("metaAck")) {
        $("metaAck").onchange = e => {
          $("metaToken").disabled = $("metaConnect").disabled = !e.target.checked;
          $("metaSignIn").disabled = !e.target.checked || metaDisconnecting;
        };
      }
      if ($("metaSignIn")) {
        $("metaSignIn").onclick = async () => {
          if (!$("metaAck").checked || metaDisconnecting) return;
          $("metaSignIn").disabled = true;
          $("metaState").textContent = "Sign in to Meta in the window that opened…";
          try {
            const r = await win.frameApp.meta.signIn(true);
            if (r && r.ok) { toast(r.message || "Connected"); loadMeta(); }
            else { await loadMeta(); $("metaState").textContent = (r && r.error) || "Sign-in didn't finish."; }
          } catch (e) { $("metaState").textContent = e.message; }
          finally { $("metaSignIn").disabled = !$("metaAck").checked || metaDisconnecting; }
        };
      }
      if ($("metaSignOut")) {
        $("metaSignOut").onclick = async () => {
          try { await win.frameApp.meta.signOut(); toast("Signed out of Meta in Frame Control"); }
          catch (e) { toast(e.message, true); }
        };
      }
      if ($("metaConnect")) {
        $("metaConnect").onclick = async () => {
          const token = $("metaToken").value;
          $("metaConnect").disabled = true;
          try {
            const d = await api("/api/meta", { action: "connect", token, acknowledged: $("metaAck").checked });
            $("metaToken").value = "";
            toast(d.message || "Connected");
            loadMeta();
          } catch (e) { $("metaState").textContent = e.message; }
          finally { $("metaConnect").disabled = !$("metaAck").checked; }
        };
      }
      if ($("metaDisconnect")) {
        $("metaDisconnect").onclick = async () => {
          if (metaDisconnecting) return;
          metaDisconnecting = true; $("metaDisconnect").disabled = $("metaSignIn").disabled = true;
          if (!confirmFn("Disconnect your Meta account? Its token is deleted from this computer. Games already installed stay."
            + (metaSignInOk ? "\n\nThis also signs out of Meta in Frame Control (its Sign in with Meta window), so the next sign-in starts fresh." : ""))) {
            metaDisconnecting = false; $("metaDisconnect").disabled = false;
            $("metaSignIn").disabled = !$("metaAck").checked;
            return;
          }
          try {
            if (metaSignInOk) {
              try { await win.frameApp.meta.signOut(); } catch (e) { toast(`Couldn't sign out of Meta in Frame Control: ${e.message}`, true); }
            }
            try { const d = await api("/api/meta", { action: "disconnect" }); toast(d.message || "Disconnected"); }
            catch (e) { toast(e.message, true); }
          } finally { metaDisconnecting = false; $("metaDisconnect").disabled = false; }
          $("metaAck").checked = false; $("metaToken").disabled = $("metaConnect").disabled = $("metaSignIn").disabled = true;
          metaLib.results.clear(); loadMeta();
        };
      }
      if ($("metaRefresh")) $("metaRefresh").onclick = () => loadMeta(true);
      if ($("metaApps")) {
        $("metaApps").addEventListener("click", async e => {
          const b = e.target.closest("[data-meta-install],[data-meta-test]");
          if (!b) return;
          const bar = $("metaProgress");
          if (b.dataset.metaTest) {
            const pkg = b.dataset.metaTest, key = "meta:" + (metaLib.apps.find(a => a.package === pkg) || {}).id;
            if (!confirmFn("Test it now?\n\nIt opens in the headset for about 30 seconds and checks the app in Android after 20 seconds. The app stays open.")) return;
            b.disabled = true;
            const r = await runJob(`Test ${pkg}`, key, () => api("/api/meta", { action: "test", package: pkg }));
            if (r && r.message) metaLib.results.set(pkg, r.message);
            renderMetaApps(); loadReports();
            return;
          }
          const app = metaLib.apps.find(a => a.id === b.dataset.metaInstall), test = !!b.dataset.test;
          if (!app || installing.has("meta:" + app.id)) return;
          if (test && !confirmFn(`Install and test ${app.title}?\n\nFrame Control starts it in the headset (twice if it has game data to add), `
            + "watches it for about 30 seconds and records whether it ran.")) return;
          b.disabled = true;
          const r = await runJob(`${test ? "Install and test" : "Install"} ${app.title} from Meta`, "meta:" + app.id,
            () => api("/api/meta", { action: "install", app: app.id, test, allowDowngrade: $("metaOlder").checked }),
            j => {
              renderMetaApps(); if (j.queued || j.done) return;
              bar.hidden = false; bar.dataset.owner = "meta:" + app.id;
              if (j.stage) $("metaState").textContent = `${app.title}: ${j.stage}`; bar.value = j.percent ?? 0;
            });
          if (bar.dataset.owner === "meta:" + app.id) bar.hidden = true;
          if (r && r.message) { $("metaState").textContent = r.message; metaLib.results.set(app.package, r.test ? r.test.message : r.message); }
          else if (r !== null) $("metaState").textContent = `${app.title} wasn't installed; the reason is in the message log below.`;
          if (r == null) {
            try { metaLib.apps = (await api("/api/meta?library=1")).apps || []; } catch {}
          }
          loadAndroid(); renderMetaApps(); if (test) loadReports();
        });
      }
    }

    function destroy() {
      clearTimer(queueTimer); queueTimer = null;
      clearTimer(gm.poll); gm.poll = null;
      clearTimer(gmTimer); gmTimer = null;
      clearTimer(storeSearchTimer); storeSearchTimer = null;
      clearTimer(sourceState.retry); sourceState.retry = null;
      stopSteamMedia();
    }

    if (deps.bind !== false) bindEvents();

    return {
      QUICK, CDN, FLABEL, FCLASS, STEAM_TAGS, STEAM_TAG_LIMIT,
      FIRST_DAY_STORAGE_KEY, FIRST_DAY_ITEMS, STORE_CATS, RUNS, META_VERDICT,
      gm, sourceState, libState, androidPending, importedPending, existingScan, quest, metaLib,
      get androidApps() { return androidApps; },
      set androidApps(v) { androidApps = Array.isArray(v) ? v : []; },
      get importedApps() { return importedApps; },
      set importedApps(v) { importedApps = Array.isArray(v) ? v : []; },
      get installedPackage() { return installedPackage; },
      set installedPackage(v) { installedPackage = v; },
      get installedImportedId() { return installedImportedId; },
      set installedImportedId(v) { installedImportedId = v; },
      loadQueue, installFlatpak,
      firstDayDismissed, dismissFirstDay, renderFirstDay,
      openInstallChooser, installLinkRequest,
      loadOwned, renderChips, renderSteamTagOptions, renderSteamFilters,
      price: p => price(p, esc), regionalPriceText, steamArt: (g, extra) => steamArt(g, extra, esc),
      steamType, steamPrice: g => steamPrice(g, esc), steamOwnership, gameButtons, moreGames, filterGames,
      searchStore, setGameSource, stopSteamMedia, steamMedia, loadSteamHls, selectSteamMedia, steamMediaViewer, renderSteamDetail, openSteamDetail,
      loadSources, storeCard, storeRow, storeEmpty: m => storeEmpty(m, esc), renderCats, renderStore, storeChips, storeCategory, searchSources,
      currentOffer, renderAppDetail, renderAppDetailBody, updateInstall, openStoreApp, loadOfferDetails, installStoreApp,
      changeSource, addSource, decodeLenient, moveLogin, showAndroidTab,
      libCard, importedLibCard, openInstalledApp, openInstalledImported, renderImportedShortcuts, renderLibrary, loadAndroid, loadImported, offerTest,
      openExistingImport, closeExistingImport, scanExistingApps, renderExistingImport, confirmExistingImport, refreshImportedApps,
      questSize, loadQuest, metaShareNote, renderMeta, renderMetaApps, loadMeta,
      clearOnSwitch,
      destroy,
    };
  }

  return {
    QUICK,
    CDN,
    FLABEL,
    FCLASS,
    STEAM_TAGS,
    STEAM_TAG_LIMIT,
    FIRST_DAY_STORAGE_KEY,
    FIRST_DAY_ITEMS,
    STORE_CATS,
    GLYPH_VR,
    GLYPH_APP,
    RUNS,
    META_VERDICT,
    regionalPriceText,
    price,
    steamArt,
    steamType,
    steamPrice,
    steamMedia,
    storeCat,
    catIcon,
    storeName,
    storeHue,
    storeInitial,
    storeText,
    storeOpenSource,
    storeKind,
    storePickEligible,
    sourcePage,
    storeImage,
    storeArt,
    storeIcon,
    sourceMark,
    sourceDescription,
    sourceToken,
    storeRuns,
    storeReportDetails,
    detailBadges,
    storeEmpty,
    questSize,
    decodeLenient,
    moveLogin,
    installLinkRequest,
    mount,
    create: mount,
  };
});
