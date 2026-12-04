"""Правила файрвола для SSH-установки ноды.

Строка: «[tcp|udp|both] откуда порт».
  both all 443
  tcp 1.1.1.1 22
  udp 1.1.1.1, 1.1.1.1 8443

Без протокола — TCP и UDP. all / any / * — отовсюду.
"""
from __future__ import annotations

import ipaddress
import shlex
from dataclasses import dataclass

_ANY = frozenset({'all', 'any', '*'})
_MAX_RULES = 40


_PROTOS = {'tcp': ('tcp',), 'udp': ('udp',), 'both': ('tcp', 'udp')}


@dataclass(frozen=True)
class FirewallRule:
    sources: tuple[str, ...]
    port: int
    protocols: tuple[str, ...] = ('tcp', 'udp')

    @property
    def anywhere(self) -> bool:
        return self.sources == ('all',)


def parse_firewall_rules(text: str) -> list[FirewallRule]:
    """Пустой текст — пустой список. Некорректная строка — ValueError."""
    rules: list[FirewallRule] = []
    seen: set[tuple] = set()
    for idx, raw in enumerate((text or '').splitlines(), start=1):
        line = raw.split('#', 1)[0].strip()
        if not line:
            continue
        parts = line.split()
        if len(parts) < 2:
            raise ValueError(f'Строка {idx}: нужно «откуда порт», например all 443')
        port_token = parts[-1]
        if not port_token.isdigit():
            raise ValueError(f'Строка {idx}: порт «{port_token}» должен быть числом')
        port = int(port_token)
        if port < 1 or port > 65535:
            raise ValueError(f'Строка {idx}: порт {port} вне диапазона 1–65535')
        head = parts[:-1]
        protocols = ('tcp', 'udp')
        if head and head[0].lower() in _PROTOS:
            protocols = _PROTOS[head[0].lower()]
            head = head[1:]
        if not head:
            raise ValueError(f'Строка {idx}: не указано, откуда открыть порт')
        sources = _parse_sources(idx, ' '.join(head))
        key = (sources, port, protocols)
        if key in seen:
            continue
        seen.add(key)
        rules.append(FirewallRule(sources=sources, port=port, protocols=protocols))
        if len(rules) > _MAX_RULES:
            raise ValueError(f'Не больше {_MAX_RULES} правил')
    return rules


def _parse_sources(line_no: int, raw: str) -> tuple[str, ...]:
    tokens = [part.strip() for part in raw.split(',') if part.strip()]
    if not tokens:
        raise ValueError(f'Строка {line_no}: не указано, откуда открыть порт')
    lowered = [token.lower() for token in tokens]
    if any(token in _ANY for token in lowered):
        if len(tokens) != 1:
            raise ValueError(f'Строка {line_no}: all нельзя смешивать с адресами')
        return ('all',)
    sources: list[str] = []
    for token in tokens:
        try:
            sources.append(str(ipaddress.ip_address(token)))
            continue
        except ValueError:
            pass
        try:
            sources.append(str(ipaddress.ip_network(token, strict=False)))
        except ValueError:
            raise ValueError(f'Строка {line_no}: «{token}» не похож на IP или сеть') from None
    return tuple(sources)


def with_safety_rules(
    rules: list[FirewallRule],
    ssh_port: int,
    node_port: int,
) -> tuple[list[FirewallRule], list[str]]:
    """Если SSH или порт ноды не открыты по TCP — открыть их отовсюду и сказать об этом."""
    def opens_tcp(port: int) -> bool:
        return any(rule.port == int(port) and 'tcp' in rule.protocols for rule in rules)

    notes: list[str] = []
    prepared = list(rules)
    if not opens_tcp(ssh_port):
        prepared.insert(0, FirewallRule(sources=('all',), port=int(ssh_port), protocols=('tcp',)))
        notes.append(f'Порт SSH {int(ssh_port)}/tcp не указан — открыт для всех, чтобы не потерять доступ')
    if not opens_tcp(node_port):
        prepared.append(FirewallRule(sources=('all',), port=int(node_port), protocols=('tcp',)))
        notes.append(
            f'Порт ноды {int(node_port)}/tcp не указан — открыт для всех, чтобы панель могла подключиться'
        )
    return prepared, notes


def _family(source: str) -> str:
    if '/' in source:
        return 'ipv6' if isinstance(ipaddress.ip_network(source, strict=False), ipaddress.IPv6Network) else 'ipv4'
    return 'ipv6' if isinstance(ipaddress.ip_address(source), ipaddress.IPv6Address) else 'ipv4'


