# Read-only GitHub collector provider

29 December 2026. Base: `17d9c03601cd226a6577cd0122b0745d78f09166`.
This is a local capability and inert-fixture implementation, **not enabled in
Actions** and not evidence of a complete mutation run, full CI, or a release.

## Result

[`mutation_provider.py`](mutation_provider.py) implements the binary
`open_read(path)` interface used by
[`mutation_transport.py`](mutation_transport.py). The provider accepts only
canonical generated GET paths for one repository, run and attempt: the current
run, attempt-specific jobs, run-scoped artifacts (pages 1–100, 100 per page), and
positive artifact ZIP IDs. The existing transport still independently selects
allowed artifact IDs and checks the current run before and after collection.
The provider does not replace plan, receipt, uploader or checkout trust.

The default concrete sender uses fresh `http.client.HTTPSConnection` instances
with certificate validation. It does not consult proxy environment variables,
read environment credentials, load cookies or `.netrc`, retry, automatically
follow redirects, or write/extract files. An optional caller-supplied token is
sent only to `api.github.com`; construction does no I/O. Fixtures use only a
synthetic token.

For an artifact, only one API `302` is accepted, followed by one `200` from an
independently configured **exact** lowercase HTTPS hostname. The default host
set is empty and denies every redirect. No wildcard, userinfo, explicit port,
IP literal, relative URL, fragment or hostname suffix match is accepted. The
second request uses fresh headers, with no Authorization, Cookie, Referer, or
API-version header. Further redirects and metadata redirects are rejected.
Neither an artifact field nor its contents can extend the host policy.

The official [artifact download API](https://docs.github.com/en/rest/actions/artifacts#download-an-artifact)
documents the 302 Location and its one-minute expiry, but does **not** establish
a permanent download hostname allowlist. No live destination policy has been
learned or verified here. Before live use, a trusted caller must independently
verify its exact destination/DNS policy and sender, not copy a hostname from an
untrusted receipt. This deliberately fails closed if GitHub changes location.

## Bounds and limitations

Each body is read in at most 64 KiB chunks into an at most 1 MiB snapshot, with
separate header and Location limits, strict status/media/encoding and declared
length checks. Encoded bodies are rejected. The existing transport independently
retains its aggregate raw/expanded input budget. Neither bound is a hard RSS
limit: buffering/copies and Python object overhead remain additional.

A maximum 30-second per-open deadline is checked around sender calls and every
body read; the concrete sender uses socket inactivity timeouts and `read1`.
An exceeded deadline is rejected, never returned as collected evidence.
**This is not a hard wall-clock interrupt**: synchronous system DNS resolution,
slow-dripping HTTP headers inside `getresponse`, and a malicious injected sender
cannot be forcibly interrupted by these checks. A future host needing a hard
process deadline must supply independently bounded transport/execution. No
claim of hard DNS/header wall-time cancellation is made.

Errors exposed by the provider are constant and suppress the original display
context, without copying tokens, signed URLs, service messages or payloads.
Credentials, sender and hostname policy are trusted caller capabilities;
malicious injected code is not sandboxed. The implementation is serial, with
no CLI, automatic monitor, workflow wiring or live requests.

## Verification

- `PYTHONPATH=panel python3 -m unittest -v test_mutation_provider`: 20 tests PASS,
  using only inert responses. Exact paths/page 100, redirect credential
  separation/default denial, malformed redirects/status/headers/body lengths,
  one-extra-byte bound, deadline overrun and safe failures are covered.
- `python3 .github/ci/check_docs.py --all`: 166 Markdown files, zero problems.
- `git diff --check`: PASS.

Independent review and the root's combined self-test-manifest verification are
reported separately. No live GitHub artifact, real token, networked collector,
security mutant, PostgreSQL, workflow, timeout setting, job count, aggregate
verdict, main branch or production integration was changed or exercised.
