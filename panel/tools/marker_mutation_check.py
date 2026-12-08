"""Weaken the cookie marker in throwaway copies; each copy must fail its tests.

Run: python3 panel/tools/marker_mutation_check.py
"""
import shutil, subprocess, sys, tempfile
from pathlib import Path
src = Path(__file__).resolve().parent
cases = [
    ("cookie values are not logged", 'cookie = pair.split("=", 1)[0].strip()', 'cookie = pair.strip()'),
    ("the query is not logged", 'path = parts[1].split("?", 1)[0]', 'path = parts[1]'),
    ("only header names are logged", 'if name not in names:\n            names.append(name)', 'if line not in names:\n            names.append(line)'),
    ("the name asked over TLS is recorded", 'self.local.sni = server_name', 'pass'),
    ("a refused handshake is recorded", '"event": "tls_handshake_failed"', '"event": "request"'),
    ("TLS on the plain port is told apart", r'if listener == "http" and head[:1] == b"\x16":', 'if False:'),
]
caught = 0
for name, a, b in cases:
    d = Path(tempfile.mkdtemp())
    shutil.copytree(src, d / "t", ignore=shutil.ignore_patterns("__pycache__"))
    f = d / "t/cookie_marker.py"
    text = f.read_text()
    assert text.count(a) == 1, name
    f.write_text(text.replace(a, b))
    r = subprocess.run([sys.executable, "-m", "unittest", "discover", "-s", str(d / "t"), "-p", "test_*.py"], capture_output=True, text=True)
    ok = r.returncode != 0
    caught += ok
    print(("CAUGHT " if ok else "SURVIVED ") + name)
    shutil.rmtree(d)
print(f"{caught}/{len(cases)} marker mutations caught")
sys.exit(0 if caught == len(cases) else 1)
