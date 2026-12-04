"""Инструменты → API: схема защищённого xuiweb/api."""

from __future__ import annotations

import json
import logging
import os
import re

import httpx
from quart import Response, jsonify, render_template, request, session

logger = logging.getLogger(__name__)

_METHODS = ("get", "post", "put", "patch", "delete", "head")
_RST_INLINE_RE = re.compile(r"``([^`]+)``")
_EXAMPLE_RE = re.compile(r"(?m)^Запрос:\s*$")
_RESPONSE_RE = re.compile(r"(?m)^Ответ")
_ERRORS_RE = re.compile(r"(?m)^Ошибки:\s*$")
_REQUEST_LINE_RE = re.compile(
    r"^(GET|POST|PUT|PATCH|DELETE|HEAD)\s+(\S+)",
    re.IGNORECASE,
)


def _xuiweb_base() -> str:
    return (os.getenv("XUIWEB_INTERNAL_URL") or "REDACTED_CONFIG_VALUE").rstrip("/")


def display_doc(text: str) -> str:
    """Убирает кавычки reStructuredText: ``код`` и маркер блока ``::``."""
    cleaned = _RST_INLINE_RE.sub(r"\1", text or "")
    lines = []
    for line in cleaned.splitlines():
        if line.rstrip().endswith("::"):
            line = line.rstrip()[:-2].rstrip()
        lines.append(line.rstrip())
    return "\n".join(lines).strip()


def _slice_doc(text: str, start: int, end: int | None) -> str:
    chunk = text[start:end] if end is not None else text[start:]
    return chunk.strip()


def split_endpoint_doc(description: str) -> dict[str, str]:
    """Режет docstring эндпоинта на описание, пример вызова и примеры ответов."""
    text = (description or "").strip()
    empty = {"about": text, "example": "", "responses": "", "errors": ""}
    if not text:
        return empty
    marks: list[tuple[int, str]] = []
    for kind, rx in (
        ("example", _EXAMPLE_RE),
        ("responses", _RESPONSE_RE),
        ("errors", _ERRORS_RE),
    ):
        found = rx.search(text)
        if found:
            marks.append((found.start(), kind))
    if not marks:
        return empty
    marks.sort(key=lambda item: item[0])
    about_end = marks[0][0]
    parts = {"about": text[:about_end].strip(), "example": "", "responses": "", "errors": ""}
    for idx, (pos, kind) in enumerate(marks):
        nxt = marks[idx + 1][0] if idx + 1 < len(marks) else None
        parts[kind] = _slice_doc(text, pos, nxt)
    return parts


