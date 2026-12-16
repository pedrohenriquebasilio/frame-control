// Shared by every page. Change the settings here, not in the HTML.
const SITE = {
  repo: "saphid/frame-control",
  // Ko-fi page name, the part after ko-fi.com/. Donate buttons stay hidden while it's empty.
  kofi: "alexsouthwell",
};

// Keep placeholder links hidden until their destination is set.
for (const el of document.querySelectorAll("[data-kofi]")) {
  if (SITE.kofi) el.href = `https://ko-fi.com/${SITE.kofi}`;
  el.hidden = !SITE.kofi;
}
for (const el of document.querySelectorAll("[data-needs-kofi]")) el.hidden = !SITE.kofi;
for (const el of document.querySelectorAll("[data-no-kofi]")) el.hidden = !!SITE.kofi;

// Browser hints identify an OS, not a reliable CPU architecture. Always show
// the install instructions and all choices before starting a download.
function detectPlatform() {
  const ua = navigator.userAgent;
  const hint = navigator.userAgentData?.platform || navigator.platform || "";
  if (/iPhone|iPad|iPod|Android/.test(ua) || (/Mac/.test(hint) && navigator.maxTouchPoints > 1)) return null;
  if (/Mac/.test(hint) || /Macintosh/.test(ua)) return "mac";
  if (/Win/.test(hint) || /Windows/.test(ua)) return "windows";
  if (/Linux/.test(hint) || /Linux/.test(ua)) return "linux";
  return null;
}

const platform = detectPlatform();
const platformName = platform ? { mac: "macOS", windows: "Windows", linux: "Linux" }[platform] : null;
const hero = document.getElementById("hero-download");
if (hero && platform) {
  hero.href = `#download-${platform}`;
  hero.querySelector("[data-label]").textContent = `Choose a ${platformName} download`;
}
const card = platform && document.querySelector(`.dl[data-os="${platform}"]`);
if (card) {
  card.classList.add("mine");
  card.querySelector(".tag").hidden = false;
}
if (platform) {
  for (const el of document.querySelectorAll("[data-download-cta]")) {
    el.href = `/#download-${platform}`;
    const label = el.querySelector("[data-label]");
    if (label) label.textContent = `Choose a ${platformName} download`;
  }
  for (const el of document.querySelectorAll("[data-os-badge]")) {
    el.textContent = `${platformName} detected`;
    el.hidden = false;
  }
  for (const el of document.querySelectorAll(`[data-os-link="${platform}"]`)) {
    el.classList.add("mine");
  }
}

// Keep linked opening instructions visible, including direct FAQ deep links.
function revealInstructions(hash = location.hash) {
  const target = document.getElementById(hash.slice(1));
  const answer = target?.closest("details");
  if (answer) answer.open = true;
}
window.addEventListener("hashchange", () => revealInstructions());
document.addEventListener("click", (event) => {
  const link = event.target?.closest?.('a[href^="#"]');
  if (link) revealInstructions(link.getAttribute("href"));
});
revealInstructions();

// Latest version number, so the page never goes stale. Static HTML fallback
// stays visible when JavaScript is off or GitHub cannot be reached.
const versionEls = document.querySelectorAll("[data-version]");
if (versionEls.length) {
  fetch(`https://api.github.com/repos/${SITE.repo}/releases/latest`, { headers: { accept: "application/vnd.github+json" } })
    .then((r) => (r.ok ? r.json() : Promise.reject()))
    .then((release) => {
      const tag = typeof release?.tag_name === "string" ? release.tag_name.trim() : "";
      const releaseUrl = typeof release?.html_url === "string" ? release.html_url.trim() : "";
      const expectedUrl = `https://github.com/${SITE.repo}/releases/tag/${encodeURIComponent(tag)}`;
      if (!tag || /[/?#\\\s]/.test(tag) || tag.includes("..") || releaseUrl !== expectedUrl) return;
      for (const el of versionEls) {
        el.textContent = tag;
        el.closest("[hidden]")?.removeAttribute("hidden");
      }
      for (const link of document.querySelectorAll("[data-release-link]")) {
        link.href = releaseUrl;
      }
    })
    .catch(() => {});
}

document.querySelectorAll("[data-year]").forEach((el) => (el.textContent = new Date().getFullYear()));
