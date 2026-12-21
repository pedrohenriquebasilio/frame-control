// Frame Control as a desktop app (macOS, Windows, Linux): starts ui/server.py on
// a free loopback port and shows it in a native window. The server does all the
// work over the `frame` SSH alias; this file only hosts it.
const { app, BrowserWindow, ClipboardItem, Menu, Notification, Tray, clipboard, dialog, ipcMain, nativeImage, screen, session, shell, systemPreferences } = require("electron");
const { execFile, spawn } = require("child_process");
const { promisify } = require("util");
const fs = require("fs");
const http = require("http");
const net = require("net");
const os = require("os");
const path = require("path");
const { SCHEME, parseInstallLink, linkFromArgv } = require("./install-link");
const updater = require("./updater");
const { createHealth, SURVIVE_MS } = require("./update-health");
const { preferenceStore, clampWindowBounds, MIN_WINDOW_BOUNDS } = require("./preferences");
const { createPathResolver } = require("./shell-path");
const { createLoginItem } = require("./login-item");
const { createMetaSignIn } = require("./meta-signin");
const { writeImageToClipboard } = require("./clipboard-image");

const run = promisify(execFile);

const IS_MAC = process.platform === "darwin";
const IS_WIN = process.platform === "win32";

// Packaged: <resources>/{ui,scripts,python}. Dev: the repo checkout.
const ROOT = app.isPackaged ? process.resourcesPath : path.join(__dirname, "..");
const TOOLS = path.join(ROOT, "tools");  // bundled adb and CA certificates
const SERVER = path.join(ROOT, "ui", "server.py");
const SCRIPTS = path.join(ROOT, "scripts");
const LOG_DIR = IS_MAC ? path.join(os.homedir(), "Library", "Logs", "Frame Control")
                       : path.join(app.getPath("userData"), "logs");
const LOG = path.join(LOG_DIR, "server.log");
const BG = "#0d1117";
const FRAME = process.env.FRAME_ALIAS || "frame";
const DISCORD_URL = "https://discord.gg/eq8VMhqGYw";  // permanent invite
const preferences = preferenceStore(path.join(app.getPath("userData"), "client-preferences.json"));
const loginItem = createLoginItem({ electronApp: app });
// Whether this version starts and keeps running after an update (app/update-health.js).
const health = createHealth({ file: path.join(app.getPath("userData"), "update-health.json"),
                              version: app.getVersion(), isNewer: updater.isNewer });
const rollbackCache = updater.rollbackCache(path.join(app.getPath("userData"), "rollback"));

let server = null;
let url = null;
let win = null;
let tray = null;
let quitting = false;
let python = null;

// Apps launched from Finder get PATH=/usr/bin:/bin:/usr/sbin:/sbin, which misses
// Homebrew's python3, rsync and adb (desktop launchers on Linux can be as bare).
// Packaged macOS/Linux builds skip login-shell probing when bundled Python and
// /usr/bin/ssh are already present; otherwise probe with non-interactive -lc (2 s).
const BUNDLED_PYTHON = path.join(ROOT, "python", ...(IS_WIN ? ["python.exe"] : ["bin", "python3"]));
const FAST_RUNTIME = { isPackaged: app.isPackaged, bundledPython: BUNDLED_PYTHON };
const pathResolver = createPathResolver({ run });
const resolvePath = () => pathResolver.startupPath(FAST_RUNTIME);
const loginPath = () => pathResolver.loginPath();

// The Windows build bundles Python; elsewhere use the system's python3 (3.8+).
// -I ignores PYTHON* variables and user site-packages, so a PYTHONHOME or
// PYTHONPATH set for another Python can't break the bundled one. That makes these
// flags stand in for PYTHONUNBUFFERED, PYTHONDONTWRITEBYTECODE (no __pycache__
// inside the signed app) and PYTHONUTF8.
const PY_FLAGS = ["-I", "-u", "-B", "-X", "utf8"];

async function findPython(env) {
  const names = IS_WIN ? ["python.exe", "python3.exe"] : ["python3"];
  // The packaged app bundles Python (app/build/fetch-deps.js); a checkout uses PATH.
  const candidates = [BUNDLED_PYTHON];
  for (const dir of env.PATH.split(path.delimiter)) {
    // The WindowsApps "python.exe" is a stub that opens the Microsoft Store.
    if (!dir || (IS_WIN && /\\WindowsApps\\?$/i.test(dir))) continue;
    for (const name of names) candidates.push(path.join(dir, name));
  }
  for (const p of candidates) {
    try {
      fs.accessSync(p, fs.constants.X_OK);
      // /usr/bin/python3 on macOS is a stub until the Command Line Tools are installed.
      await run(p, [...PY_FLAGS, "-c", "import http.server, sys; assert sys.version_info >= (3, 8)"],
                { timeout: 10000, env, windowsHide: true });
      return p;
    } catch {}
  }
  return null;
}

async function hasSsh(env) {
  try { await run("ssh", ["-V"], { timeout: 5000, env, windowsHide: true }); return true; } catch { return false; }
}

const PYTHON_HELP = app.isPackaged ? "The bundled Python is missing; reinstall Frame Control."
  : "Install Python 3.8 or later, then reopen the app.";
const SSH_HELP = IS_WIN
  ? "Turn on Windows' OpenSSH client: Settings → System → Optional features → Add a feature → OpenSSH Client."
  : "Install the OpenSSH client (e.g. sudo apt install openssh-client).";

function freePort() {
  return new Promise((resolve, reject) => {
    const s = net.createServer();
    s.once("error", reject);
    s.listen(0, "127.0.0.1", () => { const { port } = s.address(); s.close(() => resolve(port)); });
  });
}

