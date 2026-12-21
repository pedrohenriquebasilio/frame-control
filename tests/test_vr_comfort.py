"""Read-only SteamVR shortcuts and the bounded, background Room View check."""
import sandbox  # noqa: F401
import ctypes
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'ui'))
import frame_vr as vr
import server


def source(path, gesture, action):
    return {'mode': 'button', 'path': path, 'inputs': {gesture: {'output': action}}}


class Comfort(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        patch = mock.patch.multiple(vr, STEAMVR=self.root, ROOT=self.root / 'no-writes')
        patch.start()
        self.addCleanup(patch.stop)
        self.config = self.root / 'resources/config'
        self.config.mkdir(parents=True)
        self.manifest = self.config / 'vrcompositor_actions.json'
        self.manifest.write_text(json.dumps({
            'actions': [{'name': name, 'type': 'boolean', 'scope': 'global'} for name in
                        ('/actions/system/in/ToggleRoomView', '/actions/quickrecenter/in/Recenter',
                         '/actions/system/in/OpenDashboard')],
            'default_bindings': [{'controller_type': 'gamepad', 'binding_url': 'vrcompositor_bindings_gamepad.json'}]
        }))

    def install(self, device, bindings):
        name = f'vrcompositor_bindings_{device}.json'
        directory = self.config
        if device != 'gamepad':
            directory = self.root / 'drivers' / device / 'resources/input'
            directory.mkdir(parents=True, exist_ok=True)
            profile = 'input_profile.json' if device == 'frame_hmd' else 'frame_controller_profile.json'
            (directory / profile).write_text(json.dumps({
                'controller_type': device,
                'input_source': {'/input/system': {'type': 'button', 'click': True}},
                'default_bindings': [{'app_key': vr.COMPOSITOR, 'binding_url': name}]
            }))
        path = directory / name
        path.write_text(json.dumps({'controller_type': device, 'app_key': vr.COMPOSITOR, 'bindings': bindings}))
        return path

    def check(self):
        result = vr.dispatch({'action': 'comfort-check'})
        self.assertFalse(vr.ROOT.exists())
        return {k for k, v in result.items() if v}

    def test_default_shortcuts_must_match_profile_action_and_physical_button(self):
        self.assertEqual(self.check(), set())
        head = source('/user/head/input/system', 'double', vr.ROOM_VIEW)
        head['mode'] = 'complex_button'
        head['inputs']['single'] = {'output': '/actions/system/in/opendashboard'}
        path = self.install('frame_hmd', {'/actions/system': {'sources': [head]}})
        pad = source('/user/gamepad/input/back', 'double', vr.ROOM_VIEW)
        self.install('gamepad', {'/actions/system': {'sources': [pad]}})
        self.assertEqual(self.check(), {'headsetDouble', 'headsetDashboard', 'gamepadDouble'})
        profile = path.parent / 'input_profile.json'
        doc = json.loads(profile.read_text())
        doc['input_source']['/input/system']['click'] = False
        profile.write_text(json.dumps(doc))
        self.assertEqual(self.check(), {'gamepadDouble'})
        head['path'] = '/user/head/input/volume_up'
        self.install('frame_hmd', {'/actions/system': {'sources': [head]}})
        self.assertEqual(self.check(), {'gamepadDouble'})
        for invalid in ('{', '[]', '{"actions":[null,1]}', '{"actions":false}'):
            self.manifest.write_text(invalid)
            self.assertEqual(self.check(), set())

    def test_controller_hold_is_independent_of_room_view_and_requires_both_hands(self):
        hands = ['/user/hand/left/input/system', '/user/hand/right/input/system']
        recenter = [source(p, 'long', vr.RECENTER) for p in hands]
        bindings = {'/actions/quickrecenter': {'sources': recenter},
                    '/actions/system': {'sources': [source(p, 'double', vr.ROOM_VIEW) for p in hands]}}
        self.install('frame_controller', bindings)
        self.assertEqual(self.check(), {'controllerHold', 'controllerDouble'})
        recenter.pop()
        self.install('frame_controller', bindings)
        self.assertEqual(self.check(), {'controllerDouble'})

    def test_server_runs_read_only_payload_and_refuses_writes_before_ssh(self):
        def local_ssh(cmd, *, stdin, timeout):
            self.assertEqual(cmd, 'python3 -')
            return subprocess.check_output([sys.executable, '-I', '-'], input=stdin, text=True, timeout=timeout)

        with mock.patch.object(server, 'ssh', side_effect=local_ssh) as ssh:
            for action in ('recenter', 'adjust', 'restore', 'toggle-room-view', 'set-binding'):
                with self.assertRaises(server.Failure):
                    server.vr({'action': action})
            ssh.assert_not_called()
            self.assertIn('headsetDouble', server.vr({'action': 'comfort-check'}))
        self.assertFalse((Path.home() / '.local/share/frame-control/vr').exists())

    def listen(self, events):
        queue = iter(events)

        def poll(ptr, size):
            self.assertEqual(size, 60)
            event = next(queue, None)
            if event is None:
                return False
            ptr._obj.kind, ptr._obj.age = event if isinstance(event, tuple) else (event, 0)
            return True

        with mock.patch.object(vr, 'OpenVR') as runtime, mock.patch.object(vr.time, 'sleep'), \
             mock.patch.object(vr.time, 'monotonic', side_effect=range(16)):
            function = runtime.return_value.__enter__.return_value.function
            function.return_value = poll
            result = vr.dispatch({'action': 'room-view-test'})
            function.assert_called_once_with('IVRSystem_026', 30, ctypes.c_bool, ctypes.POINTER(vr._Event), ctypes.c_uint32)
            runtime.return_value.__exit__.assert_called_once()
        self.assertFalse(vr.ROOT.exists())
        return result

    def test_only_one_ordered_cycle_without_dashboard_is_a_match(self):
        self.assertEqual(self.listen([526, 527]), {'result': 'cycle'})
        self.assertEqual(self.listen([(526, 100), 804, 200])['result'], 'unknown')
        for events in ([526], [527, 526], [526, 526], [526, 527, 526], [502], [526, 527, 502]):
            with self.subTest(events=events):
                self.assertEqual(self.listen(events)['result'], 'unexpected')

    def test_runtime_failure_and_retry_do_not_reuse_results(self):
        with mock.patch.object(vr, 'OpenVR', side_effect=OSError('offline')):
            self.assertEqual(vr.room_view_test(), {'result': 'unavailable'})
        self.assertEqual(self.listen([526, 700])['result'], 'unavailable')
        self.assertEqual(self.listen([])['result'], 'unknown')
        self.assertEqual(self.listen([526, 527])['result'], 'cycle')
