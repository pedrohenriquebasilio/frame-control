# Frame Control in the headset

**Experimental, Frame OS 0.5.6 and 0.5.7.** Tools → Frame Control in VR installs a local
panel in SteamVR's dashboard. It is a way to reach Frame Control while wearing
the headset, independent of Decky's Quick Access Menu. The panel starts only
after you opt in; its server binds to `127.0.0.1` and it uses a normal user
service. Installation leaves the root filesystem and Steam client unchanged.

[Android phone screen](phone-screen.md) mirrors an Android 11+ phone over
trusted Wi-Fi with optional touch control. Pairing uses Wireless debugging
and grants broad access to the phone. Prepare the tools before travelling.

The optional [Wireless display](miracast-receiver.md) receiver starts off.
It asks for the Developer Mode password each time you start listening.
Only its Wi-Fi Direct helper needs `sudo`. Video stays on the headset.
A physical Frame accepted video and stereo audio from a Linux test sender.
Sound and input start off. A real Galaxy remains unverified.

The companion copies its bundled UI over the existing trusted SSH connection.
On the Frame, `frame-control-headset.service` runs a loopback server and one
Chromium app window on gamescope. The window receives a dedicated `STEAM_GAME`
id, so SteamVR registers `valve.steam.desktopgame.2001947813` as a dashboard
panel. **Show in SteamVR** requests that dashboard tab; the wearer can select
it again from SteamVR's dashboard. Closing the panel stops its browser and
server. The service is not enabled at boot.

The page shows battery, free home storage and SteamVR status.
The **Large status screen** uses large read-only values for battery, SteamVR,
free home storage and Frame OS, with a refresh button and clear unknown values.
It is an at-a-glance view, not a crash diagnosis or a Decky plugin page.
The headset must still be worn to verify that a person can see and use it.

The page can request SteamVR's main Game Mode dashboard, list and force quit a running game after an
unsaved-progress confirmation, save an OpenVR screenshot to
`~/Pictures/FrameControl`, and record the SteamVR mirror to
`~/Videos/FrameControl`. Recordings have a 20-minute limit and use a separate
work folder from desktop Frame Control's recorder; they may have no audio if
the monitor source is unavailable. Captures made in standby can be dark.

The page also discovers extensions from
`~/.local/share/frame-control/extensions` and opens them in sandboxed iframes.
It offers the version 1 read-only `capabilities` and `status` bridge from
[the extension guide](extensions.md). Installing an extension still means
copying its folder to the Frame; the panel does not download third-party code.

The opt-in [Framey loader](framey-loader.md) hosts compatible Decky plugin
panels and settings in a separate sandboxed iframe on this SteamVR page. The
existing official Decky store manager installs and removes their code. The
frontend host is browser-tested, but wearer-visible VR use remains unverified.

The panel also lists Decky plugins and can install, update, or remove compatible
plugins from the official store when the opt-in managed loader is running.
Each change asks for confirmation. The Frame VR shell does not show Decky's
Steam Deck Quick Access Menu. Framey's separate panel can show compatible
plugin pages, settings, local routes, and local toasts, but these controls
still need a worn-headset check. The [compatibility table](decky-frame.md)
separates backend loading from VR use. Authors can use the
[Frame plugin and extension guide](frame-plugin-author.md).

The per-run UI key is passed in the URL fragment, removed from the address bar after load,
and sent in the `X-Frame-UI` header. The key is absent from the HTTP request
line and server log. The usual host/origin and anti-framing checks still apply.

## Battery and audio during play

Choose **Battery & audio glance** in the headset panel. In SteamVR, use
**Dock on Left Controller** or **Dock on Right Controller** and adjust **Size**
before closing the dashboard. This reuses the Frame Control panel. It leaves
the separate [performance HUD](vr-utilities.md) alone.

The glance shows headset charge, charging state, default output volume and
mute state. **−5%** and **+5%** step from the current output level, even if
you used the headset buttons since the last refresh. **Mute** toggles output
sound. Opening the view makes no audio changes. The glance shows no headphone
battery figures and does not use the microphone. If you enabled phone calls,
call controls take the place of volume controls until the call ends.
Missing or stale readings clear automatically. Output controls need a fresh
reading. **Back** or Escape stops the glance and returns to the panel.
Use SteamVR to change docking. Visibility and input during play still need
a worn-headset check.