// Ready once the port answers with our Server header.
function ping(target) {
  return new Promise((resolve) => {
    const req = http.get(target, { timeout: 1000 }, (res) => {
      res.resume();
      resolve(/^FrameControl/.test(res.headers.server || ""));
    });
    req.on("error", () => resolve(false));
    req.on("timeout", () => { req.destroy(); resolve(false); });
  });
}

async function startServer() {
  // The version, the time zone and whether this is a built app go to ui/frame_telemetry.py,
  // which sends nothing from a source checkout.
  // A pending update_health report (app/update-health.js) goes along for the server to send once.
  const report = health.pendingReport();
  const buildEnv = (PATH) => ({
    ...process.env, PATH, FRAME_CONTROL_APP: "1",
    ...(report ? { FRAME_CONTROL_UPDATE_HEALTH: JSON.stringify(report) } : {}),
    FRAME_CONTROL_VERSION: app.getVersion(), FRAME_CONTROL_LOG: LOG,
    FRAME_CONTROL_TIMEZONE: Intl.DateTimeFormat().resolvedOptions().timeZone || "",
    ...(app.isPackaged ? { FRAME_CONTROL_PACKAGED: "1" } : {}),
    ...(fs.existsSync(TOOLS) ? { FRAME_CONTROL_TOOLS: TOOLS } : {}),
  });
  let env = buildEnv(await resolvePath());
  python = await findPython(env);
  let sshOk = python ? await hasSsh(env) : false;
  if ((!python || !sshOk) && !IS_WIN && pathResolver.hasFastRuntime(FAST_RUNTIME)) {
    env = buildEnv(await loginPath());
    if (!python) python = await findPython(env);
    if (python && !sshOk) sshOk = await hasSsh(env);
  }
  if (!python) throw new Error(`Frame Control needs Python 3.8 or later. ${PYTHON_HELP}`);
  if (!sshOk) throw new Error(`Frame Control needs the ssh command. ${SSH_HELP}`);
  const port = await freePort();
  fs.mkdirSync(LOG_DIR, { recursive: true });
  const log = fs.openSync(LOG, "a");
  let child;
  try {
    fs.writeSync(log, `\n--- ${new Date().toISOString()} ${python} ${SERVER} --port ${port}\n`);
    // stdin stays open while the app runs; the server exits cleanly when it closes.
    child = spawn(python, [...PY_FLAGS, SERVER, "--port", String(port), "--exit-on-eof"],
                  { env, stdio: ["pipe", log, log], windowsHide: true });
  } finally {
    fs.closeSync(log);
  }
  child.stdin.on("error", () => {});
  server = child;
  let exited = null;
  child.once("error", (err) => {
    exited = err.message;
    if (server === child) { server = null; if (!quitting && url) serverDied(err.message); }
  });
  child.once("exit", (code, signal) => {
    exited = signal || code;
    if (server !== child) return;  // replaced by Restart Server
    server = null;
    if (!quitting && url) serverDied(exited);
  });

  const target = `http://127.0.0.1:${port}/`;
  for (let i = 0; i < 100; i++) {
    if (exited !== null) throw new Error(`The server exited (${exited}). See ${LOG}.`);
    if (await ping(target)) { url = target; serverStarted = Date.now(); return; }
    await new Promise((r) => setTimeout(r, 100));
  }
  if (server === child) server = null;
  endServer(child);
  throw new Error(`The server didn't start within 10 seconds. See ${LOG}.`);
}

// Closing stdin lets server.py close its SSH connections and exit (the only clean
// way on Windows); SIGTERM does the same elsewhere.
// Resolves once it has exited (or after 20 s), so a replacement can take the server
// lock: server.py allows one per user.
function endServer(child) {
  const gone = child.exitCode !== null || child.signalCode !== null ? Promise.resolve()
    : new Promise((resolve) => child.once("exit", resolve));
  try { child.stdin.end(); } catch {}
  if (!IS_WIN) child.kill("SIGTERM");
  // server.py ignores a second SIGTERM while it shuts down, so the fallback is a hard kill.
  setTimeout(() => { if (child.exitCode === null && child.signalCode === null) child.kill("SIGKILL"); }, 12000).unref();
  return Promise.race([gone, new Promise((resolve) => setTimeout(resolve, 20000).unref())]);
}

function stopServer() {
  if (server) endServer(server);
}

