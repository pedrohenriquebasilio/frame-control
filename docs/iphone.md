# Frame Control for iPhone

The iPhone (and iPad) app does what the desktop app does, from the phone:
headset view and live video, battery and status, screenshots, Steam games,
Android apps and their display settings, sideloading, files, clipboard,
Flatpaks, and power. Source: [`ios/`](../ios).

## Get the beta

[Join the public TestFlight beta](https://testflight.apple.com/join/9xjW91g6)
on your iPhone or iPad. Install Apple's TestFlight app, then open the invitation
and follow its instructions. You need a reachable Steam Frame with Developer
Mode enabled and a Developer Mode user password set. See [Pairing](#pairing)
below for the connection steps. A Mac and Xcode are needed only to build from
source, not to install through TestFlight.

## How it works

An iPhone can't run Python or `ssh`, but the Frame can. So the app:

1. connects to the Frame over SSH itself (the [Citadel](https://github.com/orlandos-nl/Citadel)
   Swift SSH library), with its own ed25519 key from the Keychain;
2. copies Frame Control's server and helpers (`ios/scripts/make_frame_bundle.py`,
   4.6 MB, 3.6 MB of it the KDE Connect the keyboard and trackpad use) to
   `~/.cache/frame-control/<version>` on the Frame, once per version;
3. starts `ui/server.py` there with `FRAME_LOCAL=1`. It listens only on the
   Frame's own 127.0.0.1, and it stops when the phone disconnects (`--exit-on-eof`);
4. tunnels to it through the SSH session and shows the same page as the desktop
   app, in a web view. The page carries a fresh key each session, which the
   server requires on every request.

With `FRAME_LOCAL=1`, every `ssh frame COMMAND` the server runs goes to
`ui/local-bin/ssh`, which runs the command on the Frame directly (rsync uses it
as its transport too), so the desktop and phone share one code path. Android
display settings use `podman exec` into each Lepton container instead of adb,
which the Frame doesn't have.

The app server stops after the phone disconnects. An explicitly started
[comfort session](family-comfort.md) keeps its timer and headset reminders running
until the session ends or is cancelled; phone notifications require the app to
remain connected and running. The copied
files stay in `~/.cache/frame-control` (delete it any time).

## Pairing

On the Frame, turn on Developer Mode and set a user password (Steam Settings →
System, then Developer → Set User Password). The app looks for the Frame on your
network; enter that password once, then confirm the Frame's SSH fingerprint. The
password is sent only after you confirm. To use a particular address, open **Other ways
to connect** and type `frame.local`, an IP or a Tailscale name.
The app adds its own key to `~/.ssh/authorized_keys` and remembers the Frame's
host key; the password isn't saved. If you already reach the Frame over SSH,
**Or add the key yourself** shows the phone's key to paste into
`authorized_keys`, and connects without a password.

### Finding the Frame

The app follows [How the apps find the Frame](finding-the-frame.md). The address
you typed or last used is tried first and wins if it answers. If it doesn't, the
app looks for the Frame's Bonjour advertisement, then tries the last IP that
worked, `frame.local`, and finally a scan of the phone's own Wi-Fi network. If
several Frames answer during setup, you choose.

After pairing, the app looks the same way when the saved address stops working,
for example because the Frame got a new IP. It reconnects only to a device with
the host key it saved, so you don't pair again. Pairing with a device that has a
different key asks first, and the password isn't sent unless you agree.

Valve's tap-to-approve devkit pairing isn't used: it only takes RSA keys, and
the Frame's OpenSSH 9.7 rejects the SHA-1 RSA signatures the Swift SSH library
makes.

## What's different on the phone

| Desktop | iPhone |
|---|---|
| Drop files anywhere | Tap **Send to Frame** (or Add a game) and pick files; folders need zipping |
| Screenshots save to `~/Pictures/SteamFrame` | Save opens the share sheet: Save Image puts it in Photos |
| SSH and SFTP open a terminal | They open an app that handles `ssh://` / `sftp://` (Blink Shell, Termius) |
| Steam Link, remote desktop | Open the Steam Link and Windows App apps |
| Sleep, restart, shut down ask in a terminal | The page asks for the Developer Mode password |
| Compatibility reports kept on the computer | Kept on the Frame (`~/.local/share/Frame Control`) |

## Building

```sh
cd ios
xcodegen generate          # after changing project.yml
open FrameControl.xcodeproj
```

The build packs the Frame bundle from the checkout, so the phone always runs
the page and server from the same commit. Running on a phone needs your own
signing team in Xcode (Signing & Capabilities).

## TestFlight beta

The existing Frame Control App Store Connect app is `6822547223`, with bundle
ID `com.saphid.framecontrol` under Apple team `NJZUMEA4BN`. The repository
does not contain its signing credentials. Use `ios/scripts/testflight.sh` on a
Mac with Xcode and an App Store Connect API key with upload access. Keep the
`.p8` key outside the checkout. The script makes an unsigned device archive,
then asks Xcode to sign the exported IPA for App Store Connect. This worked
through Xcode's managed distribution signing without a local Apple
Distribution identity. The key is used only for export and upload.
Select an Xcode installation with the iOS device SDK before running it; on a
Mac with multiple Xcode versions, set `DEVELOPER_DIR` to the intended
`Xcode.app/Contents/Developer` directory.

Set `FRAME_IOS_TEAM_ID`, `FRAME_ASC_KEY_ID`, `FRAME_ASC_ISSUER_ID`, and the
absolute `FRAME_ASC_KEY_PATH` to that account's values. Set
`FRAME_IOS_OUTPUT` to an absolute build directory. Set `FRAME_IOS_VERSION`
to the intended app version and `FRAME_IOS_BUILD` to a new, unused integer
build number. Then run, in order:

```sh
ios/scripts/testflight.sh archive
ios/scripts/testflight.sh export  # inspect the signed IPA before upload
ios/scripts/testflight.sh upload
```

`archive` verifies the bundle ID, version, and build number in the unsigned
archive. `export` verifies the IPA's Apple Distribution signature, team,
non-debuggable Store profile, bundle ID, version, and build number. `upload`
rechecks that IPA before Xcode signs and submits the same archive to App Store
Connect. Confirm processing and tester access there. The simulator CI job
checks a separate, unsigned build and does not upload a beta. The
[0.4.59 TestFlight upload evidence](evidence/ios-testflight-0.4.59-2026-11-05.md)
records the verified build.

## Verified

<img src="img/iphone-tabs.jpg" alt="The four tabs in the iPhone app, connected to a Frame" width="900">

In the iOS Simulator (iOS 26.5) against a real Frame, 2026-09-27: the app connected
with its key, copied the bundle over SFTP, started the server on the Frame and
showed all four tabs with live data. In the app's web view, Capture returned a
headset still and Live played H.264 video at 31 fps (WebCodecs works in
WKWebView). Through the app's tunnel: status, games, Steam library, Android apps,
screenshots, a file upload (checked on the Frame), a background install job, and
the power password check (a wrong password is refused). The server on the Frame
exits within seconds of the app closing.

Against Valve's own Steam Frame OS (SteamOS 0.3.0 build 20260922.5152327, the
`rootfs-A` partition of the Frame recovery image, run with its own sshd; see
[tests/frame-container](../tests/frame-container)), and a Holo Core stand-in:
pairing with the password (key added with the right
permissions, host key pinned, password stored nowhere), the power password
check (a wrong or missing password refused; the right one reaches `systemctl`),
a changed host key refused with "Pair with the Frame again", and a wrong
pairing password reported the same way.

Also verified in the Simulator against the Frame (2026-09-27): the setup screen
found the Frame by itself over Bonjour (`frame · 192.168.1.237`); a paired app
waiting for a sleeping Frame connected 4 s after it answered; an upload from the
app's web view landed in `~/Downloads`; the share sheet offers Save Image
(needs `NSPhotoLibraryAddUsageDescription`, now declared); an install link opens
the confirm dialog and downloads nothing until Install; Steam Link without the
app installed opens its App Store page.

Things iOS asks the first time: **Local Network** (tap Allow, or the app can't
see the Frame), and **Paste** when you send the iPhone's clipboard (tap Allow
Paste, or set Settings → Apps → Frame Control → Paste from Other Apps → Allow).
Sending text to the Frame's clipboard, or copying the Frame's to the phone
(**Type on the headset → Copy the headset's clipboard**), needs the desktop
panel open in the headset, as on the desktop app.

Finding the Frame, 2026-12-21, in the Simulator (iOS 26.5) with a real Frame on
the network: starting from an address that doesn't resolve, setup found the Frame
over Bonjour, with another device's dead addresses advertised beside it. With Bonjour and `frame.local` turned off in a test, the network
scan found it in 14 s. An app paired with a different key refused the Frame at
its new address, and asked before pairing with a different key. Checked only by
automated tests: choosing between several Frames, and accepting the saved key at
a new address. Not checked: a full reconnect to a real Frame whose address
changed, and the Local Network prompt on a physical iPhone.

Not yet exercised: Android display changes through podman (no Android app was
running), a real sleep/restart/shut down on the Frame, and a physical iPhone.

Debug builds have Simulator test hooks (`FRAME_TEST_HOST`, `FRAME_TEST_PAGE`,
`FRAME_TEST_JS`, and the tunnel URL in the app's Caches folder); release builds
don't.

## Family and comfort

The shared Home card sets session limits, breaks and check-ins; **Cast to this
screen** is in Home's **Right now** card. **Enable / test notifications** requests iOS notification
permission and sends a local test. These are local notifications, not APNs push;
iOS background suspension can interrupt phone alerts. The headset timer still
runs. See [the behavior and verification limits](family-comfort.md).
