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

## Integrated retest, 20 December 2026

On the same SteamOS build, a simulated phone requested pairing through an
isolated KDE Connect profile on the physical Frame. The combined desktop
server rejected a deliberately stale key, accepted the key currently shown
by the prompt and verified that the six allowed plugins were active.
SteamVR reported success for both a notification in app-only mode and a
synthetic incoming call. Unpairing and disabling stopped the worker and
daemon. The temporary profile was removed. The original phone settings
were unchanged. Neither a personal call nor a real phone was involved.

The same server turned on Travel mode, confirmed the keeper was running
and restored normal tracking. The headset was stationary.
