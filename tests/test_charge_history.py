"""Offline status, power paths and local history. No SSH or power commands."""
import sandbox  # noqa: F401
from concurrent.futures import ThreadPoolExecutor
import http.client
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "ui"))
import frame_charge_history as history
import frame_status
import server


def sample(percent=75, status="Discharging", boot="one", count=2, zone="thermal_zone9", temp=93):
    return {"battery": {"percent": percent, "status": status}, "temp": temp,
            "tempSource": {"type": "cpu3_top_thermal", "zone": zone},
            "sleepCounters": {"boot": boot, "suspends": count}, "hostname": "never-store"}


class History(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = patch.dict(os.environ, FRAME_CONTROL_DATA_DIR=tmp.name)
        env.start()
        self.addCleanup(env.stop)
        self.now = 1000
        clock = patch.object(history, "time", Mock(time=lambda: self.now))
        clock.start()
        self.addCleanup(clock.stop)

    def log(self, **fields):
        self.now += 30
        data = sample(**fields)
        history.record("a", sample=data)
        self.assertNotIn("sleepCounters", data)
        return data

    def test_removed_headset_does_not_write_to_registry_fallback(self):
        registry = server.frame_devices.Registry()
        first = registry.add_device("frame", hosts=["192.0.2.1"])
        second = registry.add_device("frame-2", hosts=["192.0.2.2"])
        registry.set_active(first["id"])
        link = server.frame_link.Link(registry, env_alias=None, mux_base=server.MUX_BASE,
                                      control=None, apply=server.route, explain=str)
        self.addCleanup(server.route, server.FRAME, list(server.HOST_OPTS))
        with patch.object(server, "LINK", link), patch.object(link, "run"), \
             patch.object(server.frame_host, "run_ssh", return_value=subprocess.CompletedProcess(
                 [], 0, json.dumps(sample(83)))) as run:
            link.start()
            link.thread.join(5)
            link.publish(phase="connected", device=link.public_device(first))
            server.frame_devices.Registry().remove_device(first["id"])
            self.assertEqual(link.active_device()["id"], second["id"])
            server.status({})
            self.assertEqual(run.call_args.args[0][-2], first["alias"])
            self.assertIsNone(history.history(second["id"])["last"])
            self.assertIsNone(history.history(first["id"])["last"])

    def test_older_same_boot_sample_cannot_consume_gap_from_disk(self):
        history.record("a", sample=dict(sample(80, count=1), uptime=903))
        history.record("a")
        late = dict(sample(81, count=0), uptime=902)
        history.record("a", sample=late)
        self.assertTrue(history.history("a")["gap"])
        self.assertEqual(history.history("a")["last"]["percent"], 80)
        history.record("a", sample=dict(sample(79, count=1), uptime=904))
        self.assertEqual(history.history("a")["events"][-1]["sleeps"], 0)
        history.record("a", sample=dict(sample(78, boot="two"), uptime=1))
        self.assertTrue(history.history("a")["events"][-1]["reboot"])

    def test_failed_obsolete_attempt_cannot_mark_current_device_missing(self):
        link = self.link()
        link.status_route.side_effect = [(server.FRAME, ()), None]
        self.log()
        with patch.object(server, "LINK", link), patch.object(server, "_read_status", side_effect=OSError):
            self.assertEqual(server.attempt_status("a", "old"), {"stale": True})
        self.assertFalse(history.history("a")["gap"])

    def test_changed_generation_drops_late_status_even_after_returning_to_same_device(self):
        link = self.link()

        def switch():
            link.gen += 1
            return sample()

        with patch.object(server, "LINK", link), patch.object(server, "_read_status", switch):
            self.assertNotIn("sleepCounters", server.status({}))
            self.assertIsNone(history.history("a")["last"])

    def test_overlapping_reads_cannot_count_one_sleep_twice(self):
        started, release = threading.Event(), threading.Event()
        ticks = iter(range(1, 5))

        def read():
            tick = next(ticks)
            data = dict(sample(81 if tick < 3 else 80, count=int(tick >= 3)), uptime=900 + tick)
            if tick == 2:
                started.set()
                self.assertTrue(release.wait(5))
            return data

        with patch.object(server, "_read_status", read), ThreadPoolExecutor(1) as pool:
            server.status({})
            pending = pool.submit(server.status, {})
            try:
                self.assertTrue(started.wait(5))
                server.status({})
            finally:
                release.set()
            self.assertNotIn("tempTrend", pending.result())
            self.assertEqual(server.charge_history({"action": "read"})["last"]["percent"], 80)
            server.status({})
            events = server.charge_history({"action": "read"})["events"]
            self.assertEqual(sum(e.get("sleeps", 0) for e in events), 1)

    @staticmethod
    def link():
        link = Mock(gen=1, route_lock=threading.Lock(), routed_device={"id": "a", "alias": server.FRAME},
                    applied=(server.FRAME, []))
        link.active_device.return_value = link.routed_device
        link.named_route.return_value = (server.FRAME, [])
        link.status_route.return_value = (server.FRAME, ())
        return link

    def test_ssh_start_failure_breaks_trend_on_both_status_paths(self):
        ok = subprocess.CompletedProcess([], 0, json.dumps(sample()))
        with patch.object(server, "LINK", self.link()):
            for read in (lambda: server.status({}), lambda: server.attempt_status("a", "attempt")["sample"]):
                with self.subTest(read=read), patch.object(server.frame_host, "run_ssh",
                        side_effect=[ok, OSError("SSH unavailable"), ok, ok]):
                    history.history("a", clear=True)
                    read()
                    self.now += 30
                    with self.assertRaisesRegex(OSError, "SSH unavailable"):
                        read()
                    self.assertTrue(history.history("a")["gap"])
                    self.now += 30
                    self.assertNotIn("tempTrend", read())
                    self.assertFalse(history.history("a")["gap"])
                    self.now += 30
                    self.assertIn("tempTrend", read())

    def test_same_zone_only_and_no_trend_across_gaps(self):
        self.assertNotIn("tempTrend", self.log(temp=90))
        self.assertEqual(self.log()["tempTrend"], {"previous": 90, "seconds": 30})
        self.assertNotIn("tempTrend", self.log(zone="thermal_zone1"))
        self.assertNotIn("tempTrend", self.log(temp=None))
        self.assertNotIn("tempTrend", self.log())
        self.assertEqual(len(history.history("a")["events"]), 1)
        self.now += 200
        self.assertTrue(history.history("a")["gap"])
        self.assertNotIn("tempTrend", self.log(count=None))
        self.assertIsNone(history.history("a")["events"][-1]["sleeps"])
        self.now -= 400
        self.assertNotIn("tempTrend", self.log())
        self.assertTrue(history.history("a")["events"][-1]["clockChanged"])

    def test_sleep_new_boot_and_missing_counters(self):
        self.log()
        history.record("a", request="poweroff", outcome="terminal")
        self.assertNotIn("tempTrend", self.log(percent=0, count=4))
        self.assertNotIn("tempTrend", self.log(percent=1, boot="two", count=6))
        history.record("a")
        self.assertTrue(history.history("a")["gap"])
        self.assertNotIn("tempTrend", self.log(boot=None, count=9, status="Charging"))
        first, request, sleep, reboot, unknown = history.history("a")["events"]
        self.assertEqual((request["request"], request["outcome"]), ("poweroff", "terminal"))
        self.assertEqual((sleep["before"], sleep["percent"], sleep["sleeps"]), (first, 0, 2))
        self.assertTrue(reboot["reboot"])
        self.assertIsNone(reboot["sleeps"])
        self.assertFalse(unknown["reboot"])
        self.assertIsNone(unknown["sleeps"])
        self.assertFalse(history.history("a")["gap"])

    def test_charge_transitions_limit_isolation_and_clear(self):
        history.record("b", sample=sample(50))
        for i in range(105):
            self.log(percent=i % 100)
        self.log(percent=4, status="Charging")
        rows = history.history("a")["events"]
        self.assertEqual(len(rows), 100)
        self.assertEqual(rows[-1]["status"], "Charging")
        self.assertNotIn("never-store", history._path("a").read_text())
        self.assertFalse(history.history("a", clear=True)["events"])
        self.assertEqual(history.history("b")["last"]["percent"], 50)
        self.assertNotIn("tempTrend", self.log(percent=None, status=None))

    def test_storage_failure_does_not_break_status_and_clear_repairs_corruption(self):
        self.log()
        with patch.object(history, "_save", side_effect=PermissionError):
            self.log(percent=3)
        self.assertTrue(history.history("a")["unsaved"])
        self.assertNotIn("tempTrend", self.log())
        self.assertFalse(history.history("a")["unsaved"])
        history._path("a").write_text("{broken")
        with patch.object(server, "_history_device", return_value="a"), patch.object(server, "_read_status", return_value=sample()):
            self.assertEqual(server.status({})["temp"], 93)
            with self.assertRaises(server.Failure):
                server.charge_history({"action": "read"})
            self.assertIsNone(server.charge_history({"action": "clear"})["last"])
        self.log()
        self.assertEqual(history.history("a")["last"]["percent"], 75)

    def test_phone_power_failure_and_success_are_separate_from_observations(self):
        with patch.object(server, "LOCAL", True), patch.object(server.subprocess, "run") as run:
            run.return_value = subprocess.CompletedProcess([], 1, stderr="private-error")
            with self.assertRaises(server.Failure):
                server.open_thing({"what": "poweroff", "password": "secret"})
            run.return_value = subprocess.CompletedProcess([], 0)
            server.open_thing({"what": "suspend", "password": "secret"})
            rows = server.charge_history({"action": "read"})["events"]
        self.assertEqual([r["outcome"] for r in rows], ["submitted", "failed", "submitted", "accepted"])
        self.assertNotIn("secret", str(rows))
        self.assertNotIn("private-error", str(rows))

    def test_http_status_offline_request_and_stale_clear(self):
        link = self.link()
        httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        self.addCleanup(httpd.server_close)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.shutdown)

        def call(path, data=None, device="a", code=200):
            conn = http.client.HTTPConnection(*httpd.server_address, timeout=5)
            conn.request("POST" if data else "GET", "/api/" + path, json.dumps(data) if data else None,
                         {"X-Frame-UI": server.UI_KEY, "X-Frame-Device": device})
            res = conn.getresponse()
            raw = res.read()
            conn.close()
            self.assertEqual(res.status, code, raw)
            return json.loads(raw)

        with patch.object(server, "LINK", link), patch.object(server, "LOCAL", False), \
             patch.object(server, "terminal", return_value="terminal"), \
             patch.object(server, "_read_status", side_effect=[sample(), server.Failure("offline", 409), sample(35)]):
            self.assertNotIn("sleepCounters", call("status"))
            call("open", {"what": "poweroff"})
            call("status", code=409)
            self.assertTrue(call("charge-history", {"action": "read"})["gap"])
            call("status")
            for device in ("b", ""):
                call("charge-history", {"action": "clear"}, device, 409)
            rows = call("charge-history", {"action": "read"})["events"]
            self.assertEqual(rows[1]["outcome"], "terminal")
            self.assertEqual(rows[2]["before"]["percent"], 75)
            self.assertEqual(rows[2]["percent"], 35)
            self.assertFalse(call("charge-history", {"action": "clear"})["events"])


