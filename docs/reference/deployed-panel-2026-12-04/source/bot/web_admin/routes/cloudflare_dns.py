"""Cloudflare DNS — зоны и записи в разделе Инструменты."""
from quart import jsonify, render_template, request
from loguru import logger

from app_config import app_conf
from web_admin.core.cloudflare_dns import (
    build_record_body,
    cf_request,
    cf_token,
    list_all,
    serialize_record,
    serialize_zone,
)


def attach_cloudflare_dns_routes(admin_bp_instance):
    @admin_bp_instance.route('/tools/cloudflare-dns')
    async def cloudflare_dns_page():
        await app_conf.load_settings()
        return await render_template(
            'cloudflare_dns.html',
            admin_secret_path=app_conf.get('admin_secret_path', ''),
            has_cf_token=bool(cf_token()),
        )

    @admin_bp_instance.route('/api/cf-dns/zones')
    async def api_cf_dns_zones():
        zones, err, status = await list_all('/zones')
        if err:
            return jsonify({'ok': False, 'error': err}), status if status >= 400 else 400
        items = [serialize_zone(z) for z in zones if isinstance(z, dict)]
        items.sort(key=lambda z: z['name'])
        return jsonify({'ok': True, 'zones': items})

    @admin_bp_instance.route('/api/cf-dns/zones/<zone_id>/records')
    async def api_cf_dns_records(zone_id):
        zone_id = (zone_id or '').strip()
        if not zone_id:
            return jsonify({'ok': False, 'error': 'Не указана зона'}), 400
        records, err, status = await list_all(f'/zones/{zone_id}/dns_records')
        if err:
            return jsonify({'ok': False, 'error': err}), status if status >= 400 else 400
        items = [serialize_record(r) for r in records if isinstance(r, dict)]
        items.sort(key=lambda r: (r['type'], r['name']))
        return jsonify({'ok': True, 'records': items})

    @admin_bp_instance.route('/api/cf-dns/zones/<zone_id>/records', methods=['POST'])
    async def api_cf_dns_create(zone_id):
        zone_id = (zone_id or '').strip()
        payload = await request.get_json(silent=True) or {}
        body = build_record_body(payload, partial=False)
        if not body.get('type') or not body.get('name') or not body.get('content'):
            return jsonify({'ok': False, 'error': 'Нужны тип, имя и содержимое записи'}), 400
        result, err, status = await cf_request(
            'POST', f'/zones/{zone_id}/dns_records', json_body=body
        )
        if err:
            logger.warning(f'cf-dns create: {err}')
            return jsonify({'ok': False, 'error': err}), status if status >= 400 else 400
        return jsonify({'ok': True, 'record': serialize_record(result or {})})

    @admin_bp_instance.route('/api/cf-dns/zones/<zone_id>/records/<record_id>', methods=['PATCH'])
    async def api_cf_dns_update(zone_id, record_id):
        zone_id = (zone_id or '').strip()
        record_id = (record_id or '').strip()
        payload = await request.get_json(silent=True) or {}
        body = build_record_body(payload, partial=True)
        if not body:
            return jsonify({'ok': False, 'error': 'Нет полей для обновления'}), 400
        result, err, status = await cf_request(
            'PATCH', f'/zones/{zone_id}/dns_records/{record_id}', json_body=body
        )
        if err:
            logger.warning(f'cf-dns update: {err}')
            return jsonify({'ok': False, 'error': err}), status if status >= 400 else 400
        return jsonify({'ok': True, 'record': serialize_record(result or {})})

    @admin_bp_instance.route('/api/cf-dns/zones/<zone_id>/records/<record_id>', methods=['DELETE'])
    async def api_cf_dns_delete(zone_id, record_id):
        zone_id = (zone_id or '').strip()
        record_id = (record_id or '').strip()
        _, err, status = await cf_request('DELETE', f'/zones/{zone_id}/dns_records/{record_id}')
        if err:
            logger.warning(f'cf-dns delete: {err}')
            return jsonify({'ok': False, 'error': err}), status if status >= 400 else 400
        return jsonify({'ok': True})
