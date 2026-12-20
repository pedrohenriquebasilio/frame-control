"""Opt-in control of one paired HFP phone through PipeWire's native Bluetooth backend."""
import json
import re
import secrets
import subprocess
import threading
import time


SERVICE = 'org.pipewire.Telephony'
ROOT = '/org/pipewire/Telephony'
GATEWAY = SERVICE + '.AudioGateway1'
TRANSPORT = SERVICE + '.AudioGatewayTransport1'
CALL = SERVICE + '.Call1'
MANAGER = 'org.freedesktop.DBus.ObjectManager'
HF = '0000111e-0000-1000-8000-00805f9b34fb'
AG = '0000111f-0000-1000-8000-00805f9b34fb'
CONNECT = 'Pair one phone in Bluetooth settings, connect it and enable Phone calls on the phone.'
UNAVAILABLE = 'Bluetooth call control is unavailable. Use your phone.'
CHANGED = 'The phone or call changed. Check your phone and enable controls again.'


class Unavailable(Exception):
    """Only fixed messages may cross the HTTP boundary."""


def _run(args):
    # Never forward raw service replies, stderr or exception details to the UI or diagnostics.
    return subprocess.run(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          check=True, timeout=3).stdout


def _bus(bus, service, path, interface, method, *args):
    output = _run(['busctl', bus, '--auto-start=no', '--allow-interactive-authorization=no',
                   '--timeout=2', '--json=short', 'call', service, path, interface, method, *args])
    if method in ('GetManagedObjects', 'GetNameOwner'):
        data = json.loads(output)['data'][0]
        if method == 'GetManagedObjects' and not isinstance(data, dict):
            raise Unavailable(UNAVAILABLE)
        return data


def _prop(props, key, kind='s'):
    value = props.get(key, {})
    return value.get('data') if value.get('type') == kind else None


def _phone():
    devices = _bus('--system', 'org.bluez', '/', MANAGER, 'GetManagedObjects')
    adapters = {path for path, obj in devices.items()
                if (adapter := obj.get('org.bluez.Adapter1')) and _prop(adapter, 'Powered', 'b') is True
                and HF in (_prop(adapter, 'UUIDs', 'as') or [])}
    if not adapters:
        raise Unavailable('Turn on Bluetooth. The Frame needs the Hands-Free role for calls.')
    owner = _bus('--user', 'org.freedesktop.DBus', '/org/freedesktop/DBus',
                 'org.freedesktop.DBus', 'GetNameOwner', 's', SERVICE)
    if not re.fullmatch(r':[0-9]+\.[0-9]+', owner):
        raise Unavailable(UNAVAILABLE)
    gateways = _bus('--user', owner, ROOT, MANAGER, 'GetManagedObjects')
    if len(gateways) != 1:
        raise Unavailable('Connect only one phone for calls.' if gateways else CONNECT)
    path, interfaces = next(iter(gateways.items()))
    address = _prop(interfaces[GATEWAY], 'Address')
    if not re.fullmatch(ROOT + r'/ag[0-9]+', path) or not re.fullmatch(r'(?:[\dA-F]{2}:){5}[\dA-F]{2}', address, re.I):
        raise Unavailable(UNAVAILABLE)
    for obj in devices.values():
        device = obj.get('org.bluez.Device1', {})
        if (_prop(device, 'Address') == address and _prop(device, 'Adapter', 'o') in adapters
                and _prop(device, 'Connected', 'b') is True and _prop(device, 'Paired', 'b') is True
                and _prop(device, 'Blocked', 'b') is False and AG in (_prop(device, 'UUIDs', 'as') or [])):
            return (owner, path, address), interfaces.get(TRANSPORT, {})
    raise Unavailable(CONNECT)


def _call(owner, gateway):
    calls = _bus('--user', owner, gateway, MANAGER, 'GetManagedObjects')
    if not calls:
        return 'ready', None
    if len(calls) == 1:
        path, interfaces = next(iter(calls.items()))
        props = interfaces[CALL]
        state = _prop(props, 'State')
        if (re.fullmatch(gateway + r'/call[0-9]+', path) and state in ('incoming', 'active')
                and _prop(props, 'Multiparty', 'b') is False):
            # PipeWire reuses paths. Detect a changed line without retaining or returning caller details.
            return state, (path, state, hash((_prop(props, 'LineIdentification'), _prop(props, 'IncomingLine'))))
    return 'other', None


