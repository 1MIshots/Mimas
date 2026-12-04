"""Remnawave node load cache and outbound filtering for the balancer."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from copy import deepcopy
from typing import Any

import httpx

from xuiweb.remnawave_api import fetch_rw_nodes

logger = logging.getLogger(__name__)
DEFAULT_MAX_USERS_PER_GB = 50.0  # sync with admin default xray_balancer_max_users_per_gb
DEFAULT_MAX_USERS_PER_CPU = 80.0
DEFAULT_NODE_LOAD_THRESHOLD = 1.0  # sync with admin defaults xray_balancer_node_*


class NodeStatsSettings:
    def __init__(
        self,
        enabled: bool = False,
        max_users_per_gb: float = DEFAULT_MAX_USERS_PER_GB,
        max_users_per_cpu: float = DEFAULT_MAX_USERS_PER_CPU,
        node_load_threshold: float = DEFAULT_NODE_LOAD_THRESHOLD,
        interval_sec: int = 120,
    ) -> None:
        self.enabled = enabled
        self.max_users_per_gb = max_users_per_gb
        self.max_users_per_cpu = max_users_per_cpu
        self.node_load_threshold = node_load_threshold
        self.interval_sec = interval_sec


def _node_uuid(node: dict) -> str:
    return str(node.get('uuid') or node.get('id') or '').strip().lower()


def _first_host_node_uuid(host: dict) -> str:
    raw = host.get('nodes') or host.get('nodesUuids') or host.get('nodeUuids') or []
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        return ''
    for item in raw:
        uid = ''
        if isinstance(item, dict):
            uid = str(item.get('uuid') or item.get('id') or '').strip()
        else:
            uid = str(item or '').strip()
        if uid:
            return uid.lower()
    return ''


def _host_index_keys(host: dict) -> list[str]:
    keys: list[str] = []
    remark = str(host.get('remark') or '').strip()
    if remark:
        keys.append(remark)
        keys.append(remark.lower())
    inbound = host.get('inbound') or {}
    if isinstance(inbound, dict):
        in_tag = inbound.get('tag') or inbound.get('configProfileInboundTag')
        if in_tag:
            keys.append(str(in_tag))
    addr = str(host.get('address') or '').strip()
    port = host.get('port')
    if addr:
        keys.append(addr)
        if port is not None and str(port).strip() != '':
            keys.append(f'{addr}:{port}')
    return keys


def build_host_node_map(hosts: list | None) -> dict[str, str]:
    """Remark/tag outbound'а в JSON → UUID ноды Remnawave.

    В Xray JSON tag часто = remarks хоста (``🇩🇪 Germany-1``), а кэш node_stats
    ключуется именем ноды. Надёжная связь — ``host.nodes[]``.
    """
    mapping: dict[str, str] = {}
    for host in hosts or []:
        if not isinstance(host, dict):
            continue
        uid = _first_host_node_uuid(host)
        if not uid:
            continue
        for key in _host_index_keys(host):
            mapping[key] = uid
    return mapping


_AUTO_TRUE = frozenset({'TRUE', 'YES', 'ON', '1'})
_AUTO_FALSE = frozenset({'FALSE', 'NO', 'OFF', '0'})


def _host_tags_list(host: dict) -> list[str]:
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


def parse_host_stat_rules(tags: list[str] | None) -> dict[str, Any]:
    """Разбор тегов хоста: ``ONLINE:30``, ``AUTO:TRUE`` / ``AUTO:FALSE``."""
    auto: bool | None = None
    online_max: int | None = None
    for raw in tags or []:
        item = str(raw or '').strip().upper()
        if ':' not in item:
            continue
        key, _, val = item.partition(':')
        key, val = key.strip(), val.strip()
        if key == 'AUTO':
            if val in _AUTO_TRUE:
                auto = True
            elif val in _AUTO_FALSE:
                auto = False
        elif key == 'ONLINE':
            try:
                parsed = int(val)
            except (TypeError, ValueError):
                continue
            if parsed >= 0:
                online_max = parsed
    return {'auto': auto, 'online_max': online_max}


def build_host_stat_rules_map(hosts: list | None) -> dict[str, dict[str, Any]]:
    """Remark/адрес хоста → правила ``AUTO`` / ``ONLINE`` из тегов."""
    mapping: dict[str, dict[str, Any]] = {}
    for host in hosts or []:
        if not isinstance(host, dict):
            continue
        rules = parse_host_stat_rules(_host_tags_list(host))
        if rules.get('auto') is None and rules.get('online_max') is None:
            continue
        for key in _host_index_keys(host):
            mapping[key] = rules
    return mapping


def _lookup_candidates(outbound_tag: str, outbound: dict | None = None) -> list[str]:
    candidates: list[str] = []
    if outbound_tag:
        candidates.append(outbound_tag)
        candidates.append(outbound_tag.lower())
        suffix = re.match(r'^(.+)-\d+$', outbound_tag)
        if suffix:
            candidates.append(suffix.group(1))
            candidates.append(suffix.group(1).lower())
    candidates.extend(_outbound_addr_keys(outbound))
    return candidates


def lookup_host_stat_rules(
    rules_map: dict[str, dict[str, Any]] | None,
    outbound_tag: str,
    outbound: dict | None = None,
) -> dict[str, Any] | None:
    if not rules_map:
        return None
    for key in _lookup_candidates(outbound_tag, outbound):
        rules = rules_map.get(key)
        if rules:
            return rules
    return None


def _outbound_addr_keys(outbound: dict | None) -> list[str]:
    if not outbound:
        return []
    settings = outbound.get('settings') or {}
    keys: list[str] = []

    def _add(addr: Any, port: Any) -> None:
        addr_s = str(addr or '').strip()
        if not addr_s:
            return
        keys.append(addr_s)
        if port is not None and str(port).strip() != '':
            keys.append(f'{addr_s}:{port}')

    vnext = settings.get('vnext')
    if isinstance(vnext, list) and vnext and isinstance(vnext[0], dict):
        _add(vnext[0].get('address'), vnext[0].get('port'))
    _add(settings.get('address'), settings.get('port'))
    return keys


def parse_ram_gb(ram: Any) -> float | None:
    if ram is None:
        return None
    if isinstance(ram, (int, float)):
        val = float(ram)
        if val <= 0:
            return None
        return val / (1024 ** 3)
    if not isinstance(ram, str):
        return None
    match = re.match(r'([\d.]+)\s*(GB|MB|KB|B)', ram.strip(), re.I)
    if not match:
        return None
    val = float(match.group(1))
    if val <= 0:
        return None
    unit = match.group(2).upper()
    if unit == 'KB':
        return val / (1024 ** 2)
    if unit == 'B':
        return val / (1024 ** 3)
    if unit == 'MB':
        return val / 1024
    return val


def _escape_regex(text: str) -> str:
    return re.escape(text)


def _compute_load(
    users_online: int,
    total_ram_gb: float | None,
    cpu_count: int | None,
    *,
    max_users_per_gb: float,
    max_users_per_cpu: float,
) -> float | None:
    ram_load = None
    cpu_load = None
    if total_ram_gb is not None and total_ram_gb > 0:
        ram_load = users_online / total_ram_gb
    if cpu_count is not None and cpu_count > 0:
        cpu_load = users_online / cpu_count

    if ram_load is not None and cpu_load is not None:
        return round(max(ram_load / max_users_per_gb, cpu_load / max_users_per_cpu) * 100) / 100
    if ram_load is not None:
        return round((ram_load / max_users_per_gb) * 100) / 100
    if cpu_load is not None:
        return round((cpu_load / max_users_per_cpu) * 100) / 100
    return None


class NodeStatsCache:
    def __init__(self) -> None:
        self._cache: dict[str, dict] = {}
        self._last_refresh_at: float | None = None
        self._lock = asyncio.Lock()

    @property
    def last_refresh_at(self) -> float | None:
        return self._last_refresh_at

    def is_ready(self) -> bool:
        return bool(self._cache)

    async def refresh(
        self,
        *,
        rw_base_url: str,
        rw_token: str | None,
        http_client: httpx.AsyncClient | None,
        settings: NodeStatsSettings,
    ) -> None:
        if not rw_base_url or not rw_token:
            logger.warning('[node-stats] пропуск: нет Remnawave URL или API token')
            return

        try:
            nodes = await fetch_rw_nodes(rw_base_url, rw_token)
            if not isinstance(nodes, list):
                return
        except Exception as exc:
            logger.warning('[node-stats] fetch failed: %s', exc)
            return

        new_cache: dict[str, dict] = {}
        for node in nodes:
            name = str(node.get('name') or '').strip()
            uid = _node_uuid(node)
            if not name and not uid:
                continue
            users_online = int(
                node.get('usersOnline')
                or node.get('users_online')
                or node.get('connected_users')
                or 0
            )
            sys = node.get('system') or {}
            sys_info = sys.get('info') or sys
            total_ram_gb = parse_ram_gb(
                sys_info.get('memoryTotal')
                or sys_info.get('totalRam')
                or node.get('totalRam')
                or node.get('total_ram')
            )
            cpu_raw = (
                sys_info.get('cpuCount')
                or sys.get('cpuCount')
                or node.get('cpuCount')
                or node.get('cpu_count')
            )
            try:
                cpu_count = int(cpu_raw) if cpu_raw is not None and int(cpu_raw) > 0 else None
            except (TypeError, ValueError):
                cpu_count = None

            load = _compute_load(
                users_online,
                total_ram_gb,
                cpu_count,
                max_users_per_gb=settings.max_users_per_gb,
                max_users_per_cpu=settings.max_users_per_cpu,
            )
            is_connected = bool(node.get('isConnected') if node.get('isConnected') is not None else node.get('is_connected'))
            is_disabled = bool(node.get('isDisabled') if node.get('isDisabled') is not None else node.get('is_disabled'))
            stats = {
                'uuid': uid,
                'name': name,
                'usersOnline': users_online,
                'totalRamGb': total_ram_gb,
                'cpuCount': cpu_count,
                'load': load,
                'isConnected': is_connected,
                'isDisabled': is_disabled,
            }
            if name:
                new_cache[name] = stats
            if uid:
                new_cache[f'uuid:{uid}'] = stats
            profile = node.get('configProfile') or node.get('config_profile') or {}
            for inb in profile.get('activeInbounds') or profile.get('active_inbounds') or []:
                tag = inb.get('tag')
                if tag and tag != name:
                    new_cache[tag] = deepcopy(stats)

        async with self._lock:
            self._cache = new_cache
            self._last_refresh_at = time.time()

        logger.info(
            '[node-stats] обновлено %s записей (пороги: %s u/GB, %s u/CPU, load<=%s)',
            len(new_cache),
            settings.max_users_per_gb,
            settings.max_users_per_cpu,
            settings.node_load_threshold,
        )

    def _stats_by_uuid(self, uid: str | None) -> dict | None:
        if not uid:
            return None
        return self._cache.get(f'uuid:{uid.lower()}')

    def get_node_stats(
        self,
        outbound_tag: str,
        host_node_map: dict[str, str] | None = None,
        outbound: dict | None = None,
    ) -> dict | None:
        if not self._cache:
            return None
        if host_node_map:
            for key in _lookup_candidates(outbound_tag, outbound):
                by_uuid = self._stats_by_uuid(host_node_map.get(key))
                if by_uuid:
                    return by_uuid
        if not outbound_tag:
            return None
        if outbound_tag in self._cache:
            return self._cache[outbound_tag]

        tag_lower = outbound_tag.lower()
        for node_name, stats in self._cache.items():
            if str(node_name).startswith('uuid:'):
                continue
            if node_name.lower() == tag_lower:
                return stats

        best_boundary = None
        best_boundary_len = 0
        best_substr = None
        best_substr_len = 0
        for node_name, stats in self._cache.items():
            if str(node_name).startswith('uuid:'):
                continue
            name_l = node_name.lower()
            if len(name_l) < 3 or name_l not in tag_lower:
                continue
            pattern = rf'(?:^|[^a-z0-9]){_escape_regex(name_l)}(?:$|[^a-z0-9])'
            if re.search(pattern, tag_lower) and len(name_l) > best_boundary_len:
                best_boundary = stats
                best_boundary_len = len(name_l)
            elif len(name_l) > best_substr_len:
                best_substr = stats
                best_substr_len = len(name_l)
        return best_boundary or best_substr

    def filter_and_sort_by_load(
        self,
        outbounds: list[dict],
        *,
        node_load_threshold: float = DEFAULT_NODE_LOAD_THRESHOLD,
        host_node_map: dict[str, str] | None = None,
    ) -> list[dict]:
        if not self._cache:
            return outbounds

        with_stats = []
        for ob in outbounds:
            stats = self.get_node_stats(ob.get('tag', ''), host_node_map, outbound=ob)
            load = stats.get('load') if stats and stats.get('load') is not None else 0.5
            with_stats.append({'ob': ob, 'stats': stats, 'load': load})

        filtered = []
        for item in with_stats:
            stats = item['stats']
            if not stats:
                filtered.append(item)
                continue
            if not stats.get('isConnected') or stats.get('isDisabled'):
                continue
            load = stats.get('load')
            if load is not None and load > node_load_threshold:
                continue
            filtered.append(item)

        if not filtered:
            connected = [
                item for item in with_stats
                if not item['stats'] or (item['stats'].get('isConnected') and not item['stats'].get('isDisabled'))
            ]
            if not connected:
                return outbounds
            connected.sort(key=lambda x: x['load'])
            return [x['ob'] for x in connected]

        before = len(outbounds)
        filtered.sort(key=lambda x: x['load'])
        result = [x['ob'] for x in filtered]
        if len(result) < before:
            logger.info('[node-stats] отфильтровано: %s → %s серверов', before, len(result))
        return result

    def online_users_for(
        self,
        outbound: dict,
        host_node_map: dict[str, str] | None = None,
    ) -> int | None:
        stats = self.get_node_stats(outbound.get('tag', ''), host_node_map, outbound=outbound)
        if not stats:
            return None
        raw = stats.get('usersOnline')
        if raw is None:
            return None
        try:
            return int(raw)
        except (TypeError, ValueError):
            return None


def filter_auto_pool_by_host_rules(
    outbounds: list[dict],
    *,
    cache: NodeStatsCache | None,
    host_node_map: dict[str, str] | None,
    rules_map: dict[str, dict[str, Any]] | None,
) -> list[dict]:
    """Убрать из AUTO/LTE AUTO по тегам хоста: AUTO:FALSE и ONLINE:N.

    Страновые группы не трогает. Нет метрик — ONLINE не режет.
    """
    if not rules_map:
        return outbounds
    kept: list[dict] = []
    dropped_auto = 0
    dropped_online = 0
    for ob in outbounds:
        rules = lookup_host_stat_rules(rules_map, ob.get('tag', ''), ob)
        if rules and rules.get('auto') is False:
            dropped_auto += 1
            continue
        online_max = rules.get('online_max') if rules else None
        if online_max is not None and cache is not None and cache.is_ready():
            online = cache.online_users_for(ob, host_node_map)
            if online is not None and online > online_max:
                dropped_online += 1
                continue
        kept.append(ob)
    if dropped_auto or dropped_online:
        logger.info(
            '[node-stats] теги хостов: AUTO:FALSE −%s, ONLINE −%s → %s в AUTO',
            dropped_auto, dropped_online, len(kept),
        )
    return kept


node_stats_cache = NodeStatsCache()
