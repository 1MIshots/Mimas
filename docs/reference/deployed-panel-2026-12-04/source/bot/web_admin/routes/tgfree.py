"""Telegram Free: раздел настроек — нода MPX (Xray) только для клиентов с истёкшей подпиской."""
from __future__ import annotations

import json

from loguru import logger
from quart import jsonify, render_template, request, session

from web_admin.core.admin_action_log import log_admin_action


def _admin_only_json():
    if session.get('admin_role') != 'admin':
        return jsonify({'ok': False, 'error': 'Недостаточно прав'}), 403
    return None


def _fail(action: str, exc: Exception):
    from web_admin.core.tgfree.client import NodeError

    if isinstance(exc, (NodeError, ValueError)):
        return jsonify({'ok': False, 'error': str(exc)}), 400
    logger.error(f'[TGFREE] {action}: {type(exc).__name__}: {exc}')
    return jsonify({'ok': False, 'error': f'{type(exc).__name__}: {exc}'}), 500


def _public_node(node: dict) -> dict:
    """Запись ноды без сертификатов и ключа."""
    key = node.get('key') or {}
    return {
        'name': node.get('name') or '', 'host': key.get('host') or '', 'port': key.get('port') or 0,
        'version': node.get('version') or '', 'core_version': node.get('core_version') or '',
        'added_at': node.get('added_at') or '', 'ssh': node.get('ssh') or None,
        'edition': node.get('edition') or '',
    }


