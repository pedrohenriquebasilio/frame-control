"""The local frontend audit still renders receipt-bound Framey panels."""
import sandbox  # noqa: F401
import base64
import contextlib
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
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
    def _has_waitid_nowait():
        return os.name != 'nt' and all(
            hasattr(os, name) for name in ('waitid', 'P_PID', 'WEXITED', 'WNOWAIT', 'WNOHANG')
        )

    @staticmethod
    def _has_kqueue_proc_exit():
        return os.name != 'nt' and all(
            hasattr(select, name)
            for name in (
                'kqueue',
                'kevent',
                'KQ_FILTER_PROC',
                'KQ_EV_ADD',
                'KQ_EV_ONESHOT',
                'KQ_NOTE_EXIT',
            )
        )

    @classmethod
    def _supports_nonreaping_exit_wait(cls):
        return cls._has_waitid_nowait() or cls._has_kqueue_proc_exit()

    class _ExitWatcher:
        """Observe child exit without reaping via POSIX waitid or kqueue when available."""

        def __init__(self, proc, *, use_waitid, use_kqueue):
            self._proc = proc
            self._use_waitid = use_waitid
            self._kq = None
            self._exited = proc.returncode is not None
            if not self._exited and not use_waitid and use_kqueue:
                kq = select.kqueue()
                try:
                    event = select.kevent(
                        proc.pid,
                        filter=select.KQ_FILTER_PROC,
                        flags=select.KQ_EV_ADD | select.KQ_EV_ONESHOT,
                        fflags=select.KQ_NOTE_EXIT,
                    )
                    kq.control([event], 0, 0)
                except ProcessLookupError:
                    # Child is already exiting/zombie while still unreaped by us.
                    kq.close()
                    self._exited = True
                except Exception:
                    kq.close()
                    raise
                else:
                    self._kq = kq

        def has_exited(self):
            if self._exited or self._proc.returncode is not None:
                self._exited = True
                return True
            if self._use_waitid:
                exited = (
                    os.waitid(
                        os.P_PID,
                        self._proc.pid,
                        os.WEXITED | os.WNOWAIT | os.WNOHANG,
                    )
                    is not None
                )
                if exited:
                    self._exited = True
                return exited
            if self._kq is not None:
                events = self._kq.control(None, 1, 0.0)
                if any(ev.fflags & select.KQ_NOTE_EXIT for ev in events):
                    self._exited = True
                    return True
                return False
            if self._proc.poll() is not None:
                self._exited = True
                return True
            return False

        def wait(self, timeout):
            if self._exited or self._proc.returncode is not None:
                self._exited = True
                return
            if self._kq is not None:
                deadline = time.monotonic() + timeout
                while not self.has_exited():
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise subprocess.TimeoutExpired(self._proc.args, timeout)
                    events = self._kq.control(None, 1, remaining)
                    if any(ev.fflags & select.KQ_NOTE_EXIT for ev in events):
                        self._exited = True
                        return
                return
            if not self._use_waitid:
                self._proc.wait(timeout=timeout)
                self._exited = True
                return
            deadline = time.monotonic() + timeout
            delay = 0.0005
            while not self.has_exited():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(self._proc.args, timeout)
                delay = min(delay * 2, remaining, 0.05)
                time.sleep(delay)

        def close(self):
            if self._kq is not None:
                try:
                    self._kq.close()
                finally:
                    self._kq = None

    @staticmethod
    def _kill_process_tree(proc):
        # Only signal the owned process group while the session leader is unreaped
        # so proc.pid / PGID cannot have been recycled to an unrelated process.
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
            thread.join(timeout=max(0.0, deadline - time.monotonic()))
        return all(not thread.is_alive() for thread in threads)

    def _cleanup_process(self, proc, threads, teardown_timeout):
        teardown_started = time.monotonic()
        teardown_deadline = teardown_started + teardown_timeout
        self._kill_process_tree(proc)
        if proc.returncode is None:
            try:
                proc.wait(timeout=max(0.0, teardown_deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                pass
        reaped = proc.returncode is not None
        pipes_drained = self._join_threads(
            threads, max(0.0, teardown_deadline - time.monotonic())
        )
        teardown_elapsed = time.monotonic() - teardown_started
        return pipes_drained, (
            f'teardown={teardown_elapsed:.3f}s rc={proc.returncode} '
            f'reaped={reaped} pipes_drained={pipes_drained}'
        )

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
        execution_timeout budget. Reader/writer threads drain and close their own
        pipes on both POSIX and Windows; POSIX platforms with waitid(WNOWAIT) or
        kqueue(EVFILT_PROC/NOTE_EXIT) terminate the owned process group while the
        session leader is still unreaped, then reap and drain within
        teardown_timeout without closing streams under active readers.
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

        def close_stream(stream):
            if stream is not None:
                try:
                    stream.close()
                except (OSError, ValueError):
                    pass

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
                close_stream(proc.stdin)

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
            finally:
                close_stream(proc.stdout)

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
                close_stream(proc.stderr)
                with cond:
                    state['stderr_done'] = True
                    cond.notify_all()

        stream_threads = [
            (proc.stdout, threading.Thread(target=read_stdout, daemon=True)),
            (proc.stderr, threading.Thread(target=read_stderr, daemon=True)),
        ]
        if input_text is not None:
            stream_threads.append((proc.stdin, threading.Thread(target=write_stdin, daemon=True)))
        threads = [thread for _, thread in stream_threads]
        cleaned_up = False
        watcher = None

        def cleanup():
            nonlocal cleaned_up
            result = self._cleanup_process(proc, threads, teardown_timeout)
            cleaned_up = True
            return result

        try:
            watcher = self._ExitWatcher(
                proc,
                use_waitid=self._has_waitid_nowait(),
                use_kqueue=self._has_kqueue_proc_exit(),
            )
            for thread in threads:
                thread.start()

            started = time.monotonic()
            startup_deadline = started + startup_timeout
            exited = False
            with cond:
                while not state['ready'] and not state['stderr_done']:
                    remaining = startup_deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    exited = watcher.has_exited()
                    if exited:
                        break
                    cond.wait(timeout=min(remaining, 0.05))
                ready = state['ready']
                stderr_done = state['stderr_done']
            startup_elapsed = time.monotonic() - started

            if not ready:
                timed_out = not (stderr_done or exited)
                if not timed_out:
                    try:
                        watcher.wait(max(0.5, startup_deadline - time.monotonic()))
                    except subprocess.TimeoutExpired:
                        timed_out = True
                pipes_drained, teardown = cleanup()
                stdout, stderr = snapshot_output()
                if timed_out:
                    self.fail(
                        f'Speed Test fixture startup exceeded {startup_timeout}s '
                        f'before {ready_stage!r} '
                        f'(startup={startup_elapsed:.3f}s, {teardown}); '
                        f'stdout={stdout!r}; stages={stderr!r}'
                    )
                with cond:
                    ready = state['ready']
                if not pipes_drained:
                    phase = 'exit' if ready else 'startup exit'
                    self.fail(
                        f'Speed Test fixture pipes did not close within '
                        f'{teardown_timeout}s after {phase} '
                        f'(startup={startup_elapsed:.3f}s, {teardown}); '
                        f'stdout={stdout!r}; stages={stderr!r}'
                    )
                if not ready and proc.returncode == 0:
                    self.fail(
                        f'Speed Test fixture exited 0 without reaching '
                        f'{ready_stage!r} (startup={startup_elapsed:.3f}s); '
                        f'stdout={stdout!r}; stages={stderr!r}'
                    )
                return subprocess.CompletedProcess(command, proc.returncode, stdout, stderr)

            exec_started = time.monotonic()
            try:
                watcher.wait(execution_timeout)
            except subprocess.TimeoutExpired:
                exec_elapsed = time.monotonic() - exec_started
                _, teardown = cleanup()
                stdout, stderr = snapshot_output()
                self.fail(
                    f'Speed Test fixture exceeded {execution_timeout}s '
                    f'after {ready_stage!r} '
                    f'(startup={startup_elapsed:.3f}s, execution={exec_elapsed:.3f}s, '
                    f'{teardown}); stdout={stdout!r}; stages={stderr!r}'
                )
            exec_elapsed = time.monotonic() - exec_started
            pipes_drained, teardown = cleanup()
            stdout, stderr = snapshot_output()
            if not pipes_drained:
                self.fail(
                    f'Speed Test fixture pipes did not close within '
                    f'{teardown_timeout}s after exit '
                    f'(startup={startup_elapsed:.3f}s, execution={exec_elapsed:.3f}s, '
                    f'{teardown}); stdout={stdout!r}; stages={stderr!r}'
                )
            return subprocess.CompletedProcess(command, proc.returncode, stdout, stderr)
        finally:
            if watcher is not None:
                watcher.close()
            if not cleaned_up:
                self._cleanup_process(proc, [t for t in threads if t.is_alive()], teardown_timeout)
            for stream, thread in stream_threads:
                if not thread.is_alive():
                    close_stream(stream)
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

    @unittest.skipUnless(shutil.which('node'), 'Node is needed for the mock fetch check')
    def test_speed_test_replay_cleans_up_inherited_descriptors_after_exit(self):
        def wait_threads_gone(before, timeout=2.0):
            deadline = time.monotonic() + timeout
            while True:
                leaked = [t for t in threading.enumerate() if t not in before and t.is_alive()]
                if not leaked or time.monotonic() >= deadline:
                    return leaked
                time.sleep(0.02)

        if os.name == 'nt':
            # On Windows, Node stdio inheritance does not reliably keep an
            # anonymous pipe open across exit, and we must not send arbitrary
            # PID signals. Retain an extra writer on the real stdout pipe owned
            # by this fixture so drained output succeeds and held output times
            # out deterministically until the fixture releases the writer.
            @contextlib.contextmanager
            def stdout_pipe_fixture(*, hold_writer):
                read_fd, write_fd = os.pipe()
                real_popen = subprocess.Popen

                def wrapped_popen(*args, **kwargs):
                    nonlocal read_fd, write_fd
                    if read_fd is None or kwargs.get('stdout') is not subprocess.PIPE:
                        return real_popen(*args, **kwargs)
                    kwargs = dict(kwargs)
                    kwargs['stdout'] = write_fd
                    proc = real_popen(*args, **kwargs)
                    try:
                        proc.stdout = io.open(
                            read_fd,
                            'r',
                            encoding=kwargs.get('encoding'),
                            errors=kwargs.get('errors'),
                        )
                        read_fd = None
                    except BaseException:
                        proc.kill()
                        proc.wait()
                        for stream in (proc.stdin, proc.stderr):
                            if stream is not None:
                                stream.close()
                        raise
                    if not hold_writer:
                        os.close(write_fd)
                        write_fd = None
                    return proc

                def release_writer():
                    nonlocal write_fd
                    if write_fd is not None:
                        os.close(write_fd)
                        write_fd = None

                try:
                    with mock.patch.object(subprocess, 'Popen', side_effect=wrapped_popen):
                        yield release_writer
                finally:
                    if read_fd is not None:
                        os.close(read_fd)
                    release_writer()

            probe_script = (
                "const fs = require('node:fs');\n"
                "fs.writeSync(1, 'stdout-probe\\n');\n"
                "fs.writeSync(2, `${performance.now().toFixed(1)}ms Response initialized\\n`);\n"
                "process.exit(0);\n"
            )

            # Control: when the extra writer is closed after spawn, real Node
            # stdout drains cleanly and the helper succeeds without leaks.
            before_threads = set(threading.enumerate())
            with stdout_pipe_fixture(hold_writer=False):
                drained = self._run_staged_node(
                    probe_script,
                    None,
                    startup_timeout=SPEED_TEST_STARTUP_TIMEOUT,
                    execution_timeout=SPEED_TEST_EXECUTION_TIMEOUT,
                    teardown_timeout=2.0,
                )
            self.assertEqual(drained.returncode, 0, drained.stderr)
            self.assertEqual(drained.stdout, 'stdout-probe\n')
            self.assertIn('Response initialized', drained.stderr)
            self.assertEqual(wait_threads_gone(before_threads, 2.0), [])

            # Held writer: while the fixture retains the extra writer on Node's
            # real stdout pipe, the helper must fail within teardown_timeout
            # without blocking on stream.close(); releasing the writer must then
            # let the reader thread exit cleanly.
            before_threads = set(threading.enumerate())
            with stdout_pipe_fixture(hold_writer=True) as release_writer:
                started = time.monotonic()
                with self.assertRaises(AssertionError) as failure:
                    self._run_staged_node(
                        probe_script,
                        None,
                        startup_timeout=SPEED_TEST_STARTUP_TIMEOUT,
                        execution_timeout=SPEED_TEST_EXECUTION_TIMEOUT,
                        teardown_timeout=0.3,
                    )
                elapsed = time.monotonic() - started
                message = str(failure.exception)
                self.assertIn(
                    'Speed Test fixture pipes did not close within 0.3s after exit',
                    message,
                )
                self.assertIn('rc=0', message)
                self.assertIn('reaped=True', message)
                self.assertIn('pipes_drained=False', message)
                stdout_part = message.split('stdout=', 1)[1].split('; stages=', 1)[0]
                self.assertIn('stdout-probe', stdout_part)
                self.assertIn('Response initialized', message.split('stages=', 1)[1])
                teardown_match = re.search(r'teardown=(\d+\.\d+)s', message)
                self.assertIsNotNone(teardown_match, message)
                self.assertGreaterEqual(float(teardown_match.group(1)), 0.2)
                self.assertLess(float(teardown_match.group(1)), 2.0)
                self.assertLess(elapsed, SPEED_TEST_EXECUTION_TIMEOUT)
                self.assertTrue(
                    any(t not in before_threads and t.is_alive() for t in threading.enumerate()),
                    'expected stdout reader thread to stay alive while extra writer is held',
                )
                release_writer()
            self.assertEqual(wait_threads_gone(before_threads, 2.0), [])
            return

        def read_pids(path):
            if not path.exists():
                return []
            return [int(token) for token in path.read_text(encoding='utf-8').split()]

        def wait_dead(pid, timeout=2.0):
            deadline = time.monotonic() + timeout
            while True:
                try:
                    if os.waitpid(pid, os.WNOHANG)[0] == pid:
                        return True
                except ChildProcessError:
                    pass
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    return True
                if time.monotonic() >= deadline:
                    return False
                time.sleep(0.02)

        def kill_and_wait(pid):
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
            wait_dead(pid)

        with tempfile.TemporaryDirectory() as directory:
            tmp = Path(directory)
            can_clean_group = self._supports_nonreaping_exit_wait()
            if sys.platform == 'darwin' and hasattr(select, 'kqueue'):
                self.assertTrue(can_clean_group)
            if sys.platform.startswith('linux') and hasattr(os, 'waitid'):
                self.assertTrue(can_clean_group)

            # 1. Normal leader exit with a same-group child holding stdout open:
            #    platforms with non-reaping waits must terminate the owned group
            #    before fixture teardown; platforms without must fail within the
            #    bounded teardown timeout without signaling after leader reaping.
            marker = tmp / 'same-group-stdout.pid'
            preload = tmp / 'spawn-same-group.js'
            preload.write_text(
                "const {spawn} = require('node:child_process');\n"
                "const child = spawn(process.execPath, ['-e', 'setTimeout(()=>{}, 30000)'], "
                "{stdio: ['ignore', 'inherit', 'ignore']});\n"
                f"require('node:fs').writeFileSync({json.dumps(str(marker))}, "
                "`${process.pid} ${child.pid}`);\n"
                "child.unref();\n",
                encoding='utf-8',
            )
            before_threads = set(threading.enumerate())
            child_dead = False
            try:
                started = time.monotonic()
                if can_clean_group:
                    result = self._run_staged_node(
                        SPEED_TEST_REPLAY_SCRIPT,
                        audit.SPEED_TEST_FETCH,
                        startup_timeout=SPEED_TEST_STARTUP_TIMEOUT,
                        execution_timeout=SPEED_TEST_EXECUTION_TIMEOUT,
                        teardown_timeout=2.0,
                        node_args=('-r', str(preload)),
                    )
                    elapsed = time.monotonic() - started
                    leader_pid, child_pid = read_pids(marker)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn('all assertions passed', result.stderr)
                    self.assertLess(elapsed, 5.0)
                    self.assertTrue(wait_dead(leader_pid), f'leader {leader_pid} still alive')
                    child_dead = wait_dead(child_pid)
                    self.assertTrue(child_dead, f'same-group child {child_pid} leaked')
                    self.assertEqual(wait_threads_gone(before_threads, 0.5), [])
                else:
                    with self.assertRaises(AssertionError) as failure:
                        self._run_staged_node(
                            SPEED_TEST_REPLAY_SCRIPT,
                            audit.SPEED_TEST_FETCH,
                            startup_timeout=SPEED_TEST_STARTUP_TIMEOUT,
                            execution_timeout=SPEED_TEST_EXECUTION_TIMEOUT,
                            teardown_timeout=0.3,
                            node_args=('-r', str(preload)),
                        )
                    elapsed = time.monotonic() - started
                    leader_pid, child_pid = read_pids(marker)
                    message = str(failure.exception)
                    self.assertIn(
                        'Speed Test fixture pipes did not close within 0.3s after exit',
                        message,
                    )
                    self.assertIn('rc=0', message)
                    self.assertIn('reaped=True', message)
                    self.assertIn('pipes_drained=False', message)
                    self.assertIn('all assertions passed', message.split('stages=', 1)[1])
                    self.assertLess(elapsed, 5.0)
                    self.assertTrue(wait_dead(leader_pid), f'leader {leader_pid} still alive')
                    os.kill(child_pid, 0)
            finally:
                if not child_dead:
                    for pid in read_pids(marker)[1:]:
                        kill_and_wait(pid)
            if not can_clean_group:
                self.assertTrue(wait_dead(child_pid), f'same-group child {child_pid} leaked')
                self.assertEqual(wait_threads_gone(before_threads, 2.0), [])

            # 2. Startup failure before ready_stage with a same-group child holding stderr:
            #    must not stall on startup_timeout; cleans up owned group when non-reaping
            #    waits are available, otherwise fails within teardown_timeout.
            stderr_marker = tmp / 'same-group-stderr.pid'
            startup_script = (
                "const {spawn} = require('node:child_process');\n"
                "const fs = require('node:fs');\n"
                "const child = spawn(process.execPath, ['-e', 'setTimeout(()=>{}, 30000)'], "
                "{stdio: ['ignore', 'ignore', 'inherit']});\n"
                f"fs.writeFileSync({json.dumps(str(stderr_marker))}, String(child.pid));\n"
                "child.unref();\n"
                "fs.writeSync(2, `${performance.now().toFixed(1)}ms node started\\n`);\n"
                "throw new Error('startup boom');\n"
            )
            before_threads = set(threading.enumerate())
            stderr_child_dead = False
            try:
                started = time.monotonic()
                if can_clean_group:
                    startup_fail = self._run_staged_node(
                        startup_script,
                        None,
                        startup_timeout=15.0,
                        execution_timeout=10.0,
                        teardown_timeout=2.0,
                    )
                    elapsed = time.monotonic() - started
                    (stderr_child_pid,) = read_pids(stderr_marker)
                    self.assertNotEqual(startup_fail.returncode, 0)
                    self.assertIn('startup boom', startup_fail.stderr)
                    self.assertIn('node started', startup_fail.stderr)
                    self.assertLess(elapsed, 5.0)
                    stderr_child_dead = wait_dead(stderr_child_pid)
                    self.assertTrue(
                        stderr_child_dead,
                        f'startup same-group child {stderr_child_pid} leaked',
                    )
                    self.assertEqual(wait_threads_gone(before_threads, 0.5), [])
                else:
                    with self.assertRaises(AssertionError) as failure:
                        self._run_staged_node(
                            startup_script,
                            None,
                            startup_timeout=15.0,
                            execution_timeout=10.0,
                            teardown_timeout=0.3,
                        )
                    elapsed = time.monotonic() - started
                    (stderr_child_pid,) = read_pids(stderr_marker)
                    message = str(failure.exception)
                    self.assertIn(
                        'Speed Test fixture pipes did not close within 0.3s after startup exit',
                        message,
                    )
                    self.assertRegex(message, r'rc=(?!0\b)-?\d+')
                    self.assertIn('reaped=True', message)
                    self.assertIn('pipes_drained=False', message)
                    stages_part = message.split('stages=', 1)[1]
                    self.assertIn('startup boom', stages_part)
                    self.assertIn('node started', stages_part)
                    self.assertLess(elapsed, 5.0)
                    os.kill(stderr_child_pid, 0)
            finally:
                if not stderr_child_dead:
                    for pid in read_pids(stderr_marker):
                        kill_and_wait(pid)
            if not can_clean_group:
                self.assertTrue(
                    wait_dead(stderr_child_pid),
                    f'startup same-group child {stderr_child_pid} leaked',
                )
                self.assertEqual(wait_threads_gone(before_threads, 2.0), [])

            # 3. Unowned/detached child holding stdout:
            #    must fail within teardown_timeout without blocking on stream.close(),
            #    and must never signal the unrelated process group.
            detached_marker = tmp / 'detached-stdout.pid'
            detached_script = (
                "const {spawn} = require('node:child_process');\n"
                "const fs = require('node:fs');\n"
                "const child = spawn(process.execPath, ['-e', 'setTimeout(()=>{}, 15000)'], "
                "{stdio: ['ignore', 'inherit', 'ignore'], detached: true});\n"
                f"fs.writeFileSync({json.dumps(str(detached_marker))}, String(child.pid));\n"
                "child.unref();\n"
                "fs.writeSync(2, `${performance.now().toFixed(1)}ms Response initialized\\n`);\n"
                "process.exit(0);\n"
            )
            before_threads = set(threading.enumerate())
            try:
                started = time.monotonic()
                with self.assertRaises(AssertionError) as failure:
                    self._run_staged_node(
                        detached_script,
                        None,
                        startup_timeout=SPEED_TEST_STARTUP_TIMEOUT,
                        execution_timeout=5.0,
                        teardown_timeout=0.3,
                    )
                elapsed = time.monotonic() - started
                (detached_pid,) = read_pids(detached_marker)
                message = str(failure.exception)
                self.assertIn(
                    'Speed Test fixture pipes did not close within 0.3s after exit',
                    message,
                )
                self.assertIn('rc=0', message)
                self.assertIn('reaped=True', message)
                self.assertIn('pipes_drained=False', message)
                self.assertIn('Response initialized', message.split('stages=', 1)[1])
                self.assertLess(elapsed, 5.0)
                # Detached child belongs to a different process group and must be untouched.
                os.kill(detached_pid, 0)
            finally:
                for pid in read_pids(detached_marker):
                    kill_and_wait(pid)
            self.assertEqual(wait_threads_gone(before_threads, 2.0), [])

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
