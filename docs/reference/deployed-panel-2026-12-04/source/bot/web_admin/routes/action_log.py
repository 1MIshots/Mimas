"""Страница «Журнал действий» админки."""
from quart import jsonify, render_template, request

from loguru import logger

from app_config import app_conf
from web_admin.core.admin_action_log import (
    ACTION_LABELS,
    ACTOR_ROLE_LABELS,
    DETAIL_LABELS,
    list_admin_actions,
)


def attach_action_log_routes(admin_bp_instance):
    @admin_bp_instance.route('/action-log', methods=['GET'])
    async def action_log_page():
        await app_conf.load_settings()
        try:
            page = max(1, int(request.args.get('page') or 1))
        except (TypeError, ValueError):
            page = 1
        action_type = (request.args.get('action_type') or '').strip() or None
        actor_role = (request.args.get('actor_role') or '').strip() or None
        target_id = (request.args.get('target_id') or '').strip() or None

        data = await list_admin_actions(
            page=page,
            limit=50,
            action_type=action_type,
            actor_role=actor_role,
            target_id=target_id,
        )
        return await render_template(
            'action_log.html',
            items=data['items'],
            page=data['page'],
            pages=data['pages'],
            total=data['total'],
            action_type=action_type or '',
            actor_role=actor_role or '',
            target_id=target_id or '',
            action_labels=ACTION_LABELS,
            actor_role_labels=ACTOR_ROLE_LABELS,
            detail_labels=DETAIL_LABELS,
            admin_secret_path=app_conf.get('admin_secret_path', ''),
        )

    @admin_bp_instance.route('/api/action-log', methods=['GET'])
    async def api_action_log_list():
        try:
            page = max(1, int(request.args.get('page') or 1))
        except (TypeError, ValueError):
            page = 1
        action_type = (request.args.get('action_type') or '').strip() or None
        actor_role = (request.args.get('actor_role') or '').strip() or None
        target_id = (request.args.get('target_id') or '').strip() or None
        try:
            limit = int(request.args.get('limit') or 50)
        except (TypeError, ValueError):
            limit = 50
        try:
            return jsonify(await list_admin_actions(
                page=page,
                limit=limit,
                action_type=action_type,
                actor_role=actor_role,
                target_id=target_id,
            ))
        except Exception as e:
            logger.error(f'api_action_log_list: {type(e).__name__}: {e}')
            return jsonify({'ok': False, 'error': str(e)}), 500
