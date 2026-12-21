// Steam's selected streaming host isn't part of the SSH connection. Compare
// the name shown on the headset locally, without saving or sending that input.
(() => {
  const panel = $("pcLibrary"), selected = $("pcSelected"), drives = $("pcDrives");
  let computer = "", generation = 0;

  function compare() {
    const normalize = name => name.trim().toLowerCase().replace(/\.$/, "").replace(/\.local$/, "");
    const name = normalize(selected.value);
    const match = $("pcMatch");
    match.className = name && computer && name !== normalize(computer) ? "v-maybe" : "sub";
    match.textContent = !name || !computer ? "" : name === normalize(computer)
      ? "Names match."
      : `Names differ. Check whether Steam lists ${computer} under another name or select it on the Frame.`;
  }

  function library(lib) {
    const count = lib.games.length;
    const issue = {
      missing: "Library missing. Connect or mount the drive, then check again.",
      "permission-denied": "Access denied. Check this computer’s permissions for the drive.",
      unavailable: "Can’t read this drive. Check that it’s accessible.",
      partial: "Some install records couldn’t be read.",
    }[lib.state];
    const status = issue ? `<div class="v-maybe">${issue}</div>` : "";
    const games = count ? `<details><summary>${count} installed ${count === 1 ? "game" : "games"}</summary>
      <ul>${lib.games.map(name => `<li>${esc(name)}</li>`).join("")}</ul></details>`
      : issue ? "" : '<div class="sub">No installed games found here.</div>';
    return `<div class="item"><div class="grow"><b>${esc(lib.path)}</b>${status}${games}</div></div>`;
  }

  async function scan() {
    const id = ++generation;
    computer = "";
    $("pcName").textContent = "This computer";
    drives.textContent = "";
    compare();
    if (!panel.open) {
      selected.value = "";
      return;
    }
    drives.textContent = "Reading Steam install records…";
    $("pcRefresh").disabled = true;
    try {
      const result = await api("/api/host/steam-libraries");
      if (id !== generation) return;
      computer = result.computer;
      $("pcName").textContent = computer;
      compare();
      const note = result.discovery === "not-found" ? "Couldn’t find a Steam installation on this computer."
        : result.discovery !== "ok" ? "Couldn’t read the full Steam library list. Some drives may be missing."
        : "Missing a drive?";
      drives.innerHTML = `<div class="list">${result.libraries.map(library).join("")}</div>
        <div class="hint">${note} Check Steam → Settings → Storage on this computer.</div>`;
    } catch (e) {
      if (id === generation) drives.textContent = `Couldn’t check Steam libraries. ${e.message}`;
    } finally {
      if (id === generation) $("pcRefresh").disabled = false;
    }
  }

  panel.ontoggle = scan;
  $("pcRefresh").onclick = scan;
  $("pcConnection").onclick = () => $("conn").click();
  selected.oninput = compare;
})();
