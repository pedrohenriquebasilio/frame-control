# OBS on another computer: NDI and direct-from-headset options

A streamer asked (Frame Control Discord, #feature-requests, 11 Dec 2026) for the
headset feed as an NDI source, so Frame Control, the game and OBS can run on
different computers without Frame Control rendering the video. This note
compares three ways to do that, records what was tested, and explains what
shipped.

| Option | What it is | Licence | Security | Status |
|---|---|---|---|---|
| (a) LAN receiver | The existing MPEG-TS relay sends to one private IPv4 address instead of 127.0.0.1 | No new code or dependencies (MIT) | Opt-in; plain UDP, unencrypted, one named receiver; Frame Control opens no listening port | **Opt-in** |
| (b) NDI output | Frame Control or the headset publishes an NDI source | Proprietary SDK; conflicts with an MIT/GPL distribution, see below | NDI discovery and streams are unauthenticated by default | **Not feasible now** |
| (c) Headset sends directly | The Frame's own `ffmpeg` sends SRT straight to OBS | Already on the Frame (`--enable-libsrt`) | AES with a passphrase | **Default for remote receivers** |

## (a) Optional LAN receiver for the UDP relay

**Capture & Live → OBS setup → Send to → Another computer on my network**
asks for the OBS computer's private IPv4 address (10.x, 172.16–31.x, 192.168.x,
169.254.x, or a 100.64/10 Tailscale address). Public addresses, hostnames,
and multicast addresses are refused. Use a single host address. The UDP socket
does not enable broadcast. Loopback stays the default for a fresh install.
Select **Unencrypted UDP from this computer** to use the relay on a LAN.

Frame Control still only forwards the packets the headset encoded. It does not
decode or render them unless you also turn on **Live**. OBS on the receiving
computer uses the same Media Source as before, with **Input**
`udp://0.0.0.0:15099` and **Input Format** `mpegts`. OBS's UDP input already
listens on every network interface, even when the URL says `127.0.0.1`
(checked with `ss -ulnp` against FFmpeg 6.1). The new step on that computer is
to let OBS through its firewall.

The stream has no encryption or password. Anyone who can capture traffic on
the network path can watch it, and anyone on the LAN can send packets to OBS's
port. That is why it is opt-in, limited to private addresses, and labelled in
the app. Multicast was left out on purpose: on Wi-Fi it is sent at the lowest
basic rate and floods every client.

## (b) Why not NDI

