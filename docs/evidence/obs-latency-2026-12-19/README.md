# OBS headset source latency, 19–20 December 2026

**Result:** the delay from a change in the headset view to the OBS Media
Source fell from a median of **1353 ms (918–2443 ms)** to **919 ms
(841–1083 ms)**, 8 alternating runs per side, about 120 marker changes per
side. The change: a keyframe every 0.5 s instead of every 2 s, and
`-muxdelay 0` in the Frame's MPEG-TS muxer. Cadence is unchanged: 0 repeated
frames in all 10 runs. Audio still leads video by about 45 ms in the OBS
recording.

## Setup

- Frame: SteamOS 0.5.7, SteamVR 2.19.1, unworn, kept awake with
  `vrcmd --handlewakeup`, 100% battery, reached with `ssh frame` from lxso2.
  Held `/tmp/frame-test.lock` for the whole session.
- PC: lxso2, Ubuntu 24.04 x86-64, i7-8700, load average 11–19 from other work.
  Both sides ran alternately, so they saw the same load.
- OBS 32.2.0 (obsproject PPA, [`Dockerfile.obs`](Dockerfile.obs), [`obs-container.sh`](obs-container.sh)) in an Ubuntu 24.04 container with Xvfb and Mesa
  software rendering, 1280×720 at 30 fps. Media Source: Local File off,
  `udp://127.0.0.1:15099`, format `mpegts`, default network buffering (2 MB),
  hardware decoding off. It was created fresh through obs-websocket for each
  run, after the stream started.
- Helper defaults: 720p30 with audio. "Before" is `scripts/obs-headset-source.py`
  at 0.4.73 (`c25dcc64`). "After" is this branch.

**Not tested:** Windows or macOS OBS, OBS with a GPU, a worn headset in a
game, 1080p60, or a stream to a service. Hardware decoding failed in the
container (VAAPI `Failed to sync surface`), so it gave no result.

## Method

[`marker.py`](marker.py) runs on the Frame. It flips a head-locked OpenVR
square between black and white every 0.8–1.4 s (random) and records each flip
with the Frame's clock. It also reads `/dev/video99` and records when the
mirror shows each flip. [`measure.py`](measure.py) runs on the PC and records
three more points for each flip:

- **arrived:** the last UDP byte of the first picture that shows the flip;
- **decoded:** the same picture out of a single-threaded low-delay FFmpeg
  decoder, the fastest a receiver can show it;
- **OBS:** a 16×9 obs-websocket screenshot of the Media Source, polled every
  ~1 ms. The midpoint of the request is the time.

The two clocks are aligned by the lowest-round-trip SSH exchange (RTT
≈3.7 ms), measured before and after each run; drift stayed under 1 ms. Flips
pair with colour changes in order, not by nearest time, so a delay longer than
one flip interval cannot pass for a short one.

OBS keeps the wait for its first keyframe as delay, so the moment the source
opens matters. [`ab.sh`](ab.sh) opens the source at a random 0–2 s offset in
every run, so both sides sample the keyframe phase evenly. Each run's figure
is its median over ~15 flips. The table gives the median of the run medians.

## Where the time goes (medians of run medians, 8 runs)

| Stage | Before | After |
| --- | --- | --- |
| Flip → mirror `/dev/video99` | 79 ms | 74 ms |
| → last byte at the PC (capture, x264, SSH, relay) | 88 ms | 86 ms |
| → fastest decoder output | 185 ms | 172 ms |
| → **OBS Media Source** | **1353 ms** | **919 ms** |

The Frame, SSH and the relay account for under 0.1 s. OBS adds the rest.
The arrival tap matches each decoded picture to its UDP bytes by timestamp,
and in a few runs it paired the wrong edge (for example 2.3 s in
`000104-final2-after.json`). The median of run medians is not affected; do not
read single arrival runs.

## What moved the number, and what didn't

The 6-arm matrix (6 runs per arm, random open phase, `runs/*-m[A-F]-*.json`):

| Arm | OBS median of runs | Range |
| --- | --- | --- |
| A 0.4.73 | 1705 ms | 582–2498 |
| B `-muxdelay 0` | 1757 ms | 862–2580 |
| C `-muxdelay 0`, keyframe 1 s | 1051 ms | 833–1481 |
| D `-muxdelay 0`, keyframe 0.5 s | 880 ms | 829–1035 |
| E 0.4.73 + OBS `analyzeduration=100000` | 1894 ms | 1160–2911 |
| F D + OBS `analyzeduration=100000` | 879 ms | 753–1050 |

- **Keyframe interval** is the lever. OBS's Media Source drops pictures until
  its first keyframe, then plays by timestamp from that point for as long as it
  stays open. So it keeps up to one keyframe interval of extra delay, chosen by
  when it opened. That is why the 0.4.73 range spans 2 s. A 0.5 s interval
  caps that part at 0.5 s. At the same 3 Mbit/s, a 10 s capture of the mirror
  went from SSIM 0.98858 / PSNR 47.22 dB to 0.98833 / 47.09 dB: no visible
  difference.
- **`-muxdelay 0`:** with FFmpeg's default 0.7 s, AAC sat in the muxer and
  reached the PC 365–369 ms after video with the same timestamp (3 runs).
  `-muxdelay 0` cut that to 19 ms. Through OBS alone (arm B) it made no
  measurable difference. It is kept because it removes a wait for audio that
  OBS would otherwise have.
- **No effect or worse:** OBS `fflags=nobuffer`, `probesize`,
  `analyzeduration`, network buffering 0 MB, Pulse `-fragment_size`, x264
  `-max_interleave_delta`, dropping `aresample`. Buffering 0 MB was already
  rejected on 2026-10-25 because it broke sound. `--no-audio` brings the
  fastest decoder ~100 ms sooner, but OBS still ran 0.75 s or more behind.
- **Not removed:** ~0.7 s inside OBS's Media Source after the decoder has the
  picture. OBS logs "max audio buffering reached" (960 ms) once at each open.
  This residual comes from OBS's audio/video sync and buffering. A sender
  setting could not change it.

## Cadence and sync

- [`cadence.py`](cadence.py) runs each version's exact remote command on the
  Frame for 7 s at FFmpeg verbose level and reads the fps filter's duplicate
  count, the metric PR #1004 used. 0.4.73: 0 in 5 runs; after: 0 in 5 runs;
  210 frames each. A positive control with 0.4.72 shows 171 duplicates.
- [`av.py`](av.py) records in OBS while the 2026-10-25 stimulus shows a marker
  and plays a 1 kHz tone together every 5 s. The audio leads by a median of
  40, 43 ms before and 53, 50, 43 ms after (8 pulses each). One before
  recording matched only 3 pulses and is not used.

## Files

`runs/` holds every reported run as JSON with the raw flip and tap events.
`analyse.py` recomputes the summaries from them. The OBS recordings may show
the room through passthrough, so they stay off the repository.
