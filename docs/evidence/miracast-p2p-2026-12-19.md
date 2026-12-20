# Miracast receiver feasibility checks (2026-12-19)

Checks for [miracast-receiver.md](../miracast-receiver.md). The headset was
`ssh frame` from lxso2: SteamOS `BUILD_ID=20261103.6153824`, kernel
`7.2.0-g9a8c8ea46950`, aarch64. The test peer was lxso3, an Intel CNVi Wi-Fi
card driven through an existing root `wpa_supplicant` (`/run/beni-wpa`). The
two machines heard the same access point at about -32 dBm. No root or `sudo`
ran on the Frame. Every Frame change was an in-memory NetworkManager profile,
and it was deleted afterwards.

Device addresses and network names in the examples are placeholders.

## Radio and driver

`lspci` shows `Qualcomm WCN785x Wi-Fi 7 (FastConnect 7800)` on the
`ath12k_wifi7_pci` driver.

```text
$ iw list
	Supported interface modes:
		 * managed
		 * AP
		 * monitor
		 * P2P-client
		 * P2P-GO
		 * P2P-device
	valid interface combinations:
		 * #{ managed } <= 1, #{ AP, P2P-client, P2P-GO } <= 16, #{ P2P-device } <= 1,
		   total <= 16, #channels <= 2, STA/AP BI must match
```

`iw dev` already lists a `P2P-device` wdev next to `wlan0`. NetworkManager
1.52.1 uses the `wpa_supplicant` backend
(`/etc/NetworkManager/conf.d/99-valve-wifi-backend.conf`) and exposes it as
`p2p-dev-wlan0`, type `wifi-p2p`.

## Who may drive P2P

`wpa_supplicant` 2.10 runs as root with `-u -s -O /run/wpa_supplicant`. Its
D-Bus policy (`/usr/share/dbus-1/system.d/wpa_supplicant.conf`) allows only
`user="root"`, and `/run/wpa_supplicant` is not readable by `steamos`.

NetworkManager permissions depend on where the caller runs:

```text
$ nmcli general permissions                       # plain SSH session
org.freedesktop.NetworkManager.network-control    auth
$ systemd-run --user --wait --pipe -q nmcli general permissions
org.freedesktop.NetworkManager.network-control    yes
org.freedesktop.NetworkManager.wifi.share.protected yes
```

The NetworkManager P2P device interface has only `StartFind`, `StopFind`, `Peers`,
`PeerAdded` and `PeerRemoved`. Connections are made by activating a
`wifi-p2p` profile.

## Frame finds a Miracast source (works)

lxso3 advertised a Wi-Fi Display source IE (`wfd_subelem_set 0
000600101c440032`, device type source, RTSP port 7236) and ran `p2p_find`. On
the Frame, through `systemd-run --user`, `StartFind` listed it:

```text
/org/freedesktop/NetworkManager/WifiP2PPeer/1
Name     "lxso3-mctest"
HwAddress "02:00:00:00:00:02"
WfdIEs   ay 9 0 0 6 0 16 28 68 0 50
Strength 100
```

## Source looks for the Frame (not offered as a sink)

At the same time, lxso3's peer table had the Frame with no name and no Wi-Fi
Display information. A phone's cast list filters such a peer out.

```text
02:00:00:00:00:01  device_name=  config_methods=0x1108  dev_capab=0x25  level=-28
(no wfd_subelems)
```

## Frame starts the connection (works)

lxso3 pre-authorised the Frame (`p2p_connect 02:00:00:00:00:01 pbc auth
go_intent=0`). The Frame activated a temporary profile:

```sh
nmcli connection add save no type wifi-p2p con-name mc-probe ifname p2p-dev-wlan0 \
  wifi-p2p.peer 02:00:00:00:00:02 wifi-p2p.wfd-ies 00:00:06:00:11:1c:44:00:32 \
  ipv6.method disabled
nmcli -w 60 connection up mc-probe
```

Result: `Connection successfully activated`. The Frame became `P2P-GO`
(`ssid DIRECT-xx`, 5765 MHz) with `10.42.0.1/24` from NetworkManager's shared
mode (dnsmasq 2.92). Only during this activation did lxso3 see the Frame as a
sink:

```text
P2P-DEVICE-FOUND 02:00:00:00:00:01 ... group_capab=0x8 wfd_dev_info=0x00111c440032 new=0
P2P-GO-NEG-SUCCESS role=client freq=5765 ... wps_method=PBC
P2P-GROUP-STARTED p2p-wlo1-0 client ssid="DIRECT-xx" freq=5765 go_dev_addr=02:00:00:00:00:01
```

lxso3 pinged `10.42.0.1` with 0% loss. The Frame kept `home-wifi` on
5180 MHz and pinged its gateway at the same time, so the two-channel
combination works.

Cleanup: `nmcli connection down mc-probe; nmcli connection delete mc-probe` on
the Frame. On lxso3: group removed, `p2p_flush`, Wi-Fi Display off and device
name cleared. The `p2p-wlan0-0` interface was gone on the next check.

## NetworkManager source (1.52.0)

- `src/core/devices/wifi/nm-device-wifi-p2p.c`, `act_stage2_config`: Wi-Fi Display IEs are
  set only after the chosen peer has been found, right before `Connect`.
  They are cleared on `FAILED` and `DISCONNECTED`. Connecting times out
  after 45 s, and finding the peer times out after 10 s.
- `src/core/supplicant/nm-supplicant-interface.c`, `nm_supplicant_interface_p2p_connect`:
  `join` is always `FALSE` and `go_intent` is always `7`. The method is
  hard-coded to `pbc`.
- The code has no handler for `GONegotiationRequest`, `ProvisionDiscovery*`
  or `InvitationReceived`, so a request that a phone starts is ignored.

## Hardware H.264 decode (works)

```text
$ ffmpeg -c:v h264_v4l2m2m -i 1080p30.ts -f null -
[h264_v4l2m2m] Using device /dev/video-dec0
[h264_v4l2m2m] driver 'iris_driver' on card 'iris_decoder' in mplane mode
```

A frame decoded by `h264_v4l2m2m` was saved as a 1920×1080 PNG. Throughput was
not measured. The Frame's system GStreamer has no `rtpmp2tdepay`,
`rtpjitterbuffer`, `avdec_h264` or `v4l2h264dec`. ffmpeg has RTP, MPEG-TS and
`h264_v4l2m2m`.
