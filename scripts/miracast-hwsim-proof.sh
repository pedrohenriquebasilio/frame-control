#!/bin/bash
# Wi-Fi Direct proof for the experimental Miracast receiver, on two simulated
# radios (mac80211_hwsim) with real wpa_supplicant, inside a throwaway VM so
# the host's networking is never touched. One radio plays the phone (a
# simulated Miracast source: wpa_supplicant + dnsmasq + tests/wfd_sim.py), the
# other runs ui/frame_miracast_p2p.py and ui/frame_miracast_agent.py.
#
# On the host (Linux, KVM; virtme-ng boots the host kernel with the host
# filesystem read-only):
#   python3 -m venv /tmp/vng && /tmp/vng/bin/pip install virtme-ng
#   mkdir -p ~/.cache/frame-miracast-vm && cd ~/.cache/frame-miracast-vm
#   apt-get download wpasupplicant iw && for d in *.deb; do dpkg-deb -x "$d" root; done
#   sudo env PATH=/tmp/vng/bin:$PATH vng -r --user root \
#     --exec "$PWD/../../path/to/frame-control/scripts/miracast-hwsim-proof.sh $REPO $HOME/.cache/frame-miracast-vm/root"
#
# Inside the VM it runs as root. Arguments: REPO WPA_ROOT (the extracted
# wpasupplicant/iw packages). Third argument "headset" adds a simulated AP
# and tests the headset helper on a radio already connected to Wi-Fi.
set -u
# This script creates network namespaces and moves radios. Refuse physical hosts.
grep -q 'virtme' /proc/cmdline || { echo 'Run inside a disposable virtme VM only'; exit 1; }
REPO=$1
W=$2/usr/sbin
MODE=${3:-companion}
RUN=/run/mc
mkdir -p $RUN
cd $RUN
fail=0
pass() { echo "PASS: $*"; }
bad() { echo "FAIL: $*"; fail=1; diag; }
diag() {
  echo "--- helper.log"; tail -8 $RUN/helper.log 2>/dev/null
  echo "--- sink wpa (P2P/WPS events)"; grep -E 'P2P-|WPS-|CTRL_IFACE: P2P_CONNECT|EAPOL|fail' $RUN/wpa-sink.log 2>/dev/null | grep -v DEBUG | tail -15
  echo "--- phone wpa"; grep -E 'P2P-|WPS-' $RUN/wpa-phone.log 2>/dev/null | tail -10
  echo "--- sink addresses"; in_sink ip -br addr; in_sink ip route
  echo "--- dnsmasq"; tail -5 $RUN/dnsmasq.log 2>/dev/null
  echo "--- sim"; cat $RUN/sim.log 2>/dev/null
}
in_sink() { ip netns exec sink "$@"; }
in_phone() { ip netns exec phone "$@"; }
pcli() { in_phone $W/wpa_cli -p $RUN/wpa-phone -i "$PDEV" "$@"; }
wait_for() { # seconds command...
  local t=$1; shift
  for _ in $(seq $((t * 5))); do "$@" >/dev/null 2>&1 && return 0; sleep 0.2; done
  return 1
}

radios=2
[ "$MODE" = headset ] && radios=3
modprobe mac80211_hwsim radios="$radios" || { echo "FAIL: no mac80211_hwsim"; exit 1; }
ip netns add sink
ip netns add phone
phys=($($W/iw dev | awk '/^phy#/{print "phy"substr($1,5)}'))
$W/iw phy "${phys[0]}" set netns name sink
$W/iw phy "${phys[1]}" set netns name phone
SIF=$(in_sink $W/iw dev | awk '/Interface/{print $2}')
PIF=$(in_phone $W/iw dev | awk '/Interface/{print $2}')
if [ "$MODE" = headset ]; then
  # The production helper has fixed paths and a fixed interface. Use the
  # disposable VM's /run and simulated radios, never a real supplicant.
  [ ! -e /run/wpa_supplicant ] || { echo "Busy control path"; exit 1; }
  [ "$SIF" = wlan0 ] || in_sink ip link set "$SIF" name wlan0 || exit 1
  SIF=wlan0
  ln -s "$RUN/wpa-sink" /run/wpa_supplicant
  ip netns add ap
  $W/iw phy "${phys[2]}" set netns name ap
  AIF=$(ip netns exec ap $W/iw dev | awk '/Interface/{print $2}')
  printf 'network={\n ssid="cast-proof"\n mode=2\n frequency=2412\n key_mgmt=NONE\n}\n' > ap.conf
  ip netns exec ap $W/wpa_supplicant -B -Dnl80211 -i "$AIF" -c ap.conf -f "$RUN/ap.log"
  ip netns exec ap ip addr add 192.168.7.1/24 dev "$AIF"
