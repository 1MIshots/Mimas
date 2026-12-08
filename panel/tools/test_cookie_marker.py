"""Tests of the cookie marker (ADR-0026, acceptance scenario 2).

Run: python3 -m unittest discover -s panel/tools -p 'test_*.py'
The TLS cases need openssl to make a throwaway certificate; without it
they are skipped, never passed.
"""

import json
import shutil
import socket
import ssl
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

import cookie_marker


def records(log: Path, count: int, timeout: float = 5.0) -> list[dict]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        lines = [line for line in log.read_text(encoding="utf-8").splitlines() if line] if log.exists() else []
        if len(lines) >= count:
            return [json.loads(line) for line in lines]
        time.sleep(0.02)
    raise AssertionError(f"expected {count} records in {log}")


class MarkerTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)
        self.log = self.dir / "marker.ndjson"

    def start(self, **kwargs) -> cookie_marker.Marker:
        marker = cookie_marker.Marker(self.log, **kwargs)
        marker.start()
        self.addCleanup(marker.stop)
        return marker

    def test_http_records_cookie_names_never_values(self):
        marker = self.start(http_port=0)
        port = marker.ports["http"]
        with socket.create_connection(("127.0.0.1", port)) as conn:
            conn.sendall(b"GET /page?token=SECRET-QUERY HTTP/1.1\r\nHost: admin.example.test:3000\r\n"
                         b"Cookie: __Host-mimas_session=SECRET-VALUE; theme=dark\r\nX-Other: SECRET-HEADER\r\n\r\n")
            reply = conn.recv(4096)
        self.assertIn(b"200", reply.split(b"\r\n", 1)[0])
        [record] = records(self.log, 1)
        self.assertEqual(record["listener"], "http")
        self.assertEqual(record["host"], "admin.example.test:3000")
        self.assertEqual(record["method"], "GET")
        self.assertEqual(record["path"], "/page")
        self.assertEqual(record["cookie_names"], ["__Host-mimas_session", "theme"])
        self.assertIn("x-other", record["header_names"])
        text = self.log.read_text(encoding="utf-8")
        for secret in ("SECRET-VALUE", "SECRET-QUERY", "SECRET-HEADER", "dark"):
            self.assertNotIn(secret, text)

    def test_a_request_without_cookies_says_so(self):
        marker = self.start(http_port=0)
        with socket.create_connection(("127.0.0.1", marker.ports["http"])) as conn:
            conn.sendall(b"GET / HTTP/1.1\r\nHost: localhost:3000\r\n\r\n")
            conn.recv(4096)
        [record] = records(self.log, 1)
        self.assertEqual(record["cookie_names"], [])

    def test_tls_bytes_on_the_http_port_are_recorded_as_tls(self):
        # A browser that upgrades http:// to https:// (HSTS) sends a TLS
        # ClientHello to the plain port: the marker says so.
        marker = self.start(http_port=0)
        with socket.create_connection(("127.0.0.1", marker.ports["http"])) as conn:
            conn.sendall(b"\x16\x03\x01\x02\x00\x01\x00\x01\xfc\x03\x03")
            conn.shutdown(socket.SHUT_WR)
            conn.recv(4096)
        [record] = records(self.log, 1)
        self.assertEqual(record["event"], "tls_on_http_port")
        self.assertNotIn("cookie_names", record)

    def make_cert(self) -> tuple[Path, Path]:
        openssl = shutil.which("openssl")
        if not openssl:
            self.skipTest("openssl is needed for a throwaway certificate")
        cert, key = self.dir / "cert.pem", self.dir / "key.pem"
        subprocess.run([openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", "/CN=localhost",
                        "-keyout", str(key), "-out", str(cert)], check=True, capture_output=True)
        return cert, key

    def test_https_records_the_name_asked_and_a_refused_handshake(self):
        cert, key = self.make_cert()
        marker = self.start(https_port=0, cert=cert, key=key)
        port = marker.ports["https"]
        # A browser checks the certificate: for another name it stops before any request.
        strict = ssl.create_default_context()
        with socket.create_connection(("127.0.0.1", port)) as raw:
            with self.assertRaises(ssl.SSLError):
                with strict.wrap_socket(raw, server_hostname="admin.example.test"):
                    pass
        # A client that accepts any certificate gets through; its request is recorded.
        lax = ssl.create_default_context()
        lax.check_hostname = False
        lax.verify_mode = ssl.CERT_NONE
        with socket.create_connection(("127.0.0.1", port)) as raw:
            with lax.wrap_socket(raw, server_hostname="admin.example.test") as conn:
                conn.sendall(b"GET / HTTP/1.1\r\nHost: admin.example.test:3443\r\nCookie: a=SECRET\r\n\r\n")
                conn.recv(4096)
        first, second = records(self.log, 2)
        self.assertEqual(first["event"], "tls_handshake_failed")
        self.assertEqual(first["sni"], "admin.example.test")
        self.assertEqual(second["listener"], "https")
        self.assertEqual(second["sni"], "admin.example.test")
        self.assertEqual(second["cookie_names"], ["a"])
        self.assertNotIn("SECRET", self.log.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
