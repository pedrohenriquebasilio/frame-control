"""On-Frame casting, with a simulated control socket, no sudo or real radio."""
import io
from pathlib import Path
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'ui'))
import frame_miracast_headset as headset
import frame_miracast_radio as radio

PEER = '02:00:00:00:00:01'
REQUEST = f'P2P-GO-NEG-REQUEST {PEER} dev_passwd_id=4 go_intent=15'
GROUP = f'P2P-GROUP-STARTED p2p-wlan0-1 client go_dev_addr={PEER}'
LINUX = unittest.skipUnless(sys.platform.startswith('linux'), 'Frame receiver runs on Linux')


class Control:
    def __init__(self):
        self.settings = {'wifi_display': '0', 'device_name': 'Original', 'wfd': '', 'p2p_go_intent': '7'}
        self.commands = []
        self.interfaces = 'wlan0\np2p-dev-wlan0'
        self.up = True
        self.sock = object()
        self.fail = None

    def request(self, cmd, timeout=5):
        self.commands.append(cmd)
        if cmd == self.fail:
            return 'FAIL'
        if cmd == 'INTERFACES':
            return self.interfaces
        if cmd == 'STATUS':
            return 'wpa_state=' + ('COMPLETED' if self.up else 'DISCONNECTED')
        if cmd.startswith('GET '):
            return self.settings[cmd[4:]]
        if cmd.startswith('SET '):
            key, value = cmd[4:].split(' ', 1)
            self.settings[key] = value
        if cmd == 'WFD_SUBELEM_GET 0':
            return self.settings['wfd']
        if cmd.startswith('WFD_SUBELEM_SET 0 '):
            self.settings['wfd'] = cmd.split(' ', 2)[-1]
        if cmd == 'P2P_PEER ' + PEER:
            return 'device_name=Demo Phone\nwfd_subelems=00000600101c440032'
        return 'OK'


