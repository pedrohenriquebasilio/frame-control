# Miracast receiver: why the Frame isn't one yet

A user asked to see their phone in the headset, using Samsung DeX wireless or
Smart View on the road and Windows **Connect** (Win+K) at home. Both send the
screen over Miracast, so the Frame would have to be a Miracast receiver. This
page explains how far the Frame gets and what stops it. The raw checks are in
[the 19 December evidence](evidence/miracast-p2p-2026-12-19.md).

**Short answer:** the hardware can do it, and Frame Control without root
cannot. The Wi-Fi chip, the Wi-Fi Direct link, hardware H.264 decode and the
panel display all work. A phone or PC, though, can't see the Frame in its list
of screens, and it can't start a session with the Frame. The only route around
that is a one-time root change to the Frame's networking, which Frame Control
doesn't make today.

There is now an **experimental companion route** (see
[Experimental companion receiver](#experimental-companion-receiver)). A
separate Linux machine with a dedicated Wi-Fi radio does the Wi-Fi Direct and
Miracast work. The cast then shows in the Frame's existing panel viewer.
Only simulated senders have been tested. No phone or Windows PC has cast to
it yet.

## What works on the Frame

| Piece | Status | Evidence |
|---|---|---|
| Wi-Fi Direct in the chip and driver (WCN785x, `ath12k`) | **Verified.** `iw list` shows `P2P-client`, `P2P-GO` and `P2P-device`, two channels at once | [evidence](evidence/miracast-p2p-2026-12-19.md#radio-and-driver) |
| Wi-Fi Direct without root | **Verified**, through NetworkManager from the user's systemd session. Plain SSH gets `auth` instead of `yes` | [evidence](evidence/miracast-p2p-2026-12-19.md#who-may-drive-p2p) |
| Finding a nearby Miracast source and reading its Wi-Fi Display info | **Verified** | [evidence](evidence/miracast-p2p-2026-12-19.md#frame-finds-a-miracast-source-works) |
| A Wi-Fi Direct link that the Frame starts, with home Wi-Fi kept up | **Verified.** The Frame became group owner with `10.42.0.1/24` and the peer pinged it | [evidence](evidence/miracast-p2p-2026-12-19.md#frame-starts-the-connection-works) |
| Hardware H.264 decode | **Verified.** ffmpeg's `h264_v4l2m2m` uses `iris_decoder`. Throughput not measured | [evidence](evidence/miracast-p2p-2026-12-19.md#hardware-h264-decode-works) |
| Showing a stream as its own SteamVR panel | **Verified** for Mac in the headset. A Chromium window decodes 1080p H.264 with WebCodecs at about 60 fps | [how-the-frame-works.md](how-the-frame-works.md), [mac-in-headset.md](mac-in-headset.md) |

The media side of a receiver is ordinary work. A source sends H.264 in MPEG-TS
over RTP after an RTSP exchange on port 7236. Frame Control could demux that
and feed the existing `ui/mac-view.html` viewer, so the panel, placement and
laser input would carry over.

## What stops a phone or PC from connecting

In every Miracast flow, the phone or PC starts the session. First, the Frame
has to answer Wi-Fi Direct discovery with a Wi-Fi Display IE that says "I'm a
screen". Then it has to accept the request that the sender makes.

On the Frame, `wpa_supplicant` does that work, and its D-Bus API and control
socket accept root only. A non-root program has to go through NetworkManager.
NetworkManager's P2P support is built for the other direction:

- It advertises Wi-Fi Display IEs only while it connects to a peer that it
  has already found and chosen. It clears them afterwards. When idle, the
  Frame shows up with no name and no Wi-Fi Display information, so cast lists
  skip it. (**Verified** on the Frame and in the NetworkManager 1.52 source.)
- It never answers a request that someone else starts. It has no handler for
  GO negotiation requests, provision discovery or invitations. (**Verified**
  in the source.)
- It always connects with `go_intent=7` and `join=false`. It can't join a
  group that the phone already runs. (**Verified** in the source.)

Each sender needs something that list rules out:

| Sender | What it needs from the receiver | Without root |
|---|---|---|
| Samsung DeX wireless and Smart View | It lists receivers found by Wi-Fi Direct. A working Linux DeX receiver, [ubuntu-samsung-dex-sink](https://github.com/samidushka/ubuntu-samsung-dex-sink) (tested on a Galaxy S25 Ultra with One UI on Android 16), shows that Samsung sends a P2P invitation. The receiver must answer with `P2P_CONNECT <phone> pbc join` and a GO intent of 0. Stock MiracleCast ignored the invitation and needed a patch | **Blocked.** No idle sink IE, no invitation handling, no `join` |
| Stock Android cast | Wi-Fi Direct discovery of a sink, then the phone starts the connection | **Blocked.** No idle sink IE, and incoming requests go unanswered |
| Windows **Connect** (Win+K) | Microsoft fills the list from Wi-Fi Direct discovery ([Microsoft](https://learn.microsoft.com/en-us/surface-hub/miracast-over-infrastructure)) | **Blocked**, for the same reason |
| Windows over the home network (MS-MICE) | The video goes over normal Wi-Fi or Ethernet. Discovery still uses Wi-Fi Direct beacons, which must carry a Microsoft vendor attribute with the receiver's host name ([MS-MICE Host Name attribute](https://learn.microsoft.com/en-us/openspecs/windows_protocols/ms-mice/6e5b1418-4487-4a89-8dde-f787c36e5eea)). The receiver also publishes `_display._tcp` over mDNS and listens on TCP 7250 | **Blocked.** NetworkManager can't add vendor elements to Wi-Fi Direct frames. mDNS alone reaches Linux senders such as GNOME Network Displays, not Windows (**inferred** from Microsoft's description) |

### HDCP and Samsung extensions

- **HDCP:** not needed for mirroring or DeX. MiracleCast has no HDCP, and the
  DeX receiver above works on it. Protected video, such as some streaming
  apps, would stay black or refuse to play. (**Inferred.**)
- **Samsung extensions:** beyond plain Miracast, the known extra is the
  invitation flow. DeX also expects a receiver that reports 1080p or more.
  (**Inferred** from the DeX receiver's settings.)

### Input back to the phone (UIBC)

Miracast carries input back over UIBC. The receiver lists the input types
it supports in its RTSP reply. The sender returns a TCP port, and the receiver
sends mouse, keyboard or touch events to it. The DeX receiver above drives
DeX with a mouse and keyboard this way. On the Frame, laser clicks and scrolls
would map onto UIBC events. UIBC only matters after a session starts, so it
doesn't change the verdict.

## Ways forward

| Route | What it takes | Reaches | Risk |
|---|---|---|---|
| **Root helper for Wi-Fi Direct** | A one-time `sudo` step by the user adds a D-Bus policy file under `/etc/dbus-1/system.d/` that gives `steamos` access to `fi.w1.wpa_supplicant1`. Frame Control then sets sink IEs, answers invitations with `join`, and adds the MS-MICE vendor attribute. A DHCP client on the group interface is also needed when the phone is group owner. To undo, delete the file and reload D-Bus | DeX, Smart View, Win+K, probably MS-MICE | Changes system networking. It shares `wpa_supplicant` with NetworkManager, whose P2P device must stay idle. It's unclear whether `/etc` changes survive SteamOS updates. No Samsung phone or Wi-Fi Windows PC was available to test it |
| **The Frame starts the link** (no root) | The Frame watches for a phone that is scanning for screens, then connects to it with sink IEs. The Frame shows up on the phone for at most 45 s, and the user must pick it in time | Maybe Smart View and Win+K | Untested with a real phone or PC. Android probably shows an "Invitation to connect" prompt for a connection that it didn't start, and its cast screen probably starts a session only for a device that the user picked (both **inferred**). Samsung's invitation flow is still unanswered |
| **USB receiver box** | A small Linux board plugged into the Frame's USB-C port. The board runs the Miracast receiver itself, as root, on its own Wi-Fi chip with good P2P support. It appears to the Frame as a USB network adapter (CDC-NCM, built into the Frame's kernel) and passes the H.264 stream and UIBC input through to Frame Control. The Frame needs no root | DeX, Smart View, Win+K, on the road too | Hardware to build. Whether the port switches to host mode for a gadget, how much battery it draws and whether NetworkManager configures the link were not tested. An off-the-shelf Miracast dongle plus an HDMI capture stick can't work: the Frame's kernel has no UVC driver (`CONFIG_USB_VIDEO_CLASS` unset) |
| **scrcpy over wireless debugging** (recommended next) | Android 11 or later with **Wireless debugging** on. An `adb` binary in `~` on the Frame (none ships today) or on the user's computer. Frame Control decodes scrcpy's H.264 into the existing viewer | Any Android 11+ phone, with touch and keys | No Miracast. The phone must allow debugging. Whether Samsung opens DeX on scrcpy's virtual display (`--new-display`) is untested |
| **PC in the headset** (exists) | Frame Control on Windows | Windows desktops | Already shipped as an experiment. See [pc-in-headset.md](pc-in-headset.md) |

For the user who asked: at home, **PC in the headset** already puts a Windows
desktop in a panel. For the phone, scrcpy is the next route that works
without changing the Frame's networking.

## Experimental companion receiver

This route keeps the Frame's own networking untouched. A Linux machine near
you (a laptop, a small board) acts as the receiver, and Frame Control shows
the cast as a panel in the headset. It's an opt-in command: the app never
starts it, and the whole thing stops with Ctrl-C. Tracked in
[issue #1021](https://github.com/saphid/frame-control/issues/1021).

### What it has

| Piece | File | What it does |
|---|---|---|
| Discovery and approval | `ui/frame_miracast_p2p.py` | Drives a `wpa_supplicant` on a *dedicated* radio over its control socket. Advertises the radio as a Miracast primary sink. Asks you on the controlling terminal (sender names shown with control characters removed) before accepting any sender, unless you named its P2P address with `--allow`. Joins as a group client, or joins the sender's group when it sends an invitation (the Samsung DeX pattern). Gets an address with busybox `udhcpc`, then writes the sender's RTSP address to a handoff file that only you can read |
| Session | `ui/frame_wfd.py` | Pure-Python sink: RTSP M1–M7, M16 keep-alive, IDR request, teardown, RTP/MPEG-TS to H.264 access units, UIBC pointer and scroll |
| Receiver | `ui/frame_miracast_agent.py` | Connects out to the sender, takes RTP only from that sender's address, and serves the existing viewer protocol on 127.0.0.1 behind Frame Control's token and one-use tickets |
| Panel | `ui/frame_miracastview.py` | Reuses Mac in the headset's SSH tunnel, panel launcher and `ui/mac-view.html` |

### Why it's written here, not borrowed

The Miracast session layer is small, and the Wi-Fi Alliance's revision table
lists only editorial changes since v2.0 (2017). Version 1.1 (2014) added HDCP
2.2, and 2.0 (2017) added Release 2. Wi-Fi Direct itself is left to
`wpa_supplicant`, which ships on almost every Linux system. The receiver
libraries we compared (checked 2026-12-20):

| Option | Role | Activity | Why not |
|---|---|---|---|
| MiracleCast | Sink and source, C, LGPL | Last push 2026-03-10, 99 open issues | Replaces the radio's whole supplicant setup with its own daemons and DHCP, as root. Samsung's invitation needs an out-of-tree patch. Its player is its own, so the video would still have to be rerouted to the Frame |
| lazycast | Sink, Raspberry Pi | Last push 2025-04-14 | Tied to the Pi's video player |
| GNOME Network Displays | Source only | Active | Sends, doesn't receive |
| fluxcast | Source only | Active | Sends, doesn't receive |

### Set it up (dedicated radio only)

Use a Wi-Fi radio that nothing else uses, such as a USB adapter whose
`iw list` shows `P2P-client` and `P2P-GO`. The helper refuses a radio that
is connected to a network or already has a Wi-Fi Direct group. Don't point
it at your main Wi-Fi.

Two steps need root, and both act on that radio only. Step 1 starts its own
`wpa_supplicant`. Step 2 gives the Wi-Fi Direct group interface an address.

1. Start a separate `wpa_supplicant` on that radio, with a control directory
   of its own. The config sets the display device type and push-button
   pairing. The helper doesn't set these two over the control socket,
   because `wpa_supplicant` can't read them back for restoring:

   ```sh
   cat > /tmp/frame-p2p.conf <<'EOF'
   ctrl_interface=DIR=/run/frame-p2p
   update_config=0
   device_name=Frame
   device_type=7-0050F204-1
   config_methods=virtual_push_button
   EOF
   sudo wpa_supplicant -B -Dnl80211 -i wlan1 -c /tmp/frame-p2p.conf
   ```

2. Run the approval helper:

   ```sh
   sudo python3 ui/frame_miracast_p2p.py --ctrl /run/frame-p2p/p2p-dev-wlan1 \
     --name "Frame" --handoff /run/user/$(id -u)/frame-miracast.json
   ```

3. In another terminal, as yourself, show casts in the headset:

   ```sh
   python3 ui/frame_miracastview.py --experimental --frame frame \
     --source-file /run/user/$(id -u)/frame-miracast.json
   ```

4. On the phone or PC, pick **Frame** in the cast list, then answer `y` in the
   helper's terminal.

To undo, press Ctrl-C in both terminals, then stop only that radio's
`wpa_supplicant` through its own control directory:

```sh
sudo wpa_cli -p /run/frame-p2p -i wlan1 terminate
```

On exit the helper stops advertising. It removes only the groups it started
and restores the settings it changed, even when setup failed part way.

### Tested so far

| Check | Result | Evidence |
|---|---|---|
| Real Frame shows a cast as its own panel | **Verified 2026-12-20**, Frame build `20261103.6153824`. A simulated sender on lxso2 sent ffmpeg's 1080p30 H.264 over RTP/MPEG-TS. The panel opened 2.3 s after **Show**, and the headset's viewer reported 612 frames decoded in 20 s. Afterwards no viewer process was left. The headset was in standby, so the screenshot was blank and isn't used as evidence | [companion evidence](evidence/miracast-companion-2026-12-20.md) |
| Discovery, approval, refusal and cleanup with real `wpa_supplicant` 2.10 on two simulated radios (`mac80211_hwsim`) in a throwaway VM | See the evidence file for which scenarios passed | [companion evidence](evidence/miracast-companion-2026-12-20.md) |
| Real radio control and cleanup (spare Intel radio on lxso2, dedicated `wpa_supplicant` 2.10, helper without root) | **Verified 2026-12-20**: advertising set, `P2P_LISTEN` accepted, every saved value restored and the WFD IE cleared. No phone or PC took part | [companion evidence](evidence/miracast-companion-2026-12-20.md#physical-radio-control-and-cleanup-no-over-the-air-sender) |
| Protocol, demuxer, UIBC, approval policy and the control-socket boundary | 43 unit, loopback and pseudo-terminal tests, `tests/test_miracast.py` | — |

### Limits

- **No real sender yet.** No phone, Samsung DeX or Windows **Connect** has cast to it. DeX and Win+K are **not** claimed.
- **Push-button pairing only.** PIN requests are ignored, and some Windows PCs ask for a PIN. Anyone nearby can try to connect, but nothing is accepted without your `y` or `--allow`. A P2P address can be spoofed, so `--allow` trusts any device that claims that address.
- **Group client only.** If the sender makes the receiver the group owner, the helper drops the group, because that would need a DHCP server.
- **No audio.** LPCM is advertised, as the spec requires, and then dropped.
- **Input:** left click, drag and scroll go back over UIBC when the sender offers it. Keys aren't sent. How phones interpret UIBC scroll units is untested.
- **No HDCP.** Protected video stays black.
- **Latency:** each frame is handed on when the next one starts, which adds one frame.

## What would change the verdict

Two tests would settle the open rows above:

1. A Samsung phone with DeX, plus a Frame with the root helper above, answering
   invitations with `join`. This shows whether the root route reaches DeX.
2. Without root, the same phone on its **Smart View** screen while the Frame
   connects to it (the steps in [the evidence](evidence/miracast-p2p-2026-12-19.md#frame-starts-the-connection-works)).
   If the phone lists the Frame and starts RTSP when the user picks it, the
   no-root route is worth building.
