# Miracast companion receiver checks (2026-12-20)

Checks for the experimental companion in
[miracast-receiver.md](../miracast-receiver.md#experimental-companion-receiver)
and [issue #1021](https://github.com/saphid/frame-control/issues/1021). No
phone or Windows PC was available, so every sender below is simulated.

## Real Frame panel with a simulated sender

Host: lxso2 (Ubuntu 24.04, Python 3.12). Headset: `ssh frame`, SteamOS
`BUILD_ID=20261103.6153824`, Chromium XR viewer, network route. The headset
was in standby and nobody wore it.

```sh
python3 scripts/miracast-frame-proof.py --frame frame --seconds 20
```

The sender was `tests/wfd_sim.py` on loopback. It ran the source side of RTSP
M1–M7, and ffmpeg's own `rtp_mpegts` muxer sent `testsrc2` as 1920×1080 30 fps
H.264 (High profile, no B-frames). That muxer is independent of
`ui/frame_wfd.py`. The companion negotiated, and Frame Control's tunnel and
panel launcher opened the viewer:

| Measure | Value |
|---|---|
| Panel | `valve.steam.desktopgame.2001106513`, window `0x3c00003` |
| **Show** to launch return | 2.34 s |
| Mode negotiated | 1920x1080@30 |
| Access units received in 20 s | 705, 24 keyframes, 0 RTP or TS gaps |
| Frames the headset's viewer reported decoded (`fd` reports) | 612 |
| Not delivered to the viewer | 24, all before the viewer's first keyframe (17 at the first sample, then 24 and flat) |
| UIBC offered by the sender | yes (`input: true`) |
| Viewer processes left on the Frame afterwards | none (`pgrep -fa frame-control/miracast-view` empty) |

Decoded counts rose by about 30 per second for the whole run (samples 18, 49,
79 … 581, 612). A stereo headset screenshot taken mid-run was blank, because
the compositor capture is empty in standby (see
[how-the-frame-works.md](../how-the-frame-works.md)). It is not used as
evidence. Laser input on the panel, comfort and legibility were not checked.

## Wi-Fi Direct discovery and approval with real wpa_supplicant

`scripts/miracast-hwsim-proof.sh` ran inside a throwaway virtme-ng VM on
lxso2. The VM booted the host kernel 6.8.0-139 and ran under `sudo` for KVM
only. Inside it, `mac80211_hwsim` gave two simulated radios in separate
network namespaces. Ubuntu's `wpasupplicant` 2.10 and `iw` packages were
extracted privately, not installed. The host's networking was not touched.

- **Phone side:** `wpa_supplicant` with a Wi-Fi Display source IE, `dnsmasq`
  as the group's DHCP server, and `tests/wfd_sim.py` on `192.168.49.1:7236`.
- **Receiver side:** its own `wpa_supplicant`, `ui/frame_miracast_p2p.py`,
  busybox `udhcpc` and `ui/frame_miracast_agent.py`.

| Scenario | Run 1 | Run 2 | Runs 3–4 |
|---|---|---|---|
| Phone sees the receiver as a Miracast primary sink (`wfd_subelems=00000600111c440032`) | pass | pass | pass, pass |
| A: phone starts GO negotiation (Smart View pattern). Approved with `--allow`, DHCP lease, RTSP to PLAY, video over RTP, sender teardown | **fail**: `P2P-GROUP-FORMATION-FAILURE` | pass (230 access units) | pass, pass (230, 222 access units) |
| A: helper removes only its group and restores `device_name` | pass | pass | pass, pass |
| B: phone runs its own group and invites the receiver (DeX pattern). Answered `P2P_CONNECT … pbc join`, then as A | **fail**: handoff written, then `Network is unreachable` | pass (226 access units) | pass, pass |
| C: unlisted sender, no terminal to ask: `P2P_REJECT`, no group, no handoff | pass | pass | pass, pass |
| D: radio that already has a group is refused, and that group is left alone | pass | pass | pass, pass |

Runs 3 and 4 came before the final cleanup fixes: the explicit empty WFD
value, and no `device_type` or `config_methods` SETs. Run 5 below is on the
PR's code. Run 1 kept no logs, so the A and B failures weren't diagnosed. Runs 2–4
added diagnostics and hard timeouts, so a sender that never reaches PLAY
can't hold the run. Treat group formation on these simulated radios as
**not yet reliable**. It failed in one of the first four runs.

Run 5 (PR code, with a check that the sink's WFD IE is cleared): **all 14 checks passed**. A: 232 access units, sender teardown, group removed, `device_name` restored, WFD IE cleared. B: 229 more access units (461 is the running total), invitation answered with `pbc join`. C: refused, nothing handed off. D: busy radio refused, existing group left alone.

## Physical radio: control and cleanup (no over-the-air sender)

At 03:24 UTC on 20 Dec, another agent on this task ran the updated helper
against a physical radio. The radio was lxso2's spare Intel `iwlwifi`, which
no network manager uses. A fresh, dedicated Ubuntu `wpa_supplicant` 2.10
instance drove it, with `device_type=7-0050F204-1` and
`config_methods=virtual_push_button` in its config file. The helper ran for
6 s without root.

| Setting | Before | During the run | After |
|---|---|---|---|
| `device_name` | `TestRadio` | `Frame Test` | `TestRadio` |
| `p2p_go_intent` | 7 | 0 | 7 |
| `wifi_display` | 1 | 1 | 1 |
| WFD subelement 0 | empty | `000600111c440032` | empty |
| `P2P_LISTEN` | — | accepted | — |
| Handoff file | — | — | mode 0600, `{"source": null}` |

The temporary `wpa_supplicant` was stopped afterwards. The interface flags
and the Ethernet uplink were unchanged.

An earlier run on the same radio found a real bug. A bare `WFD_SUBELEM_SET 0`
answers `FAIL` on 2.10, so the sink IE stayed set. Teardown now sends
`WFD_SUBELEM_SET 0 ` with the trailing empty value. The same run found that
`GET device_type` always answers `FAIL`, and that `GET config_methods`
answers `FAIL` until a SET. The helper therefore no longer sets those two;
they belong in the instance's config.

This verifies real radio control and cleanup only. No phone or PC discovered
or connected to this radio.

## Unit and loopback tests

`python3 -m unittest tests.test_miracast` ran 43 tests on Linux, all OK. They
cover:

- RTSP parsing limits, the full M1–M7 negotiation, M3 parameters, M4
  rejection of interlaced, VESA and wrong-port offers, refused SETUP, M16,
  teardown and IDR requests
- MPEG-TS round trip, loss until the next IDR, and random input
- exact UIBC bytes and the input mapper
- approval policy: ask, refuse, deduplicate and join
- `wpa_supplicant` control socket boundary (a fake Unix datagram server): a
  busy radio refused before any change, and cleanup after a failed setup
  command, a failed ATTACH or an unwritable handoff file
- the y/n prompt on a real pseudo-terminal, with escape-laden sender names
  stripped
- agent end to end against the simulated sender: tickets, viewer frames,
  UIBC bytes at the sender, IDR on request, a foreign RTP sender dropped,
  sender teardown closing the viewer, and a failed sender leaving the
  receiver waiting

## Spec revision history (primary source)

From the Wi-Fi Alliance
[Miracast Specification v2.3](https://www.wi-fi.org/system/files/Miracast_Specification_v2.3.pdf),
page 2 (SHA-256 of the file starts `5d727ac66a8a3b6f`):

```text
1.0  2012-08-24  Public release version
1.1  2014-04-24  Public release for HDCPv2.2 updates.
2.0  2017-04-21  Release 2 final version.
2.1  2017-07-31  Corrected heading errors in sections 4.3 and 4.4. Removed references to Miracast certification program.
2.2  2021-12-31  Editorial update to reflect new technology name, from Display to Miracast
2.3  2024-06-27  Minor editorial updates in section 4.4.1, 4.8.1.1, and 4.8.1. 5
```

These are the table's own descriptions. Older texts were not diffed.
