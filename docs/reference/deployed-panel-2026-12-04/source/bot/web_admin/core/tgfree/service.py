"""Telegram Free: операции раздела админки — нода, ограничения, ссылки, фаервол, мониторинг."""

from __future__ import annotations

import json
import uuid as uuid_mod
from datetime import datetime, timedelta, timezone
from typing import Any

from loguru import logger

import tgfree_rules as rules
from db_helpers import utc_now_iso
from web_admin.async_db import async_query_db
from web_admin.core.tgfree import store
from web_admin.core.tgfree.client import ConnKey, NodeClient, NodeError, get_client, node_lock, parse_conn_key
from web_admin.core.tgfree.profile import build_link_templates, firewall_ports, uses_domain_cert

SSH_MODES = ('open', 'allowlist', 'closed')


async def connect_node(key: ConnKey, *, name: str = '', ssh: dict[str, Any] | None = None) -> dict[str, Any]:
    """Проверить ноду отдельным соединением и сохранить. Принимается только ядро Xray."""
    probe = NodeClient(key)
    try:
        health = await probe.call('Health')
        try:
            features = (await probe.call('GetCoreInfo')).get('features') or []
        except NodeError:
            features = []
    finally:
        await probe.close()
    core = str(health.get('core') or 'sing-box')
    if core != 'xray':
        raise NodeError(f'На ноде ядро {core}. Telegram Free работает только с Xray: поставьте ноду tgfree')
    version = health.get('version') or key.node_version
    node = {
        'key': key.to_json(), 'name': name.strip() or key.host, 'core': core,
        'version': version, 'core_version': health.get('core_version') or '',
        'edition': 'tgfree' if 'edition_tgfree' in features or 'tgfree' in str(version) else 'mpx',
        'added_at': utc_now_iso(),
    }
    if ssh:
        node['ssh'] = ssh
    await store.put_json(store.SETTING_NODE, node)
    await store.write_settings({store.SETTING_STATE: '{}', store.SETTING_ACK: ''})
    await refresh_links()
    return node


async def connect_node_by_key(text: str, name: str = '') -> dict[str, Any]:
    return await connect_node(parse_conn_key(text), name=name)


async def forget_node() -> str:
    """Удаление из админки. Сначала нода останавливается, иначе клиенты остались бы на ней без учёта трафика.
    Возвращает ошибку остановки, если нода недоступна (удаляется всё равно)."""
    from web_admin.core.tgfree.sync import stop_node

    stop_error = ''
    if await store.get_node_key():
        try:
            await stop_node()
        except Exception as e:
            stop_error = str(e)
            logger.warning(f'[TGFREE] остановка перед удалением: {e}')
    await store.write_settings({store.SETTING_NODE: '{}', store.SETTING_STATE: '{}', store.SETTING_ACK: ''})
    await refresh_links()
    return stop_error


async def link_host(cfg: dict[str, str] | None = None) -> str:
    cfg = cfg or await store.read_settings()
    host = (cfg.get(store.SETTING_LINK_HOST) or '').strip()
    if host:
        return host
    key = await store.get_node_key()
    return key.host if key else ''


async def refresh_links() -> dict[str, Any]:
    """Шаблоны ссылок с {uuid} для xuiweb: пересобираются при смене профиля, адреса или названия."""
    cfg = await store.read_settings()
    profile = await store.get_profile()
    links, warnings = build_link_templates(profile, await link_host(cfg), cfg.get(store.SETTING_LINK_NAME) or 'Telegram Free')
    data = {'links': links, 'warnings': warnings, 'updated_at': utc_now_iso()}
    await store.put_json(rules.SETTING_LINKS, data)
    return data


def _float(raw, default: float) -> float:
    try:
        return float(str(raw).replace(',', '.'))
    except (TypeError, ValueError):
        return default


