"""The local frontend audit still renders receipt-bound Framey panels."""
import sandbox  # noqa: F401
import base64
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import unittest
import zipfile


MODULE = Path(__file__).resolve().parents[1]/'scripts/framey-audit-browser.py'
spec = importlib.util.spec_from_file_location('framey_audit_browser', MODULE)
audit = importlib.util.module_from_spec(spec)
spec.loader.exec_module(audit)

SPEED_TEST_READY_STAGE = 'Response initialized'
SPEED_TEST_STARTUP_TIMEOUT = 30
SPEED_TEST_EXECUTION_TIMEOUT = 10
SPEED_TEST_TEARDOWN_TIMEOUT = 5

SPEED_TEST_REPLAY_SCRIPT = r'''
const fs=require('node:fs');
const mark=stage=>fs.writeSync(2,`${performance.now().toFixed(1)}ms ${stage}\n`);
mark('node started');
const assert=require('node:assert/strict');
const vm=require('node:vm');
const window={};
const source=fs.readFileSync(0,'utf8');
mark('fixture input read');
const context={window,URL,Response,DOMException,Uint8Array,setTimeout,Error,Number,Math,Promise};
mark('Response initialized');
vm.runInNewContext(source,context);
mark('fetch fixture installed');
(async()=>{
  assert.equal(await (await window.fetch('https://speed.cloudflare.com/cdn-cgi/trace')).text(),
    'colo=SYD\\n');
  mark('trace body read');
  const response=await window.fetch('https://speed.cloudflare.com/__down?bytes=999999999');
  assert.equal((await response.arrayBuffer()).byteLength,100000);
  mark('bounded download body read');
  assert.equal(await (await window.fetch('https://speed.cloudflare.com/__up',
    {method:'POST'})).text(),'ok');
  mark('upload body read');
  for(const [url,options] of [
    ['https://speed.cloudflare.com.evil/__down?bytes=10',{}],
    ['https://speed.cloudflare.com/unknown',{}],
    ['https://speed.cloudflare.com/__up',{method:'GET'}],
    ['https://example.com/__down?bytes=10',{}]]){
    await assert.rejects(window.fetch(url,options));
  }
  assert.deepEqual(JSON.parse(JSON.stringify(window.__speedTestMock)),
    {trace:1,down:1,up:1,other:4});
  mark('all assertions passed; resources='+JSON.stringify(process.getActiveResourcesInfo()));
})().catch(error=>{console.error(error);process.exitCode=1});
'''


