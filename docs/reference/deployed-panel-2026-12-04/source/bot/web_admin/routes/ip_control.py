"""Раздел Remnawave → IP Control."""
from quart import jsonify, render_template, request

from loguru import logger

from app_config import app_conf
from web_admin.core.ip_control_journal import get_journal_run, list_journal_runs, purge_journal
from web_admin.core.ip_control_scanner import (
    bind_ip_control_scheduler,
    get_ip_control_scan_job,
    get_ip_control_task_status,
    load_ip_control_settings,
    load_ip_control_task_settings,
    save_ip_control_settings,
    save_ip_control_task_settings,
    start_ip_control_scan_job,
    sync_ip_control_task_scheduler,
)


def attach_ip_control_routes(admin_bp_instance):
    @admin_bp_instance.route('/remnawave/ip-control', methods=['GET'])
    async def remnawave_ip_control_page():
        await app_conf.load_settings()
        settings = await load_ip_control_settings()
        task_settings = await load_ip_control_task_settings()
        task_status = get_ip_control_task_status()
        return await render_template(
            'remnawave_ip_control.html',
            settings=settings,
            task_settings=task_settings,
            task_status=task_status,
            admin_secret_path=app_conf.get('admin_secret_path', ''),
        )

    @admin_bp_instance.route('/api/remnawave/ip-control/scan', methods=['GET'])
    async def api_ip_control_scan():
        """Старт сканирования. Кэш — сразу; иначе фоновая джоба."""
        try:
            force = request.args.get('force', '0').strip().lower() in ('1', 'true', 'yes')
            if force:
                started = await start_ip_control_scan_job(force=True)
                return jsonify(started), 202
            started = await start_ip_control_scan_job(force=False)
            if started.get('ready') and started.get('result'):
                return jsonify(started['result']), 200
            return jsonify(started), 202
        except Exception as e:
            logger.error(f"api_ip_control_scan: {type(e).__name__}: {e}", exc_info=True)
            return jsonify({'ok': False, 'error': 'internal', 'message': str(e)}), 500

    @admin_bp_instance.route('/api/remnawave/ip-control/scan/<job_id>', methods=['GET'])
    async def api_ip_control_scan_status(job_id: str):
        try:
            job = get_ip_control_scan_job(job_id)
            if not job:
                return jsonify({
                    'ok': False,
                    'error': 'not_found',
                    'message': 'Задача сканирования не найдена или устарела.',
                }), 404
            if job.get('status') == 'done' and job.get('result'):
                return jsonify(job['result']), 200
            if job.get('status') == 'error':
                return jsonify({
                    'ok': False,
                    'error': 'scan_failed',
                    'message': job.get('message') or 'Ошибка сканирования',
                }), 200
            return jsonify(job), 202
        except Exception as e:
            logger.error(f"api_ip_control_scan_status: {type(e).__name__}: {e}")
            return jsonify({'ok': False, 'error': 'internal', 'message': str(e)}), 500

    @admin_bp_instance.route('/api/remnawave/ip-control/settings', methods=['POST'])
    async def api_ip_control_settings():
        try:
            data = await request.get_json(silent=True) or {}
            settings = await save_ip_control_settings(
                active_window_sec=int(data.get('active_window_sec', 300)),
                tolerance=float(data.get('tolerance', 1.5)),
                cache_ttl_sec=int(data.get('cache_ttl_sec', 120)),
            )
            return jsonify({'ok': True, 'settings': settings})
        except Exception as e:
            logger.error(f"api_ip_control_settings: {type(e).__name__}: {e}")
            return jsonify({'ok': False, 'error': str(e)}), 400

    @admin_bp_instance.route('/api/remnawave/ip-control/task-settings', methods=['POST'])
    async def api_ip_control_task_settings():
        try:
            data = await request.get_json(silent=True) or {}
            enabled = bool(data.get('enabled'))
            task_settings = await save_ip_control_task_settings(
                enabled=enabled,
                interval_min=int(data.get('interval_min', 10)),
                active_window_sec=int(data.get('active_window_sec', 300)),
                tolerance=float(data.get('tolerance', 1.5)),
                ignore_subnets=bool(data.get('ignore_subnets')),
                ignore_same_asn=bool(data.get('ignore_same_asn')),
                ignore_ipv6=bool(data.get('ignore_ipv6')),
                ignore_project_ips=bool(data.get('ignore_project_ips', True)),
                ignore_tg_ids=str(data.get('ignore_tg_ids') or '').strip(),
                notify_tg_ids=str(data.get('notify_tg_ids') or '').strip(),
            )
            return jsonify({
                'ok': True,
                'settings': task_settings,
                'status': get_ip_control_task_status(),
            })
        except Exception as e:
            logger.error(f"api_ip_control_task_settings: {type(e).__name__}: {e}")
            return jsonify({'ok': False, 'error': str(e)}), 400

    @admin_bp_instance.route('/api/remnawave/ip-control/task-status', methods=['GET'])
    async def api_ip_control_task_status():
        try:
            return jsonify({
                'ok': True,
                'status': get_ip_control_task_status(),
                'settings': await load_ip_control_task_settings(),
            })
        except Exception as e:
            logger.error(f"api_ip_control_task_status: {type(e).__name__}: {e}")
            return jsonify({'ok': False, 'error': str(e)}), 500

    @admin_bp_instance.route('/api/remnawave/ip-control/journal/purge', methods=['POST'])
    async def api_ip_control_journal_purge():
        try:
            data = await request.get_json(silent=True) or {}
            mode = str(data.get('mode') or '').strip().lower()
            return jsonify(await purge_journal(mode=mode))
        except ValueError as e:
            return jsonify({'ok': False, 'error': str(e)}), 400
        except Exception as e:
            logger.error(f"api_ip_control_journal_purge: {type(e).__name__}: {e}")
            return jsonify({'ok': False, 'error': str(e)}), 500

    @admin_bp_instance.route('/api/remnawave/ip-control/journal', methods=['GET'])
    async def api_ip_control_journal_list():
        try:
            page = int(request.args.get('page', 1))
            limit = int(request.args.get('limit', 30))
            tg_raw = (request.args.get('telegram_id') or '').strip()
            telegram_id = int(tg_raw) if tg_raw.isdigit() else None
            return jsonify(await list_journal_runs(
                page=page,
                limit=limit,
                telegram_id=telegram_id,
            ))
        except Exception as e:
            logger.error(f"api_ip_control_journal_list: {type(e).__name__}: {e}")
            return jsonify({'ok': False, 'error': str(e)}), 500

    @admin_bp_instance.route('/api/remnawave/ip-control/journal/<run_id>', methods=['GET'])
    async def api_ip_control_journal_run(run_id: str):
        try:
            tg_raw = (request.args.get('telegram_id') or '').strip()
            telegram_id = int(tg_raw) if tg_raw.isdigit() else None
            data = await get_journal_run(run_id, telegram_id=telegram_id)
            if not data:
                return jsonify({'ok': False, 'error': 'not_found'}), 404
            return jsonify(data)
        except Exception as e:
            logger.error(f"api_ip_control_journal_run: {type(e).__name__}: {e}")
            return jsonify({'ok': False, 'error': str(e)}), 500
