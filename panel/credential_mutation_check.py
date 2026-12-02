"""Opt-in systemd credential guard mutations on a disposable Linux test host.

Run as root, with systemd available and MIMAS_TEST_SYSTEMD_CREDENTIALS=1.
MIMAS_TEST_SYSTEMD_USER must name an existing ordinary test user for its ACL.
Each case uses the ordinary runner's disposable source copy. No database or
production service is touched; the integration test creates transient units.
These cases are separate from CI: an unprivileged/skipped test is not evidence.
"""

import os
import shutil

import mutation_check as runner


def main():
    if not hasattr(os, "geteuid") or os.geteuid() != 0 or os.environ.get("MIMAS_TEST_SYSTEMD_CREDENTIALS") != "1":
        raise SystemExit("requires root on a disposable systemd host and MIMAS_TEST_SYSTEMD_CREDENTIALS=1")
    if not os.environ.get("MIMAS_TEST_SYSTEMD_USER") or os.environ["MIMAS_TEST_SYSTEMD_USER"] == "root":
        raise SystemExit("set MIMAS_TEST_SYSTEMD_USER to an existing ordinary test user")
    filename = "credentials_linux.go"
    negative = "TestSystemdCredentialLookalikesAreRefused"
    guards = [
        ("systemd credential accepted", "\treturn true\n}", "\treturn false\n}", "TestRealSystemdLoadCredential"),
        ("credential must be under /run/credentials", 'if !strings.HasPrefix(directory, "/run/credentials/") {', 'if !strings.HasPrefix(directory, "/run/credentials/") && false {', negative),
        ("credential symlink rejected", "!link.Mode().IsRegular()", "(!link.Mode().IsRegular() && false)", negative),
        ("credential mode is exactly 0440", "current.Mode().Perm() != 0440", "(current.Mode().Perm() != 0440 && false)", negative),
        ("credential directory excludes other users", "dir.Mode().Perm()&0227 != 0", "(dir.Mode().Perm()&0227 != 0 && false)", negative),
        ("credential owner is root", "fileStat.Uid != 0", "(fileStat.Uid != 0 && false)", negative),
        ("credential group is root", "fileStat.Gid != 0", "(fileStat.Gid != 0 && false)", negative),
        ("credential directory owner is root", "dirStat.Uid != 0", "(dirStat.Uid != 0 && false)", negative),
        ("credential directory group is root", "dirStat.Gid != 0", "(dirStat.Gid != 0 && false)", negative),
        ("credential mount is read-only", "fs.Flags&syscall.MS_RDONLY == 0", "(fs.Flags&syscall.MS_RDONLY == 0 && false)", negative),
    ]
    runner.CASES = [(name, runner.CRYPTO, filename, original, replacement, pattern)
                    for name, original, replacement, pattern in guards]
    runner.NEEDS_DATABASE = set()
    runner.main()


if __name__ == "__main__":
    try:
        main()
    finally:
        shutil.rmtree(runner.CACHE, ignore_errors=True)
