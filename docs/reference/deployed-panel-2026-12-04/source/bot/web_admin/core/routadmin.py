"""ROUTADMIN: служебный профиль / сквад / клиент Remnawave и ключи с нод."""
from __future__ import annotations

import base64
import copy
import json
from typing import Any, Dict, List, Optional
from urllib.parse import quote, urlencode

from loguru import logger

from app_config import app_conf
from remnawave_manager import remnawave_manager_instance

NAME = 'ROUTADMIN'
VLESS_TAG = 'ROUTADMINVS'
SS_TAG = 'ROUTADMINSS'
SETTING_KEY = 'routadmin_config'
REALITY_DEST = 'www.amd.com:443'
REALITY_SNI = 'www.amd.com'
REALITY_SHORT_ID = '95e6ce94'
SS_METHOD = 'chacha20-ietf-poly1305'
VLESS_PORT = 443
SS_PORT = 1080


def _profile_template(private_key: str) -> dict:
    return {
        'log': {'loglevel': 'warning'},
        'inbounds': [
            {
                'tag': VLESS_TAG,
                'port': VLESS_PORT,
                'listen': '0.0.0.0',
                'protocol': 'vless',
                'settings': {'clients': [], 'decryption': 'none'},
                'sniffing': {
                    'enabled': True,
                    'destOverride': ['http', 'tls', 'quic'],
                },
                'streamSettings': {
                    'network': 'tcp',
                    'security': 'reality',
                    'tcpSettings': {'header': {'type': 'none'}},
                    'realitySettings': {
                        'target': REALITY_DEST,
                        'serverNames': [REALITY_SNI],
                        'shortIds': [REALITY_SHORT_ID],
                        'privateKey': private_key,
                    },
                },
            },
            {
                'tag': SS_TAG,
                'port': SS_PORT,
                'listen': '0.0.0.0',
                'protocol': 'shadowsocks',
                'settings': {
                    'clients': [],
                    'method': SS_METHOD,
                    'network': 'tcp,udp',
                },
                'sniffing': {
                    'enabled': True,
                    'destOverride': ['http', 'tls', 'quic'],
                },
            },
        ],
        'outbounds': [
            {'protocol': 'freedom', 'tag': 'DIRECT'},
            {'protocol': 'blackhole', 'tag': 'BLOCK'},
        ],
        'routing': {
            'domainStrategy': 'IPIfNonMatch',
            'rules': [
                {'ip': ['geoip:private'], 'outboundTag': 'BLOCK'},
                {'domain': ['geosite:private'], 'outboundTag': 'BLOCK'},
                {'protocol': ['bittorrent'], 'outboundTag': 'BLOCK'},
            ],
        },
    }


def _empty_saved() -> Dict[str, Any]:
    return {
        'profile_uuid': '',
        'squad_uuid': '',
        'user_id': None,
        'client_id': None,
        'reality_public_key': '',
        'vless_inbound_uuid': '',
        'ss_inbound_uuid': '',
    }


async def load_saved() -> Dict[str, Any]:
    out = _empty_saved()
    raw = app_conf.get(SETTING_KEY, '')
    if not raw:
        try:
            from web_admin.async_db import async_query_db

            row = await async_query_db(
                'SELECT value FROM settings WHERE key = ?', (SETTING_KEY,), one=True
            )
            raw = (row or {}).get('value') or ''
        except Exception:
            raw = ''
    data = raw
    if isinstance(raw, str) and raw.strip():
        try:
            data = json.loads(raw)
        except Exception:
            data = None
    if isinstance(data, dict):
        out.update({k: data.get(k, out[k]) for k in out})
    plain = str(app_conf.get('routadmin_client_id', '') or '').strip()
    if plain and not out.get('client_id'):
        try:
            out['client_id'] = int(plain)
        except (TypeError, ValueError):
            pass
    if out['client_id'] not in (None, ''):
        try:
            out['client_id'] = int(out['client_id'])
        except (TypeError, ValueError):
            out['client_id'] = None
    if out['user_id'] not in (None, ''):
        try:
            out['user_id'] = int(out['user_id'])
        except (TypeError, ValueError):
            out['user_id'] = None
    return out