class ReceiptBoundAudit(unittest.TestCase):
    @staticmethod
    def _kill_process_tree(proc):
        if proc.returncode is not None:
            return
        if os.name != 'nt':
            try:
                os.killpg(proc.pid, signal.SIGKILL)
                return
            except ProcessLookupError:
                return
            except OSError:
                pass
        try:
            proc.kill()
        except OSError:
            pass

    @staticmethod
    def _join_threads(threads, timeout):
        deadline = time.monotonic() + timeout
        for thread in threads:
            remaining = max(0.0, deadline - time.monotonic())
            thread.join(timeout=remaining)
        return all(not thread.is_alive() for thread in threads)

    def _terminate_and_reap(self, proc, threads, teardown_timeout):
        teardown_started = time.monotonic()
        self._kill_process_tree(proc)
        try:
            proc.wait(timeout=teardown_timeout)
        except subprocess.TimeoutExpired:
            pass
        reaped = proc.returncode is not None
        pipes_drained = self._join_threads(threads, teardown_timeout)
        if not pipes_drained:
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
            pipes_drained = self._join_threads(threads, 1.0)
        teardown_elapsed = time.monotonic() - teardown_started
        return (f'teardown={teardown_elapsed:.3f}s rc={proc.returncode} '
                f'reaped={reaped} pipes_drained={pipes_drained}')

    def _run_staged_node(
        self,
        script,
        input_text,
        *,
        ready_stage=SPEED_TEST_READY_STAGE,
        startup_timeout=SPEED_TEST_STARTUP_TIMEOUT,
        execution_timeout=SPEED_TEST_EXECUTION_TIMEOUT,
        teardown_timeout=SPEED_TEST_TEARDOWN_TIMEOUT,
        node_args=(),
    ):
        """Run a staged Node replay with bounded startup separated from execution.

        Cold Node + global Response initialization is bounded by startup_timeout;
        once Node emits the synchronous ready_stage marker on stderr, fixture
        installation, assertions, body reads, and exit get the full
        execution_timeout budget. Reader/writer threads drain pipes continuously
        on both POSIX and Windows and reap the process on any timeout.
        """
        command = ['node', *node_args, '-e', script]
        popen_kwargs = {
            'stdin': subprocess.PIPE if input_text is not None else subprocess.DEVNULL,
            'stdout': subprocess.PIPE,
            'stderr': subprocess.PIPE,
            'text': True,
            'encoding': 'utf-8',
            'errors': 'replace',
        }
        if os.name != 'nt':
            popen_kwargs['start_new_session'] = True
        proc = subprocess.Popen(command, **popen_kwargs)

        ready_pattern = re.compile(rf'^\d+(?:\.\d+)?ms {re.escape(ready_stage)}$')
        cond = threading.Condition()
        stdout_chunks = []
        stderr_chunks = []
        state = {'ready': False, 'stderr_done': False}

        def snapshot_output():
            with cond:
                return ''.join(stdout_chunks), ''.join(stderr_chunks)

        def write_stdin():
            try:
                proc.stdin.write(input_text)
                proc.stdin.flush()
            except (OSError, ValueError):
                pass
            finally:
                try:
                    proc.stdin.close()
                except OSError:
                    pass

        def read_stdout():
            try:
                while True:
                    line = proc.stdout.readline()
                    if not line:
                        break
                    with cond:
                        stdout_chunks.append(line)
            except (OSError, ValueError):
                pass

        def read_stderr():
            try:
                while True:
                    line = proc.stderr.readline()
                    if not line:
                        break
                    with cond:
                        stderr_chunks.append(line)
                        if not state['ready'] and ready_pattern.match(line.rstrip('\r\n')):
                            state['ready'] = True
                            cond.notify_all()
            except (OSError, ValueError):
                pass
            finally:
                with cond:
                    state['stderr_done'] = True
                    cond.notify_all()

        threads = [
            threading.Thread(target=read_stdout, daemon=True),
            threading.Thread(target=read_stderr, daemon=True),
        ]
        if input_text is not None:
            threads.append(threading.Thread(target=write_stdin, daemon=True))
        for thread in threads:
            thread.start()

        try:
            started = time.monotonic()
            startup_deadline = started + startup_timeout
            with cond:
                while not state['ready'] and not state['stderr_done']:
                    remaining = startup_deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    cond.wait(timeout=remaining)
                ready = state['ready']
                stderr_done = state['stderr_done']
            startup_elapsed = time.monotonic() - started

            if not ready:
                if stderr_done:
                    try:
                        proc.wait(timeout=max(0.5, startup_deadline - time.monotonic()))
                    except subprocess.TimeoutExpired:
                        teardown = self._terminate_and_reap(proc, threads, teardown_timeout)
                        stdout, stderr = snapshot_output()
                        self.fail(
                            f'Speed Test fixture startup exceeded {startup_timeout}s '
                            f'before {ready_stage!r} '
                            f'(startup={startup_elapsed:.3f}s, {teardown}); '
                            f'stdout={stdout!r}; stages={stderr!r}'
                        )
                    pipes_drained = self._join_threads(threads, teardown_timeout)
                    stdout, stderr = snapshot_output()
                    if not pipes_drained:
                        self.fail(
                            f'Speed Test fixture pipes did not close within '
                            f'{teardown_timeout}s after startup exit '
                            f'(rc={proc.returncode}, startup={startup_elapsed:.3f}s); '
                            f'stdout={stdout!r}; stages={stderr!r}'
                        )
                    if proc.returncode == 0:
                        self.fail(
                            f'Speed Test fixture exited 0 without reaching '
                            f'{ready_stage!r} (startup={startup_elapsed:.3f}s); '
                            f'stdout={stdout!r}; stages={stderr!r}'
                        )
                    return subprocess.CompletedProcess(command, proc.returncode, stdout, stderr)

                teardown = self._terminate_and_reap(proc, threads, teardown_timeout)
                stdout, stderr = snapshot_output()
                self.fail(
                    f'Speed Test fixture startup exceeded {startup_timeout}s '
                    f'before {ready_stage!r} '
                    f'(startup={startup_elapsed:.3f}s, {teardown}); '
                    f'stdout={stdout!r}; stages={stderr!r}'
                )

            exec_started = time.monotonic()
            try:
                proc.wait(timeout=execution_timeout)
            except subprocess.TimeoutExpired:
                exec_elapsed = time.monotonic() - exec_started
                teardown = self._terminate_and_reap(proc, threads, teardown_timeout)
                stdout, stderr = snapshot_output()
                self.fail(
                    f'Speed Test fixture exceeded {execution_timeout}s '
                    f'after {ready_stage!r} '
                    f'(startup={startup_elapsed:.3f}s, execution={exec_elapsed:.3f}s, '
                    f'{teardown}); stdout={stdout!r}; stages={stderr!r}'
                )
            exec_elapsed = time.monotonic() - exec_started
            pipes_drained = self._join_threads(threads, teardown_timeout)
            stdout, stderr = snapshot_output()
            if not pipes_drained:
                self.fail(
                    f'Speed Test fixture pipes did not close within '
                    f'{teardown_timeout}s after exit '
                    f'(rc={proc.returncode}, startup={startup_elapsed:.3f}s, '
                    f'execution={exec_elapsed:.3f}s); '
                    f'stdout={stdout!r}; stages={stderr!r}'
                )
            return subprocess.CompletedProcess(command, proc.returncode, stdout, stderr)
        finally:
            if proc.poll() is None:
                self._kill_process_tree(proc)
                try:
                    proc.wait(timeout=teardown_timeout)
                except subprocess.TimeoutExpired:
                    pass
            self._join_threads(threads, 1.0)
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
    @unittest.skipUnless(shutil.which('node'), 'Node is needed for the browser reply check')
    def test_ludusavi_missing_fixture_rejects_every_write(self):
        page_script = audit.PAGE.split('<script>', 1)[1].split('</script>', 1)[0]
        for old, new in [('CATALOG_DATA', '[{"id":103,"name":"Decky Ludusavi"}]'),
                         ('LIBRARY_DATA', 'null'), ('RUNNING_DATA', 'null'),
                         ('BATTERY_FIXTURE', 'false'), ('NETWORK_FIXTURE', 'false'),
                         ('NOTIFICATIONS_FIXTURE', 'false'), ('THEME_MUSIC_FIXTURE', 'false'),
                         ('WINE_FIXTURE', 'false'), ('WINE_STATE', 'null'),
                         ('ludusaviFixture=false', 'ludusaviFixture=true')]:
            page_script = page_script.replace(old, new)
        script = r'''
const assert=require('node:assert/strict'),vm=require('node:vm'),fs=require('node:fs');
const messages=[],handlers={};
const context={panel:{src:'',contentWindow:{postMessage:data=>messages.push(data)}},
  run:{disabled:false},download:{},progress:{textContent:''},
  addEventListener:(type,handler)=>{handlers[type]=handler},
  setTimeout:callback=>{callback();return 1},URL,Blob,Number,Promise,JSON,Error,Object};
context.window=context;
vm.runInNewContext(fs.readFileSync(0,'utf8'),context);
(async()=>{
  await context.runAudit([103],1200);
  assert.equal(context.panel.src,'/panel/103');
  function call(method,args=[],legacy=false){
    handlers.message({source:context.panel.contentWindow,
      data:{type:'framey:call',id:1,method,args,legacy}});
    return messages.at(-1);
  }
  assert.deepEqual(JSON.parse(JSON.stringify(call('get_ludusavi_version').result)),
    {bin_path:null,version:''});
  assert.equal(call('get_config',['auto_backup_enabled']).result,false);
  assert.deepEqual(JSON.parse(JSON.stringify(call('get_config',['recent_games']).result)),[]);
  for(const [method,args] of [['set_config',['auto_backup_enabled',true]],
    ['install_ludusavi',[]],['backup',[]],['restore',[]],['cloud_sync',[]],
    ['get_config',['unknown']],['get_ludusavi_version',['unexpected']]])
    assert.match(call(method,args).error,/denies/);
  assert.match(call('get_ludusavi_version',[],true).error,/backend method blocked/);
})().catch(error=>{console.error(error);process.exitCode=1});
'''
        result = subprocess.run(['node', '-e', script], input=page_script,
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_speed_test_replay_is_opt_in_and_network_denied(self):
        default = audit.audit_prelude()
        self.assertIn("window.fetch=()=>Promise.reject(Error('Audit blocks plugin network'));", default)
        self.assertNotIn('speed.cloudflare.com', default)

    @unittest.skipUnless(shutil.which('node'), 'Node is needed for the mock fetch check')
    def test_speed_test_replay_accepts_only_bounded_fixture_requests(self):
        result = self._run_staged_node(SPEED_TEST_REPLAY_SCRIPT, audit.SPEED_TEST_FETCH)
        self.assertEqual(result.returncode, 0, result.stderr)
        for stage in ('node started', 'fixture input read', 'Response initialized',
                      'fetch fixture installed', 'trace body read',
                      'bounded download body read', 'upload body read',
                      'all assertions passed; resources='):
            self.assertIn(stage, result.stderr)
        resources_match = re.search(r'resources=(\[[^\n]*\])', result.stderr)
        self.assertIsNotNone(resources_match, result.stderr)
        resources = json.loads(resources_match.group(1))
        for handle in resources:
            self.assertNotRegex(handle, r'TCP|UDP|TLS', result.stderr)

    @unittest.skipUnless(shutil.which('node'), 'Node is needed for the mock fetch check')
    def test_speed_test_replay_tolerates_bounded_slow_response_init(self):
        # Synthetic slow global Response initialization (> execution_timeout)
        # must still pass once Response initialized starts the execution budget.
        preload_js = (
            "const desc = Object.getOwnPropertyDescriptor(globalThis, 'Response');\n"
            "let delayed = false;\n"
            "Object.defineProperty(globalThis, 'Response', {\n"
            "  configurable: true,\n"
            "  enumerable: desc.enumerable,\n"
            "  get() {\n"
            "    if (!delayed) {\n"
            "      delayed = true;\n"
            "      Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, 3200);\n"
            "    }\n"
            "    return desc.get ? desc.get.call(this) : desc.value;\n"
            "  },\n"
            "});\n"
        )
        with tempfile.TemporaryDirectory() as directory:
            preload = Path(directory) / 'delay-response.js'
            preload.write_text(preload_js, encoding='utf-8')
            started = time.monotonic()
            result = self._run_staged_node(
                SPEED_TEST_REPLAY_SCRIPT,
                audit.SPEED_TEST_FETCH,
                startup_timeout=SPEED_TEST_STARTUP_TIMEOUT,
                execution_timeout=3.0,
                node_args=('-r', str(preload)),
            )
            elapsed = time.monotonic() - started
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertGreaterEqual(elapsed, 3.0)
        init_match = re.search(r'(\d+(?:\.\d+)?)ms Response initialized', result.stderr)
        self.assertIsNotNone(init_match, result.stderr)
        self.assertGreaterEqual(float(init_match.group(1)), 3000.0)
        self.assertIn('all assertions passed', result.stderr)

    @unittest.skipUnless(shutil.which('node'), 'Node is needed for the mock fetch check')
    def test_speed_test_replay_startup_hang_is_bounded_and_cleans_up(self):
        with tempfile.TemporaryDirectory() as directory:
            pid_file = Path(directory) / 'startup-hang.pid'
            hang_script = (
                "const fs = require('node:fs');\n"
                f"fs.writeFileSync({json.dumps(str(pid_file))}, String(process.pid));\n"
                "fs.writeSync(2, `${performance.now().toFixed(1)}ms node started\\n`);\n"
                "setTimeout(() => {}, 60000);\n"
            )
            started = time.monotonic()
            with self.assertRaises(AssertionError) as failure:
                self._run_staged_node(
                    hang_script,
                    None,
                    startup_timeout=1.0,
                    execution_timeout=10,
                )
            elapsed = time.monotonic() - started
            hung_pid = int(pid_file.read_text(encoding='utf-8'))
        message = str(failure.exception)
        self.assertIn(
            "Speed Test fixture startup exceeded 1.0s before 'Response initialized'",
            message,
        )
        self.assertIn('reaped=True', message)
        self.assertIn('pipes_drained=True', message)
        stages_part = message.split('stages=', 1)[1]
        self.assertIn('node started', stages_part)
        self.assertNotIn('Response initialized', stages_part)
        self.assertLess(elapsed, 10.0)
        if os.name != 'nt':
            with self.assertRaises(ProcessLookupError):
                os.kill(hung_pid, 0)

    @unittest.skipUnless(shutil.which('node'), 'Node is needed for the mock fetch check')
    def test_speed_test_replay_execution_hang_is_bounded_and_cleans_up(self):
        with tempfile.TemporaryDirectory() as directory:
            pid_file = Path(directory) / 'exec-hang.pid'
            preload = Path(directory) / 'record-pid.js'
            preload.write_text(
                "require('node:fs').writeFileSync("
                f"{json.dumps(str(pid_file))}, String(process.pid));\n",
                encoding='utf-8',
            )
            hanging_fixture = 'window.fetch=()=>new Promise(()=>{setTimeout(()=>{},60000);});'
            with self.assertRaises(AssertionError) as failure:
                self._run_staged_node(
                    SPEED_TEST_REPLAY_SCRIPT,
                    hanging_fixture,
                    startup_timeout=SPEED_TEST_STARTUP_TIMEOUT,
                    execution_timeout=0.8,
                    node_args=('-r', str(preload)),
                )
            hung_pid = int(pid_file.read_text(encoding='utf-8'))
        message = str(failure.exception)
        self.assertIn(
            "Speed Test fixture exceeded 0.8s after 'Response initialized'",
            message,
        )
        self.assertIn('reaped=True', message)
        self.assertIn('pipes_drained=True', message)
        exec_match = re.search(r'execution=(\d+\.\d+)s', message)
        self.assertIsNotNone(exec_match, message)
        exec_elapsed = float(exec_match.group(1))
        self.assertGreaterEqual(exec_elapsed, 0.7)
        self.assertLess(exec_elapsed, 5.0)
        stages_part = message.split('stages=', 1)[1]
        self.assertIn('Response initialized', stages_part)
        self.assertIn('fetch fixture installed', stages_part)
        self.assertNotIn('trace body read', stages_part)
        if os.name != 'nt':
            with self.assertRaises(ProcessLookupError):
                os.kill(hung_pid, 0)

    @unittest.skipUnless(shutil.which('node'), 'Node is needed for the mock fetch check')
    def test_speed_test_replay_intentional_failure_reports_error_promptly(self):
        broken_fixture = audit.SPEED_TEST_FETCH.replace('colo=SYD\\\\n', 'colo=BAD\\\\n')
        self.assertNotEqual(broken_fixture, audit.SPEED_TEST_FETCH)
        started = time.monotonic()
        result = self._run_staged_node(
            SPEED_TEST_REPLAY_SCRIPT,
            broken_fixture,
            startup_timeout=SPEED_TEST_STARTUP_TIMEOUT,
            execution_timeout=60,
        )
        elapsed = time.monotonic() - started
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('AssertionError', result.stderr)
        self.assertIn('Response initialized', result.stderr)
        self.assertNotIn('all assertions passed', result.stderr)
        self.assertLess(elapsed, 45.0)

        startup_error_script = (
            "const fs = require('node:fs');\n"
            "fs.writeSync(2, `${performance.now().toFixed(1)}ms node started\\n`);\n"
            "throw new Error('intentional startup failure');\n"
        )
        started = time.monotonic()
        startup_fail = self._run_staged_node(
            startup_error_script,
            None,
            startup_timeout=60,
            execution_timeout=10,
        )
        elapsed = time.monotonic() - started
        self.assertNotEqual(startup_fail.returncode, 0)
        self.assertIn('intentional startup failure', startup_fail.stderr)
        self.assertIn('node started', startup_fail.stderr)
        self.assertLess(elapsed, 30.0)

        with self.assertRaises(AssertionError) as silent_exit:
            self._run_staged_node(
                'process.exit(0);',
                None,
                startup_timeout=SPEED_TEST_STARTUP_TIMEOUT,
                execution_timeout=10,
            )
        self.assertIn(
            "exited 0 without reaching 'Response initialized'",
            str(silent_exit.exception),
        )

    @unittest.skipUnless(shutil.which('node'), 'Node is needed for the browser reply check')
    def test_battery_tracker_fixture_uses_legacy_envelopes_and_rejects_other_calls(self):
        page_script = audit.PAGE.split('<script>', 1)[1].split('</script>', 1)[0]
        for old, new in [('CATALOG_DATA', '[{"id":67,"name":"Battery Tracker"}]'),
                         ('LIBRARY_DATA', 'null'), ('RUNNING_DATA', 'null'),
                         ('BATTERY_FIXTURE', 'true'), ('NETWORK_FIXTURE', 'false'),
                         ('NOTIFICATIONS_FIXTURE', 'false'), ('THEME_MUSIC_FIXTURE', 'false'),
                         ('WINE_FIXTURE', 'false'), ('WINE_STATE', 'null')]:
            page_script = page_script.replace(old, new)
        script = r'''
const assert=require('node:assert/strict');
const vm=require('node:vm');
const fs=require('node:fs');
const messages=[],handlers={};
const context={
  panel:{src:'',contentWindow:{postMessage:(data)=>messages.push(data)}},
  run:{disabled:false},download:{},progress:{textContent:''},
  addEventListener:(type,handler)=>{handlers[type]=handler},
  setTimeout:(callback)=>{callback();return 1},
  URL,Blob,Number,Promise,JSON,Error,
};
context.window=context;
vm.runInNewContext(fs.readFileSync(0,'utf8'),context);
(async()=>{
  await context.runAudit([67],1200);
  assert.equal(context.panel.src,'/panel/67');
  function call(id,method,args,legacy=true){
    messages.length=0;
    handlers.message({source:context.panel.contentWindow,
      data:{type:'framey:call',id,method,args,legacy}});
    return messages.at(-1);
  }
  const history=call(1,'get_recent_data',[{lookback:5}]);
  assert.equal(history.result.success,true);
  assert.deepEqual(JSON.parse(JSON.stringify(history.result.result)),
    {x:[0.2,0.8],cap:[0.89,0.88],power_data:[{name:'Framey private',average_power:1.5}]});
  assert.equal(call(2,'set_app',[{app:'Framey private'}]).result.result,true);
  assert.match(call(3,'get_recent_data',[{lookback:8}]).error,/rejects backend method/);
  assert.match(call(4,'delete_all',[{}]).error,/rejects backend method/);
  assert.match(call(5,'get_recent_data',[{lookback:1}],false).error,/backend method blocked/);
  assert.deepEqual(JSON.parse(JSON.stringify(context.batteryFixtureCalls)),[
    {method:'get_recent_data',lookback:5},
    {method:'set_app',lookback:null},
    {method:'get_recent_data',lookback:8},
    {method:'delete_all',lookback:null},
  ]);
})().catch(error=>{console.error(error);process.exitCode=1});
'''
        result = subprocess.run(['node', '-e', script], input=page_script,
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    @unittest.skipUnless(shutil.which('node'), 'Node is needed for the browser reply check')
    def test_network_sentinel_fixture_is_read_only_and_exact_plugin_scoped(self):
        page_script = audit.PAGE.split('<script>', 1)[1].split('</script>', 1)[0]
        for old, new in [('CATALOG_DATA', '[{"id":114,"name":"Network Sentinel"}]'),
                         ('LIBRARY_DATA', 'null'), ('RUNNING_DATA', 'null'),
                         ('BATTERY_FIXTURE', 'false'), ('NETWORK_FIXTURE', 'true'),
                         ('NOTIFICATIONS_FIXTURE', 'false'), ('THEME_MUSIC_FIXTURE', 'false'),
                         ('WINE_FIXTURE', 'false'), ('WINE_STATE', 'null')]:
            page_script = page_script.replace(old, new)
        script = r'''
const assert=require('node:assert/strict');
const vm=require('node:vm');
const fs=require('node:fs');
const messages=[],handlers={};
const context={panel:{src:'',contentWindow:{postMessage:data=>messages.push(data)}},
  run:{disabled:false},download:{},progress:{textContent:''},
  addEventListener:(type,handler)=>{handlers[type]=handler},
  setTimeout:callback=>{callback();return 1},
  URL,Blob,Number,Promise,JSON,Error,Object};
context.window=context;
vm.runInNewContext(fs.readFileSync(0,'utf8'),context);
(async()=>{
  await context.runAudit([114],1200);
  assert.equal(context.panel.src,'/panel/114');
  function call(method,legacy=false){
    messages.length=0;
    handlers.message({source:context.panel.contentWindow,
      data:{type:'framey:call',id:1,method,args:[],legacy}});
    return messages.at(-1);
  }
  for(const method of ['get_network_status','get_live_ping','get_settings',
    'get_connection_info','get_network_history']){
    assert.ok(Object.hasOwn(call(method),'result'),method);
  }
  assert.equal(call('get_settings').result.auto_monitor,false);
  for(const method of ['start_monitoring','stop_monitoring','update_settings',
    'clear_history','test_single_ping','test_dns','scan_wifi_networks']){
    assert.match(call(method).error,/rejects backend method/,method);
  }
  assert.match(call('get_network_status',true).error,/backend method blocked/);
  assert.equal(context.networkFixtureCalls.length,13);
})().catch(error=>{console.error(error);process.exitCode=1});
'''
        result = subprocess.run(['node', '-e', script], input=page_script,
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    @unittest.skipUnless(shutil.which('node'), 'Node is needed for the browser reply check')
    def test_decky_notifications_fixture_denies_trust_and_clear(self):
        page_script = audit.PAGE.split('<script>', 1)[1].split('</script>', 1)[0]
        for old, new in [('CATALOG_DATA', '[{"id":79,"name":"Decky Notifications"}]'),
                         ('LIBRARY_DATA', 'null'), ('RUNNING_DATA', 'null'),
                         ('BATTERY_FIXTURE', 'false'), ('NETWORK_FIXTURE', 'false'),
                         ('NOTIFICATIONS_FIXTURE', 'true'), ('THEME_MUSIC_FIXTURE', 'false'),
                         ('WINE_FIXTURE', 'false'), ('WINE_STATE', 'null')]:
            page_script = page_script.replace(old, new)
        script = r'''
const assert=require('node:assert/strict');
const vm=require('node:vm');
const fs=require('node:fs');
const messages=[],handlers={};
const context={panel:{src:'',contentWindow:{postMessage:data=>messages.push(data)}},
  run:{disabled:false},download:{},progress:{textContent:''},
  addEventListener:(type,handler)=>{handlers[type]=handler},
  setTimeout:callback=>{callback();return 1},
  URL,Blob,Number,Promise,JSON,Error,Object};
context.window=context;
vm.runInNewContext(fs.readFileSync(0,'utf8'),context);
(async()=>{
  await context.runAudit([79],1200);
  assert.equal(context.panel.src,'/panel/79');
  function call(method,legacy=true){
    messages.length=0;
    handlers.message({source:context.panel.contentWindow,
      data:{type:'framey:call',id:1,method,args:[{}],legacy}});
    return messages.at(-1);
  }
  assert.equal(call('device_list').result.result[0].name,'Private test phone');
  assert.equal(call('notification_list').result.result[0].body,'Local fixture body');
  assert.equal(call('get_event').result.result,null);
  for(const method of ['trust_device','notifications_clear','unknown']){
    assert.match(call(method).error,/rejects backend method/,method);
  }
  assert.match(call('notification_list',false).error,/backend method blocked/);
  assert.deepEqual(JSON.parse(JSON.stringify(context.notificationsFixtureCalls)),
    ['device_list','notification_list','get_event','trust_device','notifications_clear','unknown']);
  assert.deepEqual(JSON.parse(JSON.stringify(context.notificationsFixtureDenied)),
    ['trust_device','notifications_clear','unknown']);
})().catch(error=>{console.error(error);process.exitCode=1});
'''
        result = subprocess.run(['node', '-e', script], input=page_script,
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    @unittest.skipUnless(shutil.which('node'), 'Node is needed for the browser reply check')
    def test_theme_music_fixture_saves_only_private_settings(self):
        page_script = audit.PAGE.split('<script>', 1)[1].split('</script>', 1)[0]
        for old, new in [('CATALOG_DATA', '[{"id":52,"name":"Game Theme Music"}]'),
                         ('LIBRARY_DATA', 'null'), ('RUNNING_DATA', 'null'),
                         ('BATTERY_FIXTURE', 'false'), ('NETWORK_FIXTURE', 'false'),
                         ('NOTIFICATIONS_FIXTURE', 'false'), ('THEME_MUSIC_FIXTURE', 'true'),
                         ('WINE_FIXTURE', 'false'), ('WINE_STATE', 'null')]:
            page_script = page_script.replace(old, new)
        script = r'''
const assert=require('node:assert/strict');
const vm=require('node:vm');
const fs=require('node:fs');
const messages=[],handlers={};
const context={panel:{src:'',contentWindow:{postMessage:data=>messages.push(data)}},
  run:{disabled:false},download:{},progress:{textContent:''},
  addEventListener:(type,handler)=>{handlers[type]=handler},
  setTimeout:callback=>{callback();return 1},
  URL,Blob,Number,Promise,JSON,Error,Object,Array,structuredClone};
context.window=context;
vm.runInNewContext(fs.readFileSync(0,'utf8'),context);
(async()=>{
  await context.runAudit([52],1200);
  assert.equal(context.panel.src,'/panel/52');
  function call(method,args,legacy=false){
    messages.length=0;
    handlers.message({source:context.panel.contentWindow,
      data:{type:'framey:call',id:1,method,args,legacy}});
    return messages.at(-1);
  }
  const initial={defaultMuted:false,useYtDlp:false,downloadAudio:false,
    invidiousInstance:'https://inv.tux.pizza',volume:1};
  assert.deepEqual(call('get_setting',['settings',initial]).result,initial);
  const changed={...initial,volume:0.4,defaultMuted:true};
  assert.equal(call('set_setting',['settings',changed]).result,null);
  changed.volume=0.9; // Fixture must retain a detached copy.
  assert.equal(call('get_setting',['settings',initial]).result.volume,0.4);
  for(const [method,args,legacy] of [
    ['set_setting',['settings',{...initial,volume:2}],false],
    ['set_setting',['other',initial],false],
    ['get_setting',['settings',initial],true],
    ['download_audio',[],false],
    ['search',[],false]])
    assert.match(call(method,args,legacy).error,/blocked|rejects backend method/);
  assert.equal(context.themeMusicFixtureState.volume,0.4);
})().catch(error=>{console.error(error);process.exitCode=1});
'''
        result = subprocess.run(['node', '-e', script], input=page_script,
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_digest_checked_archive_renders_without_installed_plugin(self):
        bundle = b"import './chunks/frontend.js';"
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, 'w') as archive:
            archive.writestr('Example/dist/index.js', bundle)
            archive.writestr('Example/dist/chunks/frontend.js', b'export const ready = true;')
        data = stream.getvalue()
        digest = hashlib.sha256(data).hexdigest()
        record = {'id':42, 'folder':'Example', 'sha256':digest}
        page = audit.render_panel(record, data)
        self.assertIn(base64.b64encode(bundle), page)
        self.assertIn(f'/framey/module/42/{digest}/index.js'.encode(), page)
        self.assertIn(b'const report=(kind,message)', page)
        with self.assertRaisesRegex(ValueError, 'hash mismatch'):
            audit.render_panel({**record, 'sha256':'0'*64}, data)
        with self.assertRaisesRegex(ValueError, 'requires plugin 118'):
            audit.render_panel(record, data, speed_test_mock=True)

        with tempfile.TemporaryDirectory() as directory:
            cache = Path(directory)
            (cache/(digest+'.zip')).write_bytes(data)
            records = {42:record}
            route = f'/framey/module/42/{digest}/'
            self.assertEqual(audit.read_module_asset(route+'index.js', records, cache), bundle)
            self.assertEqual(audit.read_module_asset(route+'chunks/frontend.js', records, cache),
                             b'export const ready = true;')
            for bad in (f'/framey/module/42/{"0"*64}/index.js',
                        route+'chunks/../frontend.js', route+'other.json',
                        f'/framey/module/042/{digest}/index.js'):
                with self.subTest(bad=bad), self.assertRaises((ValueError, KeyError)):
                    audit.read_module_asset(bad, records, cache)
            (cache/(digest+'.zip')).write_bytes(data+b'changed')
            with self.assertRaisesRegex(ValueError, 'hash mismatch'):
                audit.read_module_asset(route+'index.js', records, cache)
