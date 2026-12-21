"""Phone notifications in the headset: frame_phone.py against a fake KDE Connect D-Bus, and /api/phone.

The fake follows what KDE Connect 24.02.2 exposed on a real Frame (19 Dec 2026), and
MONITOR_FIXTURE is real dbus-monitor output from it with a simulated phone.

Run: python3 -m unittest discover -s tests -p test_phone.py
"""
import sandbox  # noqa: F401  (first: keeps tests off real data and services)
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "ui"))

import frame_phone as phone  # noqa: E402

PHONE = "fakephone_aa4a1c2f765b00fb36426d50"
ASKING = "pixel_0123456789abcdef"
BRIDGE = "framecontrol_0123456789abcdef01234567"
BRIDGE_ASKING = "framecontrol_ffffffffffffffffffffffff"
SUPPORTED = sorted(phone.ALLOWED_PLUGINS | {
    "kdeconnect_mousepad", "kdeconnect_clipboard", "kdeconnect_share", "kdeconnect_contacts",
    "kdeconnect_runcommand", "kdeconnect_sftp", "kdeconnect_remotekeyboard"})

MONITOR_FIXTURE = """\
signal time=1797716093.519796 sender=:1.185 -> destination=(null destination) serial=58 path=/modules/kdeconnect; interface=org.kde.kdeconnect.daemon; member=pairingRequestsChanged
signal time=1797716093.522780 sender=:1.185 -> destination=(null destination) serial=69 path=/modules/kdeconnect/devices/fakephone_aa4a1c2f765b00fb36426d50; interface=org.kde.kdeconnect.device; member=pairStateChanged
   int32 2
signal time=1797716101.699514 sender=:1.185 -> destination=(null destination) serial=210 path=/modules/kdeconnect/devices/fakephone_aa4a1c2f765b00fb36426d50/notifications; interface=org.kde.kdeconnect.device.notifications; member=notificationPosted
   string "1"
signal time=1797716103.744264 sender=:1.185 -> destination=(null destination) serial=215 path=/modules/kdeconnect/devices/fakephone_aa4a1c2f765b00fb36426d50/telepony; interface=org.kde.kdeconnect.device.telephony; member=callReceived
   string "callReceived"
   string "+15551234"
   string "Sam"
signal time=1797716092.423314 sender=org.freedesktop.DBus -> destination=:1.198 serial=4294967295 path=/org/freedesktop/DBus; interface=org.freedesktop.DBus; member=NameAcquired
   string ":1.198"
"""

PRIVATE = ("See you at 6", "Sam", "+15551234")  # never on disk


class FakeBus:
    """KDE Connect's D-Bus objects as qdbus6 shows them: a paired phone, a phone asking to pair,
    and Frame Control's own input identities (one paired, one asking).

    Like KDE Connect 24.02, it keeps which plugins are on in each device's settings file
    (pluginsConfigFile), rereads it whenever it reloads a device's plugins (reloadPlugins, every
    setPluginEnabled, pairing), and loads plugins only for paired devices. `reloads` and
    `loaded` count what it did. Set `config_file` to change what pluginsConfigFile answers.
    """

    def __init__(self):
        def device(name, state, key="0" * 64):
            return {"name": name, "type": "phone", "isReachable": True, "pairStateAsInt": state,
                    "verificationKey": key, "plugins": {p: True for p in SUPPORTED}}
        self.devices = {PHONE: device("Sam's phone", 3), ASKING: device("Pixel 8", 2, "822d5c02c3a5" + "1" * 52),
                        BRIDGE: device("Frame Control (Mac)", 3), BRIDGE_ASKING: device("Frame Control (PC)", 2)}
        self.requests = [ASKING, BRIDGE_ASKING]
        self.notifications = {(PHONE, "1"): {"appName": "Messages", "title": "Sam", "text": "See you at 6",
                                             "silent": False}}
        self.changes, self.up = [], True
        self.reloads, self.loaded = {d: 0 for d in self.devices}, {d: set() for d in self.devices}
        self.folder = Path(tempfile.mkdtemp(dir=os.environ["FRAME_CONTROL_DATA_DIR"]))  # the sandbox removes it
        self.config_file = None

    def settings_file(self, device):
        return self.folder / device / "config"

    def settings(self, device):
        """{group: {key: value}} as KConfig reads it: the whole header line names a group, so
        nested groups like [Other][Sub] stay apart (configparser on Python 3.9 reads them as [Other])."""
        groups, group = {}, ""
        path = self.settings_file(device)
        for line in path.read_text(encoding="utf-8").splitlines() if path.exists() else []:
            if line.startswith("["):
                group = line.strip()
            elif "=" in line:
                key, _, value = line.partition("=")
                groups.setdefault(group, {})[key.strip()] = value.strip()
        return groups

    def enabled(self, device, plugin):
        value = self.settings(device).get("[Plugins]", {}).get(f"{plugin}Enabled")
        return self.devices[device]["plugins"][plugin] if value is None else value == "true"

    def on(self, device):
        return {p for p in self.devices[device]["plugins"] if self.enabled(device, p)}

    def _set(self, device, plugin, value):
        """What KDE Connect's setPluginEnabled writes: the whole file again, every group kept."""
        groups, path = self.settings(device), self.settings_file(device)
        groups.setdefault("[Plugins]", {})[f"{plugin}Enabled"] = "true" if value else "false"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(f"{g}\n" + "".join(f"{k}={v}\n" for k, v in entries.items())
                                  for g, entries in groups.items()), encoding="utf-8")

    def _reload(self, device):
        self.reloads[device] += 1
        if self.devices[device]["pairStateAsInt"] == 3:
            self.loaded[device] |= self.on(device)

    def call(self, path, member, *args):
        if not self.up:
            return None
        name = member.rpartition(".")[2]
        if path == "/modules/kdeconnect":
            if name == "announcedName":
                return "Steam Frame"
            if name == "pairingRequests":
                return "\n".join(self.requests)
            if name == "devices":
                return "\n".join(d for d, v in self.devices.items() if not args[1] or v["pairStateAsInt"] == 3)
            return None
        m = re.fullmatch(r"/modules/kdeconnect/devices/([^/]+)(/.*)?", path)
        dev = self.devices.get(m[1]) if m else None
        if dev is None:
            return None
        if m[2] and m[2].startswith("/notifications/"):
            n = self.notifications.get((m[1], m[2].rsplit("/", 1)[1]))
            value = n.get(name) if n else None
            return None if value is None else ("true" if value else "false") if isinstance(value, bool) else value
        if m[2] == "/findmyphone" and name == "ring":
            self.changes.append((m[1], "ring"))
            return ""
        if m[2]:
            return None
        if name in ("name", "type", "verificationKey"):
            return dev[name]
        if name == "isReachable":
            return "true" if dev["isReachable"] else "false"
        if name == "pairStateAsInt":
            return str(dev["pairStateAsInt"])
        if name == "supportedPlugins":
            return "\n".join(dev["plugins"])
        if name == "isPluginEnabled":
            return "true" if self.enabled(m[1], args[0]) else "false"
        if name == "pluginsConfigFile":
            return str(self.settings_file(m[1])) if self.config_file is None else self.config_file
        if name == "reloadPlugins":
            self._reload(m[1])
            return ""
        if name in ("setPluginEnabled", "acceptPairing", "cancelPairing", "unpair"):
            self.changes.append((m[1], name, *args))
            if name == "setPluginEnabled":
                self._set(m[1], args[0], args[1])
            else:
                dev["pairStateAsInt"] = 3 if name == "acceptPairing" else 0
                if m[1] in self.requests:
                    self.requests.remove(m[1])
            if name in ("setPluginEnabled", "acceptPairing"):
                self._reload(m[1])
            return ""
        return None


