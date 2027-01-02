"""Harmless real subprocess fixtures; no socket, API or actual case execution."""

import os
from pathlib import Path
import signal
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

import mutation_process_provider as bounded
import mutation_provider as provider

RUN = "/repos/example/project/actions/runs/7"
ZIP = "/repos/example/project/actions/artifacts/3/zip"
PANEL = str(Path(__file__).resolve().parent)
IMPORT = "import sys,time,os;sys.path.insert(0," + repr(PANEL) + ");import mutation_process_provider as m;"
FRAME = bounded.MAGIC + (2).to_bytes(4, "big") + b"{}"


def spawn_script(script, capture=None):
    def spawn(args, **kwargs):
        if capture is not None:
            capture.append((args, kwargs.copy()))
        return subprocess.Popen([sys.executable, "-I", "-c", IMPORT + script], **kwargs)
    return spawn


def make(**kwargs):
    return bounded.ProcessReadProvider("example/project", 7, 2, **kwargs)


def read(client, path=RUN):
    with client.open_read(path) as stream:
        return stream.read()


def frame_script(data=FRAME, code=0):
    return "sys.stdin.buffer.read();sys.stdout.buffer.write(" + repr(data) + ");sys.stdout.buffer.flush();sys.exit(" + repr(code) + ")"


# Execute the actual worker and provider, replacing only the HTTPS sender.
FAKE = '''
from contextlib import contextmanager
class Reply:
    def __init__(self,status,headers,data):
        self.status,self.headers,self.data=status,headers,data
    def read(self,size,timeout):
        result,self.data=self.data[:size],self.data[size:]
        return result
class Sender:
    @contextmanager
    def request(self,host,path,headers,timeout):
        if host=='api.github.com' and path.endswith('/zip'):
            assert headers.get('Authorization')=='Bearer synthetic_token'
            yield Reply(302,[('Location','https://artifacts.example.com/receipt?sig=SYNTHETIC')],b'')
        elif host=='artifacts.example.com':
            assert 'Authorization' not in headers and 'Cookie' not in headers
            yield Reply(200,[('Content-Type','application/zip')],b'fixture')
        else:
            yield Reply(200,[('Content-Type','application/json')],b'{}')
m.provider._HTTPSSender=Sender
m._worker_main()
'''