def _bash_double(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$") + '"'


def _bash_single(value: str) -> str:
    return "'" + value.replace("'", "'\\''") + "'"


def _py_literal(value, indent: int = 0) -> str:
    pad = " " * indent
    inner = " " * (indent + 4)
    if isinstance(value, dict):
        if not value:
            return "{}"
        lines = ["{"]
        items = list(value.items())
        for idx, (key, item) in enumerate(items):
            comma = "," if idx < len(items) - 1 else ""
            rendered = _py_literal(item, indent + 4)
            lines.append(f"{inner}{json.dumps(key, ensure_ascii=False)}: {rendered}{comma}")
        lines.append(f"{pad}}}")
        return "\n".join(lines)
    if isinstance(value, list):
        if not value:
            return "[]"
        if all(not isinstance(item, (dict, list)) for item in value):
            return "[" + ", ".join(_py_literal(item) for item in value) + "]"
        lines = ["["]
        for idx, item in enumerate(value):
            comma = "," if idx < len(value) - 1 else ""
            lines.append(f"{inner}{_py_literal(item, indent + 4)}{comma}")
        lines.append(f"{pad}]")
        return "\n".join(lines)
    if isinstance(value, bool):
        return "True" if value else "False"
    if value is None:
        return "None"
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    return repr(value)


def parse_http_example(example: str) -> dict:
    """Достаёт method, path, заголовки и JSON-тело из блока «Запрос:»."""
    lines = []
    for raw in (example or "").splitlines():
        line = raw.strip()
        if not line or line == "Запрос:":
            continue
        lines.append(line)
    parsed = {"method": "", "path": "", "host": "", "headers": {}, "body": None}
    if not lines:
        return parsed
    matched = _REQUEST_LINE_RE.match(lines[0])
    rest = lines[1:]
    if matched:
        parsed["method"] = matched.group(1).upper()
        parsed["path"] = matched.group(2)
    else:
        rest = lines
    body_lines: list[str] = []
    in_body = False
    for line in rest:
        if in_body:
            body_lines.append(line)
            continue
        if line.startswith("{") or line.startswith("["):
            in_body = True
            body_lines.append(line)
            continue
        if ":" not in line:
            continue
        name, _, value = line.partition(":")
        name = name.strip()
        value = value.strip()
        if name.lower() == "host":
            parsed["host"] = value
            continue
        if name.lower() == "authorization":
            continue
        parsed["headers"][name] = value
    raw_body = "\n".join(body_lines).strip()
    if raw_body:
        try:
            parsed["body"] = json.loads(raw_body)
        except json.JSONDecodeError:
            parsed["body"] = raw_body
    return parsed


def build_call_examples(example: str, method: str, path: str, base: str) -> dict[str, str]:
    """Собирает копируемые примеры curl (Ubuntu) и Python."""
    parsed = parse_http_example(example)
    verb = (parsed["method"] or method or "GET").upper()
    target_path = parsed["path"] or path
    if parsed["host"]:
        origin = parsed["host"] if "://" in parsed["host"] else f"http://{parsed['host']}"
    else:
        origin = base
    url = origin.rstrip("/") + "/" + target_path.lstrip("/")
    headers = dict(parsed["headers"])
    body = parsed["body"]
    if body is not None and "Content-Type" not in headers and "content-type" not in {k.lower() for k in headers}:
        headers["Content-Type"] = "application/json"

    curl_lines = ["curl -sS"]
    if verb != "GET":
        curl_lines[0] += f" -X {verb}"
    curl_lines.append('  -H "Authorization: Bearer ${APP_SECRET}"')
    for name, value in headers.items():
        curl_lines.append("  -H " + _bash_double(f"{name}: {value}"))
    if isinstance(body, (dict, list)):
        raw = json.dumps(body, ensure_ascii=False, separators=(", ", ": "))
        curl_lines.append("  -d " + _bash_single(raw))
    elif isinstance(body, str) and body:
        curl_lines.append("  -d " + _bash_single(body))
    curl_lines.append("  " + _bash_double(url))
    curl = " \\\n".join(curl_lines) + " | jq"

    header_lines = ['    "Authorization": f"Bearer {os.environ[\'APP_SECRET\']}",']
    for name, value in headers.items():
        if name.lower() == "content-type" and isinstance(body, (dict, list)):
            continue
        header_lines.append(f"    {json.dumps(name, ensure_ascii=False)}: {json.dumps(value, ensure_ascii=False)},")
    call = verb.lower()
    if call not in ("get", "post", "put", "patch", "delete", "head"):
        call = "get"
    py = [
        "import os",
        "import requests",
        "",
        f"url = {json.dumps(url, ensure_ascii=False)}",
        "headers = {",
        *header_lines,
        "}",
    ]
    if isinstance(body, (dict, list)):
        payload = _py_literal(body, indent=0)
        py.append(f"payload = {payload}")
        py.append(
            f"resp = requests.{call}(url, headers=headers, json=payload, timeout=10)"
        )
    elif isinstance(body, str) and body:
        py.append(f"payload = {json.dumps(body, ensure_ascii=False)}")
        py.append(
            f"resp = requests.{call}(url, headers=headers, data=payload, timeout=10)"
        )
    else:
        py.append(f"resp = requests.{call}(url, headers=headers, timeout=10)")
    py.append("resp.raise_for_status()")
    py.append("print(resp.json())")
    return {"curl": curl, "python": "\n".join(py)}


def endpoints_from_openapi(spec: dict, base: str) -> list[dict]:
    rows: list[dict] = []
    for path, item in (spec.get("paths") or {}).items():
        if not isinstance(item, dict):
            continue
        for method, op in item.items():
            if method not in _METHODS or not isinstance(op, dict):
                continue
            doc = split_endpoint_doc(op.get("description") or "")
            about = display_doc(doc["about"])
            summary = display_doc(op.get("summary") or "")
            if about:
                first, _, rest = about.partition("\n")
                summary = first.strip() or summary
                about = rest.strip()
            calls = build_call_examples(doc["example"], method.upper(), path, base)
            errors = display_doc(doc["errors"])
            if errors.lower().startswith("ошибки:"):
                errors = errors.split("\n", 1)[1].strip() if "\n" in errors else ""
            rows.append({
                "method": method.upper(),
                "path": path,
                "summary": summary,
                "about": about,
                "curl": calls["curl"],
                "python": calls["python"],
                "responses": display_doc(doc["responses"]),
                "errors": errors,
            })
    rows.sort(key=lambda row: (row["path"], row["method"]))
    return rows


_API_GROUPS = (
    ("client", "Клиент", "user"),
    ("devices", "Устройства", "smartphone"),
    ("payments", "Платежи", "credit-card"),
    ("other", "Прочее", "layers"),
)


def classify_endpoint(path: str) -> str:
    """Клиент, устройства, тарифы и оплата, остальное — система и статистика."""
    p = (path or "").rstrip("/")
    if (
        p.startswith("/api/devices")
        or "/deletedevices" in p
        or "/updatelimitdevices" in p
    ):
        return "devices"
    if p.startswith("/api/tariffs") or p.endswith("/pay") or "/payments" in p:
        return "payments"
    if p.startswith("/api/client/"):
        return "client"
    return "other"


def group_endpoints(rows: list[dict]) -> list[dict]:
    buckets = {key: [] for key, _title, _icon in _API_GROUPS}
    for row in rows:
        buckets[classify_endpoint(row.get("path") or "")].append(row)
    return [
        {"id": key, "title": title, "icon": icon, "endpoints": buckets[key]}
        for key, title, icon in _API_GROUPS
    ]


def description_document(endpoints: list[dict]) -> dict:
    """Описание, которое страница собирает из OpenAPI: группы, тексты и примеры."""
    groups = []
    for group in group_endpoints(endpoints):
        if not group["endpoints"]:
            continue
        groups.append({
            "id": group["id"],
            "title": group["title"],
            "endpoints": [
                {
                    "method": ep["method"],
                    "path": ep["path"],
                    "summary": ep["summary"],
                    "about": ep["about"],
                    "python": ep["python"],
                    "curl": ep["curl"],
                    "responses": ep["responses"],
                    "errors": ep["errors"],
                }
                for ep in group["endpoints"]
            ],
        })
    return {
        "title": "Защищённые эндпоинты xuiweb",
        "groups": groups,
    }


async def fetch_xuiweb_openapi() -> tuple[list[dict], str | None]:
    url = f"{_xuiweb_base()}/openapi.json"
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            resp = await client.get(url)
        if resp.status_code != 200:
            return [], f"xuiweb ответил {resp.status_code} на {url}"
        spec = resp.json()
    except Exception as e:
        logger.warning("[xuiweb-api] openapi fetch failed: %s", e)
        return [], f"Не удалось получить схему с {url}"
    if not isinstance(spec, dict):
        return [], "xuiweb вернул не JSON-объект"
    return endpoints_from_openapi(spec, _xuiweb_base()), None


def _admin_only_json():
    if session.get("admin_role") != "admin":
        return jsonify({"ok": False, "error": "Недостаточно прав"}), 403
    return None


def attach_xuiweb_api_docs_routes(admin_bp_instance):
    @admin_bp_instance.route("/tools/api", methods=["GET"])
    async def xuiweb_api_page():
        from web_admin.core import checker_api_docs
        from web_admin.core.api_access_tokens import list_api_tokens

        endpoints, error = await fetch_xuiweb_openapi()
        can_manage = session.get("admin_role") == "admin"
        tokens = await list_api_tokens() if can_manage else []
        return await render_template(
            "tools_api.html",
            endpoints=endpoints,
            groups=group_endpoints(endpoints) if endpoints and not error else [],
            error=error,
            can_manage_tokens=can_manage,
            tokens=tokens,
            checker_intro=checker_api_docs.INTRO,
            checker_endpoints=checker_api_docs.ENDPOINTS,
        )

    @admin_bp_instance.route("/tools/api/description.json", methods=["GET"])
    async def xuiweb_api_description_download():
        endpoints, error = await fetch_xuiweb_openapi()
        if error:
            return jsonify({"ok": False, "error": error}), 502
        body = json.dumps(description_document(endpoints), ensure_ascii=False, indent=2)
        return Response(
            body,
            mimetype="application/json; charset=utf-8",
            headers={
                "Content-Disposition": 'attachment; filename="xuiweb-api.json"',
            },
        )

    @admin_bp_instance.route("/tools/api/tokens", methods=["POST"])
    async def xuiweb_api_token_create():
        denied = _admin_only_json()
        if denied:
            return denied
        from web_admin.core.api_access_tokens import create_api_token, parse_create_payload

        data = await request.get_json(silent=True) or {}
        parsed, err = parse_create_payload(data)
        if err or not parsed:
            return jsonify({"ok": False, "error": err or "Некорректные данные"}), 400
        raw, item = await create_api_token(parsed["name"], parsed["scope"], parsed["days"])
        return jsonify({"ok": True, "token": raw, "item": item, "reveal_seconds": 60})

    @admin_bp_instance.route("/tools/api/tokens/<int:token_id>/revoke", methods=["POST"])
    async def xuiweb_api_token_revoke(token_id: int):
        denied = _admin_only_json()
        if denied:
            return denied
        from web_admin.core.api_access_tokens import revoke_api_token

        item = await revoke_api_token(token_id)
        if not item:
            return jsonify({"ok": False, "error": "Токен не найден"}), 404
        return jsonify({"ok": True, "item": item})
