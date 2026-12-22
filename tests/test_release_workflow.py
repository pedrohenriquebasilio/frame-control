"""The "Create the draft release" step of .github/workflows/release.yml, taken out of
the workflow and run with bash (as Actions runs it) against a stand-in gh
(tests/fakegh/gh): a new draft's id comes straight from the POST even when the
release list doesn't show it yet (v0.4.2's first run), a rerun reuses the draft
found by tag_name, and a tag that isn't on GitHub stops it. Nothing here talks to
GitHub.

Run: python3 -m unittest discover -s tests
"""
import sandbox  # noqa: F401  (first: keeps tests off real data and services)
import json
import os
import shlex
import shutil
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

from release_writer_fixture import REF, workflow_checkout, writer_remote

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / ".github" / "workflows" / "release.yml"
FAKEGH = ROOT / "tests" / "fakegh"
STEP = "- name: Create the draft release"
UPLOAD_STEP = "- name: Upload to the release"
CHECKSUM_STEP = "- name: Attach SHA256SUMS after all installers upload"
OUTPUTS_STEP = "- name: Check installer outputs before upload"
TOOLS_STEP = "- name: Check the tools later steps need"


def step_script(step=STEP):
    """The step's `run: |` block, dedented."""
    lines = WORKFLOW.read_text().splitlines()
    i = next(n for n, line in enumerate(lines) if line.strip() == step)
    while lines[i].strip() != "run: |":
        i += 1
    indent = len(lines[i]) - len(lines[i].lstrip())
    body = []
    for line in lines[i + 1:]:
        if line.strip() and len(line) - len(line.lstrip()) <= indent:
            break
        body.append(line)
    return textwrap.dedent("\n".join(body)).strip() + "\n"


def release(rid, tag_name, name="Frame Control 9.8.7", draft=True):
    return {"id": rid, "tag_name": tag_name, "name": name, "draft": draft, "assets": []}


@unittest.skipUnless(os.name != "nt" and shutil.which("bash"), "needs POSIX bash")
class ToolsStep(unittest.TestCase):
    COMMON = ["gh", "git", "node", "npm", "sh", "grep", "mktemp", "rm", "sleep"]
    NEEDED = {
        "macOS": COMMON + ["python3", "tar", "tee", "mv", "mkdir", "dirname", "find", "uname",
                           "xcrun", "lipo", "hdiutil", "ditto"],
        "Linux": COMMON + ["python3", "tar", "unzip", "xvfb-run"],
        "Windows": COMMON + ["python", "cygpath", "pwsh"],
    }

    def run_step(self, runner, tools, unusable=None, broken=None):
        with tempfile.TemporaryDirectory() as tmp:
            for name in tools:
                tool = Path(tmp) / name
                tool.write_text("#!/bin/sh\nexit %d\n" % (name == broken))
                tool.chmod(0o644 if name == unusable else 0o755)
            return subprocess.run([shutil.which("bash"), "--noprofile", "--norc", "-eo", "pipefail", "-c",
                                   step_script(TOOLS_STEP)], env={"PATH": tmp, "RUNNER_OS": runner},
                                  capture_output=True, text=True, timeout=10)

    def assert_names(self, result, tool):
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(result.stderr, f"missing on this runner, or can't run: {tool}\n")

    def test_names_a_tool_that_is_missing_or_not_executable(self):
        for runner, needed in self.NEEDED.items():
            for tool in needed:
                with self.subTest(runner=runner, missing=tool):
                    self.assert_names(self.run_step(runner, [name for name in needed if name != tool]), tool)
                with self.subTest(runner=runner, not_executable=tool):
                    self.assert_names(self.run_step(runner, needed, unusable=tool), tool)

    def test_names_a_gh_that_does_not_start(self):
        for runner, needed in self.NEEDED.items():
            with self.subTest(runner=runner):
                self.assert_names(self.run_step(runner, needed, broken="gh"), "gh")

    def test_passes_with_every_tool(self):
        for runner, needed in self.NEEDED.items():
            with self.subTest(runner=runner):
                result = self.run_step(runner, needed)
                self.assertEqual((result.returncode, result.stderr), (0, ""))

    def test_runs_before_anything_is_built_and_on_pull_requests(self):
        source = WORKFLOW.read_text().splitlines()
        lines = [line.strip() for line in source]
        at = lines.index(TOOLS_STEP)
        self.assertLess(lines.index("build:"), at)
        self.assertLess(at, lines.index("- name: Windows PC streaming libraries"))
        self.assertLess(at, lines.index("- name: Build"))
        # The whole step, since a key can also follow the script: nothing may skip or excuse it.
        indent = source[at].index("-")
        keys = []
        for line in source[at + 1:]:
            depth = len(line) - len(line.lstrip())
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            if depth <= indent:
                break
            if depth == indent + 2:
                keys.append(line.split(":")[0].strip())
        self.assertEqual(keys, ["shell", "run"])


