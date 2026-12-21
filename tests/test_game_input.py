"""Offline checks against the real Steam helper, server and game detail controls."""
import sandbox  # noqa: F401
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from test_framey_textfield_browser import BROWSER, run_browser
import test_server

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "ui"))
import frame_steam
import server


class GameInput(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "Node runs the Steam page expression")
    def test_frame_readback(self):
        # Only expose read methods. Distinct devices, stale scenes and missing
        # APIs must not produce a false positive or leak raw profile data.
        with mock.patch.object(frame_steam, "Page") as page:
            frame_steam.game_input(620)
            expression = page.return_value.__enter__.return_value.eval.call_args.args[0]
        code = """
const assert = require("node:assert/strict");
const read = () => EXPRESSION;
global.window = global;
global.appStore = {GetAppOverviewByAppID: id => id === 620 && {xbox_controller_support: 2}};
let override = 0, subscriptions = 0;
global.ControllerStore = {GetControllers: () => [4,2,3,1].map(nControllerIndex => ({nControllerIndex}))};
let scene = 620;
global.SteamClient = {
  Apps: {RegisterForAppDetails(id, callback) {
    subscriptions++;
    callback({unAppID:id, eEnableThirdPartyControllerConfiguration:override});
    return {unregister() { subscriptions--; }};
  }},
  Input: {GetConfigForAppAndController: async (id, index) => {
    if (id !== 620 || index === 1) throw Error('unavailable');
    return {Title:'private', bConfigurationEnabled:index !== 2, bOfficial:true, bUsesSIAPI:true, appID:index === 3 ? 9 : id};
  }},
  OpenVR: {PathProperties: {GetInt32PathProperty: async () => scene, GetBoolPathProperty: async () => true}}
};
(async () => {
  assert.deepEqual(await read(), {override:'off', layouts:['official','off','different',null], vrGamepad:true, support:'full'});
  scene = 9;
  ControllerStore.GetControllers = () => [];
  override = 1;
  assert.deepEqual(await read(), {override:'default', layouts:[], vrGamepad:null, support:'full'});
  scene = 620;
  SteamClient.OpenVR.PathProperties.GetBoolPathProperty = async () => {scene = 3; return false;};
  assert.equal((await read()).vrGamepad, null);
  delete window.ControllerStore;
  assert.equal(subscriptions, 0);
  delete SteamClient.Apps;
  delete SteamClient.OpenVR;
  assert.deepEqual(await read(), {override:null, layouts:null, vrGamepad:null, support:'full'});
  appStore.GetAppOverviewByAppID = () => null;
  assert.deepEqual(await read(), {unavailable:true});
})().catch(e => {console.error(e); process.exitCode = 1;});
""".replace("EXPRESSION", expression)
        subprocess.run(["node", "-e", code], check=True, timeout=15)

    def test_read_avoids_install_path(self):
        with mock.patch.object(server, "steam_frame", return_value={"layouts": []}) as call, \
                mock.patch.object(server.frame_telemetry, "install_finished") as telemetry:
            self.assertEqual(server.steam({"appid": 620, "action": "input"}), {"layouts": []})
            call.assert_called_once_with("input", "620", timeout=15)
            telemetry.assert_not_called()

    @unittest.skipUnless(sys.platform.startswith("linux") and BROWSER, "Linux Chromium exercises dialog behavior")
    def test_game_details_in_chromium(self):
        with tempfile.TemporaryDirectory() as folder:
            page = Path(folder) / "input.html"
            source = (ROOT / "tests/page/game_input.html").read_text()
            page.write_text(source.replace("../../ui/", (ROOT / "ui").as_uri() + "/"))
            run = run_browser([BROWSER, "--headless", "--disable-gpu", "--no-first-run",
                               "--disable-background-networking", "--user-data-dir=" + folder + "/profile",
                               "--dump-dom", "--virtual-time-budget=2500", page.as_uri()])
        self.assertEqual(run.returncode, 0, run.stderr[-1500:])
        self.assertEqual(run.stdout.partition('<pre id="result">')[2].partition('</pre>')[0], 'passed')


class GameInputRoutes(unittest.TestCase):
    def test_http_guards_and_asset(self):
        guards = test_server.ServerGuards
        guards.setUpClass()
        self.addCleanup(guards.tearDownClass)
        status, headers, script = guards.request("GET", "/game-input.js")
        self.assertEqual(status, 200)
        self.assertIn("javascript", headers["Content-Type"])
        self.assertEqual(script, (ROOT / "ui/game-input.js").read_bytes())
        self.assertIn(b'/game-input.js', guards.request("GET", "/")[2])
        body = {"appid": 620, "action": "input"}
        self.assertEqual(guards.request("POST", "/api/steam", body)[0], 403)
        for bad in ("620/1", "-1", "0", True, 2**32):
            status, _, _ = guards.request("POST", "/api/steam", dict(body, appid=bad),
                                          {"X-Frame-UI": "1", "Content-Type": "application/json"})
            self.assertEqual(status, 400, bad)
