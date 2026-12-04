"""API внешних чекеров аутбаундов: список, добавление, изменение, проверка связи, удаление."""
from __future__ import annotations

from quart import jsonify, request, session

from web_admin.core.admin_action_log import log_admin_action


def _admin_only_json():
    if session.get('admin_role') != 'admin':
        return jsonify({'ok': False, 'error': 'Недостаточно прав'}), 403
    return None


def attach_outbound_checkers_routes(admin_bp_instance):
    @admin_bp_instance.route('/api/outbound-checkers', methods=['GET'])
    async def outbound_checkers_list():
        """Админу — полный список, остальным — включённые чекеры для выбора в редакторе."""
        from web_admin.core.outbound_checkers import list_checkers

        is_admin = session.get('admin_role') == 'admin'
        items = await list_checkers(only_enabled=not is_admin)
        if not is_admin:
            items = [{'id': c['id'], 'name': c['name'], 'loc': c['last_info'].get('loc', '')} for c in items]
        return jsonify({'ok': True, 'checkers': items})

    @admin_bp_instance.route('/api/outbound-checkers', methods=['POST'])
    async def outbound_checkers_create():
        denied = _admin_only_json()
        if denied:
            return denied
        from web_admin.core.outbound_checkers import checker_health, create_checker, parse_checker_payload

        fields, err = parse_checker_payload(await request.get_json(silent=True) or {}, creating=True)
        if err:
            return jsonify({'ok': False, 'error': err}), 400
        item = await create_checker(fields)
        await log_admin_action(
            action_type='checker_add', target_type='checker', target_id=item['id'],
            summary=f"Чекер «{item['name']}» ({item['address']})",
        )
        item = await checker_health(item['id']) or item
        return jsonify({'ok': True, 'item': item})

    @admin_bp_instance.route('/api/outbound-checkers/<int:checker_id>', methods=['PUT'])
    async def outbound_checkers_update(checker_id: int):
        denied = _admin_only_json()
        if denied:
            return denied
        from web_admin.core.outbound_checkers import parse_checker_payload, update_checker

        fields, err = parse_checker_payload(await request.get_json(silent=True) or {}, creating=False)
        if err:
            return jsonify({'ok': False, 'error': err}), 400
        item = await update_checker(checker_id, fields)
        if not item:
            return jsonify({'ok': False, 'error': 'Чекер не найден'}), 404
        await log_admin_action(
            action_type='checker_update', target_type='checker', target_id=checker_id,
            summary=f"Чекер «{item['name']}» ({item['address']})"
                    + (' · новый ключ' if fields['api_key'] else ''),
        )
        return jsonify({'ok': True, 'item': item})

    @admin_bp_instance.route('/api/outbound-checkers/<int:checker_id>', methods=['DELETE'])
    async def outbound_checkers_delete(checker_id: int):
        denied = _admin_only_json()
        if denied:
            return denied
        from web_admin.core.outbound_checkers import delete_checker, get_checker

        row = await get_checker(checker_id)
        if not row or not await delete_checker(checker_id):
            return jsonify({'ok': False, 'error': 'Чекер не найден'}), 404
        await log_admin_action(
            action_type='checker_delete', target_type='checker', target_id=checker_id,
            summary=f"Чекер «{row['name']}» ({row['address']})",
        )
        return jsonify({'ok': True})

    @admin_bp_instance.route('/api/outbound-checkers/<int:checker_id>/health', methods=['POST'])
    async def outbound_checkers_health(checker_id: int):
        denied = _admin_only_json()
        if denied:
            return denied
        from web_admin.core.outbound_checkers import checker_health

        item = await checker_health(checker_id)
        if not item:
            return jsonify({'ok': False, 'error': 'Чекер не найден'}), 404
        return jsonify({'ok': True, 'item': item})
