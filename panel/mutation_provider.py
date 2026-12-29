"""Read-only HTTPS capability for mutation_transport; not a workflow entry point.

Only explicit credentials and exact trusted redirect hostnames are accepted.
The default sender uses fresh TLS-verified connections, no cookie jar, proxy
lookup, automatic redirect, retry, or filesystem extraction. Tests inject a
sender; injection and the hostname policy are trusted caller capabilities,
not values learned from an artifact. Default redirect policy denies all.
"""

from contextlib import contextmanager
import http.client
import io
import ipaddress
import math
import re
import ssl
import time
from urllib.parse import urlsplit

API_HOST = "api.github.com"
API_VERSION = "2026-03-10"
MAX_RESPONSE_BYTES = 1_048_576
MAX_HEADER_BYTES = 32_768
MAX_LOCATION_BYTES = 8192
READ_CHUNK = 65_536
DEFAULT_TIMEOUT = 30


class ProviderError(ValueError):
    """Safe error without token, signed URL, raw headers or response body."""


class _Response:
    def __init__(self, connection, response):
        self.connection, self.response = connection, response
        self.status, self.headers = response.status, response.getheaders()

    def read(self, size, timeout):
        # HTTPResponse may retain the socket after Connection: close has set
        # connection.sock=None. Its file object still owns that same socket.
        sock = self.connection.sock
        if sock is None:
            sock = self.response.fp.raw._sock
        sock.settimeout(timeout)
        return self.response.read1(size)


class _HTTPSSender:
    """One direct request; http.client has no ambient proxy/cookie machinery."""
    @contextmanager
    def request(self, host, path, headers, timeout):
        connection = http.client.HTTPSConnection(
            host, 443, timeout=timeout, context=ssl.create_default_context())
        try:
            connection.request("GET", path, headers=headers)
            with connection.getresponse() as response:
                yield _Response(connection, response)
        finally:
            connection.close()


def _hostname(host):
    if (type(host) is not str or host != host.lower() or len(host) > 253
            or not re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", host)
            or host.endswith((".localhost", ".local", ".internal", ".home", ".test", ".invalid"))):
        raise ValueError("invalid trusted hostname")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return host
    raise ValueError("IP addresses are not trusted hostnames")


def _headers(items):
    result, total = {}, 0
    for name, value in items:
        if (type(name) is not str or type(value) is not str
                or not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", name)
                or any(ord(char) < 32 or ord(char) > 126 for char in value)):
            raise ValueError("invalid response headers")
        total += len(name) + len(value) + 4
        key = name.lower()
        if key in result or total > MAX_HEADER_BYTES:
            raise ValueError("duplicate or oversized headers")
        result[key] = value
    if result.get("content-encoding", "identity").lower() != "identity":
        raise ValueError("encoded response is unsupported")
    return result


