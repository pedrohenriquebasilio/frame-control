#!/usr/bin/env python3
"""Create an iPhone Simulator for one CI run and print its UDID.

Uses the newest installed iOS runtime that has a plain iPhone model it supports."""
import json
import re
import subprocess
import sys


def choose(runtimes):
    """The (runtime, device type) identifiers to create, from `simctl list runtimes -j`."""
    ready = [r for r in runtimes if r.get("isAvailable") and ".iOS-" in r["identifier"]]
    for runtime in sorted(ready, key=lambda r: [int(n) for n in r["version"].split(".")], reverse=True):
        phones = [d for d in runtime.get("supportedDeviceTypes", [])
                  if re.match(r"iPhone \d+", d["name"])]
        if phones:
            newest = max(phones, key=lambda d: int(re.match(r"iPhone (\d+)", d["name"]).group(1)))
            return runtime["identifier"], newest["identifier"]
    raise SystemExit("no installed iOS Simulator runtime supports an iPhone")


def main():
    listed = subprocess.run(["xcrun", "simctl", "list", "runtimes", "-j"],
                            check=True, stdout=subprocess.PIPE).stdout
    runtime, device = choose(json.loads(listed)["runtimes"])
    created = subprocess.run(["xcrun", "simctl", "create", sys.argv[1], device, runtime],
                             check=True, stdout=subprocess.PIPE)
    print(created.stdout.decode().strip())


if __name__ == "__main__":
    main()
