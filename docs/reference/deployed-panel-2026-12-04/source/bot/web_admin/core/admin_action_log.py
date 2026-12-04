"""Журнал действий администратора / модератора в веб-админке."""
from __future__ import annotations

import json
from typing import Any, Dict, List, Optional

from loguru import logger

from db_helpers import utc_now_iso

DEFAULT_LIMIT = 50

ACTION_LABELS: Dict[str, str] = {
    'renew_days': 'Продление подписки',
    'reduce_days': 'Уменьшение срока',
    'add_traffic_gb': 'Добавление GB',
    'reduce_traffic_gb': 'Уменьшение GB',
    'reset_traffic': 'Сброс трафика',
    'block_user': 'Блокировка',
    'unblock_user': 'Разблокировка',
    'revoke_REDACTED_CONFIG_VALUE': 'Сброс подписки',
    'set_squad': 'Смена squad',
    'add_squad': 'Добавление squad',
    'remove_squad': 'Удаление squad',
    'set_rw_status': 'Статус Remnawave',
    'create_user': 'Создание клиента',
    'create_promo': 'Создание промокода',
    'send_news': 'Рассылка новости',
    'partner_balance_adjust': 'Корректировка баланса партнёра',
    'delete_user': 'Удаление клиента',
    'merge_users': 'Объединение аккаунтов',
    'set_user_text_keys': 'Текстовые ключи клиента',
    'delete_canceled_payments': 'Удаление отменённых платежей',
    'checker_add': 'Добавление чекера',
    'checker_update': 'Изменение чекера',
    'checker_delete': 'Удаление чекера',
    'tgfree_node_add': 'Telegram Free: подключение ноды',
    'tgfree_node_delete': 'Telegram Free: удаление ноды',
    'tgfree_node_power': 'Telegram Free: перезагрузка, стоп и запуск ноды',
    'tgfree_install': 'Telegram Free: установка ноды',
    'tgfree_limits': 'Telegram Free: ограничения',
    'tgfree_profile': 'Telegram Free: профиль Xray',
    'tgfree_firewall': 'Telegram Free: фаервол',
    'tgfree_core': 'Telegram Free: обновление Xray и geo',
    'tgfree_user': 'Telegram Free: клиент',
}

ACTOR_ROLE_LABELS: Dict[str, str] = {
    'admin': 'Админ',
    'moderator': 'Модератор',
}

# Подписи полей details в UI журнала
DETAIL_LABELS: Dict[str, str] = {
    'telegram': 'Telegram',
    'name': 'Имя',
    'uuid': 'UUID Remnawave',
    'count': 'Количество',
    'payment_ids': 'UUID платежей',
    'used_before_bytes': 'Было использовано, байт',
    'remnawave_deleted': 'Удалён из Remnawave',
    'remnawave_error': 'Ошибка Remnawave',
    'id_a': 'Клиент 1',
    'id_b': 'Клиент 2',
    'keep_telegram_id': 'Итоговый TG ID',
    'drop_telegram_id': 'Удалённый TG ID',
    'before_a': 'Данные до (клиент 1)',
    'before_b': 'Данные до (клиент 2)',
    'result_uuid': 'Итоговый UUID',
    'result_email': 'Итоговый email',
    'result_end': 'Итоговый срок',
    'result_traffic': 'Итоговый трафик',
    'result_limit_ip': 'Итоговый лимит устройств',
    'result_regtype': 'Итоговый regtype',
    'result_partner_balance': 'Итоговый партнёрский баланс',
    'merge_days': 'Складывали дни',
    'remnawave_drop_deleted': 'Удалён лишний UUID в Remnawave',
    'remnawave_keep_updated': 'Обновлён итоговый UUID в Remnawave',
}


def build_user_log_context(user: Dict[str, Any]) -> tuple[str, Dict[str, Any]]:
    """
    Формирует суффикс summary и базовые details для действий с клиентом.

    В БД: username = имя (first_name), real_username = @username Telegram.
    """
    tg = (user.get('real_username') or '').strip().lstrip('@')
    name = (user.get('username') or '').strip()

    if tg:
        summary_suffix = f' (@{tg})'
    elif name:
        summary_suffix = f' — {name}'
    else:
        summary_suffix = ''

    details: Dict[str, Any] = {}
    if tg:
        details['telegram'] = f'@{tg}'
    if name:
        details['name'] = name
    return summary_suffix, details


def detail_label(key: str) -> str:
    return DETAIL_LABELS.get(key, key)


async def ensure_admin_action_log_schema() -> None:
    from web_admin.async_db import async_execute_db

    await async_execute_db(
        '''
        CREATE TABLE IF NOT EXISTS admin_action_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL,
            actor_id TEXT NOT NULL DEFAULT '',
            actor_role TEXT NOT NULL DEFAULT 'admin',
            action_type TEXT NOT NULL,
            target_type TEXT NOT NULL DEFAULT '',
            target_id TEXT NOT NULL DEFAULT '',
            summary TEXT NOT NULL DEFAULT '',
            details_json TEXT,
            success INTEGER NOT NULL DEFAULT 1,
            error_message TEXT,
            request_ip TEXT
        )
        '''
    )
    await async_execute_db(
        'CREATE INDEX IF NOT EXISTS idx_admin_action_log_created ON admin_action_log(created_at)'
    )
    await async_execute_db(
        'CREATE INDEX IF NOT EXISTS idx_admin_action_log_action ON admin_action_log(action_type)'
    )
    await async_execute_db(
        'CREATE INDEX IF NOT EXISTS idx_admin_action_log_target ON admin_action_log(target_id)'
    )
    await async_execute_db(
        'CREATE INDEX IF NOT EXISTS idx_admin_action_log_actor ON admin_action_log(actor_role)'
    )