1. **The free SDK cannot carry the headset's H.264 without re-encoding it.**
   The headset sends H.264. The standard NDI SDK only sends uncompressed frames,
   which its runtime compresses to NDI's own codec (SpeedHQ). To send H.264
   unchanged ("NDI HX") you need the NDI Advanced SDK and a vendor/License ID
   from NDI for commercial use
   ([Advanced SDK codecs](https://docs.ndi.video/all/developing-with-ndi/advanced-sdk/using-h.264-h.265-and-aac-codecs),
   [licensing](https://docs.ndi.video/all/developing-with-ndi/advanced-sdk/licensing)).
   With the free SDK, Frame Control would have to decode every frame on the
   computer and re-encode it. That is the local rendering the request wanted
   to avoid, plus roughly 100–250 Mbit/s of 1080p network traffic instead of
   3–6 Mbit/s.
2. **The licence terms do not fit an MIT project that bundles GPL software.**
   The NDI SDK License Agreement (PDF dated 21 Aug 2025) says:
   - §2d: no SDK files may be redistributed unless the SDK documentation
     names them.
   - §3d: anyone who distributes a product that includes the SDK must do so
     under a licence that forbids modifying or reverse engineering the NDI
     parts, and that passes the same terms on to third-party developers.
   - §2b and §3h: the product must keep up with the latest SDK and stay
     fully NDI-compatible.
   - §1b(iii): Linux-based embedded devices are excluded unless you sign a
     commercial agreement. That makes an NDI sender on the headset itself
     doubtful even before packaging.

   FFmpeg removed its NDI device in March 2019 after NewTek shipped FFmpeg
   builds in breach of the GPL
   ([patch](https://patchwork.ffmpeg.org/patch/11263/)). So there is no
   GPL-clean FFmpeg route. The headset's `ffmpeg` and `x264` are GPL.
3. **What OBS users do today proves the cost.**
   [DistroAV](https://github.com/DistroAV/DistroAV) (GPL-2.0, formerly obs-ndi)
   ships no runtime. Every sending and receiving computer must install NDI
   Runtime 6.3 or later separately. Frame Control could do the same: load a
   user-installed `libndi` at run time and ship no NDI files. It would still
   need native bindings on Windows, macOS and Linux (x64 and arm64), work to
   track each new SDK release, and the decode/re-encode in point 1. Licence
   compliance for loading the runtime dynamically has not been reviewed by a
   lawyer.

**Recommendation:** do not build NDI. If demand grows, the only defensible
route is an optional, separately installed runtime that is loaded dynamically
and never bundled. Even then, the free SDK still forces a decode on the
computer.

## (c) Direct encrypted SRT from the headset

The Frame's `ffmpeg` is built with `--enable-libsrt` and lists `srt` as an
output protocol. On 19 Dec 2026 the headset (SteamOS, aarch64, Wi-Fi) ran the same capture and encode as the OBS helper and sent
MPEG-TS over SRT, as the caller, with a 32-byte passphrase key, to an FFmpeg
6.1 listener on another Linux x86_64 computer on the LAN. The
computer received H.264 1280×720 and AAC 48 kHz. The headset was idle, so the
picture was a still standby mirror (140 KB over 8 seconds). With a wrong
passphrase the connection was refused before any media flowed. Video quality,
latency, Wi-Fi loss, OBS itself and long runs were **not** tested.

### Current implementation

[Set up the OBS listener](obs-headset-source.md#encrypted-srt-from-the-headset)
before starting the sender. The headset calls that listener. It opens no
listening port. The desktop manages the session over the existing verified
SSH route and receives FFmpeg progress. Only the OBS computer receives the
SRT media. Live, if enabled, uses a separate capture.

The app generates 32 random bytes for the passphrase and copies a listener
URL only on request. The passphrase travels over stdin to the helper and
through SSH to Bash on the headset. FFmpeg reads a preset from a private file
descriptor. The passphrase stays out of sender command arguments,
environment, saved preferences and status messages. OBS can retain the
listener URL in its scene configuration and logs. Protect these and the
clipboard. Both endpoints request 32-byte keys and enforce encryption.
A failed connection never enables a UDP relay.

An advancing FFmpeg frame count triggers a reply over the SSH pipe.
On pipe closure or ten seconds without a reply the remote shell terminates
its encoder. This matters because the SRT output can outlive the control
connection. For [optional desktop recovery](obs-headset-source.md#recover-a-blank-source),
keep the OBS listener active. Retries use the original encrypted destination
and the same in-memory passphrase.

### Synthetic checks on 20 Dec 2026

- **Frame → LAN → Linux FFmpeg 6.1.1.** The integrated helper used real SSH
  and the Frame's FFmpeg 8.0.1. Generated test video and a 440 Hz tone
  replaced the mirror and monitor. The receiver bound only to a temporary
  DHCP lease in an isolated network namespace. It received three seconds
  of encrypted SRT. All 90 H.264 frames (1280×720) and 141 AAC frames
  (48 kHz) decoded without error. The helper was still running at Stop and
  exited successfully. A wrong passphrase and a listener without a
  passphrase were both rejected before any media arrived. The earlier
  headset loopback check also passed.
- A first attempt using the host's ordinary address timed out, including a
  UDP test datagram. The isolated receiver needed no host firewall or route
  changes. The DHCP client released its lease, the namespace was removed,
  and no headset FFmpeg processes remained. This LAN test used FFmpeg as
  the receiver. The separate OBS check below used loopback.
- In a network-isolated Linux container, OBS 32.2.0 ran under Xvfb with
  software rendering. The helper used a local Bash stand-in for SSH, the
  same FFmpeg output settings, and loopback for both transports. The inputs
  were a generated 440 Hz tone and 30 fps grayscale frames fed through a
  FIFO. The encoder scaled to 720p. The OBS Media Source used `mpegts`,
  software decoding and default buffering. For SRT it listened before Start.
  For UDP it opened about 650 ms after Start.
- Timings below run from writing a changed frame into the FIFO to detection
  in a 16×9 OBS Media Source screenshot using the
  [latency measurement helpers](evidence/obs-latency-2026-12-19/measure.py).
  Each row is one run with nine randomly spaced transitions. They include
  encode, transport, OBS buffering and screenshot polling. They exclude
  headset capture, a physical network, display and streaming-service delay.

| Transport | Transitions seen | Median | Range |
|---|---:|---:|---:|
| UDP | 9/9 | 944 ms | 897–1001 ms |
| Encrypted SRT | 9/9 | 1048 ms | 962–1068 ms |

A separate SRT run saw 9/9 transitions with a 1067 ms median. These short
runs establish playback with the integrated sender. They do not establish a
fixed latency difference. Windows, macOS, Wi-Fi loss and packaged app
interaction remain untested for direct SRT.

### Recovery check on 21 Dec 2026

On Linux, the desktop source manager and Python helper sent alternating
black and white frames and a 440 Hz tone to OBS 32.2.0. A local Bash process
stood in for SSH and FFmpeg used generated inputs. Local UDP used loopback.
For encrypted SRT, the sender and OBS ran in separate containers with distinct
private addresses on an isolated network. Live was off.

With one active Media Source, suspending the encoder until the watchdog
closed the stream reproduced the stall. On v0.4.78 the UDP sender stayed
stopped until Start. With recovery enabled, the first retry on each transport
restored alternating frames and a nonzero OBS audio meter without reopening
the Media Source. Stop returned the sender to idle. This exercised a loss of
media, not physical headset sleep, a Wi-Fi handoff or continuous black frames.

## Test record for (a)

19 Dec 2026. Real Frame on Wi-Fi. A separate computer on the same home LAN
(wired) was the receiver: Ubuntu, FFmpeg 6.1, reading
`udp://0.0.0.0:15099` with input format `mpegts` and saving with `-c copy`.

| Sender (runs `scripts/obs-headset-source.py --receiver 192.168.1.109`) | Received | Decode errors |
|---|---|---|
| Ubuntu 24.04 x86_64, Python 3.12 | 20.0 s, H.264 1280×720 30 fps + AAC 48 kHz stereo, 0.7 Mbit/s (idle headset) | 0 |
| macOS 27.2 arm64, Python 3.14 | 15.0 s, H.264 1280×720 + AAC 48 kHz stereo, 3.2 Mbit/s | 0 |

Also checked:

- With no receiver listening, the Linux sender kept running without errors.
- `8.8.8.8` was refused before SSH started.
- A subnet broadcast address gave a one-line error.

**Not tested:**

- OBS as a receiver on a separate computer in this LAN check.
- Any Windows sender or receiver, including the Windows Firewall prompt.
- A macOS receiver and its firewall.
- Wi-Fi between the two computers, A/V sync, and runs longer than 20 seconds.
- The desktop app's new **Send to** controls in a packaged build. They were
  tested with unit and UI-module tests only.
