"""Exercise PipeWire's real native HFP backend with a synthetic phone in a disposable container."""
import contextlib
import http.client
import json
import os
import secrets
from pathlib import Path
import socket
import subprocess
import sys
import threading
import time

import dbus
import dbus.mainloop.glib
import dbus.service
from gi.repository import GLib

if (not Path('/.dockerenv').exists() or os.getuid() != 1100 or Path('/run/dbus/system_bus_socket').exists()
        or Path('/dev/snd').exists() or (Path('/run/user/1100') / 'pipewire-0').exists()):
    raise RuntimeError('Run only in the isolated test container described in docs/evidence/phone-calls-2026-12-20.md')
assert os.environ['DBUS_SESSION_BUS_ADDRESS'] == os.environ['DBUS_SYSTEM_BUS_ADDRESS']
assert os.environ['XDG_RUNTIME_DIR'] == '/run/user/1100'
sys.path.insert(0, '/work/ui')
os.environ.update(FRAME_LOCAL='1', FRAME_HEADSET_RUNTIME='1', FRAME_UI_KEY=secrets.token_hex(24),
                  FRAME_CONTROL_TELEMETRY='0', FRAME_CONTROL_DATA_DIR='/tmp/phone-test')
import frame_phone_calls as calls
import server

ADAPTER = '/org/bluez/hci0'
DEVICE = ADAPTER + '/dev_42_00_00_00_00_01'
HF = '0000111e-0000-1000-8000-00805f9b34fb'
AG = '0000111f-0000-1000-8000-00805f9b34fb'
ADDRESS = '42:00:00:00:00:01'
local, remote = socket.socketpair()
ready = threading.Event()
reject_answer = threading.Event()
commands = []


class BlueZ(dbus.service.Object):
    @dbus.service.method('org.freedesktop.DBus.ObjectManager', out_signature='a{oa{sa{sv}}}')
    def GetManagedObjects(self):
        return {
            '/org/bluez': {'org.bluez.ProfileManager1': {}},
            ADAPTER: {'org.bluez.Adapter1': {
                'Powered': True, 'Address': '42:00:00:00:00:00', 'UUIDs': [HF], 'Alias': 'Private'}},
            DEVICE: {'org.bluez.Device1': {
                'Adapter': dbus.ObjectPath(ADAPTER), 'Address': ADDRESS, 'UUIDs': [AG],
                'Paired': True, 'Connected': True, 'Trusted': True, 'Blocked': False,
                'Alias': 'Private phone', 'ServicesResolved': True, 'Class': dbus.UInt32(0x020c)}},
        }


class Profiles(dbus.service.Object):
    @dbus.service.method('org.bluez.ProfileManager1', in_signature='osa{sv}', sender_keyword='sender')
    def RegisterProfile(self, path, uuid, options, sender=None):
        print('Registered', path, uuid)
        if uuid == HF:
            proxy = self.connection.get_object(sender, path, introspect=False)
            proxy.NewConnection(dbus.ObjectPath(DEVICE), dbus.types.UnixFd(local), dbus.Dictionary({}, signature='sv'),
                                dbus_interface='org.bluez.Profile1', reply_handler=local.close,
                                error_handler=lambda error: print('NewConnection:', error))


def send(*lines):
    remote.sendall(('\r\n' + '\r\n'.join(lines) + '\r\n').encode())


def phone():
    replies = {'AT+CIND=?': '+CIND: ("service",(0,1)),("call",(0,1)),("callsetup",(0-3)),("callheld",(0-2))',
               'AT+CIND?': '+CIND: 1,0,0,0'}
    for cmd in remote.makefile('r', newline='\r'):
        cmd = cmd.strip()
        print('phone received', cmd)
        commands.append(cmd)
        if cmd.startswith('AT+BRSF='):
            send('+BRSF: 0', 'OK')
        elif cmd in replies:
            send(replies[cmd], 'OK')
        elif cmd == 'ATA' and reject_answer.is_set():
            send('ERROR')
        elif cmd in ('AT+CLIP=1', 'AT+CMER=3,0,0,1', 'ATA', 'AT+CHUP', 'AT+BCC'):
            send('OK')
            if cmd == 'AT+CLIP=1':
                ready.set()
        else:
            send('ERROR')


