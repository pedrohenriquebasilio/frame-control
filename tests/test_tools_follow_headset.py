"""Decky, the VR panel and Optional VR software after a headset switch: what the server answers, and the page (tools_follow_headset.cjs)."""
import sandbox  # noqa: F401  (first: keeps tests off real data and services)
import http.client
import json
from pathlib import Path
import shutil
import subprocess
import threading
import unittest
from unittest import mock

from headset_pair import HeadsetPair
import server  # noqa: E402  (headset_pair adds ui/ to the path)

ROOT = Path(__file__).resolve().parents[1]
READS = ("/api/decky", "/api/headset", "/api/vr/utilities")


class ReadsAcrossASwitch(HeadsetPair):
    """A tool acts on what it last read, so a read that names a headset is answered by that one or not at all."""

    def setUp(self):
        super().setUp()
        self.during = lambda: None

        def answer(*args, **kwargs):
            before = self.link.active_device()["id"]
            self.during()
            return {"from": before, "utilities": []}
        waited = []  # reading() leaves the connection to the read itself
        self.addCleanup(lambda: self.assertEqual(waited, []))
        for target, name, value in ((server.frame_decky, "status", answer), (server.frame_headset, "status", answer),
                                    (server, "steam_frame", answer), (server, "ensure_master", lambda: waited.append(1)),
                                    (self.link, "attempt", lambda device: True), (self.link, "close_master", lambda: None)):
            patch = mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def get(self, path, device=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        conn.request("GET", path, headers={"X-Frame-UI": server.UI_KEY, **({"X-Frame-Device": device} if device else {})})
        reply = conn.getresponse()
        body = json.loads(reply.read())
        conn.close()
        return reply.status, body

    def test_the_headset_it_names_answers(self):
        for path in READS:
            with self.subTest(path=path):
                self.assertEqual(self.get(path, self.a)[0], 200)
                self.assertEqual(self.get(path)[0], 200)  # callers that name none, as before
                self.assertEqual(self.get(path, self.b)[0], 409)

    def test_a_switch_while_it_is_read_refuses_the_answer(self):
        def there_and_back():
            self.assertEqual([self.switch(d)[0] for d in (self.b, self.a)], [200, 200])
        for path in READS:
            for title, during in (("to the other one", lambda: self.switch(self.b)), ("there and back", there_and_back)):
                with self.subTest(title, path=path):
                    self.assertEqual(self.switch(self.a)[0], 200)
                    self.during = during
                    self.assertEqual(self.get(path, self.a)[0], 409)

    def test_a_reconnect_to_the_same_headset_keeps_the_answer(self):
        def reconnect():  # what the connector does when the network changes, or for the read itself
            before = self.link.snapshot()
            self.link.connect(["network"])
            after = self.link.snapshot()
            self.assertEqual((after["phase"], after["attempt"], after["route_generation"]),
                             ("connected", before["attempt"] + 1, self.link.gen))
        self.during = reconnect
        for path in READS:
            with self.subTest(path=path):
                self.assertEqual(self.get(path, self.a)[0], 200)

    def test_a_slow_read_never_holds_up_a_switch(self):
        reading, go_on, taken = threading.Event(), threading.Event(), []

        def slow():
            reading.set()
            self.assertTrue(go_on.wait(20))
        self.addCleanup(go_on.set)
        self.during = slow
        take = threading.Thread(target=lambda: taken.append(self.get("/api/decky", self.a)[0]))
        take.start()
        self.assertTrue(reading.wait(20))
        self.assertEqual(self.switch(self.b)[0], 200)
        go_on.set()
        take.join(20)
        self.assertEqual(taken, [409])


@unittest.skipUnless(shutil.which("node"), "Node runs the shared page code")
class ToolsFollowHeadset(unittest.TestCase):
    def test_page(self):
        run = subprocess.run(["node", "--test", str(ROOT / "tests/tools_follow_headset.cjs")],
                             capture_output=True, text=True, timeout=60)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)


if __name__ == "__main__":
    unittest.main()
