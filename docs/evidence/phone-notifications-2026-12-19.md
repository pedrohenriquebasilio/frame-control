# Phone notifications: real-Frame check, 19 December 2026

**No real phone was used.** A simulated Android phone, a Python script on the
Frame speaking KDE Connect's LAN protocol v7 to `127.0.0.1:1716` with
`deviceType: phone`, stood in for the KDE Connect app. Everything else was
real: the Frame (SteamOS 0.5.7), Frame Control's bundled KDE Connect 24.02.2
daemon, `dbus-monitor`, `qdbus6` and SteamVR's `vrcmd`. Frame Control's own
`server.phone()` (the `/api/phone` handler) and `server._input` ran on a Linux
PC (lxso2) over SSH. Nobody wore the headset. "Shown" means `vrcmd` reported
`succeeded`; headset captures were blank because SteamVR was idle.

## Facts measured on the Frame that shaped the design

| Observation | Consequence |
|---|---|
| `vrcmd --notify` exits after 10.0 s (10.04, 10.03, 10.04 s in three runs) and prints its result only then | Messages are shown one at a time from a background process; the worker never blocks on one |
| Three `vrcmd --notify` started together: two exited at once with `VROverlayError_KeyInUse` (exit status 0), one showed | One slot: calls and pairing first, a notification backlog collapses to the newest with `(+N more)`, a busy slot is retried. Family & comfort reminders now wait for it too |
| `pairingRequestsChanged` arrived as the phone connected, before `pairStateChanged(2)` | The pairing prompt follows `pairStateChanged(2)` |
| Telephony is at `/telepony` (sic); an incoming call's `callReceived` event argument is `"callReceived"` | Matched as found |
| `sendMutePacket` isn't on D-Bus (`UnknownMethod`) | No ringer mute; documented |
| A newly paired phone loaded 27 plugins, including mousepad, clipboard, share, contacts and runcommand; `setPluginEnabled(false)` took effect and persisted | Phones are restricted to 6 plugins |

## Result of the end-to-end run (final code)

- Off by default: `status` with no setting started nothing (no `kdeconnectd`, no worker).
- `enable` started `kdeconnectd`, the worker and `dbus-monitor`.
- The pairing request appeared with key `48aa4938`, the first 8 characters of the
  daemon's `verificationKey()` (`48aa4938bd7a…`); the headset prompt showed before approval.
- After `accept`: loaded plugins were exactly `battery connectivity_report findmyphone
  notifications ping telephony`.
- A notification and a call showed; a `silent` re-sent notification didn't.
- A burst of 6 notifications showed as 2 messages with 4 skipped, within 21 s.
- A Family & comfort `notify()` during a phone message waited and showed after 18 s.
- `options` (App name only), `ring` (the phone received `kdeconnect.findmyphone.request`),
  `unpair` and `disable` worked. After `disable`, no `kdeconnectd`, worker or monitor remained.
- The keyboard-and-trackpad bridge reached `ready` alongside, wasn't listed as a phone,
  and `kdeconnectd` stayed running after it disconnected.
- The worker's state file held only `{"heartbeat", "shown": 7, "skipped": 4, "error": null}`.

Test phones were removed from the Frame's KDE Connect afterwards.

## Log (status polls omitted)

```json
{"t": 1797717802.1, "step": "before", "data": "none\n/home/steamos/.config/frame-control/phone.json"}
{"t": 1797717803.4, "step": "after status while off", "data": "none"}
{"t": 1797717804.4, "step": "api enable", "data": {"enabled": true, "privacy": "full", "worker": true, "daemon": true, "name": "frame", "pairingRequests": [], "phones": [], "shown": 7, "skipped": 0, "error": null}}
{"t": 1797717805.1, "step": "processes", "data": "113292 /home/steamos/.local/share/frame-control/kdeconnect/root/usr/lib/kdeconnectd\n113295 /usr/bin/python3 /home/steamos/.cache/frame-control/phone/d0c1935c3c70d0b7/frame_phone.py --watch\n113306 dbus-monitor --session type='signal',path_namespace='/modules/kdeconnect'"}
{"t": 1797717808.4, "step": "verificationKey on Frame", "data": {"device": "fakephone_d358346e27c2bdcc9cf2a281", "key": "48aa4938bd7adf4d573be33c5ac0d8c5d076fbd398fb381299f8601a2e8519d8", "shown_in_card": "48aa4938"}}
{"t": 1797717811.3, "step": "pairing prompt shown in headset (count)", "data": 0}
{"t": 1797717818.0, "step": "api accept", "data": {"enabled": true, "privacy": "full", "worker": true, "daemon": true, "name": "frame", "pairingRequests": [], "phones": [{"id": "fakephone_d358346e27c2bdcc9cf2a281", "name": "Test Pixel", "reachable": true, "paired": true}], "shown": 1, "skipped": 0, "error": null}}
{"t": 1797717820.4, "step": "phone plugins after accept", "data": "kdeconnect_battery kdeconnect_connectivity_report kdeconnect_findmyphone kdeconnect_notifications kdeconnect_ping kdeconnect_telephony"}
{"t": 1797717881.0, "step": "burst of 6 (one slot, 10 s a turn)", "data": {"shown": 2, "skipped": 4, "seconds": 21.2}}
{"t": 1797717902.0, "step": "comfort reminder during a phone notification", "data": "comfort reminder shown after 18 s"}
{"t": 1797717902.6, "step": "api options", "data": {"enabled": true, "privacy": "app", "worker": true, "daemon": true, "name": "frame", "pairingRequests": [], "phones": [{"id": "fakephone_d358346e27c2bdcc9cf2a281", "name": "Test Pixel", "reachable": true, "paired": true}], "shown": 6, "skipped": 4, "error": null}}
{"t": 1797717927.2, "step": "api ring", "data": {"enabled": true, "privacy": "app", "worker": true, "daemon": true, "name": "frame", "pairingRequests": [], "phones": [{"id": "fakephone_d358346e27c2bdcc9cf2a281", "name": "Test Pixel", "reachable": true, "paired": true}], "shown": 7, "skipped": 4, "error": null}}
{"t": 1797717934.1, "step": "fake phone received findmyphone", "data": "1"}
{"t": 1797717935.1, "step": "input bridge", "data": {"state": "ready", "keyboard": true, "sent": false}}
{"t": 1797717939.9, "step": "daemon after the input bridge left (phone worker holds it)", "data": "113292 /home/steamos/.local/share/frame-control/kdeconnect/root/usr/lib/kdeconnectd"}
{"t": 1797717941.0, "step": "api unpair", "data": {"enabled": true, "privacy": "app", "worker": true, "daemon": true, "name": "frame", "pairingRequests": [], "phones": [], "shown": 7, "skipped": 4, "error": null}}
{"t": 1797717944.0, "step": "api disable", "data": {"enabled": false, "privacy": "app", "worker": true, "daemon": false, "name": null, "pairingRequests": [], "phones": [], "shown": 7, "skipped": 4, "error": null}}
{"t": 1797717952.4, "step": "after disable", "data": "none"}
{"t": 1797717952.8, "step": "state file (no content)", "data": "{\"heartbeat\": 1797717948.5889325, \"shown\": 7, \"skipped\": 4, \"error\": null}"}
{"t": 1797717952.8, "step": "RESULT", "data": "pass"}
```