class GitHubReadProvider:
    """Bounded provider.open_read(path) implementation, synchronous and serial.

    sender.request(host, path, headers, timeout) is a trusted context manager
    yielding status (int), headers (pairs), read(size, timeout)->bytes. Its
    contract forbids implicit redirects/auth/cookies/proxies/retries and must
    honor the passed timeouts. The built-in sender applies socket inactivity
    timeouts and checks the absolute deadline between operations. It cannot
    forcibly interrupt system DNS resolution, header slow-drip or a malicious
    injected callback. An overrun is rejected, never returned as evidence;
    this is not a hard process wall-clock limit.

    Scoped API paths are generated for one repository/run/attempt, but positive
    artifact IDs are accepted here: BoundedTransport independently decides the
    exact selected IDs before calling. This class does not validate JSON,
    authenticate uploader provenance, or replace checkout/receipt validation.
    """
    def __init__(self, repository, run_id, run_attempt, *, token=None,
                 redirect_hosts=(), sender=None, timeout=DEFAULT_TIMEOUT):
        if (type(repository) is not str
                or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}/[A-Za-z0-9][A-Za-z0-9_.-]{0,99}", repository)
                or type(run_id) is not int or run_id < 1
                or type(run_attempt) is not int or run_attempt < 1
                or type(timeout) not in (int, float) or not math.isfinite(timeout)
                or not 0 < timeout <= DEFAULT_TIMEOUT
                or (token is not None and (type(token) is not str
                    or not re.fullmatch(r"[A-Za-z0-9_-]{1,512}", token)))
                or not isinstance(redirect_hosts, (tuple, list, frozenset))):
            raise ValueError("invalid provider configuration")
        self.hosts = frozenset(_hostname(host) for host in redirect_hosts)
        if API_HOST in self.hosts:
            raise ValueError("API origin is not an artifact destination")
        self.root = f"/repos/{repository}/actions"
        self.run = self.root + f"/runs/{run_id}"
        self.jobs = self.run + f"/attempts/{run_attempt}/jobs"
        self.token, self.sender, self.timeout = token, sender if sender is not None else _HTTPSSender(), timeout
        self._clock = time.monotonic

    def _kind(self, path):
        if type(path) is not str:
            raise ValueError("invalid request path")
        if path == self.run:
            return "json"
        for base in (self.jobs, self.run + "/artifacts"):
            if re.fullmatch(re.escape(base) + r"\?per_page=100&page=([1-9][0-9]?|100)", path):
                return "json"
        if re.fullmatch(re.escape(self.root) + r"/artifacts/[1-9][0-9]*/zip", path):
            return "zip"
        raise ValueError("request not allowlisted")

    def _remaining(self, deadline):
        remaining = deadline - self._clock()
        if remaining <= 0:
            raise ValueError("request deadline exceeded")
        return min(self.timeout, remaining)

    def _destination(self, location):
        if (not location or len(location) > MAX_LOCATION_BYTES
                or any(ord(char) <= 32 or ord(char) > 126 for char in location)
                or "\\" in location):
            raise ValueError("invalid artifact redirect")
        url = urlsplit(location)
        # Exact lowercase DNS authority, no userinfo, explicit port, fragments,
        # relative URL, IP literal, suffix match or normalization ambiguity.
        if (url.scheme != "https" or url.netloc not in self.hosts
                or url.fragment or not url.path.startswith("/")
                or url.hostname != url.netloc):
            raise ValueError("artifact destination not trusted")
        return url.netloc, url.path + ("?" + url.query if url.query else "")

    def _body(self, response, headers, deadline, kind):
        media = headers.get("content-type", "").split(";", 1)[0].strip().lower()
        allowed = {"application/json", "application/vnd.github+json"} if kind == "json" else {
            "application/zip", "application/octet-stream"}
        if media not in allowed:
            raise ValueError("unexpected media type")
        length = headers.get("content-length")
        if length is not None:
            if not re.fullmatch(r"0|[1-9][0-9]{0,7}", length) or int(length) > MAX_RESPONSE_BYTES:
                raise ValueError("invalid response length")
            length = int(length)
        data = bytearray()
        while True:
            timeout = self._remaining(deadline)
            requested = min(READ_CHUNK, MAX_RESPONSE_BYTES - len(data) + 1)
            chunk = response.read(requested, timeout)
            self._remaining(deadline)
            if type(chunk) is not bytes or len(chunk) > requested:
                raise ValueError("invalid binary response")
            if not chunk:
                break
            data.extend(chunk)
            if len(data) > MAX_RESPONSE_BYTES:
                raise ValueError("response exceeds limit")
        if length is not None and length != len(data):
            raise ValueError("response length differs")
        return bytes(data)

    @contextmanager
    def open_read(self, path):
        # Never expose raw sender exceptions: they may embed the signed URL or
        # headers. Each request gets fresh headers; destination gets no token.
        try:
            kind = self._kind(path)
            deadline = self._clock() + self.timeout
            headers = {"Accept": "application/vnd.github+json", "Accept-Encoding": "identity",
                       "X-GitHub-Api-Version": API_VERSION, "User-Agent": "mimas-ci-read-provider"}
            if self.token is not None:
                headers["Authorization"] = "Bearer " + self.token
            destination = None
            with self.sender.request(API_HOST, path, headers, self._remaining(deadline)) as response:
                self._remaining(deadline)
                values = _headers(response.headers)
                if type(response.status) is not int:
                    raise ValueError("invalid status")
                if kind == "zip":
                    if response.status != 302:
                        raise ValueError("expected artifact redirect")
                    destination = self._destination(values.get("location"))
                elif response.status == 200 and "location" not in values:
                    body = self._body(response, values, deadline, kind)
                else:
                    raise ValueError("unexpected API status")
            if destination:
                host, target = destination
                # Redirect URL bearer query is not logged or returned. No
                # Authorization, API version, Cookie, Referer, or ambient auth.
                headers = {"Accept": "application/octet-stream", "Accept-Encoding": "identity",
                           "User-Agent": "mimas-ci-read-provider"}
                with self.sender.request(host, target, headers, self._remaining(deadline)) as response:
                    self._remaining(deadline)
                    values = _headers(response.headers)
                    if type(response.status) is not int or response.status != 200 or "location" in values:
                        raise ValueError("unexpected download status")
                    body = self._body(response, values, deadline, "zip")
            self._remaining(deadline)
        except Exception:
            raise ProviderError("read-only provider request failed") from None
        # Caller errors are not provider errors. All I/O is already closed.
        with io.BytesIO(body) as stream:
            yield stream
