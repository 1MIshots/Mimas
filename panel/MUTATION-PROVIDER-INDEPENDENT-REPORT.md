# Read-only GitHub provider: independent review

Date: 2026-12-29. Base: `17d9c03601cd226a6577cd0122b0745d78f09166`.
Implementation reviewed: `0ea3ef7d74fef82e141a38693e3464ba0b030bdb`.
This review changes only an independent test module and this report. It does
not change the workflow, execute the mutation runner or enable any network
collection.

## Result

The provider is a useful local capability, not a complete hosted aggregate
gate. Its canonical API requests are restricted to one repository/run/attempt.
Artifact IDs are positive integers here; the existing bounded collector still
selects the exact allowed IDs and verifies the receipts, current run snapshots
and checkout. These responsibilities have not moved into artifact contents.

Independent review found an off-by-one page limit in the initial candidate:
page 100 was refused although the existing metadata contract permits 10,000
records in pages of 100. The executor corrected it before the reviewed commit;
the independent regression now accepts page 100 and refuses page 101.

All **23 independent tests** passed. The combined provider and existing bounded
transport suites passed **113 tests**:

```sh
PYTHONPATH=panel python3 -m unittest -v \
  test_mutation_provider test_mutation_provider_independent \
  test_mutation_transport test_mutation_transport_independent
```

The independent module imports the existing tiny Git fixture through a module
alias, not an imported TestCase class, so discovery does not duplicate its
suite. The two integration cases use actual collector entry points and local
synthetic commits; fixture source contains only inert case names and is not
executed.

## Independently checked

- Exact canonical run, attempt-specific jobs and run artifact paths; page 100
  accepted; foreign repository/run/attempt, alternate query, page 0/01/101,
  absolute URLs and malformed paths rejected before a sender call.
- Metadata requires exact 200 without Location. ZIP acquisition requires the
  documented 302, then exactly one credential-free destination request with
  exact 200. No retry or second redirect is accepted.
- Redirects default to denial. An independently supplied exact DNS hostname
  policy rejects lookalikes, suffixes, IPs, userinfo, explicit ports, fragments,
  relative URLs, backslashes, controls, noncanonical case and an API origin
  pretending to be an artifact destination.
- API authorization comes only from the explicit synthetic token argument.
  Ambient token/proxy variables and cookies are not read by the capability.
  Redirect requests carry no Authorization, Cookie, Referer or API-version
  header. A falsey explicit injected sender is preserved, rather than replaced
  by the concrete network sender.
- Duplicate, malformed or oversized headers, unsupported content encoding,
  unexpected media type, malformed/mismatched Content-Length, nonbinary
  chunks and actual byte-limit overflow are rejected. The exact byte limit is
  accepted, including an extra EOF check, without trusting Content-Length.
- Fake time checks cover one shared deadline across redirect and body reads,
  late sender/read refusal, safe errors and resource closure. The deadline is
  not reset by a redirect. Consumer exceptions are not mislabeled as provider
  failures.
- Patched concrete HTTPSConnection fixtures verify direct GET and default TLS
  context use, socket inactivity timeout application, retained socket fallback
  for Connection: close, and closing the connection when response headers
  fail. No actual TLS session or API request was made.
- The full collector fixture returns the exact two-group plan and complete
  audit only after both snapshots. Changing run_attempt in the final snapshot
  still refuses success after otherwise valid downloads.

## Official contract and remaining limits

The [GitHub artifact download API](https://docs.github.com/en/rest/actions/artifacts#download-an-artifact)
documents a 302 Location expiring after one minute and Actions read permission.
It does **not** establish a fixed artifact-host allowlist. The tests use
`artifacts.example.com` with a synthetic signature; this is not a proposed
production hostname. The live destination policy must be independently
verified before use. A matching hostname alone does not attest the artifact
uploader or authorize a different request path.

Socket inactivity timeouts plus absolute deadline checks between operations
reject an observed overrun. They do **not** forcibly interrupt system DNS,
slow-drip response headers or a malicious injected callback. They are not a
hard process wall-clock limit; a future live caller needs a separately bounded
execution arrangement. Header-size validation is applied after the HTTP
library parses headers, not a proof of a 32 KiB peak-allocation ceiling.

No live GitHub token, signed URL or network request was used. No database,
Telegram, user archive, actual security mutant or production system was
accessed. No workflow split, receipt uploader provenance, full hosted CI pass
or time saving is claimed. Explicit self-test manifest wiring is coordinated
by the parent and is not part of this test-only review commit.
