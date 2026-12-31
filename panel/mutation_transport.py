"""Bounded local read capability for the collector, without any network client.

The caller authenticates event/planner/selector and provider independently.
Provider.open_read(path) must return a binary readable context manager, bind
bytes to that exact generated GET path, bound its own I/O time, and implement
no redirects or writes. A fixture or self-consistent artifact is not API trust.
"""

import copy
import hashlib
import io
import json
import math
import re
import stat
import struct
import zipfile

import mutation_collect as collector
import mutation_metadata as metadata
import mutation_receipts as receipts

MAX_JSON_BYTES = 1_048_576
MAX_ZIP_BYTES = 1_048_576
MAX_RECEIPT_BYTES = 1_048_576
MAX_TOTAL_BYTES = 16_777_216
READ_CHUNK = 65536
RECEIPT_NAME = "receipt.json"


def _json(raw):
    def pairs(items):
        value = {}
        for key, item in items:
            if key in value:
                raise ValueError("duplicate key")
            value[key] = item
        return value
    def reject(_):
        raise ValueError("nonfinite constant")
    def number(value):
        converted = float(value)
        if not math.isfinite(converted):
            raise ValueError("nonfinite number")
        return converted
    result = json.loads(raw.decode("utf-8"), object_pairs_hook=pairs,
                        parse_constant=reject, parse_float=number)
    if not isinstance(result, dict):
        raise ValueError("expected object")
    return result


def _decode_receipt(raw, expanded_limit):
    """Accept only one small regular receipt.json, entirely in memory.

    No filesystem extraction, paths, symlinks, extra members, encrypted files,
    archive/member comments or ZIP64. The compressed input and actual expanded
    output are bounded separately; CRC and header consistency are checked by
    ZipFile while reading the member to EOF.
    """
    if (type(raw) is not bytes or len(raw) > MAX_ZIP_BYTES
            or type(expanded_limit) is not int or not 0 <= expanded_limit <= MAX_RECEIPT_BYTES):
        raise ValueError("invalid receipt archive")
    try:
        # Exact ordinary single-disk ZIP framing: no prepended executable,
        # trailing payload, archive comment or ZIP64/end-record ambiguity.
        if len(raw) < 22 or raw[:4] != b"PK\x03\x04" or raw[-22:-18] != b"PK\x05\x06":
            raise ValueError("invalid ZIP framing")
        _, disk, directory_disk, disk_count, count, size, offset, comment = struct.unpack("<4s4H2LH", raw[-22:])
        if (disk or directory_disk or disk_count != 1 or count != 1 or comment
                or offset + size != len(raw) - 22):
            raise ValueError("invalid ZIP directory")
        with zipfile.ZipFile(io.BytesIO(raw), "r", allowZip64=False) as archive:
            if archive.comment or archive.start_dir != offset or len(archive.infolist()) != 1:
                raise ValueError("ambiguous receipt archive")
            entry = archive.infolist()[0]
            kind = stat.S_IFMT(entry.external_attr >> 16)
            if len(raw) < 30:
                raise ValueError("short local header")
            header = struct.unpack("<4s5H3L2H", raw[:30])
            if (header[0] != b"PK\x03\x04" or header[1] >= 45
                    or header[2] != entry.flag_bits or header[3] != entry.compress_type
                    or header[-2] != len(RECEIPT_NAME) or header[-1] != 0
                    or raw[30:30 + len(RECEIPT_NAME)] != RECEIPT_NAME.encode("ascii")):
                raise ValueError("invalid local member header")
            data_end = 30 + len(RECEIPT_NAME) + entry.compress_size
            if entry.flag_bits & 8:
                descriptor = raw[data_end:offset]
                if descriptor[:4] == b"PK\x07\x08":
                    descriptor = descriptor[4:]
                if len(descriptor) != 12 or struct.unpack("<3L", descriptor) != (
                        entry.CRC, entry.compress_size, entry.file_size):
                    raise ValueError("invalid ZIP data descriptor")
            elif (data_end != offset or header[6:9] != (
                    entry.CRC, entry.compress_size, entry.file_size)):
                raise ValueError("unreferenced data or local sizes differ")
            if (size != 46 + len(RECEIPT_NAME) or raw[offset:offset + 4] != b"PK\x01\x02"
                    or raw[offset + 46:offset + size] != RECEIPT_NAME.encode("ascii")):
                raise ValueError("invalid ZIP central directory framing")
            if (entry.header_offset != 0 or entry.filename != RECEIPT_NAME or entry.orig_filename != RECEIPT_NAME
                    or entry.is_dir() or entry.external_attr & 0x10 or kind not in (0, stat.S_IFREG)
                    or entry.flag_bits & ~(8 | 0x800 | 2 | 4)
                    or entry.flag_bits & (1 | 0x40) or entry.comment or entry.extra
                    or entry.extract_version >= 45
                    or entry.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                    or entry.file_size > expanded_limit
                    or entry.compress_size > MAX_ZIP_BYTES):
                raise ValueError("invalid receipt member")
            with archive.open(entry) as stream:
                data = stream.read(expanded_limit + 1)
                if len(data) > expanded_limit or stream.read(1):
                    raise ValueError("expanded receipt exceeds bound")
            if len(data) != entry.file_size:
                raise ValueError("receipt size mismatch")
            return _json(data), len(data)
    except Exception:
        raise ValueError("invalid receipt archive") from None


