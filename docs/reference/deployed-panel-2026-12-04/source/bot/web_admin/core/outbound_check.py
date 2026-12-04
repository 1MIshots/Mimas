"""Проверка доступности аутбаундов Xray: временный локальный xray + запрос через туннель."""
from __future__ import annotations

import asyncio
import copy
import io
import json
import os
import platform
import re
import socket
import stat
import tempfile
import time
import zipfile
from pathlib import Path
from typing import Any

import httpx
from loguru import logger

BOT_ROOT = Path(__file__).resolve().parents[2]
BIN_DIR = BOT_ROOT / 'bin'
XRAY_RELEASE_URL = 'https://github.com/XTLS/Xray-core/releases/latest/download/{asset}'
PROBE_URL = 'https://www.cloudflare.com/cdn-cgi/trace'
PROBE_TIMEOUT = 10.0
START_TIMEOUT = 6.0
MAX_OUTBOUNDS = 40
SKIP_PROTOCOLS = {'freedom', 'blackhole', 'dns', 'loopback'}
VIA_TAG = 'chk-via'

_check_lock = asyncio.Lock()
_download_lock = asyncio.Lock()


class OutboundCheckError(Exception):
    pass


def _xray_path() -> Path:
    return BIN_DIR / ('xray.exe' if os.name == 'nt' else 'xray')


def _release_asset() -> str:
    machine = platform.machine().lower()
    if os.name == 'nt':
        return 'Xray-windows-arm64-v8a.zip' if 'arm' in machine else 'Xray-windows-64.zip'
    if machine in ('aarch64', 'arm64'):
        return 'Xray-linux-arm64-v8a.zip'
    if machine in ('x86_64', 'amd64'):
        return 'Xray-linux-64.zip'
    raise OutboundCheckError(f'Нет сборки Xray для архитектуры {machine}')