@unittest.skipUnless(os.name != "nt" and shutil.which("bash"), "needs POSIX bash")
class PackageStep(unittest.TestCase):
    def test_only_a_busy_mac_eject_retries_once_with_fresh_outputs(self):
        script = step_script("- name: Build").replace("${{ matrix.script }}", "dist")
        busy = 'dmgbuild.core.DMGError: Unable to detach device cleanly: hdiutil: couldn\'t eject "disk2" - Resource busy'
        for runner, error, fail_again, runs, success in [
            ("macOS", busy, False, 2, True),
            ("macOS", busy, True, 2, False),
            ("macOS", "bundle verification failed", False, 1, False),
            ("Linux", busy, False, 1, False),
            ("macOS", "", False, 1, True),
        ]:
            with self.subTest(runner=runner, error=error, fail_again=fail_again), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                npm = root / "npm"
                npm.write_text("""#!/bin/bash
echo "$*" >> calls
if [[ "$1" == ci ]]; then exit 0; fi
mkdir dist || exit 2
if [[ -n "$ERROR" && ( ! -e attempted || "$AGAIN" == yes ) ]]; then
    touch attempted dist/stale.dmg
    echo "$ERROR" >&2
    exit 1
fi
touch dist/final.dmg
""")
                npm.chmod(0o755)
                env = dict(os.environ, PATH=tmp + os.pathsep + os.environ["PATH"], RUNNER_TEMP=tmp,
                           RUNNER_OS=runner, ERROR=error, AGAIN="yes" if fail_again else "no")
                p = subprocess.run(["bash", "-eo", "pipefail", "-c", "sleep() { :; }\n" + script],
                                   cwd=root, env=env, capture_output=True, text=True, timeout=10)
                self.assertEqual(p.returncode == 0, success, p.stderr)
                self.assertEqual((root / "calls").read_text().splitlines(), ["ci"] + ["run dist"] * runs)
                if success:
                    self.assertEqual(list((root / "dist").iterdir()), [root / "dist/final.dmg"])


# The step only runs on ubuntu-latest. On Windows `bash` is often the WSL launcher
# (with no distribution on GitHub's runners), not a bash that can run tests/fakegh.
@unittest.skipUnless(os.name != "nt" and shutil.which("bash") and shutil.which("jq"),
                     "needs a POSIX bash and jq (for gh --jq); the step runs on ubuntu only")
