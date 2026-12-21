# Phone notifications in the headset

**Tools → Phone notifications** shows your Android phone's notifications and
calls in the headset while you play. It's off until you turn it on.

The phone runs the free **KDE Connect** app. It pairs with the KDE Connect that
Frame Control already copies to the Frame for the keyboard and trackpad (see
[streaming.md](streaming.md)), and a small Frame Control worker on the Frame
shows what the phone sends as a SteamVR notification. Nothing else is installed
on the phone or the Frame, and it needs no root.

## Set it up

1. In Frame Control, open **Tools → Phone notifications** and choose **Turn on**.
   The first time, Frame Control copies KDE Connect to the Frame if the keyboard
   and trackpad haven't already. The card then shows the name the Frame uses in
   KDE Connect.
2. On the phone, install **KDE Connect** from Google Play or F-Droid.
3. Put the phone on the same Wi-Fi as the Frame, or connect the Frame to the
   phone's hotspot. KDE Connect uses UDP and TCP port **1716**; networks that
   keep devices apart (guest or "client isolation" Wi-Fi) block it.
4. In the phone's KDE Connect app, find the Frame's name and tap
   **Request pairing**. If it isn't listed, use **Add devices by IP** in the
   app's menu and type the Frame's IP address.
5. Within about 30 seconds the request appears in the card (and as a message in
   the headset) with a key. Check the key matches the one the phone shows, then
   choose **Approve**. Frame Control verifies the displayed key again before
   accepting. If it changed, compare the new request. Choose **Reject** if
   you did not ask or the key doesn’t match.
6. When the phone's KDE Connect app asks, let it read notifications. Calls need
   its phone permission too.
7. **Test headset alert** checks that SteamVR can show messages. The test runs
   entirely on the Frame, even if your phone is disconnected.

## If alerts stop

Frame Control manages KDE Connect in the background on the Frame. You can
close KDE settings. After a headset restart, open **Tools → Phone notifications**
once to start forwarding again.

- **Waiting for the Frame** means Frame Control can't check the headset yet.
  When the connection returns, the card refreshes automatically.
- **Waiting for KDE Connect** means the headset helper hasn't answered.
  The worker checks about every five seconds and restarts KDE Connect if
  it stops. The card counts restarts during the current worker session.
- **Not connected** means the phone is still paired. Get both devices back
  on the same Wi-Fi and open KDE Connect on the phone. If alerts stop when
  the phone locks, check whether Android restricts background battery use
  for KDE Connect under **Settings → Apps → KDE Connect → Battery**.
- **Connected** confirms the link. Android controls which alerts it sends.
  Check notification access, the apps selected in KDE Connect and, for
  call alerts, the Phone permission. Frame Control can't see these settings.

## What shows in the headset

| From the phone | In the headset |
|---|---|
| A new or changed notification | `App: Title — text` (up to 200 characters), or `Notification from App` with **App name only** |
| An incoming call | `Incoming call: Sam` (the contact, else the number), or `Incoming call` with **App name only** |
| A missed call | `Missed call: Sam`, or `Missed call` |
| A phone asking to pair | `Phone pairing request from Pixel 8 (key 822d5c02). Approve it in Frame Control.` |

- Notifications the phone marks silent are skipped, including the ones it sends
  again each time it reconnects, so there's no burst when you come back in range.
- The same notification with the same content shows once.
- When KDE Connect reports a dismissal or disconnect, Frame Control drops
  matching notifications still waiting for SteamVR. An alert already on
  screen can stay until its turn ends.
- SteamVR shows one of these messages at a time, for about 10 seconds. That is
  the rate limit: calls and pairing requests take the next turn, and
  notifications that arrive while a message is up collapse into the newest
  one, which ends with `(+N more)`. The others count as skipped.
- Family & comfort reminders share the same slot. If a phone message is up,
  the reminder waits for it instead of being lost.
- Only paired phones count. Frame Control's own keyboard-and-trackpad
  connections, which KDE Connect also lists as phones, are never shown, offered
  for pairing or changed.

## What a paired phone can do on the Frame

KDE Connect normally gives a paired phone every feature, including moving the
Frame's pointer, reading the Frame's clipboard, sending files, browsing the
Frame's files and running commands. Frame Control switches those off for each
phone when you approve it, before KDE Connect loads them, and checks again every
time the worker starts. A phone keeps only:

