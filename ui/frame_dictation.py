"""One reviewed insertion into a named, focused headset text field. No global keys."""
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import signal
import subprocess
import threading
import time

# Desktop side. Only opaque, single-use target references live between requests.
_lock = threading.Lock()
_review = None


def reset():
    global _review
    with _lock:
        _review = None


def action(body, device, ssh):
    global _review
    if body == {'action': 'check'}:
        reset()
        request = {}
    elif body.get('action') == 'insert':
        text = body.get('text')
        if (not isinstance(text, str) or not text.strip() or len(text) > 1000
                or re.search(r'[\x00-\x1f\x7f-\x9f\u2028\u2029\ud800-\udfff]', text)):
            return {'status': 'invalid'}
        with _lock:
            if not _review or _review[:2] != (device, body.get('token')) or time.monotonic() >= _review[2]:
                return {'status': 'changed'}
            request = {'expected': _review[3], 'text': text}
            _review = None
    else:
        return {'status': 'invalid'}

    # Neither the transcript nor app data belongs in argv, diagnostics or error text.
    # Read the JSON separately from the fixed source, even for quotes and newlines.
    try:
        source = Path(__file__).read_text(encoding='utf-8')
        raw = ssh("python3 -I -c 'import sys,json; data=json.loads(sys.stdin.readline()); exec(sys.stdin.read()); main(data)'",
                  stdin=json.dumps(request) + '\n' + source, timeout=12)
        result = json.loads(raw)
        if request:
            return {'status': result if result in ('inserted', 'changed') else 'unknown'}
        if not isinstance(result, dict) or not result.get('identity') or not result.get('target'):
            return {'status': 'unavailable'}
        token = secrets.token_urlsafe(24)
        with _lock:
            _review = (device, token, time.monotonic() + 60, result['identity'])
        return {'status': 'ready', 'target': result['target'], 'token': token}
    except Exception:
        return {'status': 'unknown' if request else 'unavailable'}


# Headset side. AT-SPI's D-Bus object references identify a particular widget.
# An index in the tree or a window title alone can be reused after focus changes.
ACCESSIBLE = 'org.a11y.atspi.Accessible'
TEXT = 'org.a11y.atspi.Text'
EDITABLE = 'org.a11y.atspi.EditableText'
ROOT = '/org/a11y/atspi/accessible/root'
ACTIVE, EDITABLE_STATE, ENABLED, FOCUSED, SENSITIVE, SHOWING, VISIBLE = 1, 7, 8, 12, 24, 25, 30


def foreground():
    lines = subprocess.check_output(
        ['xprop', '-root', 'GAMESCOPE_FOCUSABLE_WINDOWS', 'GAMESCOPE_FOCUSED_APP'],
        env={**os.environ, 'DISPLAY': ':0'}, text=True, timeout=2).splitlines()
    windows = re.fullmatch(r'GAMESCOPE_FOCUSABLE_WINDOWS\(CARDINAL\) = ([0-9, ]+)', lines[0])
    focus = re.fullmatch(r'GAMESCOPE_FOCUSED_APP\(CARDINAL\) = ([0-9]+)', lines[1])
    if not windows or not focus:
        raise ValueError
    values = [int(v) for v in windows[1].split(',')]
    if len(values) % 3 or not int(focus[1]):
        raise ValueError
    window, = [values[i:i + 3] for i in range(0, len(values), 3) if values[i + 1] == int(focus[1])]
    if not all(window):
        raise ValueError
    return window


def call(obj, interface, method, *args):
    return getattr(obj, method)(*args, dbus_interface=interface, timeout=0.6)


def prop(obj, interface, key):
    return call(obj, 'org.freedesktop.DBus.Properties', 'Get', interface, key)