class DraftStep(unittest.TestCase):
    def run_step(self, releases, tags="v9.8.7", tag="v9.8.7"):
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        workflow_checkout(d)
        (d / "step.sh").write_text(step_script())
        (d / "releases.json").write_text(json.dumps(releases))
        env = dict(os.environ, PATH="%s:%s" % (FAKEGH, os.environ["PATH"]),
                   FAKEGH_RELEASES=str(d / "releases.json"), FAKEGH_TAGS=tags,
                   FAKEGH_LOG=str(d / "log"), GITHUB_REF_NAME=tag, GH_REPO="saphid/frame-control",
                   **writer_remote(d))
        p = subprocess.run(["bash", "--noprofile", "--norc", "-eo", "pipefail", str(d / "step.sh")],
                           cwd=d, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           universal_newlines=True, timeout=30)
        log = [json.loads(line) for line in (d / "log").read_text().splitlines()] if (d / "log").exists() else []
        return p, log

    def posts(self, log):
        return [c for c in log if c[1:4] == ["-X", "POST", "repos/saphid/frame-control/releases"]]

    def patches(self, log):
        return [c for c in log if c[1:3] == ["-X", "PATCH"]]

    def test_new_draft_uses_the_id_the_post_returns(self):
        # The list doesn't show the fresh draft (it never does in the fake): v0.4.2's case.
        p, log = self.run_step([])
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
        [post] = self.posts(log)
        for f in ("tag_name=v9.8.7", "name=Frame Control 9.8.7", "draft=true"):
            self.assertIn(f, post)
        self.assertIn(["api", "repos/saphid/frame-control/git/ref/tags/v9.8.7"], log)
        [patch] = self.patches(log)
        self.assertEqual(patch[3], "repos/saphid/frame-control/releases/9001")
        self.assertIn("tag_name=v9.8.7", patch)
        self.assertIn("release 9001 tag_name v9.8.7", p.stdout)
        self.assertTrue(all(c[0] == "api" for c in log))  # never `gh release ...`

    def test_a_rerun_reuses_the_draft_with_the_tag(self):
        p, log = self.run_step([release(7, "v9.8.6", "Frame Control 9.8.6"), release(42, "v9.8.7")])
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
        self.assertEqual(self.posts(log), [])
        [patch] = self.patches(log)
        self.assertEqual(patch[3], "repos/saphid/frame-control/releases/42")

    def test_a_rerun_reuses_the_same_untagged_draft(self):
        p, log = self.run_step([release(42, "untagged-abc")])
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
        self.assertEqual(self.posts(log), [])
        self.assertEqual(self.patches(log)[0][3], "repos/saphid/frame-control/releases/42")

    def test_ambiguous_drafts_do_not_create_or_patch(self):
        p, log = self.run_step([release(42, "untagged-abc"), release(43, "untagged-def")])
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("expected one release", p.stderr)
        self.assertEqual(self.posts(log), [])
        self.assertEqual(self.patches(log), [])

    def test_other_releases_alone_mean_a_new_draft(self):
        p, log = self.run_step([release(7, "v9.8.6", "Frame Control 9.8.6", draft=False),
                                release(8, "v9.8.70", "Frame Control 9.8.70")])
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
        self.assertEqual(len(self.posts(log)), 1)
        self.assertEqual(self.patches(log)[0][3], "repos/saphid/frame-control/releases/9001")

    def test_stops_when_the_tag_is_not_on_github(self):
        p, log = self.run_step([], tags="")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("tag v9.8.7 isn't on GitHub", p.stderr)
        self.assertEqual(self.posts(log), [])
        self.assertEqual(self.patches(log), [])


@unittest.skipUnless(os.name != "nt" and shutil.which("bash"),
                     "needs a POSIX bash; Actions uses Git Bash on Windows")
class InstallerOutputsStep(unittest.TestCase):
    def run_step(self, files):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in files:
                (root / name).write_bytes(b"installer")
            script = step_script(OUTPUTS_STEP).replace("${{ matrix.files }}", "*.dmg *.zip")
            return subprocess.run(["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", script],
                                  cwd=root, capture_output=True, text=True, timeout=10)

    def test_requires_each_advertised_installer_type(self):
        result = self.run_step(["Frame-Control-mac.dmg"])
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("missing installer output matching *.zip", result.stderr)

    def test_accepts_all_advertised_installer_types(self):
        result = self.run_step(["Frame-Control-mac.dmg", "Frame-Control-mac.zip"])
        self.assertEqual(result.returncode, 0, result.stderr)


@unittest.skipUnless(os.name != "nt" and shutil.which("bash") and shutil.which("jq"),
                     "needs a POSIX bash and jq; Actions runs this step under bash")
