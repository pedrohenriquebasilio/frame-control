// A view is a user label for a fresh headset sample. The game stream can take
// a different route from the companion connection, so keep both fixed.
function FrameVrCompare({$, api, connection}) {
  const views = ["Game", "Dashboard", "Desktop"];
  const route = $("vrRoute"), host = $("vrHost"), reset = $("vrReset");
  const metrics = [
    ["Compositor frame (ms)", "frameMs"], ["Compositor FPS", "compositorFps"],
    ["Render GPU (ms)", "gpuMs"], ["Compositor CPU (ms)", "compositorCpuMs"],
    ["Application FPS", "appFps"],
  ];
  let readings = {}, target = null, headset = null, pending = null;

  function current() {
    const s = connection();
    if (s?.local) return {key: "local"};
    const device = s?.device?.id, selected = $("devSel")?.value;
    if (s?.phase !== "connected" || !device || !s.status_id || (selected && selected !== device)) return null;
    return {device, attempt: s.status_id, key: JSON.stringify([device, s.route_generation, s.status_id])};
  }

  function render(message) {
    const streaming = route.value && route.value !== "local";
    $("vrHostLabel").hidden = !streaming;
    const ready = route.value && (!streaming || host.value.trim());
    for (const view of views) $("vr" + view).disabled = !ready || !!pending;
    reset.disabled = !target;
    const row = (label, value) => '<tr><th scope="row">' + label + '</th>' +
      views.map(view => '<td>' + (readings[view] ? value(readings[view]) : "—") + '</td>').join("") + '</tr>';
    $("vrReadings").innerHTML = row("Sampled (UTC)", r => r.time) +
      metrics.map(([label, key]) => row(label, r => r[key]?.toFixed(2) ?? "N/A")).join("") +
      row("Frame time vs game (ms)", r => {
        const game = readings.Game?.frameMs;
        if (!game || !r.frameMs) return "—";
        const delta = r.frameMs - game;
        return (delta > 0 ? "+" : "") + delta.toFixed(2);
      });
    $("vrResult").textContent = message || (ready ? "Ready to sample." :
      streaming ? "Enter a host name for this comparison." : "Choose the game route to start.");
  }

  function clear(message) {
    readings = {};
    pending = target = headset = null;
    render(message);
  }

  function connectionChanged() {
    if (target && current()?.key !== target) clear("Connection changed. Samples cleared.");
  }

  async function sample(view) {
    if (pending || $("vr" + view).disabled) return;
    connectionChanged();
    const link = current();
    if (!link) return render("Connect the Frame and try again.");
    target = link.key;
    pending = link;
    delete readings[view];
    render("Sampling " + view + "…");
    try {
      // Desktop pins the read to this exact SSH attempt. Mobile runs on the Frame.
      const reply = await api("/api/status", undefined, link.device, link.attempt);
      if (pending !== link) return;
      if (current()?.key !== target || reply?.stale || (link.attempt && reply?.status_id !== link.attempt)) {
        return clear("Connection changed. Samples cleared. Try again.");
      }
      const s = link.attempt ? reply.sample : reply;
      if (!s?.performance || !Number.isFinite(s.time) || s.time <= 0) throw new Error();
      const source = JSON.stringify([s.hostname, s.ip, s.wifi?.ssid]);
      if (headset && headset !== source) return clear("Headset or network changed. Samples cleared. Try again.");
      headset = source;
      const reading = {time: new Date(s.time * 1000).toISOString().slice(11, 19)};
      for (const [, key] of metrics) {
        const v = s.performance[key];
        if (Number.isFinite(v) && v > 0) reading[key] = v;
      }
      readings[view] = reading;
      pending = null;
      render(view + (reading.frameMs ? " sampled. N/A means unavailable." :
        " frame time unavailable. Check that SteamVR is active and sample again."));
    } catch (error) {
      if (pending !== link) return;
      if (error.stale || current()?.key !== target) return clear("Connection changed. Samples cleared.");
      pending = null;
      render("Couldn’t sample " + view + ". Check the connection and try again.");
    }
  }

  for (const view of views) $("vr" + view).onclick = () => sample(view);
  route.onchange = host.oninput = () => clear();
  reset.onclick = () => clear("Samples cleared.");
  $("devSel")?.addEventListener("change", connectionChanged);
  render();
  return {connectionChanged};
}
