"""Mac CI jobs on our own runner: which code it accepts, and which Simulator it creates."""
import sandbox  # noqa: F401  (first: keeps tests off real data and services)
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HOOK = ROOT / "scripts" / "ci-mac-runner-hook.py"


def load(name):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def pull_request(repo):
    return {"pull_request": {"head": {"repo": repo}}}


class HookTests(unittest.TestCase):
    def run_hook(self, event_name, event, repository="saphid/frame-control"):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "event.json"
            path.write_text(event if isinstance(event, str) else json.dumps(event))
            env = dict(os.environ, GITHUB_EVENT_PATH=str(path), GITHUB_EVENT_NAME=event_name,
                       GITHUB_REPOSITORY=repository)
            return subprocess.run([sys.executable, str(HOOK)], env=env, stderr=subprocess.PIPE).returncode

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


if __name__ == "__main__":
    unittest.main()
