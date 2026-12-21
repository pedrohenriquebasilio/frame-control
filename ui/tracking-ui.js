/* The VR tools page never starts a probe on load, navigation or reconnect. */
(function (root) {
  'use strict';

  function roomState(code) {
    return ({
      1: 'OK', 100: 'warning', 101: 'base station may have moved', 102: 'base station removed',
      103: 'invalid seated bounds', 200: 'error', 201: 'base station uninitialized',
      202: 'base station conflict', 203: 'invalid play area', 204: 'invalid collision bounds',
    })[code] || 'unavailable';
  }

  function devices(vr, esc) {
    if (vr.error) return '<p>' + esc(vr.error) + '</p>';
    const group = kind => vr.devices.filter(d => d.kind === kind);
    const list = kind => group(kind).map(d => '#'+esc(d.slot)+' '+esc(d.state)).join(', ') || 'None visible';
    const missing = !group('tracker').length || !group('controller').length ||
      vr.devices.some(d => d.state === 'disconnected');
    let advice;
    if (missing) {
      advice = 'Check power, pairing and the SteamVR device list first. Only devices on this Frame appear here. Check PC-only trackers on that PC.';
    } else if (vr.pairs.length !== group('tracker').length * group('controller').length) {
      advice = 'Tracking was incomplete. Check line of sight and repeat with all devices visible before judging drift.';
    } else if (vr.room === 1) {
      advice = 'Room setup looks OK. If the offset repeats with stationary devices, check alignment in your mixed-tracking tool.';
    } else if (roomState(vr.room) === 'unavailable') {
      advice = 'Check room status in SteamVR before changing calibration.';
    } else {
      advice = 'Review the room warning in SteamVR and check base stations before repeating room setup.';
    }
    const pairs = vr.pairs.map(p => 'Controller #' + esc(p.controller) + ' / tracker #' + esc(p.tracker) +
      ' · ' + esc(p.mm) + ' mm').join('<br>');
    return '<div class="stats"><div class="stat"><div class="k">Controllers</div>' + list('controller') +
      '</div><div class="stat"><div class="k">Trackers</div>' + list('tracker') + '</div></div>' +
      '<p>Room calibration · ' + roomState(vr.room) + '</p>' +
      (pairs ? '<b>Peak relative change over 2 s</b><p>' + pairs + '</p>' : '') +
      '<p>' + advice + '</p><p class="hint">SteamVR reports room status only. Mixed-device calibration is unavailable. Movement can look like drift. This check cannot identify interference.</p>';
  }

  function support(value) {
    return value === true ? 'supported' : value === false ? 'unsupported by this device' : 'API unavailable';
  }

  function report(data, esc) {
    if (data.error) return '<p>Frame Control ' + esc(data.appVersion) + ' · ' + esc(data.error) + '</p>';
    const {vr, xr} = data;
    return '<p class="hint">Frame Control ' + esc(data.appVersion) + ' · SteamVR ' + esc(vr.version || 'unknown') +
      ' · OpenXR runtime ' + esc(xr.version || 'unknown') + '</p>' + devices(vr, esc) +
      (xr.error ? '<p>' + esc(xr.error) + '</p>' :
        '<p>Combined gaze · ' + support(xr.eye) + '</p>' +
        '<p class="hint">Left and right eyelid state and eye calibration status are unavailable through this API. ' +
        (xr.eye ? 'Check the affected app’s version and headset fit first. Use the headset’s eye calibration if offered. If one eye still reads closed, compare another app before repeating calibration.' : '') +
        '</p><p>Hand tracking · ' + support(xr.hand) +
        (xr.hand && !xr.timing ? ' · headless timing API unavailable' : '') + '</p>');
  }

  function hands(data, esc) {
    const xr = data.xr;
    if (!xr?.hands) return '<p>' + esc(data.error || xr?.error || xr?.problem || 'Hand timing unavailable. Check tracking again.') + '</p>';
    const timed = value => value == null ? '—' : esc(value) + ' ms';
    return '<div class="stats">' + xr.hands.map((h, i) =>
      '<div class="stat"><div class="k">' + (i ? 'Right' : 'Left') + ' hand</div>' +
      (h.firstMs == null ? 'Never detected' :
        'First · ' + (h.firstMs === 0 ? 'already present' : timed(h.firstMs)) +
        '<br>Drops · ' + esc(h.drops) + (h.stillLost ? ' (still lost)' : '') +
        '<br>Last gap · ' + timed(h.lastGapMs) +
        '<br>Mean step · ' + (h.meanStepMm == null ? '—' : esc(h.meanStepMm) + ' mm')) +
      '</div>').join('') + '</div>' +
      '<p class="hint">First detection starts at the first focused sample. The last complete gap includes time out of view. Mean step measures wrist movement between consecutive tracked samples (average interval ' + esc(xr.intervalMs) + ' ms). Motion also increases it. OpenXR may infer hands from controllers.</p>';
  }

  function attach({$, api, esc}) {
    const check = $('trackingCheck'), start = $('handStart'), clear = $('trackingReset');
    let generation = 0;
    function reset() {
      generation++;
      $('trackingStatus').textContent = $('trackingReport').textContent = $('handReport').textContent = '';
      clear.hidden = $('handTest').hidden = true;
      check.disabled = start.disabled = false;
    }
    async function run(measure) {
      if (!measure) reset();
      const mine = ++generation;
      check.disabled = start.disabled = true;
      clear.hidden = true;
      const output = $(measure ? 'handReport' : 'trackingReport');
      const status = measure ? output : $('trackingStatus');
      status.textContent = measure ? 'Testing hands…' : 'Checking tracking…';
      try {
        const data = await api('/api/tracking', measure ? {action:'hands', consent:true} : {action:'check'});
        if (mine !== generation) return;
        output.innerHTML = measure ? hands(data, esc) : report(data, esc);
        if (!measure) {
          $('handTest').hidden = !data.xr?.timing;
          status.textContent = data.error ? 'Check unavailable' : 'Checked ' + new Date().toLocaleTimeString();
        }
      } catch (error) {
        if (mine === generation) status.textContent = 'Check failed. ' + error.message;
      } finally {
        if (mine === generation) check.disabled = start.disabled = clear.hidden = false;
      }
    }
    check.onclick = () => run(false);
    start.onclick = () => run(true);
    clear.onclick = reset;
    return { reset };
  }

  root.FrameTrackingUI = { attach };
})(typeof window === 'object' ? window : globalThis);
