"""Задачи → Недоступность нод. Уведомление уходит в бот, не в браузерный push."""
from __future__ import annotations

from quart import jsonify, render_template, request, session

from web_admin.core.push_nodes import (
    get_nodes_push_status,
    list_node_down_journal,
    load_nodes_push_settings,
    save_nodes_push_settings,
)


def attach_node_down_routes(admin_bp):

    async def node_down_page():
        settings = await load_nodes_push_settings()
        status = get_nodes_push_status()
        journal = await list_node_down_journal()
        return await render_template(
            'node_down.html',
            settings=settings,
            status=status,
            journal=journal,
        )

    async def node_down_settings():
        if session.get('admin_role') != 'admin':
            return jsonify({'ok': False, 'error': 'forbidden'}), 403
        body = await request.get_json(silent=True) or {}
        kwargs: dict = {'notify_bot': True}
        if 'enabled' in body:
            kwargs['enabled'] = bool(body.get('enabled'))
        if 'interval_min' in body:
            try:
                kwargs['interval_min'] = int(body.get('interval_min'))
            except (TypeError, ValueError):
                return jsonify({'ok': False, 'error': 'invalid_interval'}), 400
        if 'cooldown_hours' in body:
            try:
                kwargs['cooldown_hours'] = int(body.get('cooldown_hours'))
            except (TypeError, ValueError):
                return jsonify({'ok': False, 'error': 'invalid_cooldown'}), 400
        data = await save_nodes_push_settings(**kwargs)
        return jsonify({'ok': True, **data, 'status': get_nodes_push_status()})

    admin_bp.add_url_rule(
        '/tasks/node-down',
        view_func=node_down_page,
        endpoint='node_down_page',
    )
    admin_bp.add_url_rule(
        '/api/tasks/node-down/settings',
        view_func=node_down_settings,
        endpoint='node_down_settings',
        methods=['POST'],
    )
