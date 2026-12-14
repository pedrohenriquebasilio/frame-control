// Execute the production workspace modules with only browser/transport boundaries replaced.
const fs = require('node:fs');
const vm = require('node:vm');
const ConnectionUI = require('../ui/connection-ui.js');
const CaptureUI = require('../ui/capture-ui.js');
const StoreUI = require('../ui/store-ui.js');
const InputPad = require('../ui/input-pad.js');

const html = fs.readFileSync(require.resolve('../ui/index.html'), 'utf8');
const css = fs.readFileSync(require.resolve('../ui/app.css'), 'utf8');

function workspaceFixture() {
  const elements = new Map(), listeners = {}, calls = [];
  const classes = () => {
    const set = new Set();
    return {
      add(k) { set.add(k); },
      toggle(k, on) { if (on === undefined) on = !set.has(k); on ? set.add(k) : set.delete(k); return on; },
      remove(k) { set.delete(k); },
      contains: k => set.has(k),
    };
  };
  function el(id) {
    if (!elements.has(id)) {
      elements.set(id, {
        id, hidden: false, disabled: false, open: false, innerHTML: '', textContent: '', value: '', checked: false,
        dataset: {}, style: {}, classList: classes(), children: [],
        setAttribute(k, v) { this[k] = v; },
        removeAttribute(k) { delete this[k]; },
        querySelector() { return null; },
        querySelectorAll() { return []; },
        append(node) { node.parent = node.parentNode = this; },
        prepend(node) { node.parent = node.parentNode = this; },
        insertAdjacentHTML(_pos, chunk) { this.innerHTML += chunk; },
        scrollIntoView() { calls.push(['section', id]); },
        showModal() { this.open = true; },
        close() { this.open = false; },
        focus() { this.focused = true; },
        blur() { this.focused = false; },
        click() { if (typeof this.onclick === 'function') this.onclick({ currentTarget: this, target: this, preventDefault() {} }); },
        addEventListener(k, fn) { listeners[id + '-' + k] = fn; },
      });
    }
    return elements.get(id);
  }
  const pages = [...html.matchAll(/data-page="([^"]+)"/g)].map((m, i) => Object.assign(el('page-' + i), { dataset: { page: m[1] } }));
  const nav = html.match(/<nav id="nav"[^>]*>([\s\S]*?)<\/nav>/)[1];
  const links = [...nav.matchAll(/<a href="([^"]+)"/g)].map((m, i) => Object.assign(el('nav-' + i), { getAttribute: () => m[1] }));
  const controls = {};
  for (const [attr, values] of [['scope', ['installed', 'owned', 'store']], ['library-source', ['all', 'steam', 'sideloaded']], ['app-view', ['installed', 'browse', 'linux']]]) {
    const prop = attr.replace(/-([a-z])/g, (_, c) => c.toUpperCase());
    controls[`[data-${attr}]`] = values.map(v => Object.assign(el(attr + '-' + v), { dataset: { [prop]: v } }));
  }
  const win = {
    scrollY: 0,
    scrollTo(a, b) { this.scrollY = typeof a === 'object' ? a.top : b; calls.push(['scroll', this.scrollY]); },
    addEventListener(k, fn) { listeners[k] = fn; },
  };
  let hash = '#apps';
  const location = {
    get hash() { return hash; },
    set hash(value) { hash = value && !String(value).startsWith('#') ? '#' + value : String(value); },
  };
  const doc = {
    querySelectorAll: s => s === '.page' ? pages : s === '#nav a' ? links : controls[s] || [],
    querySelector: () => null,
    title: '',
    hidden: false,
    body: { addEventListener(k, fn) { listeners['body-' + k] = fn; } },
    addEventListener(k, fn) { listeners['doc-' + k] = fn; },
  };

  const context = {
    URL,
    document: doc,
    window: win,
    location,
    history: { pushState(_s, _t, u) { location.hash = u; } },
    scroller: () => ({ get scrollTop() { return win.scrollY; }, scrollTo: o => win.scrollTo(o) }),
    scrollToY: y => win.scrollTo({ top: y }),
    requestAnimationFrame: fn => fn(),
    $: el,
    live: false,
    toggleLive(on) { this.live = on; calls.push(['live', on]); },
    setView(v) { this.view = v; calls.push(['view', v]); },
    loadAndroid() { calls.push(['android']); },
    loadTitles() { calls.push(['titles']); },
    loadOwned() { calls.push(['owned']); },
    loadShots() { calls.push(['shots']); },
    loadClips() { calls.push(['clips']); },
    loadRunning() { calls.push(['running']); return Promise.resolve(); },
    syncComfortForPage(tool) { calls.push(['comfort-page', tool]); },
    pageEvent(event, props) { calls.push(['telemetry', event, props]); },
    closeDevPop() {},
    metaLib: { connected: false },
    renderMetaApps() {},
    loadSteamPipewire() { calls.push(['steam-pipewire']); },
    loadMacView() { calls.push(['macview']); },
    loadPanelSwitcher() { calls.push(['panels']); },
    loadDisplays() { calls.push(['displays']); },
    gm: { src: 'owned', store: [], type: 'all', sort: 'relevance', vr: 'all', price: 'any', discount: false, tags: [], hidef2p: false, dl: null, byId: new Map(), shown: 0, shownBySource: { owned: 0, store: 0 } },
    setGameSource(src) { context.gm.src = src; },
    state: null,
    stateReceivedAt: null,
    stateRead: { valid: false, error: null },
    online: null,
    devGen: 0,
    statusReady: true,
    telemetryReady: false,
    volTimer: null,
    androidApps: [],
    jobsRunning: 0,
    runningGames: [],
    runningSeq: 0,
    titlesSeq: 0,
    viewGen: 0,
    wi: { queue: [] },
    wiNext() { calls.push(['wiNext']); },
    sendFiles(files) { calls.push(['sendFiles', files]); },
    pad: { state: 'off' },
    padStart() { calls.push(['padStart']); },
    esc: s => String(s ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c])),
  };

  const shared = {
    get state() { return context.state; }, set state(v) { context.state = v; },
    get stateReceivedAt() { return context.stateReceivedAt; }, set stateReceivedAt(v) { context.stateReceivedAt = v; },
    get stateRead() { return context.stateRead; }, set stateRead(v) { context.stateRead = v; },
    get online() { return context.online; }, set online(v) { context.online = v; },
    get devGen() { return context.devGen; }, set devGen(v) { context.devGen = v; },
    get statusReady() { return context.statusReady; }, set statusReady(v) { context.statusReady = v; },
    get telemetryReady() { return context.telemetryReady; }, set telemetryReady(v) { context.telemetryReady = v; },
    get volTimer() { return context.volTimer; }, set volTimer(v) { context.volTimer = v; },
    get jobsRunning() { return context.jobsRunning; }, set jobsRunning(v) { context.jobsRunning = v; },
    get runningGames() { return context.runningGames; }, set runningGames(v) { context.runningGames = v; },
    get runningSeq() { return context.runningSeq; }, set runningSeq(v) { context.runningSeq = v; },
    get titlesSeq() { return context.titlesSeq; }, set titlesSeq(v) { context.titlesSeq = v; },
  };

  const connUI = ConnectionUI.mount({
    document: doc,
    window: win,
    location,
    history: { pushState: (...a) => context.history.pushState(...a) },
    $: el,
    esc: context.esc,
    scroller: () => context.scroller(),
    scrollToY: y => context.scrollToY(y),
    requestAnimationFrame: fn => context.requestAnimationFrame(fn),
    closeDevPop: () => context.closeDevPop(),
    pageEvent: (e, p) => context.pageEvent(e, p),
    api: (path, ...rest) => context.api ? context.api(path, ...rest)
      : path === '/api/devices' ? Promise.resolve({ devices: [], active: null, networks: [], kinds: {} }) : Promise.resolve({}),
    shared,
    startPolling: false,
    hooks: {
      getAndroidApps: () => context.androidApps,
      getGm: () => context.gm,
      getLive: () => context.live,
      toggleLive: on => context.toggleLive(on),
      setView: v => context.setView(v),
      bumpViewGen: () => { context.viewGen++; context.captureUI?.bumpViewGen?.(); },
      getPadState: () => context.pad?.state || 'off',
      padStart: () => context.padStart(),
      setGameSource: src => context.setGameSource(src),
      searchStore: (...a) => context.searchStore?.(...a),
      loadOwned: () => context.loadOwned(),
      loadAndroid: () => context.loadAndroid(),
      loadImported: () => context.loadImported?.(),
      loadTitles: () => context.loadTitles(),
      loadRunning: () => context.loadRunning(),
      loadShots: q => context.loadShots(q),
      loadClips: () => context.loadClips(),
      loadDisplays: () => context.loadDisplays(),
      loadSteamPipewire: () => context.loadSteamPipewire(),
      loadMacView: () => context.loadMacView(),
      loadPanelSwitcher: () => context.loadPanelSwitcher(),
      loadExtensions: () => context.loadExtensions?.(),
      loadDecky: () => context.loadDecky?.(),
      loadHeadsetPanel: () => context.loadHeadsetPanel?.(),
      loadBackups: () => context.loadBackups?.(),
      loadStorage: () => context.loadStorage?.(),
      loadPower: () => context.loadPower?.(),
      renderFirstDay: s => context.renderFirstDay?.(s),
      wiConnectionUpdated: () => context.wiConnectionUpdated?.(),
    },
  });

  // Allow tests that override context.syncComfortForPage to observe calls from showPage().
  const origShowPage = connUI.showPage;
  context.connUI = connUI;
  context.shared = shared;
  context.PAGES = connUI.PAGES;
  context.SECONDARY_PAGES = connUI.SECONDARY_PAGES;
  context.SECTION_PAGE = connUI.SECTION_PAGE;
  context.TOOL_TITLES = connUI.TOOL_TITLES;
  context.workspace = connUI.workspace;
  context.tabDirty = connUI.tabDirty;
  context.tabsSeen = connUI.tabsSeen;
  context.tabsPending = connUI.tabsPending;
  Object.defineProperty(context, 'page', {
    get() { return connUI.page; },
    set(v) { connUI.page = v; },
    enumerable: true,
    configurable: true,
  });
  context.primaryPage = connUI.primaryPage;
  context.recordTabViewed = connUI.recordTabViewed;
  context.flushPendingTabs = connUI.flushPendingTabs;
  context.markTabsDirty = connUI.markTabsDirty;
  context.loadActiveTab = connUI.loadActiveTab;
  context.saveWorkspaceScroll = connUI.saveWorkspaceScroll;
  context.restoreWorkspaceScroll = connUI.restoreWorkspaceScroll;
  context.selectLibrary = connUI.selectLibrary;
  context.selectApps = connUI.selectApps;
  context.selectDiscover = connUI.selectDiscover;
  context.showPage = e => {
    origShowPage(e);
    if (context.statusReady) context.syncComfortForPage(connUI.workspace.tool);
  };
  context.showNow = to => {
    if (location.hash !== '#' + to) context.history.pushState(null, '', '#' + to);
    context.showPage();
  };
  context.typeOnHeadset = () => {
    context.showNow('pad');
    if (context.pad.state === 'off' || context.pad.state === 'error') context.padStart();
    el('padType').focus({ preventScroll: true });
  };
  context.renderHome = s => connUI.renderHome(s);
  context.openInstallChooser = () => {
    el('installLinkError').hidden = true;
    if (!el('installChooser').open) el('installChooser').showModal();
  };
  context.installLinkRequest = StoreUI.installLinkRequest;

  vm.createContext(context);
  return {
    html, css, context, elements, el, calls, pages, links, listeners,
    connUI, shared,
    modules: { ConnectionUI, CaptureUI, StoreUI, InputPad },
    run: code => vm.runInContext(code, context),
    navigate(nextHash) { context.location.hash = nextHash; context.showPage(); },
    get activePage() { return pages.find(p => p.classList.contains('on'))?.dataset.page; },
    scroll(y) { win.scrollY = y; listeners.scroll?.(); },
  };
}

module.exports = { workspaceFixture, html, css, ConnectionUI, CaptureUI, StoreUI, InputPad };