async def save_saved(cfg: Dict[str, Any]) -> None:
    from web_admin.async_db import async_execute_db

    merged = _empty_saved()
    merged.update(cfg or {})
    payload = json.dumps(merged, ensure_ascii=False)
    await async_execute_db(
        'INSERT INTO settings (key, value, description) VALUES (?, ?, ?) '
        'ON CONFLICT(key) DO UPDATE SET value = excluded.value, description = excluded.description',
        (SETTING_KEY, payload, 'ROUTADMIN: профиль, сквад, клиент'),
    )
    client_id = merged.get('client_id')
    await async_execute_db(
        'INSERT INTO settings (key, value, description) VALUES (?, ?, ?) '
        'ON CONFLICT(key) DO UPDATE SET value = excluded.value, description = excluded.description',
        ('routadmin_client_id', '' if client_id in (None, '') else str(client_id),
         'ROUTADMIN: numeric ID клиента Remnawave'),
    )
    await app_conf.load_settings()


def _norm_name(value: Any) -> str:
    return str(value or '').strip().upper()


def _profile_inbounds(profile: Optional[dict]) -> List[dict]:
    p = profile or {}
    raw = p.get('inbounds_meta') or p.get('inbounds') or []
    return [ib for ib in raw if isinstance(ib, dict)]


def _is_routadmin_profile(profile: Optional[dict]) -> bool:
    if not profile:
        return False
    if _norm_name(profile.get('name')) == NAME:
        return True
    tags = {str(ib.get('tag') or '') for ib in _profile_inbounds(profile)}
    return VLESS_TAG in tags or SS_TAG in tags


def _inbound_uuid_from_profile(profile: Optional[dict], tag: str) -> str:
    for ib in _profile_inbounds(profile):
        if ib.get('tag') == tag and ib.get('uuid'):
            return str(ib['uuid'])
    return ''


def _inbound_from_config(config: Optional[dict], tag: str) -> Optional[dict]:
    for ib in (config or {}).get('inbounds') or []:
        if isinstance(ib, dict) and ib.get('tag') == tag:
            return ib
    return None


def reality_public_from_private(priv: str) -> Optional[str]:
    raw_key = (priv or '').strip()
    if not raw_key or raw_key == 'YOUR_PRIVATE_KEY':
        return None
    try:
        from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

        pad = '=' * ((4 - len(raw_key) % 4) % 4)
        raw = base64.urlsafe_b64decode(raw_key + pad)
        if len(raw) != 32:
            return None
        pub = X25519PrivateKey.from_private_bytes(raw).public_key().public_bytes_raw()
        return base64.urlsafe_b64encode(pub).decode('ascii').rstrip('=')
    except Exception as e:
        logger.debug(f'[ROUTADMIN] reality pub from priv: {e}')
        return None


def _host_for_uri(addr: str) -> str:
    a = (addr or '').strip()
    if not a:
        return ''
    if ':' in a and not a.startswith('['):
        return f'[{a}]'
    return a


def _ss_uri(method: str, password: str, address: str, port: int, remark: str) -> str:
    userinfo = base64.b64encode(f'{method}:{password}'.encode()).decode('ascii').rstrip('=')
    return f'ss://{userinfo}@{_host_for_uri(address)}:{int(port)}#{quote(remark or "", safe="")}'


def _vless_uri(
    uuid: str,
    address: str,
    port: int,
    public_key: str,
    sni: str,
    short_id: str,
    remark: str,
) -> str:
    params = {
        'type': 'tcp',
        'security': 'reality',
        'encryption': 'none',
        'pbk': public_key,
        'fp': 'firefox',
        'sni': sni or REALITY_SNI,
        'sid': short_id or REALITY_SHORT_ID,
        'spx': '/',
        'headerType': 'none',
    }
    return (
        f'vless://{uuid}@{_host_for_uri(address)}:{int(port)}'
        f'?{urlencode(params)}#{quote(remark or "", safe="")}'
    )