class Domain(unittest.TestCase):
    def setUp(self):
        self.bus = FakeBus()

    def test_snapshot_lists_phones_never_frame_controls_own_identities(self):
        s = phone.snapshot(self.bus.call)
        self.assertEqual(s["name"], "Steam Frame")
        self.assertTrue(s["daemon"])
        self.assertEqual(s["pairingRequests"], [{"id": ASKING, "name": "Pixel 8", "type": "phone", "key": "822d5c02"}])
        self.assertEqual(s["phones"], [{"id": PHONE, "name": "Sam's phone", "reachable": True, "paired": True}])
        self.bus.up = False
        self.assertEqual(phone.snapshot(self.bus.call),
                         {"daemon": False, "name": None, "pairingRequests": [], "phones": []})

    def test_accept_pairs_and_restricts_plugins(self):
        phone.accept(self.bus.call, ASKING, "822d5c02")
        self.assertEqual(self.bus.devices[ASKING]["pairStateAsInt"], 3)
        self.assertEqual(self.bus.on(ASKING), phone.ALLOWED_PLUGINS)

    def test_a_new_phone_never_gets_other_plugins_and_reloads_once(self):
        # Each reload asks the phone for all its notifications again (22 reloads on a real Frame before).
        phone.accept(self.bus.call, ASKING, "822d5c02")
        self.assertEqual(self.bus.loaded[ASKING], phone.ALLOWED_PLUGINS)
        self.assertEqual(self.bus.reloads[ASKING], 1)  # pairing itself

    def test_restricting_a_paired_phone_reloads_its_plugins_once(self):
        path = self.bus.settings_file(PHONE)
        path.parent.mkdir(parents=True)
        path.write_text("[General]\nname=kept\n\n[Plugins]\nkdeconnect_pingEnabled=true\n\n[Other][Sub]\nx=1\n")
        self.assertEqual(set(phone.restrict_plugins(self.bus.call, PHONE)), set(SUPPORTED) - phone.ALLOWED_PLUGINS)
        self.assertEqual(self.bus.reloads[PHONE], 1)
        self.assertEqual(self.bus.on(PHONE), phone.ALLOWED_PLUGINS)
        kept = self.bus.settings(PHONE)
        self.assertEqual((kept["[General]"]["name"], kept["[Other][Sub]"]["x"]), ("kept", "1"))
        self.assertNotIn("x", kept["[Plugins]"])  # a nested group's keys stay in it

    def test_settings_off_changes_only_those_plugins(self):
        path = self.bus.settings_file(PHONE)
        path.parent.mkdir(parents=True)
        path.write_text("[General]\nname=kept\n\n[Plugins]\nkdeconnect_pingEnabled=true\n"
                        "kdeconnect_sftpEnabled=true\n\n[Other][Sub]\nkdeconnect_shareEnabled=true\n")
        self.assertTrue(phone.settings_off(self.bus.call, PHONE, ["kdeconnect_sftp", "kdeconnect_share"]))
        self.assertEqual(path.read_text(), "[General]\nname=kept\n\n[Plugins]\nkdeconnect_pingEnabled=true\n"
                         "kdeconnect_sftpEnabled=false\nkdeconnect_shareEnabled=false\n\n"
                         "[Other][Sub]\nkdeconnect_shareEnabled=true\n")
        self.assertTrue(phone.settings_off(self.bus.call, ASKING, ["kdeconnect_sftp"]))
        self.assertEqual(self.bus.settings_file(ASKING).read_text(), "[Plugins]\nkdeconnect_sftpEnabled=false\n")
        for answer in ("", "config", f"/x/../{ASKING}/config", f"/x/{PHONE}/config", f"/x/{ASKING}/other"):
            self.bus.config_file = answer  # not the file KDE Connect keeps for this device: leave it alone
            self.assertFalse(phone.settings_off(self.bus.call, ASKING, ["kdeconnect_share"]), answer)

    def test_restricting_works_without_the_settings_file(self):
        self.bus.config_file = ""  # KDE Connect didn't say where it is
        phone.accept(self.bus.call, ASKING, "822d5c02")
        self.assertEqual(self.bus.on(ASKING), phone.ALLOWED_PLUGINS)
        self.assertEqual(self.bus.reloads[ASKING], 1 + len(set(SUPPORTED) - phone.ALLOWED_PLUGINS))

    def test_accept_requires_the_current_pairing_key(self):
        for old in (None, "", "ffffffff"):
            with self.subTest(old=old), self.assertRaisesRegex(ValueError, "key"):
                phone.accept(self.bus.call, ASKING, old)
        self.assertFalse(self.bus.changes)

    def test_refuses_bridges_unknown_ids_and_the_wrong_set(self):
        for action, device in ((phone.accept, BRIDGE_ASKING), (phone.accept, "nobody"), (phone.accept, PHONE),
                               (phone.reject, BRIDGE_ASKING), (phone.reject, "../x"), (phone.unpair, BRIDGE),
                               (phone.unpair, ASKING), (phone.ring, BRIDGE), (phone.ring, ASKING), (phone.ring, 5)):
            with self.subTest(action=action.__name__, device=device), self.assertRaises(ValueError):
                action(self.bus.call, device)
        self.assertEqual(self.bus.changes, [])

    def test_reject_unpair_and_ring(self):
        phone.reject(self.bus.call, ASKING)
        phone.ring(self.bus.call, PHONE)
        phone.unpair(self.bus.call, PHONE)
        self.assertEqual(self.bus.changes, [(ASKING, "cancelPairing"), (PHONE, "ring"), (PHONE, "unpair")])

    def test_unpair_waits_for_the_phone_to_be_reachable(self):
        # KDE Connect 24.02 can hang unpairing a device that's offline.
        self.bus.devices[PHONE]["isReachable"] = False
        with self.assertRaisesRegex(ValueError, "Connect the phone first"):
            phone.unpair(self.bus.call, PHONE)
        self.assertEqual(self.bus.changes, [])

    def test_a_silent_daemon_is_an_error_not_success(self):
        self.bus.up = False
        with self.assertRaises(ValueError):  # it can't even see the phone
            phone.ring(self.bus.call, PHONE)

    def test_restrict_plugins_is_idempotent_and_leaves_bridges_alone(self):
        off = phone.restrict_plugins(self.bus.call, PHONE)
        self.assertEqual(set(off), set(SUPPORTED) - phone.ALLOWED_PLUGINS)
        self.assertEqual(self.bus.on(PHONE), phone.ALLOWED_PLUGINS)
        self.assertEqual(phone.restrict_plugins(self.bus.call, PHONE), [])
        self.assertEqual(phone.restrict_plugins(self.bus.call, BRIDGE), [])
        self.assertEqual(self.bus.on(BRIDGE), set(SUPPORTED))
        self.assertFalse(self.bus.settings_file(BRIDGE).exists())


