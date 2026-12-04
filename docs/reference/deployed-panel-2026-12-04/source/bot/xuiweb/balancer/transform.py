"""Apply smart balancing to Remnawave Xray JSON REDACTED_CONFIG_VALUE."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

from xuiweb.remnawave_api import fetch_rw_hosts
from .generator import build_group_config, build_standalone_config, prepare_base_template
from .groups import (
    collect_all_proxy_outbounds,
    collect_passthrough_configs,
    group_outbounds,
    is_auto_excluded_outbound,
    is_fake_config,
    is_lte_outbound,
    is_no_auto_outbound,
    resolve_groups,
    standalone_display_name,
)
from .node_stats import (
    NodeStatsCache,
    NodeStatsSettings,
    build_host_node_map,
    build_host_stat_rules_map,
    filter_auto_pool_by_host_rules,
    lookup_host_stat_rules,
    node_stats_cache,
)
from .routing import RoutingSettings, parse_routing_config
from .settings import BALANCER_MODE_AUTO_ONLY, BalancerSettings

logger = logging.getLogger(__name__)

_XRAY_JSON_CLIENT_MARKERS = ('happ', 'incy', 'v2raytun')


@dataclass
class BalancerOptions:
    node_stats: NodeStatsSettings | None = None
    routing: RoutingSettings | None = None
    routing_lte: RoutingSettings | None = None
    balancer: BalancerSettings = field(default_factory=BalancerSettings)


def parse_ua_rules(raw: str | None) -> tuple[str, ...]:
    """Подстроки UA из textarea: по строкам или через запятую."""
    if not raw:
        return ()
    rules: list[str] = []
    for chunk in str(raw).replace(',', '\n').split('\n'):
        rule = chunk.strip().lower()
        if rule:
            rules.append(rule)
    return tuple(rules)


def _ua_matches_any_rule(user_agent: str, rules: tuple[str, ...]) -> bool:
    if not user_agent or not rules:
        return False
    ua = user_agent.lower()
    return any(rule in ua for rule in rules)


def is_xray_json_client(
    user_agent: str | None,
    allowed_markers: tuple[str, ...] | list[str] | None = None,
) -> bool:
    if not user_agent:
        return False
    markers = allowed_markers if allowed_markers is not None else _XRAY_JSON_CLIENT_MARKERS
    if not markers:
        return False
    ua = user_agent.lower()
    return any(marker in ua for marker in markers)


def should_give_xray_json(
    user_agent: str | None,
    *,
    mode: str = 'apps',
    allowed_markers: tuple[str, ...] | list[str] | None = None,
    ua_rules: str | tuple[str, ...] | list[str] | None = None,
    skip_browsers: bool = True,
    is_browser_fn=None,
) -> bool:
    """Решает, отдавать ли клиенту xrayConfig (JSON-подписку).

    mode:
      • apps       — по галочкам Happ / INCY / v2raytun (подстрока в UA)
      • all_except — всем VPN-клиентам, кроме UA из списка правил
      • only_list  — только если UA совпал с одним из правил
    """
    ua = str(user_agent or '').strip()
    if not ua:
        return False
    if skip_browsers and is_browser_fn and is_browser_fn(ua):
        return False

    mode_key = (mode or 'apps').strip().lower()
    rules = (
        tuple(ua_rules)
        if isinstance(ua_rules, (tuple, list))
        else parse_ua_rules(ua_rules)
    )

    if mode_key == 'all_except':
        return not _ua_matches_any_rule(ua, rules)

    if mode_key == 'only_list':
        return _ua_matches_any_rule(ua, rules)

    return is_xray_json_client(ua, allowed_markers)


async def _fetch_remnawave_hosts(
    base_url: str,
    token: str | None,
    http_client: httpx.AsyncClient | None,
) -> list | None:
    if not base_url:
        return None
    return await fetch_rw_hosts(base_url, token)


def _config_matches_under_host(cfg: dict, needle: str) -> bool:
    """Подстрока в remarks или tag outbound'а хоста Remnawave."""
    if not needle:
        return False
    hay: list[str] = [str(cfg.get('remarks') or '')]
    for ob in cfg.get('outbounds') or []:
        if isinstance(ob, dict):
            hay.append(str(ob.get('tag') or ''))
    blob = ' '.join(hay).lower()
    return needle in blob


