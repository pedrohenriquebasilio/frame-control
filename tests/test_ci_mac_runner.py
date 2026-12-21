"""Mac CI jobs on our own runner: which code it accepts, and which Simulator it creates."""
import sandbox  # noqa: F401  (first: keeps tests off real data and services)
import contextlib
import importlib.util
import io
import json
import os
import re
import signal
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent


def load(name):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def pull_request(repo):
    return {"pull_request": {"head": {"repo": repo}}}


class HookTests(unittest.TestCase):
    def run_hook(self, event_name, event, repository="saphid/frame-control", worker=None):
        """Runs in-process with the kill faked: on a CI runner a real refusal would end this job."""
        hook, status = load("ci-mac-runner-hook"), 0
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "event.json"
            path.write_text(event if isinstance(event, str) else json.dumps(event))
            env = {"GITHUB_EVENT_PATH": str(path), "GITHUB_EVENT_NAME": event_name, "GITHUB_REPOSITORY": repository}
            with mock.patch.dict(os.environ, env), mock.patch.object(hook, "job_process", return_value=worker), \
                    mock.patch.object(hook.os, "kill") as self.kill, contextlib.redirect_stderr(io.StringIO()):
                try:
                    hook.main()
                except SystemExit as stop:
                    status = stop.code
        return status

    def test_accepts_our_own_code(self):
        self.assertEqual(self.run_hook("push", {}), 0)
        self.assertEqual(self.run_hook("workflow_dispatch", {}), 0)
        self.assertEqual(self.run_hook("pull_request", pull_request({"full_name": "saphid/frame-control"})), 0)

    def test_refuses_everything_else(self):
        for name, event in (("pull_request", pull_request({"full_name": "someone/frame-control"})),
                            ("pull_request", pull_request(None)),   # a deleted fork
                            ("pull_request", {}), ("pull_request", []), ("pull_request", "not json"),
                            ("pull_request_target", pull_request({"full_name": "saphid/frame-control"})),
                            ("issue_comment", {})):
            with self.subTest(name=name, event=event):
                self.assertNotEqual(self.run_hook(name, event), 0)
        self.assertNotEqual(self.run_hook("push", {}, "someone/frame-control"), 0)

    @unittest.skipIf(os.name == "nt", "the hook runs on a Mac")
    def test_a_refusal_kills_only_its_own_job(self):
        self.assertNotEqual(self.run_hook("issue_comment", {}, worker=20), 0)
        self.kill.assert_called_once_with(20, signal.SIGKILL)
        self.assertEqual(self.run_hook("push", {}, worker=20), 0)
        self.kill.assert_not_called()
        tree = {40: (30, "python3"), 30: (20, "bash"), 20: (10, "Runner.Worker"), 10: (1, "Runner.Listener")}
        job_process = load("ci-mac-runner-hook").job_process
        self.assertEqual(job_process(40, tree.get), 20)
        self.assertIsNone(job_process(10, tree.get))


class SimulatorTests(unittest.TestCase):
    def runtime(self, version, phones, available=True, platform="iOS"):
        return {"identifier": f"com.apple.CoreSimulator.SimRuntime.{platform}-{version.replace('.', '-')}",
                "version": version, "isAvailable": available,
                "supportedDeviceTypes": [{"name": n, "identifier": n} for n in phones]}

    def test_newest_usable_runtime_and_phone(self):
        choose = load("ci-ios-simulator").choose
        old = self.runtime("9.3", ["iPhone 6"])
        new = self.runtime("26.5", ["iPhone 16", "iPhone 17 Pro", "iPad Pro"])
        self.assertEqual(choose([old, new]), (new["identifier"], "iPhone 17 Pro"))
        unusable = [self.runtime("27.1", ["iPhone Duo"]), self.runtime("28.0", ["iPhone 18"], available=False),
                    self.runtime("29.0", ["iPhone 19"], platform="watchOS")]
        self.assertEqual(choose(unusable + [new])[0], new["identifier"])
        with self.assertRaises(SystemExit):
            choose(unusable)

    @unittest.skipIf(os.name == "nt", "the ios job's step is a bash script")
    def test_a_simulator_left_behind_fails_the_job(self):
        workflow = (ROOT / ".github" / "workflows" / "checks.yml").read_text(encoding="utf-8")
        step = re.search(r"\n  ios:\n.*?- name: Build and test\n        run: \|\n(.*?)\n\n", workflow, re.S)[1]
        fakes = """
            python3() { echo TEST-UDID; }
            xcodebuild() { return "$TESTS"; }
            xcrun() { echo "$2 $3"; case $2 in shutdown) return 1;; delete) return "$DELETE";; esac; }
        """
        for tests, delete, status in ((0, 0, 0), (0, 7, 1), (65, 0, 65), (65, 7, 65)):
            with self.subTest(tests=tests, delete=delete):
                env = dict(os.environ, TESTS=str(tests), DELETE=str(delete), RUNNER_TEMP="/nonexistent",
                           GITHUB_RUN_ID="1", GITHUB_RUN_ATTEMPT="1")
                run = subprocess.run(["bash", "-e", "-c", fakes + textwrap.dedent(step)], cwd=ROOT, env=env,
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                self.assertEqual(run.returncode, status, run.stderr)
                self.assertIn(b"delete TEST-UDID", run.stdout)


if __name__ == "__main__":
    unittest.main()