fi
in_sink ip link set lo up
in_phone ip link set lo up
# device_type and config_methods live in the config: wpa_supplicant can't
# read them back, so the helper never sets them (docs/miracast-receiver.md).
printf 'ctrl_interface=DIR=%s/wpa-sink\nupdate_config=0\ndevice_name=sink-radio\ndevice_type=7-0050F204-1\nconfig_methods=virtual_push_button\n' $RUN > sink.conf
printf 'ctrl_interface=DIR=%s/wpa-phone\nupdate_config=0\ndevice_name=Galaxy-sim\nconfig_methods=virtual_push_button\n' $RUN > phone.conf
if [ "$MODE" = headset ]; then
  sed -i '/device_type=/d; /config_methods=/d' sink.conf
  printf 'network={\n ssid="cast-proof"\n key_mgmt=NONE\n}\n' >> sink.conf
fi
in_sink $W/wpa_supplicant -B -Dnl80211 -i "$SIF" -c sink.conf -f $RUN/wpa-sink.log -d
in_phone $W/wpa_supplicant -B -Dnl80211 -i "$PIF" -c phone.conf -f $RUN/wpa-phone.log -d
sleep 2
if [ "$MODE" = headset ]; then
  in_sink ip addr add 192.168.7.2/24 dev "$SIF"
  wait_for 15 in_sink ping -c1 -W1 192.168.7.1 || { bad "initial Wi-Fi association"; exit 1; }
  pass "connected to simulated access point"
fi
SDEV=$(ls $RUN/wpa-sink | grep '^p2p-dev-' || echo "$SIF")
PDEV=$(ls $RUN/wpa-phone | grep '^p2p-dev-' || echo "$PIF")
SINK_ADDR=$(in_sink $W/wpa_cli -p $RUN/wpa-sink -i "$SDEV" status | sed -n 's/^p2p_device_address=//p')
PHONE_ADDR=$(pcli status | sed -n 's/^p2p_device_address=//p')
echo "sink $SINK_ADDR on $SDEV, phone $PHONE_ADDR on $PDEV"
pcli set wifi_display 1 >/dev/null
pcli wfd_subelem_set 0 000600101c440032 >/dev/null  # a WFD source, RTSP 7236

