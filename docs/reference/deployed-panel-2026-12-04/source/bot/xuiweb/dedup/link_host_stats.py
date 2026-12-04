"""Host/node online cache for text REDACTED_CONFIG_VALUE link balancing."""

from __future__ import annotations

import asyncio
import base64
import copy
import json
import logging
import re
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, unquote

import httpx

from .link_dedup import extract_link_display_name
from .link_dedup_grouping import base_name_for_grouping
from xuiweb.remnawave_api import fetch_rw_hosts, fetch_rw_nodes

logger = logging.getLogger(__name__)

DEFAULT_ONLINE_THRESHOLD = 100
DEFAULT_INTERVAL_SEC = 60


@dataclass
class TextLinkHostStatsSettings:
    enabled: bool = False
    online_threshold: int = DEFAULT_ONLINE_THRESHOLD
    interval_sec: int = DEFAULT_INTERVAL_SEC


@dataclass
class _HostEntry:
    uuid: str
    remark: str
    address: str
    port: int
    has_nodes: bool
    eligible: bool
    users_online: int
    load_text: str | None = None


def _parse_endpoint(link: str) -> tuple[str | None, int | None]:
    raw = (link or '').strip()
    if not raw:
        return None, None

    if raw.startswith('vmess://'):
        payload = raw[8:].split('?', 1)[0].split('#', 1)[0]
        pad = '=' * (-len(payload) % 4)
        try:
            data = json.loads(base64.urlsafe_b64decode(payload + pad))
            addr = str(data.get('add') or '').strip()
            port = int(data.get('port') or 0)
            return (addr.strip('[]'), port) if addr and port > 0 else (None, None)
        except Exception:
            return None, None

    if '://' not in raw:
        return None, None

    rest = raw.split('://', 1)[1]
    if '@' in rest:
        rest = rest.split('@', 1)[1]
    host_part = rest.split('?', 1)[0].split('#', 1)[0]
    if not host_part:
        return None, None

    if host_part.startswith('['):
        m = re.match(r'^\[([^\]]+)\]:(\d+)$', host_part)
        if m:
            return m.group(1), int(m.group(2))
        return None, None

    if ':' in host_part:
        host, port_str = host_part.rsplit(':', 1)
        try:
            return host.strip(), int(port_str)
        except ValueError:
            return None, None
    return None, None


def _host_nodes(host: dict) -> list[str]:
    nodes = host.get('nodes') or host.get('nodeUuids') or []
    out: list[str] = []
    for item in nodes:
        if isinstance(item, dict):
            uid = str(item.get('uuid') or item.get('nodeUuid') or '').strip()
        else:
            uid = str(item or '').strip()
        if uid and uid not in out:
            out.append(uid)
    return out


_LOAD_RE = re.compile(r'\[load\]', re.IGNORECASE)


def _remark_key(remark: str) -> str:
    text = _LOAD_RE.sub('', remark or '')
    text = re.sub(r'\s+', ' ', text).strip()
    text = re.sub(r'\s*\|\s*$', '', text).strip()
    return text.casefold()


def _pool_key(remark: str) -> str:
    """Имя пула балансировки: без [load] и без цифры 1/2/3 в конце."""
    return _remark_key(base_name_for_grouping(remark or ''))


def _host_tag_strings(host: dict) -> list[str]:
    raw = host.get('tags')
    if raw is None:
        single = host.get('tag')
        raw = [single] if single else []
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    for item in raw:
        text = str(item or '').strip()
        if text:
            out.append(text)
    return out


def _online_capacity(host: dict) -> int | None:
    """Тег хоста ``ONLINE:80`` — 80 онлайн-клиентов это 100%."""
    for raw in _host_tag_strings(host):
        item = raw.upper()
        if not item.startswith('ONLINE:'):
            continue
        try:
            value = int(item.split(':', 1)[1].strip())
        except (TypeError, ValueError):
            continue
        if value > 0:
            return value
    return None


