# Phone notifications: KDE Connect crashing with a real phone, 21 December 2026

A tester using a Samsung foldable with the KDE Connect app from Google Play
reported that pairing worked, but the phone and Frame kept losing the
connection, no notification arrived, and KDE Connect on the Frame kept
crashing. Until then the feature had been tested only with a simulated phone
that sent notifications without icons.

## How it was reproduced

Everything ran on a real Frame (SteamOS 0.5.7) on its real session bus:

- Frame Control's bundled KDE Connect 24.02.2, run under `gdb` with a settings
  folder of its own (`XDG_CONFIG_HOME`), so the Frame's real KDE Connect
  settings and paired devices were never touched.
- Frame Control's phone worker (`ui/frame_phone.py --watch`), before and after
  this change, with a temporary home, so `phone.json` and the state file
  were temporary too.
- A simulated Android phone speaking KDE Connect protocol 7, the version the
  Android app uses with a 24.02 desktop. It announces the Android app's
  capabilities and sends real PNG icons the Android way: a TLS payload server
  on ports 1739–1764, the icon's MD5 as `payloadHash`, and the phone re-sends
  all its notifications, silent, whenever the Frame asks. It also sends
  updates, cancels, incoming, answered and missed calls with a contact photo,
  battery and signal reports, and drops off the network.

SteamVR was idle, so `vrcmd` couldn't show anything and the worker reported
that. Delivery was measured one step earlier, as the KDE Connect D-Bus signals
the worker reads.

## What crashes

KDE Connect 24.02.2 segfaults in its notifications plugin:

```
Thread 1 "kdeconnectd" received signal SIGSEGV, Segmentation fault.
#0 QObjectPrivate::connectImpl(...)                       libQt6Core.so.6
#1 QObject::connectImpl(...)                              libQt6Core.so.6
#2 ???                          kdeconnect_notifications.so
#3 ???                          kdeconnect_notifications.so
#4 Device::privateReceivedPacket(NetworkPacket const&)    libkdeconnectcore.so.24
#5 LanDeviceLink::dataReceived()                          libkdeconnectcore.so.24
```

`Notification::loadIcon` keeps each icon download in a static map
(`s_downloadsInProgress`). The entry is removed by the notification that
waits for the download. If that notification is gone first, the finished
download is freed and stays in the map. If the download failed, its file is
deleted. The next notification with the same icon then finds no file, takes
the freed download from the map and connects to it, and the daemon crashes.
Two everyday flows trigger it, and both crashed on the Frame:

1. The phone drops off Wi-Fi while an icon is arriving, so KDE Connect
   unloads the phone's plugins and the download fails. The phone comes back
   and re-sends its notifications, as the Android app does on every
   reconnect.
2. A shown notification gets a new icon and the phone clears it before the
   icon has arrived. Then another notification uses that icon.

This is upstream. kdeconnect-kde fixed it on master in `5d8bbef4`
("notifications: track notifications waiting for their icon", 17 Nov 2026),
which is in no release yet, 26.12.0 included. Related upstream crash fixes
after 24.02: `4b729b09` (26.12), `fcae49c5` (26.04).

## What Frame Control made worse

Approving a phone switched off its unwanted plugins one `setPluginEnabled` at
a time. KDE Connect reloads all of a device's plugins on each call, and each
reload asks the phone to send every notification again, icons included. That
was 22 requests in about a second. When `accept` and the worker's own
check after pairing ran together it was 39–40. Each re-sent notification
opens another payload port on the phone, from a range of only 26 ports, and
starts another icon download on the Frame. Until the last call, the phone
also had all 27 plugins, including pointer, clipboard, files and run command.

## The change

- **Icons kept in place** (`IconKeeper`): the worker watches KDE Connect's
  icon folder (`/tmp/kdeconnect_$USER`) with inotify. When KDE Connect deletes
  an icon file after a failed download, the worker puts an empty file back.
  KDE Connect reads the download map only when the file is missing, so the
  freed download is never touched. The cost is a blank icon in KDE's own
  popups, which the headset doesn't show.
- **One reload for the lockdown**: the unwanted plugins are written into the
  device's settings file, the one `pluginsConfigFile` names. For a new phone
  this happens before `acceptPairing`, for a paired one it's followed by one
  `reloadPlugins`. KDE's own settings page does the same. If the file can't be
  written, plugins are still switched off one at a time.
- **Restarts counted**: the worker already restarted KDE Connect when it
  stopped. It now counts that in its state file and `status` (`restarts`).

## Results on the Frame

Same sequence both times: approve a new phone through `frame_phone.py accept`,
then a three-round realistic session (5 notifications with icons per round,
an update, a cancel, a call that is answered and a missed call, then a drop
and reconnect), then two link drops during an icon download, two cancels
during an icon download and a call.

| | Before | After |
|---|---|---|
| Re-send requests to the phone while approving | 39 | 1 |
| Plugins the phone ever had | 27 | the 6 allowed |
| kdeconnectd | SIGSEGV at the first cancel during an icon download; the worker started it again | no crash in any flow |
| Failed icon downloads | 1, then the crash | 2, both kept as empty files |
| Notifications and calls the worker received | 35 and 8 | 37 and 8 |

KDE Connect was then crashed on purpose (`kill -SEGV`). The worker restarted
it 2 seconds later, its state showed `restarts: 1`, and calls from the phone
reached the worker again.

## KDE Connect's own app

The tester later said that the app that hung was the visible KDE Connect app,
opened in the headset while they browsed its settings. Measured on the Frame:

- Frame Control doesn't make that app reachable. The bundled copy's
  `.desktop` files and binaries stay in
  `~/.local/share/frame-control/kdeconnect/root`. That's outside every
  launcher path and `PATH`, so neither SteamOS nor KDE Connect's own pairing
  notification ("Open", "View key") can start it. The Frame has no other KDE
  Connect: there's no system package and none on Flathub.
- KDE Connect's settings app from the bundle was run off-screen against the
  daemon and worker, opened on the phone's page. Its main thread kept
  answering within 0.02 s while a phone was approved (with the old 22-reload
  lockdown and with the new one) and while kdeconnectd crashed and was
  restarted.
- Closing it left kdeconnectd and the worker running.

So the hang the tester saw wasn't reproduced. The app they opened was probably
a KDE Connect they installed themselves. If its `kdeconnectd` is at
`/usr/lib/kdeconnectd`, Frame Control uses that one instead of its own.

## Not covered

- A real Android phone and real Wi-Fi.
- Messages appearing in the headset: SteamVR was idle.
- Upstream's other icon crash (an icon arriving after KDE's popup has closed,
  `fcae49c5`). It didn't reproduce with an icon arriving 9 s late.
