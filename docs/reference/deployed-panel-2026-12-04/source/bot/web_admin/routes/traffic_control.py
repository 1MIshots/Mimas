"""Задачи → Traffic Control."""
from __future__ import annotations

from quart import jsonify, render_template, request, session

from web_admin.core.traffic_control import (
    format_utc_label,
    get_traffic_control_status,
    list_traffic_control_journal,
    load_traffic_control_settings,
    save_traffic_control_settings,
)


def attach_traffic_control_routes(admin_bp):

    async def traffic_control_page():
        settings = await load_traffic_control_settings()
        status = get_traffic_control_status()
        status['last_run_label'] = format_utc_label(status.get('last_run_at'))
        journal = await list_traffic_control_journal()
        return await render_template(
            'traffic_control.html',
            settings=settings,
            status=status,
            journal=journal,
        )

    async def traffic_control_settings():
        if session.get('admin_role') != 'admin':
            return jsonify({'ok': False, 'error': 'forbidden'}), 403
        body = await request.get_json(silent=True) or {}
        kwargs: dict = {}
        if 'enabled' in body:
            kwargs['enabled'] = bool(body.get('enabled'))
        if 'anomaly_enabled' in body:
            kwargs['anomaly_enabled'] = bool(body.get('anomaly_enabled'))
        if 'disable_enabled' in body:
            kwargs['disable_enabled'] = bool(body.get('disable_enabled'))
        if 'interval_min' in body:
            try:
                kwargs['interval_min'] = int(body.get('interval_min'))
            except (TypeError, ValueError):
                return jsonify({'ok': False, 'error': 'invalid_interval'}), 400
        if 'anomaly_gb' in body:
            try:
                kwargs['anomaly_gb'] = int(body.get('anomaly_gb'))
            except (TypeError, ValueError):
                return jsonify({'ok': False, 'error': 'invalid_anomaly_gb'}), 400
        if 'disable_gb' in body:
            try:
                kwargs['disable_gb'] = int(body.get('disable_gb'))
            except (TypeError, ValueError):
                return jsonify({'ok': False, 'error': 'invalid_disable_gb'}), 400
        if 'ignore_tg_ids' in body:
            kwargs['ignore_tg_ids'] = str(body.get('ignore_tg_ids') or '')
        if not kwargs:
            return jsonify({'ok': False, 'error': 'empty'}), 400
        data = await save_traffic_control_settings(**kwargs)
        return jsonify({'ok': True, **data, 'status': get_traffic_control_status()})

    admin_bp.add_url_rule(
        '/tasks/traffic-control',
        view_func=traffic_control_page,
        endpoint='traffic_control_page',
    )
    admin_bp.add_url_rule(
        '/api/tasks/traffic-control/settings',
        view_func=traffic_control_settings,
        endpoint='traffic_control_settings',
        methods=['POST'],
    )