def _node_has_routadmin(node: dict, profile_uuid: str) -> bool:
    if not profile_uuid:
        return False
    if str(node.get('config_profile_uuid') or '') != str(profile_uuid):
        return False
    tags = {str(ib.get('tag') or '') for ib in (node.get('active_inbounds') or [])}
    return VLESS_TAG in tags and SS_TAG in tags


def _build_node_keys(
    node: dict,
    creds: Dict[str, Any],
    profile: dict,
    public_key: str,
) -> Dict[str, Any]:
    name = (node.get('name') or '').strip() or NAME
    address = (node.get('address') or '').strip()
    cfg = profile.get('config') or {}
    vless_ib = _inbound_from_config(cfg, VLESS_TAG) or {}
    ss_ib = _inbound_from_config(cfg, SS_TAG) or {}
    vless_port = int(vless_ib.get('port') or VLESS_PORT)
    ss_port = int(ss_ib.get('port') or SS_PORT)
    rs = ((vless_ib.get('streamSettings') or {}).get('realitySettings')) or {}
    sni = ''
    names = rs.get('serverNames') or []
    if isinstance(names, list) and names:
        sni = str(names[0] or '')
    sni = sni or REALITY_SNI
    sids = rs.get('shortIds') or []
    short_id = str(sids[0] or '') if isinstance(sids, list) and sids else REALITY_SHORT_ID
    pbk = (public_key or '').strip() or reality_public_from_private(str(rs.get('privateKey') or '')) or ''
    method = str((ss_ib.get('settings') or {}).get('method') or SS_METHOD)
    vless_id = creds.get('vless_uuid') or ''
    ss_pass = creds.get('ss_password') or ''

    vless_json = {
        'tag': name,
        'protocol': 'vless',
        'settings': {
            'address': address,
            'port': vless_port,
            'id': vless_id,
            'encryption': 'none',
        },
        'streamSettings': {
            'network': 'tcp',
            'security': 'reality',
            'tcpSettings': {'header': {'type': 'none'}},
            'realitySettings': {
                'serverName': sni,
                'publicKey': pbk,
                'shortId': short_id,
                'fingerprint': 'firefox',
            },
        },
    }
    ss_json = {
        'tag': name,
        'protocol': 'shadowsocks',
        'settings': {
            'address': address,
            'port': ss_port,
            'method': method,
            'password': ss_pass,
        },
    }
    return {
        'uuid': node.get('uuid') or '',
        'name': name,
        'address': address,
        'country_code': node.get('country_code') or '',
        'is_connected': bool(node.get('is_connected')),
        'vless_uri': _vless_uri(vless_id, address, vless_port, pbk, sni, short_id, name) if vless_id and pbk and address else '',
        'ss_uri': _ss_uri(method, ss_pass, address, ss_port, name) if ss_pass and address else '',
        'vless_json': vless_json,
        'ss_json': ss_json,
        'has_vless': bool(vless_id and pbk and address),
        'has_ss': bool(ss_pass and address),
    }


async def _profiles_brief() -> List[dict]:
    mgr = remnawave_manager_instance
    listed = await mgr.get_config_profiles_list()
    if listed:
        return listed
    full = await mgr.get_config_profiles_full()
    if full:
        return full
    try:
        resp = await mgr._sdk.config_profiles.client.get('/config-profiles', params={'size': 500})
        resp.raise_for_status()
        data = resp.json()
        body = data.get('response', data) if isinstance(data, dict) else data
        raw = []
        if isinstance(body, dict):
            raw = body.get('configProfiles') or body.get('config_profiles') or []
        elif isinstance(body, list):
            raw = body
        out = []
        for p in raw:
            if not isinstance(p, dict) or not p.get('uuid'):
                continue
            inbounds = []
            for ib in p.get('inbounds') or []:
                if isinstance(ib, dict):
                    inbounds.append({
                        'uuid': str(ib.get('uuid') or ''),
                        'tag': ib.get('tag') or '',
                        'type': ib.get('type') or '',
                    })
            out.append({
                'uuid': str(p.get('uuid') or ''),
                'name': p.get('name') or '',
                'inbounds': inbounds,
                'inbounds_meta': inbounds,
            })
        return out
    except Exception as e:
        logger.warning(f'[ROUTADMIN] raw config-profiles: {type(e).__name__}: {e}')
        return []


