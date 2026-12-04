"""Telegram Free: установка ноды tgfree (Docker, Xray и geo-файлы в образе) по SSH из админки."""

from __future__ import annotations

import asyncio
import copy
import json
import re
import shlex
import time
import uuid as uuid_mod
from typing import Any

from loguru import logger

from web_admin.core.tgfree import store
from web_admin.core.tgfree.client import NodeError, parse_conn_key

BASE_URL = 'https://update.3xstore.org/tgfree'
XRAY_ASSETS = {'amd64': 'Xray-linux-64.zip', 'arm64': 'Xray-linux-arm64-v8a.zip'}
MIRROR_DIR = '/tmp/pn-mirror'
CURL_HOME = '/tmp/pn-curl'
CURLRC = 'retry = 6\nretry-delay = 3\nretry-all-errors\nconnect-timeout = 15\n'
MIRROR_UPLOAD_TIMEOUT = 15 * 60
CERT_MODES = ('le', 'none')
DIAG_SCRIPT = r'''
echo "ядро $(uname -r), виртуализация: $(systemd-detect-virt 2>/dev/null || echo ?)"
if command -v docker >/dev/null; then
  echo "$(docker --version 2>&1)"
  docker ps -a --filter name=proxy-node --format "контейнер: {{.Image}} — {{.Status}}" 2>/dev/null
  docker logs --tail 25 proxy-node 2>&1 | tail -25
else
  echo "docker: не установлен"
fi
echo "порт 80: $(ss -ltnp 2>/dev/null | awk '$4 ~ /:80$/' | head -1)"
ls -l /etc/proxy-node/tls 2>/dev/null
tail -n 8 /var/log/letsencrypt/letsencrypt.log 2>/dev/null
'''
KEY_MARKER = 'КЛЮЧ ПОДКЛЮЧЕНИЯ ДЛЯ ПАНЕЛИ'
INSTALL_TIMEOUT = 20 * 60
LOG_LIMIT = 4000
_URI_RE = re.compile(r'\b(vless|trojan|ss|vmess|hysteria2|tuic|naive\+https|naive\+quic)://\S+', re.I)

_jobs: dict[str, dict[str, Any]] = {}


def _valid_host(host: str) -> bool:
    return bool(re.fullmatch(r'[A-Za-z0-9.\-:\[\]]{1,253}', host or ''))


def parse_install_form(data: dict[str, Any]) -> dict[str, Any]:
    host = str(data.get('host') or '').strip()
    if not _valid_host(host):
        raise ValueError('Укажите IP или хост сервера')
    try:
        port = int(data.get('port') or 22)
    except (TypeError, ValueError):
        port = 0
    if not 1 <= port <= 65535:
        raise ValueError('Порт SSH: 1–65535')
    user = str(data.get('user') or 'root').strip()
    if not re.fullmatch(r'[a-z_][a-z0-9_.-]{0,31}', user):
        raise ValueError('Некорректное имя пользователя SSH')
    password = str(data.get('password') or '')
    private_key = str(data.get('private_key') or '').strip()
    if not password and not private_key:
        raise ValueError('Нужен пароль или приватный ключ SSH')
    domain = str(data.get('domain') or '').strip().lower()
    if domain and not re.fullmatch(r'([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}', domain):
        raise ValueError('Некорректный домен')
    email = str(data.get('email') or '').strip()
    if email and not re.fullmatch(r'[^@\s]+@[^@\s]+\.[^@\s]+', email):
        raise ValueError('Некорректный email')
    cert_mode = str(data.get('cert_mode') or 'le').strip()
    if cert_mode not in CERT_MODES:
        raise ValueError('Сертификат: le или none')
    panel_ip = str(data.get('panel_ip') or '').strip()
    if panel_ip and not re.fullmatch(r'[0-9a-fA-F.:/,]+', panel_ip):
        raise ValueError('Некорректный IP админки')
    version = str(data.get('version') or '').strip().lstrip('v')
    if version and not re.fullmatch(r'\d+\.\d+\.\d+([.-][A-Za-z0-9]+)?', version):
        raise ValueError('Версия tgfree: X.Y.Z или пусто — последняя')
    return {
        'host': host.strip('[]'), 'port': port, 'user': user, 'password': password,
        'private_key': private_key, 'key_passphrase': str(data.get('key_passphrase') or ''),
        'domain': domain, 'email': email, 'cert_mode': cert_mode, 'panel_ip': panel_ip, 'version': version,
        'mirror': bool(data.get('mirror', False)),
        'name': str(data.get('name') or '').strip()[:60],
        'replace_profile': bool(data.get('replace_profile', True)),
    }


