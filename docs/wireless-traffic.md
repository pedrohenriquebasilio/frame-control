# Checking a SteamVR stream

Open **SteamVR stream check** in the [Windows](windows-wireless-doctor.md)
or [Linux](linux-wireless-adapter-doctor.md) Wireless Adapter doctor on the
streaming PC. It works without a Frame Control connection.

## What changed at launch?

1. At pairing, click **Sample traffic**. Assign the interfaces you recognise
   to **PC Wi-Fi** and **Dongle candidate**. The inventory can help identify
   them. Leave uncertain roles unassigned. A proprietary radio might expose
   no network interface at all.
2. Repeat at launch, immediately after a dropout, and after recovery. These
   are your time markers. The doctor does not detect game or pairing events.
   Repeating a step replaces that reading. Labels apply to every sample.
3. Compare the sends and receives. **Mixed** means both selected interfaces
   sent bytes during that sample, possibly for unrelated apps. Even a tiny
   background transfer counts. A send pause or an increase in outbound
   packet drops or errors can coincide with a visible stall. Neither identifies
   the cause. A missing interface or a reset counter leaves a gap.

**Steam route unverified** means the PC counters cannot tie packets to a
specific Steam session. Readiness, a default route, a Wi-Fi Direct instance
and the Frame Control connection cannot confirm it either.

## Compare picture quality

If Steam offers a bitrate control, open **Compare the same scene in Steam
Link**. Record the original setting and sample. Enter the active video size,
codec, video Mbps, stage timings and any explicit limit from Steam Link when
shown. Count visible stalls during the sample. Blank readings stay unknown.
The doctor has no automatic Steam Link feed. The desktop viewer's Stats and
aggregate interface speeds measure different things.

Replay the same scene with just the bitrate setting changed, for example to
Auto. Sample the baseline. The table shows baseline minus original. The
longest stage requires all three timings and a unique maximum. It cannot
establish a bottleneck or a universal cap. Restore the original setting in
Steam and sample it again. The doctor checks that the entered setting matches
the original. Only Steam can apply or verify that change. Keep the original
value until you restore it.

## Collection and privacy

Each click reads four sets of counters about one second apart from Linux
sysfs or Windows .NET network interfaces. Rates use actual elapsed time.
Idle counts intervals with zero outbound bytes. Linux includes wireless and
device-backed Ethernet interfaces. Windows includes Wireless80211 and Ethernet,
which may include virtual devices. VPN and VLAN connections may not be listed.
Their traffic usually counts towards the Wi-Fi or Ethernet connection they use.
Names can identify a PC. Review before
sharing a screenshot.

No packet capture, Steam logs, SSH, polling, elevation or network changes.
The page holds up to four event samples and three comparison runs. **Clear
session** or reload to forget them. Samples and manual entries stay out of
the inventory export and telemetry.

## Testing status

Real counters were read on a Linux PC and on a Windows test machine. It hasn't
been tried with a Steam Wireless Adapter or during a SteamVR session.