@unittest.skipUnless(sys.platform.startswith("linux"), "inotify, as on the Frame")
class IconKeeper(unittest.TestCase):
    def test_puts_back_deleted_icons_empty(self):
        folder = Path(tempfile.mkdtemp()) / "kdeconnect_steamos"
        self.addCleanup(shutil.rmtree, folder.parent)
        keeper = phone.IconKeeper(folder)
        self.addCleanup(keeper.close)
        self.assertEqual(folder.stat().st_mode & 0o777, 0o700)
        self.assertEqual(keeper.read(), [])
        for name in ("aa11", "bb22", ".hidden", "cc33"):
            (folder / name).write_bytes(b"partial")
            (folder / name).unlink()
        (folder / "cc33").write_bytes(b"downloaded again")  # already back: left alone
        self.assertEqual(keeper.read(), ["aa11", "bb22"])
        self.assertEqual([(folder / n).read_bytes() for n in ("aa11", "bb22", "cc33")], [b"", b"", b"downloaded again"])
        self.assertFalse((folder / ".hidden").exists())


class ParseMonitor(unittest.TestCase):
    def test_real_output(self):
        self.assertEqual(list(phone.parse_monitor(MONITOR_FIXTURE.splitlines())), [
            ("/modules/kdeconnect", "org.kde.kdeconnect.daemon", "pairingRequestsChanged", ()),
            (f"/modules/kdeconnect/devices/{PHONE}", "org.kde.kdeconnect.device", "pairStateChanged", (2,)),
            (f"/modules/kdeconnect/devices/{PHONE}/notifications", "org.kde.kdeconnect.device.notifications",
             "notificationPosted", ("1",)),
            (f"/modules/kdeconnect/devices/{PHONE}/telepony", "org.kde.kdeconnect.device.telephony",
             "callReceived", ("callReceived", "+15551234", "Sam")),
            ("/org/freedesktop/DBus", "org.freedesktop.DBus", "NameAcquired", (":1.198",)),
        ])

    def test_escapes_newlines_and_containers(self):
        text = ('signal time=1 sender=:1.2 -> destination=(null destination) serial=3 path=/p; interface=i; member=m\n'
                '   string "say \\"hi\\" \\\\"\n'
                '   string "two\n'
                'lines \\"x\\""\n'
                '   array [\n'
                '      string "inside"\n'
                '   ]\n'
                '   boolean true\n'
                'method call time=2 sender=:1.3 -> destination=:1.2 serial=4 path=/q; interface=i; member=n\n'
                '   string "not a signal"\n')
        self.assertEqual(list(phone.parse_monitor(text.splitlines())),
                         [("/p", "i", "m", ('say "hi" \\', 'two\nlines "x"', True))])