async def _find_profile() -> Optional[dict]:
    saved = await load_saved()
    mgr = remnawave_manager_instance
    try:
        if saved.get('profile_uuid'):
            profile = await mgr.get_config_profile(str(saved['profile_uuid']))
            if profile:
                return profile
        for p in await _profiles_brief():
            if not _is_routadmin_profile(p):
                continue
            uuid = p.get('uuid')
            if uuid:
                full = await mgr.get_config_profile(str(uuid))
                if full:
                    return full
            return p
        resp = await mgr._sdk.config_profiles.client.get('/config-profiles/inbounds')
        resp.raise_for_status()
        data = resp.json()
        body = data.get('response', data) if isinstance(data, dict) else data
        items = body if isinstance(body, list) else (
            (body.get('inbounds') or []) if isinstance(body, dict) else []
        )
        for ib in items:
            if not isinstance(ib, dict):
                continue
            if str(ib.get('tag') or '') not in (VLESS_TAG, SS_TAG):
                continue
            puuid = ib.get('profileUuid') or ib.get('profile_uuid')
            if puuid:
                return await mgr.get_config_profile(str(puuid))
    except Exception as e:
        logger.warning(f'[ROUTADMIN] _find_profile: {type(e).__name__}: {e}')
    return None


async def _find_squad() -> Optional[dict]:
    saved = await load_saved()
    mgr = remnawave_manager_instance
    try:
        if saved.get('squad_uuid'):
            detail = await mgr.get_internal_squad_detail(str(saved['squad_uuid']))
            if detail:
                return detail
        squads = await mgr.get_internal_squads() or []
        for sq in squads:
            if _norm_name(sq.get('name')) != NAME or not sq.get('uuid'):
                continue
            detail = await mgr.get_internal_squad_detail(str(sq['uuid']))
            return detail or sq
    except Exception as e:
        logger.warning(f'[ROUTADMIN] _find_squad: {type(e).__name__}: {e}')
    return None


async def _find_user() -> Optional[dict]:
    saved = await load_saved()
    mgr = remnawave_manager_instance
    try:
        if saved.get('user_id'):
            user = await mgr.get_user_by_remnawave_id(int(saved['user_id']))
            if user:
                return user
    except Exception as e:
        logger.warning(f'[ROUTADMIN] _find_user by id: {e}')
    try:
        return await mgr.get_user_by_username(NAME)
    except Exception as e:
        logger.warning(f'[ROUTADMIN] _find_user by name: {e}')
        return None


def _squad_inbounds_ok(squad: Optional[dict], vless_uuid: str, ss_uuid: str) -> bool:
    have = {str(ib.get('uuid') or '') for ib in (squad or {}).get('inbounds') or []}
    if vless_uuid and ss_uuid:
        return vless_uuid in have and ss_uuid in have
    tags = {str(ib.get('tag') or '') for ib in (squad or {}).get('inbounds') or []}
    return VLESS_TAG in tags and SS_TAG in tags


