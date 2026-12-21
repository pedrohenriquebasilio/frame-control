# Headset view in OBS

Frame Control can send SteamVR's headset mirror and the Frame's output audio to
OBS on a Windows, macOS, or Linux computer. The helper uses the same `/dev/video99` video
source and default-output monitor as **Capture & Live → Record**. By default
it sends an MPEG-TS stream to OBS on this computer, and Frame Control opens no
port to the LAN or internet. To run OBS on a different computer, see
[OBS on another computer](#obs-on-another-computer).

1. Connect to the Frame and start SteamVR. OBS runs on the computer; the Frame
   already has `ffmpeg`.
2. In the **Frame Control desktop app**, open **Capture & Live** and click
   **Start OBS source**. Keep Frame Control open; **Stop OBS source**, switching
   headsets, or quitting the app closes its SSH stream. It uses the selected
   headset's active verified SSH route (including alternate LAN IPs and
   Tailscale) and the app's bundled helper.
3. Expand **OBS setup** in the app to copy the Input URL and format. The port
   can be changed before Start if another program uses 15099. Use that same
   port in OBS. The sender cannot identify which program is listening.
4. In OBS, add a **Media Source**, clear **Local File**, set **Input** to
   `udp://127.0.0.1:15099`, and set **Input Format** to `mpegts`. The source
   carries video and AAC audio. Use OBS's audio mixer to choose monitoring and
   recording levels.

You can turn **Live** off while the OBS Media Source keeps streaming. If you
leave **Live** on with UDP, the desktop app reuses the OBS video for **Headset view**.
The preview can take up to one keyframe interval (half a second) to join.
Stopping OBS restores the separate Live stream. **Desktop** panel previews
use a different image and stay separate.

If you use OBS **Window Capture** of Frame Control, keep **Live** on so the
window keeps updating.

**Windows needs Frame Control 0.4.67 or later.** Earlier Windows versions do
not show **Start OBS source**, so nothing is sent and an OBS Media Source stays
blank. Check your version in **Privacy & updates** and update there.

### If the OBS source is blank

1. Check the status next to **Start OBS source**. It must say **Sending … to
   udp://127.0.0.1:15099** (or your port). If it shows an error, fix that
   first; OBS cannot show anything until this says Sending.
2. Use a **Media Source**, not a Browser Source. A Browser Source would show
   the whole app, and the app's local address changes each time it starts. In
   the Media Source, **Local File** must be
   cleared, **Input** must match the port in **OBS setup** exactly, and
   **Input Format** must be `mpegts`.
3. Start Frame Control's source first. Then hide and show the Media Source, or
   open its properties and click OK, so that OBS opens the stream again.
4. Look at Frame Control's live view. If it is black too, the headset is idle
   or unworn; wake it and wear it.
5. If you use **Window Capture** of the Frame Control window instead, set
   **Capture Method** to **Modern (WGC)** (called **Windows 10 (1903 and up)**
   before OBS 33) and do not minimize the window. **Legacy (BitBlt)** can show
   a black window. Window Capture has no
   headset sound and shows the app around the view.

From a source checkout, you can instead install `python3` on the computer and
run:

   ```sh
   python3 scripts/obs-headset-source.py
   ```

