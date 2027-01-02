"""Independent harmless process/IPC fixtures; no actual API, secrets or mutants."""

from contextlib import contextmanager
import io
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

import mutation_process_provider as bounded
import mutation_provider as provider
import mutation_transport as transport
import test_mutation_transport as transport_fixtures

RUN = '/repos/fixture/project/actions/runs/51'
ZIP = '/repos/fixture/project/actions/artifacts/201/zip'
HOST = 'artifacts.example.com'
CANARY = 'independent_synthetic_canary'
URL = 'https://' + HOST + '/opaque?signature=independent_signed_canary'
PANEL = str(Path(__file__).resolve().parent)


def frame(body=b'{}'):
    # Deliberately encode the documented wire bytes independently.
    return b'MIMASREAD1' + len(body).to_bytes(4, 'big') + body


def alive(pid):
    try:
        text = Path('/proc/' + str(pid) + '/stat').read_text()
    except FileNotFoundError:
        return False
    return text.split(') ', 1)[1][0] != 'Z'


class Spawn:
    """Trusted hook substitutes only an inert Python child, never a request."""
    def __init__(self, source):
        self.source = source
        self.calls = []
        self.children = []

    def __call__(self, command, **options):
        self.calls.append((command, options.copy()))
        process = subprocess.Popen([sys.executable, '-I', '-c', self.source], **options)
        self.children.append(process)
        return process


def raw_source(raw, suffix=''):
    return 'import os,sys,time; sys.stdin.buffer.read(); os.write(1,' + repr(raw) + '); ' + suffix


def worker_source(phase='success', marker=None, values=None):
    # Exercise the actual child worker and existing provider; its HTTPS sender
    # is replaced before construction. The marker contains only a PID/phase.
    return '''
import sys, os, time, io, json
from contextlib import contextmanager
sys.path.insert(0, PANEL)
import mutation_process_provider as m
PHASE = PHASE_VALUE
MARKER = MARKER_VALUE
VALUES = VALUES_VALUE
def mark(value):
    if MARKER:
        with open(MARKER, 'a') as f: f.write(value + '\\n')
class Response:
    def __init__(self, status, headers, raw):
        self.status, self.headers, self.raw = status, headers, io.BytesIO(raw)
    def read(self, size, timeout):
        if PHASE == 'body':
            mark('phase:body')
            time.sleep(20)
        return self.raw.read(size)
class Sender:
    @contextmanager
    def request(self, host, path, headers, timeout):
        if MARKER:
            with open(MARKER, 'a') as f: f.write(host + '\\n')
        if PHASE == 'headers' or (PHASE == 'redirect' and host != 'api.github.com'):
            mark('phase:' + PHASE)
            time.sleep(20)
        if PHASE == 'error':
            raise RuntimeError(CANARY_VALUE + URL_VALUE)
        if host == 'api.github.com' and path.endswith('/zip'):
            response = Response(302, [('Location', 'https://' + HOST_VALUE + path + '?signature=independent_signed_canary')], b'')
        else:
            key = path.split('?', 1)[0] if host != 'api.github.com' else path
            response = Response(200, [('Content-Type', 'application/zip' if host != 'api.github.com' else 'application/json')],
                                VALUES.get(key, b'{}'))
        try: yield response
        finally:
            if PHASE == 'exit':
                mark('phase:exit')
                time.sleep(20)
m.provider._HTTPSSender = Sender
sys.exit(m._worker_main())
'''.replace('PANEL', repr(PANEL)).replace('PHASE_VALUE', repr(phase)).replace('MARKER_VALUE', repr(marker)).replace('VALUES_VALUE', repr(values or {})).replace('CANARY_VALUE', repr(CANARY)).replace('URL_VALUE', repr(URL)).replace('HOST_VALUE', repr(HOST))


