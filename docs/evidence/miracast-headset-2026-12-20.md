# On-headset Miracast checks, 20 December 2026

Hardware checks used a Steam Frame running SteamOS 0.5.7, build
`20261103.6153824`. All senders were simulated. A real Galaxy or Windows
sender has yet to complete an incoming cast.

## Verified on the Frame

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

## Still unverified

The physical headset required the Developer Mode password. The password
prompt was verified, but the elevated helper was not run there. The VM
does not reproduce Valve's NetworkManager interaction with the shared
supplicant or the Qualcomm radio firmware. Test discovery from a real
Galaxy, decline, accept, Smart View, DeX, video, input and disconnect,
then verify Wi-Fi and repeat the session before claiming support.
No worn-headset, audio, protected video or Windows compatibility result
is implied.
