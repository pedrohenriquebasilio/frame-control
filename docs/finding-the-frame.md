# How the apps find the Frame

The desktop, iPhone and Android apps follow the same rules. Change this page and
all three together. On the desktop, they cover **Set Up Connection** and **Find on this
network**. For setup in a terminal, see [ssh.md](ssh.md).

## Where addresses come from

| Order | Source | Gives |
|---|---|---|
| 1 | The address you typed, or the one that worked last time | name or IP |
| 2 | mDNS service discovery (Bonjour, Avahi, Android NSD) for `_steamos-devkit._tcp` | the Frame's IP addresses, and its `.local` name where the platform reports it |
| 3 | The last IP that worked | IP |
| 4 | `frame.local` | name |
| 5 | A scan of this device's own private IPv4 /24 for TCP 32000 | IP |

Service discovery matters because many Android phones and some computers can't
look up `frame.local` even when the Frame is on the same Wi-Fi. The
advertisement carries the IP, so the name isn't needed.

The scan runs only when nothing else has answered, with one exception: see **Find on this
network** [below](#where-the-desktop-differs). It covers at most the 254
addresses of a local /24, never a public or Tailscale range. The desktop scans the network
that your router is on, whatever its interface is called, also while a VPN is on. If that
isn't a network card's, a VPN may have replaced the route to the router, so the desktop scans
the first network card's /24 as well. It tells cards from tunnels by interface name on macOS and Linux, and with
`Get-NetAdapter -Physical` on Windows.

## Which address is used

1. An address counts only when its SSH port accepts a connection from this
   device. An advertised or resolved address that doesn't answer is skipped.
   Addresses from one source are checked together, so a stale advertisement
   doesn't hold up a Frame that answers.
2. A scan result must also return Valve's `http://IP:32000/properties.json` with
   a `login`. An open port alone doesn't identify a Frame. **Find on this network** checks
   the saved SSH key instead.
3. The typed or saved address wins if it answers. Otherwise the first address in
   the table's order that answers is used. IPv4 is tried before IPv6, and
   link-local IPv6 is skipped.
4. If different Frames are found and none is already paired, the user chooses.

## Trust

Discovery only suggests an address. It never proves which headset is there.

- When an app finds a paired Frame at a different address by itself, it accepts it only
  if it presents the SSH host key already pinned for that Frame. No new approval is asked
  for, and a different key is refused. A key scan is only a hint, because anyone can repeat
  a public key: the login itself must be held to the pinned key, so the host has to
  prove it before a password or command is sent.
- With no pinned key, the app's normal first-connection check applies, against
  the address actually used:
  - The iPhone and Android apps show its SSH fingerprint and ask. The Developer
    Mode password isn't sent until you accept. The iPhone app's "Connect with the
    key" asks the same way.
  - The Android app can know several Frames. If the address you typed is new and doesn't
    answer, and it finds a Frame it already knows somewhere else, it asks before using it.
  - The desktop app saves the first key it sees without
    asking (`StrictHostKeyChecking=accept-new`), and refuses a different one later.

## Where the desktop differs

- A typed or saved address and a headset listed in the setup wizard also count when only
  port 32000 answers, because approving a pairing there turns SSH on.
- The setup wizard and **Find on this network** list every address they find, so one
  Frame can appear more than once. An announced address is listed even if it doesn't
  answer, and the wizard can fill it in.
- The wizard fills in one address by itself: the best of the ones you typed or set up
  before, `frame.local`, and the names and IPv4 addresses that the system's mDNS tool
  reports (only the names with `dns-sd`). It lists everything else for you to pick: a
  Frame's last IP, an IPv6 address, and whatever only the built-in query or the scan found.
- **Find on this network** scans if the headset's SSH key is saved, unless an IPv4 address
  has already shown that key. So it can scan even though the saved name answered over
  IPv6. It tries the headset's SSH port at each address and lists the ones that show
  the saved key. They don't need to answer on port 32000.
- If you choose **Pair with SSH password in Terminal instead** with an address in the field,
  the wizard first shows the address and port the terminal will connect to, and asks. The
  default is Cancel, which opens nothing. Without an address, the terminal looks for the
  Frame itself.

## Evidence

Verified 2026-12-21 on a Frame running SteamOS 0.5.7 (build 20261103.6153824):
`_steamos-devkit._tcp` resolved to `frame.local`, its LAN IPv4 address and port
32000, with ports 22 and 32000 open.

Reported 2026-12-21: a Galaxy Z Fold 7 running the Android beta could not
resolve `frame.local`. That version tried no other address.

Verified 2026-12-21 on an Android 15 emulator that received the same Frame's
advertisement: `frame.local` did not resolve and 0.1.2-beta.2 failed with the
reported error. The new version found the Frame by its LAN IPv4 address and
showed its real SSH key. Paired with a test Frame, it reconnected at the last
working IP while only the other, unpaired Frame was being advertised. Not yet
checked on a physical Android phone.

Verified 2026-12-22 on macOS 27.2.1 with a Tailscale exit node on, and on Linux:
the system mDNS tool, the built-in query and the scan each found that Frame. Not
yet checked on Windows.

Verified 2026-12-22 in the iOS Simulator: a first pairing with a test Frame asked
about its SSH key, then took the password and opened the app. "Connect with the
key" also asked about a real Frame's key first. Not yet checked on a physical iPhone.