@unittest.skipUnless(sys.platform == "linux", "process-group backend requires Linux")
class ProcessProviderTests(unittest.TestCase):
    def test_actual_worker_json_no_network(self):
        self.assertEqual(read(make(_spawn=spawn_script(FAKE))), b"{}")

    def test_actual_worker_redirect_drops_api_credential(self):
        c = make(token="synthetic_token", redirect_hosts=("artifacts.example.com",), _spawn=spawn_script(FAKE))
        self.assertEqual(read(c, ZIP), b"fixture")

    def test_default_worker_is_fixed_not_live_executed(self):
        seen = []
        self.assertEqual(read(make(token="synthetic_token", _spawn=spawn_script(frame_script(), seen))), b"{}")
        args, kwargs = seen[0]
        self.assertEqual(args[:2], [sys.executable, "-I"])
        self.assertNotIn("synthetic_token", repr(args))
        self.assertNotIn("synthetic_token", repr(kwargs))
        self.assertEqual(kwargs["env"], {"LC_ALL": "C.UTF-8"})
        self.assertIs(kwargs["stderr"], subprocess.DEVNULL)
        self.assertTrue(kwargs["close_fds"])
        self.assertTrue(kwargs["start_new_session"])

    def test_invalid_paths_are_refused_before_spawn(self):
        calls = []
        for path in (RUN + "/", "https://api.github.com" + RUN, RUN.replace("/7", "/8"), None):
            with self.subTest(path=path), self.assertRaises(provider.ProviderError):
                read(make(_spawn=spawn_script(frame_script(), calls)), path)
        self.assertEqual(calls, [])

    def test_invalid_configuration(self):
        for options in ({"timeout": True}, {"total_timeout": True}, {"total_timeout": 0},
                        {"total_timeout": float("inf")}, {"total_timeout": 301},
                        {"token": "bad token"}, {"redirect_hosts": ("api.github.com",)}):
            with self.subTest(options=options), self.assertRaises(ValueError):
                make(**options)

    def test_unsupported_platform_fails_before_spawn(self):
        with patch.object(bounded.sys, "platform", "win32"), self.assertRaises(ValueError):
            make()

    def test_raw_frame_requires_exact_bytes_eof_and_success(self):
        for raw, code in ((b"", 0), (b"wrong", 0), (FRAME[:-1], 0),
                          (FRAME + b"extra", 0), (FRAME + FRAME, 0), (FRAME, 1),
                          (bounded.MAGIC + (provider.MAX_RESPONSE_BYTES + 1).to_bytes(4,"big"), 0)):
            with self.subTest(raw=raw,code=code), self.assertRaises(provider.ProviderError):
                read(make(_spawn=spawn_script(frame_script(raw,code))))

    def test_exact_response_bound(self):
        # Avoid oversized argv; generate harmless bytes inside child instead.
        script = "sys.stdin.buffer.read();sys.stdout.buffer.write(m.MAGIC+(1048576).to_bytes(4,'big')+b'x'*1048576)"
        self.assertEqual(len(read(make(_spawn=spawn_script(script)))), provider.MAX_RESPONSE_BYTES)

    def test_excess_output_fails_closed(self):
        script = "sys.stdin.buffer.read();sys.stdout.buffer.write(b'x'*(m.MAX_FRAME_BYTES+1));sys.stdout.buffer.flush()"
        with self.assertRaises(provider.ProviderError):
            read(make(_spawn=spawn_script(script)))

    def test_timeout_before_partial_frame_and_after_complete_frame(self):
        for output in (b"", FRAME[:5], FRAME):
            script = "sys.stdin.buffer.read();sys.stdout.buffer.write(" + repr(output) + ");sys.stdout.buffer.flush();time.sleep(30)"
            start = time.monotonic()
            with self.subTest(output=output), self.assertRaises(provider.ProviderError):
                read(make(timeout=0.3, _spawn=spawn_script(script)))
            self.assertLess(time.monotonic() - start, 1.5)

    def test_actual_worker_request_and_body_and_cleanup_hangs(self):
        for phase in ("enter", "body", "exit"):
            script = '''
from contextlib import contextmanager
class Reply:
    status=200
    headers=[('Content-Type','application/json')]
    def read(self,size,timeout):
        if PHASE=='body': time.sleep(30)
        return b''
class Sender:
    @contextmanager
    def request(self,*args):
        if PHASE=='enter': time.sleep(30)
        try: yield Reply()
        finally:
            if PHASE=='exit': time.sleep(30)
m.provider._HTTPSSender=Sender
m._worker_main()
'''.replace("PHASE", repr(phase))
            with self.subTest(phase=phase), self.assertRaises(provider.ProviderError):
                read(make(timeout=0.3, _spawn=spawn_script(script)))

    def test_collection_deadline_never_resets(self):
        c = make(timeout=1, total_timeout=0.3, _spawn=spawn_script(frame_script()))
        self.assertEqual(read(c), b"{}")
        time.sleep(0.35)
        with self.assertRaises(provider.ProviderError):
            read(c)

    def test_errors_are_sanitized_even_stderr(self):
        script = "sys.stdin.buffer.read();sys.stderr.write('SYNTHETIC_TOKEN https://artifacts.example.com/?sig=PRIVATE');sys.exit(1)"
        with self.assertRaisesRegex(provider.ProviderError, "^" + bounded.ERROR + "$") as error:
            read(make(_spawn=spawn_script(script)))
        self.assertNotIn("SYNTHETIC", str(error.exception))
        self.assertIsNone(error.exception.__cause__)

    def test_caller_context_exception_and_stream_close(self):
        with self.assertRaisesRegex(RuntimeError, "caller-owned"):
            with make(_spawn=spawn_script(frame_script())).open_read(RUN) as stream:
                self.assertEqual(stream.read(), b"{}")
                raise RuntimeError("caller-owned")
        self.assertTrue(stream.closed)

    def test_failed_spawn_exception_is_sanitized(self):
        def fail(*args, **kwargs):
            raise RuntimeError("SYNTHETIC_TOKEN")
        with self.assertRaisesRegex(provider.ProviderError, "^" + bounded.ERROR + "$"):
            read(make(_spawn=fail))

    def test_child_pid_remains_owned_until_group_signal(self):
        children, observed = [], []
        original = os.killpg

        def spawn(*args, **kwargs):
            child = spawn_script(frame_script())(*args, **kwargs)
            children.append(child)
            # Never reap with poll before killing the reserved group ID.
            child.poll = lambda: self.fail("poll before group cleanup")
            return child

        def kill_group(pid, sig):
            self.assertEqual(pid, children[-1].pid)
            self.assertEqual(sig, signal.SIGKILL)
            status = os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
            self.assertIsNotNone(status)
            self.assertEqual((status.si_code, status.si_status), (os.CLD_EXITED, 0))
            self.assertIsNone(children[-1].returncode)
            observed.append(pid)
            return original(pid, sig)

        with patch.object(bounded.os, "killpg", side_effect=kill_group):
            self.assertEqual(read(make(_spawn=spawn)), b"{}")
        self.assertEqual(observed, [children[0].pid])
        self.assertEqual(children[0].returncode, 0)
        with self.assertRaises(ChildProcessError):
            os.waitid(os.P_PID, children[0].pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)

    def test_no_group_signal_when_child_ownership_lost(self):
        # Trusted injection simulates an externally reaped child. The adapter
        # must fail closed instead of signaling a potentially reused PGID.
        def spawn(*args, **kwargs):
            child = spawn_script("sys.exit(1)")(*args, **kwargs)
            child.wait(timeout=1)
            return child

        with patch.object(bounded.os, "killpg") as kill:
            with self.assertRaises(provider.ProviderError):
                read(make(_spawn=spawn))
            kill.assert_not_called()

    def test_nondefault_sigchld_denied_at_create_and_before_spawn(self):
        calls = []
        c = make(_spawn=spawn_script(frame_script(), calls))
        with patch.object(bounded.signal, "getsignal", return_value=signal.SIG_IGN):
            with self.assertRaises(ValueError):
                make(_spawn=spawn_script(frame_script(), calls))
            with self.assertRaises(provider.ProviderError):
                read(c)
        self.assertEqual(calls, [])
