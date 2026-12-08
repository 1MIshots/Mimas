#!/usr/bin/env python3
"""Replay Linux dm-log-writes prefixes on disposable ext4 loop images (R12)."""

import argparse
from contextlib import contextmanager, ExitStack
from dataclasses import dataclass
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import struct
import subprocess
import tempfile


DISK_SIZE = 24 * 1024**2
LOG_SIZE = 48 * 1024**2
KINDS = ("journal", "accounting", "lease")
TOOLS = "/usr/sbin:/usr/bin:/sbin:/bin"
FLUSH, FUA, DISCARD, MARK, METADATA = (1 << bit for bit in range(5))
MAGIC = 0x6A736677736872
END = "dm-log-writes-end"


@dataclass(frozen=True)
class Entry:
    offset: int = 0
    data: bytes = b""
    flags: int = 0
    mark: str = ""


class StateMismatch(RuntimeError):
    def __init__(self, point, allowed, actual, acknowledged):
        super().__init__(f"{point}: observed {actual}, expected {' or '.join(allowed)}")
        self.acknowledged = acknowledged


def read_trace(source, disk_bytes):
    """Parse log-writes v1, rejecting incomplete, unknown or out-of-image I/O."""
    header = source.read(512)
    if len(header) != 512:
        raise ValueError("short log-writes superblock")
    magic, version, count, sector = struct.unpack_from("<QQQI", header)
    if (magic, version, sector) != (MAGIC, 1, 512) or not 1 <= count <= LOG_SIZE // 512:
        raise ValueError("unsupported log-writes header")
    entries = []
    position = sector
    for _ in range(count):
        if position + sector > LOG_SIZE:
            raise ValueError("log-writes entry exceeds the log image")
        raw = source.read(sector)
        if len(raw) != sector:
            raise ValueError("short log-writes entry")
        offset, sectors, flags, name_length = struct.unpack_from("<4Q", raw)
        position += sector
        if flags & ~(FLUSH | FUA | DISCARD | MARK | METADATA):
            raise ValueError("unknown log-writes flags")
        if flags & MARK:
            if flags != MARK or offset or sectors or not 1 <= name_length <= sector - 32:
                raise ValueError("malformed log-writes mark")
            name = raw[32:32 + name_length].removesuffix(b"\x00").decode("ascii")
            entries.append(Entry(mark=name))
            continue
        length = sectors * sector
        offset *= sector
        if name_length or offset + length > disk_bytes:
            raise ValueError("log-writes entry exceeds the image")
        if flags & DISCARD:
            raise ValueError("unexpected discard; the fixture mounts with nodiscard")
        if position + length > LOG_SIZE:
            raise ValueError("log-writes payload exceeds the log image")
        data = source.read(length)
        if len(data) != length:
            raise ValueError("short log-writes payload")
        entries.append(Entry(offset=offset, data=data, flags=flags))
        position += length
    if entries[-1].mark != END:
        raise ValueError("log-writes did not record its end marker")
    return entries


def run(*args, env=None):
    cmd = subprocess.run(args, check=False, text=True, stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT, timeout=30, env=env)
    if cmd.returncode:
        raise RuntimeError(f"{args[0]} returned {cmd.returncode}: {cmd.stdout.strip()}")
    return cmd.stdout


def image(path, length):
    with path.open("xb") as file:
        file.truncate(length)


def clone(source, target):
    # A new regular file in the owned scratch directory. Keep sparse ext4
    # images small even when the host filesystem does not support reflinks.
    run("cp", "--reflink=auto", "--sparse=always", "--", str(source), str(target))


@contextmanager
def loop(path):
    if not stat.S_ISREG(path.lstat().st_mode):
        raise RuntimeError("only a regular scratch image may back a loop device")
    dev = run("losetup", "--find", "--show", "--", str(path)).strip()
    if not re.fullmatch(r"/dev/loop[0-9]+", dev):
        raise RuntimeError("losetup did not return a loop device")
    try:
        # Bind every privileged operation to the loop allocated by this run.
        found = run("losetup", "--noheadings", "--output", "BACK-FILE", dev).strip()
        if Path(found).resolve() != path.resolve():
            raise RuntimeError("loop backing path does not match the scratch image")
        yield dev
    finally:
        run("losetup", "--detach", dev)


@contextmanager
def mount(dev, path):
    run("mount", "-t", "ext4", "-o", "nodev,nosuid,noexec,nodiscard", dev, str(path))
    try:
        yield
    finally:
        run("umount", str(path))


@contextmanager
def mapped(name, table):
    run("dmsetup", "create", name, "--table", table)
    try:
        yield "/dev/mapper/" + name
    finally:
        run("dmsetup", "remove", "--retry", name)


