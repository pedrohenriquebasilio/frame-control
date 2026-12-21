/* Personal, build-specific tests in Steam game details. No access to game files. */
(function (root, factory) {
  if (typeof module === "object" && module.exports) module.exports = factory();
  else root.FrameGameReports = factory();
})(typeof window === "object" ? window : globalThis, function () {
  "use strict";

  // Steam appinfo UFS, public branch, checked 2026-12-21. Root overrides sync
  // across OSes, OS-restricted rules don't. Neither establishes an ARM test.
  // https://partner.steamgames.com/doc/features/cloud
  const cloud = new Map([
    [413150, { build: "16826371", rule: "Shared saves", reason: "Linux uses the same save rule as Windows through a folder override." }],
    [49520, { build: "9218157", rule: "Separate saves", reason: "Windows and Linux have separate, OS-restricted save rules." }],
  ]);
  const platforms = { frame: "Standalone Frame (ARM)", pc: "PC" };
  const fields = {
    enjoyment: ["Enjoyment", "Recommend", "Wouldn’t recommend"],
    launch: ["Launch", "Launched", "Failed"],
    controls: ["Controls", "Working", "Issues", "Unusable"],
    performance: ["Performance", "Smooth", "Uneven", "Unplayable"],
    transfer: ["Cloud progress", "Progress appeared", "Progress missing"],
  };

  function cloudSummary(appid) {
    const config = cloud.get(appid);
    return `<div class="game-cloud"><strong>Cloud saves · PC ↔ standalone Frame (ARM)</strong>
      ${config ? `<p><b>${config.rule} for Windows ↔ Linux builds.</b> ${config.reason}</p>
        <p class="sub"><a href="https://api.steamcmd.net/v1/info/${appid}" target="_blank" rel="noopener noreferrer">Steam Auto-Cloud rules ↗</a> · Public build ${config.build} · Checked 2026-12-21</p>
        <p>Transfer to or from standalone ARM is unknown. Proton and other builds may behave differently.</p>`
        : "<p>Transfer unknown. The Steam Cloud badge alone can’t confirm shared progress.</p>"}
      <p class="sub">Check progress in the game before continuing. These reports never read or change saves.</p></div>`;
  }

  function card(platform, report, build, esc) {
    const source = platform === "frame" ? platforms.pc : platforms.frame;
    const now = new Date();
    const today = new Date(now.getTime() - now.getTimezoneOffset() * 60000).toISOString().slice(0, 10);
    const options = Object.entries(fields).map(([key, [label, ...choices]]) =>
      `<label>${key === "transfer" ? "Progress from " + source : label}
        <select name="${key}"><option value="">${key === "enjoyment" ? "No opinion" : "Not tested"}</option>
        ${choices.map(choice => `<option>${choice}</option>`).join("")}</select></label>`).join("");
    let results = '<p class="sub">No test recorded</p>';
    if (report?.unreadable) results = "<p>Unreadable report. Clear it or record a new test.</p>";
    else if (report) {
      results = `<p class="sub">Version / build ${esc(report.version)} · Tested ${esc(report.tested)}</p>
        ${build && build !== report.version ? `<p>Installed on Frame · Build ${esc(build)}. Check the tested version before relying on this report.</p>` : ""}
        <dl>${Object.entries(fields).map(([key, [label]]) =>
          `<dt>${label}</dt><dd>${esc(report[key] || (key === "enjoyment" ? "No opinion" : "Not tested"))}</dd>`).join("")}</dl>
        ${report.transfer ? `<p>${source} ${esc(report.sourceVersion)} → ${platforms[platform]} ${esc(report.version)} only</p>` : ""}`;
    }
    return `<strong>${platforms[platform]}</strong>${results}
      <details><summary aria-label="${report ? "Replace report" : "Record test"} for ${platforms[platform]}">${report ? "Replace report" : "Record test"}</summary>
        <form autocomplete="off">
          <label>Game version or build ID<input type="text" required name="version" maxlength="48" value="${esc(build)}"></label>
          <label>Tested on<input type="date" required name="tested" max="${today}" value="${today}"></label>
          ${options}
          <label hidden>Source version or build ID<input type="text" maxlength="48" name="sourceVersion"></label>
          <button type="submit" class="action small">${report ? "Replace local report" : "Save locally"}</button>
        </form>
      </details>
      ${report ? `<button type="button" class="small" data-clear aria-label="Clear report for ${platforms[platform]}">Clear report</button>` : ""}
      <div role="status"></div>`;
  }

  function mount(root, appid, build, api, esc, confirm) {
    const request = data => api("/api/steam/reports", { appid, ...data });
    function renderCard(el, platform, report) {
      el.innerHTML = card(platform, report, platform === "frame" ? build : "", esc);
      const form = el.querySelector("form");
      const { transfer, sourceVersion } = form.elements;
      transfer.onchange = () => {
        sourceVersion.parentElement.hidden = !transfer.value;
        sourceVersion.required = !!transfer.value;
      };
      const clear = el.querySelector("[data-clear]");
      const submit = form.querySelector("button");
      async function update(action) {
        if (submit.disabled) return;
        const data = action === "save" ? Object.fromEntries(new FormData(form)) : null;
        submit.disabled = true;
        if (clear) clear.disabled = true;
        try {
          const result = await request({ action, platform, report: data });
          renderCard(el, platform, result.report);
          if (el.isConnected) el.querySelector("summary").focus();
        } catch (error) {
          el.querySelector('[role="status"]').textContent = error.message;
          submit.disabled = false;
          if (clear) clear.disabled = false;
        }
      }
      form.onsubmit = event => { event.preventDefault(); update("save"); };
      if (clear) clear.onclick = () => {
        if (confirm(`Clear the local ${platforms[platform]} report for this game?`)) update("clear");
      };
    }
    async function load() {
      root.textContent = "Loading local tests…";
      try {
        const { reports } = await request({ action: "read" });
        root.innerHTML = '<strong>Your play tests</strong><p class="sub">One local report per platform. Record only what you observed on these builds. Other combinations are unknown.</p><div class="game-tests"><div></div><div></div></div>';
        const cards = root.querySelector(".game-tests").children;
        Object.keys(platforms).forEach((platform, i) => renderCard(cards[i], platform, reports[platform]));
      } catch {
        root.innerHTML = '<p>Local tests unavailable. <button type="button" class="small">Retry</button></p>';
        root.querySelector("button").onclick = load;
      }
    }
    return load();
  }

  return { cloudSummary, card, mount };
});