def _install_command(form: dict[str, Any], mirror: dict[str, Any] | None = None) -> str:
    """Скрипт установки. mirror — файлы уже залиты админкой в MIRROR_DIR, иначе сервер качает сам (curl с повторами)."""
    base_url = f'file://{MIRROR_DIR}' if mirror else BASE_URL
    args = ['bash', '/tmp/pn-install.sh', '--yes', '--base-url', base_url]
    version = mirror['release'] if mirror else form['version']
    if version:
        args += ['--version', version]
    if form['domain']:
        args += ['--domain', form['domain']]
        if form['email']:
            args += ['--email', form['email']]
        if form['cert_mode'] != 'le':
            args += ['--cert-mode', form['cert_mode']]
    if form['panel_ip']:
        args += ['--panel-ip', form['panel_ip']]
    prep = (
        f'mkdir -p {CURL_HOME} && printf %s {shlex.quote(CURLRC)} > {CURL_HOME}/.curlrc && export CURL_HOME={CURL_HOME}'
    )
    if mirror:
        fetch = f'cp {MIRROR_DIR}/install.sh /tmp/pn-install.sh'
        after = (
            f'rc=$?; sed -i "s|^BASE_URL=.*|BASE_URL={BASE_URL}|" /etc/proxy-node/install.env 2>/dev/null; '
            f'rm -rf {MIRROR_DIR} {CURL_HOME}; exit $rc'
        )
    else:
        fetch = f'curl -fsSL {shlex.quote(BASE_URL + "/install.sh")} -o /tmp/pn-install.sh'
        after = f'rc=$?; rm -rf {CURL_HOME}; exit $rc'
    return f'{prep} && {fetch} && {shlex.join(args)}; {after}'


async def _download(client, url: str, attempts: int = 3) -> bytes:
    last: Exception | None = None
    for i in range(attempts):
        try:
            resp = await client.get(url)
            resp.raise_for_status()
            return resp.content
        except Exception as e:
            last = e
            if getattr(getattr(e, 'response', None), 'status_code', 0) == 404:
                break
            await asyncio.sleep(2 * (i + 1))
    raise NodeError(f'не скачан {url}: {type(last).__name__}: {last}')


def _sha256_lines(sums: str) -> list[str]:
    return [parts[1] for parts in (ln.split(None, 1) for ln in sums.splitlines()) if len(parts) == 2]


def _mirror_wanted(path: str, arch: str) -> bool:
    """Файлы релиза tgfree для сервера этой архитектуры: бинарники, Xray, geo, шаблоны."""
    other = 'arm64' if arch == 'amd64' else 'amd64'
    if path.startswith('xray/Xray-linux-'):
        return path == f'xray/{XRAY_ASSETS[arch]}'
    return f'linux-{other}' not in path


