"""Задачи → Помощь клиенту: сообщение (медиа + текст) и автоотправка новым trial без подключения."""
from __future__ import annotations

from quart import flash, jsonify, redirect, render_template, request, session, url_for

from web_admin.core.trial_help_scanner import (
    get_trial_help_task_status,
    load_trial_help_task_settings,
    save_trial_help_task_settings,
)

_INT_FIELDS = ('interval_min', 'grace_minutes', 'registration_hours', 'max_trial_age_hours')
_HELP_KEYS = ('help_photo_file_id', 'help_photo_local', 'help_media_kind', 'help_text')
_UPSERT = (
    "INSERT INTO settings (key, value, description) VALUES (?, ?, ?) "
    "ON CONFLICT(key) DO UPDATE SET value = excluded.value"
)


async def _save_help_message(form) -> None:
    from app_config import app_conf
    from web_admin.async_db import async_execute_db
    from web_admin.core.help_config import normalize_help_media_kind
    from web_admin.routes.settings import reload_bot_settings

    file_id = (form.get('help_photo_file_id') or '').strip()
    await async_execute_db(_UPSERT, ('help_photo_file_id', file_id, 'Telegram file_id медиа-инструкции'))
    if not file_id:
        await async_execute_db(_UPSERT, ('help_photo_local', '', 'Локальный путь медиа для превью'))
    await async_execute_db(_UPSERT, (
        'help_media_kind', normalize_help_media_kind(form.get('help_media_kind')),
        'Тип медиа «Помощь клиенту»: photo|animation|video',
    ))
    await async_execute_db(_UPSERT, ('help_text', (form.get('help_text') or '').strip(), 'Текст инструкции «Помощь клиенту»'))
    await app_conf.load_settings()
    await reload_bot_settings()


async def _help_message_context() -> dict:
    from web_admin.async_db import async_query_db
    from web_admin.core.help_config import DEFAULT_HELP_TEXT, normalize_help_media_kind
    from web_admin.routes.news import _build_preview_url

    rows = await async_query_db(
        f"SELECT key, value FROM settings WHERE key IN ({','.join('?' * len(_HELP_KEYS))})", _HELP_KEYS,
    )
    by_key = {r['key']: (r.get('value') or '').strip() for r in (rows or [])}
    return {
        'help_photo_file_id': by_key.get('help_photo_file_id', ''),
        'help_photo_preview_url': _build_preview_url(by_key.get('help_photo_local', '')),
        'help_media_kind': normalize_help_media_kind(by_key.get('help_media_kind')),
        'help_text_value': by_key.get('help_text') or DEFAULT_HELP_TEXT,
    }


def attach_trial_help_task_routes(admin_bp):

    async def trial_help_task_page():
        from web_admin.run import current_user
        if not current_user.is_admin:
            return '', 403
        if request.method == 'POST':
            await _save_help_message(await request.form)
            await flash('Сообщение «Помощь клиенту» сохранено.', 'success')
            return redirect(url_for('admin.trial_help_task_page'))
        return await render_template(
            'trial_help_task.html',
            settings=await load_trial_help_task_settings(),
            status=get_trial_help_task_status(),
            **await _help_message_context(),
        )

    async def trial_help_task_settings():
        if session.get('admin_role') != 'admin':
            return jsonify({'ok': False, 'error': 'Недостаточно прав'}), 403
        body = await request.get_json(silent=True) or {}
        current = await load_trial_help_task_settings()
        values = {'enabled': bool(body['enabled']) if 'enabled' in body else current['enabled']}
        for name in _INT_FIELDS:
            if name not in body:
                values[name] = current[name]
                continue
            try:
                values[name] = int(body[name])
            except (TypeError, ValueError):
                return jsonify({'ok': False, 'error': f'Некорректное число: {name}'}), 400
        data = await save_trial_help_task_settings(**values)
        return jsonify({'ok': True, 'settings': data, 'status': get_trial_help_task_status()})

    admin_bp.add_url_rule(
        '/tasks/trial-help', view_func=trial_help_task_page, endpoint='trial_help_task_page', methods=['GET', 'POST'],
    )
    admin_bp.add_url_rule(
        '/api/tasks/trial-help/settings',
        view_func=trial_help_task_settings,
        endpoint='trial_help_task_settings',
        methods=['POST'],
    )