async def status() -> Dict[str, Any]:
    await remnawave_manager_instance._ensure_initialized()
    saved = await load_saved()
    profile = await _find_profile()
    squad = await _find_squad()
    user = await _find_user()

    vless_ib = _inbound_uuid_from_profile(profile, VLESS_TAG) if profile else ''
    ss_ib = _inbound_uuid_from_profile(profile, SS_TAG) if profile else ''
    squad_ok = bool(squad) and _squad_inbounds_ok(squad, vless_ib, ss_ib)

    client = None
    client_ok = False
    if saved.get('client_id'):
        client = {'id': saved.get('client_id'), 'username': ''}
        try:
            creds = await remnawave_manager_instance.get_user_credentials(int(saved['client_id']))
            if creds:
                client = {'id': creds['id'], 'username': creds['username']}
                client_ok = bool(creds.get('vless_uuid') and creds.get('ss_password'))
        except Exception as e:
            logger.warning(f'[ROUTADMIN] client credentials: {e}')

    missing: List[str] = []
    if not profile:
        missing.append('profile')
    if not squad:
        missing.append('squad')
    elif not squad_ok:
        missing.append('squad_inbounds')
    if not user:
        missing.append('user')
    if not saved.get('client_id') or not client_ok:
        missing.append('client')

    persist = dict(saved)
    changed = False
    if profile and persist.get('profile_uuid') != (profile.get('uuid') or ''):
        persist['profile_uuid'] = profile.get('uuid') or ''
        changed = True
    if squad and persist.get('squad_uuid') != (squad.get('uuid') or ''):
        persist['squad_uuid'] = squad.get('uuid') or ''
        changed = True
    if user and persist.get('user_id') != user.get('remnawave_user_id'):
        persist['user_id'] = user.get('remnawave_user_id')
        changed = True
    if vless_ib and persist.get('vless_inbound_uuid') != vless_ib:
        persist['vless_inbound_uuid'] = vless_ib
        changed = True
    if ss_ib and persist.get('ss_inbound_uuid') != ss_ib:
        persist['ss_inbound_uuid'] = ss_ib
        changed = True
    if changed:
        try:
            await save_saved(persist)
            saved = persist
        except Exception as e:
            logger.warning(f'[ROUTADMIN] persist ids: {e}')

    nodes: List[dict] = []
    if profile and client_ok and saved.get('client_id'):
        creds = await remnawave_manager_instance.get_user_credentials(int(saved['client_id']))
        all_nodes = await remnawave_manager_instance.get_all_nodes() or []
        public_key = (saved.get('reality_public_key') or '').strip()
        if not public_key and profile:
            rs = ((_inbound_from_config(profile.get('config') or {}, VLESS_TAG) or {})
                  .get('streamSettings') or {}).get('realitySettings') or {}
            public_key = reality_public_from_private(str(rs.get('privateKey') or '')) or ''
        for node in all_nodes:
            if _node_has_routadmin(node, profile.get('uuid') or ''):
                nodes.append(_build_node_keys(node, creds or {}, profile, public_key))

    return {
        'ok': True,
        'ready': not missing,
        'name': NAME,
        'profile': {
            'exists': bool(profile),
            'uuid': (profile or {}).get('uuid') or '',
            'name': (profile or {}).get('name') or NAME,
            'vless_inbound_uuid': vless_ib,
            'ss_inbound_uuid': ss_ib,
        },
        'squad': {
            'exists': bool(squad),
            'uuid': (squad or {}).get('uuid') or '',
            'name': (squad or {}).get('name') or NAME,
            'inbounds_ok': squad_ok,
        },
        'user': {
            'exists': bool(user),
            'id': (user or {}).get('remnawave_user_id'),
            'username': (user or {}).get('username') or NAME,
        },
        'client': {
            'id': saved.get('client_id'),
            'username': (client or {}).get('username') or '',
            'ok': client_ok,
        },
        'nodes': nodes,
        'missing': missing,
    }


