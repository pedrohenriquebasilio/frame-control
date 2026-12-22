# Travel mode

On a plane, train, bus or car, the Frame's inside-out tracking sees the cabin
and feels the vehicle at the same time. Screens can drift away and jump back,
or tilt when the vehicle turns, speeds up or brakes. SteamVR has a Valve-made
**travel mode** for this, but SteamOS has no menu switch for it yet. Frame
Control has one: **Tools → Travel mode** (or search "plane" in Control
Center), on desktop, iPhone and Android.

![The Travel mode card, switched on](img/travel-mode.png)

## Using it

1. Before the trip, while the Frame is connected to Frame Control, tap
   **Turn travel mode on**. Wait until it says **On**.
2. Use the headset as normal. Travel mode stays on when you take the headset
   off and put it back on, and when it sleeps.
3. Back on solid ground, tap **Turn travel mode off**. Restarting the headset
   also always turns it off.

The card says **Off** only once SteamVR confirms it. If SteamVR doesn't answer after
you turn travel mode off, choose **Try again** to check its status. While Frame Control
is keeping it on, or SteamVR says it's still on, the button says **Turn travel mode
off**. An old error clears the next time the card reads the status and SteamVR says
travel mode is off.

If screens still drift, hold the recenter button. Travel mode doesn't change
your boundary, your games or any settings file.

## What it changes

**Verified 2026-12-20** on SteamOS 0.5.7, build `20261103.6153824`, SteamVR
`1793747761`, by reading the shipped SteamVR files and the headset's logs:

- The switch is the SteamVR path property `/driver_cv/enableTravelMode`. It's
  the same one SteamVR's own **Detected Travel Conditions** popup sets
  (`systemui.js`: "Enable Travel Mode for a smoother experience? Travel Mode
  can be changed at any time in VR Settings > Valve Internal > Travel Mode").
  The Valve Internal settings page isn't in this build. Frame Control sets
  the property the same way, through `SteamClient.OpenVR.PathProperties` in
  the Steam client's own JavaScript context (CDP on 127.0.0.1:8080, which
  Frame Control already uses).
- Setting it logs `[CCVTrackedHmdDriver] SetTravelModeTracking 1` and
  `[PosePredictor] set useLinearAccelData: 0` in `vrserver.txt`.
- The tracking preset in `XRService` (Valve's comments, quoted): accelerometer
  readings are "not used in prediction" because they are "very unreliable when
  traveling"; points more than 2.5 m away are filtered out ("filter points
  outside of the vehicle"); and the vehicle's turning is folded into gyro bias.
  **Still 6DoF** (full head tracking), not 3DoF. The boundary isn't turned off.
- **The driver turns travel mode off whenever the headset wakes from standby**
  (`SetTravelModeTracking 0` on every wake), and SteamVR starts with it off. A
  single command therefore stops working the first time the headset sleeps.
  Frame Control's switch starts one small worker in your headset account that
  checks every 3 seconds and puts travel mode back. On the test headset it
  was back 1.8 s after a wake (`reapplied: 1`).

**Inferred, not seen:** the tracker using the preset. `XRService` doesn't log
the change while nobody is wearing the headset, and an unworn headset can't
show tracking quality.

## The Reddit / Steam forum command doesn't do this

The command shared online is

```sh
/opt/steamvr/bin/linuxarm64/vrcmd --set-settings-bool internal.enableTravelMode 1
```

**Verified 2026-12-20:** it saves `"internal": {"enableTravelMode": true}` to
`~/.config/openvr/config/steamvr.vrsettings`, but the live property stayed
`false` and the driver logged no `SetTravelModeTracking` change. No shipped
SteamVR binary reads that key (only the `/driver_cv/enableTravelMode`
property). It may have worked on an earlier SteamVR. Restarting SteamVR to
check was not tried: failed or short SteamVR runs feed the health check that
can wipe Steam (see [how the Frame works](how-the-frame-works.md)). To undo
it, run the same command with `0`.

## What is installed

The first status check copies `frame_travel.py` and `frame_steam.py` to
`~/.cache/frame-control/travel/<content-hash>/` (private, 0700/0600). State is
`~/.local/state/frame-control/travel/state.json`. While travel mode is on, one
`frame_travel.py --watch` process runs as your user. It exits when you turn
travel mode off and after a headset restart. There's no root, system service,
network listener or settings-file change.

## Test record, 2026-12-20

On the real Frame (build `20261103.6153824`, not worn, on a desk):

1. `vrcmd --set-settings-bool internal.enableTravelMode 1`: the settings file
   changed, the live property stayed `false` (above). Set back with `0`.
2. `SetBoolPathProperty("/driver_cv/enableTravelMode", true)` then a standby
   and wake cycle: the driver turned it off on wake.
3. Frame Control's own path (`server.travel`, then the page's button in
   Chrome): **On** started one worker; after a sleep and wake the worker put
   travel mode back (`reapplied: 1`); **Off** stopped the worker and the
   driver logged `SetTravelModeTracking 0`.
4. `power.turnOffScreensTimeout` was raised to 40–60 s for the wake tests and
   set back to 5. The helper cache and state were removed afterwards.

Left behind: `"internal": {"enableTravelMode": false}` in
`steamvr.vrsettings` from step 1. The driver doesn't read it, and `false` is
the default.

## Not tested

Waiting for SteamVR to confirm **Off** was tested with simulated Steam replies, not on
a headset.

Travel mode was tested on a real Frame **sitting still on a desk**, not worn
and **not in a moving plane, train or car**. How well Valve's preset tracks
in a real vehicle is Valve's work and still unmeasured here. A community
report says the Frame already copes on some flights without it; others report
drifting screens. Turbulence, sharp turns and very dark cabins may still lose
tracking.