class Sensors(unittest.TestCase):
    def test_named_max_keeps_only_its_own_kernel_trips(self):
        files = {"/thermal_zone0/temp": "999999999", "/thermal_zone1/temp": "42000", "/thermal_zone1/type": "battery",
                 "/thermal_zone1/trip_point_0_type": "hot", "/thermal_zone1/trip_point_0_temp": "44000",
                 "/thermal_zone9/temp": "93000", "/thermal_zone9/type": "cpu3_top_thermal",
                 "/thermal_zone9/trip_point_0_type": "critical", "/thermal_zone9/trip_point_0_temp": "110000"}
        from fnmatch import fnmatch
        with patch.object(frame_status.glob, "glob", lambda pattern: [p for p in files if fnmatch(p, pattern.replace("/sys/class/thermal", ""))]), \
             patch.object(frame_status, "read", side_effect=files.get):
            source = {}
            self.assertEqual(frame_status.max_temp(source), 93)
            self.assertEqual(source, {"type": "cpu3_top_thermal", "zone": "thermal_zone9",
                                      "trips": [{"kind": "critical", "limitC": 110}]})
            del files["/thermal_zone9/type"]
            del files["/thermal_zone9/trip_point_0_temp"]
            frame_status.max_temp(source)
            self.assertIsNone(source["type"])
            self.assertEqual(source["trips"], [])

    def test_unreadable_or_invalid_suspend_counter(self):
        for value, expected in [(None, None), ("-1", None), ("0", 0), ("10", 10)]:
            with patch.object(frame_status, "read", side_effect=["boot-uuid", value]):
                data = frame_status.sleep_counters()
                self.assertEqual(data["suspends"], expected)
                self.assertNotIn("boot-uuid", str(data))

    @unittest.skipUnless(shutil.which("node"), "requires Node")
    def test_ui(self):
        subprocess.run(["node", "--test", str(ROOT / "tests/charge_history.cjs")], check=True)
