import asyncio
import httpx
import json
import re
import uuid
from datetime import date, datetime, timezone
from typing import Optional

from quart import Blueprint, render_template, request, jsonify, redirect, url_for, flash, session
from loguru import logger
from app_config import app_conf
from config import SETTING_ENV_LOCKED_KEYS
from remnawave_manager import normalize_remnawave_node_uuid, remnawave_manager_instance

_SQUAD_UUID_SETTING_KEYS = frozenset({
    'remnawave_default_internal_squad_uuid',
    'remnawave_trial_internal_squad_uuid',
    'remnawave_traffic_exhausted_squad_uuid',
})


def _normalize_squad_uuid_csv(raw: str) -> str:
    """Несколько UUID через запятую, без дублей и мусора."""
    from uuid import UUID

    seen = set()
    out = []
    for part in re.split(r'[,;\s]+', (raw or '').strip()):
        if not part:
            continue
        try:
            uid = str(UUID(part))
        except ValueError:
            continue
        if uid in seen:
            continue
        seen.add(uid)
        out.append(uid)
    return ','.join(out)

# Настройки, перенесённые из «Основные» → «Remnawave → Настройки»
_REMNAWAVE_TOGGLE_KEYS = frozenset({
    'remnawave_enabled',
    'traffic_renewal_enabled',
    'sub_link_dedup_enabled',
    'sub_link_dedup_json',
    'remnawave_webhook_enabled',
    'remnawave_no_limit_plus_on_trial',
    'remnawave_health_check_enabled',
    'xray_json_enabled',
    'xray_json_client_happ',
    'xray_json_client_incy',
    'xray_json_client_v2raytun',
    'xray_balancer_enabled',
    'xray_balancer_node_stats_enabled',
    'xray_balancer_routing_enabled',
})
_REMNAWAVE_VALUE_KEYS = frozenset({
    'remnawave_base_url',
    'remnawave_api_token',
    'remnawave_default_internal_squad_uuid',
    'remnawave_trial_internal_squad_uuid',
    'remnawave_default_traffic_limit_gb',
    'remnawave_webhook_secret',
    'remnawave_traffic_exhausted_squad_uuid',
    'xray_json_client_mode',
    'xray_json_client_ua_rules',
    'xray_balancer_max_users_per_gb',
    'xray_balancer_max_users_per_cpu',
    'xray_balancer_node_load_threshold',
    'xray_balancer_node_stats_interval_sec',
    'xray_balancer_routing_config',
    'xray_balancer_strategy',
    'xray_balancer_mode',
    'xray_balancer_auto_group_name',
    'xray_balancer_lte_auto_group_name',
    'xray_balancer_lte_auto_under_host',
    'xray_balancer_lte_triggers',
    'xray_balancer_auto_exclude',
    'xray_balancer_probe_url',
    'xray_balancer_probe_interval',
    'xray_balancer_probe_sampling',
    'xray_balancer_probe_timeout',
    'xray_balancer_tolerance',
    'xray_balancer_tolerance_fallback',
    'xray_balancer_load_expected',
    'xray_balancer_main_lte_baseline_ms',
    'xray_balancer_single_baseline_ms',
    'xray_balancer_lte_baseline_ms',
    'xray_balancer_lte_plus_baseline_ms',
    'xray_balancer_lte_minus_baseline_ms',
    'xray_balancer_dns_servers',
    'xray_balancer_dns_query_strategy',
    'xray_balancer_domain_strategy',
    'sub_link_dedup_mode',
    'sub_link_dedup_online_threshold',
    'sub_link_dedup_online_interval_sec',
    'routadmin_client_id',
})


# Дата продления во внутреннем имени ноды: «🇵🇱 Poland [19.06.2026]»
_RENEWAL_DATE_IN_NAME_RE = re.compile(r'\[(\d{2})\.(\d{2})\.(\d{4})\]')
_RENEWAL_SOON_DAYS = 5


def _parse_renewal_date_from_node_name(name: Optional[str]) -> Optional[date]:
    """Извлекает последнюю дату [DD.MM.YYYY] из имени ноды."""
    if not name:
        return None
    matches = list(_RENEWAL_DATE_IN_NAME_RE.finditer(str(name)))
    if not matches:
        return None
    m = matches[-1]
    try:
        return date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
    except ValueError:
        return None


def _enrich_node_renewal(node: dict) -> None:
    """Добавляет renewal_* поля для сортировки и подсветки карточки."""
    renewal = _parse_renewal_date_from_node_name(node.get('name'))
    if renewal is None:
        node['renewal_date'] = None
        node['renewal_days_left'] = None
        node['renewal_soon'] = False
        node['renewal_overdue'] = False
        return
    today = datetime.now(timezone.utc).date()
    days_left = (renewal - today).days
    node['renewal_date'] = renewal.isoformat()
    node['renewal_days_left'] = days_left
    node['renewal_soon'] = 0 <= days_left <= _RENEWAL_SOON_DAYS
    node['renewal_overdue'] = days_left < 0


def _sort_nodes_by_renewal(nodes: list) -> list:
    """Сначала ноды с датой продления (ближайшие сверху), без даты — внизу по имени."""
    for n in nodes:
        _enrich_node_renewal(n)

    def _key(n: dict) -> tuple:
        rd = n.get('renewal_date')
        if rd:
            return (0, rd, (n.get('name') or '').lower())
        return (1, '', (n.get('name') or '').lower())

    return sorted(nodes, key=_key)


def _apply_renewal_date_to_node_name(name: Optional[str], renewal: date) -> str:
    """Подставляет или заменяет [DD.MM.YYYY] во внутреннем имени ноды."""
    block = f'[{renewal.strftime("%d.%m.%Y")}]'
    base = (name or '').strip()
    matches = list(_RENEWAL_DATE_IN_NAME_RE.finditer(base))
    if matches:
        m = matches[-1]
        return base[:m.start()] + block + base[m.end():]
    if not base:
        return block
    return f'{base} {block}'


def _renewal_fields_from_name(name: str) -> dict:
    """Словарь renewal_* для JSON-ответа после смены даты."""
    stub = {'name': name}
    _enrich_node_renewal(stub)
    return {
        'name': name,
        'renewal_date': stub.get('renewal_date'),
        'renewal_days_left': stub.get('renewal_days_left'),
        'renewal_soon': stub.get('renewal_soon'),
        'renewal_overdue': stub.get('renewal_overdue'),
    }


def _merge_infra_providers(catalog: Optional[list], nodes: Optional[list]) -> list:
    """Каталог Remnawave + провайдеры, уже привязанные к нодам."""
    by_uuid = {}
    for p in catalog or []:
        if not isinstance(p, dict):
            continue
        uid = str(p.get('uuid') or '')
        if not uid:
            continue
        by_uuid[uid] = {
            'uuid': uid,
            'name': p.get('name') or '',
            'favicon_link': p.get('favicon_link') or '',
            'login_url': p.get('login_url') or '',
        }
    for n in nodes or []:
        p = n.get('provider') if isinstance(n, dict) else None
        if not isinstance(p, dict):
            continue
        uid = str(p.get('uuid') or n.get('provider_uuid') or '')
        if not uid or uid in by_uuid:
            continue
        by_uuid[uid] = {
            'uuid': uid,
            'name': p.get('name') or '',
            'favicon_link': p.get('favicon_link') or '',
            'login_url': p.get('login_url') or '',
        }
    return sorted(by_uuid.values(), key=lambda x: (x.get('name') or '').lower())


async def _load_infra_providers(mgr, nodes: Optional[list]) -> list:
    catalog = []
    try:
        catalog = await mgr.get_infra_providers() or []
    except Exception as e:
        logger.warning(f"[REMNAWAVE] каталог провайдеров: {type(e).__name__}: {e}")
    return _merge_infra_providers(catalog, nodes)


_REMNAWAVE_NODE_NAME_MAX_LEN = 30
_NODE_SOCKS_RE = re.compile(
    r'^socks5://(?:[^:@/\s]+(?::[^@/\s]*)?@)?[^:@/\s]+:\d{1,5}$'
)


def _host_node_ids(host: dict) -> list[str]:
    ids = []
    for item in host.get('nodes') or []:
        if isinstance(item, dict):
            item = item.get('uuid') or item.get('nodeUuid') or item.get('node_uuid') or ''
        text = str(item or '').strip().lower()
        if text:
            ids.append(text)
    return ids


def _hosts_bound_to_node(hosts, node_uuid: str) -> list[dict]:
    needle = str(node_uuid or '').strip().lower()
    if not needle:
        return []
    bound = []
    for host in hosts or []:
        if not isinstance(host, dict):
            continue
        if needle in _host_node_ids(host):
            bound.append(host)
    return bound

DEFAULT_RW_PROFILE_CONFIG = {
    'log': {'loglevel': 'none'},
    'inbounds': [],
    'outbounds': [
        {'tag': 'DIRECT', 'protocol': 'freedom'},
        {'tag': 'BLOCK', 'protocol': 'blackhole'},
    ],
    'routing': {
        'domainStrategy': 'AsIs',
        'rules': [
            {'ip': ['geoip:private'], 'outboundTag': 'BLOCK'},
            {'domain': ['geosite:private'], 'outboundTag': 'BLOCK'},
            {'protocol': ['bittorrent'], 'outboundTag': 'BLOCK'},
        ],
    },
}


def _aggregate_node_stats(merged_nodes: list) -> dict:
    """Считает агрегаты по уже объединённому списку нод.

    Возвращает:
      total_nodes, online_nodes, disabled_nodes — счётчики
      total_users — суммарно подключённых юзеров на всех нодах
      total_upload_bps, total_download_bps — текущая скорость по всем нодам в bits/sec
      total_bandwidth_bps — TX+RX
    """
    total_nodes = len(merged_nodes)
    online_nodes = 0
    disabled_nodes = 0
    total_users = 0
    total_up_bytes = 0  # bytes/sec
    total_dn_bytes = 0
    metrics_in_up = 0.0
    metrics_in_dn = 0.0
    iface_rx_total = 0.0
    iface_tx_total = 0.0
    for n in merged_nodes:
        if n.get('is_disabled'):
            disabled_nodes += 1
        if n.get('is_connected'):
            online_nodes += 1
        cu = n.get('connected_users')
        if cu is None:
            cu = n.get('users_online')
        try:
            total_users += int(cu or 0)
        except (TypeError, ValueError):
            pass
        try:
            total_up_bytes += float(n.get('network_upload') or 0)
        except (TypeError, ValueError):
            pass
        try:
            total_dn_bytes += float(n.get('network_download') or 0)
        except (TypeError, ValueError):
            pass
        try:
            metrics_in_up += float(n.get('metrics_inbound_upload_bytes') or 0)
            metrics_in_dn += float(n.get('metrics_inbound_download_bytes') or 0)
        except (TypeError, ValueError):
            pass
        try:
            iface_rx_total += float(n.get('interface_rx_total') or 0)
            iface_tx_total += float(n.get('interface_tx_total') or 0)
        except (TypeError, ValueError):
            pass
    return {
        'total_nodes': total_nodes,
        'online_nodes': online_nodes,
        'disabled_nodes': disabled_nodes,
        'total_users': total_users,
        'total_upload_bps': total_up_bytes * 8,
        'total_download_bps': total_dn_bytes * 8,
        'total_bandwidth_bps': (total_up_bytes + total_dn_bytes) * 8,
        'metrics_inbound_upload_bytes': metrics_in_up,
        'metrics_inbound_download_bytes': metrics_in_dn,
        'interface_rx_total': iface_rx_total,
        'interface_tx_total': iface_tx_total,
        'interface_total_bytes': iface_rx_total + iface_tx_total,
    }


