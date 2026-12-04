"""
Установка Remnawave Node на VPS через SSH (docker compose).
"""

import asyncio
import base64
import re
import shlex
import time
from datetime import datetime
from typing import Dict, List, Optional

import asyncssh
import httpx
from loguru import logger

from app_config import app_conf
from web_admin.core.rw_node_ssh_templates import (
    AVAILABLE_TEMPLATES,
    INBOUND_PORT,
    TEMPLATES_NEED_REALITY,
    TEMPLATES_NEED_TLS,
    VLESS_REALITY_FINGERPRINT,
    VLESS_REALITY_HOST,
    build_template_config,
    letsencrypt_cert_paths,
    random_profile_name,
)
from web_admin.core.ssh_utils import check_os, tcp_probe

INSTALL_DIR = '/opt/remnanode'
COMPOSE_FILENAME = 'docker-compose.yml'
NODE_IMAGE_REPO = 'remnawave/node'
DEFAULT_NODE_IMAGE_TAG = 'latest'
NODE_IMAGE_TAGS_LIMIT = 5
_NODE_TAG_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$')
_NODE_TAGS_TTL_SEC = 600
_node_tags_cache: Dict[str, object] = {'at': 0.0, 'tags': [DEFAULT_NODE_IMAGE_TAG]}


def normalize_node_image_tag(raw: Optional[str]) -> str:
    tag = (raw or DEFAULT_NODE_IMAGE_TAG).strip()
    if not tag or tag.lower() == DEFAULT_NODE_IMAGE_TAG:
        return DEFAULT_NODE_IMAGE_TAG
    if tag.startswith('v') and len(tag) > 1 and tag[1].isdigit():
        tag = tag[1:]
    if not _NODE_TAG_RE.fullmatch(tag):
        return DEFAULT_NODE_IMAGE_TAG
    return tag


def node_image_ref(tag: Optional[str] = None) -> str:
    return f'{NODE_IMAGE_REPO}:{normalize_node_image_tag(tag)}'


async def fetch_node_image_tags() -> List[str]:
    """Теги образа remnawave/node: latest + 5 последних релизов."""
    now = time.monotonic()
    cached = _node_tags_cache.get('tags') or [DEFAULT_NODE_IMAGE_TAG]
    cached_at = float(_node_tags_cache.get('at') or 0)
    if cached_at and (now - cached_at) < _NODE_TAGS_TTL_SEC:
        return list(cached)

    tags = [DEFAULT_NODE_IMAGE_TAG]
    try:
        async with httpx.AsyncClient(timeout=12.0) as client:
            resp = await client.get(
                'https://api.github.com/repos/remnawave/node/releases',
                params={'per_page': 10},
                headers={
                    'Accept': 'application/vnd.github+json',
                    'User-Agent': 'remnamodese',
                },
            )
            resp.raise_for_status()
            payload = resp.json()
        if isinstance(payload, list):
            for item in payload:
                if len(tags) >= 1 + NODE_IMAGE_TAGS_LIMIT:
                    break
                if not isinstance(item, dict) or item.get('draft') or item.get('prerelease'):
                    continue
                name = normalize_node_image_tag(str(item.get('tag_name') or ''))
                if name != DEFAULT_NODE_IMAGE_TAG and name not in tags:
                    tags.append(name)
    except Exception as e:
        logger.warning(f'fetch_node_image_tags: {type(e).__name__}: {e}')
        if len(cached) > 1:
            return list(cached)

    _node_tags_cache['at'] = now
    _node_tags_cache['tags'] = tags
    return tags


def build_remnanode_compose(node_port: int, secret_key: str, image_tag: Optional[str] = None) -> str:
    """Генерирует docker-compose.yml для Remnawave Node."""
    key = secret_key.replace('\\', '\\\\').replace('"', '\\"')
    image = node_image_ref(image_tag)
    return f"""services:
  remnanode:
    container_name: remnanode
    hostname: remnanode
    image: {image}
    network_mode: host
    privileged: true
    restart: always
    cap_add:
      - NET_ADMIN
    ulimits:
      nofile:
        soft: 1048576
        hard: 1048576
    volumes:
      - /etc/letsencrypt:/etc/letsencrypt:ro
      - /var/log/remnanode:/var/log/remnanode
    environment:
      - NODE_PORT={int(node_port)}
      - SECRET_KEY="{key}"
"""