@unittest.skipUnless(sys.platform == 'linux', 'Linux process-group adapter')
class IndependentProcess(unittest.TestCase):
    def make(self, source=None, **options):
        spawn = Spawn(raw_source(frame()) if source is None else source)
        value = bounded.ProcessReadProvider('fixture/project', 51, 3, _spawn=spawn, **options)
        return value, spawn

    def read(self, value, path=RUN):
        with value.open_read(path) as stream:
            return stream.read()

    def refused(self, value, path=RUN):
        with self.assertRaises(provider.ProviderError) as caught:
            self.read(value, path)
        text = str(caught.exception)
        self.assertNotIn(CANARY, text)
        self.assertNotIn('independent_signed_canary', text)
        return text

    def test_exact_binary_frame_is_returned_only_after_child_exit(self):
        value, spawn = self.make()
        self.assertEqual(self.read(value), b'{}')
        self.assertEqual(spawn.children[0].returncode, 0)
        self.assertFalse(alive(spawn.children[0].pid))
        self.assertTrue(spawn.calls[0][1]['start_new_session'])

    def test_binary_body_and_exact_one_megabyte_boundary(self):
        for body in [b'\x00\xffbinary', b'x' * provider.MAX_RESPONSE_BYTES]:
            with self.subTest(length=len(body)):
                source = raw_source(frame(body)) if len(body) < 100 else (
                    'import sys; sys.stdin.buffer.read(); body=b\"x\"*' + str(len(body)) +
                    '; sys.stdout.buffer.write(b\"MIMASREAD1\"+len(body).to_bytes(4,\"big\")+body)')
                value, _ = self.make(source, timeout=3)
                self.assertEqual(self.read(value), body)

    def test_process_identity_remains_owned_until_group_cleanup(self):
        value, spawn = self.make()
        original = bounded.os.killpg
        observed = []
        def checked_killpg(pid, sig):
            child = spawn.children[0]
            observed.append((pid,child.returncode))
            # A completed worker must still be an unreaped zombie: keeping
            # its PID reserved prevents group-number reuse before cleanup.
            self.assertIsNone(child.returncode)
            status = Path('/proc/'+str(pid)+'/stat').read_text().split(') ',1)[1][0]
            self.assertEqual(status,'Z')
            return original(pid,sig)
        with mock.patch.object(bounded.os,'killpg',checked_killpg):
            self.assertEqual(self.read(value),b'{}')
        self.assertEqual(observed,[(spawn.children[0].pid,None)])
        self.assertEqual(spawn.children[0].returncode,0)

    def test_wire_failures_do_not_return_partial_evidence(self):
        for raw in [b'', b'MIMAS', b'XIMASREAD1' + b'\0\0\0\2{}',
                    frame()[:-1], frame() + b'ignored',
                    b'MIMASREAD1' + (provider.MAX_RESPONSE_BYTES + 1).to_bytes(4, 'big'),
                    b'MIMASREAD1' + b'\xff\xff\xff\xff']:
            with self.subTest(raw=raw[:16]):
                value, spawn = self.make(raw_source(raw))
                self.refused(value)
                self.assertIsNotNone(spawn.children[0].returncode)

    def test_valid_frame_nonzero_exit_is_not_a_pass(self):
        value, _ = self.make(raw_source(frame(), 'sys.exit(7)'))
        self.refused(value)

    def test_oversized_actual_output_is_refused_without_unbounded_buffer(self):
        value, spawn = self.make(raw_source(frame(), 'os.write(1,b"x"*2000000); time.sleep(20)'), timeout=.3)
        before=time.monotonic()
        self.refused(value)
        self.assertLess(time.monotonic()-before, 2)
        self.assertIsNotNone(spawn.children[0].returncode)

    def test_timeout_before_any_output_and_after_partial_frame(self):
        for raw in [b'', b'MIMASREAD1\0\0\0\2{', frame()]:
            with self.subTest(raw=raw):
                value, spawn = self.make(raw_source(raw, 'time.sleep(20)'), timeout=.25)
                before=time.monotonic()
                self.refused(value)
                self.assertLess(time.monotonic()-before, 2)
                self.assertIsNotNone(spawn.children[0].returncode)

    def test_late_spawn_result_is_not_accepted_as_evidence(self):
        inner = Spawn(raw_source(frame()))
        def delayed(*args, **kwargs):
            time.sleep(.25)
            return inner(*args, **kwargs)
        value = bounded.ProcessReadProvider('fixture/project',51,3,
                                            timeout=.1,_spawn=delayed)
        self.refused(value)
        self.assertEqual(len(inner.children),1)
        self.assertIsNotNone(inner.children[0].returncode)

    def test_worker_stderr_does_not_escape_to_parent_or_exception(self):
        source = raw_source(b'', 'os.write(2,'+repr((CANARY+URL).encode())+'); sys.exit(1)')
        value, spawn = self.make(source)
        self.refused(value)
        self.assertEqual(spawn.calls[0][1]['stderr'], subprocess.DEVNULL)

    def test_token_not_in_argv_and_no_ambient_environment(self):
        with mock.patch.dict(os.environ, {'GITHUB_TOKEN':CANARY, 'GH_TOKEN':CANARY,
            'HTTPS_PROXY':'http://proxy.invalid', 'PYTHONPATH':'/untrusted', 'PYTHONSTARTUP':'/untrusted'}):
            value, spawn = self.make(token=CANARY)
            self.assertEqual(self.read(value), b'{}')
        command, options = spawn.calls[0]
        self.assertNotIn(CANARY, repr(command))
        for key in ['GITHUB_TOKEN','GH_TOKEN','HTTPS_PROXY','PYTHONPATH','PYTHONSTARTUP']:
            self.assertNotIn(key, options['env'])

    def test_path_scope_is_checked_before_launch(self):
        value, spawn = self.make()
        for path in [RUN+'/', RUN.replace('/51','/52'), RUN+'?x=1',
                     '/repos/fixture/project/actions/runs/51/attempts/4/jobs?per_page=100&page=1',
                     'https://api.github.com'+RUN, None]:
            with self.subTest(path=path): self.refused(value, path)
        self.assertFalse(spawn.calls)

    def test_caller_exception_after_yield_retains_identity(self):
        value, _ = self.make()
        original = RuntimeError('independent caller failure')
        with self.assertRaises(RuntimeError) as caught:
            with value.open_read(RUN): raise original
        self.assertIs(caught.exception, original)

    def test_lifetime_deadline_is_not_reset_between_requests(self):
        value, spawn = self.make(timeout=.4, total_timeout=.5)
        self.assertEqual(self.read(value), b'{}')
        time.sleep(.55)
        self.refused(value)
        self.assertEqual(len(spawn.calls), 1)

    def test_slow_provider_phases_are_all_covered_by_parent_deadline(self):
        for phase in ['headers', 'body', 'exit', 'redirect']:
            with self.subTest(phase=phase), tempfile.TemporaryDirectory() as d:
                marker = str(Path(d)/'entered')
                value, spawn = self.make(worker_source(phase, marker), timeout=.35,
                                         redirect_hosts=(HOST,))
                before=time.monotonic()
                self.refused(value, ZIP if phase=='redirect' else RUN)
                self.assertLess(time.monotonic()-before, 2)
                self.assertIsNotNone(spawn.children[0].returncode)
                self.assertTrue(Path(marker).exists(), 'fixture must actually enter provider')
                self.assertIn('phase:' + phase, Path(marker).read_text().splitlines())

    def test_blocked_stdin_writer_still_has_parent_deadline(self):
        value, spawn = self.make('import time; time.sleep(20)', timeout=.25,
                                redirect_hosts=tuple('host'+str(i)+'.example.com' for i in range(400)))
        before=time.monotonic()
        self.refused(value)
        self.assertLess(time.monotonic()-before, 2)
        self.assertEqual(len(spawn.children), 1)
        self.assertIsNotNone(spawn.children[0].returncode)

    def test_interruption_preserves_signal_and_cleans_direct_child(self):
        value, spawn = self.make('import time; time.sleep(20)')
        selector_type = bounded.selectors.DefaultSelector
        class InterruptedSelector(selector_type):
            def select(self, timeout=None):
                raise KeyboardInterrupt('independent interruption')
        with mock.patch.object(bounded.selectors, 'DefaultSelector', InterruptedSelector):
            with self.assertRaises(KeyboardInterrupt): self.read(value)
        self.assertEqual(len(spawn.children), 1)
        self.assertIsNotNone(spawn.children[0].returncode)
        self.assertFalse(alive(spawn.children[0].pid))

    def test_invalid_budget_and_platform_do_not_launch_worker(self):
        for total in [0,-1,True,float('inf'),float('nan'),301,'1']:
            with self.subTest(total=total), self.assertRaises(ValueError):
                self.make(total_timeout=total)
        spawn = Spawn(raw_source(frame()))
        with mock.patch.object(bounded.sys, 'platform', 'win32'):
            with self.assertRaises(ValueError):
                bounded.ProcessReadProvider('fixture/project',51,3,_spawn=spawn)
        self.assertFalse(spawn.calls)

    def test_nondefault_sigchld_before_or_after_construction_never_spawns(self):
        value, spawn = self.make()
        for disposition in [signal.SIG_IGN, lambda *_: None]:
            with self.subTest(disposition=repr(disposition)):
                with mock.patch.object(bounded.signal,'getsignal',return_value=disposition):
                    with self.assertRaises(ValueError):
                        bounded.ProcessReadProvider('fixture/project',51,3,_spawn=spawn)
                    self.refused(value)
        self.assertFalse(spawn.children)

    def test_worker_redacts_original_provider_exception(self):
        value, _ = self.make(worker_source('error'))
        self.refused(value)

    def test_worker_uses_existing_provider_redirect_policy(self):
        value, _ = self.make(worker_source(), redirect_hosts=(HOST,), token=CANARY)
        self.assertEqual(self.read(value, ZIP), b'{}')
        value, _ = self.make(worker_source(), token=CANARY)
        self.refused(value, ZIP)

    def test_same_process_group_descendant_is_stopped_on_timeout(self):
        self.descendant(timeout=True)

    def test_same_process_group_descendant_is_stopped_even_on_success(self):
        self.descendant(timeout=False)

    def test_descendant_holding_stdout_cannot_close_a_successful_frame(self):
        with tempfile.TemporaryDirectory() as d:
            pidfile = Path(d)/'pid'
            source = ('import subprocess,sys,os; from pathlib import Path; '
                'sys.stdin.buffer.read(); p=subprocess.Popen([sys.executable,"-I","-c","import time; time.sleep(20)"]); '
                'Path('+repr(str(pidfile))+').write_text(str(p.pid)); os.write(1,'+repr(frame())+')')
            value, spawn = self.make(source,timeout=.25)
            try:
                self.refused(value)
                pid = int(pidfile.read_text())
                for _ in range(20):
                    if not alive(pid): break
                    time.sleep(.01)
                self.assertFalse(alive(pid))
                self.assertIsNotNone(spawn.children[0].returncode)
            finally:
                if pidfile.exists():
                    try: os.kill(int(pidfile.read_text()), signal.SIGKILL)
                    except ProcessLookupError: pass

    def descendant(self, timeout):
        with tempfile.TemporaryDirectory() as d:
            pidfile, marker = Path(d)/'pid', Path(d)/'late'
            child = 'import time; from pathlib import Path; time.sleep(.7); Path('+repr(str(marker))+').write_text("late"); time.sleep(20)'
            source = ('import subprocess,sys,os,time; from pathlib import Path; '
                'sys.stdin.buffer.read(); p=subprocess.Popen([sys.executable,"-I","-c",'+repr(child)+'], stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL); '
                'Path('+repr(str(pidfile))+').write_text(str(p.pid)); '
                + ('time.sleep(20)' if timeout else 'os.write(1,'+repr(frame())+')'))
            value, spawn = self.make(source, timeout=.3)
            try:
                if timeout: self.refused(value)
                else: self.assertEqual(self.read(value), b'{}')
                pid = int(pidfile.read_text())
                time.sleep(.8)
                self.assertFalse(marker.exists())
                self.assertFalse(alive(pid))
                self.assertIsNotNone(spawn.children[0].returncode)
            finally:
                if pidfile.exists():
                    try: os.kill(int(pidfile.read_text()), signal.SIGKILL)
                    except ProcessLookupError: pass