## Phone calls (experimental)

Pair one phone in Bluetooth settings and enable **Phone calls** for the
Frame on the phone. Leave the Frame mic and speakers selected in SteamOS.
Open **Phone calls** in the VR panel and choose **Enable for this session**.
The panel checks the existing hands-free connection. No caller names or
numbers appear. Incoming alerts appear inside this panel only.

Choose **Answer** or **Decline** for an incoming call, or **Hang up** during
a call. Answering may open the microphone and play the call aloud. If the
phone keeps the sound, choose **Use Frame mic and speakers** when offered,
or select the Frame in the phone’s audio menu. Check the phone if the
panel cannot confirm both audio links. Manage multiple calls on the phone.

**Turn off controls** or close the panel to stop checking for calls. This
leaves the call and its current audio route alone. Use the phone to switch
back. Frame Control does not pair devices, change audio defaults or install
Bluetooth services. Other apps, including screen recorders, may capture
system sound.

[Hardware and simulation results](evidence/phone-calls-2026-12-20.md)
cover Frame OS 0.5.7 capability checks and a simulated phone. Calling with
a physical phone and audio quality remain unverified.

## Real Frame test, 2026-10-25

On Frame OS 0.5.6, build `20261022.6153909`, the opt-in install started the
user service, served `/headset`, read live `/api/status` from the browser, and
registered a mapped Chromium window with SteamVR under the dedicated overlay
key. The server rejected a request with the wrong UI key. A read-only status
probe reported the user service running and the overlay registered.

The unworn headset was in standby (`activity_level` 3). SteamVR reported the
new overlay as `not_visible` even after `ShowDashboard`. An OpenVR stereo
screenshot was a uniform dark frame. The documented temporary wake attempt
(`power.turnOffScreensTimeout` 5 → 3600, `--handlewakeup`, `ShowDashboard`)
still left the overlay `not_visible`; the setting was restored to 5 and the
dashboard hidden. The X window's `xwd` image was black too. These observations
prove panel creation and page/API execution, **not wearer-visible pixels or
laser/controller input**. A worn-headset check is still required before
describing the panel as visually verified.

The test then removed the managed service and app bundle. Its unit became
inactive, port 47813 closed, the SteamVR overlay disappeared, and the Frame's
battery was 100%. Steam and SteamVR were left running. The browser profile and
extensions folder were deliberately kept.

A second test on the same build installed the expanded panel with the
`headset-glance` example extension. The headset's authenticated loopback API
returned live status (99% battery), discovered and served the extension, and
listed no running games. The Game Mode dashboard request succeeded; an invalid
force-quit app ID was rejected with HTTP 400. Screenshot and recording actions
saved a PNG and a 3.6 MB MP4 in the headset user's folders. The recording
reported an audio source. The per-run UI key was absent from the server log.
After another wake and dashboard request, SteamVR still reported the panel
`not_visible`. No wearer-visible screenshot or controller interaction was
obtained. The test removed its example extension and captured media, then
uninstalled the service. The unit, port, bundle and overlay were absent after
removal; Steam and SteamVR remained running.

## Remove

Use **Tools → Frame Control in VR → Remove**. If the companion is unavailable,
run:

```sh
ssh frame 'systemctl --user stop frame-control-headset.service; rm -f ~/.config/systemd/user/frame-control-headset.service; systemctl --user daemon-reload; rm -rf ~/.local/share/frame-control/headset/bundle; rm -f ~/.local/share/frame-control/headset/receipt.json ~/.local/share/frame-control/headset/server.log'
```

That command removes only Frame Control's managed panel code. The Chromium
profile remains in `~/.local/share/frame-control/headset/profile` so local
extension data is not discarded. Inspect and delete that folder separately if
you no longer want it. Third-party extensions are in
`~/.local/share/frame-control/extensions` and are never removed by this tool.