class RadioSession(unittest.TestCase):
    def setUp(self):
        self.ctrl = Control()
        self.original = dict(self.ctrl.settings)
        self.events = []
        self.calls = []
        self.clock = 0

    def simulate(self, *steps, network=None):
        actions = iter(steps)
        pipe = io.StringIO()
        token = 'ac' * 12

        def poll(*args):
            self.clock += 1
            step = next(actions, 'eof')
            if step == 'drop':
                self.ctrl.up = False
                return [], [], []
            if step in ('accept', 'decline', 'stale', 'eof'):
                pipe.seek(0)
                pipe.truncate()
                if step != 'eof':
                    pipe.write(f'{step} {token}\n' if step != 'stale' else 'accept old\n')
                    pipe.seek(0)
                return [pipe], [], []
            self.ctrl.event = lambda *_: step
            return [self.ctrl.sock], [], []

        def configure(group):
            self.calls.append(group.ifname)
            return '192.168.49.1'

        with patch.object(radio.select, 'select', side_effect=poll), patch.object(radio.secrets, 'token_hex', return_value=token):
            radio.listen(self.ctrl, self.ctrl, self.ctrl, pipe,
                         lambda state, **kw: self.events.append(dict(state=state, **kw)), configure, lambda: self.clock,
                         network=network)

    def test_shared_radio_preserves_station_and_only_removes_our_group(self):
        self.simulate(REQUEST, 'accept', GROUP)
        self.assertEqual([s['state'] for s in self.events], ['listening', 'approval', 'connecting', 'connected'])
        self.assertEqual(self.events[1]['name'], 'Demo Phone')
        self.assertEqual(self.events[-1]['source'], '192.168.49.1:7236')
        self.assertEqual(self.ctrl.settings, self.original)
        self.assertEqual(self.calls, ['p2p-wlan0-1'])
        self.assertIn('P2P_GROUP_REMOVE p2p-wlan0-1', self.ctrl.commands)
        self.assertIn('P2P_UNAUTHORIZE ' + PEER, self.ctrl.commands)
        self.assertFalse(any('DISCONNECT' in c or '*' in c for c in self.ctrl.commands))

    def test_invitation_and_disconnect(self):
        self.simulate('P2P-INVITATION-RECEIVED sa=' + PEER, 'accept', GROUP,
                      'P2P-GROUP-REMOVED p2p-wlan0-1 client')
        self.assertIn(f'P2P_CONNECT {PEER} pbc join', self.ctrl.commands)
        self.assertNotIn('P2P_GROUP_REMOVE p2p-wlan0-1', self.ctrl.commands)
        self.assertEqual(self.ctrl.settings, self.original)

    def test_unknown_group_and_stale_consent_cannot_start_media(self):
        with self.assertRaisesRegex(radio.RadioError, 'expired'):
            self.simulate(GROUP, REQUEST, 'stale')
        self.assertFalse(self.calls)
        self.assertFalse(any(c.startswith('P2P_CONNECT') for c in self.ctrl.commands))
        self.assertEqual(self.ctrl.settings, self.original)

    def test_no_approval_for_another_device_or_station_interface(self):
        for other in (GROUP.replace(PEER, '02:00:00:00:00:02'), GROUP.replace('p2p-wlan0-1', 'wlan0')):
            with self.assertRaisesRegex(radio.RadioError, 'approved'):
                self.simulate(REQUEST, 'accept', other)
            self.assertFalse(self.calls)
            self.assertFalse(any(c.startswith('P2P_GROUP_REMOVE') for c in self.ctrl.commands))

    def test_decline_stops_without_blacklisting_the_sender(self):
        self.simulate(REQUEST, 'decline')
        self.assertFalse(any(c.startswith(('P2P_CONNECT', 'P2P_REJECT')) for c in self.ctrl.commands))
        self.assertFalse(self.calls)
        self.assertEqual(self.ctrl.settings, self.original)
        self.simulate(REQUEST, 'accept', GROUP)
        self.assertEqual(self.events[-1]['state'], 'connected')

    def test_network_manager_owns_the_group_and_cleanup(self):
        net = radio.NetworkManager()
        with patch.object(net, 'nm', return_value='') as nm, patch.object(net, 'state', side_effect=[
                (30, ''), (30, ''), (100, net.uuid)]):
            self.simulate(REQUEST, 'accept', GROUP, network=net)
        calls = [c.args for c in nm.call_args_list]
        self.assertEqual(calls[0][:4], ('connection', 'add', 'save', 'no'))
        settings = dict(zip(calls[0][2::2], calls[0][3::2]))
        self.assertEqual(settings['connection.autoconnect'], 'no')
        self.assertEqual(settings['wifi-p2p.peer'], PEER)
        self.assertEqual((settings['ipv4.method'], settings['ipv6.method']), ('disabled', 'disabled'))
        self.assertEqual(calls[1:], [('connection', 'up', 'uuid', net.uuid),
                                     ('connection', 'delete', 'uuid', net.uuid)])
        self.assertFalse(any(c.startswith(('P2P_CONNECT', 'P2P_GROUP_REMOVE')) for c in self.ctrl.commands))
        self.assertEqual(self.calls, ['p2p-wlan0-1'])

    def test_invitation_joins_only_during_our_own_activation(self):
        net = radio.NetworkManager()
        with patch.object(net, 'nm') as nm, patch.object(net, 'state', side_effect=[
                (30, ''), (30, ''), (50, net.uuid), (100, net.uuid)]):
            self.simulate('P2P-INVITATION-RECEIVED sa=' + PEER, 'accept', GROUP, network=net)
        self.assertEqual(self.ctrl.commands.count('P2P_CONNECT ' + PEER + ' pbc join'), 1)
        self.assertLess(self.ctrl.commands.index('P2P_CANCEL'),
                        self.ctrl.commands.index('P2P_CONNECT ' + PEER + ' pbc join'))
        self.assertEqual(self.ctrl.commands.count('P2P_UNAUTHORIZE ' + PEER), 1)
        nm.assert_called_with('connection', 'delete', 'uuid', net.uuid)
        self.assertEqual(self.calls, ['p2p-wlan0-1'])

    def test_stale_activation_removes_only_our_profile(self):
        net = radio.NetworkManager()
        with patch.object(net, 'nm') as nm, patch.object(net, 'state', side_effect=[
                (30, ''), (30, ''), (50, 'different')]), self.assertRaisesRegex(radio.RadioError, 'ready'):
            self.simulate('P2P-INVITATION-RECEIVED sa=' + PEER, 'accept', network=net)
        self.assertFalse(any(c.startswith('P2P_CONNECT') for c in self.ctrl.commands))
        self.assertNotIn('P2P_CANCEL', self.ctrl.commands)
        nm.assert_called_with('connection', 'delete', 'uuid', net.uuid)
        self.assertEqual(self.ctrl.settings, self.original)

    def test_network_manager_busy_or_lost_before_approval(self):
        net = radio.NetworkManager()
        with patch.object(net, 'state', side_effect=[(30, ''), (100, 'other')]), patch.object(net, 'nm') as nm:
            with self.assertRaisesRegex(radio.RadioError, 'busy'):
                self.simulate(REQUEST, 'accept', network=net)
            nm.assert_not_called()
        self.assertEqual(self.ctrl.settings, self.original)

    def test_unsupported_owner_role_drops_only_the_new_group(self):
        with self.assertRaisesRegex(radio.RadioError, 'hotspot'):
            self.simulate(REQUEST, 'accept', GROUP.replace('client', 'GO'))
        self.assertFalse(self.calls)
        self.assertIn('P2P_GROUP_REMOVE p2p-wlan0-1', self.ctrl.commands)
        self.assertEqual(self.ctrl.settings, self.original)

    def test_existing_connection_or_advertisement_untouched(self):
        self.ctrl.interfaces += '\np2p-wlan0-2'
        with self.assertRaisesRegex(radio.RadioError, 'in use'):
            self.simulate()
        self.ctrl.interfaces = 'wlan0'
        self.ctrl.settings['wfd'] = '000600101c440032'
        with self.assertRaisesRegex(radio.RadioError, 'active'):
            self.simulate()
        self.assertFalse(any('SET' in c or c.startswith('P2P_') for c in self.ctrl.commands))

    def test_network_drop_stops_session(self):
        with self.assertRaisesRegex(radio.RadioError, 'disconnected'):
            self.simulate(REQUEST, 'accept', GROUP, 'drop')
        self.assertEqual(self.ctrl.settings, self.original)
        self.assertIn('P2P_GROUP_REMOVE p2p-wlan0-1', self.ctrl.commands)

    def test_setup_failure_and_cleanup_refusal(self):
        self.ctrl.fail = 'P2P_LISTEN'
        with self.assertRaisesRegex(radio.RadioError, 'refused'):
            self.simulate()
        self.assertEqual(self.ctrl.settings, self.original)
        self.ctrl.fail = 'WFD_SUBELEM_SET 0 '
        with self.assertRaisesRegex(radio.RadioError, 'restore'):
            self.simulate()

    def test_only_a_private_peer_host_route(self):
        group = radio.Group('p2p-wlan0-1', 'client', PEER, '192.168.49.1', '192.168.49.3')
        with patch.object(radio, 'ip', side_effect=['[{"dst":"192.168.1.0/24"}]', '', '',
                                                   '[{"dev":"p2p-wlan0-1"}]']) as run:
            self.assertEqual(radio.assign_address(group), group.go_ip)
            self.assertEqual(run.call_args_list[2].args,
                             ('route', 'add', '192.168.49.1/32', 'dev', group.ifname, 'src', group.ip))
        with patch.object(radio, 'ip', return_value='[{"dst":"192.168.49.0/24"}]') as run:
            with self.assertRaisesRegex(radio.RadioError, 'overlaps'):
                radio.assign_address(group)
            self.assertEqual(run.call_count, 1)
        group.go_ip = '1.1.1.1'
        with self.assertRaisesRegex(radio.RadioError, 'private'):
            radio.assign_address(group)