def replace_table(name, table):
    run("dmsetup", "suspend", "--nolockfs", "--noflush", name)
    try:
        run("dmsetup", "reload", name, "--table", table)
    finally:
        run("dmsetup", "resume", name)


def fixture_env(mode, mountpoint, kind):
    return {"PATH": TOOLS, "LC_ALL": "C", "MIMAS_POWER_FIXTURE": mode,
            "MIMAS_POWER_DIR": str(mountpoint), "MIMAS_POWER_KIND": kind}


def fixture_args(binary):
    return str(binary), "-test.run=^TestPowerLossFixture$", "-test.timeout=20s"


def one_line(text, pattern):
    matches = re.findall(pattern, text, re.MULTILINE)
    if len(matches) != 1:
        raise RuntimeError(f"unexpected fixture output: {text.strip()}")
    return matches[0]


def verify_mount(binary, mountpoint, kind):
    out = run(*fixture_args(binary), env=fixture_env("verify", mountpoint, kind))
    return one_line(out, r"^state ([0-9a-f]{64})$")


def checkpoint_child(binary, mountpoint, kind, mark, fault=None):
    mode = "fault" if fault else "write"
    proc = subprocess.Popen(fixture_args(binary), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True, bufsize=1,
                            env=fixture_env(mode, mountpoint, kind))
    expected = {}
    try:
        for line in proc.stdout:
            m = re.fullmatch(r"mark ([a-z-]+) ([0-9a-f]{64})\n", line)
            if m:
                name, digest = m.groups()
                if name in expected:
                    raise RuntimeError(f"repeated fixture mark {name}")
                expected[name] = digest
                mark(name)
            elif fault and re.fullmatch(r"fault [a-z-]+\n", line):
                fault()
            elif line == "cut\n" and not fault:
                # The last mark passed, but the live SQLite handle must
                # never make a graceful checkpoint before the simulated cut.
                proc.kill()
                if proc.wait(timeout=10) != -signal.SIGKILL:
                    raise RuntimeError("writer did not die from SIGKILL")
                return expected
            elif line == "PASS\n" and fault:
                if proc.wait(timeout=10):
                    raise RuntimeError("flakey fixture did not finish")
                return expected
            else:
                raise RuntimeError(f"fixture failed: {line}{proc.stdout.read()}")
            proc.stdin.write("continue\n")
            proc.stdin.flush()
        raise RuntimeError("fixture exited without reporting a cut or write fault")
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=10)
        proc.stdin.close()
        proc.stdout.close()


def validate_marks(entries, expected):
    logged = [entry.mark for entry in entries if entry.mark and entry.mark != END]
    if not expected or next(iter(expected)) != "before" or logged != list(expected):
        raise RuntimeError(f"log marks {logged} do not match test steps {list(expected)}")
    before = None
    for name, state in expected.items():
        if name == "checkpoint":
            if state != before:
                raise RuntimeError("WAL checkpoint changed logical state")
        elif state == before:
            raise RuntimeError("a fixture step did not change the durable state")
        before = state


def check_image(binary, check, mountpoint, kind):
    with loop(check) as dev:
        with mount(dev, mountpoint):
            digest = verify_mount(binary, mountpoint, kind)
        run("e2fsck", "-fn", dev)
    return digest


def replay(binary, prefix, check, mountpoint, kind, entries, expected):
    validate_marks(entries, expected)
    marks = list(expected)
    index = -1
    points = 0
    barriers = 0
    with prefix.open("r+b", buffering=0) as data:
        for number, entry in enumerate(entries, 1):
            if entry.data:
                data.seek(entry.offset)
                if data.write(entry.data) != len(entry.data):
                    raise RuntimeError("short write to the replay image")
            if entry.mark:
                index += 1
            if index < 0:
                continue  # ext4 baseline mount, before the workload
            if entry.flags & (FLUSH | FUA):
                barriers += 1
            # At a mark the operation has returned success. Between two
            # marks only the immediately following transaction may appear.
            phase = marks[index]
            allowed = [expected[phase]]
            if not entry.mark:
                allowed.append(expected[marks[index + 1]])
            clone(prefix, check)
            try:
                actual = check_image(binary, check, mountpoint, kind)
            finally:
                check.unlink()
            if actual not in allowed:
                point = f"{kind} entry {number} ({entry.mark or 'after ' + phase})"
                raise StateMismatch(point, allowed, actual, bool(entry.mark))
            points += 1
            if index == len(marks) - 1:
                break  # discard teardown I/O, including unmount/checkpoints
    if not barriers:
        raise RuntimeError("no device flush or FUA during the workload")
    return points, barriers