def load_badge(percent: int) -> str:
    pct = max(0, min(100, int(percent)))
    if pct < 40:
        mark = '🟢'
    elif pct < 70:
        mark = '🟡'
    elif pct < 90:
        mark = '🟠'
    else:
        mark = '🔴'
    return f'{mark} {pct}%'


def _clean_load_name(name: str, badge: str | None) -> str:
    if badge:
        return _LOAD_RE.sub(badge, name)
    text = _LOAD_RE.sub('', name)
    text = re.sub(r'[ \t]*\|[ \t]*$', '', text)
    text = re.sub(r'^[ \t]*\|[ \t]*', '', text)
    text = re.sub(r'[ \t]{2,}', ' ', text)
    return text.strip()


def _rewrite_link_name(link: str, badge: str | None) -> str:
    raw = link or ''
    if raw.startswith('vmess://'):
        payload = raw[8:].split('#', 1)[0]
        pad = '=' * (-len(payload) % 4)
        try:
            data = json.loads(base64.urlsafe_b64decode(payload + pad))
        except Exception:
            return raw
        ps = str(data.get('ps') or '')
        if not _LOAD_RE.search(ps):
            return raw
        data['ps'] = _clean_load_name(ps, badge)
        body = base64.urlsafe_b64encode(
            json.dumps(data, ensure_ascii=False, separators=(',', ':')).encode()
        ).decode().rstrip('=')
        return f'vmess://{body}'
    if '#' not in raw:
        return raw
    base, frag = raw.rsplit('#', 1)
    name = unquote(frag)
    if not _LOAD_RE.search(name):
        return raw
    from urllib.parse import quote
    return f'{base}#{quote(_clean_load_name(name, badge), safe="")}'


def _node_online(node: dict) -> int:
    try:
        return int(node.get('usersOnline') or node.get('users_online') or 0)
    except (TypeError, ValueError):
        return 0


def _node_up(node: dict) -> bool:
    return bool(node.get('isConnected')) and not (node.get('isDisabled') or node.get('is_disabled'))


def _load_from_nodes(
    node_uuids: list[str],
    nodes_by_uuid: dict[str, dict],
    host_capacity: int | None,
    node_capacity: dict[str, int] | None = None,
) -> str | None:
    """Онлайн всех подключённых нод хоста складывается.

    ONLINE:N на хосте — ёмкость всего хоста; без него складываются ёмкости самих нод.
    """
    live = [(uid, nodes_by_uuid[uid]) for uid in node_uuids if uid in nodes_by_uuid and _node_up(nodes_by_uuid[uid])]
    if not live:
        return None
    if host_capacity:
        online = sum(_node_online(node) for _, node in live)
        capacity = host_capacity
    else:
        online = capacity = 0
        for uid, node in live:
            cap = _online_capacity(node) or (node_capacity or {}).get(uid)
            if cap:
                capacity += cap
                online += _node_online(node)
    return load_badge(round(online * 100 / capacity)) if capacity else None


def _evaluate_host(host: dict, nodes_by_uuid: dict[str, dict], threshold: int) -> _HostEntry:
    remark = str(host.get('remark') or host.get('tag') or '').strip()
    address = str(host.get('address') or '').strip()
    try:
        port = int(host.get('port') or 0)
    except (TypeError, ValueError):
        port = 0
    node_uuids = _host_nodes(host)
    has_nodes = bool(node_uuids)
    load_text = _load_from_nodes(node_uuids, nodes_by_uuid, _online_capacity(host)) if has_nodes else None

    if host.get('isDisabled') or host.get('is_disabled'):
        return _HostEntry(
            uuid=str(host.get('uuid') or ''),
            remark=remark,
            address=address,
            port=port,
            has_nodes=has_nodes,
            eligible=False,
            users_online=0,
        )

    if not has_nodes:
        return _HostEntry(
            uuid=str(host.get('uuid') or ''),
            remark=remark,
            address=address,
            port=port,
            has_nodes=False,
            eligible=True,
            users_online=0,
        )

    max_online = 0
    for node_uuid in node_uuids:
        node = nodes_by_uuid.get(node_uuid)
        if not node:
            return _HostEntry(
                uuid=str(host.get('uuid') or ''),
                remark=remark,
                address=address,
                port=port,
                has_nodes=True,
                eligible=False,
                users_online=max_online,
                load_text=load_text,
            )
        if not _node_up(node):
            return _HostEntry(
                uuid=str(host.get('uuid') or ''),
                remark=remark,
                address=address,
                port=port,
                has_nodes=True,
                eligible=False,
                users_online=max_online,
                load_text=load_text,
            )
        max_online = max(max_online, _node_online(node))

    eligible = max_online <= threshold
    return _HostEntry(
        uuid=str(host.get('uuid') or ''),
        remark=remark,
        address=address,
        port=port,
        has_nodes=True,
        eligible=eligible,
        users_online=max_online,
        load_text=load_text,
    )


