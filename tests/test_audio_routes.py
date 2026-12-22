"""Read-only audio route snapshots with no access to a live audio service."""
import sandbox  # noqa: F401
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'ui'))
import frame_audio_routes as routes
import test_server


def endpoint(index, name):
    return dict(name=name, description=name.title(), index=index, state='RUNNING', mute=False,
                active_port='speaker', volume={'left': {'value': 0}, 'right': {'value': 32768}})


class Routes(unittest.TestCase):
    def setUp(self):
        # The probe runs on Linux, including when the desktop client is Windows.
        uid = mock.patch.object(os, 'getuid', return_value=1000, create=True)
        uid.start()
        self.addCleanup(uid.stop)

    def test_one_listing_separates_routes_defaults_and_monitors_without_media_metadata(self):
        data = dict(sinks=[endpoint(1, 'speaker'), endpoint(2, 'wireless')],
                    sources=[endpoint(1, 'mic'), endpoint(3, 'speaker.monitor')],
                    sink_inputs=[dict(sink=2, properties={'application.name': 'Game', 'media.name': 'private'})],
                    source_outputs=[dict(source=1, properties={'application.name': 'Chat', 'user': 'private'})])
        info = dict(default_sink_name='speaker', default_source_name='mic', cookie='private')
        with mock.patch.object(routes.subprocess, 'run', side_effect=[
                mock.Mock(stdout=json.dumps(result)) for result in (data, info)]) as run:
            sample = routes.snapshot()
        self.assertEqual([c.args[0] for c in run.call_args_list],
                         [['pactl', '--format=json', 'list'], ['pactl', '--format=json', 'info']])
        self.assertNotIn('private', json.dumps(sample))
        self.assertEqual(sample['output']['default'], 'speaker')
        speaker, wireless = sample['output']['devices']
        mic, monitor = sample['input']['devices']
        self.assertEqual(speaker['apps'], [])
        self.assertEqual(wireless['apps'], ['Game'])
        self.assertEqual(mic['apps'], ['Chat'])
        self.assertEqual(mic['level'], 50)
        self.assertFalse(mic['monitor'])
        self.assertTrue(monitor['monitor'])

    def test_monitor_relation_and_device_class_take_priority_over_name(self):
        data = dict(sources=[
            dict(name='voice.monitor', monitor_source='', properties={'device.class': 'abstract'}),
            dict(name='loopback', monitor_source='speaker'),
            dict(name='capture.monitor', properties={'device.class': 'sound'}),
            dict(name='tap', properties={'device.class': 'monitor'}),
            dict(name='speaker.monitor'),
        ])
        devices = routes.direction(data, {}, 'source', 'source_outputs')['devices']
        self.assertEqual([d['monitor'] for d in devices], [False, True, False, True, True])

    def test_pactl_null_placeholders_use_endpoint_and_app_fallbacks(self):
        data = dict(sinks=[dict(endpoint(1, 'usb'), description='(null)')],
                    sink_inputs=[dict(sink=1, properties={'application.name': '(null)'})])
        device = routes.direction(data, {}, 'sink', 'sink_inputs')['devices'][0]
        self.assertEqual(device['label'], 'usb')
        self.assertEqual(device['apps'], ['Unknown app'])

    def test_unknown_empty_and_zero_are_distinct(self):
        device = dict(endpoint(4, 'input'), volume={'left': {'value': 0}}, mute='false')
        data = dict(sources=[device], sinks=[], source_outputs=[{'source': 'bad'}])
        info = dict(default_source_name='gone')
        with mock.patch.object(routes, 'read', side_effect=[data, info]):
            result = routes.snapshot()
        self.assertEqual(result['output']['devices'], [])
        self.assertIsNone(result['input']['default'])
        mic = result['input']['devices'][0]
        self.assertIsNone(mic['muted'])
        self.assertIsNone(mic['apps'])
        self.assertEqual(mic['level'], 0)
        for bad in (None, {}, {'ch': None}, {'ch': {'value': True}}, {'ch': {'value': -1}}):
            self.assertIsNone(routes.level(bad))
        for rows in (None, 'missing', [{}], [device, device]):
            with mock.patch.object(routes, 'read', side_effect=[dict(sources=rows, sinks=[]), {}]):
                self.assertIsNone(routes.snapshot()['input'])

    def test_unavailable_service_and_partial_recovery(self):
        for failure in (FileNotFoundError(), subprocess.TimeoutExpired('pactl', 4),
                        subprocess.CalledProcessError(1, 'pactl'), mock.Mock(stdout=b'bad json')):
            with mock.patch.object(routes.subprocess, 'run', side_effect=[failure]):
                self.assertEqual(routes.snapshot(), {'input': None, 'output': None})
        with mock.patch.object(routes.subprocess, 'run', side_effect=[
                mock.Mock(stdout=json.dumps({'sinks': [endpoint(1, 'game')]})), FileNotFoundError()]):
            sample = routes.snapshot()
        self.assertIsNone(sample['input'])
        self.assertIsNone(sample['output']['default'])
        self.assertEqual(sample['output']['devices'][0]['id'], 'game')


@unittest.skipIf(os.name == 'nt', 'Frame-local transport uses Bash')
class RouteHTTP(unittest.TestCase):
    def test_guarded_get_pipes_probe_through_local_transport(self):
        with tempfile.TemporaryDirectory() as tmp:
            pactl = Path(tmp, 'pactl')
            pactl.write_text('''#!/bin/sh
case "$*" in
  "--format=json list") echo '{"sinks":[{"name":"game"}],"sources":[]}' ;;
  "--format=json info") echo '{"default_sink_name":"game"}' ;;
  *) exit 1 ;;
esac
''')
            pactl.chmod(0o755)
            with mock.patch.dict(os.environ, PATH=tmp + os.pathsep + os.environ['PATH']):
                test_server.LocalMode.setUpClass()
            self.addCleanup(test_server.LocalMode.tearDownClass)
            request = test_server.LocalMode().request
            self.assertEqual(request('GET', '/api/audio-routes', key='wrong')[0], 403)
            status, sample = request('GET', '/api/audio-routes')
            self.assertEqual(status, 200, sample)
            self.assertEqual(sample['output']['default'], 'game')
            self.assertEqual(sample['input']['devices'], [])
