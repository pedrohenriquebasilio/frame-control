"""The real server and headset list with two saved headsets, over real HTTP, for tests of a switch.
Only the step that would reach a headset is replaced, and it records which one it would reach."""
import sandbox  # noqa: F401  (first: keeps tests off real data and services)
import http.client
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ui"))
import frame_devices  # noqa: E402
import frame_link  # noqa: E402
import server  # noqa: E402


class HeadsetPair(unittest.TestCase):
    """The real server with headsets A and B saved, and A in use."""
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        registry = frame_devices.Registry(Path(folder.name) / "devices.json")
        self.a = registry.add_device("frame", hosts=["192.0.2.1"])["id"]
        self.b = registry.add_device("frame-2", hosts=["192.0.2.2"])["id"]
        registry.set_active(self.a)
        # No connector thread: nothing here opens a connection.
        self.link = frame_link.Link(registry, env_alias=None, mux_base=["false"], control="x",
                                    apply=lambda alias, opts: None, explain=lambda *args: {})
        self.reached, self.started, self.finish = [], threading.Event(), threading.Event()
        self.finish.set()

        def helper(*args, **kwargs):
            self.reached.append(self.link.active_device()["id"])
            self.started.set()
            self.assertTrue(self.finish.wait(20))
            self.reached.append(self.link.active_device()["id"])
            return {"enabled": False, "error": None}

        for name, value in (("LINK", self.link), ("run_helper", helper)):
            patch = mock.patch.object(server, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        httpd = server.LoopbackServer(("127.0.0.1", 0), server.Handler)
        self.port = httpd.server_address[1]
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)

    def post(self, path, body, device=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        headers = {"X-Frame-UI": server.UI_KEY, "Content-Type": "application/json"}
        if device:
            headers["X-Frame-Device"] = device
        conn.request("POST", path, body=json.dumps(body).encode(), headers=headers)
        reply = conn.getresponse()
        data = json.loads(reply.read())
        conn.close()
        return reply.status, data

    def switch(self, device):
        return self.post("/api/devices", {"action": "use", "id": device})