function errorPage(message, title = "Frame Control couldn't start") {
  const esc = (s) => s.replace(/[&<>]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;" }[c]));
  const html = `<!doctype html><meta charset="utf-8"><body style="margin:0;height:100vh;display:grid;
    place-items:center;background:${BG};color:#e6edf3;font:14px -apple-system,sans-serif">
    <div style="max-width:560px;padding:32px;line-height:1.5"><h2>${esc(title)}</h2>
    <p>${esc(message)}</p>
    <p><button onclick="this.disabled = true; frameApp.restartServer()" style="font:inherit;padding:6px 16px;
      border-radius:6px;border:1px solid #30363d;background:#21262d;color:inherit;cursor:pointer">Try Again</button>
    ${app.isPackaged ? `<button onclick="frameApp.update.rollback()" style="font:inherit;padding:6px 16px;margin-left:8px;
      border-radius:6px;border:1px solid #30363d;background:transparent;color:inherit;cursor:pointer">Roll Back to an Earlier Version…</button>` : ""}</p>
    <p style="color:#8b98a8">Frame → Restart Server does the same as Try Again.</p></div>`;
  return "data:text/html;charset=utf-8," + encodeURIComponent(html);
}

// A server that had been running starts again by itself (something stopped it: a
// signal, a crash). One that stops again within a minute shows the error instead,
// so a server that can't stay up doesn't restart forever.
let serverStarted = 0;
function serverDied(why) {
  url = null;
  if (!win) return;
  if (Date.now() - serverStarted > 60000) restartServer();
  else win.loadURL(errorPage(`Its server stopped unexpectedly (${why}). See ${LOG}.`, "Frame Control stopped"));
}

// Restarts that overlap share one: two could each start a server, and the one
// that lost the lock would leave the app pointing at nothing.
let restarting = null;
function restartServer() {
  if (!restarting) {
    restarting = (async () => {
      const old = server;
      server = null;
      url = null;
      if (old) await endServer(old);
      if (starting) await starting.catch(() => {});  // a start it cut short: then start afresh
      await load();
    })().finally(() => { restarting = null; });
  }
  return restarting;
}

// On macOS the page's sticky header becomes the title bar, clear of the traffic lights.
const CHROME_CSS = IS_MAC && `
  header { padding-left: 92px !important; -webkit-app-region: drag; user-select: none; }
  header a, header button, header input, header select, header .chip { -webkit-app-region: no-drag; }
`;

// Restart Server can start a new load while an older one is still waiting for
// its server; only the newest load may touch the window.
let loadGen = 0;
let starting = null;  // loads that overlap share one server start
async function load() {
  const gen = ++loadGen;
  try {
    if (!url) await (starting ||= startServer().finally(() => { starting = null; }));
    if (gen === loadGen && win) { await win.loadURL(url); pageLoaded(); firstRunCheck(); }
  } catch (e) {
    if (gen === loadGen && win) await win.loadURL(errorPage(e.message));
  }
}

// `ssh -G` prints the effective config. An alias nobody configured keeps its
// own name as HostName; setup always writes a HostName.
async function aliasConfigured(env) {
  try {
    const { stdout } = await run("ssh", ["-G", FRAME], { encoding: "utf8", timeout: 5000, env });
    return (stdout.match(/^hostname (.*)$/m) || [])[1] !== FRAME;
  } catch {
    return true;  // can't tell; don't nag
  }
}

function openSetupWizard(opts = {}) {
  const alias = opts.alias || activeAlias();
  const reason = opts.reason || "menu";
  if (win && !win.isDestroyed() && url && linkPage === win.webContents) {
    if (reason !== "first-run") {
      if (win.isMinimized()) win.restore();
      win.show();
      win.focus();
    }
    win.webContents.send("setup:open", { reason, alias });
    return true;
  }
  if (reason !== "first-run") setUpConnection(alias);
  return false;
}

let setupOffered = false;
async function firstRunCheck() {
  if (setupOffered || !url) return;  // not on the error page, and once per launch
  if (await aliasConfigured({ ...process.env, PATH: await resolvePath() })) return;
  if (!win || setupOffered) return;
  setupOffered = true;
  openSetupWizard({ reason: "first-run", alias: activeAlias() });
}

// IPC only from our own page in our own window.
function fromUi(e) {
  if (!win || e.sender !== win.webContents || !url || !e.senderFrame) return false;
  try {
    return new URL(e.senderFrame.url).origin === new URL(url).origin;
  } catch { return false; }
}

// The error page's Try Again button. The error page is the only data: page the window
// shows (`url` can still be set then: the server answered but the page failed to load).
ipcMain.handle("server:restart", (e) => {
  if (win && e.sender === win.webContents && e.senderFrame && e.senderFrame.url.startsWith("data:")) restartServer();
});
ipcMain.handle("clipboard:read", (e) => fromUi(e) ? clipboard.readText() : "");
// Text from the headset's clipboard onto this computer's.
ipcMain.handle("clipboard:write", (e, text) => {
  if (!fromUi(e) || typeof text !== "string") return false;
  clipboard.writeText(text);
  return true;
});
ipcMain.handle("preferences:read", (e) => fromUi(e) ? preferences.read() : {});
ipcMain.handle("preferences:write", (e, key, value) => fromUi(e) ? preferences.write(key, value) : false);
// A PNG or JPEG (a screenshot) onto the clipboard as an image.
ipcMain.handle("clipboard:writeImage", async (e, bytes) => {
  if (!fromUi(e) || !(bytes instanceof Uint8Array)) return false;
  await writeImageToClipboard({ clipboard, ClipboardItem, nativeImage }, bytes);
  return true;
});
ipcMain.handle("connection:setup", (e) => { if (fromUi(e)) setUpConnection(); });
ipcMain.on("keys:capture", (e, on) => { if (fromUi(e)) win.webContents.setIgnoreMenuShortcuts(on === true); });
ipcMain.handle("update:get", (e) => fromUi(e) ? publicUpdate() : null);
ipcMain.handle("update:check", (e) => fromUi(e) ? checkForUpdate({ manual: true }).then(publicUpdate) : null);
ipcMain.handle("update:install", (e) => { if (fromUi(e)) installUpdate(); });
// The Settings button, the bad-update banner, and the error page's Roll Back button.
ipcMain.handle("update:rollback", (e) => {
  const errorPageSender = win && e.sender === win.webContents && e.senderFrame && e.senderFrame.url.startsWith("data:");
  if (fromUi(e) || errorPageSender) rollBack();
});
// Voice input (ui/voice-input.js) asks before it listens. macOS asks the user the first
// time; Windows answers from its microphone privacy settings; Linux has no such check.
ipcMain.handle("voice:mic-access", async (e) => {
  if (!fromUi(e)) return false;
  if (process.platform !== "darwin" && process.platform !== "win32") return true;
  const status = systemPreferences.getMediaAccessStatus("microphone");
  if (process.platform === "win32") return status !== "denied";  // the page reports anything else getUserMedia hits
  if (status === "not-determined") return systemPreferences.askForMediaAccess("microphone");
  return status === "granted";
});

// Closing the OBS helper's control pipe lets it stop SSH on every platform,
// including Windows where SIGTERM
// terminates Python without running its cleanup block.
const OBS_SCRIPT = path.join(SCRIPTS, "obs-headset-source.py");
const { createObsSource } = require("./obs-source");
const obsSource = createObsSource({
  spawn,
  supported: true,
  prepare: async alias => {
    if (!fs.existsSync(OBS_SCRIPT)) throw new Error("The OBS helper is missing; reinstall Frame Control.");
    const env = { ...process.env, PATH: await resolvePath() };
    const executable = python || await findPython(env);
    if (!executable) throw new Error(PYTHON_HELP);
    const { status, data } = await getApi("/api/connection/route");
    if (status !== 200) throw new Error(data.error || "Could not determine the headset's SSH route.");
    if (quitting || alias !== activeAlias() || data.alias !== alias) {
      throw new Error("The selected headset changed; try again.");
    }
    const sshOptions = Array.isArray(data.sshOptions) ? data.sshOptions : [];
    return { executable, args: [...PY_FLAGS, OBS_SCRIPT], env, sshOptions };
  },
  onState: state => {
    if (win && !win.isDestroyed()) win.webContents.send("obs:state", state);
  },
});
const publicObs = () => obsSource.status();
const stopObs = () => obsSource.stop();
ipcMain.handle("obs:status", e => fromUi(e) ? publicObs() : null);
ipcMain.handle("obs:start", (e, port, receiver, transport, key) =>
  fromUi(e) ? obsSource.start(activeAlias(), port, receiver, transport, key) : null);
ipcMain.handle("obs:stop", e => fromUi(e) ? stopObs() : null);
const canPreviewObs = e => fromUi(e) && publicObs().alias === activeAlias();
ipcMain.handle("obs:preview-open", e => canPreviewObs(e) ? obsSource.openPreview() : null);
ipcMain.handle("obs:preview-frame", (e, id) => canPreviewObs(e) ? obsSource.nextFrame(id) : null);
ipcMain.handle("obs:preview-close", (e, id) => { if (fromUi(e)) obsSource.closePreview(id); });

// The page reports the headsets it knows (the server's Devices tab), so the Frame
// menu can switch between them. Only plain names and ids go into the menu.
const ALIAS_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/;
let devices = [];
ipcMain.on("devices:changed", (e, list) => {
  if (!fromUi(e) || !Array.isArray(list)) return;
  const next = list.slice(0, 20).filter(d => d && typeof d.id === "string" && ALIAS_RE.test(d.alias || ""))
    .map(d => ({ id: d.id.slice(0, 80), name: String(d.name || d.alias).slice(0, 60), alias: d.alias, active: !!d.active }));
  if (JSON.stringify(next) === JSON.stringify(devices)) return;
  devices = next;
  if (obsSource.status().alias && obsSource.status().alias !== activeAlias()) stopObs();
  buildMenu();
});
const activeAlias = () => (devices.find(d => d.active) || {}).alias || FRAME;

// SSH through the server, so it goes to the headset and address the app is using
// (with its own pinned identity), and refuses when there's none.
function openSsh() {
  if (!url) return dialog.showErrorBox("Couldn't open SSH", "Frame Control's server isn't running.");
  const body = JSON.stringify({ what: "terminal" });
  const req = http.request(new URL("/api/open", url), {
    method: "POST", timeout: 15000,
    headers: { "Content-Type": "application/json", "X-Frame-UI": process.env.FRAME_UI_KEY || "1", "Content-Length": Buffer.byteLength(body) },
  }, (res) => {
    let data = "";
    res.on("data", (c) => { data += c; });
    res.on("end", () => {
      if (res.statusCode === 200) return;
      let why = `HTTP ${res.statusCode}`;
      try { why = JSON.parse(data).error || why; } catch {}
      dialog.showErrorBox("Couldn't open SSH", why);
    });
  });
  req.on("error", (e) => dialog.showErrorBox("Couldn't open SSH", e.message));
  req.on("timeout", () => req.destroy(new Error("the server didn't answer")));
  req.end(body);
}
function showPage(hash) {
  if (win && url) win.webContents.executeJavaScript(`location.hash = ${JSON.stringify(hash)}`).catch(() => {});
}
function showDevices() { showPage("devices"); }

ipcMain.handle("comfort:notify", (e, message) => {
  if (!fromUi(e) || typeof message !== "string" || message.length > 500) throw new Error("Invalid notification");
  if (!Notification.isSupported()) throw new Error("System notifications are unavailable");
  return new Promise((resolve, reject) => {
    const notification = new Notification({title: "Frame Control", body: message});
    const timer = setTimeout(() => reject(new Error("Notification delivery was not confirmed. Check system notification settings.")), 5000);
    notification.once("show", () => { clearTimeout(timer); resolve(true); });
    notification.once("failed", (_event, error) => {
      clearTimeout(timer);
      reject(new Error("Notification delivery failed. Check system notification settings: " + error));
    });
    notification.show();
  });
});

// ---- Sign in with Meta (app/meta-signin.js, docs/meta-library.md) ----
// The token goes from the sign-in window's own session straight to the server's
// connect path; the page asks for it and only hears the server's answer.
function getApi(apiPath, timeout = 15000) {
  return new Promise((resolve, reject) => {
    if (!url) return reject(new Error("Frame Control's server isn't running."));
    const req = http.request(new URL(apiPath, url), {
      method: "GET", timeout,
      headers: { "X-Frame-UI": process.env.FRAME_UI_KEY || "1" },
    }, (res) => {
      let text = "";
      res.setEncoding("utf8");
      res.on("data", (c) => { text += c; });
      res.on("end", () => {
        let parsed = {};
        try { parsed = JSON.parse(text); } catch {}
        resolve({ status: res.statusCode, data: parsed });
      });
    });
    req.on("error", reject);
    req.on("timeout", () => req.destroy(new Error("the server didn't answer")));
    req.end();
  });
}

function postApi(apiPath, body) {
  return new Promise((resolve, reject) => {
    if (!url) return reject(new Error("Frame Control's server isn't running."));
    const data = JSON.stringify(body);
    const req = http.request(new URL(apiPath, url), {
      method: "POST", timeout: 60000,
      headers: { "Content-Type": "application/json", "X-Frame-UI": process.env.FRAME_UI_KEY || "1",
                 "Content-Length": Buffer.byteLength(data) },
    }, (res) => {
      let text = "";
      res.setEncoding("utf8");
      res.on("data", (c) => { text += c; });
      res.on("end", () => {
        let parsed = {};
        try { parsed = JSON.parse(text); } catch {}
        resolve({ status: res.statusCode, data: parsed });
      });
    });
    req.on("error", reject);
    req.on("timeout", () => req.destroy(new Error("the server didn't answer")));
    req.end(data);
  });
}

let metaSignIn = null;
const meta = () => (metaSignIn ||= createMetaSignIn({
  BrowserWindow, session, shell, parent: () => win,
  // The page only offers sign-in after its "I understand" box is ticked (checked again below).
  connect: (token, attempt) => postApi("/api/meta", { action: "connect", token, acknowledged: true, attempt }),
  cancel: (attempt) => postApi("/api/meta", { action: "cancel-signin", attempt }),
}));
ipcMain.handle("meta:signin", (e, acknowledged) => {
  if (!fromUi(e)) return null;
  if (acknowledged !== true) return { ok: false, error: "My Meta library is experimental: tick that you understand the warning first." };
  return meta().signIn();
});
ipcMain.handle("meta:signout", (e) => fromUi(e) ? meta().signOut() : false);

// frame-control://install links from websites (docs/web-install.md). They can
// arrive before the window or server exists (macOS open-url on a cold launch),
// so they wait here until the page asks for them. The page checks the link with
// the server and installs nothing until the user confirms in its dialog.
const pendingLinks = [];
let linkPage = null;  // the webContents whose current page is listening

function openInstallLink(raw) {
  const req = parseInstallLink(raw);
  if (!req) {
    app.whenReady().then(() => dialog.showErrorBox("Frame Control can't use this link",
      "Install links look like frame-control://install?manifest=https://… or frame-control://install?url=https://…"));
    return;
  }
  pendingLinks.push(req);
  if (pendingLinks.length > 5) pendingLinks.shift();  // a page opening links in a loop
  deliverLinks();
  if (win) { if (win.isMinimized()) win.restore(); win.focus(); }
}

function deliverLinks() {
  if (!win || !linkPage || linkPage !== win.webContents) return;
  while (pendingLinks.length) win.webContents.send("install-link", pendingLinks.shift());
}

ipcMain.on("install-link:ready", (e) => {
  if (!fromUi(e)) return;
  linkPage = e.sender;
  deliverLinks();
});

// ---- updates (app/updater.js, docs/releasing.md) ----
// Checked shortly after launch and every few hours; the page shows a banner and
// the Update button calls installUpdate.
const UPDATE_EVERY = 6 * 3600 * 1000;
const update = { status: "idle", current: app.getVersion(), latest: null, error: null, progress: 0, how: null,
                 // Rolling back (rollBack): why it's offered (withdrawn, crash-loop, or null
                 // for the Settings button), where to, and how it's going.
                 rollback: { reason: null, to: null, status: "idle", target: null, error: null } };

function publicUpdate() {
  const r = update.latest, rb = update.rollback;
  return { status: update.status, current: update.current, error: update.error, progress: update.progress,
           latest: r && { version: r.version, notes: r.notes, page: r.page },
           canInstall: !!update.how && update.how.method !== "manual", why: update.how && update.how.why,
           rollback: { reason: rb.reason, status: rb.status, error: rb.error,
                       // The version a rollback would most likely install, for the button's label.
                       version: (rb.target && rb.target.version) || rb.to || health.previous(),
                       available: app.isPackaged } };
}

function howToUpdate() {
  return updater.updateMethod({ platform: process.platform, isPackaged: app.isPackaged,
                                execPath: process.execPath, env: process.env,
                                exists: fs.existsSync, writable: updater.writable });
}

function setRollback(fields) {
  Object.assign(update.rollback, fields);
  setUpdate({});
}

function setUpdate(fields) {
  Object.assign(update, fields);
  if (win && linkPage === win.webContents) win.webContents.send("update:state", publicUpdate());
}

async function checkForUpdate({ manual = false } = {}) {
  if (["checking", "downloading", "ready"].includes(update.status)) return;
  setUpdate({ status: "checking", error: null });
  try {
    const latest = await updater.latestRelease();
    const how = howToUpdate();
    // A withdrawn release is never offered; one rolled back from waits for something newer,
    // unless the user asks (Check for Updates…).
    const offered = updater.isNewer(latest.version, update.current) && !latest.withdrawn
      && (manual || !health.skipped().includes(latest.version));
    await checkWithdrawn();
    if (offered) {
      setUpdate({ status: "available", latest, how });
      if (manual) offerUpdateDialog();
    } else {
      setUpdate({ status: "none", latest, how });
      if (manual) dialog.showMessageBox(win, { type: "info", message: "Frame Control is up to date",
                                               detail: `You have ${update.current}, the newest version.` });
    }
  } catch (e) {
    // A failed check: nothing to install, and never an older release kept from before.
    setUpdate({ status: "check-failed", error: e.message, latest: null });
    if (manual) dialog.showMessageBox(win, { type: "warning", message: "Couldn't check for updates", detail: e.message });
  }
}

// A dialog over the window when there is one (it may be hidden in the tray, or not made yet).
const ask = (opts) => (win && win.isVisible() ? dialog.showMessageBox(win, opts) : dialog.showMessageBox(opts));

// Whether this version has been withdrawn (scripts/withdraw-release.py): then the banner
// offers the rollback. A failed check changes nothing.
async function checkWithdrawn() {
  if (!app.isPackaged) return;
  try {
    const w = await updater.withdrawal(update.current);
    // A crash loop keeps its reason, but the withdrawal's rollback_to still picks the target.
    if (w) setRollback({ to: w.rollbackTo, ...(update.rollback.reason === "crash-loop" ? {} : { reason: "withdrawn" }) });
  } catch {}
}

// Installs an older published release (app/updater.js rollbackTarget): the one a withdrawal
// names, else the version this copy updated from, else the newest older one. Asks first,
// unless the user already chose it in the crash-loop dialog.
async function rollBack({ confirmed = false } = {}) {
  const rb = update.rollback;
  if (["finding", "downloading", "ready"].includes(rb.status) || ["downloading", "ready"].includes(update.status)) return;
  const how = howToUpdate();
  setRollback({ status: "finding", error: null });
  // The crash-loop dialog comes before the first update check: ask now whether this version
  // was withdrawn, so its rollback_to is the target.
  if (!rb.to) await checkWithdrawn();
  let target;
  try {
    const name = updater.assetName(process.platform, process.arch, how.method);
    target = await updater.rollbackTarget({ current: update.current, rollbackTo: rb.to, previous: health.previous(),
                                            cached: (v) => name && rollbackCache.entry(v, name) });
  } catch (e) {
    setRollback({ status: "error", error: e.message });
    ask({ type: "warning", message: "Couldn't find a version to roll back to", detail: e.message });
    return;
  }
  const manual = how.method === "manual";
  if (!confirmed || manual) {
    const { response } = await ask({
      type: "question", message: `Roll back to Frame Control ${target.version}?`,
      detail: `You have ${update.current}. ` + (manual
        ? `This copy can't replace itself (${how.why}), so the release page opens: install ${target.version} from there.`
        : `It's checked like an update, installed, and the app restarts. ${update.current} won't be offered again until a newer version is out.`),
      buttons: [manual ? "Open Release Page" : "Roll Back and Restart", "Cancel"], defaultId: 0, cancelId: 1,
    });
    if (response !== 0) { setRollback({ status: "idle", target }); return; }
  }
  if (manual) { setRollback({ status: "idle", target }); shell.openExternal(target.page); return; }
  setRollback({ status: "downloading", target });
  setUpdate({ progress: 0 });
  try {
    const start = await updater.prepare(target, how, (done, total) => { if (total) setUpdate({ progress: done / total }); },
                                        update.current, { rollback: true, cache: rollbackCache });
    health.skip(update.current);
    setRollback({ status: "ready" });
    start();
    quitting = true;
    app.quit();
  } catch (e) {
    setRollback({ status: "error", error: e.message });
    ask({ type: "warning", message: `Couldn't roll back to ${target.version}`,
                                 detail: `${e.message}\n\nYou can install it by hand from ${target.page}` });
  }
}