def decode_receipt(raw):
    """Decode one isolated bounded receipt; collection also charges total bytes."""
    return _decode_receipt(raw, MAX_RECEIPT_BYTES)[0]


class BoundedTransport:
    """One read-only attempt, with exact allowlisted requests and global budget.

    Run snapshots never come from receipt contents. Listing pages are cached
    only after bounded strict JSON decoding. Before any archive request the
    existing collector checks the complete jobs/artifacts and planned groups.
    This capability is single-use, not thread safe, and does not authenticate
    its injected provider or attest the artifact uploader. Every selected raw
    archive must match the canonical SHA-256 from the independent listing
    before ZIP/JSON decoding; matching bytes are not uploader/job provenance.
    """
    def __init__(self, context, plan, provider):
        receipts.validate_plan(plan)
        receipts.object_keys(context, {"event", "identity", "api_head_sha", "checkout_mode"})
        if plan["identity"] != context["identity"] or context["event"] != "pull_request":
            raise ValueError("inconsistent transport context")
        repository = context["identity"]["repository"]
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}/[A-Za-z0-9][A-Za-z0-9_.-]{0,99}", repository):
            raise ValueError("invalid repository path")
        if not isinstance(context["api_head_sha"], str) or not receipts.SHA.fullmatch(context["api_head_sha"]):
            raise ValueError("invalid API head")
        self.context, self.plan = copy.deepcopy(context), copy.deepcopy(plan)
        self.provider = provider
        self.identity = self.context["identity"]
        self.root = f"/repos/{repository}/actions"
        self.run_path = self.root + f"/runs/{self.identity['run_id']}"
        self.pages = {"jobs": [], "artifacts": []}
        self.downloads, self.total = set(), 0
        self.started, self.closed, self.failed = False, False, False

    def _read(self, path, limit):
        if self.failed or self.closed:
            raise ValueError("transport is closed")
        try:
            remaining = min(limit, MAX_TOTAL_BYTES - self.total)
            data = bytearray()
            with self.provider.open_read(path) as stream:
                while True:
                    requested = min(READ_CHUNK, remaining - len(data) + 1)
                    chunk = stream.read(requested)
                    if type(chunk) is not bytes or len(chunk) > requested:
                        raise ValueError("not a binary response")
                    if not chunk:
                        break
                    self.total += len(chunk)
                    if len(data) + len(chunk) > remaining:
                        raise ValueError("response exceeds bound")
                    data.extend(chunk)
            return bytes(data)
        except Exception:
            self.failed = True
            raise ValueError("bounded provider read failed") from None

    def _snapshot(self):
        try:
            value = _json(self._read(self.run_path, MAX_JSON_BYTES))
            if (type(value.get("id")) is not int or value.get("id") != self.identity["run_id"]
                    or type(value.get("run_attempt")) is not int
                    or value.get("run_attempt") != self.identity["run_attempt"]
                    or value.get("head_sha") != self.context["api_head_sha"]
                    or value.get("event") != self.identity["event"]
                    or value.get("url") != "https://api.github.com" + self.run_path
                    or not isinstance(value.get("repository"), dict)
                    or value["repository"].get("full_name") != self.identity["repository"]):
                raise ValueError("run snapshot changed")
        except Exception:
            self.failed = True
            raise ValueError("invalid current run snapshot") from None

    def begin(self):
        if self.started or self.closed or self.failed:
            raise ValueError("transport already used")
        self._snapshot()
        self.started = True

    def _active(self):
        if not self.started or self.closed or self.failed:
            raise ValueError("transport is not active")

    def request_json(self, path):
        self._active()
        try:
            # Exact generated next-page strings only: no URL, redirects,
            # artifact-supplied path, duplicate/out-of-order page or filter.
            kinds = [kind for kind in self.pages if path == metadata.endpoint(
                self.identity, kind, len(self.pages[kind]) + 1)]
            if len(kinds) != 1:
                raise ValueError("request not allowlisted")
            kind = kinds[0]
            previous = self.pages[kind]
            number = len(previous) + 1
            if number > metadata.MAX_RECORDS // metadata.PER_PAGE:
                raise ValueError("page limit")
            if previous and number > max(1, (previous[0]["body"]["total_count"] + metadata.PER_PAGE - 1) // metadata.PER_PAGE):
                raise ValueError("listing already complete")
            value = _json(self._read(path, MAX_JSON_BYTES))
            count, rows = value.get("total_count"), value.get(kind)
            if (type(count) is not int or not 0 <= count <= metadata.MAX_RECORDS
                    or (previous and count != previous[0]["body"]["total_count"])
                    or not isinstance(rows, list)
                    or len(rows) != min(metadata.PER_PAGE, max(0, count - (number - 1) * metadata.PER_PAGE))):
                raise ValueError("invalid or changing listing")
            ids = {row["id"] for page in previous for row in page["body"][kind]}
            for row in rows:
                if (not isinstance(row, dict) or not receipts.positive(row.get("id"))
                        or row["id"] in ids):
                    raise ValueError("invalid or repeated listing ID")
                ids.add(row["id"])
            self.pages[kind].append({"path": path, "body": copy.deepcopy(value)})
            return value
        except Exception:
            self.failed = True
            raise ValueError("invalid listing response") from None

    def download_receipt(self, ident):
        self._active()
        try:
            allowed = collector._download_ids(self.plan, self.context,
                                               self.pages["jobs"], self.pages["artifacts"])
            if not receipts.positive(ident) or ident not in allowed or ident in self.downloads:
                raise ValueError("artifact ID not selected")
            # Bind the raw downloaded archive to this exact selected ID's
            # independently collected listing, never to receipt contents or
            # an artifact-provided URL/digest. Old-attempt rows are not selected.
            rows = metadata.flatten_pages(self.pages["artifacts"], self.identity, "artifacts")
            selected = [row for row in rows if row["id"] == ident]
            digest = selected[0].get("digest") if len(selected) == 1 else None
            if type(digest) is not str or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
                raise ValueError("missing or malformed selected artifact digest")
            self.downloads.add(ident)
            # archive_download_url present in the listing is ignored.
            path = self.root + f"/artifacts/{ident}/zip"
            raw = self._read(path, MAX_ZIP_BYTES)
            if "sha256:" + hashlib.sha256(raw).hexdigest() != digest:
                raise ValueError("artifact digest mismatch")
            # Charge raw provider bytes AND expanded member bytes to the one
            # session budget. Refuse an oversized declared member before its
            # decompression; actual reads are bounded too. Python object/RSS
            # overhead and provider-internal buffering are not byte-for-byte
            # covered by this input/expansion accounting.
            value, expanded = _decode_receipt(raw, min(MAX_RECEIPT_BYTES,
                                                       MAX_TOTAL_BYTES - self.total))
            self.total += expanded
            return value
        except Exception:
            self.failed = True
            raise ValueError("invalid receipt download") from None

    def finish(self):
        self._active()
        try:
            allowed = collector._download_ids(self.plan, self.context,
                                               self.pages["jobs"], self.pages["artifacts"])
            if self.downloads != set(allowed):
                raise ValueError("incomplete downloads")
            self._snapshot()
        finally:
            self.closed = True


def collect(root, context, planner, provider, selector=None, max_groups=1):
    """Local verified collector entry point, never a global CI success verdict.

    Changed selector may run twice on the same verified snapshot; it must be
    deterministic. Preparation and final plan equality prevent a second call
    from silently changing the planned group membership. Non-PR legacy and
    planned skips do not touch the provider and retain audit=None.
    """
    try:
        context, planner = copy.deepcopy(context), copy.deepcopy(planner)
        prepared = collector.prepare(root, context, planner, selector, max_groups)
        if prepared["path"] != "grouped-pr":
            return dict(prepared, audit=None)
        transport = BoundedTransport(context, prepared["plan"], provider)
        transport.begin()
        result = collector.collect(root, context, planner, transport, selector, max_groups)
        if result["plan"] != prepared["plan"]:
            raise ValueError("selector plan changed")
        transport.finish()
        # The final provider callback is still external trusted code. Recheck
        # after it as well; do not return success on a checkout it changed.
        collector.verify_checkout(root, context["identity"], context["checkout_mode"])
        return result
    except Exception:
        # Never echo callback errors, service text, artifact contents or paths.
        raise ValueError("bounded collection failed") from None