def run(port):
    def post(body, key=server.UI_KEY, status=200):
        with contextlib.closing(http.client.HTTPConnection('127.0.0.1', port, timeout=5)) as conn:
            conn.request('POST', '/api/headset/calls', json.dumps(body),
                         {'Content-Type': 'application/json', 'X-Frame-UI': key})
            response = conn.getresponse()
            assert response.status == status
            raw = response.read().decode()
            assert all(private not in raw for private in (ADDRESS, 'Private phone', 'LineIdentification', '/ag1'))
            return json.loads(raw)

    assert ready.wait(5)
    post({'action': 'enable'}, key='wrong', status=403)
    state = post({'action': 'enable'})
    assert state['state'] == 'ready'
    session = state['session']

    def expect(expected):
        for _ in range(20):
            result = post({'action': 'status', 'session': session})
            if result['state'] == expected:
                print('observed', expected, result.get('audio', ''))
                return result
            time.sleep(.03)
        raise AssertionError((expected, result['state'], result.get('message')))

    def act(action, state):
        reply = post({'action': action, 'session': session, 'token': state['token']})
        assert reply['state'] == 'requested', reply.get('message')

    send('+CIEV: 3,1', 'RING', '+CLIP: "0000",129')
    act('decline', expect('incoming'))
    send('+CIEV: 3,0')
    expect('ready')
    send('+CIEV: 3,1', 'RING', '+CLIP: "0000",129')
    act('answer', expect('incoming'))
    send('+CIEV: 2,1', '+CIEV: 3,0')
    assert expect('active')['audio'] == 'unverified'
    audio()
    active = expect('active')
    assert active['audio'] == 'available'
    act('audio', active)
    act('hangup', expect('active'))
    send('+CIEV: 2,0')
    expect('ready')
    assert post({'action': 'disable', 'session': session}) == {'state': 'off'}
    session = post({'action': 'enable'})['session']
    reject_answer.set()
    send('+CIEV: 3,1', 'RING')
    incoming = expect('incoming')
    request = {'action': 'answer', 'session': session, 'token': incoming['token']}
    assert post(request) == {'state': 'off', 'message': calls.UNAVAILABLE}
    assert post(request) == {'state': 'off'}
    assert [c for c in commands if c in ('AT+CHUP', 'ATA', 'AT+BCC')] == [
        'AT+CHUP', 'ATA', 'AT+BCC', 'AT+CHUP', 'ATA']
    assert not any(c.startswith('ATD') for c in commands)


@contextlib.contextmanager
def child(*args, **kwargs):
    with subprocess.Popen(args, **kwargs) as process:
        try:
            yield
        finally:
            process.terminate()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()


def audio():
    # No SCO device in the container. Model the transport state and stream properties,
    # then let real WirePlumber choose and link the silent mic and speaker.
    for name, kind, factory in [('alsa_input.platform-test_Mic_source', 'Source', 'audiotestsrc volume=0.0'),
                                ('alsa_output.platform-test_Speaker_sink', 'Sink', 'support.null-audio-sink')]:
        props = ('{ factory.name=' + factory + ' node.name=' + name + ' media.class=Audio/' + kind +
                 ' priority.session=2000 object.linger=true audio.position=[ MONO ] '
                 'adapter.auto-port-config = { mode = dsp monitor = true position = preserve } }')
        subprocess.run(['pw-cli', 'create-node', 'adapter', props], check=True, timeout=4)
    transport = {'State': {'type': 's', 'data': 'active'}, 'RejectSCO': {'type': 'b', 'data': False}}

    def expect(state):
        for _ in range(30):
            if calls._audio(ADDRESS, transport) == state:
                print('silent graph', state)
                return
            time.sleep(.05)
        raise AssertionError(state)

    def stream(mode):
        props = '{ api.bluez5.profile=headset-audio-gateway api.bluez5.address="' + ADDRESS + '" }'
        return child('pw-cat', mode, '--raw', '--channels=1', '-P', props, '-', stdin=zero, stdout=subprocess.DEVNULL)

    with open('/dev/zero', 'rb') as zero, stream('--playback'):
        with stream('--record'):
            expect('linked')
        expect('unverified')


dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
bus = dbus.bus.BusConnection(os.environ['DBUS_SYSTEM_BUS_ADDRESS'])
assert not bus.name_has_owner('org.bluez') and not bus.name_has_owner(calls.SERVICE)
name = dbus.service.BusName('org.bluez', bus=bus, do_not_queue=True)
manager = BlueZ(bus, '/')
profiles = Profiles(bus, '/org/bluez')
threading.Thread(target=GLib.MainLoop().run, daemon=True).start()
threading.Thread(target=phone, daemon=True).start()
config = Path.home()/'.config/wireplumber/wireplumber.conf.d'
config.mkdir(parents=True)
(config/'private.conf').write_text('wireplumber.profiles = { main = { monitor.bluez.seat-monitoring = disabled } }')
conf = Path.home()/'.config/pipewire/pipewire.conf.d'
conf.mkdir(parents=True)
(conf/'private.conf').write_text('context.spa-libs = { audiotestsrc = audiotestsrc/libspa-audiotestsrc }')
with child('pipewire'):
    for _ in range(100):
        if Path('/run/user/1100/pipewire-0').is_socket():
            break
        time.sleep(.02)
    with child('wireplumber'), server.LoopbackServer(('127.0.0.1', 0), server.Handler) as httpd:
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        try:
            run(httpd.server_port)
        finally:
            httpd.shutdown()
print('Private HFP and audio checks passed')
