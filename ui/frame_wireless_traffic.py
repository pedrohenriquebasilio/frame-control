"""On-demand PC interface deltas. No packet capture, Steam session or headset access."""
import base64
from datetime import datetime, timezone
import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
import threading
import time

from frame_wireless import TIMEOUT, guid
from frame_wireless_doctor import Reader

_lock = threading.Lock()
_key = secrets.token_bytes(16)

# One noninteractive process for the whole window. Refresh the adapters at
# each tick so a disappearing interface cannot look like zero traffic.
WINDOWS_SAMPLE = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
$timer = [Diagnostics.Stopwatch]::StartNew()
$ticks = @(foreach ($i in 0..3) {
  if ($i) { Start-Sleep -Milliseconds 1000 }
  $rows = @(foreach ($nic in [Net.NetworkInformation.NetworkInterface]::GetAllNetworkInterfaces()) {
    if ($nic.NetworkInterfaceType -notin 'Wireless80211','Ethernet') { continue }
    $row = @{id=$nic.Id; name=$nic.Name; wifi=($nic.NetworkInterfaceType -eq 'Wireless80211')}
    try {
      $s = $nic.GetIPStatistics()
      $row.tx = $s.BytesSent
      $row.rx = $s.BytesReceived
      $row.drops = $s.OutgoingPacketsDiscarded
      $row.errors = $s.OutgoingPacketsWithErrors
    } catch {}
    $row
  })
  @{seconds=$timer.Elapsed.TotalSeconds; rows=$rows}
})
ConvertTo-Json -InputObject $ticks -Depth 5 -Compress
"""


def _windows_ticks():
    exe = os.path.join(os.environ.get('SystemRoot', r'C:\Windows'), 'System32',
                       'WindowsPowerShell', 'v1.0', 'powershell.exe')
    command = base64.b64encode(WINDOWS_SAMPLE.encode('utf-16-le')).decode('ascii')
    result = subprocess.run([exe, '-NoProfile', '-NonInteractive', '-EncodedCommand', command],
                            stdin=subprocess.DEVNULL, capture_output=True, timeout=TIMEOUT,
                            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    if result.returncode or len(result.stdout) > 1_000_000:
        raise ValueError('Bad counter sample')
    ticks = json.loads(result.stdout.decode('utf-8-sig'))
    for tick in ticks:
        for row in tick['rows']:
            row['id'] = guid(row['id'])
    return ticks


def _linux_rows(reader):
    def counter(path):
        value = reader.read(path)
        return int(value) if value and re.fullmatch('[0-9]{1,20}', value) else None

    rows = []
    for path in reader.entries(reader.sysfs / 'class/net'):
        wifi = (path / 'wireless').exists() or (path / 'phy80211').exists()
        # Include physical Ethernet too. Some USB adapters expose a netdev
        # without a WLAN type. Never guess which device belongs to Steam.
        if not wifi and not ((path / 'device').exists() and reader.read(path / 'type') == '1'):
            continue
        index = counter(path / 'ifindex')
        stats = path / 'statistics'
        row = dict(id=str(index), name=path.name, wifi=wifi,
                   tx=counter(stats / 'tx_bytes'), rx=counter(stats / 'rx_bytes'),
                   drops=counter(stats / 'tx_dropped'), errors=counter(stats / 'tx_errors'))
        if index and counter(path / 'ifindex') == index:
            rows.append(row)
    return rows


def _linux_ticks():
    ticks = []
    for i in range(4):
        if i:
            time.sleep(1)
        rows = _linux_rows(Reader())
        ticks.append(dict(seconds=time.monotonic(), rows=rows))
    return ticks


def _deltas(rows, field):
    values = [row.get(field) for row in rows]
    if any(type(v) is not int or v < 0 for v in values):
        return None
    steps = [b - a for a, b in zip(values, values[1:])]
    return None if min(steps) < 0 else steps


def summarise(ticks):
    if len(ticks) != 4 or any(not 0.5 <= b['seconds'] - a['seconds'] <= 2
                              for a, b in zip(ticks, ticks[1:])):
        raise ValueError('Interrupted sample')
    interfaces = {}
    for i, tick in enumerate(ticks):
        for row in tick['rows']:
            if not row['id'] or not row['name'] or type(row['wifi']) is not bool:
                continue
            identity = (row['id'], row['name'], row['wifi'])
            readings = interfaces.setdefault(identity, [None] * 4)
            # Reject ambiguous joins, even if the two readings happen to agree.
            readings[i] = row if readings[i] is None else {}
    result = []
    for identity, readings in interfaces.items():
        _, name, wifi = identity
        # The browser can match interfaces across reads without receiving
        # Windows GUIDs or cumulative counters. Mask MAC-derived Linux names.
        token = hashlib.blake2s(repr(identity).encode(), key=_key, digest_size=12).hexdigest()
        name = re.sub(r'(?i)(?:[0-9a-f]{2}[:-]?){5}[0-9a-f]{2}', '…', name)
        item = dict(id=token, name=name[:128], wifi=wifi)
        if all(readings):
            for field in ('tx', 'rx', 'drops', 'errors'):
                steps = _deltas(readings, field)
                if steps is not None:
                    item[field] = sum(steps)
                    if field == 'tx':
                        item['idle'] = steps.count(0)
        result.append(item)
    return dict(interfaces=result, seconds=round(ticks[-1]['seconds'] - ticks[0]['seconds'], 3),
                observedAt=datetime.now(timezone.utc).isoformat())


def sample():
    if sys.platform not in ('linux', 'win32') or os.environ.get('FRAME_LOCAL') == '1':
        return {'error': 'Use the wireless doctor on a Windows or Linux PC.'}
    if not _lock.acquire(blocking=False):
        return {'error': 'Another traffic sample is running. Try again shortly.'}
    try:
        return summarise(_windows_ticks() if sys.platform == 'win32' else _linux_ticks())
    except (OSError, subprocess.TimeoutExpired, ValueError, TypeError, KeyError, AttributeError):
        return {'error': 'Could not read PC counters. Retry when the adapters are available.'}
    finally:
        _lock.release()
