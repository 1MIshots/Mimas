"""Inert network fixtures: no HTTP, tokens from environment, or actual mutants."""

from contextlib import contextmanager
import io
import os
import unittest
from unittest.mock import patch

import mutation_provider as provider


RUN = "/repos/example/project/actions/runs/7"
ZIP = "/repos/example/project/actions/artifacts/3/zip"
HOST = "artifacts.example.com"


class Response:
    def __init__(self, data=b"{}", status=200, headers=None):
        self.status = status
        self.headers = headers if headers is not None else [("Content-Type", "application/json")]
        self.body, self.reads, self.closed = io.BytesIO(data), [], False

    def read(self, size, timeout):
        self.reads.append((size, timeout))
        return self.body.read(size)


class Sender:
    def __init__(self, *responses):
        self.responses, self.calls = list(responses), []

    @contextmanager
    def request(self, host, path, headers, timeout):
        self.calls.append((host, path, dict(headers), timeout))
        response = self.responses.pop(0)
        try:
            yield response
        finally:
            response.closed = True


def make(sender, **kwargs):
    return provider.GitHubReadProvider("example/project", 7, 2, sender=sender, **kwargs)


def read(client, path=RUN):
    with client.open_read(path) as stream:
        return stream.read()


class ProviderTests(unittest.TestCase):
    def test_api_binary_read_and_closed_before_caller(self):
        response = Response()
        sender = Sender(response)
        with make(sender).open_read(RUN) as stream:
            self.assertTrue(response.closed)
            self.assertEqual(stream.read(), b"{}")
        self.assertTrue(stream.closed)
        self.assertEqual(sender.calls[0][:2], ("api.github.com", RUN))
        self.assertNotIn("Authorization", sender.calls[0][2])

    def test_canonical_paths(self):
        for path in (RUN, RUN + "/attempts/2/jobs?per_page=100&page=1",
                     RUN + "/attempts/2/jobs?per_page=100&page=100",
                     RUN + "/artifacts?per_page=100&page=99"):
            with self.subTest(path=path):
                self.assertEqual(read(make(Sender(Response())), path), b"{}")

    def test_nonallowlisted_paths_never_request(self):
        for path in ("https://api.github.com" + RUN, RUN + "/", RUN.replace("/7", "/8"),
                     RUN + "/attempts/1/jobs?per_page=100&page=1",
                     RUN + "/jobs?per_page=100&page=1", RUN + "/artifacts?page=1&per_page=100",
                     RUN + "/artifacts?per_page=100&page=01", RUN + "/artifacts?per_page=100&page=101",
                     RUN + "/artifacts?per_page=100&page=1&name=x", ZIP.replace("/3/", "/03/"),
                     RUN + "\r\nX: y", None):
            with self.subTest(path=path):
                sender = Sender()
                with self.assertRaises(provider.ProviderError):
                    read(make(sender), path)
                self.assertEqual(sender.calls, [])

    def test_one_artifact_redirect_fresh_headers_only(self):
        sender = Sender(Response(status=302, headers=[("Location", "https://" + HOST + "/a.zip?sig=SYNTHETIC")]),
                        Response(b"fixture", headers=[("Content-Type", "application/zip")]))
        self.assertEqual(read(make(sender, token="synthetic_token", redirect_hosts=(HOST,)), ZIP), b"fixture")
        self.assertEqual(len(sender.calls), 2)
        self.assertEqual(sender.calls[0][2]["Authorization"], "Bearer synthetic_token")
        self.assertEqual(sender.calls[1][:2], (HOST, "/a.zip?sig=SYNTHETIC"))
        self.assertEqual(set(sender.calls[1][2]), {"Accept", "Accept-Encoding", "User-Agent"})

    def test_artifact_redirect_deny_by_default(self):
        sender = Sender(Response(status=302, headers=[("Location", "https://" + HOST + "/file")]))
        with self.assertRaises(provider.ProviderError):
            read(make(sender), ZIP)
        self.assertEqual(len(sender.calls), 1)

    def test_no_follow_for_metadata_redirect(self):
        for status in (301, 302, 307, 308):
            sender = Sender(Response(status=status, headers=[("Location", "https://" + HOST + "/file")]))
            with self.subTest(status=status), self.assertRaises(provider.ProviderError):
                read(make(sender, redirect_hosts=(HOST,)))
            self.assertEqual(len(sender.calls), 1)

    def test_no_redirect_chain(self):
        sender = Sender(Response(status=302, headers=[("Location", "https://" + HOST + "/file")]),
                        Response(status=302, headers=[("Location", "https://" + HOST + "/next")]))
        with self.assertRaises(provider.ProviderError):
            read(make(sender, redirect_hosts=(HOST,)), ZIP)
        self.assertEqual(len(sender.calls), 2)

    def test_destination_policy(self):
        for location in ("http://" + HOST + "/file", "https://" + HOST + ":443/file",
                         "https://" + HOST + ".evil.com/file", "https://evil.com/" + HOST,
                         "https://x@" + HOST + "/file", "https://" + HOST.upper() + "/file",
                         "//" + HOST + "/file", "https://127.0.0.1/file", "https://[::1]/file",
                         "https://" + HOST + "/file#x", "https://" + HOST + "\\evil.com/file",
                         "https://" + HOST + "/file\r\nX: value", "https://" + HOST, "", None):
            with self.subTest(location=location):
                sender = Sender(Response(status=302, headers=[("Location", location)]))
                with self.assertRaises(provider.ProviderError):
                    read(make(sender, redirect_hosts=(HOST,)), ZIP)
                self.assertEqual(len(sender.calls), 1)

    def test_exact_bound_and_one_extra(self):
        for size in (provider.MAX_RESPONSE_BYTES, provider.MAX_RESPONSE_BYTES + 1):
            response = Response(b"x" * size)
            sender = Sender(response)
            if size == provider.MAX_RESPONSE_BYTES:
                self.assertEqual(len(read(make(sender))), size)
            else:
                with self.assertRaises(provider.ProviderError):
                    read(make(sender))
            self.assertTrue(response.closed)
            self.assertTrue(all(0 < n <= provider.READ_CHUNK for n, _ in response.reads))

    def test_bad_status_type_and_codes(self):
        for status in (True, "200", 201, 204, 304, 401, 403, 404, 429, 500):
            with self.subTest(status=status), self.assertRaises(provider.ProviderError):
                read(make(Sender(Response(status=status))))

    def test_no_retries(self):
        sender = Sender(Response(status=429, headers=[("Retry-After", "30")]))
        with self.assertRaises(provider.ProviderError):
            read(make(sender))
        self.assertEqual(len(sender.calls), 1)

    def test_header_validation(self):
        for headers in ([('Content-Type', 'text/html')], [('Content-Type', 'application/json'), ('content-type', 'application/json')],
                        [('Content-Type', 'application/json'), ('Content-Encoding', 'gzip')],
                        [('Content-Type', 'application/json'), ('Content-Length', '01')],
                        [('Content-Type', 'application/json'), ('Content-Length', '99999999')],
                        [('Content-Type', 'application/json'), ('Content-Length', '3')],
                        [('Content-Type', 'application/json'), ('Location', 'https://other.example.com/file')],
                        [('Content-Type', 'application/json\nX: y')], [('Bad Header', 'x')],
                        [('X-large', 'x' * provider.MAX_HEADER_BYTES)]):
            with self.subTest(headers=str(headers)[:100]), self.assertRaises(provider.ProviderError):
                read(make(Sender(Response(headers=headers))))

    def test_exact_content_length(self):
        response = Response(headers=[('Content-Type', 'application/json; charset=utf-8'), ('Content-Length', '2')])
        self.assertEqual(read(make(Sender(response))), b"{}")

    def test_binary_contract(self):
        for chunk in ('text', bytearray(b"x"), None, b"x" * (provider.READ_CHUNK + 1)):
            response = Response()
            response.read = lambda size, timeout: chunk
            with self.subTest(kind=type(chunk).__name__), self.assertRaises(provider.ProviderError):
                read(make(Sender(response)))

    def test_deadline_overrun_after_sender_rejected(self):
        client = make(Sender(Response()))
        ticks = iter((0, 0, 31))
        client._clock = lambda: next(ticks)
        with self.assertRaises(provider.ProviderError):
            read(client)

    def test_deadline_overrun_during_body_rejected(self):
        client = make(Sender(Response()))
        ticks = iter((0, 0, 0, 0, 31))
        client._clock = lambda: next(ticks)
        with self.assertRaises(provider.ProviderError):
            read(client)

    def test_errors_do_not_expose_sender_details(self):
        class Broken:
            @contextmanager
            def request(self, *args):
                raise RuntimeError("https://signed.example.com/?secret=synthetic_token")
                yield
        with self.assertRaises(provider.ProviderError) as caught:
            read(make(Broken(), token="synthetic_token"))
        self.assertEqual(str(caught.exception), "read-only provider request failed")
        self.assertTrue(caught.exception.__suppress_context__)

    def test_constructor_has_no_network_or_environment_credentials(self):
        with patch.dict(os.environ, {'GITHUB_TOKEN': 'ambient-secret', 'HTTPS_PROXY': 'https://bad.example.com'}):
            sender = Sender(Response())
            client = make(sender)
            self.assertEqual(sender.calls, [])
            read(client)
        self.assertNotIn('Authorization', sender.calls[0][2])
        self.assertNotIn('Cookie', sender.calls[0][2])

    def test_configuration_rejects_bad_values(self):
        for key, value in (("repository", "../project"), ("repository", "example/project/other"),
                           ("run_id", True), ("run_id", 0), ("run_attempt", "2"), ("run_attempt", -1),
                           ("timeout", float('inf')), ("timeout", float('nan')), ("timeout", True),
                           ("timeout", 31), ("timeout", 0), ("token", "x\r\nInjected: y"),
                           ("token", ""), ("redirect_hosts", "artifacts.example.com"),
                           ("redirect_hosts", ("api.github.com",)), ("redirect_hosts", ("*.example.com",)),
                           ("redirect_hosts", ("localhost",)), ("redirect_hosts", ("127.0.0.1",))):
            arguments = dict(repository="example/project", run_id=7, run_attempt=2)
            arguments[key] = value
            with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                provider.GitHubReadProvider(**arguments)

    def test_caller_exception_not_rewritten(self):
        with self.assertRaisesRegex(RuntimeError, "caller"):
            with make(Sender(Response())).open_read(RUN):
                raise RuntimeError("caller")


if __name__ == '__main__':
    unittest.main()
