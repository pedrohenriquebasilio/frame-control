"""scripts/release-qualifier.py against the fake gh (tests/fakegh) and a scripted
headset in the fake ssh (tests/fakessh, host mode "headset"). Nothing here talks
to GitHub or a headset.

The tag checkout the qualifier clones is a small git repository holding the real
release scripts. Its tests/smoke/frame_smoke.py runs the real smoke module's
main(): its shared lock, its read-only preflight and its lock release go through
the fake ssh. Only the title install/launch/remove steps are replaced by a
canned result, chosen with FAKE_SMOKE. Its installer audit copies a prepared
report, since tests/test_audit_release_assets.py covers the real audit.
"""
import sandbox  # noqa: F401  (first: keeps tests off real data and services)
import hashlib
import json
import os
import runpy
import selectors
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

from test_publish_release import asset_audit, draft
from release_writer_fixture import writer_remote

ROOT = Path(__file__).resolve().parent.parent
QUALIFIER = ROOT / "scripts" / "release-qualifier.py"
COPIED = ("publish-release.sh", "verify-release-gates.py", "verify-frame-smoke-result.py",
          "release-checksums.py", "verify-release-asset-audit.py", "release-safety-note.md",
          "frame-smoke.sh", "verify-release-qualified.py", "release-writer.sh")

SMOKE_SHIM = r'''"""Test stand-in: the real frame_smoke.main() with canned title steps.

Imported as frame_smoke (the qualifier releases a stranded lock that way), it
offers the real module's release_lock.
"""
import importlib.util, json, os, sys, time
from pathlib import Path
_spec = importlib.util.spec_from_file_location(
    "real_frame_smoke", os.path.join(os.environ["QUALIFIER_REAL_SMOKE"], "frame_smoke.py"))
frame_smoke = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(frame_smoke)
release_lock = frame_smoke.release_lock

frame_smoke.ROOT = Path(__file__).resolve().parent.parent.parent
STEPS = ["cleanup: leftovers from earlier runs", "devkit service: properties.json", "status"] + [
    f"{kind}: {action}" for kind in ("arm64", "x86_64", "exe")
    for action in ("install", "launch", "remove")] + ["cleanup: everything this run installed"]


def run_smoke(args, before):
    mode = os.environ.get("FAKE_SMOKE", "pass")
    headset = Path(os.environ["FAKESSH_DIR"]) / "headset"
    (headset / "smoke-started").write_text(f"{mode} {os.getpid()}")
    if mode == "hang":
        time.sleep(600)
    if mode == "error":
        # What os_release() does when its ssh fails: no "==> N passed" line.
        raise RuntimeError("ssh frame: connection lost")
    if mode == "strand":
        # A smoke that wrongly believes it released its lock.
        frame_smoke.release_lock = lambda token: True
    if mode == "release-fails":
        # Its one release call fails, as a dropped connection does.
        frame_smoke.release_lock = lambda token: False
    if mode == "deaf":
        # Ignores the qualifier's SIGINT, so only SIGKILL stops it.
        import signal
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        time.sleep(600)
    if mode == "stuck-hang":
        # Its lock cannot be removed (read-only on the headset); then it hangs.
        (headset / "frame-test.lock").chmod(0o555)
        time.sleep(600)
    steps = [{"step": name, "ok": True} for name in STEPS]
    if mode == "fail":
        steps[6].update(ok=False, error="AssertionError: fc_smoke_x86_64 is not in the title list after installing")
    if mode == "steam-signed-out":
        # What a signed-out Steam does to the first cleanup, and what its log then says.
        steps[0].update(ok=False, error="AssertionError: Steam client sync of devkit games failed:")
        with open(headset / "home/.local/share/Steam/logs/connection_log.txt", "a") as log:
            log.write("[2026-12-10 15:36:34] [Logged Off, 0, 0] [U:1:42] Sending "
                      "SteamServerConnectFailure_t Access Denied Do not reconnect\n")
    for step in steps:
        print(("  ok   " if step["ok"] else "  FAIL ") + step["step"]
              + ("" if step["ok"] else ": " + step["error"]), flush=True)
    passed = sum(step["ok"] for step in steps)
    frame_smoke.RESULTS.mkdir(exist_ok=True)
    out = frame_smoke.RESULTS / "result.json"
    out.write_text(json.dumps({"simulated": False, "source": frame_smoke.source_revision(),
                               "preflight": before, "passed": passed, "skipped": 0,
                               "failed": len(steps) - passed, "lock_released": False,
                               "steps": steps}))
    # The real run_smoke's last line before main() releases the lock.
    print(f"==> {passed} passed, 0 skipped, {len(steps) - passed} failed on build test; results in {out}")
    return (0 if passed == len(steps) else 1), out


if __name__ == "__main__":
    frame_smoke.run_smoke = run_smoke
    sys.exit(frame_smoke.main())
'''

AUDIT_STUB = r'''"""Test stand-in for the installer audit: copies $FAKE_AUDIT_REPORT."""
import os, shutil, sys
if os.environ.get("FAKE_AUDIT") == "hang":
    # A long download: a child that must not outlive a stopped qualifier.
    import subprocess, time
    child = subprocess.Popen(["sleep", "60"])
    open(os.environ["FAKE_AUDIT_CHILD"], "w").write(str(child.pid))
    child.wait()
if os.environ.get("FAKE_AUDIT") == "download-502":
    sys.exit("asset audit failed: download failed for SHA256SUMS: gh: HTTP 502: Bad Gateway")
if os.environ.get("FAKE_AUDIT") == "fail":
    sys.exit("asset audit failed: Frame-Control-linux-x86_64.AppImage size differs")
shutil.copyfile(os.environ["FAKE_AUDIT_REPORT"], sys.argv[sys.argv.index("--report") + 1])
'''

SIGNED_IN = ("[2026-12-11 11:43:33] [Logged On, 4, 407] [U:1:42] RecvMsgClientLogOnResponse() : "
             "processing complete\n"
             "[2026-12-11 11:44:00] [Logged Off, 0, 0] [U:1:0] ConnectionDisconnected() : 'Failure'\n")
SIGNED_OUT = ("[2026-12-09 10:00:00] [Logged On, 4, 407] [U:1:42] RecvMsgClientLogOnResponse()\n"
              "[2026-12-10 15:36:34] [Logged Off, 4, 0] [U:1:42] ConnectionDisconnected('Disconnected "
              "By Remote Host') : 'Access Denied'\n")
SIGNAL_AT = r'''"""Run the qualifier's real entry() with a SIGTERM to itself at the start of one
Qualifier method ("-" for none), with SECOND_SIGNAL_AT_STOPPED_LOG=1 another during its
"stopped" log, and with SIGNAL_AT_FAILURE=<text> one while a failure naming that text is raised."""
import os, runpy, signal, sys
qualifier, method = sys.argv.pop(1), sys.argv.pop(1)
module = runpy.run_path(qualifier, run_name="release_qualifier")
if method != "-":
    original = getattr(module["Qualifier"], method)

    def signalled(self, *args, **kwargs):
        os.kill(os.getpid(), signal.SIGTERM)
        return original(self, *args, **kwargs)

    setattr(module["Qualifier"], method, signalled)
if os.environ.get("SIGNAL_IN_FUNCTION"):
    names = module["entry"].__globals__
    name = os.environ["SIGNAL_IN_FUNCTION"]
    inner = names[name]

    def with_signal(*args, **kwargs):
        os.kill(os.getpid(), signal.SIGTERM)
        return inner(*args, **kwargs)

    names[name] = with_signal
if os.environ.get("SIGNAL_AFTER_MAIN") == "1":
    main = module["Qualifier"].main

    def main_then_signal(self):
        code = main(self)
        os.kill(os.getpid(), signal.SIGTERM)
        return code

    module["Qualifier"].main = main_then_signal
if os.environ.get("SIGNAL_IN_SMOKE_POPEN") == "1":
    popen = module["entry"].__globals__["subprocess"].Popen

    class SignalledPopen(popen):
        def __init__(self, args, *rest, **kwargs):
            if any("frame-smoke.sh" in str(part) for part in args):
                os.kill(os.getpid(), signal.SIGTERM)   # lands while the smoke is being started
            super().__init__(args, *rest, **kwargs)

    module["entry"].__globals__["subprocess"] = type(sys)("subprocess_with_signal")
    module["entry"].__globals__["subprocess"].__dict__.update(
        {k: getattr(__import__("subprocess"), k) for k in dir(__import__("subprocess")) if not k.startswith("__")})
    module["entry"].__globals__["subprocess"].Popen = SignalledPopen
if os.environ.get("SIGNAL_IN_WAITPID_LOCK") == "1":
    # One real SIGHUP just after Popen._wait took its _waitpid_lock without
    # blocking, before its try: raised there, the lock was never released.
    real = __import__("subprocess")
    sent = []

    class SignallingLock:
        def __init__(self, lock):
            self.lock = lock

        def acquire(self, blocking=True, timeout=-1):
            got = self.lock.acquire(blocking, timeout)
            if got and not blocking and not sent:
                sent.append(1)
                os.kill(os.getpid(), signal.SIGHUP)
            return got

        def release(self):
            return self.lock.release()

        def __enter__(self):
            return self.lock.__enter__()

        def __exit__(self, *exc):
            return self.lock.__exit__(*exc)

    class LockSignallingPopen(real.Popen):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            if not sent:
                self._waitpid_lock = SignallingLock(self._waitpid_lock)

    shim = type(sys)("subprocess")
    shim.__dict__.update({k: getattr(real, k) for k in dir(real) if not k.startswith("__")})
    shim.Popen = LockSignallingPopen
    module["entry"].__globals__["subprocess"] = shim
if os.environ.get("ERROR_THEN_SIGNAL_IN_HANDLER") == "1":
    # main() fails; a stop lands as entry() starts handling that error.
    def failing_main(self):
        raise module["GhError"]("gh api releases failed: HTTP 502")

    module["Qualifier"].main = failing_main
    real_signal = module["entry"].__globals__["signal"]

    class SignalShim:
        sent = False

        def __getattr__(self, name):
            return getattr(real_signal, name)

        def pthread_sigmask(self, how, signals):
            if how == real_signal.SIG_BLOCK and not SignalShim.sent:
                SignalShim.sent = True
                os.kill(os.getpid(), signal.SIGTERM)
            return real_signal.pthread_sigmask(how, signals)

    module["entry"].__globals__["signal"] = SignalShim()
if os.environ.get("SIGNAL_AT_FAILURE"):
    names = module["entry"].__globals__
    failure = names["failure"]

    def failure_with_signal(description):
        if os.environ["SIGNAL_AT_FAILURE"] in description:
            os.kill(os.getpid(), signal.SIGTERM)
        return failure(description)

    names["failure"] = failure_with_signal
if os.environ.get("SECOND_SIGNAL_AT_STOPPED_LOG") == "1":
    names = module["entry"].__globals__
    log = names["log"]

    def log_with_second_signal(message):
        if message.startswith("stopped:"):
            os.kill(os.getpid(), signal.SIGTERM)
        log(message)

    names["log"] = log_with_second_signal
module["entry"](sys.argv[1:])
'''

