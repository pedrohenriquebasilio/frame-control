"""Large desktop file copies use async background jobs with progress, cancellation, and atomic .part rename."""
import sandbox  # noqa: F401  (first: keeps tests off real data and services)
import http.client
import io
import json
import os
import queue
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ui"))
import server


def _wait_job(job_id, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        snap = server.job_status(f"id={job_id}")
        if snap["done"]:
            return snap
        time.sleep(0.02)
    raise AssertionError(f"job {job_id} did not finish within {timeout}s")


class FakeStreamProc:
    """Fake Popen for chunked SSH stdin streaming tests."""

    def __init__(self, argv, *, returncode=0, stderr_text="", on_write=None, fail_on_write=False,
                 stdin=None, stdout=None, stderr=None):
        self.argv = argv
        self._returncode = returncode
        self._stderr_text = stderr_text
        self._on_write = on_write
        self._fail_on_write = fail_on_write
        self._stderr = stderr
        self.terminated = False
        self.killed = False
        self.received = bytearray()
        self._done = threading.Event()
        self.returncode = None

        proc = self

        class _Stdin:
            def __init__(self):
                self.closed = False

            def write(self, data):
                if self.closed or proc.terminated or proc._fail_on_write:
                    raise BrokenPipeError("broken pipe")
                proc.received.extend(data)
                if proc._on_write:
                    proc._on_write(proc, data)
                return len(data)

            def close(self):
                if not self.closed:
                    self.closed = True
                    proc._finish()

        self.stdin = _Stdin()
        self.stdout = None

    def _finish(self):
        if self.returncode is None:
            if self._stderr is not None and self._stderr_text:
                self._stderr.write(self._stderr_text.encode("utf-8"))
                self._stderr.flush()
            self.returncode = -15 if self.terminated else self._returncode
            self._done.set()

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        if not self._done.wait(timeout=timeout):
            raise subprocess.TimeoutExpired(self.argv, timeout)
        return self.returncode

    def terminate(self):
        self.terminated = True
        self._finish()

    def kill(self):
        self.killed = True
        self._finish()


class FakeRsyncProc:
    """Fake Popen for rsync --info=progress2 streaming tests."""

    def __init__(self, argv, chunks, *, returncode=0, stderr_text="", stderr=None, gate=None):
        self.argv = argv
        self._returncode = returncode
        self._stderr_text = stderr_text
        self._stderr = stderr
        self._gate = gate
        self.terminated = False
        self.killed = False
        self.returncode = None
        self._done = threading.Event()
        r_fd, w_fd = os.pipe()
        self.stdout = os.fdopen(r_fd, "rb", buffering=0)
        self._w_fd = w_fd

        def produce():
            try:
                for chunk in chunks:
                    if self.terminated:
                        break
                    os.write(self._w_fd, chunk)
                    if self._gate is not None:
                        self._gate.wait(timeout=5)
                if self._stderr is not None and self._stderr_text:
                    self._stderr.write(self._stderr_text.encode("utf-8"))
                    self._stderr.flush()
            except OSError:
                pass
            finally:
                try:
                    os.close(self._w_fd)
                except OSError:
                    pass
                self.returncode = -15 if self.terminated else self._returncode
                self._done.set()

        threading.Thread(target=produce, daemon=True).start()

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        if not self._done.wait(timeout=timeout):
            raise subprocess.TimeoutExpired(self.argv, timeout)
        return self.returncode

    def terminate(self):
        self.terminated = True
        if self._gate is not None:
            self._gate.set()

    def kill(self):
        self.killed = True
        self.terminated = True
        if self._gate is not None:
            self._gate.set()


class LargeTransfer(unittest.TestCase):
    def test_desktop_http_copy_runs_as_async_job_and_stays_on_selected_headset(self):
        with tempfile.TemporaryDirectory() as tmp, server.LoopbackServer(("127.0.0.1", 0), server.Handler) as httpd:
            source = Path(tmp) / "usb-file.bin"
            source.write_bytes(b"a small stand-in for a large file")
            worker = threading.Thread(target=httpd.serve_forever, daemon=True)
            worker.start()
            link = mock.Mock()
            link.active_device.return_value = {"id": "frame-a"}
            body = json.dumps({"action": "copy-local", "path": str(source)})

            def request(method, path, payload=None, device=None):
                conn = http.client.HTTPConnection("127.0.0.1", httpd.server_port, timeout=5)
                try:
                    headers = {"X-Frame-UI": server.UI_KEY}
                    if device is not None:
                        headers["X-Frame-Device"] = device
                    if payload is not None:
                        headers["Content-Type"] = "application/json"
                    conn.request(method, path, payload, headers)
                    response = conn.getresponse()
                    return response.status, json.loads(response.read())
                finally:
                    conn.close()

            def fake_push(path, dest="Downloads/", *, report=None, cancel=None):
                report("Copying usb-file.bin", 50.0, bytes_sent=16, bytes_total=33)
                return f"Sent to ~/{dest}{path.source.name}"

            try:
                with mock.patch.dict(os.environ, {"FRAME_CONTROL_APP": "1"}), \
                     mock.patch.object(server, "LINK", link), \
                     mock.patch.object(server, "ensure_master"), \
                     mock.patch.object(server, "push_file", side_effect=fake_push) as push:
                    self.assertEqual(request("POST", "/api/transfer", body, device="frame-b")[0], 409)
                    push.assert_not_called()

                    status, started = request("POST", "/api/transfer", body, device="frame-a")
                    self.assertEqual(status, 200, started)
                    self.assertIn("job", started)
                    self.assertTrue(started.get("cancellable"))

                    deadline = time.monotonic() + 5
                    while time.monotonic() < deadline:
                        jstatus, snap = request("GET", f"/api/job?id={started['job']}")
                        self.assertEqual(jstatus, 200)
                        if snap["done"]:
                            break
                        time.sleep(0.02)
                    self.assertTrue(snap["done"])
                    self.assertIsNone(snap["error"])
                    self.assertEqual(snap["message"], "Sent to ~/Downloads/usb-file.bin")
                    push.assert_called_once()
                    self.assertEqual(push.call_args.args, (server.server_ssh.Download(source),))
            finally:
                httpd.shutdown()
                worker.join(timeout=5)

    def test_27_gib_local_file_reaches_direct_copy_job(self):
        source = Path(os.path.abspath("large-file.bin"))
        size = 27 * 1024 ** 3
        info = SimpleNamespace(st_mode=stat.S_IFREG | 0o644, st_size=size)
        with mock.patch.dict(os.environ, {"FRAME_CONTROL_APP": "1"}), \
             mock.patch.object(Path, "stat", return_value=info), \
             mock.patch.object(server, "ensure_master"), \
             mock.patch.object(server, "push_file", return_value="Sent large-file.bin to ~/Downloads/") as push:
            started = server.transfer_local({"action": "copy-local", "path": str(source)})
            self.assertIn("job", started)
            self.assertTrue(started["cancellable"])
            done = _wait_job(started["job"])
        self.assertEqual(done["message"], "Sent large-file.bin to ~/Downloads/")
        push.assert_called_once()
        self.assertEqual(push.call_args.args, (server.server_ssh.Download(source),))

    def test_direct_copy_validates_desktop_file_before_ssh(self):
        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch.dict(os.environ, {"FRAME_CONTROL_APP": "1"}), \
             mock.patch.object(server, "push_file") as push:
            empty = Path(tmp) / "empty.bin"
            empty.touch()
            hidden = Path(tmp) / ".hidden"
            hidden.write_bytes(b"x")
            for path in ("relative.bin", str(Path(tmp) / "missing.bin"), tmp,
                         str(empty), str(hidden)):
                with self.subTest(path=path), self.assertRaises(server.Failure):
                    server.transfer_local({"action": "copy-local", "path": path})
            for bad_name in ("bad\nname.bin", "bad\rname.bin", "bad\x1bname.bin",
                             "bad\x07name.bin", "bad\x7fname.bin"):
                with self.subTest(bad_name=bad_name), self.assertRaises(server.Failure) as ctx:
                    server.transfer_local({"action": "copy-local", "path": os.path.join(tmp, bad_name)})
                self.assertEqual(ctx.exception.status, 400)
        push.assert_not_called()

    def test_ssh_stream_reports_progress_verifies_size_and_renames_atomically(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "movie sample.bin"
            payload = b"0123456789abcdef" * 40
            source.write_bytes(payload)
            procs = []
            progress = []

            def fake_popen(argv, **kw):
                p = FakeStreamProc(argv, stderr=kw.get("stderr"))
                procs.append(p)
                return p

            with mock.patch.object(server.frame_host, "WINDOWS", True), \
                 mock.patch.object(server, "ssh", return_value=source.name + "\n") as publish, \
                 mock.patch.object(server, "_PUSH_STREAM_CHUNK", 128), \
                 mock.patch.object(server.subprocess, "Popen", side_effect=fake_popen):
                msg = server.push_file(
                    source,
                    report=lambda stage, pct=None, **extra: progress.append((stage, pct, extra)),
                )
            self.assertEqual(msg, "Sent to ~/Downloads/movie sample.bin")
            self.assertEqual(len(procs), 1)
            self.assertEqual(bytes(procs[0].received), payload)
            remote_cmd = procs[0].argv[-1]
            self.assertIn("cat > \"$part\"", remote_cmd)
            self.assertIn(f"-eq {len(payload)}", remote_cmd)
            self.assertIn('|| { echo "Incomplete copy: size mismatch" >&2; exit 1; }', remote_cmd)
            self.assertNotIn("mv -f", remote_cmd)
            self.assertIn(source.name, publish.call_args.args[0])
            self.assertIn("trap 'rm -f -- \"$part\"' EXIT", remote_cmd)
            self.assertIn("trap 'exit 129' HUP; trap 'exit 130' INT; trap 'exit 143' TERM", remote_cmd)
            self.assertEqual(progress[0][1], 0.0)
            self.assertEqual(progress[-1][1], 100.0)
            self.assertEqual(progress[-1][2]["bytes_sent"], len(payload))
            self.assertEqual(progress[-1][2]["bytes_total"], len(payload))

    def test_windows_copy_retries_one_dropped_ssh_stream(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "file.bin"
            source.write_bytes(b"payload")
            attempts = []
            events = []
            link = mock.Mock(gen=3)
            link.lost.side_effect = lambda *a, **kw: events.append("lost")

            def fake_ensure():
                events.append("ensure_master")

            def fake_ssh(cmd, **kw):
                events.append(("ssh", cmd))
                return source.name + "\n" if 'size mismatch' in cmd else ""

            def fake_popen(argv, **kw):
                n = len(attempts)
                events.append(f"popen:{n}")
                p = FakeStreamProc(
                    argv,
                    returncode=1 if n == 0 else 0,
                    stderr_text=("client_loop: send disconnect: Connection reset\n" if n == 0 else ""),
                    fail_on_write=(n == 0),
                    stderr=kw.get("stderr"),
                )
                attempts.append(p)
                return p

            with mock.patch.object(server.frame_host, "WINDOWS", True), \
                 mock.patch.object(server, "LINK", link), \
                 mock.patch.object(server, "ensure_master", side_effect=fake_ensure), \
                 mock.patch.object(server, "ssh", side_effect=fake_ssh), \
                 mock.patch.object(server.subprocess, "Popen", side_effect=fake_popen):
                self.assertEqual(server.push_file(source), "Sent to ~/Downloads/file.bin")
        self.assertEqual(len(attempts), 2)
        self.assertEqual(bytes(attempts[1].received), b"payload")
        cleanup_idx = next(i for i, e in enumerate(events) if isinstance(e, tuple) and e[1].startswith("rm -f -- ") and ".part" in e[1])
        self.assertLess(events.index("ensure_master"), cleanup_idx)
        self.assertLess(cleanup_idx, events.index("popen:1"))

    def test_windows_copy_does_not_retry_a_remote_file_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "file.bin"
            source.write_bytes(b"payload")
            attempts = []
            ssh_cmds = []

            def fake_popen(argv, **kw):
                p = FakeStreamProc(argv, returncode=1, stderr_text="cat: write error: No space left on device\n",
                                   stderr=kw.get("stderr"))
                attempts.append(p)
                return p

            with mock.patch.object(server.frame_host, "WINDOWS", True), \
                 mock.patch.object(server, "LINK", None), \
                 mock.patch.object(server, "ssh", side_effect=lambda cmd, **kw: ssh_cmds.append(cmd) or ""), \
                 mock.patch.object(server.subprocess, "Popen", side_effect=fake_popen), \
                 self.assertRaisesRegex(server.Failure, "No space left on device"):
                server.push_file(source)
        self.assertEqual(len(attempts), 1)
        self.assertTrue(any(cmd.startswith("rm -f -- ") and ".part" in cmd for cmd in ssh_cmds), ssh_cmds)

    def test_ssh_stream_link_drop_skips_remote_part_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "file.bin"
            source.write_bytes(b"payload")
            ssh_cmds = []

            def fake_popen(argv, **kw):
                return FakeStreamProc(argv, returncode=255,
                                      stderr_text="ssh: connect to host frame port 22: Connection timed out\n",
                                      fail_on_write=True, stderr=kw.get("stderr"))

            with mock.patch.object(server.frame_host, "WINDOWS", True), \
                 mock.patch.object(server, "LINK", None), \
                 mock.patch.object(server, "ssh", side_effect=lambda cmd, **kw: ssh_cmds.append(cmd) or ""), \
                 mock.patch.object(server.subprocess, "Popen", side_effect=fake_popen), \
                 self.assertRaises(server.Failure):
                server.push_file(source)
        self.assertEqual(ssh_cmds, [])

    def test_large_copy_gets_more_than_one_hour_without_loading_file(self):
        self.assertGreater(server._push_timeout(27 * 1024 ** 3), 3600)
        self.assertLessEqual(server._push_timeout(500 * 1024 ** 3), 24 * 3600)

    def test_progress_regex_reads_rsync_3_4_and_3_5_lines(self):
        # rsync 3.5 (Ubuntu 26.04) appends B to the byte count even with --no-human-readable.
        for line, sent, pct in (("          2048 100%    2.00MB/s    0:00:00", "2048", "100"),
                                ("          1,024  50%", "1,024", "50"),
                                ("         16384B 100%    0B/s    0:00:00 (xfr#1, to-chk=0/1)", "16384", "100"),
                                ("          8192B  50%    0B/s", "8192", "50")):
            with self.subTest(line=line):
                m = server._RSYNC_PROGRESS.match(line)
                self.assertIsNotNone(m)
                self.assertEqual(m.group(1, 2), (sent, pct))

    def test_rsync_streams_progress2_and_renames_part_atomically(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "big clip.mp4"
            source.write_bytes(b"x" * 2048)
            progress = []
            ssh_cmds = []

            def fake_ssh(cmd, **kw):
                ssh_cmds.append(cmd)
                return "yes" if "command -v rsync" in cmd else source.name + "\n"

            def fake_popen(argv, **kw):
                self.assertIn("-aL", argv)
                self.assertIn("--info=progress2", argv)
                self.assertIn("--inplace", argv)
                chunks = [
                    b"\r          1024  50%    1.00MB/s    0:00:01  ",
                    b"\r          2048 100%    2.00MB/s    0:00:00 (xfr#1, to-chk=0/1)\n",
                ]
                return FakeRsyncProc(argv, chunks, stderr=kw.get("stderr"))

            with mock.patch.object(server.frame_host, "WINDOWS", False), \
                 mock.patch.object(server.shutil, "which", return_value="/usr/bin/rsync"), \
                 mock.patch.object(server, "_rsync_supports_progress2", return_value=True), \
                 mock.patch.object(server, "ssh", side_effect=fake_ssh), \
                 mock.patch.object(server.subprocess, "Popen", side_effect=fake_popen):
                msg = server.push_file(
                    source,
                    report=lambda stage, pct=None, **extra: progress.append((stage, pct, extra)),
                )
            self.assertEqual(msg, "Sent to ~/Downloads/big clip.mp4")
            self.assertTrue(any(cmd.startswith("mkdir -p -- ") for cmd in ssh_cmds))
            rename_cmds = [cmd for cmd in ssh_cmds if "size mismatch" in cmd and "big clip.mp4" in cmd]
            self.assertEqual(len(rename_cmds), 1, ssh_cmds)
            rename_cmd = rename_cmds[0]
            self.assertIn("test -f ", rename_cmd)
            self.assertIn("! test -L ", rename_cmd)
            self.assertIn("-eq 2048", rename_cmd)
            self.assertIn('|| { echo "Incomplete copy: size mismatch" >&2; exit 1; }', rename_cmd)
            self.assertTrue(any(p[1] == 50.0 and p[2]["bytes_sent"] == 1024 for p in progress), progress)
            self.assertEqual(progress[-1][1], 100.0)

    def test_rsync_drains_late_progress_before_publishing(self):
        # The process has exited, but the reader hasn't queued its last line yet.
        chunks = mock.Mock()
        chunks.get.side_effect = [queue.Empty, b"\r1024 100% 1.00MB/s\n", b""]
        chunks.get_nowait.side_effect = queue.Empty
        proc = mock.Mock(returncode=0)
        proc.poll.return_value = 0
        cancel = server._CancelHandle(threading.Event(), threading.Lock())
        progress = []

        def report(stage, pct, **extra):
            progress.append(pct)
            if 0 < pct < 100:
                cancel.trigger()

        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "data.bin"
            source.write_bytes(b"x" * 1024)
            with mock.patch.object(server.frame_host, "WINDOWS", False), \
                 mock.patch.object(server.shutil, "which", return_value="/usr/bin/rsync"), \
                 mock.patch.object(server, "_rsync_supports_progress2", return_value=True), \
                 mock.patch.object(server, "ssh", return_value="yes") as ssh, \
                 mock.patch.object(server.subprocess, "Popen", return_value=proc), \
                 mock.patch("server_ssh._pipe_reader", return_value=chunks):
                with self.assertRaises(server.JobCancelled):
                    server.push_file(source, report=report, cancel=cancel)
        self.assertEqual(progress, [0, 99.9])
        commands = [call.args[0] for call in ssh.call_args_list]
        self.assertTrue(any(cmd.startswith("rm -f -- ") and ".part" in cmd for cmd in commands))
        self.assertFalse(any("size mismatch" in cmd for cmd in commands))

    @unittest.skipIf(os.name == "nt", "POSIX /bin/sh")
    def test_rsync_rename_gate_rejects_symlink_and_size_mismatch_in_sh(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "clip.mp4"
            source.write_bytes(b"12345678")
            captured = []

            def fake_ssh(cmd, **kw):
                captured.append(cmd)
                return "yes" if "command -v rsync" in cmd else source.name + "\n"

            with mock.patch.object(server.frame_host, "WINDOWS", False), \
                 mock.patch.object(server.shutil, "which", return_value="/usr/bin/rsync"), \
                 mock.patch.object(server, "_rsync_supports_progress2", return_value=True), \
                 mock.patch.object(server, "ssh", side_effect=fake_ssh), \
                 mock.patch.object(server.subprocess, "Popen",
                                   side_effect=lambda argv, **kw: FakeRsyncProc(argv, [], stderr=kw.get("stderr"))):
                server.push_file(source)

            rename_cmd = next(cmd for cmd in captured if "size mismatch" in cmd)
            # Extract the relative .part path from `"$HOME"/<quoted>`
            part_rel = rename_cmd.split('"$HOME"/', 1)[1].split(" ", 1)[0].strip("'")

            with tempfile.TemporaryDirectory() as fake_home:
                downloads = Path(fake_home) / "Downloads"
                downloads.mkdir()
                part_path = Path(fake_home) / part_rel
                final_path = downloads / "clip.mp4"
                env = {**os.environ, "HOME": fake_home}

                # 1. Symlink with matching target size must be refused
                target = Path(fake_home) / "target.bin"
                target.write_bytes(b"12345678")
                os.symlink(target, part_path)
                r = subprocess.run(["/bin/sh", "-c", rename_cmd], env=env, capture_output=True, text=True)
                self.assertNotEqual(r.returncode, 0)
                self.assertIn("Incomplete copy: size mismatch", r.stderr)
                self.assertFalse(final_path.exists())
                part_path.unlink()

                # 2. Truncated regular file must be refused
                part_path.write_bytes(b"1234")
                r = subprocess.run(["/bin/sh", "-c", rename_cmd], env=env, capture_output=True, text=True)
                self.assertNotEqual(r.returncode, 0)
                self.assertIn("Incomplete copy: size mismatch", r.stderr)
                self.assertFalse(final_path.exists())
                part_path.unlink()

                # 3. Exact-size regular file succeeds and renames atomically
                part_path.write_bytes(b"12345678")
                r = subprocess.run(["/bin/sh", "-c", rename_cmd], env=env, capture_output=True, text=True)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertFalse(part_path.exists())
                self.assertEqual(final_path.read_bytes(), b"12345678")

    def test_cancel_race_after_completion_stays_completed_and_hooks_run_unlocked(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "done.bin"
            source.write_bytes(b"abcdef")
            ssh_cmds = []
            cancel = server._CancelHandle(threading.Event(), server._jobs_lock)

            def completed(cmd, **kw):
                ssh_cmds.append(cmd)
                cancel.trigger()
                return source.name + "\n"

            with mock.patch.object(server.frame_host, "WINDOWS", True), \
                 mock.patch.object(server, "ssh", side_effect=completed), \
                 mock.patch.object(server.subprocess, "Popen",
                                   side_effect=lambda argv, **kw: FakeStreamProc(argv, stderr=kw.get("stderr"))):
                msg = server.push_file(source, cancel=cancel)
            self.assertEqual(msg, "Sent to ~/Downloads/done.bin")
            self.assertEqual(len(ssh_cmds), 1)

        # _run_job treats a normal work() return as completed even if cancel raced after completion
        hook_state = {}
        started_work = threading.Event()
        release_work = threading.Event()

        def work(cancel_handle):
            def on_cancel():
                acquired = server._jobs_lock.acquire(blocking=False)
                if acquired:
                    server._jobs_lock.release()
                hook_state["lock_was_free"] = acquired
                hook_state["event_already_set"] = cancel_handle.is_set()
                release_work.set()

            cancel_handle.on_cancel(on_cancel)
            started_work.set()
            release_work.wait(timeout=5)
            return {"message": "Completed before cancel took effect"}

        started = server.start_job("Race job", work, cancellable=True)
        self.assertTrue(started_work.wait(timeout=5))
        server.cancel_job({"job": started["job"]})
        done = _wait_job(started["job"])
        self.assertTrue(hook_state.get("lock_was_free"), "cancel hooks must run outside _jobs_lock")
        self.assertTrue(hook_state.get("event_already_set"), "_event must be set before hooks run")
        self.assertTrue(done["done"])
        self.assertFalse(done.get("cancelled"))
        self.assertIsNone(done["error"])
        self.assertEqual(done["message"], "Completed before cancel took effect")

    def test_ssh_stream_stalled_pipe_times_out_via_timer_and_cleans_up(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "stall.bin"
            source.write_bytes(b"X" * 512)
            ssh_cmds = []
            procs = []

            class StalledProc(FakeStreamProc):
                def __init__(self, argv, **kw):
                    super().__init__(argv, **kw)
                    self._unblock = threading.Event()
                    orig_write = self.stdin.write

                    def blocking_write(data):
                        self._unblock.wait(timeout=5)
                        return orig_write(data)

                    self.stdin.write = blocking_write

                def terminate(self):
                    self.terminated = True
                    self._finish()
                    self._unblock.set()

                def kill(self):
                    self.killed = True
                    self._finish()
                    self._unblock.set()

            def fake_popen(argv, **kw):
                p = StalledProc(argv, stderr=kw.get("stderr"))
                procs.append(p)
                return p

            with mock.patch.object(server.frame_host, "WINDOWS", True), \
                 mock.patch.object(server, "_push_timeout", return_value=0.05), \
                 mock.patch.object(server, "ssh", side_effect=lambda cmd, **kw: ssh_cmds.append(cmd) or ""), \
                 mock.patch.object(server.subprocess, "Popen", side_effect=fake_popen), \
                 self.assertRaisesRegex(server.Failure, "timed out"):
                server.push_file(source)
            self.assertEqual(len(procs), 1)
            self.assertTrue(procs[0].terminated or procs[0].killed)
            self.assertTrue(any(cmd.startswith("rm -f -- ") and ".part" in cmd for cmd in ssh_cmds), ssh_cmds)

    def test_stop_proc_escalates_to_sigkill_when_terminate_ignored(self):
        killed = threading.Event()

        class StubbornProc:
            def __init__(self):
                self.terminated = False
                self.killed = False
                self.returncode = None

            def poll(self):
                return self.returncode

            def terminate(self):
                self.terminated = True

            def kill(self):
                self.killed = True
                self.returncode = -9
                killed.set()

        proc = StubbornProc()
        with mock.patch.object(server, "_STOP_KILL_GRACE", 0.02):
            timer = server._stop_proc(proc)
            self.assertTrue(proc.terminated)
            self.assertIsNotNone(timer)
            self.assertTrue(killed.wait(timeout=2), "_stop_proc should escalate to SIGKILL")
            self.assertTrue(proc.killed)

    def test_cancel_job_kills_streaming_transfer_and_cleans_remote_part(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "huge.bin"
            source.write_bytes(b"A" * 4096)
            started_writing = threading.Event()
            release = threading.Event()
            procs = []
            ssh_cmds = []

            def on_write(_proc, _data):
                started_writing.set()
                release.wait(timeout=5)

            def fake_popen(argv, **kw):
                p = FakeStreamProc(argv, on_write=on_write, stderr=kw.get("stderr"))
                procs.append(p)
                return p

            with mock.patch.dict(os.environ, {"FRAME_CONTROL_APP": "1"}), \
                 mock.patch.object(server.frame_host, "WINDOWS", True), \
                 mock.patch.object(server, "_PUSH_STREAM_CHUNK", 512), \
                 mock.patch.object(server, "ensure_master"), \
                 mock.patch.object(server, "ssh", side_effect=lambda cmd, **kw: ssh_cmds.append(cmd) or ""), \
                 mock.patch.object(server.subprocess, "Popen", side_effect=fake_popen):
                started = server.transfer_local({"action": "copy-local", "path": str(source)})
                self.assertTrue(started_writing.wait(timeout=5))
                cancelled = server.cancel_job({"job": started["job"]})
                release.set()
                self.assertTrue(cancelled["cancelled"])
                done = _wait_job(started["job"])

            self.assertTrue(done["done"])
            self.assertTrue(done["cancelled"])
            self.assertIsNone(done["error"])
            self.assertTrue(procs[0].terminated)
            self.assertTrue(any(cmd.startswith("rm -f -- ") and ".part" in cmd for cmd in ssh_cmds), ssh_cmds)

    def test_cancel_job_kills_rsync_and_cleans_remote_part(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "huge.bin"
            source.write_bytes(b"A" * 4096)
            gate = threading.Event()
            procs = []
            ssh_cmds = []
            seen_progress = threading.Event()

            def fake_ssh(cmd, **kw):
                ssh_cmds.append(cmd)
                return "yes" if "command -v rsync" in cmd else ""

            def fake_popen(argv, **kw):
                p = FakeRsyncProc(argv, [b"\r          1024  25%    1.00MB/s    0:00:03  \r"],
                                  stderr=kw.get("stderr"), gate=gate)
                procs.append(p)
                return p

            def fake_push(path, dest="Downloads/", *, report=None, cancel=None):
                def wrapped_report(stage, pct=None, **extra):
                    if pct and pct >= 25:
                        seen_progress.set()
                    if report:
                        report(stage, pct, **extra)
                return orig_push(path, dest, report=wrapped_report, cancel=cancel)

            orig_push = server.push_file
            with mock.patch.dict(os.environ, {"FRAME_CONTROL_APP": "1"}), \
                 mock.patch.object(server.frame_host, "WINDOWS", False), \
                 mock.patch.object(server.shutil, "which", return_value="/usr/bin/rsync"), \
                 mock.patch.object(server, "_rsync_supports_progress2", return_value=True), \
                 mock.patch.object(server, "ensure_master"), \
                 mock.patch.object(server, "ssh", side_effect=fake_ssh), \
                 mock.patch.object(server.subprocess, "Popen", side_effect=fake_popen), \
                 mock.patch.object(server, "push_file", side_effect=fake_push):
                started = server.transfer_local({"action": "copy-local", "path": str(source)})
                self.assertTrue(seen_progress.wait(timeout=5))
                server.cancel_job({"job": started["job"]})
                done = _wait_job(started["job"])

            self.assertTrue(done["cancelled"])
            self.assertTrue(procs[0].terminated)
            self.assertTrue(any(cmd.startswith("rm -f -- ") and ".part" in cmd for cmd in ssh_cmds), ssh_cmds)
            self.assertFalse(any("size mismatch" in cmd for cmd in ssh_cmds), ssh_cmds)


if __name__ == "__main__":
    unittest.main()