def attach_tgfree_routes(admin_bp_instance):
    @admin_bp_instance.route('/settings/tgfree', methods=['GET'])
    async def settings_tgfree():
        from web_admin.run import current_user
        if not current_user.is_admin:
            return '', 403
        from web_admin.core.tgfree import store

        await store.ensure_columns()
        cfg = await store.read_settings()
        profile = await store.get_profile()
        return await render_template(
            'settings_tgfree.html',
            cfg=cfg,
            node=_public_node(await store.get_node()),
            firewall=await store.get_json(store.SETTING_FIREWALL),
            has_profile=bool(profile),
            profile_json=json.dumps(profile, ensure_ascii=False, indent=2) if profile else '',
        )

    @admin_bp_instance.route('/settings/tgfree/profile', methods=['GET'])
    async def settings_tgfree_profile():
        from web_admin.run import current_user
        if not current_user.is_admin:
            return '', 403
        from web_admin.core.tgfree import store
        from web_admin.routes.remnawave import DEFAULT_RW_PROFILE_CONFIG

        profile = await store.get_profile() or DEFAULT_RW_PROFILE_CONFIG
        return await render_template(
            'remnawave_profile_edit.html',
            mode='tgfree',
            profile_uuid='',
            profile_name='Telegram Free',
            profile_config_json=json.dumps(profile, ensure_ascii=False, indent=2),
            error=None,
        )

    @admin_bp_instance.route('/api/tgfree/summary', methods=['GET'])
    async def tgfree_summary():
        denied = _admin_only_json()
        if denied:
            return denied
        try:
            from web_admin.core.tgfree.service import summary
            return jsonify({'ok': True, **await summary()})
        except Exception as e:
            return _fail('summary', e)

    @admin_bp_instance.route('/api/tgfree/node', methods=['GET'])
    async def tgfree_node():
        denied = _admin_only_json()
        if denied:
            return denied
        try:
            from web_admin.core.tgfree import store
            from web_admin.core.tgfree.service import node_overview
            return jsonify({'ok': True, 'node': _public_node(await store.get_node()), **await node_overview()})
        except Exception as e:
            return _fail('node', e)

    @admin_bp_instance.route('/api/tgfree/node/key', methods=['POST'])
    async def tgfree_node_key():
        denied = _admin_only_json()
        if denied:
            return denied
        try:
            from web_admin.core.tgfree.service import connect_node_by_key

            data = await request.get_json(silent=True) or {}
            node = await connect_node_by_key(str(data.get('key') or ''), str(data.get('name') or ''))
            await log_admin_action(
                action_type='tgfree_node_add', target_type='tgfree', target_id=None,
                summary=f"Нода Telegram Free {node['key']['host']}:{node['key']['port']} (по ключу)",
            )
            return jsonify({'ok': True, 'node': _public_node(node)})
        except Exception as e:
            return _fail('node/key', e)

    @admin_bp_instance.route('/api/tgfree/node', methods=['DELETE'])
    async def tgfree_node_delete():
        denied = _admin_only_json()
        if denied:
            return denied
        from web_admin.core.tgfree import store
        from web_admin.core.tgfree.service import forget_node

        node = _public_node(await store.get_node())
        stop_error = await forget_node()
        await log_admin_action(
            action_type='tgfree_node_delete', target_type='tgfree', target_id=None,
            summary=f"Нода Telegram Free {node['host']} удалена из админки"
            + (f' (остановить не удалось: {stop_error})' if stop_error else ', Xray остановлен'),
        )
        return jsonify({'ok': True, 'stop_error': stop_error})

    @admin_bp_instance.route('/api/tgfree/node/<action>', methods=['POST'])
    async def tgfree_node_power(action: str):
        denied = _admin_only_json()
        if denied:
            return denied
        from web_admin.core.tgfree import sync

        actions = {
            'restart': (sync.restart_node, 'Xray перезапущен'),
            'stop': (sync.stop_node, 'нода остановлена'),
            'start': (sync.start_node, 'нода запущена'),
        }
        if action not in actions:
            return jsonify({'ok': False, 'error': 'Неизвестное действие'}), 404
        func, text = actions[action]
        try:
            await func()
            await log_admin_action(
                action_type='tgfree_node_power', target_type='tgfree', target_id=None,
                summary=f'Telegram Free: {text}',
            )
            return jsonify({'ok': True})
        except Exception as e:
            return _fail(f'node/{action}', e)

    @admin_bp_instance.route('/api/tgfree/install', methods=['POST'])
    async def tgfree_install():
        denied = _admin_only_json()
        if denied:
            return denied
        try:
            from web_admin.core.tgfree.install import parse_install_form, start_install

            form = parse_install_form(await request.get_json(silent=True) or {})
            job_id = start_install(form)
            await log_admin_action(
                action_type='tgfree_install', target_type='tgfree', target_id=None,
                summary=f"Установка ноды Telegram Free на {form['host']}:{form['port']} ({form['user']})",
            )
            return jsonify({'ok': True, 'job_id': job_id})
        except Exception as e:
            return _fail('install', e)

    @admin_bp_instance.route('/api/tgfree/install/<job_id>', methods=['GET'])
    async def tgfree_install_status(job_id: str):
        denied = _admin_only_json()
        if denied:
            return denied
        from web_admin.core.tgfree.install import job_status

        status = job_status(job_id, int(request.args.get('offset') or 0))
        if not status:
            return jsonify({'ok': False, 'error': 'Установка не найдена (админка перезапускалась?)'}), 404
        return jsonify({'ok': True, **status})

    @admin_bp_instance.route('/api/tgfree/limits', methods=['POST'])
    async def tgfree_limits():
        denied = _admin_only_json()
        if denied:
            return denied
        try:
            from web_admin.core.tgfree.service import save_limits
            from web_admin.core.tgfree.sync import run_sync_tick

            data = await request.get_json(silent=True) or {}
            result = await save_limits(data)
            await log_admin_action(
                action_type='tgfree_limits', target_type='tgfree', target_id=None,
                summary=(
                    f"Telegram Free: {'вкл' if data.get('enabled') else 'выкл'}, {data.get('days')} дн., "
                    f"{data.get('traffic_gb')} ГБ, {data.get('speed_mbit')} Мбит/с"
                ),
            )
            await run_sync_tick()
            return jsonify({'ok': True, **{k: v for k, v in result.items() if k != 'shaper'}})
        except Exception as e:
            return _fail('limits', e)

    @admin_bp_instance.route('/api/tgfree/profile', methods=['PUT'])
    async def tgfree_profile_save():
        denied = _admin_only_json()
        if denied:
            return denied
        try:
            from web_admin.core.tgfree import store
            from web_admin.core.tgfree.client import NodeError
            from web_admin.core.tgfree.profile import client_inbounds
            from web_admin.core.tgfree.service import refresh_links
            from web_admin.core.tgfree.sync import apply_profile

            data = await request.get_json(silent=True) or {}
            config = data.get('config')
            if not isinstance(config, dict):
                return jsonify({'ok': False, 'error': 'config должен быть объектом JSON'}), 400
            if not client_inbounds(config):
                return jsonify({'ok': False, 'error': 'Нужен хотя бы один VLESS или Trojan инбаунд с тегом'}), 400
            await store.put_json(store.SETTING_PROFILE, config)
            links = await refresh_links()
            await log_admin_action(
                action_type='tgfree_profile', target_type='tgfree', target_id=None,
                summary='Профиль Xray ноды Telegram Free: ' + ', '.join(ib['tag'] for ib in client_inbounds(config)),
            )
            out = {'ok': True, 'links': links}
            if await store.get_node_key():
                try:
                    resp = await apply_profile()
                    out['applied'] = bool(resp.get('success'))
                    out['apply_message'] = resp.get('message') or ''
                except NodeError as e:
                    out['applied'] = False
                    out['apply_message'] = str(e)
            return jsonify(out)
        except Exception as e:
            return _fail('profile', e)

    @admin_bp_instance.route('/api/tgfree/sync', methods=['POST'])
    async def tgfree_sync_now():
        denied = _admin_only_json()
        if denied:
            return denied
        try:
            from web_admin.core.tgfree.sync import collect_stats, sync_users

            stats = await collect_stats()
            result = await sync_users(reason='вручную')
            return jsonify({'ok': True, 'sync': result, 'stats': stats})
        except Exception as e:
            return _fail('sync', e)

    @admin_bp_instance.route('/api/tgfree/firewall', methods=['POST'])
    async def tgfree_firewall():
        denied = _admin_only_json()
        if denied:
            return denied
        try:
            from web_admin.core.tgfree.service import apply_firewall

            data = await request.get_json(silent=True) or {}
            status = await apply_firewall(data)
            await log_admin_action(
                action_type='tgfree_firewall', target_type='tgfree', target_id=None,
                summary=f"Фаервол ноды Telegram Free: {'вкл' if data.get('enabled') else 'выкл'}, SSH {data.get('ssh_mode')}",
            )
            return jsonify({'ok': True, 'status': status})
        except Exception as e:
            return _fail('firewall', e)

    @admin_bp_instance.route('/api/tgfree/system', methods=['GET'])
    async def tgfree_system():
        denied = _admin_only_json()
        if denied:
            return denied
        try:
            from web_admin.core.tgfree.service import system_stats
            return jsonify({'ok': True, 'system': await system_stats()})
        except Exception as e:
            return _fail('system', e)

    @admin_bp_instance.route('/api/tgfree/online', methods=['GET'])
    async def tgfree_online():
        denied = _admin_only_json()
        if denied:
            return denied
        try:
            from web_admin.core.tgfree.service import online_users
            return jsonify({'ok': True, 'users': await online_users()})
        except Exception as e:
            return _fail('online', e)

    @admin_bp_instance.route('/api/tgfree/user/<int:telegram_id>', methods=['GET'])
    async def tgfree_user(telegram_id: int):
        try:
            from web_admin.core.tgfree.service import user_detail
            data = await user_detail(telegram_id)
            data['can_edit'] = session.get('admin_role') == 'admin'
            return jsonify({'ok': True, **data})
        except Exception as e:
            return _fail('user', e)

    @admin_bp_instance.route('/api/tgfree/user/<int:telegram_id>/<action>', methods=['POST'])
    async def tgfree_user_action(telegram_id: int, action: str):
        denied = _admin_only_json()
        if denied:
            return denied
        try:
            from web_admin.core.tgfree import service

            data = await request.get_json(silent=True) or {}
            if action == 'reset':
                res = await service.user_reset_traffic(telegram_id)
                summary = 'Telegram Free: сброшен трафик ноды'
            elif action == 'limit':
                res = await service.user_set_limit(telegram_id, data.get('gb'))
                gb = data.get('gb')
                summary = f'Telegram Free: личный лимит {gb} ГБ' if str(gb or '').strip() else 'Telegram Free: общий лимит'
            elif action == 'reissue':
                res = await service.user_reissue(telegram_id)
                summary = 'Telegram Free: новый ключ ноды'
            else:
                return jsonify({'ok': False, 'error': 'Неизвестное действие'}), 404
            await log_admin_action(
                action_type='tgfree_user', target_type='user', target_id=str(telegram_id), summary=summary,
            )
            return jsonify({'ok': True, **res})
        except Exception as e:
            return _fail(f'user/{action}', e)

    @admin_bp_instance.route('/api/tgfree/core/update', methods=['POST'])
    async def tgfree_core_update():
        denied = _admin_only_json()
        if denied:
            return denied
        try:
            from web_admin.core.tgfree import store
            from web_admin.core.tgfree.client import NodeError, get_client, node_lock

            key = await store.get_node_key()
            if not key:
                raise NodeError('Нода не подключена')
            data = await request.get_json(silent=True) or {}
            version = str(data.get('version') or 'latest').strip()
            async with node_lock(key):
                resp = await get_client(key).call('UpdateCore', {'version': version, 'force': False})
            await log_admin_action(
                action_type='tgfree_core', target_type='tgfree', target_id=None,
                summary=f"Xray на ноде Telegram Free: {resp.get('old_version')} → {resp.get('new_version')}",
            )
            return jsonify({'ok': bool(resp.get('success')), 'result': resp, 'error': '' if resp.get('success') else resp.get('message')})
        except Exception as e:
            return _fail('core/update', e)

    @admin_bp_instance.route('/api/tgfree/core/geo', methods=['POST'])
    async def tgfree_core_geo():
        denied = _admin_only_json()
        if denied:
            return denied
        try:
            from web_admin.core.tgfree import store
            from web_admin.core.tgfree.client import NodeError, get_client, node_lock

            key = await store.get_node_key()
            if not key:
                raise NodeError('Нода не подключена')
            async with node_lock(key):
                resp = await get_client(key).call('UpdateGeoFiles', {'restart': True})
            if resp.get('success'):
                await log_admin_action(
                    action_type='tgfree_core', target_type='tgfree', target_id=None,
                    summary=f"geo-файлы на ноде Telegram Free: {', '.join(resp.get('updated') or []) or 'без изменений'}",
                )
            return jsonify({'ok': bool(resp.get('success')), 'result': resp, 'error': '' if resp.get('success') else resp.get('message')})
        except Exception as e:
            return _fail('core/geo', e)