// The page loaded: this start reached the UI. Five minutes later it has survived.
let survivalTimer = null;
function pageLoaded() {
  health.uiReached();
  if (!survivalTimer) survivalTimer = setTimeout(() => health.survived(), SURVIVE_MS);
  if (survivalTimer.unref) survivalTimer.unref();
}

// Two bad starts in a row of this version: offer the rollback before the page has to work.
async function offerCrashLoopRollback(badLaunches) {
  setRollback({ reason: "crash-loop" });
  const previous = health.previous();
  const { response } = await ask({
    type: "warning", message: `Frame Control ${update.current} didn't start properly the last ${badLaunches} times`,
    detail: `Roll back to an earlier version${previous ? ` (you had ${previous} before)` : ""}? `
      + `The next step shows which version, and ${update.current} won't be offered again until a newer version is out.`,
    buttons: ["Roll Back…", "Keep This Version"], defaultId: 0, cancelId: 1,
  });
  // The confirmation names the exact target: a withdrawal's rollback_to can differ from `previous`.
  if (response === 0) rollBack();
}

async function offerUpdateDialog() {
  const r = update.latest;
  const { response } = await dialog.showMessageBox(win, {
    type: "info", message: `Frame Control ${r.version} is available`,
    detail: `You have ${update.current}.` + (update.how.method === "manual" ? ` Download it from the release page (${update.how.why}).` : ""),
    buttons: [update.how.method === "manual" ? "Open Release Page" : "Update and Restart", "Later"], defaultId: 0, cancelId: 1,
  });
  if (response === 0) installUpdate();
}

