(() => {
  const check = $("launcherCheck"), rows = $("launcherRows"), status = $("launcherStatus");
  let generation = 0;

  function reset() {
    generation++;
    rows.replaceChildren();
    status.textContent = "";
    check.disabled = false;
  }

  function render(row, device, pages) {
    const item = document.createElement("div");
    item.className = "item";
    const info = document.createElement("div");
    info.className = "grow";
    info.style.overflowWrap = "anywhere";
    item.append(info);
    const line = (style, text) => {
      const el = document.createElement("div");
      el.className = style;
      el.textContent = text;
      info.append(el);
    };
    line("t", row.name || row.file);
    if (row.name) line("s", row.file);
    if (row.problem) line("sub", row.problem);
    else {
      const state = value => value == null ? "unknown" : value ? "listed" : "absent";
      line("sub", `VR scan · ${state(row.vr)}   /   KDE · ${state(row.kde)}`);
      if (row.updated) line("sub", "Shortcut updated. Undo keeps the changes.");
    }
    if (row.action) {
      const button = document.createElement("button");
      button.className = "small";
      button.textContent = row.action === "undo" ? "Undo" : "Hide in VR";
      button.setAttribute("aria-label", `${button.textContent} · ${row.file}`);
      button.onclick = () => load(device, row, pages);
      item.append(button);
    }
    rows.append(item);
  }

  async function load(device, row, pages = []) {
    if (device !== window.connDevice) return reset();
    const current = ++generation;
    check.disabled = true;
    rows.replaceChildren();
    status.textContent = row ? "Updating shortcut and checking both menus…" : "Checking Steam and KDE…";
    let message = "";
    try {
      if (row) {
        const {action, file, revision} = row;
        const result = await api("/api/launcher", {action, file, revision}, device);
        if (current !== generation) return;
        message = result.message;
      }
      const result = await api("/api/launcher", {action: "list", after: pages[pages.length - 1]}, device);
      if (current !== generation) return;
      if (device !== window.connDevice) return reset();
      if (pages.length || result.next) {
        const nav = document.createElement("div");
        nav.className = "row";
        const button = (text, target) => {
          const b = document.createElement("button");
          b.className = "small";
          b.textContent = text;
          b.onclick = () => load(device, null, target);
          nav.append(b);
        };
        if (pages.length) button("Previous shortcuts", pages.slice(0, -1));
        nav.append(`Page ${pages.length + 1}`);
        if (result.next) button("Next shortcuts", [...pages, result.next]);
        rows.append(nav);
      }
      result.rows.forEach(entry => render(entry, device, pages));
      status.textContent = message || (result.rows.length
        ? "Only shortcuts listed in both menus can be hidden. Reopen the VR picker after a change."
        : pages.length || result.next ? "No supported shortcuts on this page."
        : "No supported personal shortcuts in ~/.local/share/applications.");
    } catch (error) {
      if (current === generation) status.textContent = [message, error.message].filter(Boolean).join(" ");
    } finally {
      if (current === generation) check.disabled = false;
    }
  }

  check.onclick = () => load(window.connDevice);
  window.frameLauncher = {reset};
})();
