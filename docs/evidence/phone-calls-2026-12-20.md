# Bluetooth hands-free calls on Steam Frame, 20 December 2026

## Before UI work

On SteamOS 0.5.7 build `20261103.6153824`, PipeWire 1.6.8, WirePlumber
0.5.18 and BlueZ 5.79 were installed. The powered adapter advertised
Hands-Free (111e), Audio Gateway (111f) and A2DP Sink (110b).
`org.pipewire.Telephony` answered ObjectManager.GetManagedObjects at
`/org/pipewire/Telephony` on the session bus. No gateway was present.
`busctl` JSON worked on both buses. `pw-dump` reported default input and
output nodes with platform Mic and Speaker names. The output was virtual.
These readbacks required no root, profile registration, policy change or
service restart. The capability probes took and released the shared headset
lock and read 99% battery before and after. An initial version and tool
inventory ran before acquiring the lock.

Upstream [WirePlumber configuration](https://pipewire.pages.freedesktop.org/wireplumber/daemon/configuration/bluetooth.html)
supports per-user monitor settings. Overriding the role list could remove
other roles. The Frame already advertises the relevant roles, so no override
was tried. A2DP covers playback, not two-way call audio.

In a networkless Debian container, real WirePlumber 0.5.8 and PipeWire
1.4.2 registered the Hands-Free profile with a simulated BlueZ service on a
private bus. A socket pair replaced RFCOMM. The simulated phone completed
feature and indicator negotiation and sent an incoming call. The native
backend exposed an AudioGateway1 object and a nested Call1 in the incoming
state. The container lacked a Bluetooth SCO socket. The physical Frame had
no test phone. Pairing, live call sound, latency, mic quality, echo,
controller/headphone coexistence, SteamVR mixing and worn VR remain untested.

## Checks on the integration

The candidate helper ran in memory on the same Frame under the shared lock.
It returned the connection instructions with controls off. The probe allowed
only D-Bus owner lookup, BlueZ and Telephony root reads. With an injected
idle transport and a real read-only PipeWire graph it identified both
default endpoints. Battery was 100% before and after. No actual call object
was inspected or changed.

On the installed 0.4.75 candidate `4e79045945864c84`, an isolated loopback
server loaded the shipped bundle with a fresh panel key under the headset
lock. The calls endpoint rejected an incorrect key with HTTP 403. After a
read-only check confirmed zero Bluetooth gateways, an authenticated enable
request returned the pairing instructions and kept the controls off. The
offline browser test also confirmed that Answer, Decline and Hang up were
reachable while the Android phone dialog was open.

In the container the [phone simulator](../../tests/phone_hfp_sim.py)
exercised the headset HTTP handler, system and user bus calls via `busctl`,
and the native HFP implementation. Both bus addresses pointed to the same
private daemon. A wrong panel key returned 403. Decline produced `AT+CHUP`,
answer produced `ATA`, requesting audio produced `AT+BCC` and hangup
produced `AT+CHUP`. The phone sent indicator updates for call state changes.
A later simulated rejection of `ATA` disabled controls. Replaying the stale
request sent no further command. No dial request occurred. The code uses per-call
`org.pipewire.Telephony.Call1` methods, and requests
`AudioGatewayTransport1.Activate` only for an active call with an idle,
allowed transport and recognized Frame defaults. The phone and WirePlumber
own SCO and routing. A successful request alone does not confirm sound.

For the separate audio check, the fixture supplied an active transport
state, two silent streams carrying the phone’s HFP profile and address, an
audio test source at zero volume and a null sink. Real WirePlumber linked
the streams. The helper confirmed the matching active links in both
directions via `pw-dump`. Removing the capture stream changed the result to
unverified. Other endpoints or unfamiliar names also leave routing to the
phone. This check used neither a radio nor real speech.

The [unit tests](../../tests/test_phone_calls.py) cover missing services,
stale actions, multiple phones and calls, private responses, disconnects,
expiry, failed writes and routing failures. An [offline Chromium test](../../tests/test_phone_calls_browser.py)
uses the panel markup and script with simulated API responses. It covers
opt-in, the incoming alert, controls and stopping on page exit. The panel
polls while enabled. PipeWire can reuse a call path. State, line changes
and owner changes observed before a command invalidate stale controls, but
identical calls replaced between reads may be indistinguishable.

## Reproduce without a phone

From the repository root, run `python3 -B -m unittest discover -s tests -p 'test_phone_calls*.py'`.
The Chromium test needs a Linux Chrome or Chromium executable on PATH.
Run the native test only in a disposable container with no host audio,
radio, home or D-Bus socket mounted. The following commands use Debian
trixie packages and no device passthrough.

```sh
docker build -t frame-phone-test - <<'DOCKER'
FROM debian:trixie-slim
RUN apt-get update && apt-get install -y --no-install-recommends \
    python3 python3-dbus python3-gi dbus-bin dbus-daemon dbus-user-session \
    systemd pipewire-bin pipewire-pulse wireplumber libspa-0.2-bluetooth pulseaudio-utils \
    && useradd -m -u 1100 -s /bin/sh tester \
    && mkdir -p /run/user/1100 && chown tester:tester /run/user/1100
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 XDG_RUNTIME_DIR=/run/user/1100
USER tester
WORKDIR /work
DOCKER
docker run --rm --network=none --cap-drop=ALL --security-opt=no-new-privileges \
  --pids-limit=100 -v "$PWD/tests:/work/tests:ro" -v "$PWD/ui:/work/ui:ro" \
  -v "$PWD/apk-catalog:/work/apk-catalog:ro" frame-phone-test dbus-run-session -- \
  sh -c 'export DBUS_SYSTEM_BUS_ADDRESS=$DBUS_SESSION_BUS_ADDRESS; python3 tests/phone_hfp_sim.py'
```