async def _prepare_mirror(job: '_Job', conn, arch: str) -> dict[str, Any]:
    """Скачать релиз tgfree на стороне админки и залить на сервер по SFTP.

    Подпись latest.txt и SHA256SUMS, а также SHA-256 каждого файла проверяет сам установщик на сервере.
    """
    import httpx

    form = job.form
    files: dict[str, bytes] = {}
    async with httpx.AsyncClient(timeout=httpx.Timeout(120, connect=15), follow_redirects=True) as client:
        files['install.sh'] = await _download(client, f'{BASE_URL}/install.sh')
        latest = await _download(client, f'{BASE_URL}/latest.txt')
        files['latest.txt'] = latest
        files['latest.txt.sig'] = await _download(client, f'{BASE_URL}/latest.txt.sig')
        release = form['version'] or latest.decode().strip()
        if not re.fullmatch(r'\d+\.\d+\.\d+([.-][A-Za-z0-9]+)?', release):
            raise NodeError(f'некорректная версия в latest.txt: {release[:40]!r}')
        vb = f'{BASE_URL}/{release}'
        sums = await _download(client, f'{vb}/SHA256SUMS')
        files[f'{release}/SHA256SUMS'] = sums
        files[f'{release}/SHA256SUMS.sig'] = await _download(client, f'{vb}/SHA256SUMS.sig')
        wanted = [p for p in _sha256_lines(sums.decode()) if _mirror_wanted(p, arch)]
        job.log(f'tgfree {release} ({arch}), файлов {len(wanted)}')
        for path in wanted:
            files[f'{release}/{path}'] = await _download(client, f'{vb}/{path}')

    total = sum(len(v) for v in files.values())
    job.log(f'заливаю на сервер {len(files)} файлов, {total // 1024} КБ')
    await conn.run(f'rm -rf {MIRROR_DIR} && mkdir -p {MIRROR_DIR}', check=True)
    try:
        await asyncio.wait_for(_upload_mirror(job, conn, files), MIRROR_UPLOAD_TIMEOUT)
    except asyncio.TimeoutError:
        raise NodeError(f'заливка по SSH не уложилась в {MIRROR_UPLOAD_TIMEOUT // 60} мин') from None
    return {'release': release}


async def _upload_mirror(job: '_Job', conn, files: dict[str, bytes]) -> None:
    async with conn.start_sftp_client() as sftp:
        made: set[str] = set()
        for rel, data in files.items():
            parts = rel.split('/')[:-1]
            for i in range(1, len(parts) + 1):
                d = f'{MIRROR_DIR}/' + '/'.join(parts[:i])
                if d not in made:
                    if not await sftp.exists(d):
                        await sftp.mkdir(d)
                    made.add(d)
            if len(data) >= 1024 * 1024:
                job.log(f'  {rel} ({len(data) // 1024} КБ)')
            async with sftp.open(f'{MIRROR_DIR}/{rel}', 'wb') as f:
                await f.write(data)


async def _server_reaches_base(conn) -> bool:
    res = await conn.run(
        f'curl -fsS -o /dev/null --max-time 15 {shlex.quote(BASE_URL + "/latest.txt")}', check=False,
    )
    return res.exit_status == 0


def _wrap_sudo(form: dict[str, Any], script: str) -> str:
    if form['user'] == 'root':
        return f'bash -c {shlex.quote(script)}'
    return f"sudo -S -p '' bash -c {shlex.quote(script)}"


def profile_from_installer(xray_json: dict[str, Any]) -> dict[str, Any]:
    """xray.json установщика → профиль: без тестовых клиентов и служебных блоков."""
    profile = copy.deepcopy(xray_json)
    for k in ('api', 'stats'):
        profile.pop(k, None)
    inbounds = []
    for ib in profile.get('inbounds') or []:
        if not isinstance(ib, dict):
            continue
        if ib.get('tag') == 'api' or str(ib.get('protocol')) in ('dokodemo-door', 'tunnel') and str(ib.get('listen', '')).startswith('127.'):
            continue
        settings = ib.get('settings')
        if isinstance(settings, dict) and 'clients' in settings:
            settings['clients'] = []
        inbounds.append(ib)
    profile['inbounds'] = inbounds
    return profile