class UploadStep(unittest.TestCase):
    def run_step(self, releases, error=None, path=None):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            workflow_checkout(d)
            script = step_script(UPLOAD_STEP).replace("${{ matrix.files }}", "artifact.exe artifact.zip")
            (d / "step.sh").write_text(script)
            (d / "releases.json").write_text(json.dumps(releases))
            (d / "artifact.exe").write_bytes(b"installer")
            (d / "artifact.zip").write_bytes(b"portable")
            env = dict(os.environ, PATH=path or "%s:%s" % (FAKEGH, os.environ["PATH"]),
                       FAKEGH_RELEASES=str(d / "releases.json"), FAKEGH_TAGS="v9.8.7",
                       FAKEGH_LOG=str(d / "log"), FAKEGH_ALLOW_RELEASE_UPLOAD="1",
                       GITHUB_REF_NAME="v9.8.7", GH_REPO="saphid/frame-control", **writer_remote(d))
            if error:
                env["FAKEGH_UPLOAD_ERROR"] = error
            p = subprocess.run([shutil.which("bash"), "--noprofile", "--norc", "-eo", "pipefail", str(d / "step.sh")],
                               cwd=d, env=env, capture_output=True, text=True, timeout=30)
            log = [json.loads(line) for line in (d / "log").read_text().splitlines()]
            return p, log

    def test_tagged_draft_uses_normal_upload(self):
        p, log = self.run_step([release(42, "v9.8.7")])
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(len([c for c in log if c[:2] == ["release", "upload"]]), 1)
        self.assertFalse(any(c[:3] == ["api", "-X", "PATCH"] for c in log))

    def test_upload_needs_only_the_tools_checked_before_the_build(self):
        with tempfile.TemporaryDirectory() as tmp:
            for name in ToolsStep.COMMON + ["python3"]:
                real = str(FAKEGH / "gh") if name == "gh" else shutil.which(name)
                if real:  # Only the step itself gets the short PATH, not what its tools run.
                    tool = Path(tmp) / name
                    tool.write_text('#!/bin/sh\nPATH=%s exec %s "$@"\n' % (
                        shlex.quote(os.environ["PATH"]), shlex.quote(real)))
                    tool.chmod(0o755)
            p, log = self.run_step([release(42, "untagged-abc")], path=tmp)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertNotIn("not found", p.stderr)
        self.assertEqual(len([c for c in log if c[:2] == ["release", "upload"]]), 1)

    def test_untagged_draft_is_reassociated_then_uploaded(self):
        p, log = self.run_step([release(42, "untagged-abc")])
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(len([c for c in log if c[:2] == ["release", "upload"]]), 1)
        patches = [c for c in log if c[:3] == ["api", "-X", "PATCH"]]
        self.assertEqual(len(patches), 1)
        self.assertIn("repos/saphid/frame-control/releases/42", patches[0])
        self.assertIn("tag_name=v9.8.7", patches[0])

    def test_ambiguous_untagged_drafts_are_not_changed(self):
        p, log = self.run_step([release(42, "untagged-abc"), release(43, "untagged-def")])
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("expected one release", p.stderr)
        self.assertFalse(any(c[:3] == ["api", "-X", "PATCH"] for c in log))

    def test_other_upload_failures_do_not_patch_draft(self):
        p, log = self.run_step([release(42, "v9.8.7")], error="network unavailable")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("network unavailable", p.stderr)
        self.assertFalse(any(c[:3] == ["api", "-X", "PATCH"] for c in log))


