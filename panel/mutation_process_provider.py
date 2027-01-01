"""Opt-in Linux process deadline for the read-only provider, not a workflow.

The parent bounds pipe I/O and waits independently of worker DNS, TLS/header,
redirect, body and context-manager cleanup. No response is evidence until the
worker exits successfully with one exact bounded frame. This is not a sandbox:
trusted code must not escape its process group, and OS scheduling, blocked
process creation or an uninterruptible kernel task are not real-time bounded.
"""

from contextlib import contextmanager
import io
import json
import math
import os
from pathlib import Path
import selectors
import signal
import struct
import subprocess
import sys
import time

import mutation_provider as provider

MAGIC = b"MIMASREAD1"
MAX_CONFIG_BYTES = 16_384
MAX_FRAME_BYTES = len(MAGIC) + 4 + provider.MAX_RESPONSE_BYTES
DEFAULT_TOTAL_TIMEOUT = 120
MAX_TOTAL_TIMEOUT = 300
CLEANUP_TIMEOUT = 0.25
ERROR = "bounded read-only provider request failed"


def _duration(value, maximum):
    if type(value) not in (int, float) or not math.isfinite(value) or not 0 < value <= maximum:
        raise ValueError("invalid process deadline")
    return value


def _exited(child):
    """Peek at the owned direct child without freeing its PID/PGID.

    WNOWAIT keeps the leader waitable until the group is killed. No other
    caller may reap this private child. If ownership was lost, waitid fails
    before killpg rather than risking a signal to a reused process-group ID.
    """
    return os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)


def _worker_main():
    """Fixed subprocess entry point; no credentials on command line or in env."""
    try:
        raw = sys.stdin.buffer.read(MAX_CONFIG_BYTES + 1)
        if len(raw) > MAX_CONFIG_BYTES:
            raise ValueError("configuration limit")
        config = json.loads(raw)
        if type(config) is not dict or set(config) != {"repository", "run_id", "run_attempt", "token", "redirect_hosts", "timeout", "path"}:
            raise ValueError("invalid configuration")
        path = config.pop("path")
        client = provider.GitHubReadProvider(**config)
        with client.open_read(path) as stream:
            body = stream.read(provider.MAX_RESPONSE_BYTES + 1)
            if type(body) is not bytes or len(body) > provider.MAX_RESPONSE_BYTES or stream.read(1):
                raise ValueError("response limit")
        # Context-manager exits are part of the child operation, before success.
        sys.stdout.buffer.write(MAGIC + struct.pack(">I", len(body)) + body)
        sys.stdout.buffer.flush()
    except BaseException:
        # Neither raw exceptions, sender stderr nor response bytes are errors.
        raise SystemExit(1) from None