def _append_host(bucket: dict, key, entry: _HostEntry) -> None:
    items = bucket.setdefault(key, [])
    if all(item.uuid != entry.uuid for item in items):
        items.append(entry)


def _share_node_load(evaluated: list[tuple[dict, _HostEntry]], nodes_by_uuid: dict[str, dict]) -> None:
    """Один ONLINE:N хватает всем хостам на тех же нодах; ёмкость хоста делится поровну между его нодами."""
    capacity_by_node: dict[str, int] = {}
    for host, entry in evaluated:
        if not entry.load_text:
            continue
        capacity = _online_capacity(host)
        node_uuids = _host_nodes(host)
        if not capacity or not node_uuids:
            continue
        share = max(1, round(capacity / len(node_uuids)))
        for node_uuid in node_uuids:
            capacity_by_node.setdefault(node_uuid, share)
    for host, entry in evaluated:
        if entry.load_text:
            continue
        entry.load_text = _load_from_nodes(_host_nodes(host), nodes_by_uuid, None, capacity_by_node)


def _load_name_fits(entry: _HostEntry, remark: str) -> bool:
    if not remark:
        return True
    if entry.remark.casefold() == remark.casefold():
        return True
    if _remark_key(entry.remark) == _remark_key(remark):
        return True
    return bool(_pool_key(remark) and _pool_key(entry.remark) == _pool_key(remark))


def _same_badge(entries: list[_HostEntry]) -> _HostEntry | None:
    badges = {entry.load_text for entry in entries if entry.load_text}
    if len(badges) == 1:
        return next(entry for entry in entries if entry.load_text)
    return None


def _match_load_entry(entries: list[_HostEntry], remark: str) -> _HostEntry | None:
    if not entries:
        return None
    key = _remark_key(remark)
    pool = _pool_key(remark)
    exact = [entry for entry in entries if entry.remark.casefold() == (remark or '').casefold()]
    if len(exact) == 1:
        return exact[0]
    loose = [entry for entry in entries if key and _remark_key(entry.remark) == key]
    if len(loose) == 1:
        return loose[0]
    pooled = [entry for entry in entries if pool and _pool_key(entry.remark) == pool]
    if len(pooled) == 1:
        return pooled[0]
    shared = _same_badge(pooled or loose or exact)
    if shared:
        return shared
    with_load = [entry for entry in (pooled or loose or exact or entries) if entry.load_text]
    if len(with_load) == 1:
        return with_load[0]
    if len(entries) == 1:
        return entries[0]
    return None