async def save_limits(data: dict[str, Any]) -> dict[str, Any]:
    """Ограничения. Смена общего лимита трафика перезаписывает лимит у всех клиентов ноды."""
    cfg = await store.read_settings()
    days = int(_float(data.get('days'), -1))
    if not 1 <= days <= 365:
        raise ValueError('Дней после окончания: от 1 до 365')
    traffic = _float(data.get('traffic_gb'), -1)
    if traffic < 0 or traffic > 100000:
        raise ValueError('Лимит трафика: от 0 (без лимита) до 100000 ГБ')
    speed = _float(data.get('speed_mbit'), -1)
    if speed < 0 or speed > 100000:
        raise ValueError('Скорость: от 0 (без ограничения) до 100000 Мбит/с')
    host = str(data.get('link_host') or '').strip()
    name = str(data.get('link_name') or '').strip() or 'Telegram Free'
    if len(name) > 60:
        raise ValueError('Название в ссылке — до 60 символов')
    values = {
        rules.SETTING_ENABLED: '1' if data.get('enabled') else '0',
        rules.SETTING_DAYS: str(days),
        rules.SETTING_TRAFFIC_GB: f'{traffic:g}',
        store.SETTING_SPEED: f'{speed:g}',
        store.SETTING_LINK_HOST: host,
        store.SETTING_LINK_NAME: name,
    }
    await store.write_settings(values)
    result: dict[str, Any] = {'limits_overwritten': None, 'shaper': None}
    old_limit = rules.parse_traffic_bytes(cfg.get(rules.SETTING_TRAFFIC_GB))
    new_limit = rules.parse_traffic_bytes(values[rules.SETTING_TRAFFIC_GB])
    if new_limit != old_limit:
        result['limits_overwritten'] = await store.overwrite_user_limits(new_limit)
    if await store.get_node_key():
        from web_admin.core.tgfree.sync import desired_shaper_kbit, reapply_shaper
        speed_changed = values[store.SETTING_SPEED] != (cfg.get(store.SETTING_SPEED) or '0')
        not_applied = (await store.get_state()).get('shaper_kbit') != desired_shaper_kbit(values)
        if speed_changed or not_applied:
            try:
                result['shaper'] = await reapply_shaper()
            except NodeError as e:
                result['shaper_error'] = str(e)
    if host != cfg.get(store.SETTING_LINK_HOST, '') or name != cfg.get(store.SETTING_LINK_NAME, ''):
        await refresh_links()
    return result


def _ip_list(raw) -> list[str]:
    import ipaddress

    items = raw if isinstance(raw, list) else str(raw or '').replace(';', ',').replace('\n', ',').split(',')
    out = []
    for item in items:
        item = str(item).strip()
        if not item:
            continue
        try:
            ipaddress.ip_network(item, strict=False)
        except ValueError:
            raise ValueError(f'Некорректный IP или подсеть: {item}') from None
        out.append(item)
    return out


def parse_firewall(data: dict[str, Any]) -> dict[str, Any]:
    mode = str(data.get('ssh_mode') or 'open')
    if mode not in SSH_MODES:
        raise ValueError('Режим SSH: open, allowlist или closed')
    fw = {
        'enabled': bool(data.get('enabled')),
        'panel_ips': _ip_list(data.get('panel_ips')),
        'ssh_mode': mode,
        'ssh_port': int(_float(data.get('ssh_port'), 22)),
        'ssh_ips': _ip_list(data.get('ssh_ips')),
        'watchdog_seconds': int(_float(data.get('watchdog_seconds'), 3600)),
    }
    if not 1 <= fw['ssh_port'] <= 65535:
        raise ValueError('Порт SSH: 1–65535')
    if fw['watchdog_seconds'] and not 300 <= fw['watchdog_seconds'] <= 604800:
        raise ValueError('Сторожевой таймер: 0 (выключен) или от 300 до 604800 секунд')
    if fw['enabled'] and not fw['panel_ips']:
        raise ValueError('Укажите IP сервера админки — иначе нода закроет для неё порт API')
    if fw['enabled'] and mode == 'allowlist' and not fw['ssh_ips']:
        raise ValueError('Для режима «SSH только с адресов» укажите адреса')
    return fw