Ctrl+C stops the checkout helper. The app closes a control pipe when you click
Stop or quit; the helper then closes its SSH child, including on Windows. Encoding runs on the Frame; the computer does not need FFmpeg. The desktop
app bundles Python and enables **Start OBS source** on Windows, macOS, and
Linux, using Windows' OpenSSH Client (`ssh.exe`) on Windows. A source checkout
needs Python 3.8+ and OpenSSH Client, and still works standalone with
`--frame <alias>`.
If no first packet arrives within 20 seconds, or an active stream sends no
packet for 10 seconds, the helper closes SSH and shows an error instead of
leaving **Start OBS source** waiting or a frozen source running indefinitely.
The desktop app can [retry after a stall](#recover-a-blank-source) if you opt in.

To share the OBS view in a call, see the short
[Discord setup guide](streaming-to-discord.md).

`--height 1080 --fps 60` increases quality and Frame CPU use. The default is
720p30. `--port 15100` selects another port; use the same port in
OBS. If the Frame's PulseAudio monitor cannot be read, the helper exits with
an error. Use `--no-audio` only when a silent view is useful. To inspect the
stream without OBS, run `ffprobe -v error -show_streams
udp://127.0.0.1:15099` in a second terminal while the helper is running.

This is the composited, undistorted one-eye **SteamVR mirror**, not a raw
passthrough camera feed. The mirror may be blank when the headset is idle or
unworn. **Room passthrough is verified** in this mirror and the saved OBS/MP4 outputs
on SteamOS 0.5.6 after a safe SteamVR wake. Check the picture before sharing;
other games and modes may differ.
The helper does not send a microphone. It sends to one OBS receiver, on
this computer or on [another computer](#obs-on-another-computer). **Verified 2026-10-25:** the helper bundled in the Linux AppImage
sent a real Frame stream to OBS 30's Media Source. OBS recorded 37.6 seconds
with H.264 video and AAC audio; a brief 440 Hz tone played to the Frame's
default output was present in the saved audio. The headset was in standby, so
the video showed the standby mirror. That initial check did not assess listening quality, A/V sync or active
passthrough. The full validation below supersedes those gaps with measurements
and a positive passthrough result, while listening remains unverified. See the
[test evidence](evidence/obs-media-source-real-2026-10-25.md).
The [follow-up Linux/Frame transport check](evidence/obs-followup-2026-10-25.md)
measured packet continuity and a short MP4 recording on the current SteamOS
build. The newer [full OBS validation](evidence/obs-validation-2026-10-25.md)
records more than three minutes and measures audio, sync, latency and cleanup.

## OBS on another computer

Frame Control, the game and OBS can run on different computers. Leave **Live**
off to avoid decoding video in Frame Control. Streams can include your room
through passthrough and the headset's output sound.

In **Capture & Live → OBS setup**, choose **Another computer on my network**.
Enter the OBS computer's private IPv4 address, for example `192.168.1.20`.
Find it with `ipconfig` on Windows, System Settings → Network → Details on
macOS, or `ip -4 addr` on Linux. Use an address reachable from the sender.
Frame Control accepts private IPv4 ranges, 169.254/16 and 100.64/10
(including Tailscale). Hostnames, public addresses and multicast are refused.

### Encrypted SRT from the headset

This is the default for another computer. The Frame must be able to reach
the OBS computer directly. A working SSH connection to the headset alone
doesn't establish that route.

1. Choose a port (default 15099). Allow inbound UDP to OBS on that port from
   the headset on your private network. Keep internet port forwarding off.
2. Click **Copy private SRT URL**. Transfer it privately to the OBS computer.
   It includes a random passphrase. OBS can save it in scenes or logs, and
   clipboard history may retain it. Keep those private.
3. **Open the listener in OBS first.** Add a **Media Source**, clear
   **Local File**, paste the whole URL into **Input**, set **Input Format** to
   `mpegts`, and click OK. Make sure the source is active.
4. Click **Start OBS source** in Frame Control. Keep the app open. If the
   connection fails, check the address, firewall, and SRT support in OBS and
   on the headset. Reopen the listener, then start again. Frame Control
   never retries over unencrypted UDP.

The app remembers your destination and IP address. It keeps the passphrase
in memory only. After a reload, changing receiver, or switching transports,
copy a fresh URL into OBS. If you change the port, update the URL in OBS too.
**Live** runs a separate capture in this mode and can increase headset load.

### Unencrypted UDP from this computer

Use this only on a network you trust. Anyone on the network path could watch
and hear the stream, and other devices on the LAN could inject packets.
Select **Unencrypted UDP from this computer** explicitly. This computer must
be able to reach the receiver. Restrict the receiver's firewall to UDP from
this computer on the selected port, on private networks only.

Click **Start OBS source** first. Then in OBS add a **Media Source**, clear
**Local File**, set **Input** to `udp://0.0.0.0:15099` (or the chosen port)
and **Input Format** to `mpegts`. The desktop app forwards the encoded
packets. It cannot confirm that OBS received them. Prefer wired Ethernet.
Over Wi-Fi a lost packet can spoil the picture until the next keyframe,
up to half a second later. The app returns to encrypted SRT for remote
destinations after a reload.

From a source checkout, `--receiver 192.168.1.20` selects this UDP relay.
For encrypted direct mode add `--srt` and pipe a randomly generated
passphrase (64 lowercase hex digits followed by a newline) into stdin.
The matching OBS input is
`srt://0.0.0.0:15099?mode=listener&pbkeylen=32&enforced_encryption=1&passphrase=YOUR_PASSPHRASE`.
Keep the actual passphrase out of shell history and command arguments.

[Network output and verification](obs-network-output.md) covers the SRT and
UDP checks and why the free NDI SDK cannot send this H.264 stream unchanged.

## SteamOS / Steam Machine PC host

Use **Desktop Mode** on the SteamOS PC. Download the Linux x86_64 AppImage to
your home folder. Make it executable and open it there; SteamOS has a
read-only system root, so these steps do not use `apt` or change `/usr`:

```sh
chmod +x ~/Downloads/Frame-Control-linux-x86_64.AppImage
~/Downloads/Frame-Control-linux-x86_64.AppImage
```

If AppImage mounting reports a FUSE error, try
`APPIMAGE_EXTRACT_AND_RUN=1 ~/Downloads/Frame-Control-linux-x86_64.AppImage`.
This extracts to writable temporary space and needs enough free disk space.
Set up the Frame's SSH connection in Frame Control, then use **Start OBS
source** before you add or activate OBS's Media Source. Install OBS as the
`com.obsproject.Studio` Flatpak through Discover or your normal user Flatpak
setup. In that OBS Media Source, clear **Local File**, set **Input** to
`udp://127.0.0.1:15099`, and set **Input Format** to `mpegts`. Make a short
recording and check both picture and sound before a stream. Use **Stop OBS
source** in Frame Control when done.

The OBS Flatpak's published manifest includes `--share=network`, which is
needed for its local UDP receiver. Check your installed permissions with
`flatpak info --show-permissions com.obsproject.Studio` if OBS receives no
packets. Frame Control's helper sends to loopback on this PC; it does not
require an open LAN port or an OBS plugin. The PC does not need a system
`ffmpeg` package for the helper; encoding runs on the Frame.

**Test limit:** The v0.4.27 AppImage launched on an Ubuntu 24.04 x86_64 host
under Xvfb. Its helper sent H.264 and AAC from a real Frame to a local UDP
receiver on that host. No SteamOS 3.9.5 PC, Steam Machine, Flatpak OBS runtime,
read-only-root host, or physical display was available for this check. The
SteamOS steps and Flatpak receiver therefore remain **untested on SteamOS**.
See the [test record](evidence/obs-steamos-host-2026-10-25.md).

## Known issue: game audio in OBS

A Frame owner [reported](https://x.com/AzizahStellazio/status/2114147449468293171)
that OBS **Game Capture / Application Audio Capture** can lose game audio when
the headset turns on. OBS support attributed this to Valve/SteamVR. Frame
Control cannot change that game-audio routing. If it happens, use Frame
Control's **Start OBS source** and OBS **Media Source** steps above to capture
the headset view and its output audio. You can also try OBS **Desktop Audio
Capture** for the computer's output, then check its meter and a short test
recording before you stream. Do not leave two active sources for the same audio
unless you want duplicate sound.

The real Frame/OBS check above proved that a synthetic tone from the Frame's
output reached the Media Source recording. It did **not** use a running game,
listen to the audio, reproduce the reported Game Capture failure, or measure
audio/video sync. Real game audio while the headset is awake remains unverified.

## Delay, and lining up a camera and microphone

Over local UDP the headset view reaches OBS about **0.9 seconds** after it changes in the
headset (median 919 ms, 841–1083 ms over 8 runs,
OBS 32.2 on Linux, with the current Frame Control). The earlier 0.4.73 helper took 0.9–2.4 seconds,
depending on when OBS opened the source. The Frame, SSH and the relay take
under 0.1 seconds of this; the rest is OBS's Media Source decoding and
buffering. Lower OBS settings such as `fflags=nobuffer`, `analyzeduration` or
0 MB network buffering did not make it faster in testing, and 0 MB broke the
sound. See the [latency measurements](evidence/obs-latency-2026-12-19/README.md).

A separate camera and microphone can each have a different delay. Measure
them after the Media Source opens and again if it reconnects.

1. In OBS, start with the camera delay and mic offset at zero. Make a short
   test recording of a controller tap visible in the headset and on camera
   and audible on the mic.
2. In a video editor, find the headset tap. Count how many frames earlier
   the camera shows it and how many frames earlier the mic waveform peaks.
   In **OBS setup → Align a camera and separate microphone**, enter the
   recording frame rate and each count. Leave a missing or late source
   blank. A positive delay would make a late source later.
3. On the camera, open **Filters → + → Video Delay (Async)** and enter the
   camera result in milliseconds. In **Edit → Advanced Audio Properties**,
   set the mic's **Sync Offset** to the mic result. The calculator converts
   each count to milliseconds (frames × 1000 ÷ recording fps). It does not
   change OBS settings.
4. Record again and check the tap. Adjust the two sources separately.
   The app clears your measurements on a restart. OBS can retain its
   previous settings, so reset them before measuring again.

If the headset's own sound is early in your test, hide the Media Source, set
a positive Sync Offset on it, then show it again. OBS 30 ignored an offset
changed while the source played. On 2026-10-25, OBS 30 needed +480 ms here;
OBS 32.2 with the current helper needed none.

Your computer, OBS version and hardware decoding change the delay, so measure
your own setup rather than copying a number. Windows and macOS OBS, and OBS
with GPU rendering, have not been measured.

## Recover a blank source

For SRT, [open OBS first](#encrypted-srt-from-the-headset).
For UDP, start Frame Control's source before activating the OBS Media Source.
After Stop/Start or a connection failure, hide and show the Media Source, or
reopen its properties and click OK, to reopen its UDP receiver. Keep only one
receiver on a port. If another application owns 15099, stop the relay, choose
another port in **OBS setup**, and change the OBS Input to match. Sending UDP
packets does not confirm that OBS has received or decoded them.

Before Start, you can enable **OBS setup → Reconnect after sleep for this
session** for local UDP or encrypted SRT. Keep the OBS Media Source active.
If a working stream stops, wake the Frame. The app tries the same destination
up to three times per Start, waiting 3, 10 and 20 seconds between attempts.
It starts no new attempt more than 90 seconds after a drop. **Stop OBS
source** cancels retries. Output sound and room passthrough may resume
automatically, so stop before taking a private break.

Recovery requires a pinned headset, the same SSH route and an unchanged
Steam session. A Steam restart or a change to the login file can require a
fresh Start. The helper checks file metadata without reading Steam credentials.
Unencrypted LAN output, standalone scripts and initial connection failures
require manual Start. Check the OBS picture and audio meter after recovery.
If still blank, reopen the Media Source as above.

Standby can keep sending valid black frames. This does not trigger recovery.
A fully suspended Frame cannot be woken over an unavailable SSH connection.