@unittest.skipUnless(sys.platform == 'linux', 'Linux process-group adapter')
class IndependentCollectorProcess(unittest.TestCase):
    def setUp(self):
        self.fixture = transport_fixtures.Bounded()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)

    def test_actual_process_worker_provider_transport_collector_roundtrip(self):
        f = self.fixture
        spawn = Spawn(worker_source(values=f.provider.values))
        value = bounded.ProcessReadProvider('fixture/project', 51, 3, token=CANARY,
                    redirect_hosts=(HOST,), timeout=3, total_timeout=30, _spawn=spawn)
        result = transport.collect(f.root, f.context, f.planner, value, max_groups=2)
        self.assertTrue(result['audit']['complete'])
        self.assertEqual(result['plan'], f.plan)
        self.assertEqual(len(spawn.children), 6)
        self.assertTrue(all(p.returncode == 0 for p in spawn.children))
    def test_digest_mismatch_still_fails_after_valid_process_frames(self):
        f = self.fixture
        values = dict(f.provider.values)
        # Valid current listing but altered bytes for its exact selected ZIP.
        values[ZIP] = values[ZIP] + b'benign trailing fixture'
        spawn = Spawn(worker_source(values=values))
        value = bounded.ProcessReadProvider('fixture/project',51,3,
                    redirect_hosts=(HOST,),timeout=3,total_timeout=30,_spawn=spawn)
        with self.assertRaisesRegex(ValueError,'bounded collection failed'):
            transport.collect(f.root,f.context,f.planner,value,max_groups=2)
        self.assertTrue(spawn.children)
        self.assertTrue(all(p.returncode == 0 for p in spawn.children))



if __name__ == '__main__':
    unittest.main()