def states(obj, *required):
    bits = call(obj, ACCESSIBLE, 'GetState')
    return all(bits[n // 32] & (1 << (n % 32)) for n in required)


def label(obj):
    name = str(prop(obj, ACCESSIBLE, 'Name')).strip()
    if not name or len(name) > 100 or not name.isprintable():
        raise ValueError
    return name


def locate(bus):
    window = foreground()
    daemon = bus.get_object('org.freedesktop.DBus', '/org/freedesktop/DBus', introspect=False)
    registry = bus.get_object('org.a11y.atspi.Registry', ROOT, introspect=False)
    apps = call(registry, ACCESSIBLE, 'GetChildren')
    matches = [(name, path) for name, path in apps if name.startswith(':') and
               call(daemon, 'org.freedesktop.DBus', 'GetConnectionUnixProcessID', name) == window[2]]
    (owner, root), = matches
    app = bus.get_object(owner, root, introspect=False)
    seen = set()

    def children(node):
        for name, path in call(node, ACCESSIBLE, 'GetChildren'):
            if name != owner or path in seen or len(seen) >= 256:
                raise ValueError
            seen.add(path)
            yield bus.get_object(owner, path, introspect=False)

    frame, = [f for f in children(app) if states(f, ACTIVE)]
    pending = [frame]
    focused = []
    while pending:
        obj = pending.pop()
        if states(obj, FOCUSED):
            focused.append(obj)
        pending.extend(children(obj))
    field, = focused
    app_name = label(app)
    if foreground() != window or not states(frame, ACTIVE, SHOWING, VISIBLE):
        raise ValueError
    role = call(field, ACCESSIBLE, 'GetRoleName')
    interfaces = call(field, ACCESSIBLE, 'GetInterfaces')
    if role not in ('text', 'entry') or TEXT not in interfaces or EDITABLE not in interfaces:
        raise ValueError
    attrs = call(field, ACCESSIBLE, 'GetAttributes')
    name = label(field)
    if re.search(r'password|passcode|passphrase|secret|protected|private|token|one.?time|verification|'
                 r'api.?key|credit.?card|security.?code|text-security|\b(pin|otp|cvc|cvv)\b',
                 name + ' ' + json.dumps(attrs), re.I):
        raise ValueError
    caret = prop(field, TEXT, 'CaretOffset')
    length = prop(field, TEXT, 'CharacterCount')
    if not 0 <= caret <= length or call(field, TEXT, 'GetNSelections') != 0:
        raise ValueError
    identity = [call(daemon, 'org.freedesktop.DBus', 'GetId'), window, owner, frame.object_path,
                field.object_path, role, app_name, name, attrs, caret, length]
    digest = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
    # The same widget can switch to password mode without changing its object path.
    if (not states(field, FOCUSED, EDITABLE_STATE, ENABLED, SENSITIVE, SHOWING, VISIBLE)
            or call(field, ACCESSIBLE, 'GetRoleName') != role):
        raise ValueError
    return {'identity': digest, 'target': f'{app_name} · {name}'}, field, caret, length


def run(bus, data):
    try:
        target, field, caret, length = locate(bus)
    except Exception:
        return 'changed'
    if not data:
        return target
    if target['identity'] != data['expected']:
        return 'changed'
    text = data['text']
    if (call(field, EDITABLE, 'InsertText', int(caret), text, len(text.encode('utf-8')))
            and prop(field, TEXT, 'CharacterCount') == length + len(text)):
        return 'inserted'
    return 'unknown'


def main(data):
    signal.alarm(9)
    try:
        import dbus  # Frame's system Python, never installed by this feature
        os.environ.setdefault('DBUS_SESSION_BUS_ADDRESS', f'unix:path=/run/user/{os.getuid()}/bus')
        service = dbus.SessionBus().get_object('org.a11y.Bus', '/org/a11y/bus', introspect=False)
        address = call(service, 'org.a11y.Bus', 'GetAddress')
        result = run(dbus.bus.BusConnection(address), data)
    except Exception:
        result = 'unknown'
    print(json.dumps(result))