class Forwarding(unittest.TestCase):
    def setUp(self):
        self.bus, self.now = FakeBus(), [1000.0]
        self.fwd = phone.Forwarder(self.bus.call, clock=lambda: self.now[0])

    def post(self, device=PHONE, public_id="1", member="notificationPosted", **content):
        if content:
            self.bus.notifications[(device, public_id)] = {"appName": "Chat", "title": "", "text": "", "silent": False,
                                                           **content}
        return self.fwd.handle(f"/modules/kdeconnect/devices/{device}/notifications",
                               "org.kde.kdeconnect.device.notifications", member, (public_id,))

    def ring(self, event="callReceived", number="+15551234", contact="Sam", device=PHONE):
        return self.fwd.handle(f"/modules/kdeconnect/devices/{device}/telepony", "org.kde.kdeconnect.device.telephony",
                               "callReceived", (event, number, contact))

    def test_privacy_full_and_app(self):
        self.assertEqual(self.post(), [(False, "Messages: Sam — See you at 6")])
        self.fwd.privacy = "app"
        self.assertEqual(self.post(public_id="2", appName="Mail", title="Bank", text="Code 1234"),
                         [(False, "Notification from Mail")])
        self.assertEqual(self.ring(), [(True, "Incoming call")])

    def test_silent_and_gone_notifications_are_skipped(self):
        self.assertEqual(self.post(public_id="2", title="Old", silent=True), [])
        self.assertEqual(self.post(public_id="404"), [])

    def test_repeats_are_dropped_changes_shown(self):
        self.assertEqual(self.post(), [(False, "Messages: Sam — See you at 6")])
        self.assertEqual(self.post(member="notificationUpdated"), [])
        self.bus.notifications[(PHONE, "1")]["text"] = "See you at 7"
        self.assertEqual(self.post(member="notificationUpdated"), [(False, "Messages: Sam — See you at 7")])

    def test_calls(self):
        self.assertEqual(self.ring(), [(True, "Incoming call: Sam")])
        self.assertEqual(self.ring(), [])  # the same ring again
        self.assertEqual(self.ring("missedCall"), [(True, "Missed call: Sam")])
        self.assertEqual(self.ring("ringing", contact=""), [(True, "Incoming call: +15551234")])
        self.assertEqual(self.ring("talking"), [])
        self.now[0] += 21
        self.assertEqual(self.ring(), [(True, "Incoming call: Sam")])

    def test_pairing_prompt_once_and_never_for_bridges(self):
        prompt = [(True, "Phone pairing request from Pixel 8 (key 822d5c02). Approve it in Frame Control.")]
        signal = ("/modules/kdeconnect", "org.kde.kdeconnect.daemon", "pairingRequestsChanged", ())
        self.assertEqual(self.fwd.handle(*signal), prompt)
        self.assertEqual(self.fwd.handle(*signal), [])

    def test_pairing_prompt_from_the_request_itself(self):
        # KDE Connect 24.02 announces pairingRequestsChanged as the phone connects, before it asks.
        requests, self.bus.requests = self.bus.requests, []
        self.assertEqual(self.fwd.handle("/modules/kdeconnect", "org.kde.kdeconnect.daemon",
                                         "pairingRequestsChanged", ()), [])
        self.bus.requests = requests
        self.assertEqual(self.fwd.handle(f"/modules/kdeconnect/devices/{ASKING}", "org.kde.kdeconnect.device",
                                         "pairStateChanged", (2,)),
                         [(True, "Phone pairing request from Pixel 8 (key 822d5c02). Approve it in Frame Control.")])
        self.assertEqual(self.fwd.handle(f"/modules/kdeconnect/devices/{BRIDGE_ASKING}", "org.kde.kdeconnect.device",
                                         "pairStateChanged", (2,)), [])

    def test_only_paired_phones(self):
        self.bus.notifications[(BRIDGE, "1")] = self.bus.notifications[(ASKING, "1")] = \
            self.bus.notifications[(PHONE, "1")]
        self.assertEqual(self.post(device=BRIDGE), [])
        self.assertEqual(self.post(device=ASKING), [])
        self.assertEqual(self.ring(device=BRIDGE), [])
        self.assertEqual(self.ring(device=ASKING), [])


