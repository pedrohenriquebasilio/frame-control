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
leave **Live** on, the desktop app reuses the OBS video for **Headset view**.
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

Frame Control, the game and OBS can run on different computers on the same
home network. Frame Control forwards the stream the headset has already
encoded; it does not decode or show the video unless **Live** is on.

1. On the OBS computer, find its private IPv4 address, for example
   `192.168.1.20` (Windows: `ipconfig`; macOS: System Settings → Network →
   Details; Linux: `ip -4 addr`). A Tailscale `100.x` address also works.
2. In Frame Control, open **OBS setup**, choose **Send to → Another computer on
   my network**, enter that address, then click **Start OBS source**. The
   status shows `Sending … to udp://192.168.1.20:15099`.
3. In OBS on the other computer, add a **Media Source**, clear **Local File**,
   set **Input** to `udp://0.0.0.0:15099` and **Input Format** to `mpegts`.
4. Let OBS receive through that computer's firewall. Windows usually asks the
   first time OBS listens. Allow **Private networks** only. If it did not
   ask, allow `obs64.exe` for inbound UDP on private networks in Windows
   Defender Firewall. On macOS, allow incoming connections for OBS if asked.

**The stream is not encrypted or password-protected.** Anyone who can capture
traffic on your network can watch it, including your room if passthrough is
showing. Use it only on a home or private network you trust. Frame Control
accepts only private addresses (10.x, 172.16–31.x, 192.168.x, 169.254.x and
100.64–127.x). It never sends to the internet, a hostname, or a multicast or
broadcast address. Prefer wired Ethernet for both computers. Over Wi-Fi, a
lost packet shows as a brief smear in the picture until the next keyframe,
about every two seconds.

If OBS stays blank, check that both computers are on the same network, that
the address is the OBS computer's (not the Frame's), and the firewall. To test
without OBS, run `ffprobe -v error -show_streams udp://0.0.0.0:15099` on the
receiving computer while Frame Control sends.

From a source checkout, add `--receiver 192.168.1.20` to
`python3 scripts/obs-headset-source.py`.

**Why not NDI?** NDI is proprietary. Its free SDK cannot send the headset's
H.264 without decoding and re-encoding every frame, and its licence terms do
not fit this project. [OBS on another computer: NDI and direct-from-headset
options](obs-network-output.md) explains this, records the test of an
encrypted SRT stream sent straight from the headset, and recommends SRT as
the next step.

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

The headset view reaches OBS about **0.9 seconds** after it changes in the
headset (median 919 ms, 841–1083 ms over 8 runs,
OBS 32.2 on Linux, with the current Frame Control). Frame Control 0.4.73 and
earlier took 0.9–2.4 seconds,
depending on when OBS opened the source. The Frame, SSH and the relay take
under 0.1 seconds of this; the rest is OBS's Media Source decoding and
buffering. Lower OBS settings such as `fflags=nobuffer`, `analyzeduration` or
0 MB network buffering did not make it faster in testing, and 0 MB broke the
sound. See the [latency measurements](evidence/obs-latency-2026-12-19/README.md).

The headset's own sound stays with its picture (it led by about 45 ms in
testing). A camera or microphone on your computer is ahead of the headset by
about the delay above. To line them up:

1. Start Frame Control's source, then show the Media Source. The delay is set
   when OBS opens the source and stays the same until it is reopened, so line
   things up after this and check again whenever you reopen it.
2. **Camera:** right-click the camera source → **Filters** → **+** under
   Effect Filters → **Video Delay (Async)**. Start at **900 ms**. (Render Delay
   stops at 500 ms, too short here.)
3. **Microphone:** **Edit → Advanced Audio Properties**, then set the
   microphone's **Sync Offset** to the same value. A positive offset delays it.
4. Record a short test: clap in front of the camera while the headset shows
   something that moves at the same moment, such as a controller tap. Adjust
   both values together in steps of about 50 ms until they match, then record
   again.

If the headset's own sound is early in your test, hide the Media Source, set
a positive Sync Offset on it, then show it again. OBS 30 ignored an offset
changed while the source played. On 2026-10-25, OBS 30 needed +480 ms here;
OBS 32.2 with the current helper needed none.

Your computer, OBS version and hardware decoding change the delay, so measure
your own setup rather than copying a number. Windows and macOS OBS, and OBS
with GPU rendering, have not been measured.

## Recover a blank source

Start Frame Control's source before adding or activating the OBS Media Source.
After Stop/Start or a connection failure, hide and show the Media Source, or
reopen its properties and click OK, to reopen its UDP receiver. Keep only one
receiver on a port. If another application owns 15099, stop the relay, choose
another port in **OBS setup**, and change the OBS Input to match. Sending UDP
packets does not confirm that OBS has received or decoded them.

A stalled stream ends with an error. Wake or reconnect the Frame and press
Start again; automatic reconnection is not implemented. Standby can produce
valid but blank frames, so it does not necessarily trigger a packet timeout.
A fully suspended Frame cannot be woken over an unavailable SSH connection.