def build_firewall_script(rules: list[FirewallRule]) -> str:
    """Bash: ставит ufw или firewalld, если файрвола нет, и добавляет разрешения."""
    ufw_lines = []
    firewalld_lines = []
    for rule in rules:
        for proto in rule.protocols:
            if rule.anywhere:
                ufw_lines.append(f'ufw allow {int(rule.port)}/{proto} || exit 40')
                firewalld_lines.append(
                    f"firewall-cmd --permanent --add-port={int(rule.port)}/{proto} || true"
                )
                continue
            for source in rule.sources:
                quoted = shlex.quote(source)
                ufw_lines.append(
                    f'ufw allow from {quoted} to any port {int(rule.port)} proto {proto} || exit 40'
                )
                family = _family(source)
                rich = (
                    f'rule family="{family}" source address="{source}" '
                    f'port port="{int(rule.port)}" protocol="{proto}" accept'
                )
                firewalld_lines.append(
                    'firewall-cmd --permanent --add-rich-rule=' + shlex.quote(rich) + ' || true'
                )

    ufw_body = '\n'.join(ufw_lines) or 'true'
    firewalld_body = '\n'.join(firewalld_lines) or 'true'
    return f'''#!/bin/bash
set -u
if command -v ufw >/dev/null 2>&1; then
  FW=ufw
elif command -v firewall-cmd >/dev/null 2>&1; then
  FW=firewalld
elif command -v apt-get >/dev/null 2>&1; then
  echo "Файрвол не найден, ставлю ufw"
  export DEBIAN_FRONTEND=noninteractive
  apt-get update -qq && apt-get install -y ufw || exit 20
  FW=ufw
elif command -v dnf >/dev/null 2>&1; then
  echo "Файрвол не найден, ставлю firewalld"
  dnf install -y firewalld || exit 21
  FW=firewalld
elif command -v yum >/dev/null 2>&1; then
  echo "Файрвол не найден, ставлю firewalld"
  yum install -y firewalld || exit 21
  FW=firewalld
else
  echo "Нет ufw/firewalld и пакетного менеджера, чтобы их поставить"
  exit 30
fi
echo "FW=$FW"
if [ "$FW" = ufw ]; then
  if ufw status 2>/dev/null | grep -q "Status: active"; then
    echo "ufw уже включён: добавляю разрешения, старые правила не удаляю"
  else
    echo "ufw выключен: запрещаю входящие, кроме перечисленных, затем включаю"
    ufw default deny incoming
    ufw default allow outgoing
    UFW_ENABLE=1
  fi
  {ufw_body}
  if [ "${{UFW_ENABLE:-0}}" = 1 ]; then
    ufw --force enable
  fi
  ufw status verbose
elif [ "$FW" = firewalld ]; then
  systemctl enable --now firewalld || exit 22
  {firewalld_body}
  firewall-cmd --reload || exit 41
  firewall-cmd --list-all
else
  echo "Неизвестный файрвол: $FW"
  exit 31
fi
'''


def host_from_url(url: str) -> str:
    from urllib.parse import urlparse

    raw = (url or '').strip()
    if not raw:
        return ''
    parsed = urlparse(raw if '://' in raw else '//' + raw)
    return (parsed.hostname or '').strip().lower().rstrip('.')


def is_local_host(host: str) -> bool:
    """localhost и частные адреса: панель стоит на том же сервере, что RM-Only."""
    name = (host or '').strip().lower().rstrip('.')
    if not name or name in ('localhost', 'localhost.localdomain'):
        return True
    try:
        addr = ipaddress.ip_address(name)
    except ValueError:
        return False
    return (
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_unspecified
    )


async def resolve_host_ips(host: str) -> list[str]:
    import asyncio
    import socket

    name = (host or '').strip()
    if not name:
        return []
    try:
        literal = ipaddress.ip_address(name)
    except ValueError:
        literal = None
    if literal is not None:
        return [str(literal)]
    try:
        infos = await asyncio.wait_for(
            asyncio.get_running_loop().getaddrinfo(name, None, type=socket.SOCK_STREAM),
            timeout=5,
        )
    except Exception:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for info in infos or []:
        try:
            ip = str(info[4][0]).split('%', 1)[0]
            ipaddress.ip_address(ip)
        except Exception:
            continue
        if ip not in seen:
            seen.add(ip)
            out.append(ip)
    out.sort(key=lambda item: ':' in item)
    return out


async def firewall_peer_addresses() -> dict:
    """IP RM-Only из connect_page_url и IP панели из remnawave_base_url."""
    from app_config import app_conf
    from web_admin.async_db import async_query_db

    await app_conf.load_settings()
    connect = ''
    try:
        row = await async_query_db(
            "SELECT value FROM settings WHERE key = 'connect_page_url'", (), one=True,
        )
        if row and row.get('value'):
            connect = str(row['value']).strip()
    except Exception:
        connect = (app_conf.get('connect_page_url') or '').strip()
    rm_host = host_from_url(connect)
    rm_ips = await resolve_host_ips(rm_host) if rm_host else []

    base = (app_conf.get('remnawave_base_url') or '').strip()
    panel_host = host_from_url(base)
    panel_local = bool(panel_host) and is_local_host(panel_host)
    panel_ips = [] if panel_local or not panel_host else await resolve_host_ips(panel_host)
    return {
        'rm_only': {'host': rm_host, 'ips': rm_ips},
        'remnawave': {
            'host': panel_host,
            'local': panel_local,
            'ips': rm_ips if panel_local else panel_ips,
        },
    }