class Display(unittest.TestCase):
    """SteamVR's single notification slot: vrcmd holds it for 10 s; another meanwhile gets KeyInUse."""

    class Vrcmd:
        def __init__(self, out='Notification "x" succeeded', code=0):
            self.out, self.returncode, self.done = out, code, False

        def poll(self):
            return self.returncode if self.done else None

        def communicate(self):
            return self.out, None

    def setUp(self):
        self.now, self.started = [0.0], []
        self.display = phone.Display(self.start, clock=lambda: self.now[0])
        self.bus = FakeBus()
        self.fwd = phone.Forwarder(self.bus.call)

    def start(self, message):
        self.started.append(message)
        self.proc = self.Vrcmd()
        return self.proc

    def finish(self, out=None):
        if out is not None:
            self.proc.out = out
        self.proc.done = True
        return self.display.poll()

    def send(self, member, *args, device=PHONE):
        path = phone.device_path(device)
        if member == "reachableChanged":
            self.bus.devices[device]["isReachable"] = args[0]
            sig = (path, phone.DEV, member, args)
        else:
            sig = (path + "/notifications", phone.NOTIFICATIONS, member, args)
        phone.deliver(sig, self.fwd, self.display, self.bus.call, self.fail)

    def test_dismiss_while_queued_and_after_busy_slot(self):
        self.display.add(True, "Incoming call")
        self.display.poll()
        self.send("notificationPosted", "1")
        self.send("notificationRemoved", "1")
        self.finish()
        self.assertEqual(self.started, ["Incoming call"])
        self.bus.notifications[PHONE, "2"] = self.bus.notifications[PHONE, "1"]
        self.send("notificationPosted", "2")
        self.display.poll()
        self.finish("VROverlayError_KeyInUse")
        self.send("allNotificationsRemoved")
        self.now[0] += phone.Display.RETRY
        self.display.poll()
        self.assertEqual(len(self.started), 2)
        self.assertFalse(self.display.busy())

    def test_dismissal_only_affects_that_phone_and_notification(self):
        self.send("notificationPosted", "1")
        self.send("notificationRemoved", "2")
        self.send("notificationRemoved", "1", device=ASKING)
        self.send("allNotificationsRemoved", device=ASKING)
        self.display.poll()
        self.assertEqual(self.started, ["Messages: Sam — See you at 6"])

    @unittest.skipIf(sys.platform == "win32", "the Frame monitors a pipe with selectors")
    def test_pump_handles_final_withdrawal_before_reusing_overlay_slot(self):
        for interface, member, argument in (
                (phone.NOTIFICATIONS, "notificationRemoved", '   string "1"\n'),
                (phone.NOTIFICATIONS, "allNotificationsRemoved", ""),
                (phone.DEV, "reachableChanged", "   boolean false\n")):
            with self.subTest(member=member):
                self.started.clear()
                self.display = phone.Display(self.start)
                self.fwd = phone.Forwarder(self.bus.call)
                self.display.add(True, "Prior alert")
                self.display.poll()
                self.send("notificationPosted", "1")
                self.assertIsNotNone(self.display.latest)
                self.proc.done = True
                path = phone.device_path(PHONE) + ("/notifications" if interface == phone.NOTIFICATIONS else "")
                signal = f"signal time=1 path={path}; interface={interface}; member={member}\n{argument}"
                reader, writer = os.pipe()
                with os.fdopen(reader, "rb") as stream, mock.patch.object(
                        phone, "read_config", return_value={"enabled": True, "privacy": "full"}):
                    with os.fdopen(writer, "wb") as output:
                        output.write(signal.encode())
                    self.assertTrue(phone.pump(SimpleNamespace(stdout=stream), self.fwd, self.display,
                                               self.bus.call, lambda *args: None))
                self.assertEqual(self.started, ["Prior alert"])
                self.assertFalse(self.display.busy())

    def test_disconnect_drops_waiting_text_and_allows_fresh_alert_with_reused_id(self):
        self.send("notificationPosted", "1")
        self.send("reachableChanged", False)
        self.display.poll()
        self.assertEqual(self.started, [])
        self.send("reachableChanged", True)
        self.bus.notifications[PHONE, "1"]["silent"] = True
        self.send("notificationPosted", "1")
        self.display.poll()
        self.assertEqual(self.started, [])
        self.bus.notifications[PHONE, "1"]["silent"] = False
        self.send("notificationPosted", "1")
        self.display.poll()
        self.assertEqual(self.started, ["Messages: Sam — See you at 6"])

    def test_one_at_a_time_and_a_backlog_collapses(self):
        for i in range(5):
            self.display.add(False, f"Chat: n{i}")
            self.display.poll()
        self.assertEqual(self.started, ["Chat: n0"])  # the others wait for the slot
        self.assertIsNone(self.finish())
        self.assertEqual(self.started, ["Chat: n0", "Chat: n4 (+3 more)"])
        self.finish()
        self.assertFalse(self.display.busy())
        self.assertEqual((self.display.shown, self.display.skipped), (2, 3))

    def test_calls_and_pairing_go_first(self):
        self.display.add(False, "Chat: first")
        self.display.poll()
        self.display.add(False, "Chat: waiting")
        self.display.add(True, "Incoming call: Sam")
        self.display.add(True, "Missed call: Sam")
        self.finish()
        self.finish()
        self.finish()
        self.assertEqual(self.started, ["Chat: first", "Incoming call: Sam", "Missed call: Sam", "Chat: waiting"])

    def test_a_busy_slot_is_tried_again(self):
        self.display.add(True, "Incoming call: Sam")
        self.display.poll()
        self.assertIsNone(self.finish("Notification test overlay creation failed: VROverlayError_KeyInUse"))
        self.assertEqual(len(self.started), 1)  # not until RETRY has passed
        self.now[0] += phone.Display.RETRY
        self.display.poll()
        self.assertEqual(self.started, ["Incoming call: Sam"] * 2)
        self.finish()
        self.assertEqual(self.display.shown, 1)

    def test_privacy_change_discards_queued_details_and_a_busy_retry(self):
        self.display.add(False, "Private text")
        self.display.poll()
        self.display.add(True, "Incoming call: Sam")
        self.display.add(False, "More private text")
        self.display.discard_pending()
        self.display.add(False, "Notification from Messages")
        self.finish("Notification overlay creation failed: VROverlayError_KeyInUse")
        self.now[0] += phone.Display.RETRY
        self.display.poll()
        self.assertEqual(self.started, ["Private text", "Notification from Messages"])
        self.assertEqual(self.display.skipped, 3)

    def test_a_failure_is_reported_without_the_message(self):
        self.display.add(False, "Chat: secret")
        self.display.poll()
        error = self.finish("VR_Init failed")
        self.assertNotIn("secret", error)
        self.assertEqual(self.display.shown, 0)

    def test_long_messages_fit_one_line(self):
        self.display.add(False, phone.clip("Chat: T — line one\nline two " + "x" * 400, 1000))
        self.display.poll()
        [message] = self.started
        self.assertEqual(len(message), 200)
        self.assertTrue(message.startswith("Chat: T — line one line two x") and message.endswith("…"))


