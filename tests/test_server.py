"""Frame Control server checks that need no headset.

Starts ui/server.py against an SSH alias that can't resolve, then exercises the
request guards and input validation, which all run before any SSH call.

Run: python3 -m unittest discover -s tests
"""
import sandbox  # noqa: F401  (first: keeps tests off real data and services)
import http.client
import io
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from urllib.parse import quote

ROOT = Path(__file__).resolve().parent.parent


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class ServerGuards(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.port = free_port()
        cls.ssh_dir = tempfile.mkdtemp(prefix="frame-control-ssh-")  # an empty ~/.ssh: no headsets set up
        env = {**os.environ, "FRAME_ALIAS": "frame-control-test.invalid", "PYTHONDONTWRITEBYTECODE": "1",
               "FRAME_CONTROL_SSH_DIR": cls.ssh_dir}
        cls.log = tempfile.TemporaryFile()
        cls.proc = subprocess.Popen([sys.executable, str(ROOT / "ui" / "server.py"), "--port", str(cls.port)],
                                    env=env, stdout=cls.log, stderr=subprocess.STDOUT)
        for _ in range(100):
            try:
                if cls.request("GET", "/")[0] == 200:
                    return
            except Exception:
                pass
            time.sleep(0.05)
        cls.proc.kill()
        cls.log.seek(0)
        raise RuntimeError("server didn't start:\n" + cls.log.read().decode(errors="replace"))

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        cls.proc.wait(timeout=10)
        cls.log.close()

    @classmethod
    def request(cls, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", cls.port, timeout=10)
        data = body if isinstance(body, bytes) else json.dumps(body).encode() if body is not None else None
        conn.request(method, path, body=data, headers=headers or {})
        r = conn.getresponse()
        payload = r.read()
        conn.close()
        return r.status, dict(r.getheaders()), payload

    def post(self, path, body):
        status, _, payload = self.request("POST", path, body, {"X-Frame-UI": "1", "Content-Type": "application/json"})
        return status, json.loads(payload)

    def test_page_served_with_identifying_and_anti_framing_headers(self):
        status, headers, payload = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertTrue(headers["Server"].startswith("FrameControl"))
        self.assertEqual(headers["X-Frame-Options"], "DENY")
        self.assertIn(b"<html", payload.lower())

    def test_control_center_assets_served_with_correct_types(self):
        for path, mime, marker in (('/control-center.js', 'text/javascript', b'createController'),
                                   ('/control-center.css', 'text/css', b'.cc-workspace')):
            with self.subTest(path=path):
                status, headers, payload = self.request('GET', path)
                self.assertEqual(status, 200)
                self.assertIn(mime, headers['Content-Type'])
                self.assertIn(marker, payload)

    def test_voice_input_assets_and_model_guard(self):
        """Voice input's code is served with types the page needs (wasm must be application/wasm);
        model files only once downloaded and verified, and only the pinned names; /api/voice
        is an API like the others."""
        for path, mime, marker in (
            ('/thanks-card.js', 'text/javascript', b'FrameThanksCard'),
            ('/voice-input.js', 'text/javascript', b'FrameVoiceInput'),
            ('/voice-worker.js', 'text/javascript', b'/voice-model/'),
            ('/vendor/transformers/transformers.min.js', 'text/javascript', b'onnx'),
            ('/vendor/transformers/ort-wasm-simd-threaded.mjs', 'text/javascript', b'wasm'),
            ('/vendor/transformers/ort-wasm-simd-threaded.wasm', 'application/wasm', b'\0asm'),
        ):
            with self.subTest(path=path):
                status, headers, payload = self.request('GET', path)
                self.assertEqual(status, 200)
                self.assertIn(mime, headers['Content-Type'])
                self.assertIn(marker, payload[:200000])
        for path in ('/voice-model/onnx-community/whisper-tiny/config.json',
                     '/voice-model/onnx-community/whisper-tiny/../../../index.html',
                     '/voice-model/onnx-community/whisper-tiny/verified.json',
                     '/vendor/transformers/README.md', '/vendor/transformers-4.3.2/transformers.min.js'):
            with self.subTest(path=path):
                self.assertEqual(self.request('GET', path)[0], 404)
        self.assertEqual(self.request('GET', '/api/voice')[0], 403)
        status, _, payload = self.request('GET', '/api/voice', headers={'X-Frame-UI': '1'})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(payload), {'status': 'missing', 'bytes': 43613734})
        self.assertEqual(self.request('POST', '/api/voice', {'action': 'download'})[0], 403)

    def test_modular_ui_assets_served_with_correct_types(self):
        for path, mime, marker in (
            ('/app.css', 'text/css', b':root {'),
            ('/connection-ui.js', 'text/javascript', b'FrameConnectionUI'),
            ('/capture-ui.js', 'text/javascript', b'FrameCaptureUI'),
            ('/store-ui.js', 'text/javascript', b'FrameStoreUI'),
            ('/input-pad.js', 'text/javascript', b'FrameInputPad'),
            ('/community-card.js', 'text/javascript', b'FrameCommunityCard'),
            ('/what-next-card.js', 'text/javascript', b'FrameWhatNextCard'),
            ('/phone-ui.js', 'text/javascript', b'FramePhoneUI'),
            ('/travel-ui.js', 'text/javascript', b'FrameTravelUI'),
        ):
            with self.subTest(path=path):
                status, headers, payload = self.request('GET', path)
                self.assertEqual(status, 200)
                self.assertIn(mime, headers['Content-Type'])
                self.assertIn(marker, payload)

    def test_a_refused_request_with_a_body_still_gets_its_answer(self):
        # Closing with the body unread resets the connection, and Windows can then lose the 403.
        body = b"x" * 50000
        for name, headers in (("no key", b"Host: 127.0.0.1"), ("another host", b"Host: example.com")):
            with self.subTest(name), socket.create_connection(("127.0.0.1", self.port), timeout=10) as s:
                s.sendall(b"POST /api/voice HTTP/1.0\r\n%s\r\nContent-Length: %d\r\n\r\n" % (headers, len(body)))
                time.sleep(0.2)  # so that the server can't happen to read it with the headers
                s.sendall(body)
                got = b""
                while chunk := s.recv(65536):
                    got += chunk
                self.assertIn(b" 403 ", got.split(b"\r\n", 1)[0])
                time.sleep(0.2)
                self.assertEqual(s.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR), 0, "the connection was reset")

    def test_a_refused_request_cannot_hold_the_server(self):
        for length in (b"100", b"99999999999", b"-1", b"junk"):  # and the body never comes
            with self.subTest(length), socket.create_connection(("127.0.0.1", self.port), timeout=10) as s:
                started = time.monotonic()
                s.sendall(b"POST /api/voice HTTP/1.0\r\nHost: 127.0.0.1\r\nContent-Length: %s\r\n\r\n" % length)
                self.assertIn(b" 403 ", s.recv(65536).split(b"\r\n", 1)[0])
                self.assertLess(time.monotonic() - started, 5)

    def test_store_page_served_with_anti_framing_headers(self):
        status, headers, payload = self.request("GET", "/store")
        self.assertEqual(status, 200)
        self.assertEqual(headers["X-Frame-Options"], "DENY")
        self.assertIn(b"<title>APK Store</title>", payload)

    def test_nxnative_ui_and_private_source_status(self):
        code, headers, body = self.request('GET', '/nxnative.js')
        self.assertEqual(code, 200)
        self.assertIn('text/javascript', headers['Content-Type'])
        self.assertIn(b'Preparation steps', body)
        self.assertEqual(self.request('GET', '/api/nxnative')[0], 403)
        code, _, body = self.request('GET', '/api/nxnative', headers={'X-Frame-UI':'1'})
        self.assertEqual(code, 200)
        result = json.loads(body)
        self.assertIsInstance(result['sources'], list)
        self.assertIsInstance(result['games'], list)
        self.assertIn('command', result['preparation'])

    def test_nxnative_invalid_operations_do_not_start_installs(self):
        for payload in ({'action':'install','source':'s'}, {'action':'remove'},
                        {'action':'add','location':False}, {'action':'unknown'}):
            with self.subTest(payload=payload):
                code, result = self.post('/api/nxnative', payload)
                self.assertEqual(code, 400)
                self.assertNotIn('job', result)

    def test_local_extension_is_listed_and_sandboxed(self):
        folder = Path(os.environ["FRAME_CONTROL_DATA_DIR"]) / "extensions" / "test-glance"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "manifest.json").write_text(json.dumps({"id": "test-glance", "name": "Test Glance",
            "version": "1.0", "description": "Test status", "entry": "index.html"}))
        (folder / "index.html").write_text('<script src="main.js"></script>')
        (folder / "main.js").write_text('parent.postMessage({type:"frame-control:request",id:1,action:"status"},"*");')
        try:
            code, _, body = self.request("GET", "/api/extensions", headers={"X-Frame-UI": "1"})
            self.assertEqual(code, 200)
            self.assertIn("test-glance", [x["id"] for x in json.loads(body)["extensions"]])
            code, headers, body = self.request("GET", "/extension/test-glance/index.html")
            self.assertEqual(code, 200)
            self.assertIn(b"main.js", body)
            self.assertIn("frame-ancestors 'self'", headers["Content-Security-Policy"])
            self.assertNotIn("X-Frame-Options", headers)
            self.assertEqual(self.request("GET", "/extension/test-glance/manifest.json")[0], 404)
            self.assertEqual(self.request("GET", "/extension/test-glance/../index.html")[0], 404)
            try:
                (folder / "escape.js").symlink_to(Path(__file__))
            except OSError:  # Windows may not allow an unprivileged test to create a symlink.
                pass
            else:
                self.assertEqual(self.request("GET", "/extension/test-glance/escape.js")[0], 404)
        finally:
            shutil.rmtree(folder)

    def test_decky_write_requires_experimental_acknowledgement(self):
        code, body = self.post('/api/decky', {'action': 'install'})
        self.assertEqual(code, 400)
        self.assertIn('experimental', body['error'])

    def test_incompatible_extension_is_reported_and_assets_are_unavailable(self):
        folder = Path(os.environ['FRAME_CONTROL_DATA_DIR']) / 'extensions' / 'future-panel'
        folder.mkdir(parents=True, exist_ok=True)
        (folder / 'manifest.json').write_text(json.dumps({'id': 'future-panel', 'name': 'Future',
            'version': '1.0', 'description': 'Requires a newer API', 'apiVersion': 2}))
        (folder / 'index.html').write_text('<p>Incompatible panel</p>')
        try:
            self.assertEqual(self.request('GET', '/api/extensions')[0], 403)
            code, _, body = self.request('GET', '/api/extensions', headers={'X-Frame-UI': '1'})
            self.assertEqual(code, 200)
            data = json.loads(body)
            self.assertNotIn('future-panel', [x['id'] for x in data['extensions']])
            self.assertTrue(any(x['folder'] == 'future-panel' and 'apiVersion' in x['error']
                                for x in data['errors']))
            self.assertEqual(self.request('GET', '/extension/future-panel/index.html')[0], 404)
        finally:
            shutil.rmtree(folder)

    def test_headset_page_and_install_acknowledgement(self):
        code, _, body = self.request('GET', '/headset')
        self.assertEqual(code, 200)
        self.assertIn(b'Frame Control VR [fc-headset]', body)
        code, body = self.post('/api/headset', {'action': 'install'})
        self.assertEqual(code, 400)
        self.assertIn('opt-in', body['error'])

    def test_foreign_host_rejected(self):
        # DNS rebinding: a hostile name pointed at 127.0.0.1.
        for path in ("/", "/api/status"):
            status, _, _ = self.request("GET", path, headers={"Host": f"evil.example:{self.port}", "X-Frame-UI": "1"})
            self.assertEqual(status, 403, path)

    def test_api_needs_custom_header(self):
        # <img src> and plain form posts from other sites can't set it.
        self.assertEqual(self.request("POST", "/api/comfort", {"action": "start"})[0], 403)
        self.assertEqual(self.request("GET", "/api/status")[0], 403)
        self.assertEqual(self.request("GET", "/api/screenshot?view=headset")[0], 403)
        self.assertEqual(self.request("GET", "/api/shots")[0], 403)
        self.assertEqual(self.request("GET", "/api/stream")[0], 403)
        self.assertEqual(self.request("GET", "/api/shots/image?id=1/250820/20260925225208_1.jpg")[0], 403)
        self.assertEqual(self.request("POST", "/api/launch", {"appid": "620"})[0], 403)
        self.assertEqual(self.request("GET", "/api/record")[0], 403)
        self.assertEqual(self.request("GET", "/api/clips")[0], 403)
        self.assertEqual(self.request("POST", "/api/record", {"action": "start"})[0], 403)
        self.assertEqual(self.request("POST", "/api/clips/export", {"id": "1/video/bg_620_20261020_201950"})[0], 403)

    def test_captures_are_not_cacheable(self):
        # Headset captures show everything on screen; nothing may cache them.
        _, headers, _ = self.request("GET", "/api/screenshot", headers={"X-Frame-UI": "1"})
        self.assertEqual(headers.get("Cache-Control"), "no-store")
        self.assertIn("frame-ancestors 'none'", headers.get("Content-Security-Policy", ""))

    def test_input_validation(self):
        cases = [
            ("/api/comfort", {"action": "poweroff"}),
            ("/api/comfort", {"action": "start", "minutes": 0}),
            ("/api/launch", {"appid": "620; rm -rf ~"}),
            ("/api/launch", {"appid": ""}),
            ("/api/flatpak", {"id": "org.example.App;id", "action": "install"}),
            ("/api/flatpak", {"id": "org.example.App", "action": "explode"}),
            ("/api/volume", {"level": 1.5}),
            ("/api/clipboard", {"text": ""}),
            ("/api/open", {"what": "anything-else"}),
            ("/api/open", {"what": "shot", "id": "1/250820/../../.ssh/id_ed25519"}),
            ("/api/open", {"what": "shot"}),
            ("/api/shots/save", {"ids": []}),
            ("/api/shots/save", {"ids": "1/250820/20260925225208_1.jpg"}),
            ("/api/shots/save", {"ids": [1]}),
            ("/api/shots/save", {"ids": ["1/250820/../../.ssh/id_ed25519"]}),
            ("/api/shots/save", {"ids": ["1/250820/20260925225208_1.jpg; rm -rf ~"]}),
            ("/api/record", {}),
            ("/api/record", {"action": "explode"}),
            ("/api/clips/export", {}),
            ("/api/clips/export", {"id": 5}),
            ("/api/clips/export", {"id": "1/video/../../../../.ssh"}),
            ("/api/clips/export", {"id": "1/video/bg;rm -rf ~"}),
            ("/api/clips/export", {"id": "../1/video/bg"}),
        ]
        for path, body in cases:
            status, payload = self.post(path, body)
            self.assertEqual(status, 400, f"{path} {body} -> {payload}")

    def test_recorder_idle_until_started(self):
        status, _, payload = self.request("GET", "/api/record", headers={"X-Frame-UI": "1"})
        self.assertEqual((status, json.loads(payload)), (200, {"state": "idle"}))
        status, payload = self.post("/api/record", {"action": "stop"})
        self.assertEqual(status, 409, payload)

    def test_showing_a_shot_needs_it_saved_here(self):
        status, payload = self.post("/api/open", {"what": "shot", "id": "1/250820/19990101000000_1.jpg"})
        self.assertEqual(status, 404, payload)

    def test_screenshot_ids_checked_before_ssh(self):
        for shot in ("../../etc/passwd", "1/250820/x.jpg", "1/2/20260925225208_1.jpg;id", "1/250820/20260925225208_1.gif"):
            status, _, _ = self.request("GET", f"/api/shots/image?id={quote(shot)}", headers={"X-Frame-UI": "1"})
            self.assertEqual(status, 400, shot)

    def test_stream_settings_checked_before_ssh(self):
        for query in ("h=480", "fps=24", "h=abc", "h=1080&fps=120"):
            status, _, _ = self.request("GET", f"/api/stream?{query}", headers={"X-Frame-UI": "1"})
            self.assertEqual(status, 400, query)

    def test_bad_bodies(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request("POST", "/api/launch", body=b"{not json", headers={"X-Frame-UI": "1"})
        self.assertEqual(conn.getresponse().status, 400)
        conn.close()
        status, _ = self.post("/api/launch", ["not", "an", "object"])
        self.assertEqual(status, 400)

    def test_title_upload_is_inspected_then_discarded(self):
        # A zip holding a Windows x86-64 program: inspected locally, no SSH until install.
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("Tiny Game/Tiny Game.exe",
                       b"MZ" + b"\0" * 0x3A + struct.pack("<I", 0x40) + b"PE\0\0" + struct.pack("<HHIIIHH", 0x8664, 1, 0, 0, 0, 0xF0, 0x22))
        status, _, payload = self.request("POST", "/api/upload", buf.getvalue(),
                                          {"X-Frame-UI": "1", "X-Mode": "title", "X-Filename": quote("Tiny Game-win64.zip")})
        r = json.loads(payload)
        self.assertEqual(status, 200, r)
        self.assertEqual((r["plan"]["id"], r["plan"]["target"], r["plan"]["runtime"]),
                         ("Tiny_Game", "Tiny Game.exe", "proton-experimental"))
        self.assertNotIn("root", r["plan"])
        self.assertEqual(self.post("/api/titles", {"action": "discard", "token": r["token"]})[0], 200)
        self.assertEqual(self.post("/api/titles", {"action": "install", "token": r["token"]})[0], 400)

    def test_title_input_validation(self):
        status, _, _ = self.request("POST", "/api/upload", b"not a zip",
                                    {"X-Frame-UI": "1", "X-Mode": "title", "X-Filename": "x.zip"})
        self.assertEqual(status, 400)
        for body in ({"action": "inspect", "path": "relative/game.zip"},
                     {"action": "inspect", "path": "/nonexistent/frame-control/game.zip"},
                     {"action": "install", "token": "nope"},
                     {"action": "launch", "id": "x; rm -rf ~"},
                     {"action": "remove", "id": "../etc"},
                     {"action": "explode"}):
            status, payload = self.post("/api/titles", body)
            self.assertEqual(status, 400, f"{body} -> {payload}")
        self.assertEqual(self.request("GET", "/api/titles/job?token=nope", headers={"X-Frame-UI": "1"})[0], 404)
        self.assertEqual(self.request("POST", "/api/titles", {"action": "list"})[0], 403)

    def test_direct_local_transfer_is_desktop_only(self):
        status, payload = self.post("/api/transfer", {"action": "copy-local", "path": "/tmp/a.bin"})
        self.assertEqual(status, 403, payload)
        status, payload = self.post("/api/media", {"action": "copy-local", "path": "/tmp/a_SBS.mp4"})
        self.assertEqual(status, 403, payload)

    def test_job_cancel_validation(self):
        self.assertEqual(self.post("/api/job/cancel", {})[0], 400)
        self.assertEqual(self.post("/api/job/cancel", {"job": "missing-id"})[0], 404)

    def test_oversized_browser_upload_rejected_without_reading_body(self):
        status, _, payload = self.request("POST", "/api/upload", b"",
                                          {"X-Frame-UI": "1", "X-Filename": "large.bin",
                                           "Content-Length": str(27 * 1024 ** 3)})
        self.assertEqual(status, 413, payload)
        self.assertIn(b"limited to 8 GiB", payload)

    def test_web_install_needs_the_app_page(self):
        # A website can only open frame-control:// links; it can't call these itself.
        link = {"url": "https://cdn.example.com/game.apk"}
        self.assertEqual(self.request("POST", "/api/webinstall/check", link)[0], 403)
        self.assertEqual(self.request("POST", "/api/webinstall/start", {"id": "x"})[0], 403)
        status, _, _ = self.request("POST", "/api/webinstall/check", link,
                                    {"X-Frame-UI": "1", "Host": f"evil.example:{self.port}"})
        self.assertEqual(status, 403)

    def test_web_install_validation(self):
        for body in ({}, {"url": 5}, {"url": "http://cdn.example.com/game.apk"}, {"url": "https://10.0.0.2/game.apk"},
                     {"url": "https://u:p@example.com/game.apk"}, {"url": "https://example.com/"},
                     {"url": "https://1.1.1.1/game.sh"}, {"manifest": "file:///etc/passwd"},
                     {"manifest": "https://example.com/m.json", "url": "https://example.com/g.apk"}):
            status, payload = self.post("/api/webinstall/check", body)
            self.assertEqual(status, 400, f"{body} -> {payload}")
        # Only an id from /check starts an install, and only once.
        self.assertEqual(self.post("/api/webinstall/start", {"id": "made-up"})[0], 400)
        self.assertEqual(self.request("GET", "/api/webinstall/job?id=x", headers={"X-Frame-UI": "1"})[0], 404)
        self.assertEqual(self.post("/api/webinstall/cancel", {"job": "x"})[0], 404)

    def test_unreachable_frame_is_one_clear_offline_error(self):
        status, _, payload = self.request("GET", "/api/status", headers={"X-Frame-UI": "1"})
        body = json.loads(payload)
        self.assertEqual(status, 503, body)
        self.assertTrue(body["offline"])
        self.assertIn("Can't find the Frame", body["error"])
        self.assertIn("frame-control-test.invalid", body["detail"])  # ssh's own words stay available

    def test_flatpak_install_runs_as_a_job(self):
        status, started = self.post("/api/flatpak", {"id": "org.example.App", "action": "install"})
        self.assertEqual(status, 200, started)
        for _ in range(200):
            status, _, payload = self.request("GET", f"/api/job?id={started['job']}", headers={"X-Frame-UI": "1"})
            job = json.loads(payload)
            if job["done"]:
                break
            time.sleep(0.05)
        self.assertEqual(status, 200)
        self.assertTrue(job["done"])
        self.assertIn("Can't find the Frame", job["error"])
        self.assertEqual(self.request("GET", "/api/job?id=nope", headers={"X-Frame-UI": "1"})[0], 404)

    def test_android_install_checks_the_package_before_starting(self):
        status, body = self.post("/api/android", {"action": "install", "package": "org.example.not.in.catalogue"})
        self.assertNotEqual(status, 200, body)
        self.assertNotIn("job", body)

    def test_android_install_of_another_version_runs_as_a_job(self):
        pkg = "org.example.frame_control.not_in_any_repo"
        sys.path.insert(0, str(ROOT / "ui"))
        import frame_apk_versions
        # The job must fail on the cached lookup, before any download: nothing is cached for this package.
        self.assertEqual(frame_apk_versions._versions(pkg, cached_only=True)[0], [])
        status, started = self.post("/api/android", {"action": "install", "package": pkg,
                                                     "url": f"https://f-droid.org/repo/{pkg}_1.apk"})
        self.assertEqual(status, 200, started)
        for _ in range(200):
            job = json.loads(self.request("GET", f"/api/job?id={started['job']}", headers={"X-Frame-UI": "1"})[2])
            if job["done"]:
                break
            time.sleep(0.05)
        self.assertTrue(job["done"])
        self.assertIn("no longer available", job["error"])

    def test_unknown_routes(self):
        self.assertEqual(self.request("GET", "/nope")[0], 404)
        self.assertEqual(self.post("/api/nope", {})[0], 404)


class OneServer(unittest.TestCase):
    """Two servers for one user would each connect and edit headsets on their own."""

    def start(self, env):
        proc = subprocess.Popen([sys.executable, str(ROOT / "ui" / "server.py"), "--port", "0"], env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        self.addCleanup(lambda: (proc.terminate(), proc.wait(10), proc.stdout.close()))
        return proc

    def test_a_second_server_is_refused_until_the_first_exits(self):
        data = tempfile.mkdtemp(prefix="frame-one-server-")
        env = {**os.environ, "FRAME_CONTROL_DATA_DIR": data, "FRAME_ALIAS": "frame-control-test.invalid",
               "FRAME_CONTROL_SERVER_WAIT": "1"}
        first = self.start(env)
        self.assertIn("Frame Control on", first.stdout.readline())
        second = subprocess.run([sys.executable, str(ROOT / "ui" / "server.py"), "--port", "0"], env=env,
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(second.returncode, 1, second.stderr)
        self.assertIn("already running", second.stderr)
        first.terminate()
        first.wait(10)
        self.assertIn("Frame Control on", self.start(env).stdout.readline())

    def test_a_private_server_runs_alongside_but_cant_change_headsets(self):
        """The MCP adapter starts its own server (FRAME_PRIVATE_SSH=1) while the app runs."""
        data = tempfile.mkdtemp(prefix="frame-one-server-")
        env = {**os.environ, "FRAME_CONTROL_DATA_DIR": data, "FRAME_ALIAS": "frame-control-test.invalid",
               "FRAME_CONTROL_SERVER_WAIT": "1"}
        self.assertIn("Frame Control on", self.start(env).stdout.readline())
        private = self.start({**env, "FRAME_PRIVATE_SSH": "1"})
        line = private.stdout.readline()
        self.assertIn("Frame Control on", line)
        port = int(line.split("http://127.0.0.1:")[1].split()[0])
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        conn.request("POST", "/api/devices", body=json.dumps({"action": "use", "id": "x"}),
                     headers={"Content-Type": "application/json", "X-Frame-UI": "1", "Host": f"127.0.0.1:{port}"})
        r = conn.getresponse()
        self.assertEqual(r.status, 403, r.read())

    @unittest.skipIf(os.name == "nt", "no SIGTERM on Windows")
    def test_sigterm_while_the_app_holds_stdin_exits_cleanly(self):
        """The app keeps stdin open; a stop signal used to abort Python (SIGABRT) at exit,
        and later, now and then, crash it (SIGSEGV) while background threads were still
        loading TLS certificates. Run a few times: that crash came about 1 run in 100."""
        for attempt in range(5):
            with self.subTest(attempt=attempt):
                env = {**os.environ, "FRAME_CONTROL_DATA_DIR": tempfile.mkdtemp(prefix="frame-one-server-"),
                       "FRAME_ALIAS": "frame-control-test.invalid", "PYTHONFAULTHANDLER": "1"}
                proc = subprocess.Popen([sys.executable, str(ROOT / "ui" / "server.py"), "--port", "0", "--exit-on-eof"],
                                        env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.STDOUT, text=True)
                try:
                    self.assertIn("Frame Control on", proc.stdout.readline())
                    proc.terminate()
                    self.assertEqual(proc.wait(30), 0, proc.stdout.read())
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait()
                    proc.stdin.close()
                    proc.stdout.close()
                    shutil.rmtree(env["FRAME_CONTROL_DATA_DIR"], ignore_errors=True)

    def test_staging_folders_cleared_when_stopped_mid_transfer(self):
        """The server leaves without interpreter teardown, so TemporaryDirectory cleanup
        doesn't run for work still in progress: its own staging folders go on the way out,
        and a dead server's at the next start."""
        dead = subprocess.Popen([sys.executable, "-c", "pass"])
        dead.wait()
        home = tempfile.mkdtemp(prefix="frame-stop-home-")
        self.addCleanup(shutil.rmtree, home, ignore_errors=True)
        env = {**os.environ, "FRAME_CONTROL_DATA_DIR": os.path.join(home, "data"),
               "FRAME_ALIAS": "frame-control-test.invalid", "HOME": home, "XDG_CACHE_HOME": os.path.join(home, ".cache"),
               "LOCALAPPDATA": home, "APPDATA": home}
        index_dir = Path(subprocess.run(
            [sys.executable, "-c", "import sys; sys.path.insert(0, sys.argv[1]); import frame_host; "
                                   "print(frame_host.cache_dir('apk-sources'))", str(ROOT / "ui")],
            env=env, capture_output=True, text=True, check=True).stdout.strip())
        index_dir.mkdir(parents=True)
        tmp = Path(tempfile.gettempdir())

        def staged(folder, prefix, pid):
            d = Path(tempfile.mkdtemp(prefix=f"{prefix}{pid}-", dir=folder))
            self.addCleanup(shutil.rmtree, d, ignore_errors=True)
            (d / "app.apk").write_bytes(b"\0" * 4096)
            return d

        # Stopped as the app stops it: by closing stdin (the only way on Windows,
        # where terminate() is a hard kill) and, elsewhere, by SIGTERM too.
        for stop in ["stdin"] + (["sigterm", "stdin+late-sigterm"] if os.name != "nt" else []):
            with self.subTest(stop=stop):
                left_by_dead = [staged(tmp, "frame-vr-", dead.pid), staged(index_dir, ".download-", dead.pid)]
                command = [sys.executable, str(ROOT / "ui" / "server.py"), "--port", "0", "--exit-on-eof"]
                if stop == "stdin+late-sigterm":
                    # Deliver the app's second stop mechanism exactly as cleanup
                    # replaces the signal handler: the race observed on a real Mac.
                    wrapper = (
                        "import os, runpy, signal, sys; from pathlib import Path\n"
                        "original = signal.signal\n"
                        "def install(sig, handler):\n"
                        "    if sig == signal.SIGTERM and handler == signal.SIG_IGN:\n"
                        "        os.kill(os.getpid(), signal.SIGTERM)\n"
                        "    return original(sig, handler)\n"
                        "signal.signal = install\n"
                        "sys.argv = sys.argv[1:]\n"
                        "sys.path.insert(0, str(Path(sys.argv[0]).parent))\n"
                        "runpy.run_path(sys.argv[0], run_name='__main__')\n"
                    )
                    command = [sys.executable, "-c", wrapper, *command[1:]]
                proc = subprocess.Popen(command,
                                        env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.STDOUT, text=True)
                try:
                    self.assertIn("Frame Control on", proc.stdout.readline())
                    self.assertEqual([d for d in left_by_dead if d.exists()], [])
                    in_flight = [staged(tmp, "frame-vr-", proc.pid), staged(tmp, "frame-agent-", proc.pid),
                                 staged(index_dir, ".download-", proc.pid)]
                    if stop.startswith("stdin"):
                        proc.stdin.close()
                    else:
                        proc.terminate()
                    self.assertEqual(proc.wait(30), 0, proc.stdout.read())
                    self.assertEqual([d for d in in_flight if d.exists()], [])
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait()
                    proc.stdin.close()
                    proc.stdout.close()


class ArtworkSettings(unittest.TestCase):
    """The settings panel's endpoints, with and without the page's X-Frame-UI key."""

    def test_settings_need_and_accept_the_ui_key(self):
        with tempfile.TemporaryDirectory() as home:
            port = free_port()
            env = {**os.environ, "FRAME_ALIAS": "frame-control-test.invalid", "PYTHONDONTWRITEBYTECODE": "1",
                   "HOME": home, "APPDATA": home, "XDG_DATA_HOME": home}
            for name in ("STEAMGRIDDB_API_KEY", "FRAME_STEAMGRIDDB_API_KEY", "FRAME_UI_KEY"):
                env.pop(name, None)
            proc = subprocess.Popen([sys.executable, str(ROOT / "ui" / "server.py"), "--port", str(port)],
                                    env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                def request(method, path, body=None, headers=None):
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                    conn.request(method, path, body=json.dumps(body).encode() if body is not None else None,
                                 headers=headers or {})
                    r = conn.getresponse()
                    payload = r.read()
                    conn.close()
                    return r.status, payload
                for _ in range(100):
                    try:
                        if request("GET", "/")[0] == 200:
                            break
                    except OSError:
                        time.sleep(0.05)
                key = {"X-Frame-UI": "1", "Content-Type": "application/json"}
                self.assertEqual(request("GET", "/api/settings/artwork")[0], 403)
                # The missing-key guard runs before reading a body. Leaving an
                # unread body on Windows can reset this test connection before
                # http.client receives the 403 response.
                self.assertEqual(request("POST", "/api/settings/artwork")[0], 403)
                status, payload = request("GET", "/api/settings/artwork", headers=key)
                self.assertEqual((status, json.loads(payload)["steamgriddb_configured"]), (200, False))
                status, payload = request("POST", "/api/settings/artwork", {"steamgriddb_api_key": "abc_1"}, key)
                self.assertEqual((status, json.loads(payload)["steamgriddb_configured"]), (200, True))
                self.assertNotIn(b"abc_1", payload)
                status, payload = request("GET", "/api/settings/artwork", headers=key)
                self.assertTrue(json.loads(payload)["steamgriddb_configured"])
                self.assertEqual(request("POST", "/api/settings/artwork", {"steamgriddb_api_key": "a b"}, key)[0], 400)
            finally:
                proc.terminate()
                proc.wait(timeout=10)

    def test_panel_script_uses_the_keyed_api_helper(self):
        script = (ROOT / "ui" / "artwork-settings.js").read_text(encoding="utf-8")
        self.assertNotIn("fetch(", script)
        self.assertIn("api('/api/settings/artwork'", script)
        page = (ROOT / "ui" / "index.html").read_text(encoding="utf-8")
        self.assertLess(page.index("async function api("), page.index('<script src="/artwork-settings.js">'))


@unittest.skipUnless(shutil.which("node"), "needs node")
class PageScripts(unittest.TestCase):
    """A page's scripts share one global scope, where a later function declaration
    silently replaces an earlier one of the same name. Issue #68: the Devices page's
    renderDetail replaced the Android store's, so every app opened as an empty
    dialog (a bare horizontal line). Compiled together as one module, any top-level
    name declared twice is a SyntaxError; node's parser handles nested scopes,
    comments and strings."""

    PAGES = ("index.html", "assistant.html", "mac-view.html")

    @staticmethod
    def page_scripts(html):
        """A page's inline scripts, then its /*.js scripts, in one source."""
        import re
        parts = re.findall(r"<script>([\s\S]*?)</script>", html)
        parts += [(ROOT / "ui" / src).read_text(encoding="utf-8") for src in re.findall(r'<script src="/([\w.-]+\.js)">', html)]
        return "\n;\n".join(parts)

    @staticmethod
    def module_check(source):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "page.mjs"
            path.write_text(source, encoding="utf-8")
            r = subprocess.run(["node", "--check", str(path)], capture_output=True, text=True)
        return r.returncode, r.stderr

    def test_the_check_catches_top_level_duplicates_only(self):
        dup = "<script>function a() {}\nfunction a() {}</script>"
        across = "<script>function a() {}</script><p>x</p><script>  async function a() {}</script>"
        same_line = "<script>function a() {} function a() {}</script>"
        const_and_function = "<script>const a = 1, b = 2;\nfunction b() {}</script>"
        for html in (dup, across, same_line, const_and_function):
            rc, err = self.module_check(self.page_scripts(html))
            self.assertNotEqual(rc, 0, html)
            self.assertIn("has already been declared", err, html)
        nested = ("<script>function a() {}\nfunction f() { function a() {} if (1) { const a = 2; } }\n"
                  "// function a() {}\nconst s = `function a() {}`;</script>")
        self.assertEqual(self.module_check(self.page_scripts(nested)), (0, ""))

    def test_no_top_level_name_is_declared_twice(self):
        for name in self.PAGES:
            source = self.page_scripts((ROOT / "ui" / name).read_text(encoding="utf-8"))
            self.assertIn("function", source, name)
            rc, err = self.module_check(source)
            self.assertEqual(rc, 0, f"{name}: {err}")

    def test_store_app_page_renders(self):
        """tests/page/store_detail.mjs runs the real store functions from index.html."""
        r = subprocess.run(["node", str(ROOT / "tests" / "page" / "store_detail.mjs")], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_meta_library_rows_render(self):
        """tests/page/meta_rows.mjs runs the real Meta library row rendering from index.html."""
        r = subprocess.run(["node", str(ROOT / "tests" / "page" / "meta_rows.mjs")], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_large_local_file_uses_direct_copy(self):
        r = subprocess.run(["node", str(ROOT / "tests" / "page" / "large_transfer.mjs")], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)


@unittest.skipIf(os.name == "nt", "runs on the Frame (Linux); local-bin/ssh is a POSIX shell script")
class LocalMode(unittest.TestCase):
    """FRAME_LOCAL=1, as the iPhone app starts the server on the Frame: its own key
    guards /api/, and ssh goes to ui/local-bin/ssh, which runs commands here."""

    KEY = "0123456789abcdef0123456789abcdef"

    @classmethod
    def setUpClass(cls):
        env = {**os.environ, "FRAME_LOCAL": "1", "FRAME_UI_KEY": cls.KEY, "FRAME_DEVICE": "iPhone",
               "PYTHONDONTWRITEBYTECODE": "1"}
        cls.log = tempfile.TemporaryFile()
        cls.proc = subprocess.Popen([sys.executable, str(ROOT / "ui" / "server.py"), "--port", "0", "--exit-on-eof"],
                                    env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=cls.log, text=True)
        line = cls.proc.stdout.readline()
        cls.port = int(line.split("127.0.0.1:")[1].split()[0])  # --port 0: the server prints the port it took

    @classmethod
    def tearDownClass(cls):
        cls.proc.stdin.close()  # --exit-on-eof: the phone disconnecting
        cls.proc.wait(timeout=15)
        cls.proc.stdout.close()
        cls.log.close()

    def request(self, method, path, body=None, key=KEY):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        conn.request(method, path, body=json.dumps(body).encode() if body is not None else None,
                     headers={"X-Frame-UI": key, "Content-Type": "application/json"})
        r = conn.getresponse()
        data = json.loads(r.read() or b"{}")
        conn.close()
        return r.status, data

    def test_needs_the_session_key(self):
        self.assertEqual(self.request("GET", "/api/host", key="1")[0], 403)
        self.assertEqual(self.request("GET", "/api/host", key="")[0], 403)
        status, host = self.request("GET", "/api/host")
        self.assertEqual(status, 200)
        self.assertEqual(host, {"os": "SteamOS", "fileManager": None, "computer": "iPhone", "mobile": True})

    def test_commands_run_locally(self):
        # frame_titles lists ~/devkit-game here; with nothing there, the list is empty rather than an ssh error.
        status, body = self.request("GET", "/api/titles")
        self.assertEqual(status, 200, body)
        self.assertIsInstance(body["titles"], list)

    def test_recordings_are_for_a_computer(self):
        for method, path, body in (("GET", "/api/record", None), ("GET", "/api/clips", None),
                                   ("POST", "/api/record", {"action": "start"}),
                                   ("POST", "/api/clips/export", {"id": "1/video/bg_620_20261020_201950"})):
            status, payload = self.request(method, path, body)
            self.assertEqual(status, 400, (path, payload))
            self.assertIn("computer", payload["error"])

    def test_open_is_for_the_app_and_power_needs_a_password(self):
        self.assertEqual(self.request("POST", "/api/open", {"what": "terminal"})[0], 400)
        status, body = self.request("POST", "/api/open", {"what": "reboot"})
        self.assertEqual(status, 400)
        self.assertIn("password", body["error"])
        self.assertEqual(self.request("POST", "/api/open", {"what": "reboot", "password": "a\nb"})[0], 400)


class UnreachableMessages(unittest.TestCase):
    """Only ssh's own connection failures are reworded; other errors keep their text."""

    @classmethod
    def setUpClass(cls):
        sys.path.insert(0, str(ROOT / "ui"))
        import server
        cls.server = server

    def test_ssh_connection_failures(self):
        cases = {
            "ssh: Could not resolve hostname frame: nodename nor servname provided": "Can't find",
            "ssh: connect to host frame.local port 22: Operation timed out": "isn't answering",
            "ssh: connect to host 192.168.1.9 port 22: Host is down": "isn't answering",
            "ssh: connect to host 192.168.1.9 port 22: No route to host": "isn't answering",
            "ssh: connect to host 192.168.1.9 port 22: Connection refused": "refused",
            "steamos@192.168.1.9: Permission denied (publickey,password).": "SSH key",
            "Host key verification failed.": "identity has changed",
            "@@@@\n@    WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED!     @\nHost key verification failed.":
                "Check the new key on the Devices tab",
            "No ED25519 host key is known for frame-control-f7b4e9ac and you have requested strict checking.\n"
            "Host key verification failed.": "isn't saved yet",
            "kex_exchange_identification: read: Connection reset by peer": "dropped",
            "Connection to <ip> closed by remote host.": "dropped",
            "close - IO is still pending on closed socket. read:1, write:0, io:0000": "dropped",
            "ssh_dispatch_run_fatal: Connection to 192.168.1.9 port 22: Connection aborted": "dropped",
            "Received disconnect from 192.168.1.9 port 22:11: Disconnected by application\r\n"
            "Disconnected from 192.168.1.9 port 22": "dropped",
            "Timed out talking to frame": "too long",
        }
        for raw, words in cases.items():
            body, status = self.server.error_body(raw)
            self.assertEqual(status, 503, raw)
            self.assertIn(words, body["error"], raw)
            self.assertTrue(body["offline"])

    def test_transport_fatal_is_a_link_failure_the_status_poll_does_not_report(self):
        # 0.4.61 on Windows: "ssh_dispatch_run_fatal: Connection to <ip> port 22: Connection aborted" from the
        # comfort status poll arrived as an error report (category other); the poll ignores link failures.
        import frame_host
        import frame_telemetry
        from unittest import mock
        s = self.server
        stderr = "ssh_dispatch_run_fatal: Connection to 192.168.1.9 port 22: Connection aborted\r\n"
        self.assertTrue(frame_host.ssh_link_failed(255, stderr))
        self.assertFalse(frame_host.ssh_link_failed(1, stderr))  # a remote command's own exit status
        failed = subprocess.CompletedProcess(["ssh"], 255, "", stderr)
        body = b'{"action": "status"}'
        handler = s.Handler.__new__(s.Handler)
        handler.path, handler.rfile = "/api/comfort", io.BytesIO(body)
        handler.headers = {"Content-Length": str(len(body)), "Content-Type": "application/json"}
        sent = []
        with mock.patch.object(frame_host, "run_ssh", return_value=failed), \
                mock.patch.object(s.Handler, "local_request", return_value=True), \
                mock.patch.object(frame_telemetry, "diagnostic") as diagnostic, \
                mock.patch.object(s.Handler, "send_error_json", lambda self, m, st, *a: sent.append(m)), \
                mock.patch.object(s.Handler, "send_json", lambda self, d, *a: sent.append(d)):
            handler.do_POST()
        diagnostic.assert_not_called()
        self.assertIn("ssh_dispatch_run_fatal", sent[0])

    def test_windows_dropped_session_exit_status_is_a_link_failure(self):
        # Seen from Windows OpenSSH 9.5 (windows-latest): a session the server drops exits 4294967295
        # (ssh's -1, which Unix truncates to 255), so "closed by remote host" was never marked there.
        import frame_host
        windows_drop = "Warning: Permanently added '[127.0.0.1]:52803' (ED25519) to the list of known hosts.\r\n" \
                       "Connection to 127.0.0.1 closed by remote host.\r\n"
        for rc in (255, 4294967295, -1):
            self.assertTrue(frame_host.ssh_link_failed(rc, windows_drop), rc)
        self.assertFalse(frame_host.ssh_link_failed(1, windows_drop))
        sshd_quit = ("Received disconnect from 127.0.0.1 port 52831:11: Disconnected by application\r\n"
                     "Disconnected from 127.0.0.1 port 52831\r\n")
        self.assertTrue(frame_host.ssh_link_failed(255, sshd_quit))
        refused = "Received disconnect from 10.0.0.5 port 22:2: Too many authentication failures\r\n"
        self.assertTrue(frame_host.ssh_link_failed(255, refused))  # no command ran either way
        self.assertEqual(self.server.error_body(refused.strip()), ({"error": refused.strip()}, None))

    def test_other_errors_pass_through(self):
        for raw in ("bad Flatpak app ID", "error: No remote refs found for 'org.example.App'",
                    "cp: cannot open 'x': Permission denied", "timed out waiting for Steam"):
            self.assertEqual(self.server.error_body(raw), ({"error": raw}, None), raw)


class ClipboardDesktopClosed(unittest.TestCase):
    """The headset's desktop being closed is the person's to fix: a 409, not a 5xx fault for telemetry."""

    @classmethod
    def setUpClass(cls):
        sys.path.insert(0, str(ROOT / "ui"))
        import server
        cls.server = server

    def paste_failing_with(self, message):
        s = self.server
        saved = s.ssh

        def fake_ssh(remote, **kw):
            raise s.Failure(message)
        s.ssh = fake_ssh
        try:
            s.clipboard({"text": "hello"})
        finally:
            s.ssh = saved

    def test_desktop_closed_is_a_409(self):
        with self.assertRaises(self.server.Failure) as cm:
            self.paste_failing_with("The headset's desktop isn't open (plasmashell is not running). "
                                    "Open the desktop in the headset, then try again.")
        self.assertEqual(cm.exception.status, 409)
        self.assertIn("Open the desktop", str(cm.exception))
        # Older wording (scripts/paste-to-frame.sh) is recognised too.
        with self.assertRaises(self.server.Failure) as cm:
            self.paste_failing_with("plasmashell is not running: open the desktop in the headset first.")
        self.assertEqual(cm.exception.status, 409)

    def test_other_failures_stay_faults(self):
        with self.assertRaises(self.server.Failure) as cm:
            self.paste_failing_with("Klipper call failed (bus: none)")
        self.assertEqual(cm.exception.status, 502)

    def test_paste_script_says_it(self):
        self.assertIn(self.server.DESKTOP_CLOSED, self.server.PASTE)


class StatusProbe(unittest.TestCase):
    # frame_status.py only ever runs on the Frame (Linux); it needs os.statvfs.
    @unittest.skipIf(os.name == "nt", "Frame-side script; POSIX only")
    def test_runs_off_device_and_prints_one_json_object(self):
        # The probe runs on the Frame; elsewhere every field must degrade to null/empty.
        out = subprocess.run([sys.executable, str(ROOT / "ui" / "frame_status.py")],
                             capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        data = json.loads(out.stdout)
        for key in ("hostname", "battery", "disk", "services", "games", "flatpaks"):
            self.assertIn(key, data)


class ServerHardeningTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        sys.path.insert(0, str(ROOT / "ui"))
        import server
        cls.server = server

    def test_trailing_newlines_rejected_across_validators(self):
        from unittest.mock import patch
        s = self.server
        calls = [
            ("launch", lambda: s.launch({"appid": "620\n"})),
            ("force_quit", lambda: s.force_quit({"action": "quit", "appid": "620\n"})),
            ("steam", lambda: s.steam({"action": "store", "appid": "620\n"})),
            ("mods", lambda: s.mods({"action": "status", "appid": "620\n"})),
            ("panel_window", lambda: s.panel_target({"window": ["123\n"], "display": [":1"]})),
            ("panel_display", lambda: s.panel_target({"window": ["123"], "display": [":1\n"]})),
            ("touch_display", lambda: s.touch_event({"window": 123, "display": ":1\n", "button": "left"})),
            ("flatpak", lambda: s.flatpak({"id": "org.example.App\n", "action": "install"})),
            ("apk_versions", lambda: s.apk_versions("package=org.example.app%0A")),
            ("quest_serial", lambda: s.quest_serial("ABC123\n")),
            ("quest_pkg", lambda: s.quest({"action": "import", "package": "org.example.app\n"})),
            ("meta_app", lambda: s.meta({"action": "install", "app": "12345\n"})),
            ("meta_pkg", lambda: s.meta({"action": "test", "package": "org.example.app\n"})),
            ("titles_id", lambda: s.titles({"action": "launch", "id": "MyGame\n"})),
        ]
        with patch.object(s, "ssh", side_effect=AssertionError("ssh called")), \
                patch.object(s, "steam_frame", side_effect=AssertionError("steam_frame called")), \
                patch.object(s, "running_frame", side_effect=AssertionError("running_frame called")), \
                patch.object(s, "start_job", side_effect=AssertionError("start_job called")), \
                patch.object(s, "queue_job", side_effect=AssertionError("queue_job called")), \
                patch.object(s.frame_apk_versions, "alternatives", side_effect=AssertionError("alternatives called")), \
                patch.object(s.frame_titles, "launch", side_effect=AssertionError("titles.launch called")):
            for label, fn in calls:
                with self.subTest(label=label):
                    with self.assertRaises(s.Failure) as caught:
                        fn()
                    self.assertEqual(caught.exception.status, 400)

    def test_upload_rejects_backslashes_and_control_chars_in_filename(self):
        from unittest.mock import patch
        s = self.server
        for bad in ("a\\evil.bin", "..\\evil.bin", "bad%00.bin", "bad%0A.bin", "bad%7F.bin"):
            with self.subTest(bad=bad):
                h = object.__new__(s.Handler)
                h.headers = {"X-Filename": bad, "X-Mode": "push", "Content-Length": "4"}
                h.rfile = io.BytesIO(b"data")
                with patch.object(s, "push_file", side_effect=AssertionError("push_file called")):
                    with self.assertRaises(s.Failure) as caught:
                        h.upload()
                self.assertEqual(caught.exception.status, 400)

    def test_parse_display_non_finite_font_and_macview_bool_dimensions(self):
        s = self.server
        for raw in ("NaN", "inf", "-inf"):
            with self.subTest(raw=raw):
                self.assertIsNone(s.parse_display(f"@@font\n{raw}\n")["fontScale"])
        for payload in ({"action": "show", "src": "0", "w": True}, {"action": "show", "src": "0", "h": False}):
            with self.subTest(payload=payload):
                with self.assertRaises(s.Failure) as caught:
                    s.macview_action(payload)
                self.assertEqual(caught.exception.status, 400)

    def test_ssh_and_helper_reads_use_utf8_encoding(self):
        from unittest.mock import patch
        s = self.server
        seen = {}

        def fake_run_ssh(cmd, **kwargs):
            seen.update(kwargs)
            return subprocess.CompletedProcess(cmd, 0, stdout='{"ok": true}', stderr="")

        with patch.object(s, "ensure_master"), patch.object(s.frame_host, "run_ssh", side_effect=fake_run_ssh):
            self.assertEqual(s.ssh("echo ok"), '{"ok": true}')
        self.assertEqual(seen.get("encoding"), "utf-8")
        self.assertEqual(seen.get("errors"), "replace")

        encodings = []
        real_read_text = Path.read_text

        def tracked_read_text(path_obj, *args, **kwargs):
            if path_obj.name in ("frame_status.py", "frame_touch.py"):
                enc = args[0] if args else kwargs.get("encoding")
                encodings.append((path_obj.name, enc))
            return real_read_text(path_obj, *args, **kwargs)

        with patch.object(Path, "read_text", tracked_read_text), \
                patch.object(s, "ssh", return_value="{}"):
            s.status({})
            s.panels()
        self.assertEqual(encodings, [("frame_status.py", "utf-8"), ("frame_touch.py", "utf-8")])

    def test_ascii_only_appid_shot_id_and_capture_path(self):
        from unittest.mock import patch
        s = self.server
        self.assertIsNone(s.APPID.fullmatch("١٢٣"))
        self.assertIsNone(s.SHOT_ID.fullmatch("١/٢/٢٠٢٦١٠٢٠١٢٠٠٠٠_١.png"))
        with patch.object(s, "ssh", return_value='{"path": "/tmp/frame-vrcap/shot-١٢٣-vr.png"}\n'):
            with self.assertRaises(s.Failure):
                s._headset_view()

    def test_queue_job_resets_worker_flag_if_thread_start_fails(self):
        import threading
        from unittest.mock import patch
        s = self.server
        with s._jobs_lock:
            saved_queue = list(s._queue)
            saved_state = dict(s._queue_state)
            s._queue.clear()
            s._queue_state.update(worker=False, running=None)
        try:
            with patch.object(threading.Thread, "start", side_effect=RuntimeError("no thread")):
                with self.assertRaises(RuntimeError):
                    s.queue_job("Install App", lambda: {"message": "ok"})
            with s._jobs_lock:
                self.assertFalse(s._queue_state["worker"])
                self.assertEqual(s._queue, [])
            done = threading.Event()
            queued = s.queue_job("Install App", lambda: done.set() or {"message": "ok"})
            self.assertTrue(done.wait(3), "subsequent queued job never started after start failure")
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                with s._jobs_lock:
                    if s._jobs.get(queued["job"], {}).get("done") and not s._queue_state["worker"]:
                        break
                time.sleep(0.01)
        finally:
            with s._jobs_lock:
                s._queue[:] = saved_queue
                s._queue_state.update(saved_state)

    def test_status_and_comfort_wrap_malformed_remote_json_as_failure(self):
        from unittest.mock import patch
        s = self.server
        for bad in ("not-json", "[]", "null"):
            with self.subTest(bad=bad), patch.object(s, "ssh", return_value=bad):
                with self.assertRaises(s.Failure):
                    s.status({})
                with self.assertRaises(s.Failure):
                    s.comfort({"action": "status"})

    def test_framey_check_action_rejects_bool_and_non_finite_started(self):
        from unittest.mock import patch
        s = self.server
        for raw in ('{"nonce": "n", "started": true}', '{"nonce": "n", "started": NaN}'):
            with self.subTest(raw=raw), tempfile.TemporaryDirectory() as tmp:
                home = Path(tmp)
                p = home / ".local/share/frame-control/headset/worn-check.json"
                p.parent.mkdir(parents=True)
                p.write_text(raw, encoding="utf-8")
                with patch.object(s, "HEADSET_RUNTIME", True), \
                        patch.object(Path, "home", return_value=home), \
                        patch.object(s.time, "time", return_value=10.0):
                    with self.assertRaises(s.Failure) as caught:
                        s.framey_check_action({"kind": "input"})
                    self.assertEqual(caught.exception.status, 409)

    def test_list_shots_rejects_unicode_size_and_non_finite_mtime(self):
        from unittest.mock import patch
        s = self.server
        lines = "\n".join([
            "1/760/remote/620/screenshots/20261020120000_1.png\t١٢٣\t1000.0",
            "1/760/remote/620/screenshots/20261020120001_1.png\t123\tnan",
            "1/760/remote/620/screenshots/20261020120002_1.png\t123\tinf",
            "1/760/remote/620/screenshots/20261020120003_1.png\t123\t1000.0",
        ])
        with patch.object(s, "ssh", return_value=lines), \
                patch.object(s, "agent_target", return_value={"id": "frame-a"}):
            got = s.list_shots()
        self.assertEqual([x["id"] for x in got["shots"]], ["1/620/20261020120003_1.png"])

    def test_endpoints_and_input_hardening(self):
        from unittest.mock import Mock, patch
        s = self.server

        # 1. steam_frame, vr, and panels wrap malformed/non-dict remote JSON as Failure (502)
        for bad in ("not-json", "[]", "null"):
            with self.subTest(remote_json=bad), patch.object(s, "ssh", return_value=bad):
                with self.assertRaises(s.Failure) as e1:
                    s.steam_frame("list")
                self.assertEqual(e1.exception.status, 502)
                with self.assertRaises(s.Failure) as e2:
                    s.vr({"action": "hud-stop"})
                self.assertEqual(e2.exception.status, 502)
                with self.assertRaises(s.Failure) as e3:
                    s.panels()
                self.assertEqual(e3.exception.status, 502)

        # 2. _headset_record_run wraps TimeoutExpired/OSError as ClipError and passes UTF-8 replace
        with patch.object(s.subprocess, "run", side_effect=s.subprocess.TimeoutExpired("bash", 1)):
            with self.assertRaises(s.frame_clips.ClipError):
                s._headset_record_run("true", 1)

        # 3. input_event, touch_event, and num_value reject non-finite floats (Inf/-Inf)
        for val in (float("inf"), float("-inf"), float("nan")):
            with self.subTest(val=val):
                with self.assertRaises(s.Failure):
                    s.input_event({"dx": val})
                with self.assertRaises(s.Failure):
                    s.touch_event({"dx": val})
                with self.assertRaises(s.Failure):
                    s.touch_event({"scroll": [val, 0]})

        # 4. PANEL_WINDOW and PANEL_DISPLAY reject non-ASCII Unicode digits
        self.assertIsNone(s.PANEL_WINDOW.fullmatch("١٢٣"))
        self.assertIsNone(s.PANEL_DISPLAY.fullmatch(":١"))

        # 5. InputAgent.close and TouchAgent.close tolerate OSError on terminate()
        dead_proc = Mock()
        dead_proc.terminate.side_effect = ProcessLookupError("already exited")
        dead_proc.stdin.close.side_effect = OSError("broken pipe")
        s.InputAgent(packages=[]).close(dead_proc)
        s.TouchAgent().close(dead_proc)

        # 6. power() rejects CR in password and wraps OSError as Failure
        with self.assertRaises(s.Failure) as pe:
            s.power("suspend", "secret\r")
        self.assertEqual(pe.exception.status, 400)
        with patch.object(s.subprocess, "run", side_effect=FileNotFoundError("no sudo")):
            with self.assertRaises(s.Failure):
                s.power("suspend", "secret")

        # 7. android_backup and titles reject NUL bytes cleanly with Failure (400), not ValueError
        with self.assertRaises(s.Failure) as ab_err:
            s.android_backup({"action": "begin", "paths": ["/tmp/bad\x00path"]})
        self.assertEqual(ab_err.exception.status, 400)
        with self.assertRaises(s.Failure) as ti_err:
            s.titles({"action": "inspect", "path": "/tmp/bad\x00path"})
        self.assertEqual(ti_err.exception.status, 400)

        # 8. titles(action="install") cleans up staged entry and job slot if ensure_master() fails
        with tempfile.TemporaryDirectory() as tmp:
            stage_dir = Path(tmp) / "staged"
            stage_dir.mkdir()
            (stage_dir / "game.zip").write_bytes(b"zip")
            token = "tok-cleanup-test"
            entry = {"plan": {"source": "game.zip"}, "dir": str(stage_dir), "time": s.time.time(), "device": None}
            with s._titles_lock:
                s._staged[token] = entry
            try:
                with patch.object(s, "LINK", None), \
                        patch.object(s.frame_titles, "discard") as discard_mock, \
                        patch.object(s, "ensure_master", side_effect=s.Failure("offline")):
                    with self.assertRaises(s.Failure):
                        s.titles({"action": "install", "token": token})
                discard_mock.assert_called_once_with(entry["plan"])
                self.assertFalse(stage_dir.exists(), "staged temp dir must be removed on install startup failure")
                with s._titles_lock:
                    self.assertNotIn(token, s._title_jobs, "orphaned job entry must be removed on startup failure")
            finally:
                with s._titles_lock:
                    s._staged.pop(token, None)
                    s._title_jobs.pop(token, None)

    def test_server_adb_webinstall_media_panels_macview_and_transfer_hardening(self):
        from unittest.mock import Mock, patch
        s = self.server

        # 1. SIZE_RE, parse_display, lepton_ports, and _sweep_one reject non-ASCII Unicode digits
        self.assertIsNone(s.SIZE_RE.fullmatch("١٢٨٠x٧٢٠"))
        parsed = s.parse_display("@@density\nPhysical density: ²⁴⁰\nOverride density: ³²⁰\n")
        self.assertIsNone(parsed["physicalDensity"])
        self.assertIsNone(parsed["overrideDensity"])
        with patch.object(s, "ssh", return_value="LISTEN 0 128 127.0.0.1:٥٥٥٥ 0.0.0.0:*\n@@podman\nctr ٥٥٥٥\n@@meta\n"):
            ports, containers, _ = s.lepton_ports()
        self.assertEqual(ports, [])
        self.assertEqual(containers, {})
        # _sweep_one ignores directory with non-ASCII digits instead of crashing int()
        with tempfile.TemporaryDirectory() as tmp:
            bad_dir = Path(tmp) / "frame-webinstall-²³-abc"
            bad_dir.mkdir()
            s._sweep_one("frame-webinstall-", bad_dir, own=False)
            self.assertTrue(bad_dir.exists())

        # 2. adb() wraps OSError as Failure
        with patch.object(s.subprocess, "run", side_effect=FileNotFoundError("no adb")):
            with self.assertRaises(s.Failure):
                s.adb("/missing/adb", "devices")

        # 3. AdbTunnel._stop_ssh tolerates TimeoutExpired after kill and OSError on stderr.close
        tunnel = object.__new__(s.AdbTunnel)
        proc = Mock()
        proc.poll.return_value = None
        proc.wait.side_effect = [s.subprocess.TimeoutExpired("ssh", 5), s.subprocess.TimeoutExpired("ssh", 5)]
        proc.stderr.close.side_effect = OSError("already closed")
        tunnel.proc = proc
        tunnel._stop_ssh()
        proc.kill.assert_called_once()

        # 4. webinstall_start rolls back _web_jobs and _web_workers if worker.start() raises
        fake_worker = Mock()
        fake_worker.start.side_effect = RuntimeError("can't start new thread")
        plan = {"name": "App", "size": 10, "url": "https://example.invalid/a.apk", "exe": None, "kind": "apk"}
        with s._web_lock:
            saved_plans, saved_jobs = dict(s._web_plans), dict(s._web_jobs)
            saved_workers, saved_closing = set(s._web_workers), s._web_closing
            s._web_plans.clear()
            s._web_jobs.clear()
            s._web_workers.clear()
            s._web_closing = False
            s._web_plans["p1"] = plan
        try:
            with patch.object(s, "busy_thread", return_value=fake_worker):
                with self.assertRaises(RuntimeError):
                    s.webinstall_start({"id": "p1"})
            with s._web_lock:
                self.assertEqual(s._web_jobs, {}, "failed start must not leave a stuck job blocking future web installs")
                self.assertEqual(s._web_workers, set(), "failed start must not leave an unstarted thread in _web_workers")
        finally:
            with s._web_lock:
                s._web_plans.clear(); s._web_plans.update(saved_plans)
                s._web_jobs.clear(); s._web_jobs.update(saved_jobs)
                s._web_workers.clear(); s._web_workers.update(saved_workers)
                s._web_closing = saved_closing

        # 5. panels_action and media wrap malformed/non-dict remote JSON as Failure (502)
        for bad in ("not-json", "[]", "null"):
            with self.subTest(bad=bad), patch.object(s, "ssh", return_value=bad):
                with self.assertRaises(s.Failure) as e1:
                    s.panels_action({"action": "list"})
                self.assertEqual(e1.exception.status, 502)
                with self.assertRaises(s.Failure) as e2:
                    s.media({"action": "list"})
                self.assertEqual(e2.exception.status, 502)

        # 6. media layout and backup kinds reject unhashable values cleanly with Failure (400)
        with self.assertRaises(s.Failure) as me:
            s.media({"action": "play", "id": "a" * 32 + "/video.mp4", "layout": ["bad"]})
        self.assertEqual(me.exception.status, 400)
        with patch.object(s, "LOCAL", False):
            with self.assertRaises(s.Failure) as be:
                s.backup_action({"action": "backup", "kinds": [["bad"]]})
            self.assertEqual(be.exception.status, 400)

        # 7. macview_action rejects non-int/non-finite w/h with Failure (400)
        with patch.object(s, "LOCAL", False):
            for bad_w in ("abc", float("inf"), ["1920"]):
                with self.subTest(bad_w=bad_w), self.assertRaises(s.Failure) as mve:
                    s.macview_action({"action": "show", "src": "display:1", "w": bad_w, "h": 1080})
                self.assertEqual(mve.exception.status, 400)

        # 8. transfer_local rejects NUL bytes in path cleanly with Failure (400)
        with patch.dict(s.os.environ, {"FRAME_CONTROL_APP": "1"}):
            with self.assertRaises(s.Failure) as te:
                s.transfer_local({"action": "copy-local", "path": "/tmp/bad\x00file.bin"})
            self.assertEqual(te.exception.status, 400)

        # 9. cancel_job rejects non-cancellable and already-finished jobs with 409
        started = s.start_job("Non-cancellable", lambda: {"message": "ok"})
        with self.assertRaises(s.Failure) as ce:
            s.cancel_job({"job": started["job"]})
        self.assertEqual(ce.exception.status, 409)

    def test_open_setup_uses_frame_connect_on_macos(self):
        from unittest.mock import patch
        s = self.server
        seen = []
        with patch.object(s.frame_host, "MAC", True), \
             patch.object(s, "terminal", side_effect=lambda argv: seen.append(argv) or "Terminal"):
            where = s.open_setup("frame-2", "192.168.1.50")
        self.assertEqual(where, "Terminal")
        self.assertEqual(len(seen), 1)
        argv = seen[0]
        self.assertEqual(argv[0], s.sys.executable)
        self.assertIn(str(s.HERE / "frame_connect.py"), argv)
        self.assertIn("--alias", argv)
        self.assertEqual(argv[argv.index("--alias") + 1], "frame-2")
        self.assertEqual(argv[-1], "192.168.1.50")
        self.assertFalse(any("connect.sh" in part for part in argv))


if __name__ == "__main__":
    unittest.main()