async def apply_firewall(data: dict[str, Any]) -> dict[str, Any]:
    """SetFirewall на пробу, затем ConfirmFirewall новым соединением: так видно, что доступ к API остался."""
    fw = parse_firewall(data)
    key = await store.get_node_key()
    if not key:
        raise NodeError('Нода не подключена')
    profile = await store.get_profile()
    tcp, udp = firewall_ports(profile)
    if uses_domain_cert(profile) and '80' not in tcp:
        tcp.append('80')
    fw_id = uuid_mod.uuid4().hex
    payload: dict[str, Any] = {'enabled': fw['enabled'], 'id': fw_id}
    if fw['enabled']:
        if not tcp and not udp:
            raise ValueError('В профиле нет открытых портов: фаервол закроет всё, кроме API и SSH')
        payload.update(
            panel_ips=fw['panel_ips'], tcp_ports=tcp, udp_ports=udp, ssh_mode=fw['ssh_mode'],
            ssh_port=fw['ssh_port'], ssh_ips=fw['ssh_ips'], watchdog_seconds=fw['watchdog_seconds'],
            failopen_mode='all', trial_seconds=90,
        )
    async with node_lock(key):
        status = await get_client(key).call('SetFirewall', payload)
        if fw['enabled']:
            fresh = NodeClient(key)
            try:
                status = await fresh.call('ConfirmFirewall', {'id': fw_id})
            except NodeError as e:
                raise NodeError(f'Правила применены на пробу, но подтвердить их не удалось ({e}). Через 90 с нода вернёт прежнее состояние') from None
            finally:
                await fresh.close()
    await store.put_json(store.SETTING_FIREWALL, {**fw, 'tcp_ports': tcp, 'udp_ports': udp, 'applied_at': utc_now_iso()})
    return status


async def node_overview() -> dict[str, Any]:
    """Связь, версии, ядро, фаервол и скорость — для вкладки «Нода»."""
    key = await store.get_node_key()
    if not key:
        return {'connected': False}
    client = get_client(key)
    state = await store.get_state()
    out: dict[str, Any] = {'connected': True, 'parked': bool(state.get('parked')), 'parked_at': state.get('parked_at') or ''}
    for name, method in (('health', 'Health'), ('core', 'GetCoreInfo'), ('firewall', 'GetFirewallStatus'), ('shaper', 'GetShaperStatus')):
        try:
            out[name] = await client.call(method)
        except NodeError as e:
            out[name] = {'error': str(e)}
            if name == 'health':
                break
    return out


async def system_stats() -> dict[str, Any]:
    key = await store.get_node_key()
    if not key:
        raise NodeError('Нода не подключена')
    return await get_client(key).call('GetSystemStats')


async def online_users() -> list[dict[str, Any]]:
    """Кто сейчас на ноде: по IP, с данными клиента из базы."""
    key = await store.get_node_key()
    if not key:
        raise NodeError('Нода не подключена')
    resp = await get_client(key).call('GetOnlineUsers', {'inbound_tag': ''})
    items = resp.get('users') or []
    ids = []
    for u in items:
        try:
            ids.append(int(u.get('username')))
        except (TypeError, ValueError):
            pass
    info: dict[int, dict] = {}
    if ids:
        await store.ensure_columns()
        marks = ','.join('?' * len(ids))
        rows = await async_query_db(
            f'SELECT telegram_id, username, REDACTED_CONFIG_VALUE_end_date, tgfree_used_bytes, tgfree_limit_bytes '
            f'FROM users WHERE telegram_id IN ({marks})', tuple(ids),
        )
        info = {int(r['telegram_id']): r for r in rows or []}
    cfg = await store.read_settings()
    global_limit = rules.parse_traffic_bytes(cfg.get(rules.SETTING_TRAFFIC_GB))
    out = []
    for u in items:
        try:
            tid = int(u.get('username'))
        except (TypeError, ValueError):
            tid = None
        row = info.get(tid) or {}
        limit = rules.effective_limit(row.get('tgfree_limit_bytes'), global_limit)
        out.append({
            'telegram_id': tid, 'username': row.get('username') or '', 'end': row.get('REDACTED_CONFIG_VALUE_end_date') or '',
            'ips': u.get('ips') or [], 'inbound': u.get('inbound') or '',
            'used': int(row.get('tgfree_used_bytes') or 0), 'limit': limit,
        })
    out.sort(key=lambda x: -len(x['ips']))
    return out