@unittest.skipIf(sys.platform == "win32", "the worker runs on the Frame (Linux)")
class OnTheFrame(unittest.TestCase):
    """The worker, CLI and KDE Connect's lifetime, with a temp home, fake vrcmd and fake dbus-monitor."""

    def setUp(self):
        import frame_input_agent as agent
        self.agent = agent
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)
        self.home = self.dir / "home"
        self.log = self.dir / "vrcmd.log"
        vrcmd = self.dir / "vrcmd"
        vrcmd.write_text(f"#!{sys.executable}\nimport sys\nopen({str(self.log)!r}, 'a').write(sys.argv[2] + '\\n')\n"
                         "print('succeeded')\n")
        vrcmd.chmod(0o755)
        monitor = self.dir / "dbus-monitor.py"
        monitor.write_text(f"import sys, time\nsys.stdout.write({MONITOR_FIXTURE!r})\nsys.stdout.flush()\n"
                           "time.sleep(60)\n")
        self.monitor = [sys.executable, str(monitor)]
        self.stops, self.up = [], [True]
        self.icons = self.dir / "kdeconnect_icons"
        for module, name, value in (
                (phone, "CONFIG", self.home / ".config/frame-control/phone.json"),
                (phone, "STATE", self.home / ".local/state/frame-control/phone"),
                (phone, "VRCMD", str(vrcmd)), (phone, "TICK", 0.2), (phone, "icon_folder", lambda: self.icons),
                (agent, "BASE", self.home / "kdeconnect"), (agent, "ROOT", self.home / "kdeconnect/root"),
                (agent, "start_daemon", lambda: self.up.__setitem__(0, True)), (agent, "listening", lambda: self.up[0]),
                (agent, "stop_daemon", lambda: self.stops.append(1))):
            patcher = mock.patch.object(module, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        agent.BASE.mkdir(parents=True)

    def shown(self):
        return self.log.read_text().splitlines() if self.log.exists() else []

    def wait_for(self, check, seconds=10):
        end = time.time() + seconds
        while time.time() < end:
            if check():
                return
            time.sleep(0.05)
        self.fail("timed out")

    def test_last_user_out_stops_kde_connect_in_either_order(self):
        for outer, inner in (("phone worker", "input agent"), ("input agent", "phone worker")):
            with self.subTest(outer=outer):
                self.stops.clear()
                with self.agent.holding_daemon():
                    with self.agent.holding_daemon():
                        pass
                    self.assertEqual(self.stops, [], f"{inner} leaving stopped it while {outer} used it")
                self.assertEqual(self.stops, [1])

    def test_worker_forwards_real_signals_and_keeps_kde_connect_running(self):
        bus = FakeBus()
        phone.write_json(phone.CONFIG, {"enabled": True, "privacy": "full"})
        worker = threading.Thread(target=phone.watch, kwargs={"call": bus.call, "monitor": self.monitor})
        worker.start()
        try:
            self.wait_for(lambda: len(self.shown()) == 3)
            self.assertEqual(self.shown(), [
                "Phone pairing request from Pixel 8 (key 822d5c02). Approve it in Frame Control.",
                "Incoming call: Sam",  # urgent: ahead of the notification that arrived first
                "Messages: Sam — See you at 6"])
            self.assertEqual(bus.on(PHONE), phone.ALLOWED_PLUGINS)
            self.assertTrue(phone.worker_running())
            with self.agent.holding_daemon():  # an input agent comes and goes
                pass
            self.assertEqual(self.stops, [])
        finally:
            phone.write_json(phone.CONFIG, {"enabled": False, "privacy": "full"})
            worker.join(10)
        self.assertFalse(worker.is_alive())
        self.assertEqual(self.stops, [1])  # last out: the worker
        self.assertFalse(phone.worker_running())
        state = json.loads((phone.STATE / "state.json").read_text())
        self.assertEqual((state["shown"], state["skipped"], state["error"]), (3, 0, None))
        self.assertEqual(phone.STATE.joinpath("state.json").stat().st_mode & 0o777, 0o600)
        for path in self.home.rglob("*"):
            if path.is_file():
                data = path.read_text(errors="replace")
                for secret in PRIVATE:
                    self.assertNotIn(secret, data, path)

    @unittest.skipUnless(sys.platform.startswith("linux"), "inotify, as on the Frame")
    def test_worker_keeps_deleted_icons_and_counts_kde_connect_restarts(self):
        phone.write_json(phone.CONFIG, {"enabled": True, "privacy": "full"})
        worker = threading.Thread(target=phone.watch, kwargs={"call": FakeBus().call, "monitor": self.monitor})
        worker.start()
        try:
            self.wait_for(lambda: len(self.shown()) == 3)
            icon = self.icons / "5d41402abc4b2a76b9719d911017c592"
            icon.write_bytes(b"\x89PNG half")
            icon.unlink()  # what KDE Connect does when an icon download fails
            self.wait_for(icon.exists)
            self.assertEqual(icon.read_bytes(), b"")
            self.up[0] = False  # kdeconnectd crashed
            self.wait_for(lambda: phone.read_json(phone.STATE / "state.json").get("restarts") == 1)
            self.assertTrue(self.up[0])
        finally:
            phone.write_json(phone.CONFIG, {"enabled": False, "privacy": "full"})
            worker.join(10)
        self.assertEqual(phone.command({"action": "status"})["restarts"], 1)

    def test_worker_records_a_failed_headset_message_without_its_text(self):
        phone.VRCMD = str(self.dir / "missing-vrcmd")
        phone.write_json(phone.CONFIG, {"enabled": True, "privacy": "full"})
        worker = threading.Thread(target=phone.watch, kwargs={"call": FakeBus().call, "monitor": self.monitor})
        worker.start()
        try:
            self.wait_for(lambda: (phone.read_json(phone.STATE / "state.json").get("error") or "")
                          .startswith("SteamVR couldn't"))
        finally:
            phone.write_json(phone.CONFIG, {"enabled": False, "privacy": "full"})
            worker.join(10)
        self.assertNotIn("Sam", (phone.STATE / "state.json").read_text())

    def test_status_off_starts_nothing_and_on_rearms_the_worker(self):
        bus = FakeBus()
        with mock.patch.object(phone, "spawn_worker") as spawn:
            off = phone.command({"action": "status"}, call=lambda *a: self.fail("asked KDE Connect while off"))
            self.assertEqual((off["enabled"], off["worker"], off["phones"]), (False, False, []))
            self.assertFalse(phone.STATE.exists())
            spawn.assert_not_called()
            phone.write_json(phone.CONFIG, {"enabled": True, "privacy": "app"})
            on = phone.command({"action": "status"}, call=bus.call)
            spawn.assert_called_once()
        self.assertEqual((on["enabled"], on["privacy"], on["worker"], on["name"]), (True, "app", True, "Steam Frame"))
        self.assertEqual([p["id"] for p in on["pairingRequests"]], [ASKING])

    def test_rearm_does_not_report_previous_worker_counts_or_error(self):
        phone.write_json(phone.CONFIG, {"enabled": True, "privacy": "app"})
        state = phone.STATE / "state.json"
        phone.write_json(state, {"shown": 9, "skipped": 2, "restarts": 7, "error": "Previous error"})
        with mock.patch.object(phone, "spawn_worker"):
            first = phone.status(FakeBus().call)
        self.assertTrue(first["worker"])
        self.assertEqual((first["shown"], first["skipped"], first["restarts"], first["error"]), (0, 0, 0, None))
        phone.write_json(state, {"heartbeat": time.time(), "shown": 1, "restarts": 2})
        with mock.patch.object(phone, "worker_running", return_value=True):
            current = phone.status(FakeBus().call)
        self.assertEqual((current["shown"], current["restarts"]), (1, 2))

    def test_enable_installs_then_turns_on_and_failures_leave_it_off(self):
        calls = []
        with mock.patch.object(self.agent, "ensure_daemon", side_effect=lambda f, p: calls.append((f, p))), \
                mock.patch.object(self.agent, "tidy_incoming", side_effect=lambda f: calls.append(("tidy", f))), \
                mock.patch.object(phone, "spawn_worker") as spawn:
            out = phone.command({"action": "enable", "privacy": "app", "folder": "~/in/x", "packages": [["a", "b"]]},
                                call=FakeBus().call)
            self.assertEqual(calls, [("~/in/x", [("a", "b")]), ("tidy", "~/in/x")])
            self.assertEqual((out["enabled"], out["privacy"]), (True, "app"))
            spawn.assert_called_once()
            phone.command({"action": "disable"}, call=FakeBus().call)
            self.assertEqual(phone.read_config(), {"enabled": False, "privacy": "app"})
        with mock.patch.object(self.agent, "ensure_daemon", side_effect=self.agent.NeedPackages), \
                mock.patch.object(self.agent, "tidy_incoming"), self.assertRaisesRegex(RuntimeError, "isn't on"):
            phone.command({"action": "enable", "privacy": "full"}, call=FakeBus().call)
        self.assertFalse(phone.read_config()["enabled"])

    def test_phone_actions_need_it_on(self):
        with self.assertRaisesRegex(ValueError, "Turn on"):
            phone.command({"action": "accept", "device": ASKING, "key": "822d5c02"}, call=FakeBus().call)
        bus = FakeBus()
        phone.write_json(phone.CONFIG, {"enabled": True, "privacy": "full"})
        with mock.patch.object(phone, "spawn_worker"):
            out = phone.command({"action": "accept", "device": ASKING, "key": "822d5c02"}, call=bus.call)
        self.assertEqual(out["pairingRequests"], [])
        self.assertEqual(sorted(p["id"] for p in out["phones"]), sorted([PHONE, ASKING]))

    def test_cli_answers_json_and_errors_exit_1(self):
        env = {**os.environ, "HOME": str(self.home)}
        script = str(ROOT / "ui/frame_phone.py")
        r = subprocess.run([sys.executable, script, '{"action": "status"}'], capture_output=True, text=True, env=env,
                           timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)["enabled"], False)
        r = subprocess.run([sys.executable, script, '{"action": "accept", "device": "a/b"}'], capture_output=True,
                           text=True, env=env, timeout=30)
        self.assertEqual((r.returncode, json.loads(r.stdout)), (1, {"error": "Choose a phone"}))


