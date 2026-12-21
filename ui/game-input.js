// Steam's settings are read on the Frame. Only the player can confirm delivery in a game.
window.FrameGameInput = (() => {
  const layouts = {
    off: "Steam Input off", official: "official layout", on: "Steam Input on",
    different: "layout for another game", outdated: "outdated layout",
  };

  function snapshot(data, vr, keyboard) {
    if (data === undefined) return "Checking this game on the Frame…";
    if (!data || data.unavailable) return "Couldn’t read this game’s settings. Check them in Steam and retry.";
    const notes = [];
    if (vr) {
      notes.push(typeof data.vrGamepad !== "boolean" ? "No matching VR scene preference reported."
        : data.vrGamepad ? "This scene prefers gamepad input. Switch to VR input to test motion controls."
        : "This scene prefers VR input.");
    }
    if (!vr && data.support) notes.push(`Steam lists ${data.support} gamepad support.`);
    if (keyboard) notes.push("A physical keyboard works independently of Steam Input.");
    notes.push(`Steam Input override: ${data.override || "unknown"}.`);
    if (!Array.isArray(data.layouts)) notes.push("Controller list unavailable.");
    else if (!data.layouts.length) notes.push("No Steam Input controller listed. Wake or connect one if needed.");
    else notes.push(data.layouts.map((value, i) => `Controller ${i + 1}: ${layouts[value] || "layout unknown"}`).join(" · ") + ".");
    if (!vr && Array.isArray(data.layouts) && data.layouts.some(value => value === "different" || value === "outdated"))
      notes.push("Reselect a current layout for this game on the Frame before testing with a pad.");
    return notes.join(" ");
  }

  function guide(mode, profile, id) {
    if (mode === "vr" || mode === "mod") {
      let note = "No tested preset on file for this game. Start with Default if available.";
      if (id === 2177750 && mode === "vr")
        note = "Episode One build 25413453 loaded bindings_frame.json. Gameplay input was untested.";
      if (id === 1067310 && mode === "mod")
        note = "Gravitas with UEVR 1.05 loaded bindings_oculus_touch.json. Gameplay input was untested.";
      return {
        step: (mode === "mod" ? "Start the mod first. " : "") +
          "In SteamVR → Settings → Controllers → Manage Controller Bindings, select the running game and controller. " +
          (profile === "custom" ? "Choose Custom and preview a layout for this controller and mod version. Save edits as a personal copy."
            : "Choose Default. If missing, check Custom for a matching preset."),
        note,
        test: "Check the dominant hand. Point straight ahead, rotate each wrist and test grip and trigger in the game.",
        failed: "Check left and right pose bindings and recalibrate in the game or mod. If required actions are missing, restore the previous binding and check the selected controller type.",
        reset: "In Manage Controller Bindings, reselect your saved binding or switch back to Default. Undo any hand or aim changes in the game or mod.",
      };
    }
    const keyboard = profile === "keys";
    return {
      step: (mode === "stream" ? "On the streaming PC" : "On the Frame") +
        ", open the game in Steam → Properties → Controller. " +
        (keyboard ? "For a physical keyboard, check the game’s key bindings. To play with a pad, enable Steam Input and choose a Keyboard (WASD) and Mouse layout."
          : "Use gamepad mode instead of the menu pointer. For a mapped pad, try Enable Steam Input and an official or Gamepad layout."),
      note: "A working menu laser only confirms menu input.",
      test: "After an override change, save and restart the game. " +
        (keyboard ? "Try a bound movement key and a mouse action in gameplay. If using a pad, repeat with the mapped buttons."
          : "Use the stick and a bound action button during gameplay. Repeat after returning from the overlay."),
      failed: mode === "flat" ? (keyboard ? "Check the game’s bindings with a physical keyboard first, then compare each mapped key."
        : "Check controller order and try the game’s default layout. If the game only accepts keys, switch the test to Keyboard & mouse.")
        : keyboard ? "Try the same keys directly on the game host. If those work, check the stream’s keyboard forwarding and the layout’s key assignments."
        : "Check controller order and test the pad directly on the host. If that works, reconnect the stream and check controller forwarding.",
      reset: "Restore the previous Controller override (or Use default settings) and reselect the saved Controller Layout. Restart the game after changing the override.",
    };
  }

  function open(game, api) {
    const id = game.id;
    if (!Number.isInteger(id) || id <= 0 || id >= 2 ** 32) return;
    const vrOnly = game.vrOnly || game.categories?.includes("VR Only");
    // Native close events can arrive after the next game opens.
    document.querySelector("#gameInput:not([open])")?.remove();
    const dialog = document.createElement("dialog");
    dialog.id = "gameInput";
    dialog.className = "dlg";
    dialog.setAttribute("aria-labelledby", "gameInputTitle");
    dialog.innerHTML = `
      <h2 id="gameInputTitle">Check controls</h2>
      <strong></strong>
      <div class="row">
        <label>Game mode<select name="mode">
          ${vrOnly ? "" : '<option value="stream">Flat · streamed from PC</option><option value="flat">Flat · on Frame</option>'}
          <option value="vr">SteamVR</option>
          ${vrOnly ? "" : '<option value="mod">VR mod · UEVR</option>'}
        </select></label>
        <label>Profile to test<select name="profile"></select></label>
      </div>
      <h3>On the Frame</h3>
      <p class="reading" role="status"></p>
      <h3>Check the profile</h3>
      <p class="step"></p>
      <div class="row links">
        <a href="steam://gameproperties/${id}" rel="noopener" target="_blank">Properties → Controller ↗</a>
        <a href="steam://currentcontrollerconfig/${id}/" rel="noopener" target="_blank">Controller Layout ↗</a>
        <a href="http://localhost:27062/dashboard/controllerbinding.html?app=steam.app.${id}&amp;desktop=1" rel="noopener" target="_blank">SteamVR bindings ↗</a>
      </div>
      <p class="sub note"></p>
      <details><summary>Restore the previous profile</summary><p class="reset"></p></details>
      <h3>Retest in the game</h3>
      <p class="test" role="status"></p>
      <div class="row">
        <button class="small" name="works">Works in game</button>
        <button class="small" name="failed">Still no input</button>
        <button class="small action" name="retry">Recheck Frame</button>
        <span class="spacer"></span><button class="small" name="close">Close</button>
      </div>
      <p class="sub">Note your original settings before making changes in Steam. This check never writes profiles.</p>`;
    const find = selector => dialog.querySelector(selector);
    const mobile = document.body.classList.contains("mobile") || /^(ios|android)$/.test(window.frameApp?.platform)
      || /Android|iPhone|iPad/.test(navigator.userAgent);
    const mode = find("[name=mode]"), profile = find("[name=profile]");
    const retry = find("[name=retry]"), works = find("[name=works]"), failed = find("[name=failed]");
    find("strong").textContent = game.name;
    if (game.installed && !vrOnly) mode.value = "flat";
    let data;
    const vr = () => mode.value === "vr" || mode.value === "mod";
    function render() {
      const info = guide(mode.value, profile.value, id);
      find(".reading").textContent = snapshot(data, vr(), profile.value === "keys");
      find(".step").textContent = info.step;
      find(".reset").textContent = info.reset;
      find(".test").textContent = info.test;
      const links = find(".links");
      links.hidden = mobile || mode.value === "flat";
      for (const a of links.children) a.hidden = (a.protocol === "http:") !== vr();
      find(".note").textContent = info.note + (links.hidden ? "" : " Links open on this computer only. On another host, follow the steps there.");
      works.hidden = failed.hidden = false;
      retry.textContent = "Recheck Frame";
      works.onclick = () => result("You confirmed input in this game. Keep the working layout or save a personal copy in Steam.");
      failed.onclick = () => result(info.failed);
    }
    function result(message) {
      find(".test").textContent = message;
      works.hidden = failed.hidden = true;
      retry.textContent = "Recheck & retest";
      retry.focus();
    }
    function setProfiles() {
      profile.innerHTML = vr() ? '<option value="default">Default VR binding</option><option value="custom">Custom VR binding</option>'
        : '<option value="pad">Gamepad</option><option value="keys">Keyboard &amp; mouse</option>';
    }
    async function check() {
      data = undefined;
      render();
      retry.disabled = true;
      try { data = await api("/api/steam", { action: "input", appid: id }); }
      catch { data = null; }
      if (!dialog.open) return;
      find(".reading").textContent = snapshot(data, vr(), profile.value === "keys");
      retry.disabled = false;
    }
    mode.onchange = () => { setProfiles(); render(); };
    profile.onchange = render;
    retry.onclick = check;
    find("[name=close]").onclick = () => dialog.close();
    dialog.onclose = () => dialog.remove();
    document.body.append(dialog);
    setProfiles();
    dialog.showModal();
    check();
  }
  return { open };
})();
