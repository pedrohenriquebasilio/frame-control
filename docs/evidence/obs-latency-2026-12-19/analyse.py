"""Recompute every run's latency summary from its stored events."""
import glob
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from measure import match, summary  # noqa: E402

for path in sorted(glob.glob(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'runs', '*.json'))):
    run = json.load(open(path))
    if 'events' not in run:
        continue
    ev = run['events']
    lat = {k: summary(match(ev['flips'], ev[k])) for k in ('mirror', 'arrived', 'decoded', 'obs') if k in ev if ev[k] or k != 'obs'}
    print(os.path.basename(path), json.dumps({k: (v.get('median_ms'), v.get('n'), v.get('min_ms'), v.get('max_ms')) for k, v in lat.items()}))