class _Job:
    def __init__(self, form: dict[str, Any]):
        self.id = uuid_mod.uuid4().hex[:12]
        self.form = form
        self.secrets = [s for s in (form['password'], form['key_passphrase']) if s]
        self.data: dict[str, Any] = {
            'id': self.id, 'status': 'running', 'stage': 'Подключение по SSH', 'log': [],
            'error': '', 'started_at': time.time(), 'host': form['host'],
        }
        _jobs[self.id] = self.data

    def log(self, line: str) -> None:
        for s in self.secrets:
            line = line.replace(s, '***')
        line = _URI_RE.sub(lambda m: f'{m.group(1)}://(тестовая ссылка скрыта)', line)
        log = self.data['log']
        log.append(line.rstrip())
        if len(log) > LOG_LIMIT:
            del log[: len(log) - LOG_LIMIT]

    def stage(self, text: str) -> None:
        self.data['stage'] = text
        self.log(f'==> {text}')


async def _run(
    job: _Job, conn, command: str, *, sudo: bool, capture_key: bool = False, quiet: bool = False,
) -> tuple[int, str | None, str]:
    """Выполнить команду, построчно в журнал (quiet — без журнала). Возвращает (код, ключ подключения, stdout)."""
    import asyncssh

    form = job.form
    proc = await conn.create_process(command, stderr=asyncssh.STDOUT)
    if sudo and form['user'] != 'root' and form['password']:
        proc.stdin.write(form['password'] + '\n')
    proc.stdin.write_eof()
    key_line: str | None = None
    want_key = False
    out: list[str] = []
    async for raw in proc.stdout:
        line = raw.rstrip('\n')
        out.append(line)
        if capture_key:
            if KEY_MARKER in line:
                want_key = True
                job.log(line)
                continue
            if want_key and line.strip() and not line.startswith('#'):
                key_line, want_key = line.strip(), False
                job.log('(ключ подключения получен)')
                continue
        if not quiet:
            job.log(line)
    await proc.wait()
    return int(proc.exit_status or 0), key_line, '\n'.join(out)