USER_STATUS = {
    'disabled': 'Telegram Free выключен',
    'no_end': 'Нет даты окончания подписки',
    'blocked': 'Клиент заблокирован — на ноду не попадает',
    'active': 'Подписка активна — нода не нужна',
    'window': 'На ноде: подписка истекла',
    'over_limit': 'Выбрал лимит трафика — снят с ноды',
    'expired_out': 'Окно дней после окончания прошло — снят с ноды',
}


async def _user_row(tid: int) -> dict[str, Any]:
    await store.ensure_columns()
    rows = await async_query_db('SELECT * FROM users WHERE telegram_id = ?', (tid,))
    if not rows:
        raise ValueError('Клиент не найден')
    return dict(rows[0])


async def user_detail(tid: int) -> dict[str, Any]:
    """Telegram Free в модалке клиента: статус, трафик ноды, ключи и IP на ноде."""
    from datetime import datetime, timedelta, timezone

    cfg = await store.read_settings()
    row = await _user_row(tid)
    days = rules.parse_days(cfg.get(rules.SETTING_DAYS))
    global_limit = rules.parse_traffic_bytes(cfg.get(rules.SETTING_TRAFFIC_GB))
    end_raw = row.get('REDACTED_CONFIG_VALUE_end_date')
    end = rules.parse_end(end_raw)
    now = datetime.now(timezone.utc)
    same = rules.same_period(row.get('tgfree_period'), end_raw)
    used = int(row.get('tgfree_used_bytes') or 0) if same else 0
    own_limit = row.get('tgfree_limit_bytes') if same else None
    limit = rules.effective_limit(own_limit, global_limit)

    if cfg.get(rules.SETTING_ENABLED) != '1':
        status = 'disabled'
    elif not end:
        status = 'no_end'
    elif int(row.get('is_blocked') or 0):
        status = 'blocked'
    elif end > now:
        status = 'active'
    elif not rules.in_expired_window(end, days, now):
        status = 'expired_out'
    elif not rules.has_traffic_left(used, limit):
        status = 'over_limit'
    else:
        status = 'window'

    node_uuid = row.get('tgfree_uuid') or ''
    links = []
    if node_uuid:
        templates = (await store.get_json(rules.SETTING_LINKS)).get('links') or []
        label = rules.usage_label(used, limit)
        links = [
            {'tag': t.get('tag'), 'uri': rules.with_remark_suffix(t['uri'].replace('{uuid}', node_uuid), label)}
            for t in templates if isinstance(t, dict) and '{uuid}' in str(t.get('uri'))
        ]
    out: dict[str, Any] = {
        'status': status, 'status_text': USER_STATUS[status],
        'end': end_raw or '', 'window_until': (end + timedelta(days=days)).isoformat() if end else '',
        'days': days, 'uuid': node_uuid, 'used': used, 'limit': limit,
        'own_limit': own_limit is not None and int(own_limit) != global_limit, 'global_limit': global_limit,
        'usage_label': rules.usage_label(used, limit), 'links': links,
        'node_connected': bool(await store.get_node_key()), 'online': [], 'online_error': '',
    }
    key = await store.get_node_key()
    if key and status == 'window':
        try:
            resp = await get_client(key).call('GetOnlineUsers', {'inbound_tag': ''}, timeout=8)
            out['online'] = [
                {'inbound': u.get('inbound') or '', 'ips': u.get('ips') or [], 'connections': u.get('connection_count') or 0}
                for u in resp.get('users') or [] if str(u.get('username')) == str(tid)
            ]
        except NodeError as e:
            out['online_error'] = str(e)
    return out