SIGNAL_DURING_STDOUT_WRITE = r'''"""Run the buffered stdout self-signal check in an isolated child process."""
import io, json, runpy, signal, sys, threading
from unittest import mock

qualifier_path, held_arg = sys.argv[1], sys.argv[2]
held = held_arg == "1"
qualifier_module = runpy.run_path(qualifier_path, run_name="release_qualifier")
signal.pthread_sigmask(signal.SIG_UNBLOCK, qualifier_module["STOP_SIGNALS"])


class SignalDuringWrite(io.RawIOBase):
    def __init__(self):
        self.sent = False
        self.written = b""

    def writable(self):
        return True

    def write(self, data):
        if not self.sent:
            self.sent = True
            # Target this thread directly so watchdog or OS runtime threads
            # cannot divert a process-directed signal away from stops_held()
            # on Darwin; unheld signals still run on_stop before write returns.
            signal.pthread_kill(threading.get_ident(), signal.SIGTERM)
        self.written += bytes(data)
        return len(data)


raw = SignalDuringWrite()
stdout = io.TextIOWrapper(io.BufferedWriter(raw), write_through=True)
previous = signal.signal(signal.SIGTERM, qualifier_module["on_stop"])
mask = signal.pthread_sigmask(signal.SIG_BLOCK, [])
caught = None
try:
    with mock.patch.object(sys, "stdout", stdout):
        try:
            if held:
                with qualifier_module["stops_held"]("while releasing a lock"):
                    qualifier_module["log"]("the smoke left its own headset lock; releasing it")
                    stdout.flush()
            else:
                qualifier_module["log"]("the smoke left its own headset lock; releasing it")
                stdout.flush()
        except qualifier_module["Interrupted"] as stop:
            caught = str(stop)
finally:
    signal.signal(signal.SIGTERM, previous)
    signal.pthread_sigmask(signal.SIG_SETMASK, mask)

if caught is None:
    sys.exit("expected Interrupted to be raised")
print(json.dumps({
    "sent": raw.sent,
    "message": caught,
    "written": raw.written.decode("utf-8", errors="replace"),
}))
'''

SIGNAL_IN_HELD_TRANSIENT = r'''"""Run the held-SIGINT transient check in an isolated child process."""
import json, runpy, signal, sys, threading

qualifier_path, state_dir, commit = sys.argv[1], sys.argv[2], sys.argv[3]
q = runpy.run_path(qualifier_path, run_name="release_qualifier")
signal.pthread_sigmask(signal.SIG_UNBLOCK, q["STOP_SIGNALS"])
mask = signal.pthread_sigmask(signal.SIG_BLOCK, [])
previous = signal.signal(signal.SIGINT, q["on_stop"])
caught = None
try:
    try:
        with q["stops_held"]("during the CI check; no status posted"):
            # Target this thread directly so watchdog or OS runtime threads
            # cannot divert the held signal before pending_stop() / sigwait().
            signal.pthread_kill(threading.get_ident(), signal.SIGINT)
            qualifier = q["Qualifier"](q["parse_args"](["--state-dir", state_dir]))
            qualifier.transient(commit, "CI gates", "GitHub gate read failed: gh killed")
    except q["Interrupted"] as stop:
        caught = str(stop)
finally:
    signal.signal(signal.SIGINT, previous)
    signal.pthread_sigmask(signal.SIG_SETMASK, mask)

if caught is None:
    sys.exit("expected Interrupted to be raised")
print(json.dumps({"message": caught}))
'''

ISOLATED_PYTHON_BOOTSTRAP = r'''"""Arm a child-local faulthandler watchdog and signal readiness before exec."""
import faulthandler, os, signal, sys

ctrl_fd = int(sys.argv[1])
watchdog_timeout = float(sys.argv[2])
script = sys.argv[3]
sys.argv = ["<isolated-signal-child>", *sys.argv[4:]]

os.set_inheritable(ctrl_fd, False)
ctrl_file = os.fdopen(ctrl_fd, "wb", buffering=0)

# Block stop signals while starting faulthandler's C watchdog thread so the
# thread inherits a blocked mask and cannot intercept stop signals.
old_mask = signal.pthread_sigmask(
    signal.SIG_BLOCK, {signal.SIGINT, signal.SIGTERM, signal.SIGHUP}
)
try:
    faulthandler.dump_traceback_later(
        watchdog_timeout, repeat=False, file=ctrl_file, exit=True
    )
finally:
    signal.pthread_sigmask(signal.SIG_SETMASK, old_mask)

ctrl_file.write(b"READY\n")
try:
    exec(compile(script, "<isolated-signal-child>", "exec"), {"__name__": "__main__"})
finally:
    faulthandler.cancel_dump_traceback_later()
    ctrl_file.close()
'''

STANDBY = {"activity": 3, "proximity": [2.3125], "battery": [88]}


def published(tag="v9.8.6", rid=41):
    release = draft(tag_name=tag, name="Frame Control " + tag[1:], rid=rid)
    release["draft"] = False
    return release


