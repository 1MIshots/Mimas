"""Превью пула WIFI AUTO по хостам Remnawave (те же правила, что xuiweb/balancer)."""

from __future__ import annotations

from typing import Any

from xuiweb.balancer.countries import COUNTRY_PATTERNS, detect_country_from_remark
from xuiweb.balancer.groups import (
    is_auto_excluded_outbound,
    is_lte_outbound,
    is_no_auto_outbound,
    is_russia_outbound,
    match_name_patterns,
    resolve_groups,
)
from xuiweb.balancer.node_stats import parse_host_stat_rules
from xuiweb.balancer.settings import parse_balancer_settings

_REASON_LABELS = {
    'no_auto': 'no auto в имени',
    'russia': 'Россия — всегда вне WIFI AUTO',
    'lte': 'LTE-триггер → LTE AUTO',
    'exclude': 'подстрока из исключений',
    'auto_false': 'тег AUTO:FALSE',
    'other': 'не в WIFI AUTO',
}


def _host_remark(host: dict) -> str:
    return str(host.get('remark') or host.get('tag') or host.get('address') or '').strip()


def _host_tags(host: dict) -> list[str]:
    raw = host.get('tags')
    if raw is None:
        single = host.get('tag')
        raw = [single] if single else []
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        return []
    return [str(item).strip() for item in raw if str(item or '').strip()]


def _is_disabled(host: dict) -> bool:
    return bool(host.get('is_disabled') or host.get('isDisabled'))


def _country_meta(remark: str) -> dict[str, str]:
    detected = detect_country_from_remark(remark)
    if not detected:
        return {'key': 'unknown', 'emoji': '', 'label': 'Без страны'}
    key = str(detected.get('country') or 'unknown')
    info = COUNTRY_PATTERNS.get(key) or {}
    return {
        'key': key,
        'emoji': str(detected.get('emoji') or info.get('emoji') or ''),
        'label': str(info.get('label') or key),
    }


def _group_countries(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    buckets: dict[str, dict[str, Any]] = {}
    for item in items:
        meta = _country_meta(item['remark'])
        bucket = buckets.setdefault(meta['key'], {
            'key': meta['key'],
            'emoji': meta['emoji'],
            'label': meta['label'],
            'hosts': [],
        })
        if not bucket['emoji'] and meta['emoji']:
            bucket['emoji'] = meta['emoji']
        bucket['hosts'].append({
            'uuid': item.get('uuid') or '',
            'remark': item['remark'],
            'auto_true': bool(item.get('auto_true')),
        })
    countries = list(buckets.values())
    for country in countries:
        country['count'] = len(country['hosts'])
    countries.sort(key=lambda row: (-int(row['count']), str(row['label'])))
    return countries


def _out_reason(
    remark: str,
    *,
    groups: dict[str, list[str]] | None,
    lte_triggers: list[str],
    auto_exclude_patterns: list[str],
    no_auto: bool,
    auto_false: bool,
) -> str:
    if no_auto:
        return 'no_auto'
    if auto_false:
        return 'auto_false'
    if is_russia_outbound(remark, groups):
        return 'russia'
    if is_lte_outbound(remark, lte_triggers):
        return 'lte'
    if match_name_patterns(remark, auto_exclude_patterns):
        return 'exclude'
    return 'other'


def classify_hosts_for_wifi_auto(
    hosts: list[dict] | None,
    *,
    lte_triggers: list[str] | None = None,
    auto_exclude_patterns: list[str] | None = None,
) -> dict[str, Any]:
    """Раскладывает хосты Remnawave по WIFI AUTO / LTE AUTO / вне WIFI AUTO.

    Правила совпадают с ``transform.py``:
    «no auto» всегда вне AUTO; Россия / LTE / exclude — вне WIFI AUTO,
    кроме тега ``AUTO:TRUE``; ``AUTO:FALSE`` режет оба AUTO-пула.
    """
    all_hosts = [h for h in (hosts or []) if isinstance(h, dict)]
    enabled = [h for h in all_hosts if not _is_disabled(h)]
    groups = resolve_groups(enabled)
    lte_pats = [str(x).strip() for x in (lte_triggers or []) if str(x).strip()]
    exclude_pats = [str(x).strip() for x in (auto_exclude_patterns or []) if str(x).strip()]

    wifi_items: list[dict[str, Any]] = []
    lte_items: list[dict[str, Any]] = []
    out_items: list[dict[str, Any]] = []

    for host in enabled:
        remark = _host_remark(host)
        if not remark:
            continue
        rules = parse_host_stat_rules(_host_tags(host))
        auto_flag = rules.get('auto')
        no_auto = is_no_auto_outbound(remark)
        excluded = is_auto_excluded_outbound(
            remark,
            groups,
            lte_patterns=lte_pats,
            auto_exclude_patterns=exclude_pats,
        )

        in_wifi = False
        if not no_auto:
            if (not excluded) or auto_flag is True:
                in_wifi = True
            if auto_flag is False:
                in_wifi = False

        in_lte = (not no_auto) and is_lte_outbound(remark, lte_pats)
        if auto_flag is False:
            in_lte = False

        item = {
            'uuid': str(host.get('uuid') or ''),
            'remark': remark,
            'auto_true': auto_flag is True,
        }
        if in_wifi:
            wifi_items.append(item)
        if in_lte:
            lte_items.append(dict(item))
        if not in_wifi:
            reason = _out_reason(
                remark,
                groups=groups,
                lte_triggers=lte_pats,
                auto_exclude_patterns=exclude_pats,
                no_auto=no_auto,
                auto_false=auto_flag is False,
            )
            out_item = dict(item)
            out_item['reason'] = reason
            out_item['reason_label'] = _REASON_LABELS.get(reason, reason)
            out_items.append(out_item)

    out_by_reason: dict[str, list[dict[str, Any]]] = {
        'russia': [],
        'lte': [],
        'no_auto': [],
        'exclude': [],
        'auto_false': [],
        'other': [],
    }
    for item in out_items:
        out_by_reason.setdefault(item['reason'], []).append(item)

    return {
        'hosts_total': len(all_hosts),
        'hosts_enabled': len(enabled),
        'hosts_disabled': len(all_hosts) - len(enabled),
        'wifi': {
            'count': len(wifi_items),
            'countries': _group_countries(wifi_items),
        },
        'lte': {
            'count': len(lte_items),
            'countries': _group_countries(lte_items),
        },
        'out': {
            'count': len(out_items),
            'by_reason': {
                key: {
                    'label': _REASON_LABELS.get(key, key),
                    'count': len(rows),
                    'hosts': rows,
                }
                for key, rows in out_by_reason.items()
                if rows
            },
        },
    }


def classify_hosts_from_settings(
    hosts: list[dict] | None,
    settings: dict[str, str | None] | None = None,
) -> dict[str, Any]:
    cfg = parse_balancer_settings(settings)
    return classify_hosts_for_wifi_auto(
        hosts,
        lte_triggers=cfg.lte_triggers,
        auto_exclude_patterns=cfg.auto_exclude_patterns,
    )