async function installUpdate() {
  // "error" here only ever means an install failed, so trying again is safe.
  if (update.status !== "available" && update.status !== "error") return;
  // Never while a rollback is under way: both would replace the same install.
  if (["finding", "downloading", "ready"].includes(update.rollback.status)) return;
  if (!update.latest || !updater.isNewer(update.latest.version, update.current)) return;
  if (!update.how || update.how.method === "manual") { shell.openExternal(update.latest.page); return; }
  setUpdate({ status: "downloading", progress: 0, error: null });
  try {
    const start = await updater.prepare(update.latest, update.how,
      (done, total) => { if (total) setUpdate({ progress: done / total }); }, update.current, { cache: rollbackCache });
    setUpdate({ status: "ready", progress: 1 });
    start();
    quitting = true;
    app.quit();
  } catch (e) {
    setUpdate({ status: "error", error: e.message });
  }
}

function scheduleUpdateChecks() {
  if (process.env.FRAME_CONTROL_NO_UPDATE_CHECK === "1") return;
  setTimeout(checkForUpdate, 8000);
  setInterval(checkForUpdate, UPDATE_EVERY).unref();
}

function registerScheme() {
  // A checkout runs as `electron .`, so the OS must be told the script too.
  // (macOS takes the scheme from Info.plist, which only the built app has.)
  if (process.defaultApp) {
    if (process.argv.length >= 2) app.setAsDefaultProtocolClient(SCHEME, process.execPath, [path.resolve(process.argv[1])]);
  } else {
    app.setAsDefaultProtocolClient(SCHEME);
  }
}