def _place_lte_auto_in_auto_only(
    *,
    auto_cfgs: list[dict],
    lte_cfg: dict | None,
    passthrough: list[dict],
    under_host: str,
) -> list[dict]:
    """auto_only: AUTO, хосты Remnawave, LTE AUTO сразу под указанным хостом."""
    if not lte_cfg:
        return auto_cfgs + passthrough
    needle = (under_host or '').strip().lower()
    if not needle:
        return auto_cfgs + [lte_cfg] + passthrough

    placed: list[dict] = list(auto_cfgs)
    inserted = False
    for cfg in passthrough:
        placed.append(cfg)
        if not inserted and _config_matches_under_host(cfg, needle):
            placed.append(lte_cfg)
            inserted = True
    if not inserted:
        logger.info(
            '[balancer] auto_only: хост %r для LTE AUTO не найден — сразу после AUTO',
            under_host,
        )
        return auto_cfgs + [lte_cfg] + passthrough
    logger.info('[balancer] auto_only: LTE AUTO под хостом %r', under_host)
    return placed


def _normalize_config_array(xray_config: Any) -> list[dict] | None:
    if xray_config is None:
        return None
    if isinstance(xray_config, str):
        import json
        try:
            xray_config = json.loads(xray_config)
        except Exception:
            return None
    if isinstance(xray_config, dict):
        return [xray_config]
    if isinstance(xray_config, list):
        return xray_config
    return None


