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

## What would change the verdict

Two tests would settle the open rows above:

1. A Samsung phone with DeX, plus a Frame with the root helper above, answering
   invitations with `join`. This shows whether the root route reaches DeX.
2. Without root, the same phone on its **Smart View** screen while the Frame
   connects to it (the steps in [the evidence](evidence/miracast-p2p-2026-12-19.md#frame-starts-the-connection-works)).
   If the phone lists the Frame and starts RTSP when the user picks it, the
   no-root route is worth building.