function showWindow() {
  if (!win) return createWindow(true);
  if (win.isMinimized()) win.restore();
  win.show();
  win.focus();
}

function ensureTray() {
  if (tray) return true;
  try {
    const icon = nativeImage.createFromPath(path.join(__dirname, "build", "icon.png"));
    if (icon.isEmpty()) return false;
    tray = new Tray(icon);
    // Some Linux desktops accept the Tray object but expose no status icon.
    // Keep a visible login window rather than hiding the only way back in.
    if (process.platform === "linux") {
      const bounds = tray.getBounds();
      if (!bounds.width || !bounds.height) { tray.destroy(); tray = null; return false; }
    }
    tray.setToolTip("Frame Control");
    tray.on("click", showWindow);
    updateTrayMenu();
    return true;
  } catch {
    if (tray) { try { tray.destroy(); } catch {} tray = null; }
    return false;
  }
}

function updateTrayMenu() {
  if (!tray) return;
  tray.setContextMenu(Menu.buildFromTemplate([
    { label: "Open Frame Control", click: showWindow },
    { label: "Open at Login", type: "checkbox", checked: loginItem.enabled(), click: toggleLoginItem },
    { type: "separator" },
    { label: "Quit Frame Control", click: () => app.quit() },
  ]));
}

function toggleLoginItem() {
  try {
    const on = loginItem.set(!loginItem.enabled());
    if (on) ensureTray();
    else if (tray) { tray.destroy(); tray = null; }
    buildMenu();
    updateTrayMenu();
  } catch (err) {
    dialog.showErrorBox("Open at Login", String(err.message || err));
    buildMenu();
    updateTrayMenu();
  }
}