class ProcessReadProvider:
    """Serial opt-in adapter with per-read and whole-instance elapsed budgets.

    All responses still pass through GitHubReadProvider and the existing
    transport/collector validates digest, plan, identity and cumulative bytes.
    No live collector or workflow enables this class. total_timeout begins at
    construction (not each request), including time spent by the caller.
    _spawn is a trusted test-only Popen-compatible capability, never artifact
    input; it must honor start_new_session/pipe/close_fds semantics and return
    promptly. The direct child is private to this operation; no outside SIGCHLD
    handler/reaper may reap it. Arbitrary callbacks, process creation and host scheduling cannot
    be forcibly bounded by Python. The process-group kill covers cooperative
    descendants that remain in that group, not intentional setsid escape.
    On ordinary Linux operation the parent waits at most the elapsed deadline
    plus CLEANUP_TIMEOUT for direct-child reaping; a failed reap fails closed.
    """
    def __init__(self, repository, run_id, run_attempt, *, token=None,
                 redirect_hosts=(), timeout=provider.DEFAULT_TIMEOUT,
                 total_timeout=DEFAULT_TOTAL_TIMEOUT, _spawn=None):
        if (sys.platform != "linux" or not all(hasattr(os, name) for name in
                ("waitid", "P_PID", "WEXITED", "WNOHANG", "WNOWAIT", "CLD_EXITED"))):
            raise ValueError("process provider requires Linux waitid")
        if signal.getsignal(signal.SIGCHLD) != signal.SIG_DFL:
            raise ValueError("process provider requires default SIGCHLD")
        _duration(total_timeout, MAX_TOTAL_TIMEOUT)
        # Existing constructor checks the entire origin/path/token policy.
        self._policy = provider.GitHubReadProvider(repository, run_id, run_attempt,
                         token=token, redirect_hosts=redirect_hosts, timeout=timeout)
        self._config = {"repository": repository, "run_id": run_id,
                        "run_attempt": run_attempt, "token": token,
                        "redirect_hosts": sorted(self._policy.hosts), "timeout": timeout}
        self._timeout = timeout
        self._expires = time.monotonic() + total_timeout
        self._spawn = subprocess.Popen if _spawn is None else _spawn
        self._busy = False

    def _exchange(self, path):
        self._policy._kind(path)  # Reject unscoped paths before launching child.
        if signal.getsignal(signal.SIGCHLD) != signal.SIG_DFL:
            raise ValueError("process provider requires default SIGCHLD")
        deadline = min(self._expires, time.monotonic() + self._timeout)
        config = dict(self._config, path=path)
        raw = json.dumps(config, separators=(",", ":")).encode("utf-8")
        if len(raw) > MAX_CONFIG_BYTES or time.monotonic() >= deadline:
            raise ValueError("process budget exceeded")
        bootstrap = ("import sys;sys.path.insert(0," + repr(str(Path(__file__).resolve().parent))
                     + ");from mutation_process_provider import _worker_main;_worker_main()")
        child = None
        output, sent, eof = bytearray(), 0, False
        try:
            child = self._spawn([sys.executable, "-I", "-c", bootstrap],
                        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                        stderr=subprocess.DEVNULL, bufsize=0, close_fds=True,
                        start_new_session=True, env={"LC_ALL": "C.UTF-8"}, cwd="/")
            with selectors.DefaultSelector() as selector:
                for stream, event in ((child.stdin, selectors.EVENT_WRITE),
                                      (child.stdout, selectors.EVENT_READ)):
                    os.set_blocking(stream.fileno(), False)
                    selector.register(stream, event)
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise ValueError("process deadline exceeded")
                    # Wait for EOF AND process exit. Do not accept a frame from
                    # a nonzero, still-running or trailing-output child.
                    if eof:
                        status = _exited(child)
                        if status is not None:
                            break
                    for key, _ in selector.select(min(remaining, 0.02)):
                        if key.fileobj is child.stdin:
                            try:
                                sent += os.write(child.stdin.fileno(), raw[sent:])
                            except BlockingIOError:
                                continue
                            if sent == len(raw):
                                selector.unregister(child.stdin)
                                child.stdin.close()
                        else:
                            try:
                                data = os.read(child.stdout.fileno(), min(65_536, MAX_FRAME_BYTES - len(output) + 1))
                            except BlockingIOError:
                                continue
                            if not data:
                                selector.unregister(child.stdout)
                                eof = True
                                continue
                            output.extend(data)
                            if len(output) > MAX_FRAME_BYTES:
                                raise ValueError("process output exceeds bound")
                if (status.si_code != os.CLD_EXITED or status.si_status != 0
                        or time.monotonic() >= deadline):
                    raise ValueError("unsuccessful process")
            header = len(MAGIC) + 4
            if len(output) < header or output[:len(MAGIC)] != MAGIC:
                raise ValueError("invalid process frame")
            length, = struct.unpack(">I", output[len(MAGIC):header])
            if length > provider.MAX_RESPONSE_BYTES or len(output) != header + length:
                raise ValueError("incomplete process frame")
            return bytes(output[header:])
        finally:
            if child is not None:
                # Signal before reaping the leader, even on success. A
                # descendant may have closed stdout but still be running. The
                # still-waitable leader reserves the PID and prevents PGID
                # reuse until we have completed the signal attempt.
                try:
                    _exited(child)  # Lost ownership: fail without signaling.
                    try:
                        os.killpg(child.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                finally:
                    for stream in (child.stdin, child.stdout):
                        if stream is not None:
                            stream.close()
                    child.wait(timeout=CLEANUP_TIMEOUT)

    @contextmanager
    def open_read(self, path):
        try:
            if self._busy:
                raise ValueError("serial process capability already in use")
            self._busy = True
            try:
                body = self._exchange(path)
            finally:
                self._busy = False
        except Exception:
            raise provider.ProviderError(ERROR) from None
        # All process cleanup completed; caller-context exceptions stay intact.
        with io.BytesIO(body) as stream:
            yield stream