agent_status() { in_sink python3 -c '
import json, sys, urllib.request
print(json.dumps(json.load(urllib.request.urlopen("http://127.0.0.1:%s/status?k=tok" % sys.argv[1]))["miracast"]))' "$APORT"; }
agent_source() { in_sink python3 -c '
import json, sys, urllib.request
req = urllib.request.Request("http://127.0.0.1:%s/source?k=tok%s" % (sys.argv[1], ("&addr=" + sys.argv[2]) if sys.argv[2] else ""), method="POST", data=b"")
print(urllib.request.urlopen(req).read().decode())' "$APORT" "$1"; }

start_agent() {
  mkfifo $RUN/agent.in 2>/dev/null
  (sleep 600 > $RUN/agent.in &)
  in_sink env FRAME_MAC_VIEW_TOKEN=tok python3 "$REPO/ui/frame_miracast_agent.py" serve \
    --page "$REPO/ui/mac-view.html" --exit-on-eof < $RUN/agent.in > $RUN/agent.out 2>&1 &
  wait_for 10 grep -q listening $RUN/agent.out
  APORT=$(sed -n 's/.*127.0.0.1:\([0-9]*\).*/\1/p' $RUN/agent.out | head -1)
}

phone_group_up() { # GO side: address, DHCP server, simulated source
  local gif=$1
  in_phone ip addr add 192.168.49.1/24 dev "$gif"
  in_phone dnsmasq --no-daemon --interface="$gif" --bind-interfaces --except-interface=lo \
    --dhcp-range=192.168.49.10,192.168.49.50,255.255.255.0,1h --no-resolv --port=0 \
    --dhcp-leasefile=$RUN/phone.leases --pid-file=$RUN/dnsmasq.pid > $RUN/dnsmasq.log 2>&1 &
  # Bounded: a sink that never reaches PLAY can't hold the run.
  in_phone timeout 60 python3 "$REPO/tests/wfd_sim.py" --host 192.168.49.1 --port 7236 --seconds 4 > $RUN/sim.log 2>&1 &
  SIM=$!
}

phone_group_down() {
  kill "$(cat $RUN/dnsmasq.pid 2>/dev/null)" 2>/dev/null
  for g in $(in_phone ls /sys/class/net | grep '^p2p-'); do pcli p2p_group_remove "$g" >/dev/null; done
  pcli p2p_flush >/dev/null
  sleep 1
}

cast_check() { # name: wait for the handoff, hand it to the agent, require video
  local name=$1 src before
  if ! wait_for 40 grep -q '"source": "192.168.49.1:7236"' $RUN/handoff.json; then
    bad "$name: no handoff (helper log: $(tail -3 $RUN/helper.log | tr '\n' ' '))"; return
  fi
  src=$(python3 -c 'import json;print(json.load(open("'$RUN'/handoff.json"))["source"])')
  before=$(agent_status | python3 -c 'import json,sys;print(json.load(sys.stdin)["frames"])')
  agent_source "$src" >/dev/null
  if wait_for 20 sh -c "$(declare -f in_sink); APORT=$APORT; $(declare -f agent_status); agent_status | grep -q '\"state\": \"playing\"'"; then
    if [ "$MODE" = headset ]; then
      in_sink ping -c1 -W2 192.168.7.1 >/dev/null && pass "$name: normal Wi-Fi during video" || bad "$name: Wi-Fi lost"
    fi
    sleep 1
    local st; st=$(agent_status)
    local frames; frames=$(python3 -c 'import json,sys;print(json.loads(sys.argv[1])["frames"])' "$st")
    frames=$((frames - before))
    if [ "$frames" -gt 30 ]; then pass "$name: approved over Wi-Fi Direct, RTSP negotiated, $frames access units over RTP ($st)"
    else bad "$name: playing but only $frames frames ($st)"; fi
  else
    bad "$name: never playing ($(agent_status))"
  fi
  wait "$SIM" 2>/dev/null
  grep -q "teardown-from-trigger" $RUN/sim.log && pass "$name: sender teardown reached the sink" || bad "$name: sim log $(cat $RUN/sim.log)"
  agent_source "" >/dev/null
}

if [ "$MODE" = headset ]; then
  # Test the stock, shared-supplicant path without a static display type.
  # A separate script drives the same approval pipe as the headset UI.
  start_agent
  for pattern in connect join decline; do
    in_sink timeout 75 python3 "$REPO/tests/miracast_radio_driver.py" "$REPO" "$PHONE_ADDR" "$pattern" \
      "$RUN/handoff.json" > "$RUN/helper.log" 2>&1 &
    HELPER=$!
    wait_for 8 grep -q listening "$RUN/helper.log" || { bad "$pattern: helper did not start"; exit 1; }
    if [ "$pattern" = join ]; then
      pcli p2p_group_add >/dev/null
      wait_for 10 sh -c "ip netns exec phone ls /sys/class/net | grep -q '^p2p-'"
      GIF=$(in_phone ls /sys/class/net | grep '^p2p-' | head -1)
      phone_group_up "$GIF"
    fi
    pcli p2p_find >/dev/null
    if wait_for 15 sh -c "ip netns exec phone $W/wpa_cli -p $RUN/wpa-phone -i $PDEV p2p_peer $SINK_ADDR | grep -q 'device_name=Steam Frame'"; then
      pass "$pattern: found Steam Frame"
    else
      bad "$pattern: discovery"
    fi
    if [ "$pattern" = join ]; then
      in_phone $W/wpa_cli -p $RUN/wpa-phone -i "$GIF" wps_pbc >/dev/null
      pcli p2p_invite group="$GIF" peer="$SINK_ADDR" >/dev/null
    else
      pcli p2p_connect "$SINK_ADDR" pbc go_intent=15 >/dev/null
      if [ "$pattern" = connect ]; then
        wait_for 20 sh -c "ip netns exec phone ls /sys/class/net | grep -q '^p2p-'"
        phone_group_up "$(in_phone ls /sys/class/net | grep '^p2p-' | head -1)"
      fi
    fi
    if [ "$pattern" != decline ]; then cast_check "$pattern"; fi
    wait "$HELPER" || bad "$pattern: helper failed"
    grep -q approval "$RUN/helper.log" && pass "$pattern: explicit approval requested" || bad "$pattern: no prompt"
    if [ "$pattern" = decline ]; then
      grep -q connected "$RUN/helper.log" && bad "decline: connected" || pass "decline: no handoff"
    fi
    phone_group_down
    wfd=$(in_sink $W/wpa_cli -p $RUN/wpa-sink -i "$SDEV" wfd_subelem_get 0)
    [ -z "$wfd" ] && pass "$pattern: WFD cleared" || bad "$pattern: stale WFD"
    in_sink ls /sys/class/net | grep -q '^p2p-' && bad "$pattern: orphan group" || pass "$pattern: group cleanup"
    in_sink ping -c1 -W2 192.168.7.1 >/dev/null && pass "$pattern: normal Wi-Fi after cleanup" || bad "$pattern: Wi-Fi lost"
  done
  echo "RESULT: $([ "$fail" = 0 ] && echo PASS || echo FAIL)"
  exit "$fail"
fi

start_agent

# A: the phone starts GO negotiation (stock Android Smart View pattern).
in_sink python3 "$REPO/ui/frame_miracast_p2p.py" --ctrl $RUN/wpa-sink/$SDEV --name "Frame Miracast" \
  --allow "$PHONE_ADDR" --handoff $RUN/handoff.json --seconds 60 > $RUN/helper.log 2>&1 &
HELPER=$!
sleep 2
pcli p2p_find >/dev/null
if wait_for 20 sh -c "in_phone() { ip netns exec phone \"\$@\"; }; in_phone $W/wpa_cli -p $RUN/wpa-phone -i $PDEV p2p_peer $SINK_ADDR | grep -q 'device_name=Frame Miracast'"; then
  wfd=$(pcli p2p_peer "$SINK_ADDR" | sed -n 's/^wfd_subelems=//p')
  [ "$wfd" = 00000600111c440032 ] && pass "A: phone sees the sink as a Miracast primary sink ($wfd)" || bad "A: sink WFD IE $wfd"
else
  bad "A: phone never saw the sink advertising"
fi
pcli p2p_connect "$SINK_ADDR" pbc go_intent=15 >/dev/null
if wait_for 30 sh -c "ip netns exec phone ls /sys/class/net | grep -q '^p2p-'"; then
  phone_group_up "$(in_phone ls /sys/class/net | grep '^p2p-' | head -1)"
  cast_check A
else
  bad "A: no group formed ($(tail -3 $RUN/helper.log | tr '\n' ' '))"
fi
phone_group_down
kill -INT $HELPER; wait $HELPER
in_sink ls /sys/class/net | grep -q '^p2p-' && bad "A: helper left a group behind" || pass "A: helper removed its group on exit"
name=$(in_sink $W/wpa_cli -p $RUN/wpa-sink -i "$SDEV" get device_name)
[ "$name" = sink-radio ] && pass "A: device name restored ($name)" || bad "A: device name left as $name"
wfd=$(in_sink $W/wpa_cli -p $RUN/wpa-sink -i "$SDEV" wfd_subelem_get 0)
[ -z "$wfd" ] && pass "A: sink WFD IE cleared on exit" || bad "A: WFD IE left as $wfd"

# B: the phone runs its own group and invites the sink (Samsung DeX pattern).
in_sink python3 "$REPO/ui/frame_miracast_p2p.py" --ctrl $RUN/wpa-sink/$SDEV --name "Frame Miracast" \
  --allow "$PHONE_ADDR" --handoff $RUN/handoff.json --seconds 60 > $RUN/helper.log 2>&1 &
HELPER=$!
sleep 2
pcli p2p_group_add >/dev/null
wait_for 10 sh -c "ip netns exec phone ls /sys/class/net | grep -q '^p2p-'"
GIF=$(in_phone ls /sys/class/net | grep '^p2p-' | head -1)
phone_group_up "$GIF"
pcli p2p_find >/dev/null
wait_for 20 sh -c "ip netns exec phone $W/wpa_cli -p $RUN/wpa-phone -i $PDEV p2p_peer $SINK_ADDR | grep -q device_name"
in_phone $W/wpa_cli -p $RUN/wpa-phone -i "$GIF" wps_pbc >/dev/null
pcli p2p_invite group="$GIF" peer="$SINK_ADDR" >/dev/null
grep -q 'P2P_CONNECT .* pbc join' $RUN/wpa-sink.log 2>/dev/null || true
cast_check B
grep -q "P2P_CONNECT $PHONE_ADDR pbc join" $RUN/wpa-sink.log && pass "B: invitation answered with pbc join" || bad "B: no join in wpa log"
phone_group_down
kill -INT $HELPER; wait $HELPER

# C: an unlisted sender with nobody to ask is refused, never connected.
in_sink setsid python3 "$REPO/ui/frame_miracast_p2p.py" --ctrl $RUN/wpa-sink/$SDEV --name "Frame Miracast" \
  --handoff $RUN/handoff.json --seconds 25 < /dev/null > $RUN/helper.log 2>&1 &
HELPER=$!
sleep 2
pcli p2p_find >/dev/null
wait_for 20 sh -c "ip netns exec phone $W/wpa_cli -p $RUN/wpa-phone -i $PDEV p2p_peer $SINK_ADDR | grep -q device_name"
pcli p2p_connect "$SINK_ADDR" pbc go_intent=15 >/dev/null
sleep 15
if in_sink ls /sys/class/net | grep -q '^p2p-'; then bad "C: unapproved sender got a group"
else pass "C: unapproved sender refused (no group; $(grep -c 'P2P_REJECT' $RUN/wpa-sink.log) reject(s))"; fi
grep -q '"source": null' $RUN/handoff.json && pass "C: no source handed off" || bad "C: handoff $(cat $RUN/handoff.json)"
phone_group_down
wait $HELPER

# D: a radio that already has a group is refused before any change.
in_sink $W/wpa_cli -p $RUN/wpa-sink -i "$SDEV" p2p_group_add >/dev/null
sleep 2
in_sink python3 "$REPO/ui/frame_miracast_p2p.py" --ctrl $RUN/wpa-sink/$SDEV --seconds 5 > $RUN/helper.log 2>&1
grep -q 'already has a Wi-Fi Direct group' $RUN/helper.log && pass "D: busy radio refused" || bad "D: $(cat $RUN/helper.log)"
in_sink ls /sys/class/net | grep -q '^p2p-' && pass "D: the existing group was left alone" || bad "D: existing group removed"

echo "RESULT: $([ $fail = 0 ] && echo PASS || echo FAIL)"
exit $fail