function createWindow(showOnReady = !process.argv.includes("--hidden") || !tray) {
  const initialBounds = clampWindowBounds(
    preferences.readWindowBounds(),
    screen.getAllDisplays(),
    screen.getPrimaryDisplay(),
  );
  win = new BrowserWindow({
    ...initialBounds, minWidth: MIN_WINDOW_BOUNDS.width, minHeight: MIN_WINDOW_BOUNDS.height,
    title: "Frame Control", backgroundColor: BG, show: false,
    ...(IS_MAC ? { titleBarStyle: "hiddenInset", trafficLightPosition: { x: 18, y: 26 } }
               : { icon: path.join(__dirname, "build", "icon.png") }),
    webPreferences: { contextIsolation: true, nodeIntegration: false, sandbox: true, backgroundThrottling: false,
                      preload: path.join(__dirname, "preload.js") },
  });
  let boundsTimer = null;
  let lastNormalBounds = null;
  const captureBounds = () => {
    if (!win || win.isDestroyed() || win.isMinimized()) return;
    if (!win.isMaximized() && !win.isFullScreen()) lastNormalBounds = win.getBounds();
    else if (!lastNormalBounds && typeof win.getNormalBounds === "function") lastNormalBounds = win.getNormalBounds();
  };
  const saveBounds = () => {
    if (boundsTimer) { clearTimeout(boundsTimer); boundsTimer = null; }
    captureBounds();
    if (!lastNormalBounds) return;
    try { preferences.writeWindowBounds(lastNormalBounds); } catch {}
  };
  const scheduleSaveBounds = () => {
    captureBounds();
    if (boundsTimer) clearTimeout(boundsTimer);
    boundsTimer = setTimeout(saveBounds, 250);
  };
  win.on("resize", scheduleSaveBounds);
  win.on("move", scheduleSaveBounds);
  win.once("ready-to-show", () => { if (showOnReady) win.show(); });
  win.on("close", (event) => {
    saveBounds();
    if (!quitting && tray && loginItem.enabled()) { event.preventDefault(); win.hide(); }
  });
  if (CHROME_CSS) win.webContents.on("did-finish-load", () => win.webContents.insertCSS(CHROME_CSS));
  // External links open in the default browser; the app never navigates away.
  win.webContents.setWindowOpenHandler(({ url: target }) => {
    if (/^https?:\/\//.test(target)) shell.openExternal(target);
    // Only per-game settings and the current layout. Never pass arbitrary Steam commands.
    if (/^steam:\/\/(?:gameproperties\/[1-9]\d{0,9}|currentcontrollerconfig\/[1-9]\d{0,9}\/)$/.test(target))
      shell.openExternal(target).catch(() => {});  // the guide also shows the manual route
    return { action: "deny" };
  });
  win.webContents.on("will-navigate", (e, target) => {
    try {
      if (!url || new URL(target).origin !== new URL(url).origin) e.preventDefault();
    } catch {
      e.preventDefault();
    }
  });
  // A reload or a new page must ask for links again before it gets any.
  win.webContents.on("did-start-loading", () => { linkPage = null; });
  win.on("closed", () => {
    if (boundsTimer) { clearTimeout(boundsTimer); boundsTimer = null; }
    win = null; linkPage = null;
  });
  load();
}

// Opens a terminal window (Terminal, a Linux terminal emulator or a console) via
// ui/frame_host.py, which the server uses too: setup and power actions ask for the
// Developer Mode password there.
async function runInTerminal(argv) {
  try {
    const env = { ...process.env, PATH: await resolvePath() };
    const py = python || await findPython(env);
    if (!py) throw new Error(`Python 3.8 or later is needed. ${PYTHON_HELP}`);
    await run(py, [...PY_FLAGS, path.join(ROOT, "ui", "frame_host.py"), "terminal", "--", ...argv],
              { env, timeout: 15000, windowsHide: true });
  } catch (err) {
    dialog.showErrorBox("Couldn't open a terminal", String((err.stderr || err.message || err)).trim());
  }
}

// Set Up Connection for the headset in use (or another alias, from the Devices tab).
async function setUpConnection(name = activeAlias()) {
  if (!ALIAS_RE.test(name)) return;
  const py = python || await findPython({ ...process.env, PATH: await resolvePath() });
  // --alias, since a new console on Windows (and some Linux terminals) doesn't get our environment.
  return runInTerminal([py || "python3", ...PY_FLAGS, path.join(ROOT, "ui", "frame_connect.py"), "--alias", name]);
}

function buildMenu() {
  const template = [
    ...(IS_MAC ? [{ label: app.name, submenu: [
      { role: "about" }, { label: "Check for Updates…", click: () => checkForUpdate({ manual: true }) },
      { type: "separator" }, { role: "services" }, { type: "separator" },
      { role: "hide" }, { role: "hideOthers" }, { role: "unhide" }, { type: "separator" }, { role: "quit" },
    ] }] : []),
    { role: "fileMenu" },
    { role: "editMenu" },
    {
      label: "Frame",
      submenu: [
        { label: "Set Up Connection…", click: () => openSetupWizard({ reason: "menu", alias: activeAlias() }) },
        { label: "Open at Login", type: "checkbox", checked: loginItem.enabled(),
          enabled: app.isPackaged, click: toggleLoginItem },
        { label: IS_MAC ? "Open SSH in Terminal" : "Open SSH in a Terminal", click: openSsh },
        { type: "separator" },
        ...(devices.length > 1 ? [{
          label: "Headset",
          submenu: devices.map(d => ({ label: d.name, type: "radio", checked: d.active,
                                       click: () => { if (win) win.webContents.send("use-device", d.id); } })),
        }] : []),
        { label: "Devices…", accelerator: "CmdOrCtrl+Shift+D", click: showDevices },
        { type: "separator" },
        { label: "Open in Browser", click: () => url && shell.openExternal(url) },
        { label: "Restart Server", click: () => win ? restartServer() : createWindow() },
        { label: "Show Server Log", click: () => shell.openPath(fs.existsSync(LOG) ? LOG : LOG_DIR) },
        ...(IS_WIN ? [] : [{ label: "Reveal Helper Scripts", click: () => shell.openPath(SCRIPTS) }]),
      ],
    },
    {
      label: "View",
      submenu: [
        { label: "Apps", accelerator: "CmdOrCtrl+1", click: () => showPage("apps") },
        { label: "Games", accelerator: "CmdOrCtrl+2", click: () => showPage("games") },
        { label: "Tools", accelerator: "CmdOrCtrl+3", click: () => showPage("tools") },
        { label: "Settings", accelerator: "CmdOrCtrl+4", click: () => showPage("settings") },
        { type: "separator" },
        { role: "reload" }, { role: "forceReload" }, { role: "toggleDevTools" },
        { type: "separator" },
        { role: "resetZoom" }, { role: "zoomIn" }, { role: "zoomOut" },
        { type: "separator" }, { role: "togglefullscreen" },
      ],
    },
    ...(IS_MAC ? [{ role: "windowMenu" }] : []),
    {
      role: "help",
      submenu: [
        ...(IS_MAC ? [] : [{ label: "Check for Updates…", click: () => checkForUpdate({ manual: true }) }]),
        { label: "Report a Problem…", click: () => {
          if (win && url && linkPage === win.webContents) win.webContents.send("report:open");
          else shell.openExternal("https://framecontrol.fun/feedback/");  // the page isn't up
        } },
        { label: "Release Notes", click: () => shell.openExternal(updater.RELEASES) },
        { label: "Join the Discord", click: () => shell.openExternal(DISCORD_URL) },
        { label: "Project on GitHub", click: () => shell.openExternal("https://github.com/saphid/frame-control") },
      ],
    },
  ];
  Menu.setApplicationMenu(Menu.buildFromTemplate(template));
}

if (!app.requestSingleInstanceLock()) {
  app.quit();
} else {
  // macOS delivers install links here, even before the app is ready.
  app.on("open-url", (e, link) => { e.preventDefault(); openInstallLink(link); });
  // Windows and Linux start a second instance with the link as an argument.
  app.on("second-instance", (_e, argv) => {
    if (!argv.includes("--hidden")) showWindow();
    const link = linkFromArgv(argv);
    if (link) openInstallLink(link);
  });
  const firstLink = IS_MAC ? null : linkFromArgv(process.argv);
  if (firstLink) openInstallLink(firstLink);
  // Only the copy holding the lock counts as a start.
  const launch = health.launched();
  app.whenReady().then(() => {
    registerScheme();
    if (loginItem.enabled()) ensureTray();
    buildMenu();
    createWindow();
    scheduleUpdateChecks();
    if (launch.crashLoop && app.isPackaged) offerCrashLoopRollback(launch.badLaunches);
  });
  app.on("activate", showWindow);
  app.on("window-all-closed", () => app.quit());
  let obsQuitWaiting = false;
  let obsQuitReady = false;
  app.on("before-quit", (event) => {
    quitting = true;
    health.quitCleanly();
    stopServer();
    if (!obsSource.child || obsQuitReady) { stopObs(); return; }
    event.preventDefault();
    if (obsQuitWaiting) return;
    obsQuitWaiting = true;
    const child = obsSource.child;
    let timer;
    child.once("close", () => {
      clearTimeout(timer);
      obsQuitReady = true;
      app.quit();
    });
    stopObs();
    timer = setTimeout(() => {
      if (child.exitCode === null) {
        if (IS_WIN) {
          // Only the helper and its SSH child: never enumerate unrelated SSH jobs.
          spawn("taskkill", ["/PID", String(child.pid), "/T", "/F"],
                { stdio: "ignore", windowsHide: true, detached: true }).unref();
        } else child.kill("SIGKILL");
      }
      obsQuitReady = true;
      app.quit();
    }, 8000);
  });
  process.on("exit", () => { stopObs(); stopServer(); });
}