def _audio(address, transport):
    state = _prop(transport, 'State')
    if state == 'pending':
        return 'connecting'
    if state not in ('idle', 'active') or _prop(transport, 'RejectSCO', 'b') is not False:
        return 'unavailable'
    try:
        graph = json.loads(_run(['pw-dump']))
        nodes = {o['id']: o['info']['props'] for o in graph if o['type'] == 'PipeWire:Interface:Node'}
        defaults = {item['key']: item['value']['name'] for o in graph
                    if o['type'] == 'PipeWire:Interface:Metadata' and o['props'].get('metadata.name') == 'default'
                    for item in o['metadata'] if item['key'] in ('default.audio.source', 'default.audio.sink')}

        def endpoint(kind, label):
            name = defaults['default.audio.' + kind.lower()]
            return next(i for i, p in nodes.items() if p.get('node.name') == name
                        and p.get('media.class') == 'Audio/' + kind and '.platform' in name
                        and label in name.lower() and not p.get('api.bluez5.address'))

        mic, speaker = endpoint('Source', 'mic'), endpoint('Sink', 'speaker')
        if state == 'idle':
            return 'available'
        # WirePlumber links the two SCO streams. A2DP playback and an active transport alone are insufficient.
        streams = {p['media.class']: i for i, p in nodes.items()
                   if p.get('api.bluez5.address') == address and p.get('api.bluez5.profile') == 'headset-audio-gateway'}
        links = {(o['info']['output-node-id'], o['info']['input-node-id']) for o in graph
                 if o['type'] == 'PipeWire:Interface:Link' and o['info']['state'] == 'active'}
        if (mic, streams['Stream/Input/Audio']) in links and (streams['Stream/Output/Audio'], speaker) in links:
            return 'linked'
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError, AttributeError, StopIteration):
        pass
    return 'unverified'


class PhoneCalls:
    """No background service, saved opt-in, profile switches or audio links of our own."""
    def __init__(self):
        self.lock = threading.Lock()
        self._clear()

    def _clear(self):
        self.session = self.phone = self.call = self.token = None
        self.expires = 0

    def _control(self, action, token, state, call, transport):
        expected = 'incoming' if action in ('answer', 'decline') else 'active'
        if state != expected or call != self.call or not self.token or self.token != token:
            raise Unavailable(CHANGED)
        self.token = self.call = None
        owner, gateway, address = self.phone
        if action == 'audio':
            if _audio(address, transport) != 'available':
                raise Unavailable('Check the audio route on your phone.')
            _bus('--user', owner, gateway, TRANSPORT, 'Activate')
        else:
            _bus('--user', owner, call[0], CALL, 'Answer' if action == 'answer' else 'Hangup')
        # The reply acknowledges a request. Only the next phone update confirms the state.
        return {'state': 'requested', 'session': self.session}

    def action(self, body):
        action = body.get('action')
        control = action in ('answer', 'decline', 'hangup', 'audio')
        fields = {'action'} if action == 'enable' else {'action', 'session'}
        if control:
            fields.add('token')
        if (not control and action not in ('enable', 'status', 'disable')) or set(body) != fields:
            raise ValueError('Invalid phone control')
        with self.lock:
            if action != 'enable' and (not self.session or body.get('session') != self.session):
                return {'state': 'off'}
            try:
                if action == 'disable' or (action != 'enable' and time.monotonic() >= self.expires):
                    self._clear()
                    return {'state': 'off'}
                phone, transport = _phone()
                owner, gateway, address = phone
                if action == 'enable':
                    self._clear()
                    self.session = secrets.token_urlsafe(18)
                    self.phone = phone
                elif self.phone != phone:
                    raise Unavailable(CHANGED)
                state, call = _call(owner, gateway)
                if control:
                    return self._control(action, body['token'], state, call, transport)
                self.expires = time.monotonic() + 15
                if call != self.call:
                    self.call = call
                    self.token = secrets.token_urlsafe(18) if call else None
                result = {'state': state, 'session': self.session}
                if call:
                    result['token'] = self.token
                if state == 'active':
                    result['audio'] = _audio(address, transport)
                return result
            except Unavailable as error:
                self._clear()
                return {'state': 'off', 'message': str(error)}
            except Exception:
                self._clear()
                return {'state': 'off', 'message': UNAVAILABLE}


controller = PhoneCalls()