def _build_balanced_configs(
    config_array: list[dict],
    groups: dict[str, list[str]],
    *,
    options: BalancerOptions | None = None,
    stats_cache: NodeStatsCache | None = None,
    hosts: list | None = None,
) -> list[dict]:
    if is_fake_config(config_array):
        logger.info('[balancer] fake/stub config — skip balancing')
        return config_array

    base_config = config_array[0]
    all_outbounds = collect_all_proxy_outbounds(config_array)
    if not all_outbounds:
        return config_array

    opts = options or BalancerOptions()
    bal_cfg = opts.balancer
    lte_auto_name = bal_cfg.lte_auto_group_name
    auto_name = bal_cfg.auto_group_name

    ns_opts = opts.node_stats
    cache = stats_cache or node_stats_cache
    host_node_map: dict[str, str] | None = None
    host_rules_map: dict | None = None
    apply_host_rules = bool(ns_opts and ns_opts.enabled)
    if apply_host_rules:
        host_node_map = build_host_node_map(hosts)
        host_rules_map = build_host_stat_rules_map(hosts)
        if cache.is_ready():
            all_outbounds = cache.filter_and_sort_by_load(
                all_outbounds,
                node_load_threshold=ns_opts.node_load_threshold,
                host_node_map=host_node_map,
            )
            if not all_outbounds:
                logger.warning('[node-stats] все серверы отфильтрованы — используем исходный список')
                all_outbounds = collect_all_proxy_outbounds(config_array)

    grouped = group_outbounds(
        all_outbounds,
        groups,
        lte_auto_group_name=lte_auto_name,
        lte_patterns=bal_cfg.lte_triggers,
    )
    if not grouped:
        has_auto = any(
            not is_auto_excluded_outbound(
                o['tag'], groups,
                lte_patterns=bal_cfg.lte_triggers,
                auto_exclude_patterns=bal_cfg.auto_exclude_patterns,
            )
            for o in all_outbounds
        )
        has_standalone = any(is_no_auto_outbound(o['tag']) for o in all_outbounds)
        if not has_auto and not has_standalone:
            logger.warning('[balancer] no groups matched for %s outbounds', len(all_outbounds))
            return config_array

    auto_only_mode = bal_cfg.mode == BALANCER_MODE_AUTO_ONLY
    base_tpl = prepare_base_template(base_config, bal_cfg)
    logger.info(
        '[balancer] mode=%s dns=%s queryStrategy=%s domainStrategy=%s',
        bal_cfg.mode,
        (base_tpl.get('dns') or {}).get('servers'),
        (base_tpl.get('dns') or {}).get('queryStrategy'),
        bal_cfg.domain_strategy,
    )
    result: list[dict] = []
    auto_cfgs: list[dict] = []
    lte_cfg: dict | None = None

    routing_settings = opts.routing
    lte_routing = (
        opts.routing_lte
        if auto_only_mode and opts.routing_lte is not None
        else routing_settings
    )

    auto_outbounds = []
    for o in all_outbounds:
        rules = (
            lookup_host_stat_rules(host_rules_map, o.get('tag', ''), o)
            if apply_host_rules else None
        )
        if is_no_auto_outbound(o['tag']):
            continue
        excluded = is_auto_excluded_outbound(
            o['tag'], groups,
            lte_patterns=bal_cfg.lte_triggers,
            auto_exclude_patterns=bal_cfg.auto_exclude_patterns,
        )
        if excluded and not (rules and rules.get('auto') is True):
            continue
        auto_outbounds.append(o)
    if apply_host_rules:
        auto_outbounds = filter_auto_pool_by_host_rules(
            auto_outbounds,
            cache=cache,
            host_node_map=host_node_map,
            rules_map=host_rules_map,
        )
    if auto_outbounds:
        auto_cfg = build_group_config(
            base_config,
            auto_name,
            auto_outbounds,
            None,
            base_tpl,
            routing_settings,
            bal_cfg,
        )
        if auto_cfg:
            auto_cfgs.append(auto_cfg)
            result.append(auto_cfg)

    lte_outbounds = grouped.get(lte_auto_name)
    if apply_host_rules and lte_outbounds:
        lte_outbounds = filter_auto_pool_by_host_rules(
            lte_outbounds,
            cache=cache,
            host_node_map=host_node_map,
            rules_map=host_rules_map,
        )
    if lte_outbounds:
        lte_auto_cfg = build_group_config(
            base_config,
            lte_auto_name,
            lte_outbounds,
            None,
            base_tpl,
            lte_routing,
            bal_cfg,
        )
        if lte_auto_cfg:
            lte_cfg = lte_auto_cfg
            result.append(lte_auto_cfg)

    if auto_only_mode:
        passthrough = collect_passthrough_configs(config_array)
        assembled = _place_lte_auto_in_auto_only(
            auto_cfgs=auto_cfgs,
            lte_cfg=lte_cfg,
            passthrough=passthrough,
            under_host=bal_cfg.lte_auto_under_host,
        )
        if not assembled:
            return config_array
        logger.info(
            '[balancer] auto_only: %s auto/lte + %s passthrough → %s configs',
            len(assembled) - len(passthrough), len(passthrough), len(assembled),
        )
        return assembled

    group_order = list(groups.keys())
    for group_name in group_order:
        if group_name == lte_auto_name:
            continue
        obs = grouped.get(group_name)
        if not obs:
            continue
        group_cfg = build_group_config(
            base_config, group_name, obs, None, base_tpl, routing_settings, bal_cfg,
        )
        if group_cfg:
            result.append(group_cfg)

    for ob in all_outbounds:
        if not is_no_auto_outbound(ob['tag']):
            continue
        standalone_cfg = build_standalone_config(
            base_config,
            standalone_display_name(ob['tag']),
            ob,
            base_tpl,
            routing_settings,
            bal_cfg,
        )
        if standalone_cfg:
            result.append(standalone_cfg)

    if not result:
        return config_array
    logger.info(
        '[balancer] full: %s groups / %s servers → %s configs',
        len(grouped), len(all_outbounds), len(result),
    )
    return result


async def apply_xray_balancer(
    xray_config: Any,
    *,
    rw_base_url: str | None,
    rw_token: str | None,
    http_client: httpx.AsyncClient | None = None,
    options: BalancerOptions | None = None,
    stats_cache: NodeStatsCache | None = None,
) -> Any:
    """Transform raw Remnawave Xray JSON into grouped balancer configs."""
    config_array = _normalize_config_array(xray_config)
    if not config_array:
        return xray_config

    cache = stats_cache or node_stats_cache
    ns_opts = options.node_stats if options else None
    if ns_opts and ns_opts.enabled and not cache.is_ready() and rw_base_url and rw_token:
        await cache.refresh(
            rw_base_url=rw_base_url,
            rw_token=rw_token,
            http_client=http_client,
            settings=ns_opts,
        )

    hosts = await _fetch_remnawave_hosts(rw_base_url or '', rw_token, http_client)
    groups = resolve_groups(hosts)
    balanced = _build_balanced_configs(
        config_array,
        groups,
        options=options,
        stats_cache=cache,
        hosts=hosts,
    )
    if balanced is config_array:
        return xray_config
    return balanced