@unittest.skipUnless(os.name == "posix" and shutil.which("bash") and shutil.which("jq"), "needs bash and jq")
class WriterCoordination(unittest.TestCase):
    def setUp(self):
        from test_publish_release import draft
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        workflow_checkout(self.root)
        self.release = draft(tag_name="v9.8.7")
        self.state = self.root / "releases.json"
        self.state.write_text(json.dumps([self.release]))
        self.log = self.root / "log"
        self.installer = self.release["assets"][0]["name"]
        (self.root / self.installer).write_bytes(b"replacement")
        self.env = dict(os.environ, PATH=f"{FAKEGH}:{os.environ['PATH']}",
                        FAKEGH_RELEASES=str(self.state), FAKEGH_TAGS="v9.8.7", FAKEGH_LOG=str(self.log),
                        FAKEGH_ALLOW_RELEASE_UPLOAD="1", GH_REPO="saphid/frame-control",
                        GITHUB_REF_NAME="v9.8.7", **writer_remote(self.root))
        self.remote = ["git", "-C", str(self.root / "writer.git")]

    def refs(self):
        return subprocess.check_output(self.remote + ["for-each-ref", "--format=%(objectname)", REF],
                                       text=True).splitlines()

    def step(self, name, prefix=""):
        script = prefix + step_script(name).replace("${{ matrix.files }}", self.installer)
        return subprocess.run(["bash", "-eo", "pipefail", "-c", script], cwd=self.root,
                              env=self.env, capture_output=True, text=True, timeout=20)

    def test_installers_and_sums_can_be_replaced_serially(self):
        for name, index in ((UPLOAD_STEP, 0), (CHECKSUM_STEP, -1)):
            result = self.step(name)
            self.assertEqual(result.returncode, 0, result.stderr)
            [updated] = json.loads(self.state.read_text())
            self.assertEqual(updated["assets"][index]["id"], 999)
            self.assertNotEqual(updated["assets"][index]["digest"], self.release["assets"][index]["digest"])
            self.assertEqual(self.refs(), [])

    def test_all_retries_refuse_published_withdrawn_or_ambiguous_drafts(self):
        for releases in ([dict(self.release, draft=False)], [dict(self.release, body="> **WITHDRAWN**")],
                         [self.release, dict(self.release, id=51, tag_name="untagged-duplicate")]):
            self.state.write_text(json.dumps(releases))
            for step in (STEP, UPLOAD_STEP, CHECKSUM_STEP):
                result = self.step(step)
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertEqual(self.refs(), [])
        calls = [json.loads(line) for line in self.log.read_text().splitlines()]
        self.assertTrue(all(call[0] == "api" and "-X" not in call for call in calls), calls)

    def test_waiting_installer_rechecks_draft_after_publication(self):
        subprocess.run(["git", "push", "-q", str(self.root / "writer.git"), f"HEAD:{REF}"],
                       cwd=self.root, check=True)
        [owner] = self.refs()
        published = self.root / "published.json"
        published.write_text(json.dumps([dict(self.release, draft=False)]))
        result = self.step(UPLOAD_STEP, f'''sleep() {{
          mv published.json releases.json
          git --git-dir=writer.git update-ref -d {REF} {owner}
        }}
''')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Waiting for release writer", result.stderr)
        self.assertIn("already published", result.stderr)
        self.assertNotIn('"upload"', self.log.read_text())
        self.assertEqual(self.refs(), [])

    def test_matrix_peer_finishing_before_ownership_lookup_allows_retry(self):
        subprocess.run(["git", "push", "-q", str(self.root / "writer.git"), f"HEAD:{REF}"],
                       cwd=self.root, check=True)
        [owner] = self.refs()
        result = self.step(UPLOAD_STEP, f'''git() {{
          case " $* " in *" ls-remote "*) command git --git-dir=writer.git update-ref -d {REF} {owner} ;; esac
          command git "$@"
        }}
        sleep() {{ :; }}
''')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Waiting for release writer", result.stderr)
        self.assertIn('"upload"', self.log.read_text())
        self.assertEqual(self.refs(), [])

    def test_interrupted_writer_stays_closed_until_owner_checked_recovery(self):
        result = self.step(UPLOAD_STEP, 'gh() { if [ "$1" = release ]; then kill -KILL "$$"; fi; command gh "$@"; }\n')
        self.assertLess(result.returncode, 0)
        [owner] = self.refs()
        blocked = self.step(CHECKSUM_STEP)
        self.assertNotEqual(blocked.returncode, 0)
        self.assertIn(owner, blocked.stderr)
        self.assertEqual(self.refs(), [owner])
        subprocess.run(self.remote + ["update-ref", "-d", REF, owner], check=True)
        retry = self.step(CHECKSUM_STEP)
        self.assertEqual(retry.returncode, 0, retry.stderr)
        self.assertEqual(self.refs(), [])

    def test_old_cleanup_never_deletes_a_successor(self):
        result = self.step(UPLOAD_STEP, f'''gh() {{
          command gh "$@"
          if [ "$1" = release ]; then
            git --git-dir=writer.git update-ref {REF} "$(git rev-parse HEAD)" "$writer_owner"
          fi
        }}
''')
        self.assertNotEqual(result.returncode, 0, result.stderr)
        successor = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=self.root, text=True).strip()
        self.assertEqual(self.refs(), [successor])


if __name__ == "__main__":
    unittest.main()