async def bootstrap() -> Dict[str, Any]:
    """Создаёт недостающие профиль / сквад / пользователя ROUTADMIN."""
    await remnawave_manager_instance._ensure_initialized()
    mgr = remnawave_manager_instance
    saved = await load_saved()
    created: List[str] = []

    profile = await _find_profile()
    public_key = (saved.get('reality_public_key') or '').strip()

    if not profile:
        priv, pub, err = await mgr.generate_x25519_keypair()
        if not priv:
            return {'ok': False, 'error': err or 'Не удалось сгенерировать ключи Reality'}
        public_key = pub or ''
        profile, err = await mgr.create_config_profile(NAME, _profile_template(priv))
        if not profile:
            return {'ok': False, 'error': err or 'Не удалось создать профиль ROUTADMIN'}
        created.append('profile')
    else:
        ib = _inbound_from_config(profile.get('config') or {}, VLESS_TAG) or {}
        rs = (ib.get('streamSettings') or {}).get('realitySettings') or {}
        priv = str(rs.get('privateKey') or '')
        if not priv or priv == 'YOUR_PRIVATE_KEY':
            priv, pub, err = await mgr.generate_x25519_keypair()
            if not priv:
                return {'ok': False, 'error': err or 'Не удалось сгенерировать ключи Reality'}
            public_key = pub or public_key
            cfg = copy.deepcopy(profile.get('config') or _profile_template(priv))
            target = _inbound_from_config(cfg, VLESS_TAG)
            if target:
                ss = target.setdefault('streamSettings', {})
                r = ss.setdefault('realitySettings', {})
                r['privateKey'] = priv
            updated, err = await mgr.update_config_profile(profile['uuid'], config=cfg)
            if updated:
                profile = updated
        if not public_key:
            public_key = reality_public_from_private(priv) or ''

    vless_ib = _inbound_uuid_from_profile(profile, VLESS_TAG)
    ss_ib = _inbound_uuid_from_profile(profile, SS_TAG)
    if not vless_ib or not ss_ib:
        return {'ok': False, 'error': 'В профиле ROUTADMIN нет инбаундов ROUTADMINVS / ROUTADMINSS'}

    squad = await _find_squad()
    if not squad:
        squad, err = await mgr.create_internal_squad(NAME, [vless_ib, ss_ib])
        if not squad:
            return {'ok': False, 'error': err or 'Не удалось создать сквад ROUTADMIN'}
        created.append('squad')
        squad = await mgr.get_internal_squad_detail(squad['uuid']) or squad
    elif not _squad_inbounds_ok(squad, vless_ib, ss_ib):
        ok, err = await mgr.add_inbounds_to_internal_squad(squad['uuid'], [vless_ib, ss_ib])
        if not ok:
            return {'ok': False, 'error': err or 'Не удалось привязать инбаунды к скваду'}
        created.append('squad_inbounds')
        squad = await mgr.get_internal_squad_detail(squad['uuid']) or squad

    user = await _find_user()
    if not user:
        user, err = await mgr.create_service_user(
            NAME,
            squad_uuid=squad.get('uuid'),
            description='ROUTADMIN service user',
        )
        if not user:
            return {'ok': False, 'error': err or 'Не удалось создать пользователя ROUTADMIN'}
        created.append('user')
    else:
        ok, err = await mgr.add_internal_squad_to_user(int(user['remnawave_user_id']), squad['uuid'])
        if not ok:
            logger.warning(f'[ROUTADMIN] add squad to existing user: {err}')

    user_id = user.get('remnawave_user_id')
    saved.update({
        'profile_uuid': profile.get('uuid') or '',
        'squad_uuid': squad.get('uuid') or '',
        'user_id': user_id,
        'reality_public_key': public_key,
        'vless_inbound_uuid': vless_ib,
        'ss_inbound_uuid': ss_ib,
    })
    if not saved.get('client_id') and user_id:
        saved['client_id'] = user_id
    await save_saved(saved)
    out = await status()
    out['created'] = created
    return out


async def save_client_id(raw_id: Any) -> Dict[str, Any]:
    try:
        client_id = int(str(raw_id).strip())
    except (TypeError, ValueError):
        return {'ok': False, 'error': 'Укажите числовой ID клиента Remnawave'}
    if client_id <= 0:
        return {'ok': False, 'error': 'Укажите числовой ID клиента Remnawave'}

    saved = await load_saved()
    saved['client_id'] = client_id
    await save_saved(saved)

    try:
        await remnawave_manager_instance._ensure_initialized()
        creds = await remnawave_manager_instance.get_user_credentials(client_id)
        if not creds:
            out = await status()
            out['ok'] = True
            out['warning'] = f'ID {client_id} сохранён, но клиент не найден в Remnawave'
            return out
        squad_uuid = saved.get('squad_uuid') or ''
        if not squad_uuid:
            squad = await _find_squad()
            squad_uuid = (squad or {}).get('uuid') or ''
        if squad_uuid:
            ok, err = await remnawave_manager_instance.add_internal_squad_to_user(client_id, squad_uuid)
            if not ok:
                logger.warning(f'[ROUTADMIN] attach squad to client {client_id}: {err}')
    except Exception as e:
        logger.warning(f'[ROUTADMIN] save_client_id follow-up: {e}')
    return await status()