def _format_uptime(val):
    """Форматирует uptime: секунды (int/str) -> 'Xd Xч' или 'Xч'."""
    if val is None:
        return ''
    try:
        sec = int(float(val))
    except (ValueError, TypeError):
        return str(val) if val else ''
    if sec < 60:
        return f'{sec}с'
    if sec < 3600:
        return f'{sec // 60}м'
    hours = sec / 3600
    if hours < 24:
        return f'{hours:.1f}ч'
    days = int(sec // 86400)
    hrs = int((sec % 86400) // 3600)
    if hrs:
        return f'{days}д {hrs}ч'
    return f'{days}д'


def _apply_realtime_speed_to_merged_nodes(merged_nodes: list, speed_by_uuid: dict) -> None:
    """Подмешивает ``network_upload`` / ``network_download`` (байт/с) с realtime API."""
    if not speed_by_uuid or not merged_nodes:
        return

    norm_speeds = {normalize_remnawave_node_uuid(k): v for k, v in speed_by_uuid.items()}
    for mn in merged_nodes:
        uid = normalize_remnawave_node_uuid(mn.get('uuid'))
        sp = norm_speeds.get(uid)
        if not sp:
            continue
        mn['network_upload'] = float(sp.get('network_upload') or 0)
        mn['network_download'] = float(sp.get('network_download') or 0)


# ip-control отдаёт весь кэш нод, включая адреса суточной давности,
# поэтому активными считаем только сессии за это окно.
USER_IPS_ACTIVE_WINDOW_SEC = 600


def _filter_fresh_node_ips(nodes: list, window_sec: int = USER_IPS_ACTIVE_WINDOW_SEC) -> list:
    """Оставляет IP, замеченные за последние ``window_sec`` секунд.

    Записи без разбираемой метки времени сохраняем: судить об их свежести
    нельзя, а молча терять данные при смене формата ответа API не стоит.
    """
    from web_admin.core.ip_control_scanner import parse_last_seen_utc

    cutoff = datetime.now(timezone.utc).timestamp() - window_sec
    fresh_nodes = []
    for node in (nodes or []):
        fresh_ips = []
        for item in (node.get('ips') or []):
            seen_dt = parse_last_seen_utc(item.get('last_seen'))
            if seen_dt is not None and seen_dt.timestamp() < cutoff:
                continue
            fresh_ips.append(item)
        if fresh_ips:
            fresh_nodes.append({**node, 'ips': fresh_ips})
    return fresh_nodes


def _routing_text_to_list(text: str | None) -> list[str]:
    return [line.strip() for line in (text or '').splitlines() if line.strip()]


def _routing_list_to_text(items) -> str:
    if not items:
        return ''
    if isinstance(items, str):
        return items
    return '\n'.join(str(x) for x in items if str(x).strip())


def _default_routing_config() -> dict:
    return {
        'route_order': 'block-proxy-direct',
        'udp_block_quic': True,
        'block_sites': [],
        'block_ip': [],
        'proxy_sites': [],
        'proxy_ip': [],
        'direct_sites': [],
        'direct_ip': [],
        'domain_strategy': 'IPIfNonMatch',
    }


def _routing_settings_to_display(settings) -> dict:
    return {
        'route_order': settings.route_order,
        'udp_block_quic': settings.udp_block_quic,
        'block_sites': list(settings.block_sites),
        'block_ip': list(settings.block_ip),
        'proxy_sites': list(settings.proxy_sites),
        'proxy_ip': list(settings.proxy_ip),
        'direct_sites': list(settings.direct_sites),
        'direct_ip': list(settings.direct_ip),
        'domain_strategy': settings.domain_strategy,
    }


def _parse_routing_config_display(raw: str | None) -> dict:
    from xuiweb.balancer.routing import parse_routing_pair

    wifi, lte, migrated = parse_routing_pair(raw)
    cfg = _routing_settings_to_display(wifi)
    cfg['lte'] = _routing_settings_to_display(lte)
    cfg['_migrated_lte'] = migrated
    return cfg


def _routing_slice_from_form(form, *, prefix: str) -> dict:
    if prefix == 'lte':
        order_key = 'xray_balancer_lte_route_order'
        quic_key = 'xray_balancer_lte_udp_block_quic'
        block = 'xray_balancer_lte_routing_block'
        block_ip = 'xray_balancer_lte_routing_block_ip'
        proxy = 'xray_balancer_lte_routing_proxy'
        proxy_ip = 'xray_balancer_lte_routing_proxy_ip'
        direct = 'xray_balancer_lte_routing_direct'
        direct_ip = 'xray_balancer_lte_routing_direct_ip'
    else:
        order_key = 'xray_balancer_route_order'
        quic_key = 'xray_balancer_udp_block_quic'
        block = 'xray_balancer_routing_block'
        block_ip = 'xray_balancer_routing_block_ip'
        proxy = 'xray_balancer_routing_proxy'
        proxy_ip = 'xray_balancer_routing_proxy_ip'
        direct = 'xray_balancer_routing_direct'
        direct_ip = 'xray_balancer_routing_direct_ip'
    return {
        'route_order': (form.get(order_key) or 'block-proxy-direct').strip(),
        'udp_block_quic': quic_key in form,
        'block_sites': _routing_text_to_list(form.get(block)),
        'block_ip': _routing_text_to_list(form.get(block_ip)),
        'proxy_sites': _routing_text_to_list(form.get(proxy)),
        'proxy_ip': _routing_text_to_list(form.get(proxy_ip)),
        'direct_sites': _routing_text_to_list(form.get(direct)),
        'direct_ip': _routing_text_to_list(form.get(direct_ip)),
    }


def _build_routing_config_json(form) -> str:
    payload = _routing_slice_from_form(form, prefix='wifi')
    payload['enabled'] = 'xray_balancer_routing_enabled' in form
    payload['domain_strategy'] = (form.get('xray_balancer_domain_strategy') or 'IPIfNonMatch').strip()
    if any(k.startswith('xray_balancer_lte_') for k in form.keys()):
        payload['lte'] = _routing_slice_from_form(form, prefix='lte')
    else:
        payload['lte'] = {
            'route_order': payload['route_order'],
            'udp_block_quic': payload['udp_block_quic'],
            'block_sites': list(payload['block_sites']),
            'block_ip': list(payload['block_ip']),
            'proxy_sites': list(payload['proxy_sites']),
            'proxy_ip': list(payload['proxy_ip']),
            'direct_sites': list(payload['direct_sites']),
            'direct_ip': list(payload['direct_ip']),
        }
    return json.dumps(payload, ensure_ascii=False)


async def _upsert_setting(key: str, value: str) -> None:
    from web_admin.async_db import async_execute_db

    await async_execute_db(
        'INSERT INTO settings (key, value, description) VALUES (?, ?, ?) '
        'ON CONFLICT(key) DO UPDATE SET value = excluded.value',
        (key, value, key),
    )


_WILDCARD_CERTS_KEY = 'rw_wildcard_certs'
_WILDCARD_DOMAIN_RE = re.compile(
    r'^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$'
)


def _normalize_wildcard_domain(raw: str) -> str:
    text = str(raw or '').strip().lower()
    if text.startswith('*.'):
        text = text[2:]
    text = text.split('/')[0].split(':')[0].strip('.')
    if not text or len(text) > 253 or not _WILDCARD_DOMAIN_RE.match(text):
        raise ValueError('Укажите домен, например example.com')
    return text


def _wildcard_pem(raw: str, kind: str) -> str:
    text = str(raw or '').replace('\r\n', '\n').strip()
    if len(text) > 120000:
        raise ValueError('Слишком длинное содержимое')
    if kind == 'certificate' and 'BEGIN CERTIFICATE' not in text:
        raise ValueError('В сертификате нет BEGIN CERTIFICATE')
    if kind == 'key' and 'PRIVATE KEY' not in text:
        raise ValueError('В ключе нет PRIVATE KEY')
    return text


async def _load_wildcard_certs() -> list:
    from web_admin.async_db import async_query_db

    row = await async_query_db(
        'SELECT value FROM settings WHERE key = ?',
        (_WILDCARD_CERTS_KEY,),
        one=True,
    )
    raw = (row or {}).get('value') if isinstance(row, dict) else None
    try:
        data = json.loads(raw or '[]')
    except (TypeError, json.JSONDecodeError):
        return []
    if not isinstance(data, list):
        return []
    out = []
    for item in data:
        if not isinstance(item, dict):
            continue
        domain = str(item.get('domain') or '').strip()
        certificate = str(item.get('certificate') or '')
        key = str(item.get('key') or '')
        cid = str(item.get('id') or '').strip()
        if domain and certificate and key and cid:
            hist = item.get('hist')
            out.append({
                'id': cid,
                'domain': domain,
                'certificate': certificate,
                'key': key,
                'hist': [str(h) for h in hist if isinstance(h, str)][-6:] if isinstance(hist, list) else [],
            })
    return out


async def _save_wildcard_certs(items: list) -> None:
    await _upsert_setting(_WILDCARD_CERTS_KEY, json.dumps(items, ensure_ascii=False))


def _pem_norm(raw) -> str:
    lines = raw if isinstance(raw, list) else str(raw or '').splitlines()
    return '\n'.join(s for s in (str(x).strip() for x in lines) if s)


def _pem_hash(raw) -> str:
    import hashlib

    text = _pem_norm(raw)
    return hashlib.sha256(text.encode('utf-8')).hexdigest() if text else ''


def _cert_pem_info(pem) -> dict:
    """Срок и SAN сертификата; пустой dict, если cryptography недоступна или PEM битый."""
    try:
        from cryptography import x509
        from cryptography.x509.oid import ExtensionOID
    except ImportError:
        return {}
    try:
        cert = x509.load_pem_x509_certificate(_pem_norm(pem).encode('utf-8'))
    except Exception:
        return {}
    names = []
    try:
        ext = cert.extensions.get_extension_for_oid(ExtensionOID.SUBJECT_ALTERNATIVE_NAME)
        names = [str(n).lower() for n in ext.value.get_values_for_type(x509.DNSName)]
    except Exception:
        pass
    not_after = getattr(cert, 'not_valid_after_utc', None) or cert.not_valid_after.replace(tzinfo=timezone.utc)
    return {'not_after': not_after.isoformat(), 'names': names}


def _wildcard_public(item: dict) -> dict:
    info = _cert_pem_info(item.get('certificate'))
    out = {k: item[k] for k in ('id', 'domain', 'certificate', 'key')}
    out['not_after'] = info.get('not_after')
    out['names'] = info.get('names') or []
    return out


def _wildcard_covers(domain: str, host: str) -> bool:
    host = str(host or '').strip().lower().rstrip('.')
    if not host.endswith('.' + domain):
        return False
    return '.' not in host[: -len(domain) - 1]


def _wildcard_cert_match(cert: dict, item: dict, server_name: str):
    """Почему инлайн-сертификат инбаунда относится к записи библиотеки: content / san / sni / None."""
    if not isinstance(cert, dict) or not (_pem_norm(cert.get('certificate')) or _pem_norm(cert.get('key'))):
        return None
    known = {_pem_hash(item['certificate']), _pem_hash(item['key']), *item.get('hist', [])}
    known.discard('')
    if _pem_hash(cert.get('certificate')) in known or _pem_hash(cert.get('key')) in known:
        return 'content'
    domain = item['domain']
    if ('*.' + domain) in (_cert_pem_info(cert.get('certificate')).get('names') or []):
        return 'san'
    if _wildcard_covers(domain, server_name):
        return 'sni'
    return None


def _pem_like(old, text: str):
    lines = [s.strip() for s in text.splitlines() if s.strip()]
    return lines if isinstance(old, list) else '\n'.join(lines)


def _wildcard_scan_config(config, item: dict, apply: bool = False) -> list:
    """Инбаунды профиля с этим сертификатом. apply=True — подменяет содержимое на актуальное."""
    hits = []
    if not isinstance(config, dict):
        return hits
    cur_cert, cur_key = _pem_norm(item['certificate']), _pem_norm(item['key'])
    for inbound in config.get('inbounds') or []:
        if not isinstance(inbound, dict):
            continue
        tls = (inbound.get('streamSettings') or {}).get('tlsSettings')
        if not isinstance(tls, dict) or not isinstance(tls.get('certificates'), list):
            continue
        for cert in tls['certificates']:
            reason = _wildcard_cert_match(cert, item, tls.get('serverName'))
            if not reason:
                continue
            same = _pem_norm(cert.get('certificate')) == cur_cert and _pem_norm(cert.get('key')) == cur_key
            hits.append({'tag': str(inbound.get('tag') or ''), 'reason': reason, 'same': same})
            if apply and not same:
                cert['certificate'] = _pem_like(cert.get('certificate'), item['certificate'])
                cert['key'] = _pem_like(cert.get('key'), item['key'])
                cert.pop('certificateFile', None)
                cert.pop('keyFile', None)
    return hits


def _inbound_port_from_config(config, tag: str):
    if not isinstance(config, dict) or not tag:
        return None
    for inbound in config.get('inbounds') or []:
        if not isinstance(inbound, dict) or str(inbound.get('tag') or '') != tag:
            continue
        try:
            port = int(inbound.get('port'))
        except (TypeError, ValueError):
            return None
        return port if 1 <= port <= 65535 else None
    return None


def _profiles_for_host_editor(profiles) -> list:
    out = []
    for profile in profiles or []:
        inbounds = []
        for inbound in (profile.get('inbounds_meta') or []):
            port = inbound.get('port')
            try:
                port = int(port) if port is not None and str(port).strip() != '' else None
            except (TypeError, ValueError):
                port = None
            if port is not None and (port < 1 or port > 65535):
                port = None
            if port is None:
                port = _inbound_port_from_config(profile.get('config'), inbound.get('tag') or '')
            inbounds.append({
                'uuid': inbound.get('uuid') or '',
                'tag': inbound.get('tag') or '',
                'type': inbound.get('type') or '',
                'network': inbound.get('network') or '',
                'security': inbound.get('security') or '',
                'port': port,
            })
        out.append({
            'uuid': profile.get('uuid') or '',
            'name': profile.get('name') or '—',
            'inbounds': inbounds,
        })
    out.sort(key=lambda item: (item.get('name') or '').lower())
    return out


def _nodes_for_host_editor(nodes) -> list:
    out = []
    for node in nodes or []:
        code = str(node.get('country_code') or node.get('countryCode') or '').strip().upper()
        out.append({
            'uuid': str(node.get('uuid') or ''),
            'name': node.get('name') or '—',
            'address': (node.get('address') or '').strip(),
            'country_code': code[:2],
        })
    out.sort(key=lambda item: (item.get('name') or '').lower())
    return [item for item in out if item['uuid']]


async def _hosts_squad_groups(squads) -> list:
    """Группы сквадов из настроек: продление, триал, исчерпание трафика. У каждой свои инбаунды."""
    names = {str(item.get('uuid')): (item.get('name') or '—') for item in (squads or []) if item.get('uuid')}
    specs = (
        ('renew', 'Сквад при продлении', 'remnawave_default_internal_squad_uuid'),
        ('trial', 'Триал сквад при регистрации', 'remnawave_trial_internal_squad_uuid'),
        ('traffic', 'Squad при исчерпании трафика', 'remnawave_traffic_exhausted_squad_uuid'),
    )
    await app_conf.load_settings()

    async def one(uid: str) -> dict:
        name = names.get(uid) or '—'
        inbound_uuids = []
        try:
            detail = await remnawave_manager_instance.get_internal_squad_detail(uid)
            if detail:
                name = detail.get('name') or name
                inbound_uuids = [
                    str(ib.get('uuid'))
                    for ib in (detail.get('inbounds') or [])
                    if isinstance(ib, dict) and ib.get('uuid')
                ]
        except Exception as e:
            logger.warning(f'[REMNAWAVE] squad {uid} for hosts filter: {type(e).__name__}: {e}')
        return {'uuid': uid, 'name': name, 'inboundUuids': inbound_uuids}

    groups = []
    for gid, label, key in specs:
        seen = []
        known = set()
        for part in re.split(r'[,;\s]+', str(app_conf.get(key) or '')):
            part = part.strip()
            if part and part not in known:
                known.add(part)
                seen.append(part)
        details = list(await asyncio.gather(*(one(uid) for uid in seen))) if seen else []
        groups.append({'id': gid, 'label': label, 'squads': details})
    return groups


DEFAULT_XRAY_JSON_TEMPLATE = {
    'dns': {
        'servers': ['1.1.1.1', '1.0.0.1'],
        'queryStrategy': 'UseIP',
    },
    'routing': {
        'rules': [
            {
                'type': 'field',
                'protocol': ['bittorrent'],
                'outboundTag': 'direct',
            },
        ],
        'domainMatcher': 'hybrid',
        'domainStrategy': 'IPIfNonMatch',
    },
    'inbounds': [
        {
            'tag': 'socks',
            'port': 10808,
            'listen': 'REDACTED_CONFIG_VALUE',
            'protocol': 'socks',
            'settings': {'udp': True, 'auth': 'noauth'},
            'sniffing': {
                'enabled': True,
                'routeOnly': False,
                'destOverride': ['http', 'tls', 'quic'],
            },
        },
        {
            'tag': 'http',
            'port': 10809,
            'listen': 'REDACTED_CONFIG_VALUE',
            'protocol': 'http',
            'settings': {'allowTransparent': False},
            'sniffing': {
                'enabled': True,
                'routeOnly': False,
                'destOverride': ['http', 'tls', 'quic'],
            },
        },
    ],
    'outbounds': [
        {'tag': 'direct', 'protocol': 'freedom'},
        {'tag': 'block', 'protocol': 'blackhole'},
    ],
}


def _xray_template_name_error(name: str) -> Optional[str]:
    text = (name or '').strip()
    if len(text) < 2:
        return 'Имя: минимум 2 символа'
    if len(text) > 255:
        return 'Имя: максимум 255 символов'
    if not re.fullmatch(r'[A-Za-z0-9_ -]+', text):
        return 'Имя: только латиница, цифры, пробел, _ и -'
    return None


def _hosts_for_xray_templates(hosts) -> list:
    out = []
    for host in hosts or []:
        uid = str(host.get('uuid') or '')
        if not uid:
            continue
        tags = host.get('tags') or []
        if not isinstance(tags, list):
            tags = []
        out.append({
            'uuid': uid,
            'remark': host.get('remark') or '',
            'hidden': bool(host.get('is_hidden') or host.get('isHidden')),
            'disabled': bool(host.get('is_disabled') or host.get('isDisabled')),
            'tags': [str(tag) for tag in tags if str(tag).strip()],
            'templateUuid': str(host.get('xray_json_template_uuid') or ''),
        })
    out.sort(key=lambda item: (item.get('remark') or '').lower())
    return out


def _xray_template_cards(templates, hosts) -> list:
    known = {str(host.get('uuid') or '').lower() for host in hosts}
    cards = []
    for tpl in templates or []:
        groups = tpl.get('injectHosts') or []
        seen = set()
        bound = 0
        missing = 0
        for group in groups:
            if group.get('type') != 'uuids':
                continue
            for uid in group.get('values') or []:
                key = str(uid).lower()
                if not key or key in seen:
                    continue
                seen.add(key)
                if key in known:
                    bound += 1
                else:
                    missing += 1
        cards.append({
            'uuid': tpl.get('uuid') or '',
            'name': tpl.get('name') or '—',
            'advanced': bool(groups),
            'outboundProxy': bool(tpl.get('addVirtualHostAsOutbound')),
            'groups': groups,
            'uuidCount': bound + missing,
            'boundCount': bound,
            'missingCount': missing,
        })
    return cards


def _squad_name_error(name: str) -> Optional[str]:
    text = (name or '').strip()
    if len(text) < 2:
        return 'Имя: минимум 2 символа'
    if len(text) > 30:
        return 'Имя: максимум 30 символов'
    if not re.fullmatch(r'[A-Za-z0-9_ -]+', text):
        return 'Имя: только латиница, цифры, пробел, _ и -'
    return None


def _uuid_list(raw) -> list:
    from uuid import UUID

    if not isinstance(raw, list):
        return []
    out = []
    seen = set()
    for item in raw:
        try:
            uid = str(UUID(str(item)))
        except (TypeError, ValueError):
            continue
        if uid not in seen:
            seen.add(uid)
            out.append(uid)
    return out


def _squad_group_specs() -> tuple:
    return (
        ('renew', 'Сквад при продлении', 'remnawave_default_internal_squad_uuid'),
        ('trial', 'Триал сквад при регистрации', 'remnawave_trial_internal_squad_uuid'),
        ('traffic', 'Squad при исчерпании трафика', 'remnawave_traffic_exhausted_squad_uuid'),
    )


def _setting_uuid_list(raw: str) -> list:
    seen = []
    known = set()
    for part in re.split(r'[,;\s]+', str(raw or '')):
        part = part.strip()
        if part and part.lower() not in known:
            known.add(part.lower())
            seen.append(part)
    return seen


async def _annotate_profiles_by_squad_groups(profiles: list) -> list:
    """Профиль в группе, если его инбаунд есть в скваде этой настройки."""
    await app_conf.load_settings()
    squads = []
    try:
        squads = await remnawave_manager_instance.list_internal_squads_full() or []
    except Exception as e:
        logger.warning(f'[REMNAWAVE] profiles squad groups: {type(e).__name__}: {e}')

    by_squad = {str(item.get('uuid') or '').lower(): item for item in squads if item.get('uuid')}
    prepared = []
    for gid, label, key in _squad_group_specs():
        inbound_ids = set()
        profile_ids = set()
        for uid in _setting_uuid_list(app_conf.get(key) or ''):
            squad = by_squad.get(uid.lower())
            if not squad:
                continue
            for ib in squad.get('inbounds') or []:
                if ib.get('uuid'):
                    inbound_ids.add(str(ib['uuid']).lower())
                if ib.get('profileUuid'):
                    profile_ids.add(str(ib['profileUuid']).lower())
        prepared.append({
            'id': gid,
            'label': label,
            'inbound_ids': inbound_ids,
            'profile_ids': profile_ids,
        })

    counts = {item['id']: 0 for item in prepared}
    for profile in profiles or []:
        own_inbounds = {
            str(ib.get('uuid')).lower()
            for ib in (profile.get('inbounds_meta') or [])
            if isinstance(ib, dict) and ib.get('uuid')
        }
        pid = str(profile.get('uuid') or '').lower()
        hits = []
        for item in prepared:
            if pid and pid in item['profile_ids']:
                hits.append(item['id'])
            elif own_inbounds & item['inbound_ids']:
                hits.append(item['id'])
        profile['group_ids'] = hits
        for gid in hits:
            counts[gid] += 1

    tabs = [{'id': 'all', 'label': 'Все профили', 'count': len(profiles or [])}]
    tabs.extend({'id': item['id'], 'label': item['label'], 'count': counts[item['id']]} for item in prepared)
    return tabs


async def _load_squads_page_catalog():
    fetched = await remnawave_manager_instance.list_internal_squads_full()
    squads = fetched or []
    profiles = []
    extra = []
    if fetched is None:
        extra.append('сквады не загрузились')
    try:
        profiles = _profiles_for_host_editor(
            await remnawave_manager_instance.get_config_profiles_full()
        )
    except Exception as e:
        extra.append(f'профили: {e}')
    await app_conf.load_settings()
    groups = []
    for gid, label, key in _squad_group_specs():
        uuids = []
        known = set()
        for part in re.split(r'[,;\s]+', str(app_conf.get(key) or '')):
            part = part.strip()
            if part and part not in known:
                known.add(part)
                uuids.append(part)
        groups.append({'id': gid, 'label': label, 'uuids': uuids})
    err = '; '.join(extra) if extra else None
    return {'squads': squads, 'profiles': profiles, 'groups': groups}, err


async def _load_hosts_editor_catalog():
    hosts, host_err = await remnawave_manager_instance.get_all_hosts()
    profiles = []
    nodes = []
    squads = []
    extra = []
    try:
        profiles = _profiles_for_host_editor(
            await remnawave_manager_instance.get_config_profiles_full()
        )
    except Exception as e:
        extra.append(f'профили: {e}')
    try:
        nodes = _nodes_for_host_editor(await remnawave_manager_instance.get_all_nodes())
    except Exception as e:
        extra.append(f'ноды: {e}')
    try:
        squads = await remnawave_manager_instance.get_internal_squads() or []
    except Exception as e:
        extra.append(f'сквады: {e}')
    xray_templates = []
    try:
        xray_templates = await remnawave_manager_instance.get_xray_json_templates()
    except Exception as e:
        extra.append(f'шаблоны Xray JSON: {e}')
    squad_groups = []
    try:
        squad_groups = await _hosts_squad_groups(squads)
    except Exception as e:
        extra.append(f'группы сквадов: {e}')
    hosts = hosts or []
    hosts.sort(key=lambda item: (int(item.get('viewPosition') or 0), (item.get('remark') or '').lower()))
    err = host_err
    if extra:
        tail = '; '.join(extra)
        err = f'{err}; {tail}' if err else tail
    return {
        'hosts': hosts,
        'profiles': profiles,
        'nodes': nodes,
        'squads': [{'uuid': s.get('uuid'), 'name': s.get('name') or '—'} for s in squads if s.get('uuid')],
        'xrayTemplates': xray_templates,
        'squadGroups': squad_groups,
    }, err


def attach_remnawave_routes(admin_bp_instance):
    """Прикрепляет роуты для раздела Remnawave"""

    @admin_bp_instance.route('/remnawave/settings', methods=['GET', 'POST'])
    async def remnawave_settings():
        from web_admin.async_db import async_execute_db, async_query_db

        if request.method == 'POST':
            form = await request.form
            restart_keys = (
                'xray_json_enabled',
                'xray_balancer_enabled',
                'xray_balancer_node_stats_enabled',
                'xray_balancer_routing_enabled',
            )
            prev_rows = await async_query_db(
                f"SELECT key, value FROM settings WHERE key IN ({','.join(['?'] * len(restart_keys))})",
                restart_keys,
            )
            prev_vals = {r['key']: r['value'] for r in (prev_rows or [])}
            restart_needed = False
            for key in _REMNAWAVE_TOGGLE_KEYS:
                val = '1' if key in form else '0'
                if key in restart_keys and prev_vals.get(key, '0') != val:
                    restart_needed = True
                await _upsert_setting(key, val)
            for key in _REMNAWAVE_VALUE_KEYS:
                if key in SETTING_ENV_LOCKED_KEYS:
                    continue
                if key not in form:
                    continue
                value = form.get(key, '')
                if key == 'xray_json_client_ua_rules':
                    value = (value or '').strip()
                if key in _SQUAD_UUID_SETTING_KEYS:
                    value = _normalize_squad_uuid_csv(value)
                await _upsert_setting(key, value)
            routing_json = _build_routing_config_json(form)
            await _upsert_setting('xray_balancer_routing_config', routing_json)
            domain_strategy = (form.get('xray_balancer_domain_strategy') or 'IPIfNonMatch').strip()
            await _upsert_setting('xray_balancer_domain_strategy', domain_strategy)
            try:
                await app_conf.load_settings()
            except Exception as e:
                logger.error(f'[REMNAWAVE] reload app_conf after settings: {e}')
            try:
                async with httpx.AsyncClient(timeout=5.0) as client:
                    await client.post('REDACTED_CONFIG_VALUE/api/reload-settings')
            except Exception as e:
                logger.warning(f'[REMNAWAVE] bot reload-settings: {e}')
            restart_hint = restart_needed
            if restart_hint:
                await flash(
                    'Настройки Remnawave сохранены. Перезапустите сервис xuiweb: '
                    'sudo systemctl restart xuiweb.service',
                    'success',
                )
            else:
                await flash('Настройки Remnawave сохранены.', 'success')
            return redirect(url_for('admin.remnawave_settings'))

        # Автоинициализация ключей, если ещё не созданы
        _default_settings = [
            ('remnawave_trial_internal_squad_uuid', '',
             'Remnawave: UUID внутреннего сквада при регистрации (триал)'),
            ('xray_json_enabled', '0',
             'Добавлять Xray JSON (xrayConfig) в ответ подписки. Кому отдавать — см. режим и правила UA ниже.'),
            ('xray_json_client_mode', 'apps',
             'Режим выдачи JSON: apps — по галочкам Happ/INCY/v2raytun; all_except — всем кроме списка UA; only_list — только списку UA.'),
            ('xray_json_client_ua_rules', '',
             'Подстроки User-Agent (по строке или через запятую). Для all_except — кому не отдавать JSON; для only_list — кому отдавать.'),
            ('xray_json_client_happ', '1',
             'Отдавать JSON подписку клиенту Happ (User-Agent содержит happ).'),
            ('xray_json_client_incy', '1',
             'Отдавать JSON подписку клиенту INCY (User-Agent содержит incy).'),
            ('xray_json_client_v2raytun', '1',
             'Отдавать JSON подписку клиенту v2raytun (User-Agent содержит v2raytun).'),
            ('xray_balancer_enabled', '0',
             'Пересборка Xray JSON: группы стран, AUTO и failover между серверами. '
             'Хосты и их имена настраиваются в Remnawave. Требует JSON-подписку.'),
            ('xray_balancer_node_stats_enabled', '0',
             'Не отдавать в балансировщик серверы на перегруженных или offline-нодах. '
             'Теги хоста в Remnawave: ONLINE:30 — убрать из AUTO при онлайне ноды выше 30; '
             'AUTO:TRUE / AUTO:FALSE — явно включить или исключить хост из AUTO (страна остаётся).'),
            ('xray_balancer_max_users_per_gb', '50',
             'Порог нагрузки: макс. онлайн-пользователей на 1 GB RAM ноды.'),
            ('xray_balancer_max_users_per_cpu', '80',
             'Порог нагрузки: макс. онлайн-пользователей на 1 CPU ноды.'),
            ('xray_balancer_node_load_threshold', '1.0',
             'Нормализованный load выше этого значения — сервер исключается из подписки.'),
            ('xray_balancer_node_stats_interval_sec', '120',
             'Интервал опроса Remnawave /api/nodes/ (секунды).'),
            ('xray_balancer_routing_enabled', '0',
             'Свои правила routing (block / proxy / direct) вместо шаблона Remnawave. Требует умную балансировку.'),
            ('xray_balancer_routing_config', '{}',
             'JSON: правила routing WIFI (верхний уровень) и LTE (ключ lte). В полном контроле берётся WIFI.'),
            ('xray_balancer_strategy', 'leastLoad',
             'Стратегия Xray balancer: leastLoad, random, roundRobin или leastPing.'),
            ('xray_balancer_mode', 'full',
             'Режим балансировки: full — все группы пересобираются; auto_only — только AUTO и LTE AUTO, остальное от Remnawave.'),
            ('xray_balancer_auto_group_name', '🇪🇺 AUTO | Самые быстрые',
             'Название группы AUTO в Happ (remarks конфига).'),
            ('xray_balancer_lte_auto_group_name', '🇷🇺 LTE AUTO | Самые быстрые',
             'Название группы LTE AUTO — все хосты с LTE в имени.'),
            ('xray_balancer_lte_auto_under_host', '',
             'auto_only: показать LTE AUTO сразу под этим хостом Remnawave (подстрока в имени). Пусто — сразу после AUTO.'),
            ('xray_balancer_lte_triggers', 'LTE',
             'LTE-триггеры и baseline: LTE:900, MOBILE:1500 (порядок = приоритет каскада). Без :мс — fallback из полей LTE+/LTE/LTE- ниже.'),
            ('xray_balancer_auto_exclude', '',
             'Исключения из WIFI AUTO: подстроки в имени хоста (через запятую). '
             'WIFI AUTO — смешанный пул всех стран, кроме России 🇷🇺, LTE, «no auto» и этих подстрок.'),
            ('xray_balancer_probe_url', 'https://www.gstatic.com/generate_204',
             'URL для burstObservatory ping (проверка доступности серверов).'),
            ('xray_balancer_probe_interval', '3m',
             'Интервал опроса серверов burstObservatory (например 3m, 1m).'),
            ('xray_balancer_probe_sampling', '3',
             'Число проб ping на каждый сервер за интервал.'),
            ('xray_balancer_probe_timeout', '3s',
             'Таймаут одной пробы ping (например 3s).'),
            ('xray_balancer_tolerance', '0.5',
             'Tolerance основного балансера (main): насколько хуже ping допустим без переключения.'),
            ('xray_balancer_tolerance_fallback', '0.8',
             'Tolerance резервных балансеров (LTE, all, одиночная группа).'),
            ('xray_balancer_load_expected', '3',
             'expected: сколько лучших серверов держать в пуле leastLoad/leastPing.'),
            ('xray_balancer_main_lte_baseline_ms', '500',
             'RTT baseline (мс) для main-балансера в группе с LTE-fallback.'),
            ('xray_balancer_single_baseline_ms', '800',
             'RTT baseline (мс) для группы без LTE (одна страна).'),
            ('xray_balancer_lte_baseline_ms', '1500',
             'Fallback baseline (мс) для 2-го и следующих триггеров без :мс в списке LTE-триггеров.'),
            ('xray_balancer_lte_plus_baseline_ms', '900',
             'Fallback baseline (мс) для 1-го триггера без :мс в списке LTE-триггеров.'),
            ('xray_balancer_lte_minus_baseline_ms', '2800',
             'Fallback baseline (мс) для 3-го триггера без :мс в списке LTE-триггеров.'),
            ('xray_balancer_dns_servers', '1.1.1.1,1.0.0.1',
             'DNS-серверы в JSON конфиге балансировщика (через запятую). Перезаписывают servers из шаблона Remnawave.'),
            ('xray_balancer_dns_query_strategy', 'UseIP',
             'dns.queryStrategy в JSON: AsIs, UseIP, UseIPv4 или UseIPv6.'),
            ('xray_balancer_domain_strategy', 'IPIfNonMatch',
             'routing.domainStrategy во всех JSON-конфигах балансировщика (AsIs / IPIfNonMatch / IPOnDemand).'),
            ('sub_link_dedup_enabled', '0',
             'Один ключ на «логическое» имя хоста (суффиксы Remnawave … 1/2/3 '
             'и [PC]/[MOBILE] учитываются). JSON — отдельным переключателем.'),
            ('sub_link_dedup_json', '0',
             'Та же склейка по имени для Xray JSON: из конфигов «Имя 1/2/3» клиент получает один «Имя».'),
            ('sub_link_dedup_mode', 'random',
             'Режим выбора ключа: random (равный шанс) или online (offline/выше порога — исключить; '
             'среди остальных — случайно, но чаще менее загруженные: вес ∝ порог − usersOnline).'),
            ('sub_link_dedup_online_threshold', '100',
             'Режим online: не выдавать ключ, если usersOnline на привязанной ноде хоста выше порога.'),
            ('sub_link_dedup_online_interval_sec', '60',
             'Режим online: интервал опроса /api/hosts/ и /api/nodes/ в xuiweb (сек).'),
            ('routadmin_client_id', '',
             'ROUTADMIN: numeric ID клиента Remnawave'),
        ]
        for key, val, desc in _default_settings:
            exists = await async_query_db('SELECT 1 FROM settings WHERE key = ?', (key,), one=True)
            if not exists:
                await async_execute_db(
                    'INSERT INTO settings (key, value, description) VALUES (?, ?, ?)',
                    (key, val, desc),
                )

        _remnawave_desc_sync = {
            'remnawave_base_url': 'Remnawave: Base URL панели',
            'remnawave_api_token': 'REDACTED_CONFIG_VALUE',
            'remnawave_default_internal_squad_uuid': 'Remnawave: UUID внутреннего сквада при продлении',
            'remnawave_trial_internal_squad_uuid': 'Remnawave: UUID внутреннего сквада при регистрации (триал)',
            'remnawave_default_traffic_limit_gb': 'Remnawave: лимит трафика для новых пользователей (ГБ, 0 = безлимит)',
            'remnawave_enabled': 'Включить Remnawave',
            'remnawave_auto_traffic_renewal_enabled': 'Автоматически продлевать трафик при продлении подписки Remnawave',
            'traffic_renewal_enabled': 'Включить платное продление трафика для Remnawave',
            'remnawave_health_check_enabled': 'Проверять доступность панели Remnawave и уведомлять администратора',
            'remnawave_traffic_exhausted_squad_uuid': 'Remnawave: UUID squad при исчерпании трафика (NO LIMIT+)',
            'remnawave_no_limit_plus_on_trial': 'Вкл No Limit+ при триале (тот же сброс, безлимит и squad, что после оплаты)',
            'sub_link_dedup_enabled': (
                'Один ключ на «логическое» имя хоста (суффиксы Remnawave … 1/2/3 '
                'и [PC]/[MOBILE] учитываются). JSON — отдельным переключателем.'
            ),
            'sub_link_dedup_json': (
                'Та же склейка по имени для Xray JSON: из конфигов «Имя 1/2/3» клиент получает один «Имя».'
            ),
        }
        for key, desc in _remnawave_desc_sync.items():
            await async_execute_db(
                'UPDATE settings SET description = ? WHERE key = ?',
                (desc, key),
            )

        keys = sorted(_REMNAWAVE_TOGGLE_KEYS | _REMNAWAVE_VALUE_KEYS)
        placeholders = ','.join(['?'] * len(keys))
        rows = await async_query_db(
            f'SELECT key, value, description FROM settings WHERE key IN ({placeholders})',
            tuple(keys),
        )
        by_key = {r['key']: r for r in rows} if rows else {}
        routing_raw = (by_key.get('xray_balancer_routing_config') or {}).get('value')
        routing_cfg = _parse_routing_config_display(routing_raw)
        if routing_cfg.pop('_migrated_lte', False):
            from xuiweb.balancer.routing import parse_routing_pair, routing_bundle_to_json

            wifi_rs, lte_rs, _ = parse_routing_pair(routing_raw)
            migrated_json = routing_bundle_to_json(wifi_rs, lte_rs)
            await _upsert_setting('xray_balancer_routing_config', migrated_json)
            if 'xray_balancer_routing_config' in by_key:
                by_key['xray_balancer_routing_config'] = {
                    **by_key['xray_balancer_routing_config'],
                    'value': migrated_json,
                }
        if 'xray_balancer_domain_strategy' not in by_key:
            legacy_ds = routing_cfg.get('domain_strategy') or 'IPIfNonMatch'
            await async_execute_db(
                'INSERT INTO settings (key, value, description) VALUES (?, ?, ?)',
                (
                    'xray_balancer_domain_strategy',
                    legacy_ds,
                    'routing.domainStrategy во всех JSON-конфигах балансировщика (AsIs / IPIfNonMatch / IPOnDemand).',
                ),
            )
            by_key['xray_balancer_domain_strategy'] = {
                'key': 'xray_balancer_domain_strategy',
                'value': legacy_ds,
                'description': '',
            }

        connect_page_url = ''
        try:
            row = await async_query_db(
                "SELECT value FROM settings WHERE key = 'connect_page_url'", (), one=True,
            )
            if row and row.get('value'):
                connect_page_url = row['value'].strip().rstrip('/')
        except Exception:
            pass

        internal_squads = []
        try:
            await remnawave_manager_instance._ensure_initialized()
            fetched = await remnawave_manager_instance.get_internal_squads()
            if fetched:
                internal_squads = fetched
        except Exception as e:
            logger.warning(f'[REMNAWAVE] settings: internal squads: {e}')

        return await render_template(
            'remnawave_settings.html',
            settings_by_key=by_key,
            connect_page_url=connect_page_url,
            routing_cfg=routing_cfg,
            internal_squads=internal_squads,
        )

    @admin_bp_instance.route('/remnawave', methods=['GET'])
    async def remnawave_dashboard():
        """Главная страница Remnawave с общей статистикой и нодами"""
        try:
            # Загружаем настройки из БД перед использованием
            await app_conf.load_settings()
            
            # Проверяем наличие настроек Remnawave
            base_url = app_conf.get('remnawave_base_url', '')
            api_token = app_conf.get('remnawave_api_token', '')
            
            if not base_url or not api_token:
                error_msg = (
                    f"Remnawave не настроен. Откройте «Remnawave → Настройки». "
                    f"Base URL: {'указан' if base_url else 'не указан'}, "
                    f"API Token: {'указан' if api_token else 'не указан'}"
                )
                logger.error(f"[REMNAWAVE] {error_msg}")
                return await render_template(
                    'remnawave_dashboard.html',
                    system_stats=None,
                    nodes_metrics=None,
                    all_nodes=None,
                    error=error_msg
                )
            
            from remnawave_manager import remnawave_manager_instance
            
            # Получаем статистику системы
            system_stats = await remnawave_manager_instance.get_system_stats()
            
            # Получаем метрики нод
            nodes_metrics = await remnawave_manager_instance.get_nodes_metrics()
            
            # Получаем список всех нод
            all_nodes = await remnawave_manager_instance.get_all_nodes()
            
            # Объединяем данные: используем all_nodes как основу и добавляем метрики
            merged_nodes = []
            if all_nodes:
                metrics_dict = {}
                metrics_by_name = {}
                if nodes_metrics and nodes_metrics.get('nodes'):
                    for metric_node in nodes_metrics['nodes']:
                        metric_uuid = normalize_remnawave_node_uuid(
                            str(metric_node.get('uuid') or metric_node.get('nodeUuid') or '')
                        )
                        if metric_uuid:
                            metrics_dict[metric_uuid] = metric_node
                        if metric_node.get('name'):
                            metrics_by_name[metric_node.get('name')] = metric_node
                        logger.debug(f"[REMNAWAVE] Метрика: UUID={metric_uuid}, CPU={metric_node.get('cpu_usage')}, uptime={metric_node.get('uptime')}")
                    logger.info(f"[REMNAWAVE] Загружено {len(nodes_metrics['nodes'])} метрик нод")
                else:
                    logger.warning(f"[REMNAWAVE] Метрики нод не получены или пусты. nodes_metrics: {nodes_metrics}")
                
                logger.info(f"[REMNAWAVE] Всего нод для объединения: {len(all_nodes)}")
                for node in all_nodes:
                    # Нормализуем UUID для сравнения
                    node_uuid = normalize_remnawave_node_uuid(node.get('uuid'))
                    merged_node = node.copy()
                    
                    logger.debug(f"[REMNAWAVE] Обработка ноды: name={node.get('name', 'Unknown')}, UUID={node_uuid}")
                    
                    # Добавляем метрики: сначала по UUID, затем по имени
                    metric_data = None
                    if node_uuid and node_uuid in metrics_dict:
                        metric_data = metrics_dict[node_uuid]
                    elif node.get('name') and node.get('name') in metrics_by_name:
                        metric_data = metrics_by_name[node.get('name')]
                    if metric_data:
                        # Поддержка snake_case и camelCase (API может возвращать оба варианта)
                        def _m(k, ck):
                            return metric_data.get(k) if metric_data.get(k) is not None else metric_data.get(ck)
                        metric_updates = {
                            'cpu_usage': _m('cpu_usage', 'cpuUsage'),
                            'memory_usage': _m('memory_usage', 'memoryUsage'),
                            'network_upload': _m('network_upload', 'networkUpload'),
                            'network_download': _m('network_download', 'networkDownload'),
                            'last_seen': metric_data.get('last_seen') or metric_data.get('lastSeen'),
                            'upload': metric_data.get('upload'),
                            'download': metric_data.get('download'),
                            'metrics_inbound_upload_bytes': metric_data.get('metrics_inbound_upload_bytes'),
                            'metrics_inbound_download_bytes': metric_data.get('metrics_inbound_download_bytes'),
                            'metrics_outbound_upload_bytes': metric_data.get('metrics_outbound_upload_bytes'),
                            'metrics_outbound_download_bytes': metric_data.get('metrics_outbound_download_bytes'),
                            'inbound_stats': metric_data.get('inbound_stats') or [],
                            'outbound_stats': metric_data.get('outbound_stats') or [],
                        }
                        conn_users = _m('connected_users', 'connectedUsers')
                        if conn_users is not None:
                            metric_updates['connected_users'] = int(conn_users)
                        if metric_data.get('uptime') is not None:
                            metric_updates['uptime'] = metric_data.get('uptime')
                        # Не перетираем системные метрики из /nodes значениями None
                        # (в 2.7.x /system/nodes/metrics не содержит cpu/ram/network).
                        merged_node.update({k: v for k, v in metric_updates.items() if v is not None})
                        if merged_node.get('connected_users') is None:
                            merged_node['connected_users'] = int(merged_node.get('users_online') or 0)
                        if merged_node.get('is_connected') is None:
                            merged_node['is_connected'] = metric_data.get('is_online', False)
                    else:
                        # Fallback: используем данные из nodes API (xray_uptime, users_online)
                        raw_cu = merged_node.get('connected_users') or merged_node.get('users_online') or 0
                        merged_node['connected_users'] = int(raw_cu)
                        logger.debug(f"[REMNAWAVE] Метрики не найдены для {node.get('name')} (UUID: {node_uuid}), используем данные nodes")
                    
                    # Приводим users_online к int (NodeMetric в 2.7.0 возвращает float)
                    if merged_node.get('users_online') is not None:
                        merged_node['users_online'] = int(merged_node['users_online'])

                    # uptime_display — форматированная строка для отображения (без Jinja-фильтра)
                    uptime_val = merged_node.get('uptime')
                    xray_val = merged_node.get('xray_uptime')
                    if uptime_val is not None:
                        merged_node['uptime_display'] = _format_uptime(uptime_val)
                    elif xray_val:
                        fmt = _format_uptime(xray_val)
                        merged_node['uptime_display'] = fmt if fmt else str(xray_val)
                    else:
                        merged_node['uptime_display'] = ''
                    
                    merged_nodes.append(merged_node)
                
                speed_map = await remnawave_manager_instance.get_nodes_realtime_speed_by_uuid()
                _apply_realtime_speed_to_merged_nodes(merged_nodes, speed_map)

            merged_nodes = _sort_nodes_by_renewal(merged_nodes)
            agg = _aggregate_node_stats(merged_nodes)
            providers = await _load_infra_providers(remnawave_manager_instance, merged_nodes)
            config_profiles = await remnawave_manager_instance.get_config_profiles_list() or []
            return await render_template(
                'remnawave_dashboard.html',
                system_stats=system_stats,
                nodes=merged_nodes,
                agg=agg,
                providers=providers,
                config_profiles=config_profiles,
            )
        except ValueError as e:
            # Ошибка инициализации Remnawave (нет настроек)
            error_msg = str(e)
            logger.error(f"[REMNAWAVE] {error_msg}")
            return await render_template(
                'remnawave_dashboard.html',
                system_stats=None,
                nodes_metrics=None,
                all_nodes=None,
                error=error_msg
            )
        except Exception as e:
            logger.error(f"Ошибка при загрузке страницы Remnawave: {e}")
            import traceback
            traceback.print_exc()
            return await render_template(
                'remnawave_dashboard.html',
                system_stats=None,
                nodes_metrics=None,
                all_nodes=None,
                error=str(e)
            )
    
    @admin_bp_instance.route('/api/remnawave/stats', methods=['GET'])
    async def remnawave_stats_api():
        """API endpoint для получения статистики Remnawave"""
        try:
            # Загружаем настройки из БД перед использованием
            await app_conf.load_settings()
            
            from remnawave_manager import remnawave_manager_instance
            
            system_stats = await remnawave_manager_instance.get_system_stats()
            nodes_metrics = await remnawave_manager_instance.get_nodes_metrics()
            all_nodes = await remnawave_manager_instance.get_all_nodes()
            
            # Объединяем данные: используем all_nodes как основу и добавляем метрики
            merged_nodes = []
            if all_nodes:
                metrics_dict = {}
                metrics_by_name = {}
                if nodes_metrics and nodes_metrics.get('nodes'):
                    for metric_node in nodes_metrics['nodes']:
                        metric_uuid = normalize_remnawave_node_uuid(
                            str(metric_node.get('uuid') or metric_node.get('nodeUuid') or '')
                        )
                        if metric_uuid:
                            metrics_dict[metric_uuid] = metric_node
                        if metric_node.get('name'):
                            metrics_by_name[metric_node.get('name')] = metric_node
                
                for node in all_nodes:
                    node_uuid = normalize_remnawave_node_uuid(node.get('uuid'))
                    merged_node = node.copy()
                    
                    metric_data = None
                    if node_uuid and node_uuid in metrics_dict:
                        metric_data = metrics_dict[node_uuid]
                    elif node.get('name') and node.get('name') in metrics_by_name:
                        metric_data = metrics_by_name[node.get('name')]
                    
                    if metric_data:
                        def _m(k, ck):
                            return metric_data.get(k) if metric_data.get(k) is not None else metric_data.get(ck)
                        metric_updates = {
                            'cpu_usage': _m('cpu_usage', 'cpuUsage'),
                            'memory_usage': _m('memory_usage', 'memoryUsage'),
                            'network_upload': _m('network_upload', 'networkUpload'),
                            'network_download': _m('network_download', 'networkDownload'),
                            'last_seen': metric_data.get('last_seen') or metric_data.get('lastSeen'),
                            'upload': metric_data.get('upload'),
                            'download': metric_data.get('download'),
                            'metrics_inbound_upload_bytes': metric_data.get('metrics_inbound_upload_bytes'),
                            'metrics_inbound_download_bytes': metric_data.get('metrics_inbound_download_bytes'),
                            'metrics_outbound_upload_bytes': metric_data.get('metrics_outbound_upload_bytes'),
                            'metrics_outbound_download_bytes': metric_data.get('metrics_outbound_download_bytes'),
                            'inbound_stats': metric_data.get('inbound_stats') or [],
                            'outbound_stats': metric_data.get('outbound_stats') or [],
                        }
                        conn_users = _m('connected_users', 'connectedUsers')
                        if conn_users is not None:
                            metric_updates['connected_users'] = int(conn_users)
                        if metric_data.get('uptime') is not None:
                            metric_updates['uptime'] = metric_data.get('uptime')
                        # Не перетираем системные метрики из /nodes значениями None
                        # (в 2.7.x /system/nodes/metrics не содержит cpu/ram/network).
                        merged_node.update({k: v for k, v in metric_updates.items() if v is not None})
                        if merged_node.get('connected_users') is None:
                            merged_node['connected_users'] = int(merged_node.get('users_online') or 0)
                        if merged_node.get('is_connected') is None:
                            merged_node['is_connected'] = metric_data.get('is_online', False)
                    else:
                        raw_cu = merged_node.get('connected_users') or merged_node.get('users_online') or 0
                        merged_node['connected_users'] = int(raw_cu)

                    if merged_node.get('users_online') is not None:
                        merged_node['users_online'] = int(merged_node['users_online'])

                    # uptime_display для JS (при обновлении через API)
                    uptime_val = merged_node.get('uptime')
                    xray_val = merged_node.get('xray_uptime')
                    if uptime_val is not None:
                        merged_node['uptime_display'] = _format_uptime(uptime_val)
                    elif xray_val:
                        fmt = _format_uptime(xray_val)
                        merged_node['uptime_display'] = fmt if fmt else str(xray_val)
                    else:
                        merged_node['uptime_display'] = ''
                    
                    merged_nodes.append(merged_node)
                
                speed_map = await remnawave_manager_instance.get_nodes_realtime_speed_by_uuid()
                _apply_realtime_speed_to_merged_nodes(merged_nodes, speed_map)

            merged_nodes = _sort_nodes_by_renewal(merged_nodes)
            agg = _aggregate_node_stats(merged_nodes)
            providers = await _load_infra_providers(remnawave_manager_instance, merged_nodes)
            return jsonify({
                'ok': True,
                'system_stats': system_stats,
                'nodes': merged_nodes,
                'agg': agg,
                'providers': providers,
            })
        except Exception as e:
            logger.error(f"Ошибка при получении статистики Remnawave: {e}")
            import traceback
            traceback.print_exc()
            return jsonify({
                'ok': False,
                'error': str(e)
            }), 500
    
    @admin_bp_instance.route('/api/remnawave/nodes', methods=['GET'])
    async def remnawave_nodes_api():
        """API endpoint для получения списка нод"""
        try:
            # Загружаем настройки из БД перед использованием
            await app_conf.load_settings()
            
            from remnawave_manager import remnawave_manager_instance
            
            all_nodes = await remnawave_manager_instance.get_all_nodes()
            
            return jsonify({
                'ok': True,
                'nodes': all_nodes
            })
        except Exception as e:
            logger.error(f"Ошибка при получении списка нод: {e}")
            import traceback
            traceback.print_exc()
            return jsonify({
                'ok': False,
                'error': str(e)
            }), 500

    # ---- Действия с нодами ---------------------------------------------------
    # Все возвращают { ok: bool, error?: str }. Фронт после успешного ответа
    # перезапрашивает /api/remnawave/stats, чтобы UI отрисовал актуальное состояние.

    async def _node_action(action_callable, *args):
        """Универсальный обёрточный хелпер: вызывает менеджер, форматирует ответ."""
        try:
            await app_conf.load_settings()
            from remnawave_manager import remnawave_manager_instance
            ok, err = await action_callable(remnawave_manager_instance, *args)
            if ok:
                return jsonify({'ok': True}), 200
            return jsonify({'ok': False, 'error': err or 'Неизвестная ошибка'}), 502
        except Exception as e:
            logger.error(f"Remnawave node action error: {type(e).__name__}: {e}")
            import traceback
            traceback.print_exc()
            return jsonify({'ok': False, 'error': str(e)}), 500

    @admin_bp_instance.route('/api/remnawave/nodes/<uuid>/restart', methods=['POST'])
    async def remnawave_node_restart(uuid: str):
        return await _node_action(lambda m, u: m.restart_node(u), uuid)

    @admin_bp_instance.route('/api/remnawave/nodes/<uuid>/enable', methods=['POST'])
    async def remnawave_node_enable(uuid: str):
        return await _node_action(lambda m, u: m.enable_node(u), uuid)

    @admin_bp_instance.route('/api/remnawave/nodes/<uuid>/disable', methods=['POST'])
    async def remnawave_node_disable(uuid: str):
        return await _node_action(lambda m, u: m.disable_node(u), uuid)

    @admin_bp_instance.route('/api/remnawave/nodes/<uuid>/delete', methods=['POST'])
    async def remnawave_node_delete(uuid: str):
        return await _node_action(lambda m, u: m.delete_node(u), uuid)

    @admin_bp_instance.route('/api/remnawave/nodes/<uuid>/config-profile', methods=['POST'])
    async def remnawave_node_config_profile(uuid: str):
        """Смена профиля ноды и набора активных инбаундов."""
        data = await request.get_json(silent=True) or {}
        profile_uuid = str(data.get('profileUuid') or data.get('profile_uuid') or '').strip()
        inbound_uuids = data.get('inboundUuids')
        if inbound_uuids is None:
            inbound_uuids = data.get('inbound_uuids')
        if not isinstance(inbound_uuids, list):
            return jsonify({'ok': False, 'error': 'Передайте список инбаундов'}), 400
        try:
            await app_conf.load_settings()
            from remnawave_manager import remnawave_manager_instance
            ok, err, node = await remnawave_manager_instance.update_node_config_profile(
                uuid, profile_uuid, inbound_uuids,
            )
        except Exception as e:
            logger.error(f"remnawave_node_config_profile: {type(e).__name__}: {e}")
            return jsonify({'ok': False, 'error': str(e)}), 500
        if not ok or not node:
            return jsonify({'ok': False, 'error': err or 'Не удалось сохранить профиль'}), 400
        return jsonify({
            'ok': True,
            'config_profile_uuid': node.get('config_profile_uuid') or '',
            'active_inbounds': node.get('active_inbounds') or [],
        })

    @admin_bp_instance.route('/api/remnawave/nodes/<uuid>/provider', methods=['POST'])
    async def remnawave_node_provider(uuid: str):
        """Назначить инфраструктурного провайдера ноде без перезагрузки дашборда."""
        try:
            payload = await request.get_json(silent=True) or {}
        except Exception:
            payload = {}

        raw = payload.get('provider_uuid')
        provider_uuid = str(raw).strip() if raw not in (None, '') else None
        if provider_uuid in ('none', 'null'):
            provider_uuid = None

        try:
            await app_conf.load_settings()
            from remnawave_manager import remnawave_manager_instance

            ok, err, mapped = await remnawave_manager_instance.update_node_provider(uuid, provider_uuid)
            if not ok:
                return jsonify({'ok': False, 'error': err or 'Не удалось назначить провайдера'}), 502

            puid = (mapped or {}).get('provider_uuid') if mapped else provider_uuid
            provider = (mapped or {}).get('provider') if mapped else None
            catalog = await remnawave_manager_instance.get_infra_providers() or []
            if puid and not provider:
                for p in catalog:
                    if p.get('uuid') == puid:
                        provider = p
                        break
            return jsonify({
                'ok': True,
                'provider_uuid': puid,
                'provider': provider,
                'providers': catalog,
            }), 200
        except Exception as e:
            logger.error(f"Remnawave node provider error: {type(e).__name__}: {e}")
            import traceback
            traceback.print_exc()
            return jsonify({'ok': False, 'error': str(e)}), 500

    @admin_bp_instance.route('/api/remnawave/nodes/<uuid>/tags', methods=['POST'])
    async def remnawave_node_tags(uuid: str):
        """Назначить ноде существующие теги без перезагрузки дашборда."""
        try:
            payload = await request.get_json(silent=True) or {}
        except Exception:
            payload = {}

        raw_tags = payload.get('tags')
        if raw_tags is None:
            raw_tags = []
        if not isinstance(raw_tags, list):
            return jsonify({'ok': False, 'error': 'tags должен быть списком'}), 400

        try:
            await app_conf.load_settings()
            from remnawave_manager import remnawave_manager_instance

            ok, err, mapped = await remnawave_manager_instance.update_node_tags(uuid, raw_tags)
            if not ok:
                return jsonify({'ok': False, 'error': err or 'Не удалось сохранить теги'}), 502
            tags = (mapped or {}).get('tags') if mapped else remnawave_manager_instance._map_node_tags(raw_tags)
            return jsonify({'ok': True, 'tags': tags or []}), 200
        except Exception as e:
            logger.error(f"Remnawave node tags error: {type(e).__name__}: {e}")
            import traceback
            traceback.print_exc()
            return jsonify({'ok': False, 'error': str(e)}), 500

    @admin_bp_instance.route('/api/remnawave/nodes/<uuid>/renewal-date', methods=['POST'])
    async def remnawave_node_renewal_date(uuid: str):
        """Обновить дату продления во внутреннем имени ноды ([DD.MM.YYYY])."""
        try:
            payload = await request.get_json(silent=True) or {}
        except Exception:
            payload = {}

        date_raw = (payload.get('date') or '').strip()
        if not date_raw:
            return jsonify({'ok': False, 'error': 'Укажите date (YYYY-MM-DD)'}), 400

        try:
            renewal = date.fromisoformat(date_raw[:10])
        except ValueError:
            return jsonify({'ok': False, 'error': 'Неверный формат date, нужен YYYY-MM-DD'}), 400

        current_name = (payload.get('name') or '').strip()

        try:
            await app_conf.load_settings()
            from remnawave_manager import remnawave_manager_instance

            if not current_name:
                one = await remnawave_manager_instance.get_node_by_uuid(uuid)
                if not one:
                    return jsonify({'ok': False, 'error': 'Нода не найдена'}), 404
                current_name = one.get('name') or ''

            new_name = _apply_renewal_date_to_node_name(current_name, renewal)
            if len(new_name) > _REMNAWAVE_NODE_NAME_MAX_LEN:
                return jsonify({
                    'ok': False,
                    'error': (
                        f'Имя после изменения ({len(new_name)} симв.) длиннее лимита Remnawave '
                        f'({_REMNAWAVE_NODE_NAME_MAX_LEN}). Сократите название ноды.'
                    ),
                }), 400

            ok, err = await remnawave_manager_instance.update_node_name(uuid, new_name)
            if not ok:
                return jsonify({'ok': False, 'error': err or 'Не удалось обновить имя'}), 502

            return jsonify({'ok': True, **_renewal_fields_from_name(new_name)}), 200
        except Exception as e:
            logger.error(f"Remnawave renewal-date error: {type(e).__name__}: {e}")
            import traceback
            traceback.print_exc()
            return jsonify({'ok': False, 'error': str(e)}), 500

    @admin_bp_instance.route('/api/remnawave/nodes/<uuid>/hosts', methods=['GET'])
    async def remnawave_node_hosts(uuid: str):
        """Хосты, у которых эта нода есть в привязке."""
        try:
            await app_conf.load_settings()
            from remnawave_manager import remnawave_manager_instance

            hosts, err = await remnawave_manager_instance.get_all_hosts()
            if hosts is None:
                return jsonify({'ok': False, 'error': err or 'Не удалось загрузить хосты'}), 502
            bound = []
            for host in _hosts_bound_to_node(hosts, uuid):
                other = len(_host_node_ids(host)) - 1
                bound.append({
                    'uuid': host.get('uuid') or '',
                    'remark': host.get('remark') or '',
                    'address': host.get('address') or '',
                    'port': int(host.get('port') or 0),
                    'is_disabled': bool(host.get('is_disabled')),
                    'is_hidden': bool(host.get('is_hidden')),
                    'other_nodes': other if other > 0 else 0,
                })
            bound.sort(key=lambda item: ((item.get('remark') or '').casefold(), item.get('port') or 0))
            return jsonify({'ok': True, 'hosts': bound})
        except Exception as e:
            logger.error(f"Remnawave node hosts error: {type(e).__name__}: {e}")
            return jsonify({'ok': False, 'error': str(e)}), 500

    @admin_bp_instance.route('/api/remnawave/nodes/<uuid>/name', methods=['POST'])
    async def remnawave_node_rename(uuid: str):
        """Имя, страна, адрес, порт и SOCKS ноды. Опционально — адрес и порт её хостов."""
        try:
            payload = await request.get_json(silent=True) or {}
        except Exception:
            payload = {}

        name = (payload.get('name') or '').strip()
        if len(name) < 3:
            return jsonify({'ok': False, 'error': 'Имя не короче 3 символов'}), 400
        if len(name) > _REMNAWAVE_NODE_NAME_MAX_LEN:
            return jsonify({
                'ok': False,
                'error': f'Имя длиннее {_REMNAWAVE_NODE_NAME_MAX_LEN} символов',
            }), 400

        country = (payload.get('country_code') or '').strip().upper()[:2]
        if country and not re.fullmatch(r'[A-Z]{2}', country):
            return jsonify({'ok': False, 'error': 'Код страны — две латинские буквы'}), 400

        address = (payload.get('address') or '').strip()
        if len(address) < 2:
            return jsonify({'ok': False, 'error': 'Адрес не короче 2 символов'}), 400
        if len(address) > 255:
            return jsonify({'ok': False, 'error': 'Адрес длиннее 255 символов'}), 400

        try:
            port = int(payload.get('port'))
        except (TypeError, ValueError):
            return jsonify({'ok': False, 'error': 'Порт — число от 1 до 65535'}), 400
        if port < 1 or port > 65535:
            return jsonify({'ok': False, 'error': 'Порт — число от 1 до 65535'}), 400

        proxy = (payload.get('proxy_url') or '').strip()
        if proxy and not _NODE_SOCKS_RE.fullmatch(proxy):
            return jsonify({
                'ok': False,
                'error': 'SOCKS в формате socks5://хост:порт',
            }), 400
        clear_proxy = bool(payload.get('clear_proxy')) and not proxy

        raw_hosts = payload.get('hosts')
        if raw_hosts is None:
            raw_hosts = []
        if not isinstance(raw_hosts, list):
            return jsonify({'ok': False, 'error': 'hosts должен быть списком'}), 400
        if len(raw_hosts) > 200:
            return jsonify({'ok': False, 'error': 'Слишком много хостов в одном сохранении'}), 400

        try:
            await app_conf.load_settings()
            from remnawave_manager import remnawave_manager_instance

            host_updates = []
            if raw_hosts:
                all_hosts, herr = await remnawave_manager_instance.get_all_hosts()
                if all_hosts is None:
                    return jsonify({'ok': False, 'error': herr or 'Не удалось проверить хосты'}), 502
                bound = {
                    str(host.get('uuid') or '').lower(): host
                    for host in _hosts_bound_to_node(all_hosts, uuid)
                    if host.get('uuid')
                }
                for item in raw_hosts:
                    if not isinstance(item, dict):
                        return jsonify({'ok': False, 'error': 'Некорректная запись хоста'}), 400
                    hid = str(item.get('uuid') or '').strip()
                    remark = str(item.get('remark') or hid or 'хост').strip()[:80]
                    current = bound.get(hid.lower())
                    if not current:
                        return jsonify({
                            'ok': False,
                            'error': f'«{remark}» не привязан к этой ноде',
                        }), 400
                    host_address = str(item.get('address') or '').strip()
                    if len(host_address) < 2 or len(host_address) > 255:
                        return jsonify({
                            'ok': False,
                            'error': f'Адрес хоста «{remark}» — от 2 до 255 символов',
                        }), 400
                    try:
                        host_port = int(item.get('port'))
                    except (TypeError, ValueError):
                        host_port = 0
                    if host_port < 1 or host_port > 65535:
                        return jsonify({
                            'ok': False,
                            'error': f'Порт хоста «{remark}» — число от 1 до 65535',
                        }), 400
                    same_address = (current.get('address') or '') == host_address
                    same_port = int(current.get('port') or 0) == host_port
                    if same_address and same_port:
                        continue
                    host_updates.append({
                        'uuid': hid,
                        'remark': remark,
                        'address': host_address,
                        'port': host_port,
                    })

            ok, err = await remnawave_manager_instance.update_node_name(
                uuid,
                name,
                country_code=country or None,
                address=address,
                port=port,
                proxy_url=proxy or None,
                clear_proxy=clear_proxy,
            )
            if not ok:
                return jsonify({'ok': False, 'error': err or 'Не удалось обновить ноду'}), 502

            hosts_updated = 0
            hosts_failed = []
            for item in host_updates:
                updated, uerr = await remnawave_manager_instance.update_host_fields(
                    item['uuid'],
                    address=item['address'],
                    port=item['port'],
                )
                if uerr or not updated:
                    hosts_failed.append({
                        'remark': item['remark'],
                        'error': uerr or 'Не удалось сохранить хост',
                    })
                else:
                    hosts_updated += 1

            return jsonify({
                'ok': True,
                'country_code': country,
                'address': address,
                'port': port,
                'proxy_url': proxy,
                'hosts_updated': hosts_updated,
                'hosts_failed': hosts_failed,
                **_renewal_fields_from_name(name),
            }), 200
        except Exception as e:
            logger.error(f"Remnawave node rename error: {type(e).__name__}: {e}")
            return jsonify({'ok': False, 'error': str(e)}), 500

    @admin_bp_instance.route('/api/remnawave/nodes/restart-all', methods=['POST'])
    async def remnawave_nodes_restart_all():
        # body: { "force_restart": true|false }
        try:
            payload = await request.get_json(silent=True) or {}
        except Exception:
            payload = {}
        force = bool(payload.get('force_restart', False))
        try:
            await app_conf.load_settings()
            from remnawave_manager import remnawave_manager_instance
            ok, err = await remnawave_manager_instance.restart_all_nodes(force_restart=force)
            if ok:
                return jsonify({'ok': True}), 200
            return jsonify({'ok': False, 'error': err or 'Неизвестная ошибка'}), 502
        except Exception as e:
            logger.error(f"Remnawave restart-all error: {type(e).__name__}: {e}")
            import traceback
            traceback.print_exc()
            return jsonify({'ok': False, 'error': str(e)}), 500

    # ---- Карточка клиента Remnawave (для user_details) -----------------------

    @admin_bp_instance.route('/api/remnawave/user/<int:telegram_id>/card', methods=['GET'])
    async def remnawave_user_card(telegram_id: int):
        """Общая инфа клиента + трафик по нодам (всё время и за сутки)."""
        try:
            await app_conf.load_settings()
            from remnawave_manager import remnawave_manager_instance
            from datetime import datetime, timezone

            card = await remnawave_manager_instance.get_user_card(telegram_id)
            user_ref = (card or {}).get('id') or (card or {}).get('uuid')
            if not card or not user_ref:
                return jsonify({'ok': False, 'error': 'not_found'}), 404

            today = datetime.now(timezone.utc).strftime('%Y-%m-%d')

            nodes_total = await remnawave_manager_instance.get_user_node_usage(user_ref, '2020-01-01', today)
            nodes_today = await remnawave_manager_instance.get_user_node_usage(user_ref, today, today)

            from src.panel_tags import paid_tag, trial_tag
            tag_options = {t for t in (trial_tag(), paid_tag()) if t}
            tag_options.update(await remnawave_manager_instance.get_all_user_tags())

            return jsonify({
                'ok': True,
                'card': card,
                'tag_options': sorted(tag_options),
                'nodes_total': nodes_total,
                'nodes_today': nodes_today,
                'sum_total': sum(int(n.get('total') or 0) for n in nodes_total),
                'sum_today': sum(int(n.get('total') or 0) for n in nodes_today),
            })
        except Exception as e:
            logger.error(f"remnawave_user_card error: {type(e).__name__}: {e}")
            return jsonify({'ok': False, 'error': str(e)}), 500

    @admin_bp_instance.route('/api/remnawave/user/<int:telegram_id>/tag', methods=['POST'])
    async def remnawave_user_tag(telegram_id: int):
        """Сменить тег клиента в панели (TRIAL / PAID / свой)."""
        from src.panel_tags import TAG_RE
        data = await request.get_json(silent=True) or {}
        tag = str(data.get('tag') or '').strip().upper()
        if not TAG_RE.fullmatch(tag):
            return jsonify({'ok': False, 'error': 'Тег: A–Z, 0–9 и _, до 16 символов'}), 400
        try:
            await app_conf.load_settings()
            from remnawave_manager import remnawave_manager_instance

            if not await remnawave_manager_instance.set_user_tag_for_telegram_id(telegram_id, tag):
                return jsonify({'ok': False, 'error': 'Панель не приняла тег или клиент не найден'}), 502
            logger.info(f"[ADMIN] тег {tag} для {telegram_id} (админ {session.get('admin_user_id')})")
            return jsonify({'ok': True, 'tag': tag})
        except Exception as e:
            logger.error(f"remnawave_user_tag error: {type(e).__name__}: {e}")
            return jsonify({'ok': False, 'error': str(e)}), 500

    @admin_bp_instance.route('/api/remnawave/user/<int:telegram_id>/ips', methods=['GET'])
    async def remnawave_user_ips(telegram_id: int):
        """Активные IP-сессии клиента по нодам (ip-control fetch-ips, джоба+поллинг)."""
        try:
            await app_conf.load_settings()
            from remnawave_manager import remnawave_manager_instance

            card = await remnawave_manager_instance.get_user_card(telegram_id)
            user_ref = (card or {}).get('id') or (card or {}).get('uuid')
            if not card or not user_ref:
                return jsonify({'ok': False, 'error': 'not_found'}), 404

            result = await remnawave_manager_instance.fetch_user_ips(user_ref)
            if not result.get('ok'):
                err = result.get('error') or 'failed'
                msg = result.get('message') or 'Не удалось получить IP.'
                if err == 'timeout':
                    return jsonify({'ok': False, 'error': 'pending', 'message': msg}), 202
                if err == 'forbidden':
                    return jsonify({
                        'ok': False,
                        'error': 'forbidden',
                        'message': (
                            msg
                            or 'Нет доступа. Scopes: connections:by-user, connections:by-user-result.'
                        ),
                    }), 403
                return jsonify({'ok': False, 'error': err, 'message': msg}), 502

            nodes = result.get('nodes') or []
            return jsonify({
                'ok': True,
                'nodes': _filter_fresh_node_ips(nodes),
                'window_sec': USER_IPS_ACTIVE_WINDOW_SEC,
            })
        except Exception as e:
            logger.error(f"remnawave_user_ips error: {type(e).__name__}: {e}")
            return jsonify({'ok': False, 'error': str(e)}), 500

    # ---- Wildcard-сертификаты (локальная библиотека для профилей) ---------------

    @admin_bp_instance.route('/api/remnawave/wildcard-certs', methods=['GET', 'POST'])
    async def remnawave_wildcard_certs():
        if request.method == 'GET':
            items = await _load_wildcard_certs()
            return jsonify({'ok': True, 'certs': [_wildcard_public(i) for i in items]})
        data = await request.get_json(silent=True) or {}
        try:
            domain = _normalize_wildcard_domain(data.get('domain'))
            certificate = _wildcard_pem(data.get('certificate'), 'certificate')
            key = _wildcard_pem(data.get('key'), 'key')
        except ValueError as e:
            return jsonify({'ok': False, 'error': str(e)}), 400
        items = await _load_wildcard_certs()
        if len(items) >= 40:
            return jsonify({'ok': False, 'error': 'Не больше 40 сертификатов'}), 400
        items.append({
            'id': str(uuid.uuid4()),
            'domain': domain,
            'certificate': certificate,
            'key': key,
            'hist': [],
        })
        await _save_wildcard_certs(items)
        return jsonify({'ok': True, 'certs': [_wildcard_public(i) for i in items]})

    @admin_bp_instance.route('/api/remnawave/wildcard-certs/<cert_id>', methods=['PUT', 'DELETE'])
    async def remnawave_wildcard_cert_item(cert_id: str):
        cid = str(cert_id or '').strip()
        items = await _load_wildcard_certs()
        item = next((i for i in items if i.get('id') == cid), None)
        if item is None:
            return jsonify({'ok': False, 'error': 'Сертификат не найден'}), 404
        if request.method == 'DELETE':
            items = [i for i in items if i is not item]
        else:
            data = await request.get_json(silent=True) or {}
            try:
                domain = _normalize_wildcard_domain(data.get('domain'))
                certificate = _wildcard_pem(data.get('certificate'), 'certificate')
                key = _wildcard_pem(data.get('key'), 'key')
            except ValueError as e:
                return jsonify({'ok': False, 'error': str(e)}), 400
            # Отпечатки прежних версий: по ним «Обновить в профилях» находит старое содержимое
            hist = list(item.get('hist') or [])
            for old in (item['certificate'], item['key']):
                h = _pem_hash(old)
                if h and h not in hist:
                    hist.append(h)
            item.update({'domain': domain, 'certificate': certificate, 'key': key, 'hist': hist[-6:]})
        await _save_wildcard_certs(items)
        return jsonify({'ok': True, 'certs': [_wildcard_public(i) for i in items]})

    @admin_bp_instance.route('/api/remnawave/wildcard-certs/<cert_id>/usage', methods=['GET', 'POST'])
    async def remnawave_wildcard_cert_usage(cert_id: str):
        """GET — где сертификат вставлен содержимым; POST — заменить на актуальный."""
        await app_conf.load_settings()
        cid = str(cert_id or '').strip()
        item = next((i for i in await _load_wildcard_certs() if i.get('id') == cid), None)
        if item is None:
            return jsonify({'ok': False, 'error': 'Сертификат не найден'}), 404
        profiles = await remnawave_manager_instance.get_config_profiles_full()
        if profiles is None:
            return jsonify({'ok': False, 'error': 'Не удалось загрузить профили из Remnawave'}), 502
        if request.method == 'GET':
            found = []
            for p in profiles:
                hits = _wildcard_scan_config(p.get('config'), item)
                if hits:
                    found.append({'uuid': p.get('uuid'), 'name': p.get('name'), 'inbounds': hits})
            return jsonify({'ok': True, 'profiles': found})

        data = await request.get_json(silent=True) or {}
        only = {str(u) for u in data.get('profiles') or []}
        updated, errors = [], []
        for p in profiles:
            if only and p.get('uuid') not in only:
                continue
            config = json.loads(json.dumps(p.get('config') or {}))
            hits = _wildcard_scan_config(config, item, apply=True)
            changed = [h['tag'] for h in hits if not h['same']]
            if not changed:
                continue
            res, err = await remnawave_manager_instance.update_config_profile(p.get('uuid'), config=config)
            if res:
                updated.append({'uuid': p.get('uuid'), 'name': p.get('name'), 'inbounds': changed})
            else:
                errors.append(f"{p.get('name') or p.get('uuid')}: {err or 'ошибка обновления'}")
        logger.info(f'[REMNAWAVE] wildcard *.{item["domain"]}: обновлено профилей {len(updated)}, ошибок {len(errors)}')
        return jsonify({'ok': not errors, 'updated': updated, 'errors': errors,
                        'error': '; '.join(errors) if errors else None})

    # ---- Config profiles (GUI-редактор) ----------------------------------------

    @admin_bp_instance.route('/remnawave/profiles', methods=['GET'])
    async def remnawave_profiles_list():
        await app_conf.load_settings()
        from remnawave_manager import remnawave_manager_instance

        error = None
        profiles = []
        profile_groups = []
        base_url = app_conf.get('remnawave_base_url', '')
        api_token = app_conf.get('remnawave_api_token', '')
        if not base_url or not api_token:
            error = 'Укажите Remnawave Base URL и API Token в настройках.'
        else:
            loaded = await remnawave_manager_instance.get_config_profiles_full()
            if loaded is None:
                error = 'Не удалось загрузить профили из Remnawave.'
            else:
                profiles = loaded
                try:
                    profile_groups = await _annotate_profiles_by_squad_groups(profiles)
                except Exception as e:
                    logger.warning(f'[REMNAWAVE] profile groups: {type(e).__name__}: {e}')
                    profile_groups = [{'id': 'all', 'label': 'Все профили', 'count': len(profiles)}]

        return await render_template(
            'remnawave_profiles.html',
            profiles=profiles,
            profile_groups=profile_groups,
            error=error,
        )

    @admin_bp_instance.route('/remnawave/profiles/new', methods=['GET'])
    async def remnawave_profile_new():
        await app_conf.load_settings()
        import json as _json
        return await render_template(
            'remnawave_profile_edit.html',
            mode='new',
            profile_uuid='',
            profile_name='',
            profile_config_json=_json.dumps(DEFAULT_RW_PROFILE_CONFIG, ensure_ascii=False, indent=2),
            error=None,
        )

    @admin_bp_instance.route('/remnawave/profiles/<profile_uuid>/edit', methods=['GET'])
    async def remnawave_profile_edit(profile_uuid: str):
        await app_conf.load_settings()
        import json as _json
        from remnawave_manager import remnawave_manager_instance

        profile = await remnawave_manager_instance.get_config_profile(profile_uuid)
        if not profile:
            await flash('Профиль не найден.', 'danger')
            return redirect(url_for('admin.remnawave_profiles_list'))

        cfg = profile.get('config') or DEFAULT_RW_PROFILE_CONFIG
        return await render_template(
            'remnawave_profile_edit.html',
            mode='edit',
            profile_uuid=profile.get('uuid') or profile_uuid,
            profile_name=profile.get('name') or '',
            profile_config_json=_json.dumps(cfg, ensure_ascii=False, indent=2),
            profile_meta=profile,
            error=None,
        )

    @admin_bp_instance.route('/api/remnawave/profiles', methods=['POST'])
    async def remnawave_profile_create_api():
        try:
            await app_conf.load_settings()
            from remnawave_manager import remnawave_manager_instance

            data = await request.get_json(silent=True) or {}
            name = (data.get('name') or '').strip()
            config = data.get('config')
            if not name:
                return jsonify({'ok': False, 'error': 'Укажите имя профиля'}), 400
            if not isinstance(config, dict):
                return jsonify({'ok': False, 'error': 'config должен быть объектом JSON'}), 400

            created, err = await remnawave_manager_instance.create_config_profile(name, config)
            if not created:
                return jsonify({'ok': False, 'error': err or 'Ошибка создания'}), 502
            return jsonify({'ok': True, 'profile': created})
        except Exception as e:
            logger.error(f"remnawave_profile_create_api: {type(e).__name__}: {e}")
            return jsonify({'ok': False, 'error': str(e)}), 500

    @admin_bp_instance.route('/api/remnawave/profiles/<profile_uuid>', methods=['GET', 'PUT', 'DELETE'])
    async def remnawave_profile_api(profile_uuid: str):
        try:
            await app_conf.load_settings()
            from remnawave_manager import remnawave_manager_instance

            if request.method == 'GET':
                profile = await remnawave_manager_instance.get_config_profile(profile_uuid)
                if not profile:
                    return jsonify({'ok': False, 'error': 'not_found'}), 404
                return jsonify({'ok': True, 'profile': profile})

            if request.method == 'DELETE':
                ok, err = await remnawave_manager_instance.delete_config_profile(profile_uuid)
                if not ok:
                    return jsonify({'ok': False, 'error': err or 'Ошибка удаления'}), 502
                return jsonify({'ok': True})

            data = await request.get_json(silent=True) or {}
            name = data.get('name')
            config = data.get('config')
            if name is not None:
                name = str(name).strip()
                if not name:
                    return jsonify({'ok': False, 'error': 'Имя не может быть пустым'}), 400
            if config is not None and not isinstance(config, dict):
                return jsonify({'ok': False, 'error': 'config должен быть объектом JSON'}), 400

            updated, err = await remnawave_manager_instance.update_config_profile(
                profile_uuid,
                name=name,
                config=config,
            )
            if not updated:
                return jsonify({'ok': False, 'error': err or 'Ошибка обновления'}), 502
            return jsonify({'ok': True, 'profile': updated})
        except Exception as e:
            logger.error(f"remnawave_profile_api({profile_uuid}): {type(e).__name__}: {e}")
            return jsonify({'ok': False, 'error': str(e)}), 500

    @admin_bp_instance.route('/api/remnawave/profiles/x25519', methods=['POST'])
    async def remnawave_profile_x25519_api():
        """Генерация пары ключей Reality через Remnawave API."""
        try:
            await app_conf.load_settings()
            from remnawave_manager import remnawave_manager_instance

            priv, pub, err = await remnawave_manager_instance.generate_x25519_keypair()
            if not priv:
                return jsonify({'ok': False, 'error': err or 'Не удалось сгенерировать ключи'}), 502
            return jsonify({'ok': True, 'privateKey': priv, 'publicKey': pub})
        except Exception as e:
            logger.error(f"remnawave_profile_x25519_api: {type(e).__name__}: {e}")
            return jsonify({'ok': False, 'error': str(e)}), 500

    @admin_bp_instance.route('/api/remnawave/profiles/vlessenc', methods=['POST'])
    async def remnawave_profile_vlessenc_api():
        """Пара decryption/encryption для VLESS Encryption (как xray vlessenc)."""
        try:
            data = await request.get_json(silent=True) or {}
            from web_admin.core.xray_keygen import generate_vless_encryption

            result = generate_vless_encryption(
                variant=(data.get('variant') or 'x25519').strip().lower(),
                method=(data.get('method') or 'native').strip().lower(),
                handshake=(data.get('handshake') or '').strip() or None,
                server_ticket=(data.get('serverTicket') or '').strip() or None,
                client_ticket=(data.get('clientTicket') or '').strip() or None,
                padding=data.get('padding', True) is not False,
            )
            return jsonify({'ok': True, **result})
        except Exception as e:
            logger.error(f"remnawave_profile_vlessenc_api: {type(e).__name__}: {e}")
            return jsonify({'ok': False, 'error': str(e)}), 500

    @admin_bp_instance.route('/api/remnawave/profiles/mldsa65', methods=['POST'])
    async def remnawave_profile_mldsa65_api():
        """Пара ML-DSA-65 (seed/verify) для REALITY."""
        try:
            from web_admin.core.xray_keygen import generate_mldsa65

            result = generate_mldsa65()
            return jsonify({'ok': True, **result})
        except Exception as e:
            logger.error(f"remnawave_profile_mldsa65_api: {type(e).__name__}: {e}")
            return jsonify({'ok': False, 'error': str(e)}), 500

    @admin_bp_instance.route('/api/remnawave/profiles/warp', methods=['POST'])
    async def remnawave_profile_warp_api():
        """Регистрация Cloudflare WARP и готовый WireGuard-аутбаунд."""
        try:
            from web_admin.core.warp import register_warp

            result = await register_warp()
            return jsonify({'ok': True, **result})
        except Exception as e:
            logger.error(f"remnawave_profile_warp_api: {type(e).__name__}: {e}")
            return jsonify({'ok': False, 'error': str(e)}), 502

    @admin_bp_instance.route('/api/remnawave/profiles/outbound-check', methods=['POST'])
    async def remnawave_profile_outbound_check_api():
        """Проверка аутбаундов через временный локальный Xray."""
        from web_admin.core.outbound_check import OutboundCheckError, check_outbounds

        data = await request.get_json(silent=True) or {}
        outbounds, via = data.get('outbounds') or [], data.get('via') or None
        try:
            checker_id = int(data.get('checker_id') or 0)
        except (TypeError, ValueError):
            checker_id = 0
        try:
            if checker_id:
                from web_admin.core.outbound_checkers import remote_check

                results, source = await remote_check(checker_id, outbounds, via)
                return jsonify({'ok': True, 'results': results, 'source': source})
            results = await check_outbounds(outbounds, via=via)
            return jsonify({'ok': True, 'results': results, 'source': {'id': 0, 'name': 'Сервер бота'}})
        except OutboundCheckError as e:
            return jsonify({'ok': False, 'error': str(e)}), 400
        except Exception as e:
            logger.error(f"remnawave_profile_outbound_check_api: {type(e).__name__}: {e}")
            return jsonify({'ok': False, 'error': 'Не удалось выполнить проверку'}), 500

    def _pia_error(action: str, exc: Exception):
        from web_admin.core.pia import PiaError

        if isinstance(exc, PiaError):
            return jsonify({'ok': False, 'error': str(exc)}), 400
        logger.error(f"remnawave_profile_pia_{action}: {type(exc).__name__}")
        return jsonify({'ok': False, 'error': 'Не удалось связаться с PIA'}), 502

    @admin_bp_instance.route('/api/remnawave/profiles/pia/account', methods=['POST'])
    async def remnawave_profile_pia_account():
        """Есть ли живой токен PIA в памяти процесса. Токен наружу не отдаём."""
        from web_admin.core.pia import account_view, saved_credentials

        return jsonify({
            'ok': True,
            'account': account_view(),
            'saved': await saved_credentials(),
        })

    @admin_bp_instance.route('/api/remnawave/profiles/pia/proxy', methods=['POST'])
    async def remnawave_profile_pia_proxy():
        """Сохранить или убрать HTTP/SOCKS для регистрации ключа на :1337."""
        try:
            from web_admin.core.pia import save_proxy

            data = await request.get_json(silent=True) or {}
            hint = await save_proxy(data.get('proxy') or '', clear=bool(data.get('clear')))
            return jsonify({'ok': True, 'proxyHint': hint})
        except Exception as e:
            return _pia_error('proxy', e)

    @admin_bp_instance.route('/api/remnawave/profiles/pia/login', methods=['POST'])
    async def remnawave_profile_pia_login():
        """Вход в PIA. Логин, пароль и прокси пишутся в настройки. Пароль в ответ не отдаём."""
        try:
            from web_admin.core.pia import login, saved_credentials

            data = await request.get_json(silent=True) or {}
            account = await login(
                data.get('username') or '',
                data.get('password') or '',
                data.get('proxy') or '',
            )
            return jsonify({'ok': True, 'account': account, 'saved': await saved_credentials()})
        except Exception as e:
            return _pia_error('login', e)

    @admin_bp_instance.route('/api/remnawave/profiles/pia/clear', methods=['POST'])
    async def remnawave_profile_pia_clear():
        """Стирает сохранённые логин, пароль и прокси PIA."""
        try:
            from web_admin.core.pia import clear_saved

            await clear_saved()
            return jsonify({'ok': True, 'saved': {'username': '', 'hasPassword': False, 'hasProxy': False}})
        except Exception as e:
            return _pia_error('clear', e)

    @admin_bp_instance.route('/api/remnawave/profiles/pia/logout', methods=['POST'])
    async def remnawave_profile_pia_logout():
        from web_admin.core.pia import logout

        logout()
        return jsonify({'ok': True})

    @admin_bp_instance.route('/api/remnawave/profiles/pia/countries', methods=['POST'])
    async def remnawave_profile_pia_countries():
        try:
            from web_admin.core.pia import countries

            return jsonify({'ok': True, 'countries': await countries()})
        except Exception as e:
            return _pia_error('countries', e)

    @admin_bp_instance.route('/api/remnawave/profiles/pia/servers', methods=['POST'])
    async def remnawave_profile_pia_servers():
        try:
            from web_admin.core.pia import servers

            data = await request.get_json(silent=True) or {}
            return jsonify({'ok': True, **await servers(data.get('countryCode') or '')})
        except Exception as e:
            return _pia_error('servers', e)

    @admin_bp_instance.route('/api/remnawave/profiles/pia/refresh', methods=['POST'])
    async def remnawave_profile_pia_refresh():
        """Новые ключи для всех PIA-аутбаундов профиля. Теги прежние, профиль не сохраняется."""
        try:
            from web_admin.core.pia import refresh_outbounds

            data = await request.get_json(silent=True) or {}
            results = await refresh_outbounds(data.get('outbounds') or [])
            return jsonify({'ok': True, 'results': results})
        except Exception as e:
            return _pia_error('refresh', e)

    @admin_bp_instance.route('/api/remnawave/profiles/pia/add', methods=['POST'])
    async def remnawave_profile_pia_add():
        """Регистрация WireGuard-ключа на сервере PIA и готовый аутбаунд."""
        try:
            from web_admin.core.pia import add_key

            data = await request.get_json(silent=True) or {}
            result = await add_key(
                data.get('hostname') or '',
                data.get('proxy') or '',
                data.get('regionId') or '',
            )
            return jsonify({'ok': True, **result})
        except Exception as e:
            return _pia_error('add', e)

    # ---- SSH-установка Remnawave Node ----------------------------------------

    @admin_bp_instance.route('/api/remnawave/config-profiles', methods=['GET'])
    async def remnawave_config_profiles_api():
        """Список config profiles + inbounds для формы установки ноды."""
        try:
            await app_conf.load_settings()
            from remnawave_manager import remnawave_manager_instance

            profiles = await remnawave_manager_instance.get_config_profiles_list()
            if profiles is None:
                return jsonify({'ok': False, 'error': 'Не удалось загрузить профили'}), 502
            return jsonify({'ok': True, 'profiles': profiles})
        except Exception as e:
            logger.error(f"remnawave_config_profiles_api: {type(e).__name__}: {e}")
            return jsonify({'ok': False, 'error': str(e)}), 500

    @admin_bp_instance.route('/api/remnawave/firewall-peers', methods=['GET'])
    async def remnawave_firewall_peers():
        """IP RM-Only и панели для подсказки в правилах файрвола ноды."""
        try:
            from web_admin.core.rw_node_firewall import firewall_peer_addresses
            peers = await firewall_peer_addresses()
            return jsonify({'ok': True, **peers})
        except Exception as e:
            logger.warning(f'[REMNAWAVE] firewall peers: {type(e).__name__}: {e}')
            return jsonify({'ok': False, 'error': 'Не удалось определить IP'}), 500

    @admin_bp_instance.route('/api/remnawave/nodes/install-via-ssh', methods=['POST'])
    async def remnawave_node_install_via_ssh():
        """Запуск фоновой установки Remnawave Node по SSH."""
        import asyncio
        import uuid as uuid_mod

        try:
            from web_admin.core.rw_node_ssh_installer import rw_node_ssh_installer

            data = await request.get_json(silent=True) or {}
            host = (data.get('host') or data.get('ssh_host') or '').strip()
            ssh_port = int(data.get('ssh_port') or 22)
            ssh_username = (data.get('ssh_username') or 'root').strip()
            ssh_password = (data.get('ssh_password') or '').strip() or None
            ssh_private_key = (data.get('ssh_private_key') or '').strip() or None
            auth_method = (data.get('ssh_auth_method') or 'password').strip().lower()
            ssh_use_sudo_raw = data.get('ssh_use_sudo', False)
            if isinstance(ssh_use_sudo_raw, str):
                ssh_use_sudo = ssh_use_sudo_raw.lower() in ('1', 'true', 'yes', 'on')
            else:
                ssh_use_sudo = bool(ssh_use_sudo_raw)
            if auth_method != 'key':
                ssh_use_sudo = False

            node_name = (data.get('node_name') or '').strip()
            node_address = (data.get('node_address') or host).strip()
            node_port = int(data.get('node_port') or 2222)
            country_code = (data.get('country_code') or 'XX').strip().upper()[:2]
            install_mode = (data.get('install_mode') or 'node_only').strip().lower()
            template_key = (data.get('template_key') or '').strip() or None
            host_remark = (data.get('host_remark') or '').strip() or None
            host_enabled = data.get('host_enabled', True)
            if isinstance(host_enabled, str):
                host_enabled = host_enabled.lower() in ('1', 'true', 'yes', 'on')

            tls_domain = (data.get('tls_domain') or '').strip().lower() or None
            from web_admin.core.rw_node_ssh_installer import normalize_node_image_tag
            node_image_tag = normalize_node_image_tag(data.get('node_image_tag') or data.get('image_tag'))
            provider_uuid = (data.get('provider_uuid') or '').strip() or None
            raw_tags = data.get('tags') if isinstance(data.get('tags'), list) else []
            firewall_rules = (data.get('firewall_rules') or '').strip()
            disable_ipv6_raw = data.get('disable_ipv6', False)
            if isinstance(disable_ipv6_raw, str):
                disable_ipv6 = disable_ipv6_raw.lower() in ('1', 'true', 'yes', 'on')
            else:
                disable_ipv6 = bool(disable_ipv6_raw)

            config_profile_uuid = (data.get('config_profile_uuid') or '').strip()
            inbound_uuids = data.get('inbound_uuids') or []

            if not host:
                return jsonify({'ok': False, 'error': 'Укажите SSH host'}), 400
            if not node_name or len(node_name) < 3:
                return jsonify({'ok': False, 'error': 'Внутреннее имя: минимум 3 символа'}), 400
            if len(node_name) > 30:
                return jsonify({'ok': False, 'error': 'Внутреннее имя: максимум 30 символов'}), 400
            if not node_address:
                return jsonify({'ok': False, 'error': 'Укажите адрес ноды для панели'}), 400

            if install_mode == 'full_stack':
                from web_admin.core.rw_node_ssh_templates import AVAILABLE_TEMPLATES, TEMPLATES_NEED_TLS
                if not template_key or template_key not in AVAILABLE_TEMPLATES:
                    return jsonify({'ok': False, 'error': 'Выберите поддерживаемый шаблон профиля'}), 400
                if template_key in TEMPLATES_NEED_TLS:
                    if not tls_domain or len(tls_domain) > 253 or '.' not in tls_domain:
                        return jsonify({'ok': False, 'error': 'Укажите домен (A-запись → IP сервера)'}), 400
                    if tls_domain.startswith('http') or '/' in tls_domain:
                        return jsonify({'ok': False, 'error': 'Домен без http:// и без /'}), 400
                if not host_remark or len(host_remark) > 40:
                    return jsonify({'ok': False, 'error': 'Имя хоста: от 1 до 40 символов'}), 400
                config_profile_uuid = ''
                inbound_uuids = []
            else:
                if not config_profile_uuid:
                    return jsonify({'ok': False, 'error': 'Выберите config profile'}), 400
                if not isinstance(inbound_uuids, list) or not inbound_uuids:
                    return jsonify({'ok': False, 'error': 'Выберите хотя бы один inbound'}), 400
                if tls_domain:
                    if len(tls_domain) > 253 or '.' not in tls_domain:
                        return jsonify({'ok': False, 'error': 'Некорректный домен для SSL'}), 400
                    if tls_domain.startswith('http') or '/' in tls_domain:
                        return jsonify({'ok': False, 'error': 'Домен без http:// и без /'}), 400

            if provider_uuid:
                try:
                    uuid_mod.UUID(provider_uuid)
                except ValueError:
                    return jsonify({'ok': False, 'error': 'Некорректный провайдер'}), 400
            from remnawave_manager import remnawave_manager_instance as _rw_mgr
            node_tags = _rw_mgr._map_node_tags(raw_tags)
            if len(node_tags) > 10:
                return jsonify({'ok': False, 'error': 'Не больше 10 тегов на ноду'}), 400
            for tag in node_tags:
                if not _rw_mgr._NODE_TAG_RE.match(tag):
                    return jsonify({'ok': False, 'error': f'Недопустимый тег: {tag}'}), 400
            if firewall_rules:
                from web_admin.core.rw_node_firewall import parse_firewall_rules
                try:
                    if not parse_firewall_rules(firewall_rules):
                        firewall_rules = ''
                except ValueError as fw_err:
                    return jsonify({'ok': False, 'error': str(fw_err)}), 400

            if auth_method == 'key':
                if not ssh_private_key:
                    return jsonify({'ok': False, 'error': 'Вставьте приватный SSH-ключ (PEM)'}), 400
            elif not ssh_password:
                return jsonify({'ok': False, 'error': 'Укажите SSH пароль'}), 400

            await app_conf.load_settings()
            if not app_conf.get('remnawave_base_url') or not app_conf.get('remnawave_api_token'):
                return jsonify({'ok': False, 'error': 'Remnawave не настроен'}), 400

            task_id = str(uuid_mod.uuid4())
            asyncio.create_task(
                rw_node_ssh_installer.install_remnanode(
                    task_id,
                    host=host,
                    ssh_port=ssh_port,
                    ssh_username=ssh_username,
                    ssh_password=ssh_password,
                    ssh_private_key=ssh_private_key if auth_method == 'key' else None,
                    ssh_use_sudo=ssh_use_sudo,
                    node_name=node_name,
                    node_address=node_address,
                    node_port=node_port,
                    country_code=country_code,
                    config_profile_uuid=config_profile_uuid,
                    inbound_uuids=[str(u) for u in inbound_uuids],
                    install_mode=install_mode,
                    template_key=template_key,
                    host_remark=host_remark,
                    host_enabled=bool(host_enabled),
                    tls_domain=tls_domain,
                    node_image_tag=node_image_tag,
                    provider_uuid=provider_uuid,
                    node_tags=node_tags,
                    firewall_rules=firewall_rules or None,
                    disable_ipv6=disable_ipv6,
                )
            )
            return jsonify({'ok': True, 'task_id': task_id, 'message': 'Установка запущена'})
        except Exception as e:
            logger.error(f"remnawave_node_install_via_ssh: {type(e).__name__}: {e}", exc_info=True)
            return jsonify({'ok': False, 'error': str(e)}), 500

    @admin_bp_instance.route('/api/remnawave/nodes/image-tags', methods=['GET'])
    async def remnawave_node_image_tags_api():
        """Список тегов образа remnawave/node (latest + релизы GitHub)."""
        try:
            from web_admin.core.rw_node_ssh_installer import DEFAULT_NODE_IMAGE_TAG, fetch_node_image_tags

            tags = await fetch_node_image_tags()
            return jsonify({'ok': True, 'default': DEFAULT_NODE_IMAGE_TAG, 'tags': tags})
        except Exception as e:
            logger.error(f"remnawave_node_image_tags_api: {type(e).__name__}: {e}")
            return jsonify({'ok': True, 'default': 'latest', 'tags': ['latest']})

    @admin_bp_instance.route('/api/remnawave/nodes/install-status/<task_id>', methods=['GET'])
    async def remnawave_node_install_status(task_id: str):
        """Статус SSH-установки Remnawave Node."""
        try:
            from web_admin.core.rw_node_ssh_installer import rw_node_ssh_installer

            status = rw_node_ssh_installer.get_task_status(task_id)
            if not status:
                return jsonify({'ok': False, 'error': 'Задача не найдена'}), 404
            return jsonify({
                'ok': True,
                'status': status.get('status', 'unknown'),
                'progress': status.get('progress', 0),
                'message': status.get('message', ''),
                'logs': status.get('logs', []),
                'error': status.get('error'),
                'result': status.get('result'),
            })
        except Exception as e:
            logger.error(f"remnawave_node_install_status: {type(e).__name__}: {e}")
            return jsonify({'ok': False, 'error': str(e)}), 500

    # ---- Внутренние сквады ------------------------------------------------------

    @admin_bp_instance.route('/remnawave/squads', methods=['GET'])
    async def remnawave_squads_page():
        await app_conf.load_settings()
        base_url = (app_conf.get('remnawave_base_url', '') or '').strip()
        api_token = (app_conf.get('remnawave_api_token', '') or '').strip()
        catalog = {'squads': [], 'profiles': [], 'groups': []}
        error = None
        if not base_url or not api_token:
            error = 'Remnawave не настроен. Откройте «Remnawave → Настройки».'
        else:
            try:
                catalog, error = await _load_squads_page_catalog()
            except Exception as e:
                logger.error(f'[REMNAWAVE] squads page: {type(e).__name__}: {e}')
                error = str(e)
        return await render_template(
            'remnawave_squads.html',
            catalog=catalog,
            error=error,
        )

    @admin_bp_instance.route('/api/remnawave/internal-squads', methods=['POST'])
    async def remnawave_internal_squad_create():
        data = await request.get_json(silent=True) or {}
        name = (data.get('name') or '').strip()
        err = _squad_name_error(name)
        if err:
            return jsonify({'ok': False, 'error': err}), 400
        inbound_uuids = _uuid_list(data.get('inboundUuids'))
        squad, api_err = await remnawave_manager_instance.create_internal_squad(name, inbound_uuids)
        if api_err or not squad:
            return jsonify({'ok': False, 'error': api_err or 'Не удалось создать сквад'}), 400
        return jsonify({'ok': True, 'squad': squad})

    @admin_bp_instance.route('/api/remnawave/internal-squads/<squad_uuid>', methods=['PATCH'])
    async def remnawave_internal_squad_update(squad_uuid):
        data = await request.get_json(silent=True) or {}
        name = (data.get('name') or '').strip()
        err = _squad_name_error(name)
        if err:
            return jsonify({'ok': False, 'error': err}), 400
        if 'inboundUuids' not in data or not isinstance(data.get('inboundUuids'), list):
            return jsonify({'ok': False, 'error': 'Передайте список инбаундов'}), 400
        inbound_uuids = _uuid_list(data.get('inboundUuids'))
        squad, api_err = await remnawave_manager_instance.update_internal_squad(
            squad_uuid,
            name=name,
            inbound_uuids=inbound_uuids,
        )
        if api_err or not squad:
            return jsonify({'ok': False, 'error': api_err or 'Не удалось сохранить сквад'}), 400
        return jsonify({'ok': True, 'squad': squad})

    # ---- Шаблоны Xray JSON -----------------------------------------------------

    async def _xray_template_hosts():
        try:
            hosts, _err = await remnawave_manager_instance.get_all_hosts()
            return _hosts_for_xray_templates(hosts or [])
        except Exception as e:
            logger.warning(f'[REMNAWAVE] xray template hosts: {type(e).__name__}: {e}')
            return []

    @admin_bp_instance.route('/remnawave/xray-templates', methods=['GET'])
    async def remnawave_xray_templates_page():
        await app_conf.load_settings()
        base_url = (app_conf.get('remnawave_base_url', '') or '').strip()
        api_token = (app_conf.get('remnawave_api_token', '') or '').strip()
        cards = []
        error = None
        if not base_url or not api_token:
            error = 'Remnawave не настроен. Откройте «Remnawave → Настройки».'
        else:
            try:
                templates = await remnawave_manager_instance.get_xray_json_templates()
                hosts = await _xray_template_hosts()
                cards = _xray_template_cards(templates, hosts)
            except Exception as e:
                logger.error(f'[REMNAWAVE] xray templates page: {type(e).__name__}: {e}')
                error = str(e)
        return await render_template(
            'remnawave_xray_templates.html',
            templates=cards,
            error=error,
        )

    @admin_bp_instance.route('/remnawave/xray-templates/new', methods=['GET'])
    async def remnawave_xray_template_new():
        hosts = await _xray_template_hosts()
        return await render_template(
            'remnawave_xray_template_edit.html',
            mode='new',
            template={'uuid': '', 'name': '', 'templateJson': DEFAULT_XRAY_JSON_TEMPLATE},
            hosts=hosts,
            error=None,
        )

    @admin_bp_instance.route('/remnawave/xray-templates/<template_uuid>/edit', methods=['GET'])
    async def remnawave_xray_template_edit(template_uuid):
        template, err = await remnawave_manager_instance.get_xray_json_template(template_uuid)
        if err or not template:
            await flash(err or 'Шаблон не найден.', 'danger')
            return redirect(url_for('admin.remnawave_xray_templates_page'))
        hosts = await _xray_template_hosts()
        return await render_template(
            'remnawave_xray_template_edit.html',
            mode='edit',
            template=template,
            hosts=hosts,
            error=None,
        )

    @admin_bp_instance.route('/api/remnawave/xray-templates', methods=['POST'])
    async def remnawave_xray_template_create():
        data = await request.get_json(silent=True) or {}
        name = (data.get('name') or '').strip()
        err = _xray_template_name_error(name)
        if err:
            return jsonify({'ok': False, 'error': err}), 400
        template_json = data.get('templateJson')
        if not isinstance(template_json, dict):
            return jsonify({'ok': False, 'error': 'templateJson должен быть объектом JSON'}), 400
        template, api_err = await remnawave_manager_instance.create_xray_json_template(name, template_json)
        if api_err or not template:
            return jsonify({'ok': False, 'error': api_err or 'Не удалось создать шаблон'}), 400
        return jsonify({'ok': True, 'template': {'uuid': template.get('uuid'), 'name': template.get('name')}})

    @admin_bp_instance.route('/api/remnawave/xray-templates/<template_uuid>', methods=['PATCH', 'DELETE'])
    async def remnawave_xray_template_mutate(template_uuid):
        if request.method == 'DELETE':
            ok, api_err = await remnawave_manager_instance.delete_xray_json_template(template_uuid)
            if not ok:
                return jsonify({'ok': False, 'error': api_err or 'Не удалось удалить шаблон'}), 400
            return jsonify({'ok': True})
        data = await request.get_json(silent=True) or {}
        name = (data.get('name') or '').strip()
        err = _xray_template_name_error(name)
        if err:
            return jsonify({'ok': False, 'error': err}), 400
        template_json = data.get('templateJson')
        if not isinstance(template_json, dict):
            return jsonify({'ok': False, 'error': 'templateJson должен быть объектом JSON'}), 400
        template, api_err = await remnawave_manager_instance.update_xray_json_template(
            template_uuid,
            name=name,
            template_json=template_json,
        )
        if api_err or not template:
            return jsonify({'ok': False, 'error': api_err or 'Не удалось сохранить шаблон'}), 400
        return jsonify({'ok': True, 'template': {'uuid': template.get('uuid'), 'name': template.get('name')}})

    # ---- Хосты подписки --------------------------------------------------------

    @admin_bp_instance.route('/remnawave/hosts', methods=['GET'])
    async def remnawave_hosts_page():
        await app_conf.load_settings()
        base_url = (app_conf.get('remnawave_base_url', '') or '').strip()
        api_token = (app_conf.get('remnawave_api_token', '') or '').strip()
        catalog = {'hosts': [], 'profiles': [], 'nodes': [], 'squads': [], 'xrayTemplates': [], 'squadGroups': []}
        error = None
        if not base_url or not api_token:
            error = 'Remnawave не настроен. Откройте «Remnawave → Настройки».'
        else:
            try:
                catalog, error = await _load_hosts_editor_catalog()
            except Exception as e:
                logger.error(f'[REMNAWAVE] hosts page: {type(e).__name__}: {e}')
                error = str(e)
        return await render_template(
            'remnawave_hosts.html',
            catalog=catalog,
            error=error,
        )

    @admin_bp_instance.route('/api/remnawave/hosts/dns-index', methods=['GET'])
    async def remnawave_hosts_dns_index():
        """IP → домены из Cloudflare / Timeweb для подсказок SNI и Host."""
        from web_admin.core import dns_index

        enabled = await dns_index.is_enabled()
        ready = enabled and dns_index.has_credentials()
        st = dns_index.status()
        # Админку только что запустили — не ждём первого тика планировщика
        if ready and not st['updated_at'] and not st['running']:
            asyncio.create_task(dns_index.refresh())
        return jsonify({
            'ok': True,
            'enabled': enabled,
            'ready': ready,
            'status': st,
            'by_ip': dns_index.snapshot() if ready else {},
        })

    @admin_bp_instance.route('/api/remnawave/hosts', methods=['POST'])
    async def remnawave_hosts_create():
        data = await request.get_json(silent=True) or {}
        host, err = await remnawave_manager_instance.save_host(data)
        if err or not host:
            return jsonify({'ok': False, 'error': err or 'Не удалось создать хост'}), 400
        return jsonify({'ok': True, 'host': host})

    @admin_bp_instance.route('/api/remnawave/hosts/reorder', methods=['POST'])
    async def remnawave_hosts_reorder():
        data = await request.get_json(silent=True) or {}
        uuids = data.get('uuids')
        if not isinstance(uuids, list):
            return jsonify({'ok': False, 'error': 'Передайте uuids — порядок хостов'}), 400
        ok, err = await remnawave_manager_instance.reorder_hosts(uuids)
        if not ok:
            return jsonify({'ok': False, 'error': err or 'Не удалось сохранить порядок'}), 400
        return jsonify({'ok': True})

    @admin_bp_instance.route('/api/remnawave/hosts/bulk', methods=['POST'])
    async def remnawave_hosts_bulk():
        data = await request.get_json(silent=True) or {}
        uuids = data.get('uuids')
        if not isinstance(uuids, list):
            return jsonify({'ok': False, 'error': 'Передайте uuids — выбранные хосты'}), 400
        result, err = await remnawave_manager_instance.bulk_apply_hosts(
            uuids,
            data.get('action'),
            data.get('value'),
        )
        if err:
            return jsonify({'ok': False, 'error': err}), 400
        failed = result.get('failed') or []
        return jsonify({
            'ok': not failed,
            'updated': result.get('updated') or [],
            'deleted': result.get('deleted') or [],
            'failed': failed,
        })

    @admin_bp_instance.route('/api/remnawave/hosts/<host_uuid>', methods=['PATCH', 'DELETE'])
    async def remnawave_hosts_mutate(host_uuid):
        if request.method == 'DELETE':
            ok, err = await remnawave_manager_instance.delete_host(host_uuid)
            if not ok:
                return jsonify({'ok': False, 'error': err or 'Не удалось удалить хост'}), 400
            return jsonify({'ok': True})
        data = await request.get_json(silent=True) or {}
        host, err = await remnawave_manager_instance.save_host(data, host_uuid)
        if err or not host:
            return jsonify({'ok': False, 'error': err or 'Не удалось сохранить хост'}), 400
        return jsonify({'ok': True, 'host': host})

    # ---- Балансировка текстовых ключей (хосты) --------------------------------

    def _require_host_balancer_enabled():
        if app_conf.get('sub_link_dedup_enabled', '0') not in ('1', 'true', 'yes', 'on'):
            return jsonify({'ok': False, 'error': 'Включите «Балансировка текстовых ключей» в настройках Remnawave'}), 403
        return None

    @admin_bp_instance.route('/remnawave/host-balancer', methods=['GET'])
    async def remnawave_host_balancer_page():
        await app_conf.load_settings()
        if app_conf.get('sub_link_dedup_enabled', '0') not in ('1', 'true', 'yes', 'on'):
            await flash('Сначала включите «Балансировка текстовых ключей» в настройках Remnawave.', 'warning')
            return redirect(url_for('admin.remnawave_settings'))
        dedup_mode = app_conf.get('sub_link_dedup_mode', 'random') or 'random'
        try:
            threshold = int(app_conf.get('sub_link_dedup_online_threshold', '100') or 100)
        except (TypeError, ValueError):
            threshold = 100
        return await render_template(
            'remnawave_host_balancer.html',
            dedup_mode=dedup_mode.strip().lower(),
            online_threshold=threshold,
            error=None,
        )

    @admin_bp_instance.route('/api/remnawave/host-balancer/groups', methods=['GET'])
    async def remnawave_host_balancer_groups_api():
        await app_conf.load_settings()
        blocked = _require_host_balancer_enabled()
        if blocked:
            return blocked
        try:
            from remnawave_manager import remnawave_manager_instance
            from web_admin.core.remnawave_host_balancer import build_host_balancer_groups

            hosts, hosts_err = await remnawave_manager_instance.get_all_hosts()
            if hosts is None:
                return jsonify({
                    'ok': False,
                    'error': hosts_err or 'Не удалось загрузить хосты Remnawave',
                }), 502
            squads = await remnawave_manager_instance.get_internal_squads() or []
            nodes = await remnawave_manager_instance.get_all_nodes() or []
            squad_filter = (request.args.get('squad') or '').strip() or None
            platform_filter = (request.args.get('platform') or '').strip() or None
            view = (request.args.get('view') or 'all').strip().lower()
            if view not in ('all', 'pools', 'singles'):
                view = 'all'
            try:
                threshold = int(app_conf.get('sub_link_dedup_online_threshold', '100') or 100)
            except (TypeError, ValueError):
                threshold = 100

            payload = build_host_balancer_groups(
                hosts,
                squads=squads,
                nodes=nodes,
                squad_filter=squad_filter,
                platform_filter=platform_filter if platform_filter != 'all' else None,
                view=view,
                online_threshold=threshold,
            )
            return jsonify({
                'ok': True,
                'dedup_mode': (app_conf.get('sub_link_dedup_mode', 'random') or 'random').strip().lower(),
                'online_threshold': threshold,
                'squads': squads,
                'nodes': [{
                    'uuid': n.get('uuid'),
                    'name': n.get('name'),
                    'address': n.get('address'),
                    'port': n.get('port'),
                    'is_connected': n.get('is_connected'),
                } for n in nodes],
                **payload,
            })
        except Exception as e:
            logger.error(f"remnawave_host_balancer_groups_api: {type(e).__name__}: {e}")
            import traceback
            traceback.print_exc()
            return jsonify({'ok': False, 'error': str(e)}), 500

    @admin_bp_instance.route('/api/remnawave/host-balancer/init-pool', methods=['POST'])
    async def remnawave_host_balancer_init_pool_api():
        await app_conf.load_settings()
        blocked = _require_host_balancer_enabled()
        if blocked:
            return blocked
        data = await request.get_json(silent=True) or {}
        host_uuid = (data.get('host_uuid') or '').strip()
        if not host_uuid:
            return jsonify({'ok': False, 'error': 'Укажите host_uuid'}), 400
        try:
            from remnawave_manager import remnawave_manager_instance
            updated, err = await remnawave_manager_instance.init_balancer_pool(host_uuid)
            if not updated:
                return jsonify({'ok': False, 'error': err or 'Ошибка'}), 502
            return jsonify({'ok': True, 'host': updated})
        except Exception as e:
            logger.error(f"remnawave_host_balancer_init_pool_api: {type(e).__name__}: {e}")
            return jsonify({'ok': False, 'error': str(e)}), 500

    @admin_bp_instance.route('/api/remnawave/host-balancer/add-member', methods=['POST'])
    async def remnawave_host_balancer_add_member_api():
        await app_conf.load_settings()
        blocked = _require_host_balancer_enabled()
        if blocked:
            return blocked
        data = await request.get_json(silent=True) or {}
        pool_uuid = (data.get('pool_uuid') or data.get('template_uuid') or '').strip()
        mode = (data.get('mode') or 'new').strip().lower()
        source_uuid = (data.get('source_uuid') or '').strip() or None
        address = (data.get('address') or '').strip() or None
        port_raw = data.get('port')
        port = int(port_raw) if port_raw not in (None, '') else None
        node_uuid = (data.get('node_uuid') or '').strip() or None
        clear_nodes = bool(data.get('clear_nodes'))
        if not pool_uuid:
            return jsonify({'ok': False, 'error': 'Укажите pool_uuid'}), 400
        if mode == 'duplicate' and not source_uuid:
            return jsonify({'ok': False, 'error': 'Выберите хост для дублирования'}), 400
        if mode == 'from_node' and not node_uuid:
            return jsonify({'ok': False, 'error': 'Выберите ноду'}), 400
        if mode == 'new' and not address:
            return jsonify({'ok': False, 'error': 'Укажите address'}), 400
        pool_remarks = data.get('pool_remarks')
        if pool_remarks is not None and not isinstance(pool_remarks, list):
            pool_remarks = None
        try:
            from remnawave_manager import remnawave_manager_instance
            created, err = await remnawave_manager_instance.add_balancer_pool_member(
                pool_uuid,
                mode=mode,
                source_uuid=source_uuid,
                address=address,
                port=port,
                node_uuid=node_uuid,
                clear_nodes=clear_nodes,
                pool_remarks=pool_remarks,
            )
            if not created:
                return jsonify({'ok': False, 'error': err or 'Ошибка создания'}), 502
            return jsonify({'ok': True, 'host': created})
        except Exception as e:
            logger.error(f"remnawave_host_balancer_add_member_api: {type(e).__name__}: {e}")
            return jsonify({'ok': False, 'error': str(e)}), 500

    @admin_bp_instance.route('/api/remnawave/host-balancer/members/<host_uuid>', methods=['PATCH', 'DELETE'])
    async def remnawave_host_balancer_member_api(host_uuid: str):
        await app_conf.load_settings()
        blocked = _require_host_balancer_enabled()
        if blocked:
            return blocked
        try:
            from remnawave_manager import remnawave_manager_instance
            if request.method == 'DELETE':
                ok, err = await remnawave_manager_instance.delete_host(host_uuid)
                if not ok:
                    return jsonify({'ok': False, 'error': err or 'Ошибка удаления'}), 502
                return jsonify({'ok': True})
            data = await request.get_json(silent=True) or {}
            updated, err = await remnawave_manager_instance.update_host_fields(
                host_uuid,
                remark=data.get('remark'),
                address=(data.get('address') or '').strip() or None,
                port=int(data['port']) if data.get('port') not in (None, '') else None,
                node_uuid=(data.get('node_uuid') or '').strip() or None,
                is_disabled=data.get('is_disabled') if 'is_disabled' in data else None,
                clear_nodes=bool(data.get('clear_nodes')),
            )
            if not updated:
                return jsonify({'ok': False, 'error': err or 'Ошибка обновления'}), 502
            return jsonify({'ok': True, 'host': updated})
        except Exception as e:
            logger.error(f"remnawave_host_balancer_member_api: {type(e).__name__}: {e}")
            return jsonify({'ok': False, 'error': str(e)}), 500

    @admin_bp_instance.route('/api/remnawave/balancer/wifi-preview', methods=['POST'])
    async def remnawave_balancer_wifi_preview_api():
        """Живое превью: какие страны/хосты сейчас в WIFI AUTO (как xuiweb/balancer)."""
        await app_conf.load_settings()
        data = await request.get_json(silent=True) or {}
        try:
            from remnawave_manager import remnawave_manager_instance
            from web_admin.core.xray_balancer_wifi_preview import classify_hosts_from_settings

            hosts, hosts_err = await remnawave_manager_instance.get_all_hosts()
            if hosts is None:
                return jsonify({
                    'ok': False,
                    'error': hosts_err or 'Не удалось загрузить хосты Remnawave',
                }), 502

            settings = {
                'xray_balancer_lte_triggers': (
                    data.get('lte_triggers')
                    if data.get('lte_triggers') is not None
                    else app_conf.get('xray_balancer_lte_triggers', 'LTE')
                ),
                'xray_balancer_auto_exclude': (
                    data.get('auto_exclude')
                    if data.get('auto_exclude') is not None
                    else app_conf.get('xray_balancer_auto_exclude', '')
                ),
                'xray_balancer_lte_plus_baseline_ms': app_conf.get(
                    'xray_balancer_lte_plus_baseline_ms', '900',
                ),
                'xray_balancer_lte_baseline_ms': app_conf.get(
                    'xray_balancer_lte_baseline_ms', '1500',
                ),
                'xray_balancer_lte_minus_baseline_ms': app_conf.get(
                    'xray_balancer_lte_minus_baseline_ms', '2800',
                ),
            }
            payload = classify_hosts_from_settings(hosts, settings)
            return jsonify({'ok': True, **payload})
        except Exception as e:
            logger.error(f"remnawave_balancer_wifi_preview_api: {type(e).__name__}: {e}")
            return jsonify({'ok': False, 'error': str(e)}), 500

    @admin_bp_instance.route('/api/remnawave/routadmin', methods=['GET'])
    async def remnawave_routadmin_status_api():
        try:
            await app_conf.load_settings()
            from web_admin.core.routadmin import status as routadmin_status

            return jsonify(await routadmin_status())
        except Exception as e:
            logger.error(f"remnawave_routadmin_status_api: {type(e).__name__}: {e}")
            return jsonify({'ok': False, 'error': str(e)}), 500

    @admin_bp_instance.route('/api/remnawave/routadmin/bootstrap', methods=['POST'])
    async def remnawave_routadmin_bootstrap_api():
        try:
            await app_conf.load_settings()
            from web_admin.core.routadmin import bootstrap as routadmin_bootstrap

            out = await routadmin_bootstrap()
            code = 200 if out.get('ok') else 502
            return jsonify(out), code
        except Exception as e:
            logger.error(f"remnawave_routadmin_bootstrap_api: {type(e).__name__}: {e}")
            return jsonify({'ok': False, 'error': str(e)}), 500

    @admin_bp_instance.route('/api/remnawave/routadmin/client', methods=['POST'])
    async def remnawave_routadmin_client_api():
        try:
            await app_conf.load_settings()
            from web_admin.core.routadmin import save_client_id

            data = await request.get_json(silent=True) or {}
            out = await save_client_id(data.get('client_id'))
            code = 200 if out.get('ok') else 400
            return jsonify(out), code
        except Exception as e:
            logger.error(f"remnawave_routadmin_client_api: {type(e).__name__}: {e}")
            return jsonify({'ok': False, 'error': str(e)}), 500

