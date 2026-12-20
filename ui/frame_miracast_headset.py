"""One opt-in casting session owned by the headset panel's local server."""
import json
import os
from pathlib import Path
import re
import select
import subprocess
import sys
import threading
import time
from urllib.parse import urlencode

from frame_macview import MacViewError
from frame_miracastview import MiracastView, SRC, parse_source


RADIO = Path(__file__).resolve().with_name('frame_miracast_radio.py')
AUTH_PROMPT = 'frame-cast-auth'
AUTH_FAILED = 'Could not authorize Wi-Fi Direct. Check the Developer Mode password and try again.'
STATES = {'listening', 'approval', 'connecting', 'connected', 'off', 'error'}


class LocalView(MiracastView):
    """The regular user owns the receiver. The panel can reach its loopback port directly."""

    def __init__(self, source):
        parse_source(source)
        super().__init__([], None, None, source=source)

    def agent_command(self):
        return [sys.executable, '-I', '-B', '-u', str(RADIO.with_name('frame_miracast_agent.py'))]

    def agent_environment(self):
        return {'PATH': '/usr/bin:/bin', 'FRAME_MAC_VIEW_TOKEN': self.token, 'FRAME_MIRACAST_SOURCE': self.source}

    def url(self):
        ticket = self.call('/ticket', method='POST', src=SRC)['ticket']
        query = urlencode(dict(t=ticket, src=SRC, host='miracast', codec='h264'))
        return f'http://127.0.0.1:{self.port}/view?{query}'

    def shutdown(self):
        # There is no SSH tunnel or dedicated browser process to close.
        if self.agent:
            self.agent.stdin.close()
            try:
                self.agent.wait(3)
            except subprocess.TimeoutExpired:
                self._reap_agent(self.agent)
            self.agent.stdout.close()


def start_helper():
    # No sudoers edits, reusable timestamp, shell, or password in argv or env.
    return subprocess.Popen(['/usr/bin/sudo', '-S', '-k', '-p', AUTH_PROMPT + '\n', '--',
                             '/usr/bin/python3', '-I', '-S', '-B', '-u', str(RADIO)],
                            env={'PATH': '/usr/bin:/bin', 'LC_ALL': 'C'}, cwd='/',
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            start_new_session=True, bufsize=0)


class Receiver:
    def __init__(self):
        self.lock = threading.RLock()
        self.proc = self.worker = self.view = None
        self.state = {'state': 'off'}

    def action(self, body):
        action = body.get('action')
        with self.lock:
            if action == 'start':
                if self.proc:
                    raise ValueError('A casting session is already running.')
                password = body.pop('password', None)
                if not isinstance(password, str) or not 0 < len(password) <= 512 or re.search(r'[\r\n\x00]', password):
                    raise ValueError('Enter your Developer Mode password.')
                proc = start_helper()
                self.proc = proc
                self.state = {'state': 'starting'}
                # Thread keeps its args until exit. Pop the password immediately so
                # it isn't retained for the duration of a movie.
                self.worker = threading.Thread(target=self._run, args=(proc, [password]), daemon=True)
                self.worker.start()
            elif action in ('accept', 'decline'):
                current = self.state.get('request')
                if not current or self.state['state'] != 'approval' or body.get('request') != current:
                    raise ValueError('This pairing request has expired.')
                self.proc.stdin.write(f'{action} {current}\n'.encode())
                self.state = {'state': 'connecting' if action == 'accept' else 'stopping'}
            elif action == 'stop':
                if self.proc:
                    self.state = {'state': 'stopping'}
                    self.proc.stdin.close()  # EOF restores the radio even if the UI disappears
                else:
                    self.state = {'state': 'off'}
            elif action == 'view':
                if self.state['state'] != 'playing' or not self.view:
                    raise ValueError('The sender is no longer casting.')
                return {'url': self.view.url()}
            elif action != 'status':
                raise ValueError('Unknown wireless display action.')
            return dict(self.state)

    def _run(self, proc, credentials):
        # The helper sends a bounded line on each transition. sudo prompts on
        # stderr. Respond once and never forward its output to the page or logs.
        final = {'state': 'error', 'message': AUTH_FAILED}
        stream = None
        password = credentials.pop()
        deadline = time.monotonic() + 15
        data = b''
        try:
            while True:
                if deadline and time.monotonic() >= deadline:
                    break
                if select.select([proc.stdout], [], [], .4)[0]:
                    block = os.read(proc.stdout.fileno(), 4096)
                    if not block:
                        break
                    data += block
                    if len(data) > 8192:
                        break
                    while b'\n' in data:
                        line, data = data.split(b'\n', 1)
                        if line.rstrip() == AUTH_PROMPT.encode():
                            if password is None:
                                return
                            proc.stdin.write(password.encode() + b'\n')
                            password = None
                            continue
                        if not line.startswith(b'{'):
                            continue
                        update = json.loads(line)
                        state = update['state']
                        if state not in STATES:
                            return
                        password = None
                        if state in ('off', 'error'):
                            final = update
                            return
                        final = {'state': 'error', 'message': 'The wireless display helper stopped unexpectedly.'}
                        deadline = None
                        if state == 'connected':
                            stream = LocalView(update.pop('source'))
                            deadline = time.monotonic() + 35
                            final = {'state': 'error', 'message': 'The sender did not start video. Try casting again.'}
                        with self.lock:
                            if self.state['state'] != 'stopping':
                                self.state = update
                if stream:
                    status = stream.receiver()
                    with self.lock:
                        if self.state['state'] == 'stopping':
                            continue
                        if status['state'] == 'playing':
                            deadline = None
                            self.view = stream
                            self.state = {'state': 'playing', 'mode': status['mode'], 'input': status['input'],
                                          'control': status['control']}
                        elif self.view:
                            final = {'state': 'off'}
                            return
        except (OSError, ValueError, KeyError, MacViewError, subprocess.SubprocessError):
            final = {'state': 'error', 'message': 'The wireless display session failed. Check Wi-Fi and try again.'}
        finally:
            proc.stdin.close()
            if stream:
                stream.shutdown()
            try:
                proc.wait(timeout=20)
            except subprocess.TimeoutExpired:
                proc.terminate()
                final = {'state': 'error', 'message': 'Wi-Fi Direct did not stop cleanly. Restart the Frame.'}
            proc.stdout.close()
            with self.lock:
                if self.state['state'] == 'stopping' and final.get('message') == AUTH_FAILED:
                    final = {'state': 'off'}
                self.view = self.proc = None
                self.state = final

    def shutdown(self):
        self.action({'action': 'stop'})
        if self.worker:
            self.worker.join(timeout=25)
