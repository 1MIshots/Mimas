"""Раздел «Продвижение» — рекламные кампании с расходами и ROMI."""
from datetime import datetime, timedelta, timezone
import time

from quart import Response, current_app, flash, redirect, render_template, request, session, url_for

from web_admin.core.promotion_campaigns import (
    CAMPAIGN_STATUSES,
    SORT_OPTIONS,
    SOURCE_TYPES,
    aggregate_campaign_stats,
    apply_list_filters,
    build_global_kpi,
    build_user_period_filter,
    campaigns_to_csv,
    enrich_campaign,
    filter_campaigns_for_user,
    load_campaigns,
    normalize_campaign,
    parse_period_args,
    save_campaigns,
    sort_campaigns,
    user_can_see_campaign,
    _parse_expense,
)

NOT_PARTNER = "COALESCE(invited_by_method, '') <> 'partner'"


def attach_promotion_routes(admin_bp_instance, query_db_func, execute_db_func):
    def _current_actor() -> tuple[bool, str]:
        is_admin = session.get('admin_role') == 'admin'
        user_id = str(session.get('admin_user_id') or '')
        return is_admin, user_id

    async def _page_urls() -> tuple[str, str]:
        from web_admin.core.page_urls import load_runtime_page_urls
        return await load_runtime_page_urls()

    def _build_links(bot_url: str, site_url: str, telegram_id: int) -> dict:
        bot = f"{bot_url}?start={telegram_id}" if bot_url else ''
        site = f"{site_url}/?ref={telegram_id}" if site_url else ''
        return {'bot': bot, 'site': site}

    async def _resolve_user(tid: int) -> dict | None:
        from web_admin.async_db import async_query_db
        return await async_query_db(
            """
            SELECT telegram_id, username, real_username,
                   COALESCE(is_blocked, 0) AS is_blocked
              FROM users WHERE telegram_id = ?
            """,
            (tid,), one=True,
        )

    async def _get_campaign_or_404(telegram_id: int) -> dict | None:
        is_admin, user_id = _current_actor()
        campaigns = await load_campaigns(query_db_func)
        campaign = next((c for c in campaigns if c['telegram_id'] == telegram_id), None)
        if not campaign:
            return None
        if not user_can_see_campaign(campaign, is_admin=is_admin, user_id=user_id):
            return None
        return campaign

    async def _enrich_all(campaigns: list[dict], period_cfg: dict) -> list[dict]:
        tids = [c['telegram_id'] for c in campaigns]
        from web_admin.async_db import async_query_db
        users_map: dict[int, dict] = {}
        if tids:
            ph = ','.join(['?'] * len(tids))
            rows = await async_query_db(
                f"""
                SELECT telegram_id, username, real_username, COALESCE(is_blocked, 0) AS is_blocked
                  FROM users WHERE telegram_id IN ({ph})
                """,
                tuple(tids),
            ) or []
            users_map = {int(r['telegram_id']): dict(r) for r in rows}

        agg = await aggregate_campaign_stats(async_query_db, tids, period_cfg)
        bot_url, site_url = await _page_urls()

        enriched = []
        for c in campaigns:
            tid = c['telegram_id']
            u = users_map.get(tid)
            enriched.append(enrich_campaign(
                c,
                agg.get(tid, {}),
                username=(u or {}).get('real_username') or (u or {}).get('username'),
                user_exists=u is not None,
                is_blocked=int((u or {}).get('is_blocked') or 0),
                links=_build_links(bot_url, site_url, tid),
            ))
        return enriched

    def _list_query_suffix() -> str:
        args = request.args
        parts = []
        for k in ('period', 'date_from', 'date_to', 'status', 'source', 'result', 'sort'):
            v = args.get(k)
            if v:
                parts.append(f'{k}={v}')
        return ('?' + '&'.join(parts)) if parts else ''

    @admin_bp_instance.route('/promotion', methods=['GET'])
    async def promotion_list():
        t0 = time.perf_counter()
        is_admin, user_id = _current_actor()
        period_cfg = parse_period_args(request.args)
        sort_key = (request.args.get('sort') or 'romi').strip()

        campaigns = filter_campaigns_for_user(
            await load_campaigns(query_db_func),
            is_admin=is_admin,
            user_id=user_id,
        )
        enriched = await _enrich_all(campaigns, period_cfg)
        enriched = apply_list_filters(enriched, request.args)
        enriched = sort_campaigns(enriched, sort_key)
        kpi = build_global_kpi(enriched)

        elapsed_ms = (time.perf_counter() - t0) * 1000
        if elapsed_ms > 800:
            current_app.logger.warning(
                f"[PROMOTION] promotion_list slow: {elapsed_ms:.0f}ms (campaigns={len(campaigns)})"
            )

        bot_url, site_url = await _page_urls()
        return await render_template(
            'promotion_list.html',
            campaigns=enriched,
            kpi=kpi,
            bot_url_page=bot_url,
            site_url_page=site_url,
            source_types=SOURCE_TYPES,
            campaign_statuses=CAMPAIGN_STATUSES,
            sort_options=SORT_OPTIONS,
            filters=period_cfg,
            filter_status=request.args.get('status') or '',
            filter_source=request.args.get('source') or '',
            filter_result=request.args.get('result') or '',
            sort_key=sort_key if sort_key in SORT_OPTIONS else 'romi',
            is_admin=is_admin,
        )

    @admin_bp_instance.route('/promotion/export.csv', methods=['GET'])
    async def promotion_export_csv():
        is_admin, user_id = _current_actor()
        period_cfg = parse_period_args(request.args)
        sort_key = (request.args.get('sort') or 'romi').strip()

        campaigns = filter_campaigns_for_user(
            await load_campaigns(query_db_func),
            is_admin=is_admin,
            user_id=user_id,
        )
        enriched = await _enrich_all(campaigns, period_cfg)
        enriched = apply_list_filters(enriched, request.args)
        enriched = sort_campaigns(enriched, sort_key)

        csv_body = campaigns_to_csv(enriched)
        return Response(
            '\ufeff' + csv_body,
            mimetype='text/csv; charset=utf-8',
            headers={'Content-Disposition': 'attachment; filename=promotion_campaigns.csv'},
        )

    @admin_bp_instance.route('/promotion/add', methods=['POST'])
    async def promotion_add():
        form = await request.form
        is_admin, user_id = _current_actor()
        tid_raw = (form.get('telegram_id') or '').strip()
        name = (form.get('name') or '').strip()[:120]
        source_type = (form.get('source_type') or 'other').strip()
        expense_raw = (form.get('expense') or '').strip()

        try:
            tid = int(tid_raw)
            if tid <= 0:
                raise ValueError
        except (TypeError, ValueError):
            await flash('Некорректный Telegram ID', 'danger')
            return redirect(url_for('admin.promotion_list'))

        if not name:
            await flash('Укажите название кампании', 'danger')
            return redirect(url_for('admin.promotion_list'))

        u = await _resolve_user(tid)
        if not u:
            await flash(
                f'Клиент с ID {tid} не найден. Сначала создайте его в «Клиенты».',
                'danger',
            )
            return redirect(url_for('admin.promotion_list'))

        campaigns = await load_campaigns(query_db_func)
        if any(c['telegram_id'] == tid for c in campaigns):
            await flash(f'Кампания для ID {tid} уже существует.', 'warning')
            return redirect(url_for('admin.promotion_list'))

        expense = None
        if expense_raw:
            try:
                val = float(expense_raw.replace(',', '.'))
                if val < 0:
                    raise ValueError
                expense = _parse_expense(val)
            except ValueError:
                await flash('Некорректный расход', 'danger')
                return redirect(url_for('admin.promotion_list'))

        new_c = normalize_campaign({
            'telegram_id': tid,
            'name': name,
            'created_at': datetime.now(timezone.utc).isoformat(),
            'expense': expense,
            'source_type': source_type,
            'status': 'active',
            'created_by': user_id,
        })
        campaigns.append(new_c)
        await save_campaigns(execute_db_func, campaigns)
        await flash(f'Кампания «{name}» создана', 'success')
        return redirect(url_for('admin.promotion_list'))

    @admin_bp_instance.route('/promotion/<int:telegram_id>/rename', methods=['POST'])
    async def promotion_rename(telegram_id: int):
        campaign = await _get_campaign_or_404(telegram_id)
        if not campaign:
            await flash('Кампания не найдена', 'danger')
            return redirect(url_for('admin.promotion_list'))

        name = (await request.form).get('name', '').strip()[:120]
        if not name:
            await flash('Название не может быть пустым', 'danger')
            return redirect(url_for('admin.promotion_details', telegram_id=telegram_id))

        campaigns = await load_campaigns(query_db_func)
        for c in campaigns:
            if c['telegram_id'] == telegram_id:
                c['name'] = name
                break
        await save_campaigns(execute_db_func, campaigns)
        await flash('Название обновлено', 'success')
        return redirect(url_for('admin.promotion_details', telegram_id=telegram_id))

    @admin_bp_instance.route('/promotion/<int:telegram_id>/update', methods=['POST'])
    async def promotion_update(telegram_id: int):
        campaign = await _get_campaign_or_404(telegram_id)
        if not campaign:
            await flash('Кампания не найдена', 'danger')
            return redirect(url_for('admin.promotion_list'))

        form = await request.form
        campaigns = await load_campaigns(query_db_func)
        target = next((c for c in campaigns if c['telegram_id'] == telegram_id), None)
        if not target:
            await flash('Кампания не найдена', 'danger')
            return redirect(url_for('admin.promotion_list'))

        status = (form.get('status') or target.get('status') or 'active').strip()
        if status in CAMPAIGN_STATUSES:
            target['status'] = status

        source = (form.get('source_type') or target.get('source_type') or 'other').strip()
        if source in SOURCE_TYPES:
            target['source_type'] = source

        expense_mode = (form.get('expense_mode') or 'set').strip()
        expense_raw = (form.get('expense') or '').strip()
        if expense_raw:
            try:
                val = max(0.0, float(expense_raw.replace(',', '.')))
                if expense_mode == 'add':
                    base = float(target.get('expense') or 0)
                    target['expense'] = _parse_expense(base + val)
                else:
                    target['expense'] = _parse_expense(val)
            except ValueError:
                await flash('Некорректная сумма расхода', 'danger')
                return redirect(url_for('admin.promotion_details', telegram_id=telegram_id))

        await save_campaigns(execute_db_func, campaigns)
        await flash('Кампания обновлена', 'success')
        return redirect(url_for('admin.promotion_details', telegram_id=telegram_id))

    @admin_bp_instance.route('/promotion/<int:telegram_id>/delete', methods=['POST'])
    async def promotion_delete(telegram_id: int):
        campaign = await _get_campaign_or_404(telegram_id)
        if not campaign:
            await flash('Кампания не найдена', 'danger')
            return redirect(url_for('admin.promotion_list'))

        campaigns = await load_campaigns(query_db_func)
        new = [c for c in campaigns if c['telegram_id'] != telegram_id]
        await save_campaigns(execute_db_func, new)
        await flash('Кампания удалена. Реф-связи сохранены.', 'success')
        return redirect(url_for('admin.promotion_list'))

    @admin_bp_instance.route('/promotion/<int:telegram_id>', methods=['GET'])
    async def promotion_details(telegram_id: int):
        from web_admin.async_db import async_query_db

        campaign = await _get_campaign_or_404(telegram_id)
        if not campaign:
            await flash('Кампания не найдена', 'danger')
            return redirect(url_for('admin.promotion_list'))

        period_cfg = parse_period_args(request.args)
        is_admin, _ = _current_actor()
        owner = await _resolve_user(telegram_id)
        bot_url, site_url = await _page_urls()
        links = _build_links(bot_url, site_url, telegram_id)

        stats_map = await aggregate_campaign_stats(async_query_db, [telegram_id], period_cfg)
        enriched = enrich_campaign(
            campaign,
            stats_map.get(telegram_id, {}),
            username=(owner or {}).get('real_username') or (owner or {}).get('username'),
            user_exists=owner is not None,
            is_blocked=int((owner or {}).get('is_blocked') or 0),
            links=links,
        )

        user_period_clause, user_period_params = build_user_period_filter(period_cfg)

        invited = enriched['invited']
        try:
            page = max(1, int(request.args.get('page', 1)))
        except (TypeError, ValueError):
            page = 1
        per_page = 20
        total_pages = max(1, (invited + per_page - 1) // per_page)
        page = min(page, total_pages)
        offset = (page - 1) * per_page

        refs = await async_query_db(
            f"""
            SELECT u.telegram_id, u.username, u.real_username, u.created_at,
                   u.REDACTED_CONFIG_VALUE_end_date, COALESCE(u.is_blocked, 0) AS is_blocked,
                   (SELECT COUNT(*) FROM payments p
                     WHERE p.telegram_id = u.telegram_id AND p.status = 'succeeded') AS pays_count,
                   (SELECT COALESCE(SUM(p.amount), 0) FROM payments p
                     WHERE p.telegram_id = u.telegram_id AND p.status = 'succeeded') AS pays_sum
              FROM users u
             WHERE u.invited_by = ? AND {NOT_PARTNER}
               AND COALESCE(u.is_blocked, 0) = 0
               {user_period_clause}
             ORDER BY datetime(u.created_at) DESC, u.telegram_id DESC
             LIMIT ? OFFSET ?
            """,
            (telegram_id, *user_period_params, per_page, offset),
        ) or []

        now_utc = datetime.now(timezone.utc)
        referrals = []
        for r in refs:
            sub = r.get('REDACTED_CONFIG_VALUE_end_date')
            sub_status = 'none'
            if sub:
                try:
                    end = datetime.fromisoformat(str(sub).replace('Z', '+00:00'))
                    if end.tzinfo is None:
                        end = end.replace(tzinfo=timezone.utc)
                    sub_status = 'active' if end > now_utc else 'expired'
                except Exception:
                    pass
            referrals.append({
                'telegram_id': r.get('telegram_id'),
                'username': r.get('username'),
                'real_username': r.get('real_username'),
                'created_at': r.get('created_at'),
                'sub_status': sub_status,
                'pays_count': int(r.get('pays_count') or 0),
                'pays_sum': float(r.get('pays_sum') or 0),
            })

        spark_rows = await async_query_db(
            f"""
            SELECT date(u.created_at) AS d, COUNT(*) AS c
              FROM users u
             WHERE u.invited_by = ? AND {NOT_PARTNER}
               AND date(u.created_at) >= date('now', '-29 days')
             GROUP BY date(u.created_at) ORDER BY d ASC
            """,
            (telegram_id,),
        ) or []
        spark_map = {r['d']: int(r['c'] or 0) for r in spark_rows}
        today = datetime.now(timezone.utc).date()
        chart_days = [
            {'date': (today - timedelta(days=i)).isoformat(), 'value': spark_map.get((today - timedelta(days=i)).isoformat(), 0)}
            for i in range(29, -1, -1)
        ]

        kpi = {
            'invited': enriched['invited'],
            'paid_users': enriched['paid_users'],
            'total_payments': enriched['total_payments'],
            'revenue': enriched['revenue'],
            'conv': enriched['conv'],
            'active_subs': 0,
            'expired_subs': 0,
            'no_sub': 0,
            'trial_only': 0,
            **{k: enriched[k] for k in (
                'expense', 'cac', 'profit', 'romi', 'avg_check', 'has_expense',
                'renewals_2', 'renewals_3', 'median_days_to_pay',
                'romi_bar_width', 'romi_bar_class',
            )},
        }

        for q, key in (
            (f"SELECT COUNT(*) AS c FROM users WHERE invited_by = ? AND {NOT_PARTNER} AND COALESCE(is_blocked,0)=0 AND REDACTED_CONFIG_VALUE_end_date IS NOT NULL AND datetime(REDACTED_CONFIG_VALUE_end_date) > datetime('now')", 'active_subs'),
            (f"SELECT COUNT(*) AS c FROM users WHERE invited_by = ? AND {NOT_PARTNER} AND COALESCE(is_blocked,0)=0 AND REDACTED_CONFIG_VALUE_end_date IS NOT NULL AND datetime(REDACTED_CONFIG_VALUE_end_date) <= datetime('now')", 'expired_subs'),
            (f"SELECT COUNT(*) AS c FROM users WHERE invited_by = ? AND {NOT_PARTNER} AND COALESCE(is_blocked,0)=0 AND REDACTED_CONFIG_VALUE_end_date IS NULL", 'no_sub'),
        ):
            row = await async_query_db(q, (telegram_id,), one=True)
            kpi[key] = int((row or {}).get('c') or 0)

        trial_row = await async_query_db(
            f"""
            SELECT COUNT(*) AS c FROM users u
             WHERE u.invited_by = ? AND COALESCE(u.invited_by_method,'') <> 'partner'
               AND COALESCE(u.is_blocked,0)=0 AND COALESCE(u.is_trial_used,0)=1
               AND NOT EXISTS (SELECT 1 FROM payments p WHERE p.telegram_id=u.telegram_id AND p.status='succeeded')
            """,
            (telegram_id,), one=True,
        )
        kpi['trial_only'] = int((trial_row or {}).get('c') or 0)

        return await render_template(
            'promotion_details.html',
            campaign=enriched,
            owner=owner,
            kpi=kpi,
            chart_days=chart_days,
            referrals=referrals,
            page=page,
            total_pages=total_pages,
            invited_total=invited,
            links=links,
            bot_url_page=bot_url,
            site_url_page=site_url,
            source_types=SOURCE_TYPES,
            campaign_statuses=CAMPAIGN_STATUSES,
            filters=period_cfg,
            is_admin=is_admin,
        )