- notifications and calls (`kdeconnect_notifications`, `kdeconnect_telephony`),
- **Find my phone** from the card (`kdeconnect_findmyphone`),
- ping, battery and signal strength (`kdeconnect_ping`, `kdeconnect_battery`,
  `kdeconnect_connectivity_report`).

**Unpair** in the card removes a phone; it works while the phone is connected,
because KDE Connect 24.02 on the Frame can hang unpairing a device that's away.
You can always remove the Frame from the phone's KDE Connect app instead.

## Privacy

- **App, title and text** shows what the phone's notification says, so it
  appears in anything that captures or streams the headset view (Capture & Live,
  OBS, screenshots, clips, a Twitch stream). Choose **App name only** while
  streaming or when others can see the view. Changing privacy drops queued
  messages. A message already visible may stay until its current turn ends.
- Notification content, phone numbers and contact names are shown, never stored
  or sent anywhere else: the worker keeps only how many it showed or skipped and
  the last error, in `~/.local/state/frame-control/phone/state.json` on the Frame.
- The setting is `~/.config/frame-control/phone.json` on the Frame.
- While phone notifications are on, KDE Connect keeps running on the Frame and
  can be found by devices on the same network, as it is while the keyboard and
  trackpad are in use. **Turn off** stops it (unless the keyboard and trackpad
  are still in use).

## Limits

- KDE Connect (24.02) shows call alerts only. To answer or decline in VR,
  enable the separate experimental [Bluetooth call controls](headset-app.md#phone-calls-experimental).
  Ringer muting is unavailable.
- **Android only.** KDE Connect on iPhone can't send notifications or calls.
- Windows Phone Link and Samsung DeX aren't involved. KDE Connect works alongside
  them.
- Replies, notification actions and pictures aren't shown.

## Testing status

**We haven't tested a real phone ourselves.** On 19 December 2026 a simulated Android
phone (a script speaking KDE Connect's protocol from the Frame itself) was
used with the real KDE Connect 24.02.2 daemon and SteamVR on a real Frame
(SteamOS 0.5.7). Frame Control's own `/api/phone` handler ran on a Linux PC.
Checked there:

- Off by default: a status check started nothing on the Frame.
- Turning it on started KDE Connect and the worker. The pairing request
  appeared in the card with the first 8 characters of the daemon's
  verification key, a prompt showed in the headset, and **Approve** paired it.
- After approval the phone kept only the six plugins listed above.
- A notification, an incoming call, **Find my phone**, **App name only**,
  **Unpair** and **Turn off** worked. A silent notification didn't show. A
  burst of 6 notifications showed as 2 messages, with 4 skipped.
- A Family & comfort reminder sent during a phone message showed once that
  message had gone.
- The keyboard and trackpad still paired, and KDE Connect stayed running after
  they disconnected while phone notifications were on.

"Showed" means SteamVR's `vrcmd` reported success. Nobody was wearing the
headset, so legibility wasn't checked. A real Android phone, real calls and
real network discovery are still untested. Details and the run log:
[evidence/phone-notifications-2026-12-19.md](evidence/phone-notifications-2026-12-19.md).

### KDE Connect crashing with a real phone (21 December 2026)

The first tester with a real phone (a Samsung foldable) reported KDE Connect on
the Frame crashing after pairing, while the phone kept losing its connection.
A simulated phone that sends notifications with icons as the Android app does
reproduced a crash in KDE Connect 24.02.2 itself (a segmentation fault in its
notifications plugin). It happens when a notification's icon download fails
after the phone drops off Wi-Fi or clears that notification, and the phone then
sends a notification with the same icon. KDE fixed this after 24.02. Frame
Control works around it by keeping each failed icon's file in place, so KDE
Connect never looks for the failed download again. Approving a phone also made
KDE Connect ask the phone 22 to 39 times in a second to send every notification
again, once for each plugin switched off. Now it asks once. With the change, the
same flows ran on a real Frame without a crash. Details:
[evidence/phone-notifications-crash-2026-12-21.md](evidence/phone-notifications-crash-2026-12-21.md).

Automated tests (`tests/test_phone.py`, `tests/phone_ui.cjs`) replay real
`dbus-monitor` output from the Frame against a fake KDE Connect D-Bus, a fake
`vrcmd` and a fake `dbus-monitor`, and check the card's escaping and polling.
