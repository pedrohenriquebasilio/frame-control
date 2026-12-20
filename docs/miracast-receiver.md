# Wireless display in the headset

**Experimental.** Frame Control can run a Miracast receiver on the Frame's
own Wi-Fi radio. The headset handles pairing, playback and the panel locally.
After installation, casting needs no USB accessory or companion computer.
A Linux test sender discovered a physical Frame and streamed 1080p video and
stereo audio to it. The sender received keyboard reports after opt-in.
Some video frames were lost during playback.
We have not verified a cast from a Galaxy phone or Windows PC. See the
[on-headset checks](evidence/miracast-headset-2026-12-20.md) and
[tracking issue](https://github.com/saphid/frame-control/issues/1021).

## Try a cast

1. Install or update [Frame Control in VR](headset-app.md) from **Tools**.
   Open its SteamVR dashboard panel.
2. Choose **Wireless display → Set up casting**. Enter the Frame's Developer
   Mode password and choose **Start listening**. Normal Wi-Fi may slow down.
3. Within two minutes, look for **Steam Frame** on a Miracast sender. On a
   compatible Galaxy, try **Smart View** first and then wireless **DeX**.
   Google Cast and AirPlay use different protocols.
4. Check the device name and address. Choose **Accept cast** only if you
   started that request. A nearby sender can claim any name. A request
   expires after 30 seconds. **Decline** ends the session.
5. The picture opens muted and view-only. Choose **Play audio** to hear the
   sender. Choose **Enable pointer and keyboard** to control it. The buttons
   reflect what the sender negotiated. Use **Mute audio** or **Stop control**
   independently. Escape and switching away from the viewer also stop control.
6. **Stop casting** returns to Frame Control. Closing Frame Control also
   stops the session. If the helper reports incomplete cleanup, restart
   the headset before trying again.

The viewer uses H.264. Protected video, PIN pairing and groups that require
the Frame to act as the access point are unsupported. Sessions end after
four hours. A sender that only supports Google Cast will not see this display.

## What runs with elevated access

The headset asks for the password on each start. It passes it to `sudo`
on standard input and clears the field. Only the isolated Python networking
helper runs with elevated access. It uses the existing `wpa_supplicant`
control socket and accepts a single approval through an inherited pipe.
It checks the peer address, restricts configuration to the new Wi-Fi Direct
group and adds a host route to the sender. It refuses an overlapping route.
The sender's DHCP settings cannot change the default gateway or DNS.

On SteamOS 0.5.7, NetworkManager removes a Wi-Fi Direct group when it has
no matching activation. After you accept a request, the helper creates an
in-memory NetworkManager profile for that peer, with auto-connect and IP
configuration disabled. If the sender already owns the group, the helper
checks that its own profile is configuring and switches the pending
negotiation to a join. Stopping removes that profile and revokes the peer's
temporary authorization. Declining stops listening without blocking a future
request from the same device.

The helper stops on loss of the existing Wi-Fi connection or closure of
the command pipe. It removes the group and restores the advertisement and
settings it owns. There is no persistent service for casting, change to
sudoers, D-Bus grant or writable root filesystem requirement.

The ordinary headset user runs the stream receiver and browser. Playback
stays on the Frame between the receiver and the sandboxed viewer, which
connects to loopback with a short-lived ticket. The desktop and phone
servers reject the headset casting endpoint. The separate
[Linux companion](#experimental-companion-receiver) remains available.

## What works on the Frame

| Piece | Status | Evidence |
|---|---|---|
| Wi-Fi Direct in the chip and driver (WCN785x, `ath12k`) | **Verified.** `iw list` shows `P2P-client`, `P2P-GO` and `P2P-device`, two channels at once | [evidence](evidence/miracast-p2p-2026-12-19.md#radio-and-driver) |
| Wi-Fi Direct without root | **Verified**, through NetworkManager from the user's systemd session. Plain SSH gets `auth` instead of `yes` | [evidence](evidence/miracast-p2p-2026-12-19.md#who-may-drive-p2p) |
| Finding a nearby Miracast source and reading its Wi-Fi Display info | **Verified** | [evidence](evidence/miracast-p2p-2026-12-19.md#frame-finds-a-miracast-source-works) |
| A Wi-Fi Direct link that the Frame starts, with home Wi-Fi kept up | **Verified.** The Frame became group owner with `10.42.0.1/24` and the peer pinged it | [evidence](evidence/miracast-p2p-2026-12-19.md#frame-starts-the-connection-works) |
| Hardware H.264 decode | **Verified.** ffmpeg's `h264_v4l2m2m` uses `iris_decoder`. Throughput not measured | [evidence](evidence/miracast-p2p-2026-12-19.md#hardware-h264-decode-works) |
| Showing a stream as its own SteamVR panel | **Verified** for Mac in the headset. A Chromium window decodes 1080p H.264 with WebCodecs at about 60 fps | [how-the-frame-works.md](how-the-frame-works.md), [mac-in-headset.md](mac-in-headset.md) |

The sender sends H.264 in MPEG-TS over RTP after RTSP negotiation. Frame
Control extracts the video and feeds the existing `ui/mac-view.html` viewer.

### Sound and packet loss

When the sender selects LPCM at 48 kHz, the viewer can play signed 16-bit
stereo. The receiver validates the private audio header and passes complete
10 ms blocks to the viewer after you choose **Play audio**. The browser
schedules them by timestamp with a 40 ms initial buffer and a 150 ms cap.
A missing block leaves a gap. Other audio modes, including AAC and AC-3,
leave the video silent.

The receiver briefly holds out-of-order RTP datagrams at a gap (eight packets
or about 12 ms). It checks audio and video continuity separately. A damaged
video frame and pictures that depend on it are skipped. The receiver requests
a fresh keyframe and resumes there. The status counters distinguish missing
RTP packets, video and audio discontinuities, discarded pictures, and drops
at the viewer. See the [local replay results](#local-playback-checks).

## Why discovery needs permission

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
| Android devices with Miracast | Wi-Fi Direct discovery of a sink, then the phone starts the connection | **Blocked.** No idle sink IE, and incoming requests go unanswered |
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

The sender must select and enable a compatible input path. Generic Mouse
supports click, drag and scroll. SingleTouch supports click and drag.
For keyboards the viewer uses the standard HIDC Keyboard/USB report.
A sender offering only Generic Keyboard or Bluetooth keyboard will have
no keyboard control.

Only one viewer can control the sender at a time. The focused video canvas
forwards physical keys for letters, digits, punctuation, Shift, navigation
and editing. The sender decides the layout. The viewer sends no pasted text,
input-method composition or Ctrl, Alt or Meta shortcuts. It cannot read
the headset's separate password field. While control is on, the sender
receives your keys even if its screen shows a password prompt. Only enable
control for a device you trust. Disconnecting, losing viewer focus or a
change to the sender's input offer releases held keys and ends the grant.

## Other approaches

The [earlier feasibility tests](evidence/miracast-p2p-2026-12-19.md) used
a temporary NetworkManager connection initiated by the Frame. This route
can carry video but cannot accept Samsung's invitation. The headset helper
uses temporary access to the supplicant instead of giving every app owned
by `steamos` ongoing control of Wi-Fi.

A dedicated USB receiver board could do the networking elsewhere, but
the native path needs no board. An HDMI capture dongle would also need
a UVC driver absent on the tested build. For a Windows desktop, see
[PC in the headset](pc-in-headset.md).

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
| Session | `ui/frame_wfd.py` | Pure-Python sink: RTSP M1–M7, M16 keep-alive, IDR request, teardown, RTP/MPEG-TS to H.264 and LPCM, UIBC pointer, scroll and USB keyboard |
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
| Protocol, demuxer, UIBC, approval policy and the control-socket boundary | Unit, loopback and pseudo-terminal tests in `tests/test_miracast.py` | — |

### Limits

- **No real sender yet.** No phone, Samsung DeX or Windows **Connect** has cast to it. DeX and Win+K are **not** claimed.
- **Push-button pairing only.** PIN requests are ignored, and some Windows PCs ask for a PIN. Anyone nearby can try to connect, but nothing is accepted without your `y` or `--allow`. A P2P address can be spoofed, so `--allow` trusts any device that claims that address.
- **Group client only.** If the sender makes the receiver the group owner, the helper drops the group, because that would need a DHCP server.
- **Audio and input** depend on the sender's negotiated formats. Phone keyboard layouts and scroll units remain unverified.
- **No HDCP.** Protected video stays black.
- **Latency:** each frame is handed on when the next one starts, which adds one frame.

### Local playback checks

On Linux, a simulated sender replayed four seconds of 1080p30 H.264 with
400 stereo LPCM blocks. The clean replay preserved all 120 video frames and
400 blocks. The impaired replay swapped 12 adjacent pairs of RTP datagrams
and removed four datagrams, two from each stream.

| Impaired replay | Video frames matching the source | Damaged frames forwarded | Audio blocks recovered |
|---|---:|---:|---:|
| 0.4.74 | 106 | 14 | 0 |
| With reordering and loss recovery | 110 | 0 | 398 |

The receiver skipped two damaged pictures and eight dependent pictures.
FFmpeg decoded all 110 remaining frames without diagnostics. These counts
come from deterministic packet replay. A separate real-time loopback test in
a local Chromium viewer decoded 1080p, measured the two tones near 500 and
800 Hz in Web Audio and returned USB key reports only after opt-in. Real-time
playback also saw additional packet loss and viewer drops under load. These
tests do not establish wireless throughput, speaker output, worn input or
Galaxy and Windows compatibility.

To repeat the packet check with a generated test clip, use a fresh directory
and FFmpeg with libx264. The unit suite also runs this scenario with small
synthetic frames when the environment variable is absent.

```sh
dir=$(mktemp -d)
ffmpeg -f lavfi -i testsrc2=size=1920x1080:rate=30 -frames:v 30 -c:v libx264 \
  -preset ultrafast -tune zerolatency -bf 0 -g 30 -x264-params aud=1 \
  -f h264 "$dir/pattern.h264"
WFD_TEST_CLIP="$dir/pattern.h264" python3 -m unittest discover -s tests -p 'test_miracast*.py'
```

For a live test sender on loopback, run
`python3 tests/wfd_sim.py --av-clip "$dir/pattern.h264" --impair` and point
the test receiver at `127.0.0.1:7236`. Omit `--impair` for clean input.
The sender repeats the clip with stereo tones and records UIBC in memory.
Use only test keys.
