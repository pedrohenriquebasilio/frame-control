# Android phone screen in SteamVR

**Experimental.** Stream a phone to [Frame Control in VR](headset-app.md)
over a trusted Wi-Fi network. The headset handles pairing, video and optional
touch control. Once the panel and its tools are ready, you can leave the
computer at home. You need an Android 11 or newer phone that supports
[Wireless debugging](https://developer.android.com/tools/adb#wireless-android11-command-line).

**Pair only your own devices.** Android debugging grants broad shell access
to the Frame even when viewing only. Other people may see your screen in
headset recordings or streams. If you don't want to grant debugging access,
try [Wireless display](miracast-receiver.md) with a compatible sender.

## Get ready before travelling

1. From the desktop app, use **Tools → Frame Control in VR** to install or
   update the panel. Open it in the SteamVR dashboard.
2. Under **Android phone**, choose **Set up phone screen → Prepare tools**.
   The first download needs internet access (about 2.6 MB). Once the pairing
   form appears, you can choose **Stop** and the verified tools stay cached.
3. On the phone, enable [Developer options](https://developer.android.com/studio/debug/dev-options#enable)
   if needed. Typically you tap **Build number** seven times in **About phone**.
   On a Galaxy, look under **Software information**.

## Mirror a phone

1. Put both devices on the same trusted Wi-Fi. Public or guest networks
   often prevent devices from reaching each other. Unlock your phone.
2. Choose **Set up phone screen → Prepare tools**. On Android open
   **Developer options → Wireless debugging**. Enable it for this network
   and choose **Pair device with pairing code**.
3. In the headset, enter the **IP address and port** from that small pairing
   dialog, including the colon. Select the code field and enter the six
   digits. The number pad works without a keyboard. Choose **Pair phone**.
4. Return to the main **Wireless debugging** page on the phone. Enter just
   the **port** after the colon in **IP address & port**. This second port
   is different. Each setup step allows five minutes, but Android may expire
   the code sooner.
5. Leave touch unchecked for viewing only, or enable **Allow taps, drags and
   scrolling** for this session. Choose **Mirror phone**. Use the phone's
   on-screen keyboard by tapping the mirrored keys.
6. Choose **Stop**. On the phone, select this pairing under **Paired devices**,
   choose **Forget**, and turn off **Wireless debugging** when finished.
   The Frame discards its key. Reconnecting takes a fresh code.

If pairing fails, open a fresh code and check the two ports. The Frame accepts
only private IPv4 Wi-Fi addresses and requires a TLS upgrade. Legacy ADB on
port 5555 is unsupported. Some devices or work profiles restrict capture
or input. If touch fails, use view-only mode. Protected content may appear
black. Audio, clipboard sync, physical keyboard forwarding and multitouch
are unavailable. The phone can sleep normally.

## What runs

**Prepare tools** caches digest-checked downloads in
`~/.cache/frame-control/phone-screen` on the Frame. The cache can be removed
while the panel is closed. The [pinned files](../ui/frame_phone_adb.py)
come from Debian 13's signed ARM64 package index (ADB 34.0.5 and libraries)
and the [scrcpy 5.1 release](https://github.com/Genymobile/scrcpy/releases/tag/v5.1)
(server only). Each use checks SHA-256 again. No root access, changes to
system packages or Wi-Fi Direct setup are required.

A private ADB process uses a fresh temporary home and Unix sockets. USB,
emulator discovery and mDNS are disabled. Pairing details travel in the
authenticated panel's POST body and a private socket. They aren't passed
on a command line or included in status or diagnostics. The phone runs
scrcpy from a temporary file. The headset sends H.264 to one sandboxed
viewer on loopback using a single-use ticket. In view-only mode scrcpy
starts without a control socket. Stop, closing the viewer, loss of panel
contact or a four-hour limit ends the session. If disconnected during
startup, an inert server file may remain in the phone's temporary directory.

## With a PC or Mac

You can also pair from **Pair Devices Using Wi-Fi** in Android Studio.
Use the [official scrcpy release](https://github.com/Genymobile/scrcpy/releases/tag/v5.1)
on that computer, with just your intended wireless device connected to ADB.
For viewing only, run

```sh
scrcpy --select-tcpip --no-audio --no-clipboard-autosync --no-power-on --no-control --verbosity=error
```

Omit `--no-control` to send input. Use [Mac in the headset](mac-in-headset.md)
to show the scrcpy window or [PC in the headset](pc-in-headset.md) to show
the Windows desktop. A shared desktop exposes everything on that screen.
Stop sharing, quit scrcpy, disconnect in Android Studio and forget the
computer on the phone. The computer manages its own debugging key.

## Checks on 2026-12-20

- The installed 0.4.75 candidate on the Frame served the phone controls.
  A separate loopback test server using the installed bundle and a fresh
  profile rejected an invalid key, downloaded and checked the tools,
  reached the pairing form's ready state and stopped with no temporary
  Android session left behind.
- On a physical Frame, the isolated ARM64 ADB helper started with a fresh
  key and zero devices. It handled refused pairing and reached a simulated
  Android service over a loopback TLS connection. The helper exited and its
  temporary directory was removed.
- On an Android 15 emulator using its existing transport, scrcpy produced
  720 × 1600 H.264 that FFmpeg decoded in both modes. A video reset over the
  control socket produced another keyframe. Both temporary files were removed.
- Headless Chrome ran the panel against a simulated phone. The number pad,
  sandboxed WebCodecs playback, center click mapped to touch down/up and Stop
  worked. The official Linux desktop scrcpy client also opened the simulated
  display in both modes and sent touch only with control enabled.
- [Offline tests](../tests/test_phone_screen.py) cover permissions, digest
  failures, expiry, plaintext rejection, rotation, input and teardown.
- Successful wireless pairing with a real phone, Galaxy behavior, wearer
  interaction in SteamVR and the PC/Mac end-to-end route remain unverified.
