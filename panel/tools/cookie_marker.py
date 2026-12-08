"""Cookie marker: a stranger program on localhost (ADR-0026, scenario 2).

It stands for any other program on the administrator's computer. It
listens on plain HTTP (localhost:3000) and on HTTPS with a self-signed
certificate (localhost:3443) and writes one JSON line per connection: which
name the browser asked for (Host, and SNI for HTTPS), the method and path,
the header names and the cookie names. Never a value: if the admin session
did leak, the log must not leak it again. Python standard library only.

Run on the administrator's computer, then open the addresses of the
scenario in the browser where the admin is signed in:

    python cookie_marker.py --log marker.ndjson --http 3000 \
        --https 3443 --cert cert.pem --key key.pem

A certificate for the HTTPS port: openssl req -x509 -newkey rsa:2048 -nodes
-days 1 -subj /CN=localhost -keyout key.pem -out cert.pem
"""

import argparse
import datetime
import json
import socket
import ssl
import threading
from pathlib import Path

MAX_HEAD = 64 * 1024
REPLY_BODY = b"Mimas cookie marker: this request is recorded (names only, no values).\n"


class Marker:
    def __init__(self, log: Path, http_port: int | None = None, https_port: int | None = None,
                 cert: Path | None = None, key: Path | None = None, hosts: tuple[str, ...] = ("127.0.0.1", "::1")):
        self.log = Path(log)
        self.wanted = {name: port for name, port in (("http", http_port), ("https", https_port)) if port is not None}
        self.hosts = hosts
        self.ports: dict[str, int] = {}
        self.sockets: list[socket.socket] = []
        self.lock = threading.Lock()
        self.tls = None
        self.local = threading.local()
        if "https" in self.wanted:
            if not cert or not key:
                raise ValueError("the HTTPS listener needs --cert and --key")
            self.tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            self.tls.load_cert_chain(str(cert), str(key))
            self.tls.sni_callback = self.remember_sni

    def remember_sni(self, _sslobj, server_name, _context):
        self.local.sni = server_name

    def start(self):
        for listener, wanted in self.wanted.items():
            port = wanted
            for host in self.hosts:
                family = socket.AF_INET6 if ":" in host else socket.AF_INET
                try:
                    sock = socket.socket(family, socket.SOCK_STREAM)
                    if family == socket.AF_INET6:
                        sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
                    sock.bind((host, port))
                except OSError:
                    if host == self.hosts[0]:
                        raise
                    continue  # no IPv6 loopback here: IPv4 is enough
                sock.listen(16)
                port = sock.getsockname()[1]  # port 0 picks one; the other address uses the same
                self.ports.setdefault(listener, port)
                self.sockets.append(sock)
                threading.Thread(target=self.accept, args=(sock, listener), daemon=True).start()

    def stop(self):
        for sock in self.sockets:
            try:
                sock.close()
            except OSError:
                pass

    def write(self, record: dict):
        record = {"time": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"), **record}
        with self.lock, self.log.open("a", encoding="utf-8") as out:
            out.write(json.dumps(record, ensure_ascii=False) + "\n")

    def accept(self, sock: socket.socket, listener: str):
        while True:
            try:
                conn, peer = sock.accept()
            except OSError:
                return
            threading.Thread(target=self.serve, args=(conn, peer[0], listener), daemon=True).start()

    def serve(self, conn: socket.socket, peer: str, listener: str):
        base = {"listener": listener, "peer": peer}
        conn.settimeout(10)
        try:
            if listener == "https":
                self.local.sni = None
                conn = self.tls.wrap_socket(conn, server_side=True, do_handshake_on_connect=False)
                try:
                    conn.do_handshake()
                except (ssl.SSLError, OSError) as err:
                    reason = getattr(err, "reason", None) or type(err).__name__
                    self.write({**base, "event": "tls_handshake_failed", "sni": self.local.sni, "reason": reason})
                    return
                base["sni"] = self.local.sni
            head = self.read_head(conn)
            if head is None:
                return
            if listener == "http" and head[:1] == b"\x16":
                self.write({**base, "event": "tls_on_http_port"})
                return
            self.write({**base, "event": "request", **parse(head)})
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/plain; charset=utf-8\r\nConnection: close\r\n"
                         b"Content-Length: " + str(len(REPLY_BODY)).encode() + b"\r\n\r\n" + REPLY_BODY)
        except OSError:
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    @staticmethod
    def read_head(conn) -> bytes | None:
        data = b""
        while b"\r\n\r\n" not in data and len(data) < MAX_HEAD:
            try:
                chunk = conn.recv(4096)
            except (socket.timeout, OSError):
                break
            if not chunk:
                break
            data += chunk
            if data[:1] == b"\x16":  # TLS on a plain port: no HTTP head will come
                break
        return data or None


def parse(head: bytes) -> dict:
    lines = head.split(b"\r\n\r\n", 1)[0].decode("latin-1").split("\r\n")
    parts = lines[0].split(" ")
    method = parts[0] if parts else ""
    path = parts[1].split("?", 1)[0] if len(parts) > 1 else ""
    names, cookies, host = [], [], ""
    for line in lines[1:]:
        name, sep, value = line.partition(":")
        if not sep:
            continue
        name = name.strip().lower()
        if name not in names:
            names.append(name)
        if name == "host":
            host = value.strip()
        elif name == "cookie":
            for pair in value.split(";"):
                cookie = pair.split("=", 1)[0].strip()
                if cookie:
                    cookies.append(cookie)
    return {"host": host, "method": method, "path": path, "header_names": sorted(names), "cookie_names": cookies}


def main():
    args = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    args.add_argument("--log", required=True, type=Path, help="JSON lines are appended here")
    args.add_argument("--http", type=int, help="plain HTTP port, e.g. 3000")
    args.add_argument("--https", type=int, help="HTTPS port, e.g. 3443")
    args.add_argument("--cert", type=Path)
    args.add_argument("--key", type=Path)
    opts = args.parse_args()
    marker = Marker(opts.log, http_port=opts.http, https_port=opts.https, cert=opts.cert, key=opts.key)
    marker.start()
    print(f"cookie marker listening: {marker.ports}; log: {opts.log}; Ctrl+C stops it", flush=True)
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        marker.stop()


if __name__ == "__main__":
    main()
