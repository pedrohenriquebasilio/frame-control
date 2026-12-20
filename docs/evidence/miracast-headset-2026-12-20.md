# On-headset Miracast checks, 20 December 2026

Hardware checks used a Steam Frame running SteamOS 0.5.7, build
`20261103.6153824`. All senders were simulated. A real Galaxy or Windows
sender has yet to complete an incoming cast.

## Incoming casts on the physical Frame

**Verified 20 December 2026, SteamOS 0.5.7, build `20261103.6153824`.**
The managed panel installed bundle `6ab25119615e70f6`. The radio helper,
receiver controller, media agent, parser, headset page and viewer matched
the candidate files by SHA-256. The test called the installed controller
with the Developer Mode credential through a private pipe. It approved
only the known test radio address. The viewer used a temporary Chromium XR
profile and a separate SteamVR panel ID so it could run alongside the
installed panel. Approval and pointer input were scripted.

The sender was a Linux machine using a dedicated Intel radio in an isolated
network namespace, wpa_supplicant 2.10, dnsmasq for DHCP, and the
[simulated sender](../../tests/wfd_sim.py) with FFmpeg's live H.264 test
pattern. The Frame used its built-in Qualcomm radio and its existing
supplicant and NetworkManager. The Linux sender played the role of the
phone. No extra receiver hardware or SSH video tunnel was involved.

The final sequence used the same sending radio for all three sessions.

1. **Decline.** The sender found the correct Frame address, display name
   and receiver information. The controller showed an approval request.
   Declining returned the receiver to off without starting media.
2. **Ordinary connection.** A new request reached the controller after the
   decline. On approval, the sender formed the group, the receiver acquired
   an address, negotiated RTSP and displayed the stream. The receiver
   stopped the session.
3. **Invitation.** The sender created a group first and invited the Frame.
   After approval the Frame joined it, played the stream and stopped on
   sender teardown. The sender logged two input packets from a scripted
   pointer press and release through the viewer WebSocket.

Both video runs registered a SteamVR panel and negotiated 1920×1080 at
30 fps. Decoded counts below are changes over ten seconds after opening
the viewer. Drops and gap counters cover the whole session including
startup and a temporary second WebSocket used to exercise input. A gap
can reflect either an RTP or a transport-stream sequence discontinuity.

| Incoming test | Frames decoded in ten seconds | Viewer drops | Gap counter |
|---|---:|---:|---:|
| Ordinary connection | 284 | 35 | 20 |
| Invitation into an existing group | 258 | 63 | 18 |

These short tests had visible counter losses. They establish playback,
not a sustained frame rate or latency guarantee. Normal Wi-Fi remained
connected during both final sessions. Afterward the display advertisement
was empty, the device name cleared, Wi-Fi Display disabled, Wi-Fi Direct
managed and idle, and no temporary profiles, groups, test viewers or
privileged helpers remained. The original headset app was left running
with casting off.

### Issues found during hardware testing

- A group created entirely through the supplicant disappeared before DHCP.
  NetworkManager logged that it had no activation for the new group.
  Temporarily unmanaging the P2P device did not help. The test restored
  management and restarted NetworkManager once to restore availability.
  The shipping path never unmanages a device or restarts a network service.
  It creates an in-memory profile for the accepted peer and deletes it
  on exit.
- A direct connection attempt could race an invitation. The helper now
  verifies the active profile UUID, cancels its own pending negotiation
  and issues the explicit join. The ordinary-then-invitation sequence
  passed after this change.
- The supplicant could retain authorization between attempts. Teardown
  now revokes the specific peer. Declining simply stops the session so
  the next request can still reach the prompt.

## Earlier playback checks on the Frame

The managed headset installer started the user service and SteamVR
registered the Frame Control panel. The headset browser's status request
returned HTTP 200. An anonymous request returned HTTP 403. Casting started
off. No receiver or radio helper was running before opt-in.

The [panel proof](../../scripts/miracast-headset-proof.py) used the headset
page's wireless display controls with a simulated approval pipe, a temporary
profile and a test-only loopback server. The normal user ran the actual media
receiver and Chromium XR viewer. The viewer reported the following counts
after a ten-second playback interval. The received count includes startup
before the browser redeemed its ticket. These are counters, not latency or
sustained throughput measurements.

| Sender | H.264 received | Decoded | Dropped | RTP gaps |
|---|---:|---:|---:|---:|
| On the Frame, loopback | 332 | 297 | 17 | 0 |
| Linux test sender over Wi-Fi Direct | 328 | 292 | 28 | 0 |

Both negotiated 1920×1080 at 30 fps. SteamVR registered the panel in each
run. Afterward the temporary panel and media process were gone.

The wireless run used the [Frame-initiated link](miracast-p2p-2026-12-19.md#frame-starts-the-connection-works)
with a temporary NetworkManager profile. The test sender ran on a spare
Intel Wi-Fi radio in an isolated network namespace. The first attempt on
the host network was blocked by the host firewall. The isolated run kept
the original firewall rules and carried the test stream over the group.
Normal Wi-Fi stayed connected. The temporary profile, group, test sender
and namespace were removed afterward.

To repeat the loopback check, use a test checkout on the Frame with no
Frame Control panel already open and run
`python3 -B scripts/miracast-headset-proof.py --panel --seconds 10`.
For a separately prepared test link add `--source PRIVATE_IP:7236`.
The script drives the test approval prompt automatically. It never submits
a real password or runs the radio helper.

## Verified in a disposable Linux VM

Run [the radio proof](../../scripts/miracast-hwsim-proof.sh) in virtme
with the third argument `headset`. Three simulated radios supply a normal
access point, a sender and a receiver. The receiver runs the isolated
privileged helper with real wpa_supplicant 2.10 and a test pipe for
approval. The receiver remains associated with the access point.

The final run passed both sender-initiated negotiation and joining an
inviting sender's group. The media agent received 144 and 155 new access
units respectively at the checks. The receiver could ping the access
point during each cast and after cleanup. Declining a request produced no
handoff. The receiver cleared its display advertisement and removed its
group in all three cases.

## Stereo and keyboard retest on the physical Frame

The installed 0.4.75 candidate bundle `4e79045945864c84` used the same
radio setup with a 1080p30 H.264 clip and 48 kHz stereo LPCM. A temporary
Chromium XR viewer registered with SteamVR. Browser automation pressed
**Play audio** and **Enable pointer and keyboard**, sent A and Right Arrow,
then pressed Escape. The sender counted four 18-byte input reports on the
ordinary connection. Control started off and was off again after Escape.
Audio blocks started at zero and the Web Audio context closed on mute.
Browser speaker output was muted for the test.

| Connection | Decoded pictures in ten seconds | 10 ms audio blocks in ten seconds | Reordered RTP packets over the session |
|---|---:|---:|---:|
| Ordinary connection | 190 | 997 | 0 |
| Invitation with deliberate packet drops and swaps | 189 | 989 | 34 |

Both sessions lost video packets. The receiver discarded incomplete
pictures and resumed playback. Regular Wi-Fi remained connected and the
Wi-Fi Direct interface returned to idle. These checks demonstrate recovery
and do not establish sustained 30 fps or audible speaker quality.

## Still unverified

No physical Galaxy or Windows source was available. Test Smart View,
wireless DeX and Windows Connect with those devices before claiming
compatibility. The tests did not involve a wearer or physical laser input.
PIN pairing and protected video are unsupported.
