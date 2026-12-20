"""Drive the real privileged headset helper in the hwsim VM only."""
import json
from pathlib import Path
import subprocess
import sys
import time


def main(repo, expected, pattern, handoff):
    path = Path(handoff)
    path.unlink(missing_ok=True)
    helper = Path(repo) / 'ui/frame_miracast_radio.py'
    with subprocess.Popen([sys.executable, '-I', '-S', '-B', '-u', str(helper)],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as proc:
        for line in proc.stdout:
            data = json.loads(line)
            print(data['state'], data.get('message', ''), flush=True)
            if data['state'] == 'approval':
                assert data['address'] == expected
                choice = 'decline' if pattern == 'decline' else 'accept'
                print(choice, data['request'], file=proc.stdin, flush=True)
            if data['state'] == 'connected':
                path.write_text(line)
                time.sleep(10)
                print('stop', file=proc.stdin, flush=True)
        return proc.wait(5)


if __name__ == '__main__':
    sys.exit(main(*sys.argv[1:]))