class TextLinkHostCache:
    """Maps REDACTED_CONFIG_VALUE URIs to host eligibility by Remnawave host/node stats."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._by_endpoint: dict[tuple[str, int], list[_HostEntry]] = {}
        self._by_remark: dict[str, list[_HostEntry]] = {}
        self._last_refresh_at: float | None = None

    @property
    def last_refresh_at(self) -> float | None:
        return self._last_refresh_at

    def is_ready(self) -> bool:
        return self._last_refresh_at is not None

    async def refresh(
        self,
        *,
        rw_base_url: str,
        rw_token: str | None,
        http_client: httpx.AsyncClient | None,
        settings: TextLinkHostStatsSettings,
    ) -> None:
        if not rw_base_url:
            return
        nodes_raw = await fetch_rw_nodes(rw_base_url, rw_token)
        hosts_raw = await fetch_rw_hosts(rw_base_url, rw_token)
        if nodes_raw is None or hosts_raw is None:
            return

        nodes_by_uuid: dict[str, dict] = {}
        for node in nodes_raw:
            if not isinstance(node, dict):
                continue
            uid = str(node.get('uuid') or '')
            if uid:
                nodes_by_uuid[uid] = node

        evaluated: list[tuple[dict, _HostEntry]] = []
        for host in hosts_raw:
            if not isinstance(host, dict):
                continue
            evaluated.append((host, _evaluate_host(host, nodes_by_uuid, settings.online_threshold)))
        _share_node_load(evaluated, nodes_by_uuid)

        by_endpoint: dict[tuple[str, int], list[_HostEntry]] = {}
        by_remark: dict[str, list[_HostEntry]] = {}
        eligible_count = 0
        for host, entry in evaluated:
            if entry.address and entry.port > 0:
                _append_host(by_endpoint, (entry.address.lower(), entry.port), entry)
                for node_uuid in _host_nodes(host):
                    node = nodes_by_uuid.get(node_uuid) or {}
                    node_addr = str(node.get('address') or '').strip().lower()
                    if node_addr:
                        _append_host(by_endpoint, (node_addr, entry.port), entry)
            remark_key = _remark_key(entry.remark)
            if remark_key:
                _append_host(by_remark, remark_key, entry)
            pool_key = _pool_key(entry.remark)
            if pool_key and pool_key != remark_key:
                _append_host(by_remark, pool_key, entry)
            if entry.eligible:
                eligible_count += 1

        async with self._lock:
            self._by_endpoint = by_endpoint
            self._by_remark = by_remark
            self._last_refresh_at = time.time()

        logger.info(
            '[link-host-stats] обновлено %s endpoint(s), %s/%s хостов доступны (порог ≤%s online)',
            len(by_endpoint),
            eligible_count,
            sum(len(v) for v in by_endpoint.values()),
            settings.online_threshold,
        )

    def _resolve(self, link: str) -> _HostEntry | None:
        addr, port = _parse_endpoint(link)
        if not addr or not port:
            return None
        entries = self._by_endpoint.get((addr.lower(), port))
        if not entries:
            return None
        if len(entries) == 1:
            return entries[0]

        remark = extract_link_display_name(link)
        if remark:
            remark_cf = remark.casefold()
            for entry in entries:
                if entry.remark.casefold() == remark_cf:
                    return entry
            for entry in entries:
                if unquote(entry.remark).casefold() == remark_cf:
                    return entry
        return entries[0]

    def is_link_eligible(self, link: str) -> bool:
        entry = self._resolve(link)
        if entry is None:
            return True
        if not entry.has_nodes:
            return True
        return entry.eligible

    def link_users_online(self, link: str) -> int:
        entry = self._resolve(link)
        if entry is None:
            return 0
        return entry.users_online

    def _resolve_for_load(self, link: str) -> _HostEntry | None:
        remark = extract_link_display_name(link) or ''
        addr, port = _parse_endpoint(link)
        endpoint_pick = None
        if addr and port and not (addr == '0.0.0.0' and port == 1):
            entries = self._by_endpoint.get((addr.lower(), port)) or []
            picked = _match_load_entry(entries, remark)
            if picked and _load_name_fits(picked, remark):
                if picked.load_text:
                    return picked
                endpoint_pick = picked
        key = _remark_key(remark)
        pool = _pool_key(remark)
        named = list(self._by_remark.get(key) or [])
        if pool and pool != key:
            for entry in self._by_remark.get(pool) or []:
                if all(item.uuid != entry.uuid for item in named):
                    named.append(entry)
        loaded = [entry for entry in named if entry.load_text]
        if len(named) == 1 and named[0].load_text:
            return named[0]
        shared = _same_badge(loaded or named)
        if shared and shared.load_text:
            return shared
        if len(loaded) == 1:
            return loaded[0]
        if len(named) == 1:
            return named[0]
        return endpoint_pick

    def link_load_badge(self, link: str) -> str | None:
        if not self.is_ready():
            return None
        entry = self._resolve_for_load(link)
        if entry is None:
            return None
        return entry.load_text


def apply_host_load(link: str, cache: TextLinkHostCache | None) -> str:
    """Подставляет [load] или стирает его, если задачи нет или данных нет."""
    if 'load' not in (link or '').lower():
        return link
    badge = cache.link_load_badge(link) if cache is not None else None
    return _rewrite_link_name(link, badge)


def _outbound_endpoint(ob: dict) -> tuple[str, int] | None:
    settings = ob.get('settings') if isinstance(ob.get('settings'), dict) else {}
    vnext = settings.get('vnext')
    if isinstance(vnext, list) and vnext and isinstance(vnext[0], dict):
        addr = str(vnext[0].get('address') or '').strip()
        try:
            port = int(vnext[0].get('port') or 0)
        except (TypeError, ValueError):
            port = 0
        if addr and port > 0:
            return addr, port
    servers = settings.get('servers')
    if isinstance(servers, list) and servers and isinstance(servers[0], dict):
        addr = str(servers[0].get('address') or '').strip()
        try:
            port = int(servers[0].get('port') or 0)
        except (TypeError, ValueError):
            port = 0
        if addr and port > 0:
            return addr, port
    addr = str(settings.get('address') or '').strip()
    try:
        port = int(settings.get('port') or 0)
    except (TypeError, ValueError):
        port = 0
    if addr and port > 0:
        return addr, port
    return None


def _badge_for_name(
    cache: TextLinkHostCache | None,
    name: str,
    addr: str | None = None,
    port: int | None = None,
) -> str | None:
    if cache is None or not name or not _LOAD_RE.search(name):
        return None
    host = addr or '0.0.0.0'
    if ':' in host and not host.startswith('['):
        host = f'[{host}]'
    link = f'REDACTED_SUBSCRIPTION_URI{host}:{port or 1}#{quote(name, safe="")}'
    return cache.link_load_badge(link)


def _apply_host_load_config(cfg: dict, cache: TextLinkHostCache | None) -> dict:
    remarks = str(cfg.get('remarks') or '')
    tags = [
        str(ob.get('tag') or '')
        for ob in (cfg.get('outbounds') or [])
        if isinstance(ob, dict)
    ]
    if 'load' not in remarks.lower() and not any('load' in tag.lower() for tag in tags):
        return cfg
    out = copy.deepcopy(cfg)
    if _LOAD_RE.search(remarks):
        ep = _proxy_endpoint_of(out)
        badge = _badge_for_name(cache, remarks, *(ep or (None, None)))
        out['remarks'] = _clean_load_name(remarks, badge)
    for ob in out.get('outbounds') or []:
        if not isinstance(ob, dict):
            continue
        tag = str(ob.get('tag') or '')
        if not _LOAD_RE.search(tag):
            continue
        ep = _outbound_endpoint(ob)
        badge = _badge_for_name(cache, tag, *(ep or (None, None)))
        ob['tag'] = _clean_load_name(tag, badge)
    return out


def _proxy_endpoint_of(cfg: dict) -> tuple[str, int] | None:
    for ob in cfg.get('outbounds') or []:
        if not isinstance(ob, dict):
            continue
        if str(ob.get('protocol') or '').lower() in {'freedom', 'blackhole', 'dns'}:
            continue
        ep = _outbound_endpoint(ob)
        if ep:
            return ep
    return None


def apply_host_load_xray(configs: Any, cache: TextLinkHostCache | None) -> Any:
    """Та же подстановка [load], что у текстовых ключей, для remarks JSON-подписки."""
    was_list = isinstance(configs, list)
    if isinstance(configs, dict):
        items = [configs]
    elif isinstance(configs, list):
        items = [item for item in configs if isinstance(item, dict)]
    else:
        return configs
    out = [_apply_host_load_config(item, cache) for item in items]
    if not was_list and len(out) == 1:
        return out[0]
    return out


text_link_host_cache = TextLinkHostCache()
