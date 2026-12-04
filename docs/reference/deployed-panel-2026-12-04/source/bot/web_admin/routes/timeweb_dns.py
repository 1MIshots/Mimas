"""Timeweb DNS — домены и записи в разделе Инструменты."""
from quart import jsonify, render_template, request
from loguru import logger

from app_config import app_conf
from web_admin.core.timeweb_dns import (
    _enc_fqdn,
    build_record_body,
    ensure_subdomain,
    list_paged,
    relative_host,
    serialize_domain,
    serialize_record,
    tw_request,
    tw_token,
)


def attach_timeweb_dns_routes(admin_bp_instance):
    @admin_bp_instance.route('/tools/timeweb-dns')
    async def timeweb_dns_page():
        await app_conf.load_settings()
        return await render_template(
            'timeweb_dns.html',
            admin_secret_path=app_conf.get('admin_secret_path', ''),
            has_tw_token=bool(tw_token()),
        )

    @admin_bp_instance.route('/api/tw-dns/domains')
    async def api_tw_dns_domains():
        domains, err, status = await list_paged('/domains', 'domains')
        if err:
            return jsonify({'ok': False, 'error': err}), status if status >= 400 else 400
        items = [serialize_domain(d) for d in domains if isinstance(d, dict) and d.get('fqdn')]
        items.sort(key=lambda z: z['name'])
        return jsonify({'ok': True, 'domains': items})

    @admin_bp_instance.route('/api/tw-dns/domains/<fqdn>/records')
    async def api_tw_dns_records(fqdn):
        fqdn = (fqdn or '').strip().rstrip('.').lower()
        if not fqdn:
            return jsonify({'ok': False, 'error': 'Не указан домен'}), 400
        hosts = [fqdn]
        payload, err, status = await tw_request('GET', f'/domains/{_enc_fqdn(fqdn)}')
        if not err and isinstance(payload, dict):
            domain = payload.get('domain') if isinstance(payload.get('domain'), dict) else payload
            for sub in (domain.get('subdomains') or []) if isinstance(domain, dict) else []:
                if isinstance(sub, dict):
                    sf = str(sub.get('fqdn') or '').strip().rstrip('.').lower()
                    if sf and sf not in hosts:
                        hosts.append(sf)

        items = []
        seen = set()
        first_err = None
        first_status = 200
        for host in hosts:
            recs, rerr, rstatus = await list_paged(f'/domains/{_enc_fqdn(host)}/dns-records', 'dns_records')
            if rerr:
                if host == fqdn:
                    first_err, first_status = rerr, rstatus
                continue
            for rec in recs:
                if not isinstance(rec, dict):
                    continue
                row = serialize_record(rec, zone=host, locked=False)
                key = row['id'] or f"{row['type']}:{row['name']}:{row['content']}"
                if key in seen:
                    continue
                seen.add(key)
                items.append(row)

        if first_err and not items:
            return jsonify({'ok': False, 'error': first_err}), first_status if first_status >= 400 else 400

        defaults, _, _ = await list_paged(
            f'/domains/{_enc_fqdn(fqdn)}/default-dns-records', 'dns_records'
        )
        for rec in defaults:
            if not isinstance(rec, dict):
                continue
            row = serialize_record(rec, zone=fqdn, locked=True)
            key = row['id'] or f"def:{row['type']}:{row['name']}:{row['content']}"
            if key in seen:
                continue
            seen.add(key)
            items.append(row)

        items.sort(key=lambda r: (r['type'], r['name']))
        return jsonify({'ok': True, 'records': items})

    @admin_bp_instance.route('/api/tw-dns/domains/<fqdn>/records', methods=['POST'])
    async def api_tw_dns_create(fqdn):
        fqdn = (fqdn or '').strip().rstrip('.').lower()
        payload = await request.get_json(silent=True) or {}
        body = build_record_body(payload, fqdn, partial=False)
        if not body.get('type') or not body.get('value'):
            return jsonify({'ok': False, 'error': 'Нужны тип и содержимое записи'}), 400
        rel = relative_host(str(payload.get('name') or ''), fqdn)
        if rel:
            sub_err = await ensure_subdomain(fqdn, rel)
            if sub_err:
                return jsonify({'ok': False, 'error': sub_err}), 400
        result, err, status = await tw_request(
            'POST', f'/domains/{_enc_fqdn(fqdn)}/dns-records', json_body=body
        )
        if err:
            logger.warning(f'tw-dns create: {err}')
            return jsonify({'ok': False, 'error': err}), status if status >= 400 else 400
        rec = result.get('dns_record') if isinstance(result, dict) else result
        host = body.get('subdomain') or fqdn
        return jsonify({'ok': True, 'record': serialize_record(rec or {}, zone=host)})

    @admin_bp_instance.route('/api/tw-dns/hosts/<fqdn>/records/<record_id>', methods=['PATCH'])
    async def api_tw_dns_update(fqdn, record_id):
        fqdn = (fqdn or '').strip().rstrip('.').lower()
        record_id = (record_id or '').strip()
        payload = await request.get_json(silent=True) or {}
        body = build_record_body(payload, fqdn, partial=True)
        if not body:
            return jsonify({'ok': False, 'error': 'Нет полей для обновления'}), 400
        result, err, status = await tw_request(
            'PATCH', f'/domains/{_enc_fqdn(fqdn)}/dns-records/{record_id}', json_body=body
        )
        if err:
            logger.warning(f'tw-dns update: {err}')
            return jsonify({'ok': False, 'error': err}), status if status >= 400 else 400
        rec = result.get('dns_record') if isinstance(result, dict) else result
        return jsonify({'ok': True, 'record': serialize_record(rec or {}, zone=fqdn)})

    @admin_bp_instance.route('/api/tw-dns/hosts/<fqdn>/records/<record_id>', methods=['DELETE'])
    async def api_tw_dns_delete(fqdn, record_id):
        fqdn = (fqdn or '').strip().rstrip('.').lower()
        record_id = (record_id or '').strip()
        _, err, status = await tw_request(
            'DELETE', f'/domains/{_enc_fqdn(fqdn)}/dns-records/{record_id}'
        )
        if err:
            logger.warning(f'tw-dns delete: {err}')
            return jsonify({'ok': False, 'error': err}), status if status >= 400 else 400
        return jsonify({'ok': True})