class Validation(unittest.TestCase):
    def test_requests(self):
        self.assertEqual(phone.validate({"action": "accept", "device": PHONE, "key": "12345678", "extra": 1}),
                         {"action": "accept", "device": PHONE, "key": "12345678"})
        for bad in (None, [], {}, {"action": "poweroff"}, {"action": "enable"}, {"action": "options", "privacy": "x"},
                    {"action": "ring"}, {"action": "ring", "device": "a" * 65}, {"action": "unpair", "device": "a b"},
                    {"action": "enable", "privacy": "full", "packages": [["a"]]}):
            with self.subTest(body=bad), self.assertRaises(ValueError):
                phone.validate(bad)


class Server(unittest.TestCase):
    """/api/phone checks requests and runs frame_phone.py on the headset through the helper bundle."""

    @classmethod
    def setUpClass(cls):
        import server
        cls.server = server

    def test_bad_requests_are_400_and_nothing_runs(self):
        with mock.patch.object(self.server, "ssh") as ssh:
            for body in ({"action": "nope"}, {"action": "enable", "privacy": "all"},
                         {"action": "accept", "device": "../../etc"}, {"action": "ring", "device": ""}):
                with self.subTest(body=body), self.assertRaises(self.server.Failure) as caught:
                    self.server.phone(body)
                self.assertEqual(caught.exception.status, 400)
        ssh.assert_not_called()

    def test_status_is_a_retried_poll(self):
        self.assertIn(("/api/phone", "status"), self.server.POLLS)
        self.assertIs(self.server.POST["/api/phone"], self.server.phone)
        with mock.patch.object(self.server, "ssh", return_value='{"enabled": false, "error": null}') as ssh:
            self.assertEqual(self.server.phone({"action": "status"}), {"enabled": False, "error": None})
        self.assertTrue(ssh.call_args.kwargs["retry"])
        with mock.patch.object(self.server, "ssh", return_value='{"error": "Turn on phone notifications first"}'), \
                self.assertRaises(self.server.Failure) as caught:
            self.server.phone({"action": "ring", "device": PHONE})
        self.assertEqual(caught.exception.status, 409)

    @unittest.skipUnless(os.name == "posix", "runs the helper bundle under a temp home")
    def test_enable_delivers_kde_connect_and_passes_it_on(self):
        with tempfile.TemporaryDirectory() as tmp:
            here, home = Path(tmp) / "ui", Path(tmp) / "frame"
            here.mkdir()
            home.mkdir()
            (here / "frame_input_agent.py").write_text("# agent\n")
            (here / "frame_phone.py").write_text(
                "import json, sys\nprint(json.dumps({'enabled': True, 'got': json.loads(sys.argv[1])}))\n")
            sent = []

            def ssh(remote, *, stdin, timeout, retry=False):
                sent.append((timeout, retry))
                return subprocess.run([sys.executable, "-"], input=stdin, capture_output=True, text=True, check=True,
                                      env={**os.environ, "HOME": str(home)}).stdout

            delivered = []

            class Agent:
                def deliver(self, report, force=False):
                    delivered.append(force)
                    return "~/.local/share/frame-control/kdeconnect/incoming/ab12"

            with mock.patch.object(self.server, "HERE", here), mock.patch.object(self.server, "ssh", side_effect=ssh), \
                    mock.patch.object(self.server, "InputAgent", Agent), \
                    mock.patch.object(self.server, "kdeconnect_packages", return_value=[("k.pkg.tar.zst", "ab")]):
                out = self.server.phone({"action": "enable", "privacy": "app", "folder": "/etc", "packages": []})
            self.assertEqual(delivered, [False])
            self.assertEqual(out["got"], {"action": "enable", "privacy": "app",
                                          "folder": "~/.local/share/frame-control/kdeconnect/incoming/ab12",
                                          "packages": [["k.pkg.tar.zst", "ab"]]})
            self.assertEqual(sent, [(300, False), (300, False)])  # the check, then the sources
            cached, = (home / ".cache/frame-control/phone").iterdir()
            self.assertEqual(sorted(p.name for p in cached.iterdir()), ["frame_input_agent.py", "frame_phone.py"])


if __name__ == "__main__":
    unittest.main()