async def _install(job: _Job) -> None:
    import asyncssh

    form = job.form
    opts: dict[str, Any] = {
        'host': form['host'], 'port': form['port'], 'username': form['user'],
        'known_hosts': None, 'connect_timeout': 20, 'keepalive_interval': 30,
    }
    if form['private_key']:
        try:
            opts['client_keys'] = [asyncssh.import_private_key(form['private_key'], form['key_passphrase'] or None)]
        except (asyncssh.KeyImportError, ValueError) as e:
            raise NodeError(f'Приватный ключ SSH не разобран: {e}') from None
    if form['password']:
        opts['password'] = form['password']
    try:
        conn = await asyncssh.connect(**opts)
    except asyncssh.PermissionDenied:
        raise NodeError('SSH: неверный логин, пароль или ключ') from None
    except (OSError, asyncssh.Error) as e:
        raise NodeError(f'SSH: нет подключения к {form["host"]}:{form["port"]} ({e})') from None
    async with conn:
        server_key = conn.get_server_host_key()
        fingerprint = server_key.get_fingerprint('sha256') if server_key else ''
        job.log(f'Подключено к {form["host"]}:{form["port"]} как {form["user"]}, ключ сервера {fingerprint}')

        mirror = None
        use_mirror = form['mirror']
        if not use_mirror:
            job.stage('Проверка доступа сервера к update.3xstore.org')
            if await _server_reaches_base(conn):
                job.log('доступ есть — сервер скачает файлы сам')
            else:
                job.log('! сервер не достучался — файлы зальёт админка')
                use_mirror = True
        if use_mirror:
            job.stage('Загрузка файлов ноды через админку')
            try:
                res = await conn.run('uname -m', check=True)
                machine = str(res.stdout or '').strip()
                arch = {'x86_64': 'amd64', 'aarch64': 'arm64', 'arm64': 'arm64'}.get(machine)
                if not arch:
                    raise NodeError(f'архитектура {machine or "?"} не поддерживается')
                mirror = await _prepare_mirror(job, conn, arch)
            except (NodeError, OSError, asyncssh.Error) as e:
                job.log(f'! через админку не вышло ({e}) — сервер будет качать сам, с повторами')
                mirror = None

        job.stage(f'Установка tgfree (Docker, домен {form["domain"] or "не задан — только REALITY"})')
        command = _wrap_sudo(form, _install_command(form, mirror))
        code, key_line, _ = await _run(job, conn, command, sudo=True, capture_key=True)
        if code != 0:
            job.stage('Диагностика сервера')
            await _run(job, conn, _wrap_sudo(form, DIAG_SCRIPT), sudo=True)
            hint = ''
            if form['domain'] and form['cert_mode'] == 'le':
                hint = f'. Если не выпущен сертификат — проверьте A-запись {form["domain"]} и что порт 80 открыт снаружи'
            raise NodeError(f'Установщик завершился с кодом {code} — подробности в журнале{hint}')
        if not key_line:
            raise NodeError('Установщик не вывел ключ подключения')
        key = parse_conn_key(key_line)

        profile = None
        if form['replace_profile'] or not await store.get_profile():
            job.stage('Чтение конфига Xray с ноды')
            code, _, text = await _run(job, conn, _wrap_sudo(form, 'cat /etc/proxy-node/xray.json'), sudo=True, quiet=True)
            if code == 0:
                try:
                    profile = profile_from_installer(json.loads(text[text.find('{'):]))
                except (ValueError, json.JSONDecodeError) as e:
                    job.log(f'! xray.json не разобран ({e}) — профиль не изменён')
            else:
                job.log('! xray.json не прочитан — профиль не изменён')

    job.stage('Регистрация в админке')
    from web_admin.core.tgfree.service import connect_node, refresh_links
    from web_admin.core.tgfree.sync import apply_profile

    node = await connect_node(key, name=form['name'] or form['host'], ssh={
        'host': form['host'], 'port': form['port'], 'user': form['user'], 'fingerprint': fingerprint,
    })
    job.log(f'health: ok, нода {node.get("version")}, Xray {node.get("core_version") or "—"}')
    if node.get('edition') != 'tgfree':
        job.log('! нода ответила без признака edition_tgfree — это не сборка tgfree')
    if profile:
        await store.put_json(store.SETTING_PROFILE, profile)
        await refresh_links()
        job.log(f'Профиль взят с ноды: инбаунды {", ".join(ib.get("tag", "?") for ib in profile.get("inbounds", []))}')
    job.stage('Применение профиля')
    resp = await apply_profile()
    job.log(f'ApplyConfig: {resp.get("message") or "—"}')
    if not resp.get('success'):
        raise NodeError('Нода не приняла профиль — смотрите сообщение выше')


async def _runner(job: _Job) -> None:
    try:
        await asyncio.wait_for(_install(job), INSTALL_TIMEOUT)
        job.data.update(status='done', stage='Готово')
        job.log('Готово: нода подключена, профиль применён')
    except asyncio.TimeoutError:
        job.data.update(status='error', error='Установка не уложилась в 20 минут')
        job.log('! Таймаут установки')
    except (NodeError, ValueError) as e:
        job.data.update(status='error', error=str(e))
        job.log(f'! {e}')
    except Exception as e:
        logger.error(f'[TGFREE] установка: {type(e).__name__}: {e}')
        job.data.update(status='error', error=f'{type(e).__name__}: {e}')
        job.log(f'! {type(e).__name__}: {e}')
    finally:
        job.form['password'] = job.form['private_key'] = job.form['key_passphrase'] = ''
        job.data['finished_at'] = time.time()


def start_install(form: dict[str, Any]) -> str:
    if any(j['status'] == 'running' for j in _jobs.values()):
        raise ValueError('Установка уже идёт')
    for jid in [k for k, v in _jobs.items() if v['status'] != 'running' and time.time() - v['started_at'] > 3600]:
        _jobs.pop(jid, None)
    job = _Job(form)
    asyncio.create_task(_runner(job))
    return job.id


def job_status(job_id: str, offset: int = 0) -> dict[str, Any] | None:
    data = _jobs.get(job_id)
    if not data:
        return None
    log = data['log']
    offset = max(0, min(offset, len(log)))
    return {**{k: v for k, v in data.items() if k != 'log'}, 'lines': log[offset:], 'offset': len(log)}
