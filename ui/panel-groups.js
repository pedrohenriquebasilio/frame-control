// The companion can ask for one dashboard panel at a time. Selecting a group
// only refreshes the choices. Never cycle focus through a user's windows.
function renderPanelGroups({panels, groups}, selected, {list, esc, request, select, showRow}) {
  const name = Object.hasOwn(groups, selected) ? selected : "";
  const byKey = new Map(panels.map(p => [p.key, p]));
  const members = groups[name] || [];
  const available = members.filter(key => byKey.has(key)).length;
  const options = Object.keys(groups).map(n =>
    `<option value="${esc(n)}"${name === n ? " selected" : ""}>${esc(n)}</option>`).join("");
  const source = key => key === "valve.steam.gamepadui.main" ? "Steam dashboard"
    : key.endsWith(".0") ? "Shared Gamescope desktop" : "App " + key.split(".").pop();
  const rows = members.map(key => {
    const panel = byKey.get(key);
    return `<div class="item"><div class="grow"><div class="t">${esc(panel?.title || source(key))}</div>
      <div class="sub">${panel ? esc(source(key)) : "Missing · Open the source and refresh"}</div></div>
      <button class="small action" data-reopen="${esc(key)}" ${panel?.revision ? "" : "disabled"}>Reopen</button></div>`;
  }).join("");
  list.innerHTML = `<div class="row panel-toolbar">
    <select aria-label="Panel group"><option value="">All open panels</option>${options}</select>
    ${name ? '<button class="small danger" data-delete>Delete group</button>' :
      '<button class="small" data-new>New group</button>'}</div>
    <div role="status" class="sub"></div>
    ${name ? `<p class="sub">${available} of ${members.length} available. Check the current panel before reopening it.</p>${rows}`
      : panels.map(showRow).join("") || '<div class="sub">No open panels.</div>'}`;

  const status = list.querySelector('[role="status"]');
  list.querySelector("select").onchange = e => select(e.target.value);
  async function submit(button, body, next) {
    button.disabled = true;
    status.textContent = "";
    try {
      const result = await request(body);
      if (!button.isConnected) return;
      if (next !== undefined) return select(next);
      status.textContent = result.message;
    } catch (e) {
      if (!e.stale) status.textContent = e.message;
    } finally {
      button.disabled = false;
    }
  }
  if (name) {
    list.querySelector("[data-delete]").onclick = e => {
      if (confirm("Delete this group? Its panels will stay open.")) {
        return submit(e.currentTarget, {action: "deleteGroup", name}, "");
      }
    };
    for (const button of list.querySelectorAll("[data-reopen]")) {
      const key = button.dataset.reopen;
      button.onclick = () => submit(button, {action: "reopen", name, key, revision: byKey.get(key).revision});
    }
    return;
  }

  const create = list.querySelector("[data-new]");
  const choices = panels.filter(p => p.revision);
  if (!choices.length) {
    create.disabled = true;
    status.textContent = "Open a Steam or Gamescope panel to save a group.";
  }
  create.onclick = () => {
    list.innerHTML = `<form>
      <div class="row panel-toolbar"><input type="text" placeholder="Group name" aria-label="Group name" maxlength="48" required>
        <button class="small action" type="submit" disabled>Save group</button>
        <button class="small" type="button">Cancel</button></div>
      <p class="sub">Choose Steam or Gamescope panels. Only the group name and panel IDs are saved on this computer.</p>
      ${choices.map(p => `<label class="item"><input type="checkbox" value="${esc(p.key)}">
        <span class="grow"><span class="t">${esc(p.title)}</span><br><span class="sub">${esc(source(p.key))}</span></span></label>`).join("")}
      </form>`;
    const form = list.querySelector("form");
    form.prepend(status);
    const input = form.querySelector('input[type="text"]');
    const save = form.querySelector('[type="submit"]');
    const picked = () => Array.from(form.querySelectorAll(":checked"), el => el.value);
    form.oninput = () => { save.disabled = !input.value.trim() || !picked().length; };
    form.querySelector('[type="button"]').onclick = () => select("");
    form.onsubmit = e => {
      e.preventDefault();
      const name = input.value.trim();
      return submit(save, {action: "saveGroup", name, keys: picked()}, name);
    };
    input.focus();
  };
}