@LINUX
class Controller(unittest.TestCase):
    def setUp(self):
        self.receiver = headset.Receiver()
        self.addCleanup(self.receiver.shutdown)

    def start(self, script):
        def fake():
            return subprocess.Popen([sys.executable, '-I', '-u', '-c', script], stdin=subprocess.PIPE,
                                    stdout=subprocess.PIPE, bufsize=0)
        with patch.object(headset, 'start_helper', side_effect=fake):
            data = {'action': 'start', 'password': 'fixture'}
            self.receiver.action(data)
            self.assertNotIn('password', data)

    def wait(self, state):
        for _ in range(200):
            s = self.receiver.action({'action': 'status'})
            if s['state'] == state:
                return s
            time.sleep(.02)
        self.fail(s)

    def test_real_pipe_checks_approval_and_stops_on_eof(self):
        self.start("""import sys
print('frame-cast-auth')
assert input() == 'fixture'
print('{"state":"listening"}')
print('{"state":"approval","request":"token"}')
assert input() == 'accept token'
print('{"state":"connecting"}')
sys.stdin.read()
print('{"state":"off"}')
""")
        self.wait('approval')
        with self.assertRaises(ValueError):
            self.receiver.action({'action': 'accept', 'request': 'other'})
        self.receiver.action({'action': 'accept', 'request': 'token'})
        with self.assertRaises(ValueError):
            self.receiver.action({'action': 'accept', 'request': 'token'})
        self.receiver.shutdown()
        self.wait('off')

    def test_auth_failure_does_not_echo_output_or_retry(self):
        self.start("import sys; print('frame-cast-auth'); print(input()); print('frame-cast-auth'); assert not sys.stdin.read()")
        self.assertEqual(self.wait('error')['message'], headset.AUTH_FAILED)

    def test_stop_on_sender_disconnect(self):
        import wfd_sim
        sim = wfd_sim.SimSource().start()
        self.addCleanup(sim.stop)
        self.start("""import sys
print('{"state":"connected","source":"127.0.0.1:%d"}')
sys.stdin.read()
print('{"state":"off"}')
""" % sim.port)
        self.wait('playing')
        url = self.receiver.action({'action': 'view'})['url']
        self.assertTrue(url.startswith('http://127.0.0.1:'))
        self.assertIn('t=', url)
        self.assertNotIn(self.receiver.view.token, url)
        sim.teardown_event.set()
        self.wait('off')
        self.assertIsNone(self.receiver.view)

    def test_invalid_input_cannot_spawn(self):
        with patch.object(headset, 'start_helper') as start:
            for body in ({'action': 'start', 'password': '\n'}, {'action': 'source'}, {'action': 'accept'}, {}):
                with self.assertRaises(ValueError):
                    self.receiver.action(body)
            start.assert_not_called()
