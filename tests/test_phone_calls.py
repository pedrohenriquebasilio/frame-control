"""Private HFP fixtures at the command boundary. No real bus, audio session or phone."""
import sandbox  # noqa: F401
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'ui'))
import frame_phone_calls as calls
import server

ADAPTER = '/org/bluez/hci0'
ADDRESS = '42:00:00:00:00:01'
GATEWAY = '/org/pipewire/Telephony/ag1'
CALL = GATEWAY + '/call1'
MIC = 'alsa_input.platform-test_Mic_source'
SPEAKER = 'alsa_output.platform-test_Speaker_sink'


def prop(value, kind='s'):
    return {'type': kind, 'data': value}


def node(number, media, name, **extra):
    return {'id': number, 'type': 'PipeWire:Interface:Node',
            'info': {'props': {'media.class': media, 'node.name': name, **extra}}}


def link(output, target):
    return {'type': 'PipeWire:Interface:Link',
            'info': {'output-node-id': output, 'input-node-id': target, 'state': 'active'}}


class PhoneCalls(unittest.TestCase):
    def setUp(self):
        self.panel = calls.PhoneCalls()
        self.owner = ':1.42'
        self.adapter = {'Powered': prop(True, 'b'), 'UUIDs': prop([calls.HF], 'as')}
        self.device = {'Adapter': prop(ADAPTER, 'o'), 'Address': prop(ADDRESS), 'UUIDs': prop([calls.AG], 'as'),
                       'Paired': prop(True, 'b'), 'Connected': prop(True, 'b'), 'Blocked': prop(False, 'b')}
        self.transport = {'State': prop('idle'), 'RejectSCO': prop(False, 'b')}
        self.gateways = {GATEWAY: {calls.GATEWAY: {'Address': prop(ADDRESS)}, calls.TRANSPORT: self.transport}}
        self.details = {'State': prop('incoming'), 'Name': prop('Private Name'), 'LineIdentification': prop('5550000'),
                        'IncomingLine': prop('private line'), 'Multiparty': prop(False, 'b')}
        self.calls = {CALL: {calls.CALL: self.details}}
        sco = {'api.bluez5.address': ADDRESS, 'api.bluez5.profile': 'headset-audio-gateway'}
        self.graph = [
            {'type': 'PipeWire:Interface:Metadata', 'props': {'metadata.name': 'default'},
             'metadata': [{'key': 'default.audio.sink', 'value': {'name': SPEAKER}},
                          {'key': 'default.audio.source', 'value': {'name': MIC}}]},
            node(1, 'Audio/Source', MIC), node(2, 'Audio/Sink', SPEAKER),
            node(3, 'Stream/Output/Audio', 'caller', **sco), node(4, 'Stream/Input/Audio', 'mic', **sco),
            link(3, 2), link(1, 4)]
        self.writes = []
        self.failure = None
        mock = patch.object(calls, '_run', side_effect=self.run_command)
        self.run_tool = mock.start()
        self.addCleanup(mock.stop)

    def run_command(self, cmd):
        if cmd == ['pw-dump']:
            return json.dumps(self.graph).encode()
        bus = cmd[1]
        service, path, interface, method, *args = cmd[cmd.index('call') + 1:]
        if bus == '--system' and service == 'org.bluez' and method == 'GetManagedObjects':
            data = {ADAPTER: {'org.bluez.Adapter1': self.adapter},
                    ADAPTER + '/dev_42_00_00_00_00_01': {'org.bluez.Device1': self.device}}
        elif method == 'GetNameOwner':
            data = self.owner
        elif bus == '--user' and service == self.owner and interface == calls.MANAGER:
            data = {calls.ROOT: self.gateways, GATEWAY: self.calls}[path]
        else:
            self.writes.append((bus, service, path, interface, method, args))
            if self.failure:
                raise self.failure
            return b''
        return json.dumps({'data': [data]}).encode()

    def enable(self):
        result = self.panel.action({'action': 'enable'})
        self.session = result.get('session')
        return result

    def action(self, action='status', token=None):
        body = {'action': action, 'session': self.session}
        if token is not None:
            body['token'] = token
        return self.panel.action(body)

    def test_local_only_explicit_opt_in_and_strict_actions(self):
        with patch.object(server, 'HEADSET_RUNTIME', False):
            with self.assertRaises(server.Failure) as failure:
                server.POST['/api/headset/calls']({'action': 'enable'})
            self.assertEqual(failure.exception.status, 403)
        self.session = 'invalid'
        for action in ('status', 'disable', 'answer', 'audio'):
            self.assertEqual(self.action(action, 'bogus' if action in ('answer', 'audio') else None), {'state': 'off'})
        for body in ({}, {'action': 'dial'}, {'action': 'enable', 'address': ADDRESS},
                     {'action': 'hangup', 'path': CALL}, {'action': 'answer', 'session': 'test'}):
            with self.assertRaises(ValueError):
                self.panel.action(body)
        self.run_tool.assert_not_called()

    def test_single_call_actions_never_return_caller_data(self):
        incoming = self.enable()
        self.assertEqual(set(incoming), {'state', 'session', 'token'})
        self.assertEqual(incoming['state'], 'incoming')
        self.assertEqual(self.action(), incoming)
        for value in (ADDRESS, CALL, 'Private Name', '5550000', 'private line'):
            self.assertNotIn(value, json.dumps(incoming))
        self.assertFalse(self.writes)
        self.assertEqual(self.action('answer', incoming['token'])['state'], 'requested')
        self.details['State'] = prop('active')
        active = self.action()
        self.assertEqual((active['state'], active['audio']), ('active', 'available'))
        self.assertNotEqual(active['token'], incoming['token'])
        self.action('audio', active['token'])
        self.transport['State'] = prop('pending')
        self.assertEqual(self.action()['audio'], 'connecting')
        self.transport['State'] = prop('active')
        self.assertEqual(self.action()['audio'], 'linked')
        self.action('hangup', self.action()['token'])
        self.calls.clear()
        self.assertEqual(self.action(), {'state': 'ready', 'session': self.session})
        self.assertEqual(self.writes, [
            ('--user', self.owner, CALL, calls.CALL, 'Answer', []),
            ('--user', self.owner, GATEWAY, calls.TRANSPORT, 'Activate', []),
            ('--user', self.owner, CALL, calls.CALL, 'Hangup', [])])

    def test_concurrent_decline_is_single_use(self):
        token = self.enable()['token']
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(lambda _: self.action('decline', token)['state'], range(2)))
        self.assertCountEqual(outcomes, ['requested', 'off'])
        self.assertEqual(self.writes, [('--user', self.owner, CALL, calls.CALL, 'Hangup', [])])

    def test_disconnect_or_permission_loss_requires_a_fresh_opt_in(self):
        for failure in (patch.dict(self.device, {'Connected': prop(False, 'b')}),
                        patch.object(calls, '_run', side_effect=PermissionError('private line'))):
            old = self.enable()
            with failure:
                result = self.action()
                self.assertEqual(result['state'], 'off')
                self.assertNotIn('private line', str(result))
            self.assertEqual(self.action('answer', old['token']), {'state': 'off'})
            fresh = self.enable()
            self.assertEqual(fresh['state'], 'incoming')
            self.assertNotEqual(old['session'], fresh['session'])
            self.assertNotEqual(old['token'], fresh['token'])
            self.assertEqual(self.action('disable'), {'state': 'off'})
        self.assertFalse(self.writes)

    def test_do_not_guess_between_gateways_or_calls(self):
        self.calls[GATEWAY + '/call2'] = {calls.CALL: self.details}
        self.assertEqual(self.enable(), {'state': 'other', 'session': self.session})
        self.calls.pop(GATEWAY + '/call2')
        self.details['Multiparty'] = prop(True, 'b')
        self.assertEqual(self.action()['state'], 'other')
        self.details['Multiparty'] = prop(False, 'b')
        for state in ('held', 'waiting', 'dialing', 'alerting', 'unexpected'):
            self.details['State'] = prop(state)
            self.assertEqual(self.action(), {'state': 'other', 'session': self.session})
        self.gateways[calls.ROOT + '/ag2'] = self.gateways[GATEWAY]
        self.assertEqual(self.action()['state'], 'off')
        self.assertFalse(self.writes)

    def test_state_and_identity_rechecked_before_control(self):
        for props, key, replacement in (
                (self.details, 'State', prop('active')), (self.details, 'LineIdentification', prop('different')),
                (self.details, 'Multiparty', prop(True, 'b')), (self.adapter, 'Powered', prop(False, 'b')),
                (self.adapter, 'UUIDs', prop([calls.AG], 'as')), (self.device, 'UUIDs', prop([calls.HF], 'as')),
                (self.device, 'Connected', prop(False, 'b')), (self.device, 'Paired', prop(False, 'b')),
                (self.device, 'Blocked', prop(True, 'b')), (self.device, 'Address', prop('42:00:00:00:00:02'))):
            with self.subTest(key=key):
                token = self.enable()['token']
                with patch.dict(props, {key: replacement}):
                    self.assertEqual(self.action('decline', token)['state'], 'off')
        token = self.enable()['token']
        self.owner = ':1.43'
        self.assertEqual(self.action('answer', token)['state'], 'off')
        token = self.enable()['token']
        self.calls.clear()
        self.assertEqual(self.action('answer', token)['state'], 'off')
        self.gateways.clear()
        self.assertEqual(self.enable(), {'state': 'off', 'message': calls.CONNECT})
        self.assertFalse(self.writes)

    def test_disable_and_expiry_never_hang_up_or_activate_audio(self):
        self.details['State'] = prop('active')
        for expire in (False, True):
            token = self.enable()['token']
            self.run_tool.reset_mock()
            if expire:
                self.panel.expires = 0
            else:
                self.assertEqual(self.action('disable'), {'state': 'off'})
            self.assertEqual(self.action('hangup', token), {'state': 'off'})
            self.run_tool.assert_not_called()
        self.assertFalse(self.writes)

    def test_audio_requires_both_links_on_the_matching_phone_and_frame(self):
        self.details['State'] = prop('active')
        self.transport['State'] = prop('active')
        self.assertEqual(self.enable()['audio'], 'linked')
        for obj, change in ((self.graph[-1]['info'], {'state': 'paused'}),
                            (self.graph[-2]['info'], {'input-node-id': 17}),
                            (self.graph[3]['info']['props'], {'api.bluez5.address': 'other'}),
                            (self.graph[4]['info']['props'], {'api.bluez5.profile': 'a2dp-source'})):
            with patch.dict(obj, change):
                self.assertEqual(self.action()['audio'], 'unverified')
        self.transport['State'] = prop('idle')
        token = self.action()['token']
        self.transport['RejectSCO'] = prop(True, 'b')
        self.assertEqual(self.action()['audio'], 'unavailable')
        self.assertEqual(self.action('audio', token)['state'], 'off')
        self.transport['RejectSCO'] = prop(False, 'b')
        self.graph[0]['metadata'][1]['value']['name'] = 'another-mic'
        control = self.enable()
        self.assertEqual(control['audio'], 'unverified')
        self.assertEqual(self.action('audio', control['token'])['state'], 'off')
        self.assertFalse(self.writes)

    def test_failure_is_private_and_does_not_retry_a_write(self):
        token = self.enable()['token']
        self.failure = subprocess.TimeoutExpired(['busctl', 'private line'], 2)
        self.assertEqual(self.action('answer', token), {'state': 'off', 'message': calls.UNAVAILABLE})
        self.assertEqual(self.action('answer', token), {'state': 'off'})
        self.assertEqual(len(self.writes), 1)
        for error in (OSError('Private Name'), subprocess.CalledProcessError(1, 'private line')):
            self.run_tool.side_effect = error
            self.assertEqual(self.enable(), {'state': 'off', 'message': calls.UNAVAILABLE})
        self.run_tool.side_effect = None
        self.run_tool.return_value = b'not JSON 5550000'
        self.assertEqual(self.enable(), {'state': 'off', 'message': calls.UNAVAILABLE})