async def ensure_xray() -> Path:
    path = _xray_path()
    if path.is_file():
        return path
    async with _download_lock:
        if path.is_file():
            return path
        asset = _release_asset()
        url = XRAY_RELEASE_URL.format(asset=asset)
        logger.info(f'outbound_check: скачиваю {asset}')
        try:
            async with httpx.AsyncClient(timeout=120.0, follow_redirects=True) as client:
                resp = await client.get(url)
        except httpx.HTTPError as exc:
            raise OutboundCheckError(f'Не удалось скачать Xray: {type(exc).__name__}') from exc
        if resp.status_code != 200:
            raise OutboundCheckError(f'Не удалось скачать Xray: HTTP {resp.status_code}')
        name = path.name
        try:
            with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
                data = zf.read(name)
        except (zipfile.BadZipFile, KeyError) as exc:
            raise OutboundCheckError('Архив Xray повреждён или без бинарника') from exc
        BIN_DIR.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix('.part')
        tmp.write_bytes(data)
        if os.name != 'nt':
            tmp.chmod(tmp.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        tmp.replace(path)
        return path


async def xray_version() -> str:
    path = _xray_path()
    if not path.is_file():
        return ''
    proc = await asyncio.create_subprocess_exec(
        str(path), 'version', stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
    )
    out, _ = await proc.communicate()
    first = (out or b'').decode('utf-8', 'replace').strip().splitlines()
    return first[0] if first else ''


def _free_ports(count: int) -> list[int]:
    socks: list[socket.socket] = []
    try:
        for _ in range(count):
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.bind(('REDACTED_CONFIG_VALUE', 0))
            socks.append(s)
        return [s.getsockname()[1] for s in socks]
    finally:
        for s in socks:
            s.close()


def _sanitize_outbound(ob: dict[str, Any], tag: str) -> dict[str, Any]:
    out = copy.deepcopy(ob)
    out['tag'] = tag
    out.pop('proxySettings', None)
    out.pop('sendThrough', None)
    stream = out.get('streamSettings')
    if isinstance(stream, dict):
        sockopt = stream.get('sockopt')
        if isinstance(sockopt, dict):
            for key in ('dialerProxy', 'interface', 'mark', 'tproxy'):
                sockopt.pop(key, None)
            if not sockopt:
                stream.pop('sockopt', None)
    if _is_wireguard(out):
        settings = out.setdefault('settings', {})
        if isinstance(settings, dict):
            settings['noKernelTun'] = True
    return out


def _is_wireguard(ob: dict[str, Any]) -> bool:
    return str(ob.get('protocol') or '').lower() == 'wireguard'


def _wg_endpoints(ob: dict[str, Any]) -> str:
    peers = (ob.get('settings') or {}).get('peers') if isinstance(ob.get('settings'), dict) else None
    if not isinstance(peers, list):
        return ''
    return ', '.join(str(p.get('endpoint') or '') for p in peers if isinstance(p, dict) and p.get('endpoint'))


def _build_config(
    items: list[tuple[int, dict[str, Any]]], ports: list[int], via: dict[str, Any] | None = None,
) -> dict[str, Any]:
    inbounds, outbounds, rules = [], [{'tag': 'chk-block', 'protocol': 'blackhole'}], []
    if via:
        outbounds.append(_sanitize_outbound(via, VIA_TAG))
    for (idx, ob), port in zip(items, ports):
        in_tag, out_tag = f'chk-in-{idx}', f'chk-out-{idx}'
        inbounds.append({'tag': in_tag, 'listen': 'REDACTED_CONFIG_VALUE', 'port': port, 'protocol': 'http', 'settings': {}})
        out = _sanitize_outbound(ob, out_tag)
        if via and _is_wireguard(out):
            stream = out.setdefault('streamSettings', {})
            stream.setdefault('sockopt', {})['dialerProxy'] = VIA_TAG
        outbounds.append(out)
        rules.append({'type': 'field', 'inboundTag': [in_tag], 'outboundTag': out_tag})
    return {
        'log': {'loglevel': 'warning'},
        'inbounds': inbounds,
        'outbounds': outbounds,
        'routing': {'domainStrategy': 'AsIs', 'rules': rules},
    }


def _log_tail(path: Path, limit: int = 600) -> str:
    try:
        text = path.read_text('utf-8', 'replace').strip()
    except OSError:
        return ''
    return text[-limit:]


async def _wait_ports(proc: asyncio.subprocess.Process, ports: list[int]) -> bool:
    deadline = time.monotonic() + START_TIMEOUT
    pending = set(ports)
    while pending and time.monotonic() < deadline:
        if proc.returncode is not None:
            return False
        for port in list(pending):
            try:
                _, writer = await asyncio.open_connection('REDACTED_CONFIG_VALUE', port)
                writer.close()
                pending.discard(port)
            except OSError:
                pass
        if pending:
            await asyncio.sleep(0.15)
    return not pending and proc.returncode is None


def _proxy_client(port: int) -> httpx.AsyncClient:
    proxy = f'http://REDACTED_CONFIG_VALUE:{port}'
    timeout = httpx.Timeout(PROBE_TIMEOUT)
    try:
        return httpx.AsyncClient(proxy=proxy, timeout=timeout)
    except TypeError:
        return httpx.AsyncClient(proxies=proxy, timeout=timeout)


def _parse_trace(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in (text or '').splitlines():
        key, sep, value = line.partition('=')
        if sep:
            out[key.strip()] = value.strip()
    return out


async def _probe(port: int) -> dict[str, Any]:
    async with _proxy_client(port) as client:
        started = time.monotonic()
        try:
            resp = await client.get(PROBE_URL)
        except httpx.TimeoutException:
            return {'ok': False, 'error': f'Таймаут {int(PROBE_TIMEOUT)} с'}
        except httpx.HTTPError as exc:
            return {'ok': False, 'error': f'Нет соединения через аутбаунд ({type(exc).__name__})'}
        first_ms = int((time.monotonic() - started) * 1000)
        if resp.status_code != 200:
            return {'ok': False, 'error': f'Ответ HTTP {resp.status_code}'}
        trace = _parse_trace(resp.text)
        latency = first_ms
        try:
            started = time.monotonic()
            again = await client.get(PROBE_URL)
            if again.status_code == 200:
                latency = int((time.monotonic() - started) * 1000)
        except httpx.HTTPError:
            pass
    return {
        'ok': True,
        'latency_ms': latency,
        'first_ms': first_ms,
        'ip': trace.get('ip', ''),
        'loc': trace.get('loc', ''),
        'colo': trace.get('colo', ''),
        'warp': trace.get('warp', ''),
    }


async def _run_batch(
    xray: Path, items: list[tuple[int, dict[str, Any]]], via: dict[str, Any] | None = None,
) -> dict[int, dict[str, Any]] | str:
    """Один процесс xray на пачку. Строка в ответе — xray не стартовал."""
    ports = _free_ports(len(items))
    config = _build_config(items, ports, via)
    workdir = Path(tempfile.mkdtemp(prefix='xray-chk-'))
    cfg_path, log_path = workdir / 'config.json', workdir / 'xray.log'
    cfg_path.write_text(json.dumps(config, ensure_ascii=False), 'utf-8')
    log_file = open(log_path, 'wb')
    proc = None
    try:
        proc = await asyncio.create_subprocess_exec(
            str(xray), 'run', '-c', str(cfg_path),
            stdout=log_file, stderr=log_file, cwd=str(workdir),
        )
        if not await _wait_ports(proc, ports):
            log_file.flush()
            return _log_tail(log_path) or 'Xray не запустился'
        results = await asyncio.gather(*(_probe(port) for port in ports))
        return {idx: res for (idx, _), res in zip(items, results)}
    finally:
        if proc and proc.returncode is None:
            proc.kill()
            try:
                await asyncio.wait_for(proc.wait(), timeout=3)
            except asyncio.TimeoutError:
                pass
        log_file.close()
        for p in (cfg_path, log_path):
            try:
                p.unlink()
            except OSError:
                pass
        try:
            workdir.rmdir()
        except OSError:
            pass


def _start_error(text: str, tag: str) -> str:
    lines = [ln for ln in (text or '').splitlines() if ln.strip()]
    line = lines[-1] if lines else 'без вывода'
    line = re.sub(r'failed to load config files: \[[^\]]*\]\s*>\s*', '', line)
    line = re.sub(r'chk-out-\d+', tag or '?', line)
    line = line.replace(VIA_TAG, 'аутбаунд «через»')
    return ('Xray не запустился: ' + line)[:400]


def _explain_wg_failure(res: dict[str, Any], ob: dict[str, Any], via_tag: str) -> None:
    if res.get('ok') or not res.get('error', '').startswith('Таймаут'):
        return
    endpoint = _wg_endpoints(ob) or 'endpoint'
    if via_tag:
        res['error'] = f'WireGuard не ответил через «{via_tag}»'
        res['hint'] = (f'Рукопожатие с {endpoint} не прошло через {via_tag}. Проверьте сам {via_tag}: '
                       'если он доступен и передаёт UDP, ключ, скорее всего, отозван или неверен.')
    else:
        res['error'] = 'WireGuard не ответил (возможно, UDP блокируется с сервера бота)'
        res['hint'] = (f'С сервера бота не прошло рукопожатие с {endpoint}. Если на нодах ключ работает, '
                       'значит UDP WireGuard режется на пути от бота. Выберите «WG через» рабочий '
                       'VLESS/Trojan-аутбаунд — проверка пойдёт с его стороны.')


async def check_outbounds(outbounds: list[Any], via: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    if not isinstance(outbounds, list) or not outbounds:
        raise OutboundCheckError('Нет аутбаундов для проверки')
    if len(outbounds) > MAX_OUTBOUNDS:
        raise OutboundCheckError(f'Не больше {MAX_OUTBOUNDS} аутбаундов за раз')
    if via is not None:
        if not isinstance(via, dict) or str(via.get('protocol') or '').lower() in SKIP_PROTOCOLS | {'wireguard'}:
            raise OutboundCheckError('«WG через» должен быть прокси-аутбаундом (VLESS, Trojan, Shadowsocks…)')
    via_tag = str(via.get('tag') or '') if via else ''

    results: list[dict[str, Any]] = []
    items: list[tuple[int, dict[str, Any]]] = []
    for idx, ob in enumerate(outbounds):
        tag = str(ob.get('tag') or '') if isinstance(ob, dict) else ''
        results.append({'tag': tag})
        if not isinstance(ob, dict):
            results[idx].update(ok=False, error='Некорректный аутбаунд')
            continue
        proto = str(ob.get('protocol') or '').lower()
        if proto in SKIP_PROTOCOLS:
            results[idx].update(ok=None, skipped=True, error='Не прокси — проверять нечего')
            continue
        items.append((idx, ob))
        if via_tag and _is_wireguard(ob):
            results[idx]['note'] = f'Проверено через «{via_tag}»'
            continue
        sockopt = (ob.get('streamSettings') or {}).get('sockopt') if isinstance(ob.get('streamSettings'), dict) else None
        if ob.get('proxySettings') or (isinstance(sockopt, dict) and sockopt.get('dialerProxy')):
            results[idx]['note'] = 'Цепочка через другой аутбаунд отключена, проверено напрямую'

    if not items:
        return results

    xray = await ensure_xray()
    async with _check_lock:
        batch = await _run_batch(xray, items, via)
        if isinstance(batch, str):
            if len(items) == 1:
                idx = items[0][0]
                results[idx].update(ok=False, error=_start_error(batch, results[idx]['tag']))
                return results
            batch = {}
            for item in items:
                single = await _run_batch(xray, [item], via)
                if isinstance(single, str):
                    batch[item[0]] = {'ok': False, 'error': _start_error(single, results[item[0]]['tag'])}
                else:
                    batch.update(single)
    by_idx = dict(items)
    for idx, res in batch.items():
        if _is_wireguard(by_idx[idx]):
            _explain_wg_failure(res, by_idx[idx], via_tag)
        results[idx].update(res)
    return results