async def _resync(reason: str) -> str:
    if not await store.get_node_key():
        return ''
    from web_admin.core.tgfree.sync import sync_users
    try:
        await sync_users(reason)
        return ''
    except NodeError as e:
        return str(e)


async def user_reset_traffic(tid: int) -> dict[str, Any]:
    """Обнулить израсходованное на ноде; если клиент был снят по лимиту — вернётся на ноду."""
    from web_admin.async_db import async_execute_db

    row = await _user_row(tid)
    await async_execute_db(
        'UPDATE users SET tgfree_used_bytes = 0, tgfree_period = ? WHERE telegram_id = ?',
        (row.get('REDACTED_CONFIG_VALUE_end_date'), tid),
    )
    return {'sync_error': await _resync('сброс трафика клиента')}


async def user_set_limit(tid: int, gb) -> dict[str, Any]:
    """Личный лимит клиента (ГБ, 0 — без лимита; пусто — общий). Смена общего лимита его перезапишет."""
    from web_admin.async_db import async_execute_db

    row = await _user_row(tid)
    if gb is None or str(gb).strip() == '':
        limit = None
    else:
        value = _float(gb, -1)
        if value < 0 or value > 100000:
            raise ValueError('Лимит: от 0 (без лимита) до 100000 ГБ')
        limit = int(value * rules.GB)
    await async_execute_db(
        'UPDATE users SET tgfree_limit_bytes = ?, tgfree_period = ?, '
        'tgfree_used_bytes = CASE WHEN tgfree_period = ? THEN tgfree_used_bytes ELSE 0 END WHERE telegram_id = ?',
        (limit, row.get('REDACTED_CONFIG_VALUE_end_date'), row.get('REDACTED_CONFIG_VALUE_end_date'), tid),
    )
    return {'sync_error': await _resync('лимит клиента')}


async def user_reissue(tid: int) -> dict[str, Any]:
    """Новый UUID для ноды: старая ссылка перестаёт работать, в подписке появится новая."""
    from web_admin.async_db import async_execute_db

    await _user_row(tid)
    await async_execute_db('UPDATE users SET tgfree_uuid = ? WHERE telegram_id = ?', (str(uuid_mod.uuid4()), tid))
    return {'sync_error': await _resync('новый ключ клиента')}


async def summary() -> dict[str, Any]:
    """Сколько клиентов в окне, на ноде, выбрали лимит; данные последней синхронизации."""
    from web_admin.core.tgfree.sync import eligible_users

    cfg = await store.read_settings()
    users, counts = await eligible_users(cfg)
    return {
        'eligible': len(users), **counts,
        'state': await store.get_state(),
        'links': await store.get_json(rules.SETTING_LINKS),
        'traffic': traffic_summary(cfg.get(store.SETTING_TRAFFIC)),
    }


def traffic_summary(raw: str | None, days_shown: int = 14) -> dict[str, Any]:
    """Итоги из settings.tgfree_traffic, без запросов к users."""
    try:
        data = json.loads(raw or '')
    except (TypeError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    by_day = data.get('days') if isinstance(data.get('days'), dict) else {}
    today = datetime.now(timezone.utc).date()

    def day_sum(n: int) -> int:
        total = 0
        for i in range(n):
            v = by_day.get((today - timedelta(days=i)).isoformat())
            if isinstance(v, list) and len(v) == 2:
                total += int(v[0] or 0) + int(v[1] or 0)
        return total

    series = []
    for i in range(days_shown - 1, -1, -1):
        d = (today - timedelta(days=i)).isoformat()
        v = by_day.get(d) if isinstance(by_day.get(d), list) and len(by_day.get(d)) == 2 else [0, 0]
        series.append({'day': d, 'up': int(v[0] or 0), 'down': int(v[1] or 0)})
    up, down = int(data.get('up') or 0), int(data.get('down') or 0)
    return {
        'total': up + down, 'up': up, 'down': down,
        'today': day_sum(1), 'week': day_sum(7), 'month': day_sum(30),
        'since': data.get('since') or '', 'updated_at': data.get('updated_at') or '',
        'days': series,
    }