@unittest.skipUnless(os.name == "posix", "POSIX shell, git and fcntl required")
class ReleaseQualifier(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="qualifier-"))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        origin = self.dir / "origin"
        (origin / "scripts").mkdir(parents=True)
        for name in COPIED:
            shutil.copy2(ROOT / "scripts" / name, origin / "scripts" / name)
        (origin / "scripts" / "audit-release-assets.py").write_text(AUDIT_STUB)
        (origin / "tests" / "smoke").mkdir(parents=True)
        (origin / "tests" / "smoke" / "frame_smoke.py").write_text(SMOKE_SHIM)
        (origin / "app").mkdir()
        (origin / "app" / "package.json").write_text(json.dumps({"version": "9.8.7"}))
        git = ["git", "-C", str(origin)]
        subprocess.run(git + ["init", "-q"], check=True, timeout=60)
        subprocess.run(git + ["add", "."], check=True, timeout=60)
        subprocess.run(git + ["-c", "user.name=Release Test", "-c", "user.email=release-test@example.invalid",
                              "commit", "-qm", "fixture"], check=True, timeout=60)
        self.origin = origin
        self.commit = subprocess.check_output(git + ["rev-parse", "HEAD"], text=True, timeout=60).strip()
        self.state = self.dir / "state"
        self.headset = self.dir / "ssh" / "headset"
        (self.headset / "home/.local/share/Steam/logs").mkdir(parents=True)
        self.set_headset(STANDBY, SIGNED_IN)
        self.releases = [published(), draft(), draft(name="Frame Control 9.8.5", rid=40)]
        self.gates = {}
        self.audit = None
        self.hosts = {"frame": "headset"}
        self.extra_env = {}

    def set_headset(self, preflight, steam_log):
        (self.headset / "preflight.json").write_text(json.dumps(preflight))
        (self.headset / "home/.local/share/Steam/logs/connection_log.txt").write_text(steam_log)

    @property
    def lock(self):
        return self.headset / "frame-test.lock"

    def environment(self):
        candidate = next(r for r in self.releases if r["name"] == "Frame Control 9.8.7")
        report = self.audit or asset_audit(candidate)
        (self.dir / "audit.json").write_text(json.dumps(report))
        (self.dir / "releases.json").write_text(json.dumps(self.releases))
        (self.dir / "gates.json").write_text(json.dumps({"tag_commit": self.commit, **self.gates}))
        path = os.pathsep.join([str(ROOT / "tests" / "fakegh"), str(ROOT / "tests" / "fakessh"),
                                os.environ["PATH"]])
        return dict(os.environ, PATH=path,
                    FAKEGH_RELEASES=str(self.dir / "releases.json"), FAKEGH_TAGS="v9.8.6 v9.8.7",
                    FAKEGH_LOG=str(self.dir / "gh.log"), FAKEGH_UPLOAD=str(self.dir / "upload.json"),
                    FAKEGH_GATES=str(self.dir / "gates.json"),
                    FAKEGH_STATUSES=str(self.dir / "statuses.json"),
                    FAKESSH_DIR=str(self.dir / "ssh"), FAKESSH_LOG=str(self.dir / "ssh.log"),
                    FAKESSH_HOSTS=json.dumps(self.hosts),
                    FAKE_AUDIT_REPORT=str(self.dir / "audit.json"),
                    QUALIFIER_REAL_SMOKE=str(ROOT / "tests" / "smoke"), **self.extra_env)

    def command(self, *args):
        return [sys.executable, str(QUALIFIER), "--state-dir", str(self.state),
                "--repo-url", str(self.origin), *args]

    def qualify(self, *args):
        result = subprocess.run(self.command(*args), env=self.environment(), capture_output=True,
                                text=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result

    def statuses(self):
        path = self.dir / "statuses.json"
        return json.loads(path.read_text()) if path.exists() else []

    def calls(self, name):
        path = self.dir / name
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def assert_one_status(self, state, text):
        statuses = self.statuses()
        self.assertEqual(len(statuses), 1, statuses)
        status = statuses[0]
        self.assertEqual((status["sha"], status["context"], status["state"]),
                         (self.commit, "frame-control/release-qualified", state), status)
        self.assertIn(text, status["description"])
        self.assertLessEqual(len(status["description"]), 140)
        return status

    def assert_no_release_change(self):
        for call in self.calls("gh.log"):
            if "-X" in call:
                method, endpoint = call[call.index("-X") + 1], call[call.index("-X") + 2]
                self.assertTrue(method == "POST" and ("/statuses/" in endpoint or endpoint.endswith("/dispatches")),
                                call)
            self.assertNotEqual(call[:1], ["release"], call)

    def smoke_started(self):
        return (self.headset / "smoke-started").exists()

    # --- success and idempotence

    def test_success_posts_qualified_status_with_an_accepted_smoke_result(self):
        self.releases[0]["body"] = "earlier\u0085release\u2028notes\u2029end"
        result = self.qualify()
        status = self.assert_one_status("success", "headset smoke 13/13")
        self.assertEqual(status["description"],
                         f"qualified release 42 SHA256SUMS {self.sums()} (headset smoke 13/13)")
        self.assertFalse(self.lock.exists())
        saved = self.state / "runs" / self.commit / "smoke-result.json"
        check = subprocess.run([sys.executable, str(ROOT / "scripts" / "verify-frame-smoke-result.py"),
                                str(saved), self.commit], capture_output=True, text=True, timeout=60)
        self.assertEqual(check.returncode, 0, check.stderr)
        self.assertIs(json.loads(saved.read_text())["lock_released"], True)
        self.assertIn("dry run: would PATCH release 42", result.stdout)
        self.assert_no_release_change()

    def test_second_run_on_a_qualified_tag_changes_nothing_and_force_spares_the_headset(self):
        self.qualify()
        before_gh, before_ssh = len(self.calls("gh.log")), len(self.calls("ssh.log"))
        (self.headset / "smoke-started").unlink()
        result = self.qualify()
        self.assertEqual(len(self.statuses()), 1)
        self.assertIn("already success", result.stdout)
        self.assertEqual(len(self.calls("ssh.log")), before_ssh)
        self.assertFalse(self.smoke_started())
        later = self.calls("gh.log")[before_gh:]
        self.assertTrue(later)
        self.assertTrue(all("-X" not in call for call in later), later)
        # --force re-runs every step, but the accepted smoke result spares the headset.
        result = self.qualify("--tag", "v9.8.7", "--force")
        self.assertIn("reusing headset smoke result", result.stdout)
        self.assertFalse(self.smoke_started())
        self.assertEqual(len(self.statuses()), 1)   # same state and description: not re-posted

    def sums(self, rid=42):
        release = next(r for r in self.releases if r["id"] == rid)
        return next(a["digest"][7:] for a in release["assets"] if a["name"] == "SHA256SUMS")

    def rebuild_draft(self):
        """New installer bytes on the same draft: new digests, so a new SHA256SUMS."""
        release = next(r for r in self.releases if r["id"] == 42)
        for asset in release["assets"]:
            if asset["name"] != "SHA256SUMS":
                asset["digest"] = "sha256:" + hashlib.sha256(asset["digest"].encode()).hexdigest()
        body = "".join(f"{a['digest'][7:]}  {a['name']}\n" for a in release["assets"] if a["name"] != "SHA256SUMS")
        sums = next(a for a in release["assets"] if a["name"] == "SHA256SUMS")
        sums.update(size=len(body), digest="sha256:" + hashlib.sha256(body.encode()).hexdigest())

    def test_rebuilt_draft_is_qualified_again_with_its_new_sha256sums(self):
        self.qualify()
        first = self.sums()
        self.rebuild_draft()
        result = self.qualify()
        self.assertIn("names other artifacts", result.stdout)
        self.assertIn("reusing headset smoke result", result.stdout)
        statuses = self.statuses()
        self.assertEqual(len(statuses), 2, statuses)
        self.assertEqual(statuses[0]["description"],
                         f"qualified release 42 SHA256SUMS {self.sums()} (headset smoke 13/13)")
        self.assertNotEqual(self.sums(), first)

    def test_replaces_success_with_an_overlong_checksum(self):
        expected = f"qualified release 42 SHA256SUMS {self.sums()}"
        status = {"sha": self.commit, "context": "frame-control/release-qualified",
                  "state": "success", "description": expected + "a"}
        (self.dir / "statuses.json").write_text(json.dumps([status]))
        self.qualify()
        self.assertEqual(self.statuses()[0]["description"], expected + " (headset smoke 13/13)")
        self.assert_no_release_change()

    def test_publisher_publishes_what_was_qualified_and_refuses_changed_artifacts(self):
        self.extra_env = writer_remote(self.dir)
        self.qualify()
        runs = self.state / "runs" / self.commit
        env = dict(self.environment(), FRAME_SMOKE_RESULT=str(runs / "smoke-result.json"),
                   RELEASE_ASSET_AUDIT=str(runs / "asset-audit.json"))
        publish = ["sh", str(self.state / "checkout" / "scripts" / "publish-release.sh"), "v9.8.7"]
        done = subprocess.run(publish, env=env, capture_output=True, text=True, timeout=120)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn(f"qualified: release 42 with SHA256SUMS {self.sums()}", done.stdout)
        self.assertIn("published v9.8.7", done.stdout)

        self.rebuild_draft()
        env = dict(self.environment(), FRAME_SMOKE_RESULT=str(runs / "smoke-result.json"),
                   RELEASE_ASSET_AUDIT=str(self.dir / "audit.json"))
        refused = subprocess.run(publish, env=env, capture_output=True, text=True, timeout=120)
        self.assertNotEqual(refused.returncode, 0, refused.stdout)
        self.assertIn("re-run scripts/release-qualifier.py", refused.stderr)

    # --- pending: what the headset needs

    def test_unreachable_headset_is_pending_and_repeats_without_a_new_status(self):
        self.hosts = {}
        self.qualify()
        self.assert_one_status("pending", "headset unreachable over SSH (frame)")
        self.qualify()
        self.assertEqual(len(self.statuses()), 1)
        self.assertFalse(self.smoke_started())
        self.assertFalse(self.lock.exists())

    def test_unreadable_steam_log_is_pending_but_not_signed_out(self):
        (self.headset / "home/.local/share/Steam/logs/connection_log.txt").unlink()
        self.qualify()
        self.assert_one_status("pending", "could not read the headset's Steam connection log")
        self.assertFalse(self.smoke_started())

    def test_signed_out_steam_is_pending_before_any_smoke(self):
        self.set_headset(STANDBY, SIGNED_OUT)
        self.qualify()
        status = self.assert_one_status("pending", "Steam signed out on headset")
        self.assertNotIn("42", status["description"])
        self.assertFalse(self.smoke_started())
        self.assertFalse(any("frame-test.lock" in " ".join(call) for call in self.calls("ssh.log")))

    def test_steam_signing_out_during_the_smoke_is_pending_not_failure(self):
        self.extra_env = {"FAKE_SMOKE": "steam-signed-out"}
        self.qualify()
        self.assert_one_status("pending", "Steam signed out on headset")
        self.assertTrue(self.smoke_started())
        self.assertFalse(self.lock.exists())

    def test_low_battery_is_pending_with_the_level_and_releases_the_lock(self):
        self.set_headset({"activity": 3, "proximity": [2.0], "battery": [14]}, SIGNED_IN)
        self.qualify()
        self.assert_one_status("pending", "headset battery 14%; smoke needs 20%")
        self.assertFalse(self.smoke_started())
        self.assertFalse(self.lock.exists())

    def test_worn_or_awake_headset_is_pending(self):
        for state, text in (({"activity": 3, "proximity": [180.0], "battery": [90]}, "proximity sensor active"),
                            ({"activity": 1, "proximity": [2.0], "battery": [90]}, "headset awake or in use")):
            with self.subTest(text=text):
                self.set_headset(state, SIGNED_IN)
                shutil.rmtree(self.state, ignore_errors=True)
                (self.dir / "statuses.json").unlink(missing_ok=True)
                self.qualify()
                self.assert_one_status("pending", text)
                self.assertFalse(self.lock.exists())

    def test_busy_headset_lock_is_pending_and_left_to_its_owner(self):
        self.lock.mkdir()
        (self.lock / "owner").write_text("frame-smoke-someone-else")
        self.qualify()
        self.assert_one_status("pending", "headset busy: /tmp/frame-test.lock is held by frame-smoke-someone-else")
        self.assertEqual((self.lock / "owner").read_text(), "frame-smoke-someone-else")
        self.assertFalse(self.smoke_started())

    def test_running_ci_is_pending_without_touching_the_headset(self):
        self.gates = {"release_status": "in_progress", "release_conclusion": None}
        self.qualify()
        self.assert_one_status("pending", "waiting for CI: release.yml run 502 is in_progress")
        self.assertEqual(self.calls("ssh.log"), [])

    def test_missing_path_filtered_run_is_dispatched_once_on_the_release_commit(self):
        self.gates = {"signed_missing": True}
        self.qualify()
        self.assert_one_status("pending", "dispatched 1 path-filtered workflow(s) on main")
        self.qualify()
        dispatches = [call for call in self.calls("gh.log") if call[-1:] == ["ref=main"]]
        self.assertEqual(len(dispatches), 1, dispatches)
        self.assertEqual(dispatches[0][3],
                         "repos/saphid/frame-control/actions/workflows/syncthing-flatpak-package.yml/dispatches")
        self.assertEqual(self.statuses()[0]["description"],
                         "waiting for 1 dispatched workflow(s) at " + self.commit[:12])
        self.assertEqual(self.calls("ssh.log"), [])

    def test_every_missing_path_filtered_run_is_dispatched_in_one_run(self):
        self.gates = {"ownership_missing": True, "signed_missing": True,
                      "sample_runtime_missing": True, "sample_browser_missing": True}
        self.qualify()
        self.assert_one_status("pending", "dispatched 4 path-filtered workflow(s) on main")
        dispatched = sorted(call[3].split("/")[-2] for call in self.calls("gh.log") if call[-1:] == ["ref=main"])
        self.assertEqual(dispatched, ["framey-sample-browser.yml", "framey-sample-runtime.yml",
                                      "syncthing-candidate.yml", "syncthing-flatpak-package.yml"])

    def test_github_errors_in_later_steps_post_nothing_and_the_next_run_qualifies(self):
        # The third checks.yml read is the publisher dry run's own gate check.
        self.extra_env = {"FAKEGH_FAIL_ONCE": "actions/workflows/checks.yml", "FAKEGH_FAIL_AT": "3"}
        failed = subprocess.run(self.command(), env=self.environment(), capture_output=True, text=True, timeout=120)
        self.assertEqual(failed.returncode, 1, failed.stdout + failed.stderr)
        self.assertIn("publisher dry run: retrying next run (1/8)", failed.stdout)
        self.assertEqual(self.statuses(), [])
        self.qualify()
        self.assert_one_status("success", "headset smoke 13/13")
        self.assertFalse((self.state / "runs" / self.commit / "transient.json").exists())

    def test_audit_download_errors_retry_then_fail_after_eight_runs(self):
        self.extra_env = {"FAKE_AUDIT": "download-502"}
        for run in range(7):
            failed = subprocess.run(self.command(), env=self.environment(), capture_output=True,
                                    text=True, timeout=120)
            self.assertEqual(failed.returncode, 1, failed.stdout + failed.stderr)
            self.assertIn(f"retrying next run ({run + 1}/8)", failed.stdout)
        self.assertEqual(self.statuses(), [])
        self.qualify()
        self.assert_one_status("failure", "installer audit: failed 8 runs in a row")

    def run_failing(self):
        result = subprocess.run(self.command(), env=self.environment(), capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        return result.stdout

    def test_persistent_gh_read_error_outside_the_gates_surfaces_after_eight_runs(self):
        self.gates = {"signed_missing": True}
        self.extra_env = {"FAKEGH_FAIL_ALL": "git/ref/heads/main"}
        for run in range(7):
            self.assertIn(f"GitHub: retrying next run ({run + 1}/8)", self.run_failing())
        self.assertEqual(self.statuses(), [])
        self.qualify()
        self.assert_one_status("failure", "GitHub: failed 8 runs in a row")

    def test_each_step_counts_its_own_github_errors(self):
        # A 7-run outage in the CI gate reads, then one error in the dry run's read.
        self.extra_env = {"FAKEGH_FAIL_ALL": "actions/workflows/checks.yml"}
        for run in range(7):
            self.assertIn(f"CI gates: retrying next run ({run + 1}/8)", self.run_failing())
        self.extra_env = {"FAKEGH_FAIL_ONCE": "actions/workflows/checks.yml", "FAKEGH_FAIL_AT": "3"}
        self.assertIn("publisher dry run: retrying next run (1/8)", self.run_failing())
        self.assertEqual(self.statuses(), [])
        self.qualify()
        self.assert_one_status("success", "headset smoke 13/13")

    def test_inconsistent_run_list_while_dispatching_is_a_failure_not_a_crash(self):
        self.gates = {"signed_missing": True, "incomplete_workflow": "framey-sample-browser.yml"}
        result = self.qualify()
        self.assertNotIn("Traceback", result.stdout + result.stderr)
        self.assert_one_status("failure", "CI gate failed: incomplete or duplicate framey-sample-browser.yml")

    def test_transient_github_error_posts_nothing_and_the_next_run_qualifies(self):
        self.extra_env = {"FAKEGH_FAIL_ONCE": "actions/workflows/checks.yml"}
        failed = subprocess.run(self.command(), env=self.environment(), capture_output=True, text=True, timeout=120)
        self.assertEqual(failed.returncode, 1, failed.stdout + failed.stderr)
        self.assertIn("retrying next run", failed.stdout)
        self.assertEqual(self.statuses(), [])
        self.qualify()
        self.assert_one_status("success", "headset smoke 13/13")

    # --- failure

    def test_failed_gate_is_failure_without_touching_the_headset(self):
        self.gates = {"bad_job": "e2e", "bad_job_conclusion": "failure"}
        self.qualify()
        self.assert_one_status("failure", "CI gate failed: run 501 attempt 1 has unfinished, failed")
        self.assertEqual(self.calls("ssh.log"), [])
        self.qualify()
        self.assertEqual(len(self.statuses()), 1)

    def test_path_filtered_run_missing_after_main_moved_is_failure(self):
        self.gates = {"ownership_missing": True, "main_head": "c" * 40}
        self.qualify()
        self.assert_one_status("failure", "syncthing-candidate.yml never ran at the release commit")
        self.assertFalse(any(call[-1:] == ["ref=main"] for call in self.calls("gh.log")))

    def test_failed_audit_is_failure_before_the_headset(self):
        self.extra_env = {"FAKE_AUDIT": "fail"}
        self.qualify()
        self.assert_one_status("failure", "installer audit failed: asset audit failed")
        self.assertFalse(self.smoke_started())

    def test_failed_smoke_step_is_failure_and_releases_the_lock(self):
        self.extra_env = {"FAKE_SMOKE": "fail"}
        self.qualify()
        self.assert_one_status("failure", "headset smoke failed: x86_64: install")
        self.assertFalse(self.lock.exists())
        self.assertFalse((self.state / "runs" / self.commit / "smoke-result.json").exists())

    def test_stop_signal_mid_smoke_releases_the_lock_and_posts_nothing(self):
        self.extra_env = {"FAKE_SMOKE": "hang"}
        child = subprocess.Popen(self.command(), env=self.environment(), stdout=subprocess.PIPE,
                                 stderr=subprocess.STDOUT, text=True)
        self.addCleanup(self._cleanup_child, child)
        deadline = time.monotonic() + 60
        while not self.smoke_started() and time.monotonic() < deadline:
            time.sleep(0.1)
        self.assertTrue(self.smoke_started())
        self.assertTrue(self.lock.exists())
        child.send_signal(signal.SIGTERM)
        output, _ = child.communicate(timeout=60)
        self.assertEqual(child.returncode, 130, output)
        self.assertFalse(self.lock.exists(), output)
        self.assertEqual(self.statuses(), [])

    def test_stop_signal_while_the_smoke_takes_its_lock_still_releases_it(self):
        # The lock exists on the headset 3 s before the smoke hears so: a SIGINT in
        # that gap would escape frame_smoke.py before its lock-releasing finally.
        self.extra_env = {"FAKE_SMOKE": "hang", "FAKESSH_LOCK_REPLY_DELAY": "3"}
        child = subprocess.Popen(self.command(), env=self.environment(), stdout=subprocess.PIPE,
                                 stderr=subprocess.STDOUT, text=True)
        self.addCleanup(self._cleanup_child, child)
        deadline = time.monotonic() + 60
        while not self.lock.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue(self.lock.exists())
        self.assertFalse(self.smoke_started())
        child.send_signal(signal.SIGTERM)
        output, _ = child.communicate(timeout=60)
        self.assertEqual(child.returncode, 130, output)
        self.assertFalse(self.lock.exists(), output)
        self.assertEqual(self.statuses(), [])

    def test_stop_signal_while_a_failed_smoke_releases_its_lock_waits_for_the_release(self):
        # run_smoke raises, so no "==> N passed" line precedes the 3 s release.
        self.extra_env = {"FAKE_SMOKE": "error", "FAKESSH_RELEASE_CONNECT_DELAY": "3"}
        child = subprocess.Popen(self.command(), env=self.environment(), stdout=subprocess.PIPE,
                                 stderr=subprocess.STDOUT, text=True)
        self.addCleanup(self._cleanup_child, child)
        deadline = time.monotonic() + 60
        while not self.smoke_started() and time.monotonic() < deadline:
            time.sleep(0.02)
        time.sleep(0.8)   # the release ssh is now connecting
        self.assertTrue(self.lock.exists())
        child.send_signal(signal.SIGTERM)
        output, _ = child.communicate(timeout=60)
        self.assertEqual(child.returncode, 130, output)
        self.assertFalse(self.lock.exists(), output)
        self.assertEqual(self.statuses(), [])

    def test_lock_left_by_the_smoke_is_released_with_its_own_token(self):
        self.extra_env = {"FAKE_SMOKE": "strand"}   # its lock mkdir answers at once
        result = self.qualify()
        self.assertIn("the smoke left its own headset lock", result.stdout)
        self.assertFalse(self.lock.exists())
        self.assert_one_status("success", "headset smoke 13/13")

    def test_lock_the_smoke_could_not_release_is_released_and_retried(self):
        clock = ('import runpy, sys, time; sys.argv.pop(0); '
                 'time.gmtime = lambda: time.struct_time((2026, 12, 11, 12, 0, 0, 4, 345, 0)); '
                 'runpy.run_path(sys.argv[0], run_name="__main__")')
        command = self.command()
        self.command = lambda: [sys.executable, "-c", clock, *command[1:]]
        self.extra_env = {"FAKE_SMOKE": "release-fails"}
        out = self.run_failing()
        self.assertIn("headset smoke lock: retrying next run (1/8)", out)
        self.assertIn("the qualifier released it", out)
        self.assertFalse(self.lock.exists())
        self.assertEqual(self.statuses(), [])
        folder = self.state / "runs" / self.commit
        [failed] = folder.glob("smoke-20261211T120000Z*/result.json")
        evidence = failed.read_bytes()
        self.assertFalse((folder / "smoke-result.json").exists())
        self.extra_env = {}
        self.qualify()
        self.assert_one_status("success", "headset smoke 13/13")
        self.assertEqual(failed.read_bytes(), evidence)
        [passed] = set(folder.glob("smoke-20261211T120000Z*/result.json")) - {failed}
        self.assertEqual((folder / "smoke-result.json").read_bytes(), passed.read_bytes())

    @staticmethod
    def _cleanup_child(child, new_session=False):
        if child.poll() is None:
            if new_session:
                try:
                    os.killpg(child.pid, signal.SIGKILL)
                except OSError:
                    try:
                        child.kill()
                    except OSError:
                        pass
            else:
                try:
                    child.kill()
                except OSError:
                    pass
            try:
                child.wait(timeout=10)
            except subprocess.TimeoutExpired:
                pass
        for stream in (child.stdout, child.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass

    def start_qualifier(self, *args):
        child = subprocess.Popen(self.command(*args), env=self.environment(), stdout=subprocess.PIPE,
                                 stderr=subprocess.STDOUT, text=True)
        self.addCleanup(self._cleanup_child, child)
        return child

    def read_until_text(self, child, marker, timeout=60):
        fd = child.stdout.fileno()
        deadline = time.monotonic() + timeout
        buf = b""
        with selectors.DefaultSelector() as sel:
            sel.register(fd, selectors.EVENT_READ)
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self.fail(
                        f"timed out after {timeout}s waiting for {marker!r} in qualifier output:\n"
                        + buf.decode("utf-8", errors="replace")
                    )
                if not sel.select(remaining):
                    continue
                chunk = os.read(fd, 4096)
                if not chunk:
                    return buf.decode("utf-8", errors="replace"), False
                buf += chunk
                text = buf.decode("utf-8", errors="replace")
                if marker in text:
                    return text, True

    @staticmethod
    def _terminate_process_group(child):
        """Force-kill child's process group before reaping so child.pid cannot be reused."""
        if child.returncode is not None:
            return
        try:
            os.killpg(child.pid, signal.SIGKILL)
        except OSError:
            try:
                child.kill()
            except OSError:
                pass

    def run_isolated_python(self, script, *args, timeout=30, startup_timeout=30, env=None):
        """Run a self-signaling test body in a fresh child process with bounded diagnostics.

        Earlier tests in a shared unittest discover process may leave unblocked
        background threads alive; an in-process os.kill(os.getpid(), ...) inside
        stops_held() can then be consumed by another thread between sigpending()
        and sigwait(), hanging the test runner indefinitely.

        A child-local faulthandler.dump_traceback_later() watchdog (with stop signals
        blocked on its C thread) writes nonfatal stack diagnostics to a dedicated
        control pipe and exits without SIGABRT. Waiting for the child's READY line
        separates cold interpreter startup (bounded by startup_timeout) from script
        execution (bounded by timeout plus a short teardown grace).
        """
        teardown_grace = 5.0
        ctrl_r, ctrl_w = os.pipe()
        command = [
            sys.executable,
            "-X",
            "faulthandler",
            "-c",
            ISOLATED_PYTHON_BOOTSTRAP,
            str(ctrl_w),
            str(timeout),
            script,
            *args,
        ]
        try:
            child = subprocess.Popen(
                command,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                pass_fds=(ctrl_w,),
                start_new_session=True,
            )
        except Exception:
            os.close(ctrl_r)
            os.close(ctrl_w)
            raise
        os.close(ctrl_w)
        self.addCleanup(self._cleanup_child, child, True)

        out_chunks = []
        err_chunks = []
        ctrl_buf = bytearray()
        diag_chunks = []
        ready = False
        timed_out = False
        timeout_stage = None
        ctrl_closed = False

        def drain_remaining(sel, streams, grace=1.0):
            drain_deadline = time.monotonic() + grace
            while streams:
                remaining = drain_deadline - time.monotonic()
                if remaining <= 0:
                    break
                events = sel.select(remaining)
                if not events:
                    break
                for key, _ in events:
                    fd = key.fd
                    kind = key.data
                    try:
                        chunk = os.read(fd, 4096)
                    except OSError:
                        chunk = b""
                    if not chunk:
                        sel.unregister(fd)
                        streams.pop(fd, None)
                    elif kind == "out":
                        out_chunks.append(chunk)
                    elif kind == "err":
                        err_chunks.append(chunk)
                    elif kind == "ctrl":
                        if ready:
                            diag_chunks.append(chunk)
                        else:
                            ctrl_buf.extend(chunk)

        try:
            with selectors.DefaultSelector() as sel:
                streams = {
                    child.stdout.fileno(): "out",
                    child.stderr.fileno(): "err",
                    ctrl_r: "ctrl",
                }
                for fd, kind in streams.items():
                    sel.register(fd, selectors.EVENT_READ, kind)

                deadline = time.monotonic() + startup_timeout
                while streams:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        timed_out = True
                        timeout_stage = "execution" if ready else "startup"
                        break
                    events = sel.select(remaining)
                    if not events:
                        continue
                    for key, _ in events:
                        fd = key.fd
                        kind = key.data
                        try:
                            chunk = os.read(fd, 4096)
                        except OSError:
                            chunk = b""
                        if not chunk:
                            sel.unregister(fd)
                            streams.pop(fd, None)
                            if kind == "ctrl":
                                ctrl_closed = True
                            continue
                        if kind == "out":
                            out_chunks.append(chunk)
                        elif kind == "err":
                            err_chunks.append(chunk)
                        else:
                            if not ready:
                                ctrl_buf.extend(chunk)
                                nl = ctrl_buf.find(b"\n")
                                if nl != -1:
                                    ready_line = bytes(ctrl_buf[:nl])
                                    rest = bytes(ctrl_buf[nl + 1:])
                                    ctrl_buf.clear()
                                    if ready_line != b"READY":
                                        diag_chunks.append(ready_line + b"\n" + rest)
                                    else:
                                        ready = True
                                        deadline = time.monotonic() + timeout + teardown_grace
                                        if rest:
                                            diag_chunks.append(rest)
                            else:
                                diag_chunks.append(chunk)
                    if ctrl_closed and diag_chunks:
                        # Watchdog wrote diagnostics and exited; stop waiting on any
                        # grandchild that might still hold stdout/stderr open.
                        timed_out = True
                        timeout_stage = "execution"
                        break

                if diag_chunks:
                    timed_out = True
                    timeout_stage = timeout_stage or "execution"

                if timed_out:
                    self._terminate_process_group(child)
                    drain_remaining(sel, streams, grace=1.0)
                    try:
                        child.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        pass
                else:
                    try:
                        child.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        timed_out = True
                        timeout_stage = "execution" if ready else "startup"
                        self._terminate_process_group(child)
                        drain_remaining(sel, streams, grace=1.0)
                        try:
                            child.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            pass
        finally:
            try:
                os.close(ctrl_r)
            except OSError:
                pass
            self._cleanup_child(child, new_session=True)

        out = b"".join(out_chunks).decode("utf-8", errors="replace")
        err = b"".join(err_chunks).decode("utf-8", errors="replace")
        diag = b"".join(diag_chunks).decode("utf-8", errors="replace")

        if timed_out:
            if timeout_stage == "startup":
                self.fail(
                    f"isolated signal child timed out during startup after {startup_timeout}s\n"
                    f"stdout:\n{out}\nstderr:\n{err}\nfaulthandler:\n{diag}"
                )
            self.fail(
                f"isolated signal child timed out after {timeout}s\n"
                f"stdout:\n{out}\nstderr:\n{err}\nfaulthandler:\n{diag}"
            )
        return subprocess.CompletedProcess(command, child.returncode, out, err)

    def test_stop_signal_while_the_qualifier_releases_a_left_lock_waits_for_it(self):
        self.extra_env = {"FAKE_SMOKE": "strand", "FAKESSH_RELEASE_CONNECT_DELAY": "3"}
        child = self.start_qualifier()
        seen, found = self.read_until_text(child, "the smoke left its own headset lock", timeout=60)
        self.assertTrue(found, seen)
        child.send_signal(signal.SIGTERM)
        output, _ = child.communicate(timeout=60)
        self.assertEqual(child.returncode, 130, seen + output)
        self.assertFalse(self.lock.exists(), seen + output)
        self.assertEqual(self.statuses(), [])

    def test_stop_signal_during_a_stdout_write_does_not_break_the_write(self):
        # The race from CI, forced: the signal arrives inside a write to the real
        # buffered stdout. A handler that wrote there raised "reentrant call inside
        # BufferedWriter". Inside a held section no handler runs; outside one the
        # handler raises Interrupted without writing. Run in an isolated child with
        # pthread_kill targeting the test thread so watchdog or runtime threads
        # cannot divert SIGTERM away from stops_held()'s sigwait().
        for held in (True, False):
            with self.subTest(held=held):
                result = self.run_isolated_python(
                    SIGNAL_DURING_STDOUT_WRITE, str(QUALIFIER), "1" if held else "0", timeout=30
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                data = json.loads(result.stdout)
                self.assertTrue(data["sent"])
                self.assertIn("stop signal 15", data["message"])
                if held:
                    self.assertIn("while releasing a lock", data["message"])
                    self.assertIn("releasing it", data["written"])
                else:
                    self.assertEqual(data["message"], "stop signal 15")

    def test_isolated_self_signal_tests_succeed_with_unblocked_background_threads(self):
        # Regression: unblocked accept() daemon threads in the runner process (as left
        # by earlier socket tests in unittest discover) must not deadlock or interfere
        # with the isolated self-signal checks.
        stop = threading.Event()
        socks = []
        threads = []
        try:
            for _ in range(3):
                sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                sock.bind(("127.0.0.1", 0))
                sock.listen(1)
                socks.append(sock)

                def _accept_loop(s=sock):
                    while not stop.is_set():
                        try:
                            conn, _ = s.accept()
                            conn.close()
                        except OSError:
                            break

                thread = threading.Thread(target=_accept_loop, daemon=True)
                thread.start()
                threads.append(thread)

            for _ in range(5):
                for held in (True, False):
                    result = self.run_isolated_python(
                        SIGNAL_DURING_STDOUT_WRITE, str(QUALIFIER), "1" if held else "0", timeout=15
                    )
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    data = json.loads(result.stdout)
                    self.assertTrue(data["sent"])
                    self.assertIn("stop signal 15", data["message"])
                    if held:
                        self.assertIn("while releasing a lock", data["message"])
                        self.assertIn("releasing it", data["written"])
                    else:
                        self.assertEqual(data["message"], "stop signal 15")
                result = self.run_isolated_python(
                    SIGNAL_IN_HELD_TRANSIENT, str(QUALIFIER), str(self.state), self.commit, timeout=15
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                data = json.loads(result.stdout)
                self.assertIn("stop signal 2", data["message"])
                self.assertIn("during the CI check; no status posted", data["message"])
        finally:
            stop.set()
            for sock in socks:
                try:
                    with socket.create_connection(sock.getsockname(), timeout=1):
                        pass
                except OSError:
                    pass
                try:
                    sock.close()
                except OSError:
                    pass
            for thread in threads:
                thread.join(timeout=5)
                self.assertFalse(thread.is_alive())

    def test_isolated_self_signal_tests_target_main_thread_with_child_background_threads(self):
        # Regression: even if unblocked background threads exist inside the child
        # process itself (which caused process-directed os.kill(os.getpid(), SIGTERM)
        # to miss stops_held()'s sigpending()/sigwait() on Darwin), pthread_kill
        # delivers held and unheld signals reliably to the main test thread.
        child_bg_prefix = (
            "import signal as _s, threading as _t\n"
            "_s.pthread_sigmask(_s.SIG_UNBLOCK, {_s.SIGINT, _s.SIGTERM, _s.SIGHUP})\n"
            "_ready = [_t.Event() for _ in range(2)]\n"
            "_hold = _t.Event()\n"
            "for _ev in _ready:\n"
            "    _t.Thread(target=lambda e=_ev: (e.set(), _hold.wait()), daemon=True).start()\n"
            "for _ev in _ready:\n"
            "    _ev.wait(timeout=5)\n"
        )
        for held in (True, False):
            with self.subTest(held=held):
                result = self.run_isolated_python(
                    child_bg_prefix + SIGNAL_DURING_STDOUT_WRITE,
                    str(QUALIFIER),
                    "1" if held else "0",
                    timeout=15,
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                data = json.loads(result.stdout)
                self.assertTrue(data["sent"])
                self.assertIn("stop signal 15", data["message"])
                if held:
                    self.assertIn("while releasing a lock", data["message"])
                    self.assertIn("releasing it", data["written"])
                else:
                    self.assertEqual(data["message"], "stop signal 15")
        result = self.run_isolated_python(
            child_bg_prefix + SIGNAL_IN_HELD_TRANSIENT,
            str(QUALIFIER),
            str(self.state),
            self.commit,
            timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        data = json.loads(result.stdout)
        self.assertIn("stop signal 2", data["message"])
        self.assertIn("during the CI check; no status posted", data["message"])
        self.assertFalse((self.state / "runs" / self.commit / "transient.json").exists())

    def test_isolated_signal_child_timeout_dumps_traceback_and_cleans_up(self):
        # Negative control: a child genuinely stuck in sigwait() is bounded by timeout,
        # emits a faulthandler traceback naming sigwait, and leaves no live process.
        pid_file = self.dir / "hung-child.pid"
        hang_script = (
            "import os, signal, sys\n"
            "with open(sys.argv[1], 'w', encoding='utf-8') as f:\n"
            "    f.write(str(os.getpid()))\n"
            "signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})\n"
            "signal.sigwait({signal.SIGTERM})\n"
        )
        started = time.monotonic()
        with self.assertRaises(AssertionError) as failure:
            self.run_isolated_python(hang_script, str(pid_file), timeout=0.5)
        elapsed = time.monotonic() - started
        message = str(failure.exception)
        self.assertIn("isolated signal child timed out after 0.5s", message)
        self.assertIn("sigwait", message)
        self.assertLess(elapsed, 10.0)
        hung_pid = int(pid_file.read_text())
        with self.assertRaises(ProcessLookupError):
            os.kill(hung_pid, 0)

    def test_isolated_signal_child_delayed_startup_still_dumps_sigwait_traceback(self):
        # Cold/slow interpreter startup exceeding the execution timeout must still wait
        # for child readiness, then fire the child-local faulthandler watchdog on sigwait.
        delay_dir = self.dir / "slow-startup"
        delay_dir.mkdir()
        marker_file = self.dir / "slow-startup.ran"
        (delay_dir / "sitecustomize.py").write_text(
            "import time\n"
            f"with open({str(marker_file)!r}, 'w', encoding='utf-8') as f:\n"
            "    f.write('1')\n"
            "time.sleep(0.8)\n",
            encoding="utf-8",
        )
        env = dict(os.environ)
        existing_pp = env.get("PYTHONPATH")
        env["PYTHONPATH"] = (
            f"{delay_dir}{os.pathsep}{existing_pp}" if existing_pp else str(delay_dir)
        )
        pid_file = self.dir / "delayed-hung-child.pid"
        hang_script = (
            "import os, signal, sys\n"
            "with open(sys.argv[1], 'w', encoding='utf-8') as f:\n"
            "    f.write(str(os.getpid()))\n"
            "signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})\n"
            "signal.sigwait({signal.SIGTERM})\n"
        )
        started = time.monotonic()
        with self.assertRaises(AssertionError) as failure:
            self.run_isolated_python(
                hang_script, str(pid_file), timeout=0.5, startup_timeout=10, env=env
            )
        elapsed = time.monotonic() - started
        message = str(failure.exception)
        self.assertTrue(marker_file.exists())
        self.assertIn("isolated signal child timed out after 0.5s", message)
        self.assertIn("sigwait", message)
        self.assertGreaterEqual(elapsed, 1.2)
        self.assertLess(elapsed, 10.0)
        hung_pid = int(pid_file.read_text())
        with self.assertRaises(ProcessLookupError):
            os.kill(hung_pid, 0)

    def test_isolated_signal_child_startup_hang_is_bounded_and_cleans_up(self):
        # A child that hangs during interpreter startup before sending READY must be
        # bounded by startup_timeout, force-killed, and reaped.
        hang_dir = self.dir / "hang-startup"
        hang_dir.mkdir()
        pid_file = self.dir / "startup-hung-child.pid"
        (hang_dir / "sitecustomize.py").write_text(
            "import os, signal\n"
            f"with open({str(pid_file)!r}, 'w', encoding='utf-8') as f:\n"
            "    f.write(str(os.getpid()))\n"
            "signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})\n"
            "signal.sigwait({signal.SIGTERM})\n",
            encoding="utf-8",
        )
        env = dict(os.environ)
        existing_pp = env.get("PYTHONPATH")
        env["PYTHONPATH"] = (
            f"{hang_dir}{os.pathsep}{existing_pp}" if existing_pp else str(hang_dir)
        )
        started = time.monotonic()
        with self.assertRaises(AssertionError) as failure:
            self.run_isolated_python(
                "print('unreachable')", timeout=0.5, startup_timeout=1.0, env=env
            )
        elapsed = time.monotonic() - started
        message = str(failure.exception)
        self.assertIn("isolated signal child timed out during startup after 1.0s", message)
        self.assertLess(elapsed, 10.0)
        hung_pid = int(pid_file.read_text())
        with self.assertRaises(ProcessLookupError):
            os.kill(hung_pid, 0)

    def signal_at(self, method, *args, timeout=120):
        wrapper = self.dir / "signal_at.py"
        wrapper.write_text(SIGNAL_AT)
        command = [sys.executable, str(wrapper), str(QUALIFIER), method] + self.command(*args)[2:]
        return subprocess.run(command, env=self.environment(), capture_output=True, text=True, timeout=timeout)

    def test_stop_signal_just_before_the_smoke_starts_never_starts_it(self):
        result = self.signal_at("run_smoke")
        self.assertEqual(result.returncode, 130, result.stdout + result.stderr)
        self.assertIn("stop signal 15 received before the smoke started", result.stdout)
        self.assertFalse(self.smoke_started())
        self.assertFalse(any("frame-test.lock" in " ".join(call) for call in self.calls("ssh.log")))
        self.assertEqual(self.statuses(), [])

    def test_second_stop_signal_while_logging_the_stop_still_exits_130(self):
        self.extra_env = {"SECOND_SIGNAL_AT_STOPPED_LOG": "1"}
        result = self.signal_at("run_smoke")
        self.assertEqual(result.returncode, 130, result.stdout + result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertIn("stopped: stop signal 15 received before the smoke started", result.stdout)

    def test_stop_signal_while_a_smoke_failure_is_raised_posts_nothing(self):
        self.extra_env = {"FAKE_SMOKE": "deaf", "SIGNAL_AT_FAILURE": "did not stop and was killed"}
        result = self.signal_at("-", "--smoke-timeout", "8", "--smoke-stop-grace", "1")
        self.assertEqual(result.returncode, 130, result.stdout + result.stderr)
        self.assertIn("stop signal 15 received during the smoke", result.stdout)
        self.assertEqual(self.statuses(), [])
        self.assertFalse(self.lock.exists())

    def test_killed_smoke_leaves_no_ssh_call_to_take_the_lock_later(self):
        # The smoke is killed while its lock mkdir is still connecting; an
        # orphaned ssh would create the lock after the qualifier looked.
        self.extra_env = {"FAKESSH_LOCK_CONNECT_DELAY": "4"}
        self.qualify("--smoke-timeout", "1", "--smoke-stop-grace", "1")
        self.assert_one_status("failure", "headset smoke did not stop and was killed")
        time.sleep(6)   # past the 4 s an orphaned ssh would take to reach the headset
        self.assertFalse(self.lock.exists())

    def test_stop_signal_while_an_error_is_handled_still_exits_130(self):
        self.extra_env = {"ERROR_THEN_SIGNAL_IN_HANDLER": "1"}
        result = self.signal_at("-")
        self.assertEqual(result.returncode, 130, result.stdout + result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertIn("stopped: stop signal 15", result.stdout)

    @unittest.skipUnless(os.path.exists("/proc/self/status") and os.path.exists("/bin/bash"),
                         "Linux /proc and bash required")
    def test_every_gh_call_starts_with_stop_signals_unblocked(self):
        # bash as /bin/sh (as on macOS) passes a blocked signal mask on; the CI
        # gate's gh calls run while stops are held.
        shells = self.dir / "bash-as-sh"
        shells.mkdir()
        (shells / "sh").symlink_to("/bin/bash")
        self.extra_env = {"FAKEGH_SIGBLK_LOG": str(self.dir / "sigblk.log")}
        env = self.environment()
        env["PATH"] = os.pathsep.join([str(ROOT / "tests" / "fakegh"), str(ROOT / "tests" / "fakessh"),
                                       str(shells), os.environ["PATH"]])
        result = subprocess.run(self.command(), env=env, capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        rows = (self.dir / "sigblk.log").read_text().splitlines()
        self.assertTrue(any("git/ref/tags" in row for row in rows), rows)
        blocked = [row for row in rows if int(row.split()[0], 16) & ((1 << 0) | (1 << 1) | (1 << 14))]
        self.assertEqual(blocked, [])

    def test_stop_signal_during_startup_exits_130(self):
        # A stop that arrives while the script still loads: pending when it starts.
        launcher = ("import os, signal, sys; signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM}); "
                    "os.kill(os.getpid(), signal.SIGTERM); os.execv(sys.executable, [sys.executable] + sys.argv[1:])")
        result = subprocess.run([sys.executable, "-c", launcher] + self.command()[1:], env=self.environment(),
                                capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 130, result.stdout + result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertIn("stopped: stop signal 15", result.stdout)
        self.assertEqual(self.statuses(), [])

    def test_stop_signal_inside_subprocess_waiting_does_not_hang(self):
        self.extra_env = {"SIGNAL_IN_WAITPID_LOCK": "1"}
        result = self.signal_at("-", timeout=60)   # the hang never ended on its own
        self.assertEqual(result.returncode, 130, result.stdout + result.stderr)
        self.assertIn("stopped: stop signal 1", result.stdout)
        self.assertEqual(self.statuses(), [])

    def test_a_stop_that_kills_a_gate_read_does_not_use_up_a_retry(self):
        # A terminal ^C reaches the gate's gh too; that dead read is not GitHub's fault.
        self.extra_env = {"FAKEGH_FAIL_ALL": "actions/workflows/checks.yml"}
        for run in range(7):
            self.assertIn(f"CI gates: retrying next run ({run + 1}/8)", self.run_failing())
        record = self.state / "runs" / self.commit / "transient.json"
        before = record.read_text()
        result = self.run_isolated_python(
            SIGNAL_IN_HELD_TRANSIENT, str(QUALIFIER), str(self.state), self.commit, timeout=30
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        data = json.loads(result.stdout)
        self.assertIn("stop signal 2", data["message"])
        self.assertIn("during the CI check; no status posted", data["message"])
        self.assertEqual(record.read_text(), before)

    def test_stop_with_stdout_gone_still_stops_the_smoke_and_frees_the_lock(self):
        # ^C on `qualifier | tee log`: the pipe's reader is gone, so every write
        # fails; the stop must still reach the smoke and free its lock.
        self.extra_env = {"FAKE_SMOKE": "hang"}
        child = subprocess.Popen(self.command(), env=self.environment(), stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, text=True)
        self.addCleanup(self._cleanup_child, child)
        deadline = time.monotonic() + 60
        while not self.smoke_started() and time.monotonic() < deadline:
            time.sleep(0.05)
        smoke_pid = int((self.headset / "smoke-started").read_text().split()[1])
        child.stdout.close()   # the reader goes away
        child.send_signal(signal.SIGINT)
        _, errors = child.communicate(timeout=60)
        self.assertEqual(child.returncode, 130, errors)
        self.assertNotIn("Traceback", errors)
        self.assertFalse(self.lock.exists())
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                os.kill(smoke_pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.05)
        with self.assertRaises(ProcessLookupError):
            os.kill(smoke_pid, 0)
        self.assertEqual(self.statuses(), [])

    def test_signal_handler_raises_only_once(self):
        qualifier_module = runpy.run_path(str(QUALIFIER), run_name="release_qualifier")
        with self.assertRaises(qualifier_module["Interrupted"]):
            qualifier_module["on_stop"](signal.SIGINT, None)
        self.assertIsNone(qualifier_module["on_stop"](signal.SIGINT, None))

    def test_stop_signal_during_the_status_post_says_it_may_be_posted(self):
        self.extra_env = {"SIGNAL_IN_FUNCTION": "post_status"}
        result = self.signal_at("-")
        self.assertEqual(result.returncode, 130, result.stdout + result.stderr)
        self.assertIn("received while the status was being posted; it may be on GitHub", result.stdout)
        self.assertNotIn("no status posted", result.stdout)
        self.assertEqual(len(self.statuses()), 1)

    def test_stop_signal_after_the_run_finished_still_exits_130(self):
        self.extra_env = {"SIGNAL_AFTER_MAIN": "1"}
        result = self.signal_at("-")
        self.assertEqual(result.returncode, 130, result.stdout + result.stderr)
        self.assertIn("stopped: stop signal 15", result.stdout)
        self.assertNotIn("no status posted", result.stdout)
        self.assertNotIn("Traceback", result.stderr)

    def test_stop_signal_while_the_smoke_is_being_started_kills_it_before_its_lock(self):
        self.extra_env = {"SIGNAL_IN_SMOKE_POPEN": "1"}
        result = self.signal_at("-")
        self.assertEqual(result.returncode, 130, result.stdout + result.stderr)
        self.assertIn("stop signal 15 received during the smoke; no status posted", result.stdout)
        self.assertFalse(self.smoke_started())
        self.assertFalse(any("mkdir /tmp/frame-test.lock" in " ".join(call) for call in self.calls("ssh.log")))
        self.assertFalse(self.lock.exists())
        self.assertEqual(self.statuses(), [])

    def test_stop_signal_during_a_command_leaves_none_of_its_processes(self):
        self.extra_env = {"FAKE_AUDIT": "hang", "FAKE_AUDIT_CHILD": str(self.dir / "audit-child")}
        child = self.start_qualifier()
        deadline = time.monotonic() + 60
        while not (self.dir / "audit-child").exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        grandchild = int((self.dir / "audit-child").read_text())
        child.send_signal(signal.SIGTERM)
        output, _ = child.communicate(timeout=60)
        self.assertEqual(child.returncode, 130, output)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                os.kill(grandchild, 0)
            except ProcessLookupError:
                break
            time.sleep(0.05)
        with self.assertRaises(ProcessLookupError):
            os.kill(grandchild, 0)
        self.assertEqual(self.statuses(), [])

    def test_stop_signal_after_the_smoke_exits_still_releases_its_lock(self):
        # The smoke has exited holding its lock; the signal lands as the qualifier
        # starts to release it, after self.child is reset.
        self.extra_env = {"FAKE_SMOKE": "strand"}
        result = self.signal_at("release_stranded")
        self.assertEqual(result.returncode, 130, result.stdout + result.stderr)
        self.assertIn("the smoke left its own headset lock", result.stdout)
        self.assertIn("stop signal 15 received during the smoke", result.stdout)
        self.assertFalse(self.lock.exists(), result.stdout)
        self.assertEqual(self.statuses(), [])

    def test_smoke_killed_after_the_grace_still_has_its_lock_released(self):
        self.extra_env = {"FAKE_SMOKE": "deaf"}
        # Long enough for the smoke to hold its lock before it times out, even on a loaded runner.
        self.qualify("--smoke-timeout", "8", "--smoke-stop-grace", "1")
        self.assert_one_status("failure", "headset smoke did not stop and was killed; the qualifier released its lock")
        self.assertFalse(self.lock.exists())

    def test_stop_signal_posts_nothing_even_when_the_lock_cannot_be_released(self):
        self.extra_env = {"FAKE_SMOKE": "stuck-hang"}
        self.addCleanup(lambda: self.lock.exists() and self.lock.chmod(0o755))
        child = self.start_qualifier()
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline and not (
                self.lock.exists() and self.lock.stat().st_mode & 0o777 == 0o555):
            time.sleep(0.05)
        child.send_signal(signal.SIGTERM)
        output, _ = child.communicate(timeout=60)
        self.assertEqual(child.returncode, 130, output)
        self.assertIn("is still held and could not be released", output)
        self.assertEqual(self.statuses(), [])

    def test_lock_left_by_another_owner_is_never_touched(self):
        # The smoke cannot take a busy lock, so its token never owns it.
        self.lock.mkdir()
        (self.lock / "owner").write_text("frame-smoke-0123456789abcdef0123")
        self.qualify()
        self.assertEqual((self.lock / "owner").read_text(), "frame-smoke-0123456789abcdef0123")

    def test_smoke_timeout_while_it_takes_its_lock_still_releases_it(self):
        self.extra_env = {"FAKE_SMOKE": "hang", "FAKESSH_LOCK_REPLY_DELAY": "3"}
        self.qualify("--smoke-timeout", "0.5")
        self.assert_one_status("failure", "headset smoke timed out")
        self.assertFalse(self.lock.exists())

    def test_smoke_timeout_is_failure_and_releases_the_lock(self):
        self.extra_env = {"FAKE_SMOKE": "hang"}
        self.qualify("--smoke-timeout", "2")
        self.assert_one_status("failure", "headset smoke timed out")
        self.assertFalse(self.lock.exists())

    # --- which release

    def public_release(self):
        candidate = published("v9.8.7", rid=42)
        installers = candidate["assets"][:-1]
        sums = "".join(f"{asset['digest'][7:]}  {asset['name']}\n" for asset in installers).encode()
        (self.dir / "200").write_bytes(sums)
        data = json.dumps({"version": "9.8.7", "page": candidate["html_url"], "notes": candidate["body"],
                           "assets": [{key: asset[key] for key in ("name", "digest", "size")}
                                      for asset in installers]}).encode()
        (self.dir / "300").write_bytes(data)
        candidate["assets"].append({"id": 300, "name": "update.json", "size": len(data),
                                    "digest": "sha256:" + hashlib.sha256(data).hexdigest()})
        self.audit = dict(asset_audit(candidate), draftAtAudit=False, updateManifest={
            "version": "9.8.7", "installers": 10, "sha256": hashlib.sha256(data).hexdigest()})
        self.extra_env["FAKEGH_PUBLIC_ASSETS"] = str(self.dir)
        self.releases = [published(), candidate]
        return candidate

    def test_published_release_qualifies_through_the_publishers_refusal(self):
        self.public_release()
        result = self.qualify("--tag", "v9.8.7")
        self.assert_one_status("success", f"qualified release 42 SHA256SUMS {self.sums()} (published; smoke 13/13)")
        self.assertIn("is already published", result.stdout)
        self.assert_no_release_change()

    def test_public_success_rechecks_small_files_without_repeating_audit_or_smoke(self):
        candidate = self.public_release()
        self.qualify("--tag", "v9.8.7")
        self.extra_env["FAKE_AUDIT"] = "fail"
        before = len(self.calls("gh.log"))
        ssh = self.calls("ssh.log")
        self.qualify("--tag", "v9.8.7")
        downloads = [call[-1].split("/")[-1] for call in self.calls("gh.log")[before:]
                     if "Accept: application/octet-stream" in call]
        self.assertCountEqual(downloads, ["200", "300"])
        self.extra_env["FAKEGH_FAIL_ONCE"] = "releases/assets/300"
        result = subprocess.run(self.command("--tag", "v9.8.7"), env=self.environment(),
                                capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("GitHub: retrying next run (1/8)", result.stdout)
        self.assert_one_status("success", "published")
        self.qualify("--tag", "v9.8.7", "--force")
        self.assert_one_status("success", "published")
        self.assertEqual(self.calls("ssh.log"), ssh)
        candidate["body"] = "different notes"
        self.qualify("--tag", "v9.8.7")
        self.assertEqual(self.statuses()[0]["state"], "failure")
        self.assert_no_release_change()

    def test_missing_public_manifest_invalidates_matching_and_legacy_success(self):
        candidate = self.public_release()
        self.qualify("--tag", "v9.8.7")
        success = self.statuses()[0]
        candidate["assets"].pop()
        ssh = self.calls("ssh.log")
        for args, status in (([], success), (["--force"], success),
                             ([], dict(success, description="qualified: CI, installer audit, headset smoke 13/13"))):
            with self.subTest(args=args, status=status):
                (self.dir / "statuses.json").write_text(json.dumps([status]))
                self.qualify("--tag", "v9.8.7", *args)
                self.assertEqual(self.statuses()[0]["state"], "failure")
                self.assertEqual(self.calls("ssh.log"), ssh)
        self.assert_no_release_change()

    def test_no_draft_newer_than_the_latest_release_is_a_no_op(self):
        withdrawn = draft(name="Frame Control 9.9.0", rid=50)
        withdrawn["body"] = "> **WITHDRAWN** broken"
        self.releases = [published("v9.8.7", rid=42), draft(name="Frame Control 9.8.6", rid=43), withdrawn]
        result = self.qualify()
        self.assertIn("nothing to qualify", result.stdout)
        self.assertEqual(self.statuses(), [])
        self.assertEqual(self.calls("ssh.log"), [])
        self.assertTrue(all("statuses" not in " ".join(call) for call in self.calls("gh.log")))


if __name__ == "__main__":
    unittest.main()