def action_label(action_type: str) -> str:
    return ACTION_LABELS.get(action_type, action_type)


def actor_role_label(actor_role: str) -> str:
    return ACTOR_ROLE_LABELS.get(actor_role or 'admin', actor_role or 'admin')


def _resolve_actor(
    actor_id: Optional[str],
    actor_role: Optional[str],
) -> tuple[str, str]:
    if actor_id is not None and actor_role is not None:
        return str(actor_id), str(actor_role)
    try:
        from quart import has_request_context, session

        if has_request_context():
            return (
                str(actor_id if actor_id is not None else (session.get('admin_user_id') or '')),
                str(actor_role if actor_role is not None else (session.get('admin_role') or 'admin')),
            )
    except Exception:
        pass
    return str(actor_id or 'system'), str(actor_role or 'admin')


def _request_ip() -> Optional[str]:
    try:
        from quart import has_request_context, request

        if has_request_context():
            return request.remote_addr
    except Exception:
        pass
    return None


async def log_admin_action(
    *,
    action_type: str,
    target_type: str = '',
    target_id: str | int = '',
    summary: str = '',
    details: Optional[Dict[str, Any]] = None,
    success: bool = True,
    error_message: Optional[str] = None,
    actor_id: Optional[str] = None,
    actor_role: Optional[str] = None,
) -> None:
    """Записать действие в журнал. Ошибки записи не прерывают основной поток."""
    try:
        from web_admin.async_db import async_execute_db

        await ensure_admin_action_log_schema()
        resolved_id, resolved_role = _resolve_actor(actor_id, actor_role)
        details_payload = json.dumps(details or {}, ensure_ascii=False, default=str)
        await async_execute_db(
            '''
            INSERT INTO admin_action_log (
                created_at, actor_id, actor_role, action_type,
                target_type, target_id, summary, details_json,
                success, error_message, request_ip
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ''',
            (
                utc_now_iso(),
                resolved_id,
                resolved_role,
                action_type,
                target_type or '',
                str(target_id) if target_id is not None else '',
                summary or '',
                details_payload,
                1 if success else 0,
                (error_message or '')[:2000] or None,
                _request_ip(),
            ),
        )
    except Exception as e:
        logger.warning(f'admin_action_log write failed ({action_type}): {e}')


async def list_admin_actions(
    *,
    page: int = 1,
    limit: int = DEFAULT_LIMIT,
    action_type: Optional[str] = None,
    actor_role: Optional[str] = None,
    target_id: Optional[str] = None,
) -> Dict[str, Any]:
    from web_admin.async_db import async_query_db

    await ensure_admin_action_log_schema()
    page = max(1, int(page))
    limit = max(1, min(int(limit), 100))
    offset = (page - 1) * limit

    where: List[str] = []
    args: List[Any] = []

    if action_type:
        where.append('action_type = ?')
        args.append(action_type)
    if actor_role:
        where.append('actor_role = ?')
        args.append(actor_role)
    if target_id:
        where.append('target_id = ?')
        args.append(str(target_id).strip())

    where_sql = (' WHERE ' + ' AND '.join(where)) if where else ''

    total_row = await async_query_db(
        f'SELECT COUNT(*) AS cnt FROM admin_action_log{where_sql}',
        tuple(args),
        one=True,
    )
    total = int((total_row or {}).get('cnt') or 0)

    rows = await async_query_db(
        f'''
        SELECT id, created_at, actor_id, actor_role, action_type,
               target_type, target_id, summary, details_json,
               success, error_message, request_ip
        FROM admin_action_log
        {where_sql}
        ORDER BY datetime(created_at) DESC, id DESC
        LIMIT ? OFFSET ?
        ''',
        (*args, limit, offset),
    ) or []

    items: List[Dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        details_raw = row.get('details_json') or '{}'
        try:
            details_obj = json.loads(details_raw) if isinstance(details_raw, str) else (details_raw or {})
        except Exception:
            details_obj = {}
        at = row.get('action_type') or ''
        ar = row.get('actor_role') or 'admin'
        items.append({
            'id': row.get('id'),
            'created_at': row.get('created_at'),
            'actor_id': row.get('actor_id') or '',
            'actor_role': ar,
            'actor_role_label': actor_role_label(ar),
            'action_type': at,
            'action_label': action_label(at),
            'target_type': row.get('target_type') or '',
            'target_id': row.get('target_id') or '',
            'summary': row.get('summary') or '',
            'details': details_obj,
            'success': bool(row.get('success')),
            'error_message': row.get('error_message') or '',
            'request_ip': row.get('request_ip') or '',
        })

    return {
        'ok': True,
        'page': page,
        'limit': limit,
        'total': total,
        'pages': max(1, (total + limit - 1) // limit) if total else 1,
        'items': items,
        'action_labels': ACTION_LABELS,
        'actor_role_labels': ACTOR_ROLE_LABELS,
    }
