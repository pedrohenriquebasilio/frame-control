#!/bin/bash
# ab.sh LABEL HELPER [obs_source.py options]: one OBS latency run.
# Needs OBS with obs-websocket on 127.0.0.1:4455 (no auth), python with
# websockets, ffmpeg and `ssh frame`. Opens the Media Source 0-2 s after the
# stream starts, so keyframe phase is sampled evenly.
# The reported A/B alternated: for i in 1..8: ab.sh before OLD; ab.sh after NEW
cd "$(dirname "$0")"
P=${PYTHON:-python3}; label=$1; helper=$2; shift 2
setup="sleep \$($P -c 'import random;print(round(random.uniform(0,2),2))'); $P obs_source.py $*"
exec $P measure.py --label "$label" --helper "$helper" --duration 20 --warmup 6 \
  --obs ws://127.0.0.1:4455 --obs-setup "$setup"