class SSHRemnawaveNodeInstaller:
    """Установка Remnawave Node через SSH."""

    def __init__(self):
        self.install_tasks: Dict[str, Dict] = {}

    def _default_internal_squad_uuid(self) -> Optional[str]:
        raw = (app_conf.get('remnawave_default_internal_squad_uuid') or '').strip()
        if not raw:
            return None
        return raw.split(',')[0].strip() or None

    @staticmethod
    def _inbound_uuid_from_profile(profile: Dict, inbound_tag: str) -> Optional[str]:
        for ib in profile.get('inbounds_meta') or []:
            if ib.get('tag') == inbound_tag and ib.get('uuid'):
                return str(ib['uuid'])
        meta = profile.get('inbounds_meta') or []
        if meta and meta[0].get('uuid'):
            return str(meta[0]['uuid'])
        return None

    async def _remote_port_busy(self, conn: asyncssh.SSHClientConnection, port: int) -> bool:
        cmd = (
            f'(ss -tlnH "sport = :{int(port)}" 2>/dev/null || '
            f'netstat -tln 2>/dev/null | grep ":{int(port)} ") | grep -q . && echo busy || echo free'
        )
        res = await self._run_remote(conn, cmd, timeout=30)
        return (res.stdout or '').strip().lower() == 'busy'

    async def _provision_tls_certificates(
        self,
        conn: asyncssh.SSHClientConnection,
        domain: str,
        update_status,
        fail_status,
    ) -> tuple[bool, Optional[str]]:
        domain = (domain or '').strip().lower()
        if not domain:
            fail_status('Домен не указан')
            return False, 'empty domain'

        update_status(48, 'Проверка портов 80 и 443 (должны быть свободны)…')
        for port in (443, 80):
            if await self._remote_port_busy(conn, port):
                fail_status(
                    f'Порт {port} занят на сервере.\n'
                    'Остановите nginx, remnanode или другие сервисы — '
                    'certbot использует :80, inbound после установки займёт :443.'
                )
                return False, f'port {port} busy'

        update_status(50, 'Подготовка certbot…')
        await self._run_remote(
            conn,
            'systemctl stop nginx 2>/dev/null || service nginx stop 2>/dev/null || true; '
            'docker stop remnanode 2>/dev/null || true',
            timeout=60,
        )

        certbot_check = await self._run_remote(
            conn, 'command -v certbot >/dev/null 2>&1 && echo ok || echo missing',
        )
        if (certbot_check.stdout or '').strip() != 'ok':
            update_status(52, 'Установка certbot…')
            install = await self._run_remote(
                conn,
                'export DEBIAN_FRONTEND=noninteractive; '
                'if command -v apt-get >/dev/null 2>&1; then '
                'apt-get update -qq && apt-get install -y certbot; '
                'elif command -v dnf >/dev/null 2>&1; then dnf install -y certbot; '
                'elif command -v yum >/dev/null 2>&1; then yum install -y certbot; '
                'else echo missing_pkg_manager; fi',
                timeout=900,
            )
            if install.exit_status != 0 or 'missing_pkg_manager' in (install.stdout or ''):
                fail_status('Не удалось установить certbot (нужен apt/dnf/yum)')
                return False, 'certbot install failed'

        for port in (443, 80):
            if await self._remote_port_busy(conn, port):
                fail_status(f'Порт {port} всё ещё занят после остановки сервисов')
                return False, f'port {port} still busy'

        update_status(
            56,
            f'Получение SSL для {domain}…',
            'certbot certonly --standalone (порт 80). A-запись домена → IP сервера.',
        )
        certbot_cmd = (
            f'certbot certonly --standalone -d {shlex.quote(domain)} '
            f'--non-interactive --agree-tos --register-unsafely-without-email '
            f'--preferred-challenges http'
        )
        cert_res = await self._run_remote(conn, certbot_cmd, timeout=900)
        cert_out = ((cert_res.stdout or '') + (cert_res.stderr or '')).strip()
        if cert_res.exit_status != 0:
            fail_status(
                f'certbot не получил сертификат для {domain}.\n'
                f'Проверьте, что A-запись домена указывает на IP этого сервера.\n{cert_out[:1200]}'
            )
            return False, cert_out[:500]

        le_cert, le_key = letsencrypt_cert_paths(domain)
        verify_certs = (
            f'test -s {shlex.quote(le_cert)} && test -s {shlex.quote(le_key)} && echo ok'
        )
        verify_res = await self._run_remote(conn, verify_certs, timeout=30)
        if verify_res.exit_status != 0 or (verify_res.stdout or '').strip() != 'ok':
            fail_status(
                f'Сертификат получен, но файлы не найдены:\n{le_cert}\n{le_key}'
            )
            return False, 'letsencrypt files missing'

        if await self._remote_port_busy(conn, 443):
            fail_status(
                'Порт 443 занят после certbot. Inbound использует :443 — освободите порт перед запуском remnanode.'
            )
            return False, 'port 443 busy after certbot'

        update_status(64, 'SSL-сертификат готов', f'{le_cert}')
        return True, None

    async def _provision_full_stack(
        self,
        *,
        template_key: str,
        tls_domain: Optional[str],
        update_status,
        fail_status,
    ) -> tuple[Optional[Dict], Optional[str]]:
        """Профиль + inbound в default internal squad. Возвращает ctx или None."""
        from remnawave_manager import remnawave_manager_instance

        if template_key not in AVAILABLE_TEMPLATES:
            fail_status(f'Шаблон «{template_key}» не поддерживается')
            return None, f'unsupported template: {template_key}'

        await app_conf.load_settings()
        squad_uuid = self._default_internal_squad_uuid()
        if not squad_uuid:
            fail_status('Не задан remnawave_default_internal_squad_uuid в настройках Remnawave')
            return None, 'default internal squad not configured'

        domain = (tls_domain or '').strip().lower() or None
        if template_key in TEMPLATES_NEED_TLS and not domain:
            fail_status('Укажите домен — A-запись должна указывать на IP сервера')
            return None, 'domain required'

        private_key = None
        if template_key in TEMPLATES_NEED_REALITY:
            update_status(10, 'Генерация Reality-ключей (x25519)…')
            private_key, _pub, key_err = await remnawave_manager_instance.generate_x25519_keypair()
            if not private_key:
                fail_status(key_err or 'Не удалось сгенерировать x25519')
                return None, key_err

        profile_name = random_profile_name()
        config, inbound_tag = build_template_config(
            template_key, private_key, domain=domain,
        )
        update_status(14, f'Создание config profile «{profile_name}»…', f'Inbound tag: {inbound_tag}')

        profile, prof_err = await remnawave_manager_instance.create_config_profile(profile_name, config)
        if not profile:
            fail_status(prof_err or 'POST config-profiles не удался')
            return None, prof_err

        profile_uuid = profile.get('uuid')
        inbound_uuid = self._inbound_uuid_from_profile(profile, inbound_tag)
        if not profile_uuid or not inbound_uuid:
            fail_status('Профиль создан, но inbound UUID не найден в ответе API')
            return None, 'inbound uuid missing'

        update_status(
            18,
            'Профиль создан',
            f'Profile: {profile_uuid}\nInbound: {inbound_uuid}\nTag: {inbound_tag}',
        )

        update_status(20, 'Привязка inbound к internal squad…')
        ok, squad_err = await remnawave_manager_instance.add_inbounds_to_internal_squad(
            squad_uuid, [inbound_uuid],
        )
        if not ok:
            fail_status(squad_err or 'Не удалось обновить internal squad')
            return None, squad_err
        update_status(24, 'Inbound добавлен в default internal squad', f'Squad: {squad_uuid}')

        host_path = None
        host_header = None
        host_alpn = None
        host_fp = VLESS_REALITY_FINGERPRINT if template_key in TEMPLATES_NEED_REALITY else None
        if template_key == 'vless_ws_tls_cf':
            stream = ((config.get('inbounds') or [{}])[0].get('streamSettings') or {})
            host_path = (stream.get('wsSettings') or {}).get('path')
            host_header = domain
            host_alpn = 'http/1.1'
            host_fp = 'firefox'

        return {
            'config_profile_uuid': str(profile_uuid),
            'inbound_uuids': [str(inbound_uuid)],
            'profile_name': profile_name,
            'inbound_tag': inbound_tag,
            'template_key': template_key,
            'host_port': INBOUND_PORT,
            'host_sni': domain or VLESS_REALITY_HOST,
            'host_address': domain,
            'host_fingerprint': host_fp,
            'host_path': host_path,
            'host_header': host_header,
            'host_alpn': host_alpn,
            'needs_ssl_provision': template_key in TEMPLATES_NEED_TLS,
            'tls_domain': domain,
        }, None

    async def _create_host_after_install(
        self,
        *,
        stack_ctx: Dict,
        node_uuid: str,
        node_address: str,
        host_remark: str,
        host_enabled: bool,
        update_status,
        fail_status,
    ) -> tuple[Optional[str], Optional[str]]:
        from remnawave_manager import remnawave_manager_instance

        update_status(92, f'Создание Host «{host_remark}»…')
        host, host_err = await remnawave_manager_instance.create_host_simple(
            config_profile_uuid=stack_ctx['config_profile_uuid'],
            inbound_uuid=stack_ctx['inbound_uuids'][0],
            remark=host_remark,
            address=(stack_ctx.get('host_address') or node_address).strip(),
            port=int(stack_ctx.get('host_port') or INBOUND_PORT),
            node_uuid=node_uuid,
            sni=stack_ctx.get('host_sni') or VLESS_REALITY_HOST,
            fingerprint=stack_ctx.get('host_fingerprint'),
            path=stack_ctx.get('host_path'),
            host=stack_ctx.get('host_header'),
            alpn=stack_ctx.get('host_alpn'),
            is_disabled=not host_enabled,
        )
        if not host:
            fail_status(host_err or 'POST /hosts не удался')
            return None, host_err
        host_uuid = str(host.get('uuid') or '')
        state = 'включён' if host_enabled else 'выключен'
        update_status(96, f'Host создан ({state})', f'UUID: {host_uuid}\nRemark: {host_remark}')
        return host_uuid, None

    async def _create_ssh_connection(
        self,
        host: str,
        port: int,
        username: str,
        password: Optional[str] = None,
        private_key: Optional[str] = None,
        timeout: int = 30,
    ) -> asyncssh.SSHClientConnection:
        connect_kwargs = dict(
            host=host,
            port=port,
            username=username,
            known_hosts=None,
            keepalive_interval=60,
            keepalive_count_max=10,
        )
        if private_key and private_key.strip():
            key = asyncssh.import_private_key(private_key.strip())
            connect_kwargs['client_keys'] = [key]
            connect_kwargs['preferred_auth'] = 'publickey,password,keyboard-interactive'
            if password:
                connect_kwargs['password'] = password
        else:
            connect_kwargs['password'] = password or ''
            connect_kwargs['client_keys'] = ()
            connect_kwargs['preferred_auth'] = 'password,keyboard-interactive'

        return await asyncio.wait_for(asyncssh.connect(**connect_kwargs), timeout=timeout)

    @staticmethod
    def _wrap_sudo(conn: asyncssh.SSHClientConnection):
        """Каждый conn.run идёт через sudo -n (как sudo su: сессия не root)."""

        class _SudoConn:
            def __init__(self, inner):
                self._inner = inner

            async def run(self, cmd, check=False, timeout=600, **kwargs):
                wrapped = f'sudo -n -- bash -lc {shlex.quote(cmd)}'
                return await self._inner.run(wrapped, check=check, timeout=timeout, **kwargs)

        return _SudoConn(conn)

    async def _run_remote(self, conn, cmd: str, timeout: int = 600):
        return await conn.run(cmd, check=False, timeout=timeout)

    async def _apply_firewall_rules(
        self,
        conn: asyncssh.SSHClientConnection,
        rules_text: str,
        ssh_port: int,
        node_port: int,
        update_status,
    ) -> tuple[bool, Optional[str]]:
        from web_admin.core.rw_node_firewall import (
            build_firewall_script,
            parse_firewall_rules,
            with_safety_rules,
        )

        rules = parse_firewall_rules(rules_text)
        if not rules:
            return True, None
        prepared, notes = with_safety_rules(rules, ssh_port, node_port)
        for note in notes:
            update_status(89, note)
        preview = '\n'.join(
            f"{'+'.join(proto.upper() for proto in rule.protocols)} "
            f"{'all' if rule.anywhere else ', '.join(rule.sources)} {rule.port}"
            for rule in prepared
        )
        update_status(89, 'Правила файрвола…', preview)
        script = build_firewall_script(prepared)
        payload = base64.b64encode(script.encode('utf-8')).decode('ascii')
        result = await self._run_remote(
            conn,
            f'echo {shlex.quote(payload)} | base64 -d | bash',
            timeout=900,
        )
        output = ((result.stdout or '') + '\n' + (result.stderr or '')).strip()
        if result.exit_status != 0:
            return False, (output or f'exit {result.exit_status}')[:1500]
        update_status(89, 'Файрвол применён', output[-1500:] if output else 'ok')
        return True, None

    async def _disable_ipv6(self, conn, update_status) -> tuple[bool, Optional[str]]:
        """Пишет /etc/sysctl.d/99-disable-ipv6.conf и применяет без перезагрузки."""
        update_status(42, 'Отключение IPv6…', '/etc/sysctl.d/99-disable-ipv6.conf')
        script = """set -e
if [ ! -d /proc/sys/net/ipv6 ]; then
  echo "IPv6 в ядре уже выключен"
  exit 0
fi
cat > /etc/sysctl.d/99-disable-ipv6.conf << 'EOF'
net.ipv6.conf.all.disable_ipv6 = 1
net.ipv6.conf.default.disable_ipv6 = 1
net.ipv6.conf.lo.disable_ipv6 = 1
EOF
sysctl -p /etc/sysctl.d/99-disable-ipv6.conf
val=$(sysctl -n net.ipv6.conf.all.disable_ipv6)
echo "disable_ipv6=$val"
[ "$val" = "1" ]
if command -v systemctl >/dev/null 2>&1 && systemctl is-active --quiet docker; then
  systemctl restart docker
  echo "docker перезапущен, чтобы сбросить IPv6-сети"
fi
"""
        payload = base64.b64encode(script.encode('utf-8')).decode('ascii')
        result = await self._run_remote(
            conn,
            f'echo {shlex.quote(payload)} | base64 -d | bash',
            timeout=180,
        )
        output = ((result.stdout or '') + '\n' + (result.stderr or '')).strip()
        if result.exit_status != 0:
            return False, (output or f'exit {result.exit_status}')[:1500]
        update_status(43, 'IPv6 отключён', output[-1500:] if output else 'ok')
        return True, None

    async def install_remnanode(
        self,
        task_id: str,
        *,
        host: str,
        ssh_port: int,
        ssh_username: str,
        ssh_password: Optional[str],
        ssh_private_key: Optional[str],
        node_name: str,
        node_address: str,
        node_port: int,
        country_code: str,
        config_profile_uuid: str,
        inbound_uuids: list,
        install_mode: str = 'node_only',
        template_key: Optional[str] = None,
        host_remark: Optional[str] = None,
        host_enabled: bool = True,
        tls_domain: Optional[str] = None,
        node_image_tag: Optional[str] = None,
        ssh_use_sudo: bool = False,
        provider_uuid: Optional[str] = None,
        node_tags: Optional[list] = None,
        firewall_rules: Optional[str] = None,
        disable_ipv6: bool = False,
    ) -> Dict:
        from remnawave_manager import remnawave_manager_instance

        self.install_tasks[task_id] = {
            'status': 'running',
            'progress': 0,
            'message': 'Начало установки…',
            'logs': [],
            'error': None,
            'result': None,
        }

        def update_status(progress: int, message: str, log: str = None):
            self.install_tasks[task_id]['progress'] = progress
            self.install_tasks[task_id]['message'] = message
            self.install_tasks[task_id]['logs'].append({
                'time': datetime.now().isoformat(),
                'message': log if log else message,
            })

        def fail_status(error_msg: str):
            self.install_tasks[task_id]['status'] = 'error'
            self.install_tasks[task_id]['error'] = error_msg
            self.install_tasks[task_id]['logs'].append({
                'time': datetime.now().isoformat(),
                'message': f'❌ Ошибка: {error_msg}',
            })

        node_uuid: Optional[str] = None
        profile_uuid: Optional[str] = None
        host_uuid: Optional[str] = None
        stack_ctx: Optional[Dict] = None
        full_stack = install_mode == 'full_stack'

        try:
            update_status(5, f'Проверка доступности {host}:{ssh_port}…')
            tcp_ok, tcp_msg = await tcp_probe(host, ssh_port, timeout=5.0)
            if not tcp_ok:
                fail_status(f'TCP-проба не прошла:\n{tcp_msg}')
                return {'success': False, 'error': tcp_msg}
            update_status(8, 'TCP-проба пройдена', tcp_msg)

            if full_stack:
                stack_ctx, stack_err = await self._provision_full_stack(
                    template_key=template_key or 'vless_tcp_reality',
                    tls_domain=tls_domain,
                    update_status=update_status,
                    fail_status=fail_status,
                )
                if not stack_ctx:
                    return {'success': False, 'error': stack_err, 'profile_uuid': profile_uuid}
                config_profile_uuid = stack_ctx['config_profile_uuid']
                inbound_uuids = stack_ctx['inbound_uuids']
                profile_uuid = config_profile_uuid

            update_status(28 if full_stack else 12, 'Генерация SECRET_KEY на панели…')
            secret_key, key_err = await remnawave_manager_instance.generate_node_secret_key()
            if not secret_key:
                fail_status(key_err or 'Не удалось получить SECRET_KEY (/keygen)')
                return {'success': False, 'error': key_err}

            update_status(32 if full_stack else 18, 'SECRET_KEY получен', f'Длина ключа: {len(secret_key)} символов')

            update_status(36 if full_stack else 22, 'Создание ноды на панели Remnawave…')
            node_data, create_err = await remnawave_manager_instance.create_node(
                name=node_name,
                address=node_address,
                port=node_port,
                country_code=country_code,
                config_profile_uuid=config_profile_uuid,
                inbound_uuids=inbound_uuids,
            )
            if not node_data:
                fail_status(create_err or 'POST /nodes не удался')
                return {'success': False, 'error': create_err}
            node_uuid = node_data.get('uuid')
            update_status(
                42 if full_stack else 28,
                'Нода создана на панели',
                f'UUID: {node_uuid}\nИмя: {node_name}\nАдрес: {node_address}:{node_port}',
            )
            meta_progress = 43 if full_stack else 29
            if provider_uuid and node_uuid:
                ok, err, _mapped = await remnawave_manager_instance.update_node_provider(
                    node_uuid, provider_uuid,
                )
                update_status(
                    meta_progress,
                    'Провайдер назначен' if ok else f'Провайдер не назначен: {err}',
                )
            if node_tags and node_uuid:
                ok, err, _mapped = await remnawave_manager_instance.update_node_tags(
                    node_uuid, list(node_tags),
                )
                shown = ', '.join(node_tags)
                update_status(
                    meta_progress,
                    f'Теги: {shown}' if ok else f'Теги не назначены: {err}',
                )

            update_status(46 if full_stack else 32, 'SSH подключение…')
            try:
                conn = await self._create_ssh_connection(
                    host, ssh_port, ssh_username,
                    password=ssh_password,
                    private_key=ssh_private_key,
                    timeout=30,
                )
            except asyncssh.PermissionDenied:
                fail_status('Неверные SSH учётные данные')
                return {'success': False, 'error': 'SSH auth failed', 'node_uuid': node_uuid}
            except Exception as e:
                fail_status(f'SSH: {type(e).__name__}: {e}')
                return {'success': False, 'error': str(e), 'node_uuid': node_uuid}

            try:
                if ssh_use_sudo:
                    update_status(34, 'sudo su: проверка sudo без пароля…')
                    sudo_ok = await conn.run('sudo -n -- true', check=False, timeout=30)
                    if (sudo_ok.exit_status or 0) != 0:
                        err = ((sudo_ok.stderr or '') + (sudo_ok.stdout or '')).strip()[:500]
                        fail_status(
                            'Не удалось выполнить sudo без пароля (нужен NOPASSWD в sudoers).\n'
                            + (err or 'sudo -n true вернул ошибку')
                        )
                        return {'success': False, 'error': 'sudo failed', 'node_uuid': node_uuid}
                    conn = self._wrap_sudo(conn)
                    update_status(35, 'Дальше команды идут от root (sudo su)')

                update_status(36, 'Проверка ОС…')
                os_ok, os_msg = await check_os(conn)
                if not os_ok:
                    fail_status(os_msg)
                    return {'success': False, 'error': os_msg, 'node_uuid': node_uuid}
                update_status(40, f'ОС: {os_msg}', os_msg)

                if disable_ipv6:
                    v6_ok, v6_err = await self._disable_ipv6(conn, update_status)
                    if not v6_ok:
                        fail_status('Не удалось отключить IPv6.\n' + (v6_err or ''))
                        return {'success': False, 'error': v6_err or 'ipv6 disable failed', 'node_uuid': node_uuid}

                update_status(44, 'Проверка существующей установки remnanode…')
                existing = await self._run_remote(
                    conn,
                    'docker ps -a --format "{{.Names}}" 2>/dev/null | grep -qx remnanode && echo yes || echo no',
                )
                if (existing.stdout or '').strip().lower() == 'yes':
                    fail_status(
                        'Контейнер remnanode уже есть на сервере. '
                        'Остановите/удалите его или переустановите ОС.'
                    )
                    return {'success': False, 'error': 'remnanode already exists', 'node_uuid': node_uuid}
                update_status(46, 'Сервер чистый — remnanode не найден')

                update_status(50, 'Проверка Docker…')
                docker_check = await self._run_remote(
                    conn,
                    'command -v docker >/dev/null 2>&1 && (docker compose version >/dev/null 2>&1 || docker-compose version >/dev/null 2>&1) && echo ok || echo missing',
                )
                if (docker_check.stdout or '').strip() != 'ok':
                    update_status(55, 'Установка Docker…', 'curl -fsSL https://get.docker.com | sh')
                    install_docker = await self._run_remote(
                        conn,
                        'curl -fsSL https://get.docker.com | sh',
                        timeout=900,
                    )
                    if install_docker.exit_status != 0:
                        err = (install_docker.stderr or install_docker.stdout or 'unknown')[:800]
                        fail_status(f'Не удалось установить Docker:\n{err}')
                        return {'success': False, 'error': err, 'node_uuid': node_uuid}
                    update_status(62, 'Docker установлен', 'Docker Engine готов')
                else:
                    update_status(58, 'Docker уже установлен')

                if stack_ctx and stack_ctx.get('needs_ssl_provision'):
                    ssl_domain = (stack_ctx.get('tls_domain') or tls_domain or '').strip() or None
                elif not full_stack and (tls_domain or '').strip():
                    ssl_domain = tls_domain.strip().lower()
                else:
                    ssl_domain = None

                if ssl_domain:
                    ssl_ok, ssl_err = await self._provision_tls_certificates(
                        conn,
                        ssl_domain,
                        update_status,
                        fail_status,
                    )
                    if not ssl_ok:
                        return {
                            'success': False,
                            'error': ssl_err,
                            'node_uuid': node_uuid,
                            'profile_uuid': profile_uuid,
                        }

                compose_text = build_remnanode_compose(node_port, secret_key, node_image_tag)
                compose_b64 = base64.b64encode(compose_text.encode('utf-8')).decode('ascii')
                image_ref = node_image_ref(node_image_tag)

                update_status(68, f'Запись {COMPOSE_FILENAME}…', f'Каталог: {INSTALL_DIR}\nОбраз: {image_ref}')
                write_cmd = (
                    f'mkdir -p {shlex.quote(INSTALL_DIR)} /var/log/remnanode && '
                    f'echo {shlex.quote(compose_b64)} | base64 -d > {shlex.quote(INSTALL_DIR + "/" + COMPOSE_FILENAME)}'
                )
                write_res = await self._run_remote(conn, write_cmd)
                if write_res.exit_status != 0:
                    err = (write_res.stderr or write_res.stdout or '')[:500]
                    fail_status(f'Не удалось записать compose:\n{err}')
                    return {'success': False, 'error': err, 'node_uuid': node_uuid}
                update_status(72, 'docker-compose.yml создан')

                update_status(78, 'Запуск контейнера (pull + up)…', 'docker compose up -d')
                up_cmd = (
                    f'cd {shlex.quote(INSTALL_DIR)} && '
                    f'(docker compose up -d 2>&1 || docker-compose up -d 2>&1)'
                )
                up_res = await self._run_remote(conn, up_cmd, timeout=900)
                up_out = ((up_res.stdout or '') + (up_res.stderr or '')).strip()
                if up_res.exit_status != 0:
                    fail_status(f'docker compose up завершился с ошибкой:\n{up_out[:1200]}')
                    return {'success': False, 'error': up_out[:500], 'node_uuid': node_uuid}
                update_status(85, 'Контейнер запущен', up_out[-1500:] if up_out else 'docker compose up -d OK')

                ps_res = await self._run_remote(
                    conn,
                    f'cd {shlex.quote(INSTALL_DIR)} && (docker compose ps 2>/dev/null || docker-compose ps)',
                )
                if ps_res.stdout:
                    update_status(88, 'Статус контейнера', ps_res.stdout.strip()[:1500])

                if (firewall_rules or '').strip():
                    fw_ok, fw_err = await self._apply_firewall_rules(
                        conn,
                        firewall_rules or '',
                        ssh_port,
                        node_port,
                        update_status,
                    )
                    if not fw_ok:
                        fail_status(
                            'Нода уже установлена, но правила файрвола не применились.\n'
                            + (fw_err or '')
                        )
                        return {
                            'success': False,
                            'error': fw_err or 'firewall failed',
                            'node_uuid': node_uuid,
                            'profile_uuid': profile_uuid,
                        }

            finally:
                conn.close()

            update_status(90, 'Ожидание подключения ноды к панели…')
            connected = False
            last_msg = ''
            for attempt in range(36):
                await asyncio.sleep(5)
                status = await remnawave_manager_instance.get_node_connection_status(node_uuid)
                if not status:
                    continue
                connected = bool(status.get('is_connected'))
                is_connecting = bool(status.get('is_connecting'))
                last_msg = status.get('last_status_message') or ''
                pct = 90 + min(9, attempt // 4)
                state = 'online' if connected else ('connecting' if is_connecting else 'offline')
                update_status(
                    pct,
                    f'Панель: {state} ({attempt + 1}/36)',
                    last_msg or f'is_connected={connected}',
                )
                if connected:
                    break

            if not connected:
                fail_status(
                    'Контейнер запущен, но панель не видит ноду (is_connected=false). '
                    'Проверьте firewall: NODE_PORT должен быть доступен с IP панели. '
                    f'UUID ноды: {node_uuid}'
                )
                return {
                    'success': False,
                    'error': 'Node not connected',
                    'node_uuid': node_uuid,
                    'profile_uuid': profile_uuid,
                }

            if full_stack and stack_ctx and host_remark:
                host_uuid, host_err = await self._create_host_after_install(
                    stack_ctx=stack_ctx,
                    node_uuid=node_uuid,
                    node_address=node_address,
                    host_remark=host_remark,
                    host_enabled=host_enabled,
                    update_status=update_status,
                    fail_status=fail_status,
                )
                if not host_uuid:
                    return {
                        'success': False,
                        'error': host_err or 'Host creation failed',
                        'node_uuid': node_uuid,
                        'profile_uuid': profile_uuid,
                    }

            result = {
                'node_uuid': node_uuid,
                'node_name': node_name,
                'address': node_address,
                'port': node_port,
                'country_code': country_code,
                'install_dir': INSTALL_DIR,
                'install_mode': install_mode,
            }
            if profile_uuid:
                result['profile_uuid'] = profile_uuid
            if host_uuid:
                result['host_uuid'] = host_uuid
            if stack_ctx:
                result['profile_name'] = stack_ctx.get('profile_name')
                result['inbound_tag'] = stack_ctx.get('inbound_tag')
            self.install_tasks[task_id]['status'] = 'completed'
            self.install_tasks[task_id]['progress'] = 100
            done_msg = '✅ Remnawave Node установлена и подключена к панели'
            if full_stack and host_uuid:
                done_msg = '✅ Node Noob установлен'
            self.install_tasks[task_id]['message'] = 'Установка завершена'
            self.install_tasks[task_id]['result'] = result
            update_status(100, done_msg)
            return {'success': True, **result}

        except Exception as e:
            logger.exception(f"[RW-SSH-INSTALL] {e}")
            fail_status(str(e))
            return {'success': False, 'error': str(e), 'node_uuid': node_uuid}

    def get_task_status(self, task_id: str) -> Optional[Dict]:
        return self.install_tasks.get(task_id)


rw_node_ssh_installer = SSHRemnawaveNodeInstaller()