def trace_case(work, base, name, kind, binary):
    active, log = work / "active.img", work / "writes.img"
    prefix, check = work / "prefix.img", work / "check.img"
    mountpoint = work / "mnt"
    try:
        clone(base, active)
        image(log, LOG_SIZE)
        with ExitStack() as stack:
            dev = stack.enter_context(loop(active))
            logdev = stack.enter_context(loop(log))
            target = stack.enter_context(mapped(name, f"0 {DISK_SIZE // 512} log-writes {dev} {logdev}"))
            stack.enter_context(mount(target, mountpoint))
            expected = checkpoint_child(binary, mountpoint, kind,
                                        lambda phase: run("dmsetup", "message", name, "0", "mark", phase))
            if "logging_disabled" in run("dmsetup", "status", name):
                raise RuntimeError("device stopped recording")
        with log.open("rb") as source:
            entries = read_trace(source, DISK_SIZE)
        clone(base, prefix)
        points, barriers = replay(binary, prefix, check, mountpoint, kind, entries, expected)
        print(f"PASS replay {kind}: {points} images, {len(expected)} marks, {barriers} FLUSH/FUA", flush=True)
        return points
    finally:
        for file in (active, log, prefix, check):
            file.unlink(missing_ok=True)


def fault_case(work, base, name, kind, binary):
    active, mountpoint = work / "fault.img", work / "mnt"
    try:
        clone(base, active)
        with loop(active) as dev:
            length = DISK_SIZE // 512
            linear = f"0 {length} linear {dev} 0"
            flakey = f"0 {length} flakey {dev} 0 0 3600 1 error_writes"
            with mapped(name, linear) as target, mount(target, mountpoint):
                try:
                    expected = checkpoint_child(binary, mountpoint, kind,
                                                lambda _: replace_table(name, flakey),
                                                lambda: replace_table(name, linear))
                finally:
                    replace_table(name, linear)
                if verify_mount(binary, mountpoint, kind) != expected["before"]:
                    raise RuntimeError(f"failed write changed {kind}")
            run("e2fsck", "-fn", dev)
        print(f"PASS flakey {kind}: SQLite IOERR, original state preserved", flush=True)
    finally:
        active.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binaries", type=Path, help="directory produced by build.py")
    args = parser.parse_args()
    binaries = args.binaries.resolve()
    os.environ["PATH"] = TOOLS
    os.environ["LC_ALL"] = "C"
    if os.geteuid() != 0 or os.readlink("/proc/self/ns/mnt") == os.readlink("/proc/1/ns/mnt"):
        parser.error("invoke inside a private mount namespace, see the R12 report")
    if shutil.disk_usage("/tmp").free < 192 * 1024**2:
        parser.error("the bounded fixture needs at least 192 MiB free in /tmp")
    for kind in ("stock", *KINDS):
        if not (binaries / kind).is_file():
            parser.error(f"missing test binary {kind}")
    for module in ("dm-log-writes", "dm-flakey"):
        run("modprobe", module)

    # All device names and paths are owned by this invocation. The fixture
    # takes no block-device/mount arguments and does not change host filesystems.
    with tempfile.TemporaryDirectory(prefix="mimas-r12-run-", dir="/tmp") as tmp:
        work = Path(tmp)
        mountpoint = work / "mnt"
        mountpoint.mkdir()
        name = "mimas-r12-" + work.name.rsplit("-", 1)[1]
        base = work / "base.img"
        image(base, DISK_SIZE)
        run("mkfs.ext4", "-qF", "-E", "lazy_itable_init=0,lazy_journal_init=0,nodiscard", str(base))
        stock = binaries / "stock"
        with loop(base) as dev, mount(dev, mountpoint):
            run(*fixture_args(stock), env=fixture_env("seed", mountpoint, ""))
        print("ext4 kernel", os.uname().release, flush=True)
        total = 0
        for kind in KINDS:
            total += trace_case(work, base, name, kind, stock)
            fault_case(work, base, name, kind, stock)
        caught = 0
        for kind in KINDS:
            try:
                trace_case(work, base, name, kind, binaries / kind)
            except StateMismatch as err:
                if not err.acknowledged:
                    raise
                print(f"CAUGHT WAL NORMAL ({kind}): {err}", flush=True)
                caught += 1
            else:
                print(f"SURVIVED WAL NORMAL ({kind})", flush=True)
        print(f"Total: {total} simulated cuts, {len(KINDS)} flakey cases, {caught}/{len(KINDS)} mutations caught")
        return int(caught != len(KINDS))


def interrupted(signum, _frame):
    raise InterruptedError(f"interrupted by signal {signum}")


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, interrupted)
    raise SystemExit(main())
