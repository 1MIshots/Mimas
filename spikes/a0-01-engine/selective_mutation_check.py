"""Exercise fixture socket-selection guards only in disposable source copies."""

from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parent
CASES = [
    ("unknown or zero mark refused", "type(mark) is not int or mark not in MARKS.values() or port != ORIGIN_PORT",
     "port != ORIGIN_PORT", "test_zero_unknown_mark_or_other_destination_is_refused"),
    ("destination port cannot become SSH or HTTPS", "port != ORIGIN_PORT", "False",
     "test_zero_unknown_mark_or_other_destination_is_refused"),
    ("selected sockets belong to exact Xray PID", 'set(re.findall(r"pid=(\\d+)", line)) == {str(pid)}',
     "True", "test_every_selected_socket_must_belong_to_exact_xray_pid"),
    ("empty socket selection is not ownership proof", "bool(lines) and all", "all",
     "test_every_selected_socket_must_belong_to_exact_xray_pid"),
    ("UDP ownership is checked before destroy", "len(lines) != 1 or not owned_sockets(output, pid)",
     "len(lines) != 1", "test_udp_selector_binds_owned_unconnected_loopback_socket"),
    ("UDP mark is present on selected socket", '"fwmark:" + hex(mark) not in columns', "False",
     "test_udp_selector_binds_owned_unconnected_loopback_socket"),
    ("transport attribution keeps exact process owner", "not owned_sockets(line, pid)", "False",
     "test_transport_attribution_ignores_other_process_and_destination"),
    ("readiness transports cannot mask download transport", "local and int(local[1]) not in previous", "local",
     "test_transport_attribution_ignores_other_process_and_destination"),
]


def check(directory, method):
    return subprocess.run([sys.executable, "-m", "unittest", "test_selective_probe.SocketSelectionTests." + method],
                          cwd=directory, capture_output=True, text=True, timeout=15)


def main():
    original = (ROOT / "selective_probe.py").read_text()
    for name, anchor, _, _ in CASES:
        if original.count(anchor) != 1:
            raise SystemExit("nonunique anchor: " + name)
    for name, anchor, replacement, method in CASES:
        with tempfile.TemporaryDirectory(prefix="mimas-selective-mutation-") as directory:
            target = Path(directory)
            for filename in ("selective_probe.py", "session_tools.py", "test_selective_probe.py"):
                shutil.copyfile(ROOT / filename, target / filename)
            baseline = check(target, method)
            if baseline.returncode:
                raise SystemExit("baseline failed: " + name + "\n" + baseline.stdout + baseline.stderr)
            # Remove bytecode: same-length edits within a timestamp tick must not
            # reuse the pristine module in the disposable directory.
            bytecode = (target / "__pycache__").resolve()
            if bytecode.parent != target.resolve():
                raise SystemExit("bytecode cleanup escaped its disposable directory")
            shutil.rmtree(bytecode, ignore_errors=True)
            (target / "selective_probe.py").write_text(original.replace(anchor, replacement))
            mutated = check(target, method)
            if mutated.returncode == 0 or "FAIL:" not in mutated.stderr or "ERROR:" in mutated.stderr:
                raise SystemExit("SURVIVED or invalid: " + name + "\n" + mutated.stdout + mutated.stderr)
            print("CAUGHT " + name, flush=True)


if __name__ == "__main__":
    main()
