"""
Модуль для работы с базой данных устройств пользователей
"""
import asyncio
import aiosqlite
import os
import re
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional

from loguru import logger

from devices.config import DEVICES_DB_PATH

# ─── Write queue ─────────────────────────────────────────────────────────────
# Все записи идут через очередь → один фоновый воркер → нет lock-конкуренции.
_write_queue: asyncio.Queue = asyncio.Queue()
_writer_task: Optional[asyncio.Task] = None


_BATCH_SIZE = 50
_BATCH_TIMEOUT = 2.0  # секунд ожидания первой записи в батче
_CHECKPOINT_EVERY_BATCHES = 30
_REOPEN_EVERY_BATCHES = 100
_IDLE_TIMEOUTS_BEFORE_REOPEN = 15  # ~30 с без записей — checkpoint + новое соединение

# Android BRN-Node присылал один и тот же HWID с разных телефонов.
# Новая версия шлёт свой HWID: пишем его в уже существующую строку
# той же подписки, Android и модели. Другие строки и Remnawave не трогаем.
_BRN_ANDROID_REBIND_SQL = '''
    UPDATE REDACTED_CONFIG_VALUE_access
    SET hwid = ?1
    WHERE id = (
        SELECT s.id
        FROM REDACTED_CONFIG_VALUE_access AS s
        WHERE s.uuid = ?2
          AND LOWER(TRIM(COALESCE(s.os, ''))) = 'android'
          AND LOWER(TRIM(COALESCE(s.model, ''))) = LOWER(TRIM(?3))
          AND TRIM(COALESCE(s.model, '')) != ''
          AND s.hwid != ?1
          AND (
              LOWER(COALESCE(s.user_agent, '')) LIKE '%brn-node%'
              OR LOWER(COALESCE(s.user_agent, '')) LIKE '%brnnode%'
          )
          AND NOT EXISTS (
              SELECT 1 FROM REDACTED_CONFIG_VALUE_access AS x
              WHERE x.uuid = s.uuid AND x.hwid = ?1
          )
          AND NOT EXISTS (
              SELECT 1 FROM device_trash AS t
              WHERE t.uuid = s.uuid AND t.hwid = ?1
          )
        ORDER BY s.access_time DESC
        LIMIT 1
    )
'''


def is_brn_android_client(os_name: str, model: str, user_agent: str, hwid: str) -> bool:
    """Android BRN-Node с непустой моделью и HWID. Android TV сюда не входит."""
    hwid_norm = (hwid or '').strip()
    if not hwid_norm or hwid_norm == '-' or not (model or '').strip():
        return False
    if (os_name or '').strip().lower() != 'android':
        return False
    ua = (user_agent or '').lower()
    return 'brn-node' in ua or 'brnnode' in ua


async def same_brn_android_device(db, uuid: str, os_name: str, model: str, user_agent: str, hwid: str) -> bool:
    """У этой подписки уже есть Android BRN-Node с той же моделью."""
    if not uuid or not is_brn_android_client(os_name, model, user_agent, hwid):
        return False
    cursor = await db.execute(
        '''
        SELECT 1 FROM REDACTED_CONFIG_VALUE_access
        WHERE uuid = ?
          AND LOWER(TRIM(COALESCE(os, ''))) = 'android'
          AND LOWER(TRIM(COALESCE(model, ''))) = LOWER(TRIM(?))
          AND TRIM(COALESCE(model, '')) != ''
          AND (
              LOWER(COALESCE(user_agent, '')) LIKE '%brn-node%'
              OR LOWER(COALESCE(user_agent, '')) LIKE '%brnnode%'
          )
        LIMIT 1
        ''',
        (uuid, model),
    )
    return await cursor.fetchone() is not None


_HAPP_VERSION_RE = re.compile(r'(?i)happ[/ :]+v?(\d+(?:\.\d+){0,3})')


def happ_version_tuple(user_agent: str) -> tuple[int, ...] | None:
    match = _HAPP_VERSION_RE.search(user_agent or '')
    if not match:
        return None
    try:
        return tuple(int(part) for part in match.group(1).split('.'))
    except ValueError:
        return None


def _version_is_newer(new: tuple[int, ...], old: tuple[int, ...]) -> bool:
    width = max(len(new), len(old))
    left = new + (0,) * (width - len(new))
    right = old + (0,) * (width - len(old))
    return left > right


def is_happ_ios_client(os_name: str, model: str, os_version: str, user_agent: str, hwid: str) -> bool:
    """iOS Happ с моделью, версией iOS, версией приложения и HWID."""
    hwid_norm = (hwid or '').strip()
    if not hwid_norm or hwid_norm == '-' or not (model or '').strip() or not (os_version or '').strip():
        return False
    if not (os_name or '').strip().lower().startswith('ios'):
        return False
    if 'happ' not in (user_agent or '').lower():
        return False
    return happ_version_tuple(user_agent) is not None


async def _happ_ios_rebind_target(db, record: dict) -> int | None:
    """id строки, которую можно перезаписать, либо None."""
    hwid = (record.get('hwid') or '').strip()
    model = record.get('model') or ''
    os_version = record.get('os_version') or ''
    user_agent = record.get('user_agent') or ''
    if not is_happ_ios_client(record.get('os') or '', model, os_version, user_agent, hwid):
        return None
    new_version = happ_version_tuple(user_agent)
    if new_version is None:
        return None
    cursor = await db.execute(
        '''
        SELECT id, hwid, user_agent
        FROM REDACTED_CONFIG_VALUE_access
        WHERE uuid = ?
          AND LOWER(TRIM(COALESCE(os, ''))) LIKE 'ios%'
          AND LOWER(TRIM(COALESCE(model, ''))) = LOWER(TRIM(?))
          AND TRIM(COALESCE(model, '')) != ''
          AND LOWER(TRIM(COALESCE(os_version, ''))) = LOWER(TRIM(?))
          AND TRIM(COALESCE(os_version, '')) != ''
          AND hwid IS NOT NULL AND TRIM(hwid) != '' AND hwid != '-'
        ''',
        (record.get('uuid') or '', model, os_version),
    )
    rows = await cursor.fetchall()
    if len(rows) != 1:
        return None
    row_id, old_hwid, old_ua = rows[0][0], (rows[0][1] or '').strip(), rows[0][2] or ''
    if old_hwid == hwid or 'happ' not in old_ua.lower():
        return None
    old_version = happ_version_tuple(old_ua)
    if old_version is None or not _version_is_newer(new_version, old_version):
        return None
    return int(row_id)


async def same_happ_ios_device(db, uuid: str, os_name: str, model: str, os_version: str, user_agent: str, hwid: str) -> bool:
    """Новый HWID — то же устройство Happ iOS, слот лимита заново не занимается."""
    return await _happ_ios_rebind_target(db, {
        'uuid': uuid,
        'os': os_name,
        'model': model,
        'os_version': os_version,
        'user_agent': user_agent,
        'hwid': hwid,
    }) is not None


async def rebind_happ_ios_hwid(db, record: dict) -> bool:
    """Новый Happ на том же iPhone: перезаписать HWID и User-Agent старой строки.

    Только если версия приложения выше и на подписке ровно одно устройство
    с этой моделью и версией iOS. Два таких устройства не трогаем.
    """
    hwid = (record.get('hwid') or '').strip()
    user_agent = record.get('user_agent') or ''
    model = record.get('model') or ''
    row_id = await _happ_ios_rebind_target(db, record)
    if row_id is None:
        return False
    cursor = await db.execute(
        '''
        UPDATE REDACTED_CONFIG_VALUE_access
        SET hwid = ?1, user_agent = ?2
        WHERE id = ?3
          AND NOT EXISTS (
              SELECT 1 FROM REDACTED_CONFIG_VALUE_access AS x
              WHERE x.uuid = REDACTED_CONFIG_VALUE_access.uuid AND x.hwid = ?1 AND x.id != REDACTED_CONFIG_VALUE_access.id
          )
          AND NOT EXISTS (
              SELECT 1 FROM device_trash AS t
              WHERE t.uuid = REDACTED_CONFIG_VALUE_access.uuid AND t.hwid = ?1
          )
        ''',
        (hwid, user_agent, row_id),
    )
    if cursor.rowcount and cursor.rowcount > 0:
        logger.info(
            f"[DEVICES] Happ iOS: HWID перезаписан uuid={record.get('uuid')} "
            f"model={model.strip()[:40]!r} hwid={hwid[:8]}..."
        )
        return True
    return False


async def rebind_brn_android_hwid(db, record: dict) -> bool:
    """Подменяет HWID в строке того же телефона. True — строка обновлена."""
    hwid = (record.get('hwid') or '').strip()
    model = record.get('model') or ''
    if not is_brn_android_client(record.get('os') or '', model, record.get('user_agent') or '', hwid):
        return False
    cursor = await db.execute(
        _BRN_ANDROID_REBIND_SQL,
        (hwid, record.get('uuid') or '', model),
    )
    if cursor.rowcount and cursor.rowcount > 0:
        logger.info(
            f"[DEVICES] BRN Android: HWID перезаписан uuid={record.get('uuid')} "
            f"model={model.strip()[:40]!r} hwid={hwid[:8]}..."
        )
        return True
    return False


async def _wal_checkpoint(db, *, truncate: bool = False) -> None:
    """Сброс WAL в devices.db. TRUNCATE обрезает -wal; PASSIVE не блокирует читателей."""
    mode = "TRUNCATE" if truncate else "PASSIVE"
    try:
        await db.execute(f"PRAGMA wal_checkpoint({mode})")
    except Exception as e:
        logger.debug(f"[DEVICES] wal_checkpoint({mode}): {e}")


async def _writer_worker():
    """Фоновый воркер: батчинг записей из очереди → один INSERT/UPDATE на пачку."""
    logger.info("[DEVICES] Write worker запущен (batch mode)")
    _SQL = '''
        INSERT INTO REDACTED_CONFIG_VALUE_access
            (uuid, ip_address, hwid, os, os_version, model, user_agent,
             access_time, method, path, status_code, response_size, access_count)
        SELECT ?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11, ?12, 1
        WHERE ?3 = '' OR NOT EXISTS (
            SELECT 1 FROM device_trash t WHERE t.uuid = ?1 AND t.hwid = ?3
        )
        ON CONFLICT(uuid, hwid) DO UPDATE SET
            ip_address    = excluded.ip_address,
            os            = excluded.os,
            os_version    = excluded.os_version,
            model         = excluded.model,
            user_agent    = excluded.user_agent,
            access_time   = excluded.access_time,
            status_code   = excluded.status_code,
            response_size = excluded.response_size,
            access_count  = REDACTED_CONFIG_VALUE_access.access_count + 1
    '''

    while True:
        async with get_db_connection(read_only=False) as db:
            batches_since_open = 0
            idle_timeouts = 0
            stop_worker = False
            reopen = False
            while True:
                batch: list = []
                try:
                    record = await asyncio.wait_for(_write_queue.get(), timeout=_BATCH_TIMEOUT)
                except asyncio.TimeoutError:
                    idle_timeouts += 1
                    if idle_timeouts >= _IDLE_TIMEOUTS_BEFORE_REOPEN:
                        await _wal_checkpoint(db, truncate=True)
                        reopen = True
                        break
                    continue

                idle_timeouts = 0

                if record is None:
                    _write_queue.task_done()
                    stop_worker = True
                    break

                batch.append(record)

                while len(batch) < _BATCH_SIZE:
                    try:
                        nxt = _write_queue.get_nowait()
                        if nxt is None:
                            batch.append(None)
                            break
                        batch.append(nxt)
                    except asyncio.QueueEmpty:
                        break

                stop_after = False
                real_records = []
                for item in batch:
                    if item is None:
                        stop_after = True
                        _write_queue.task_done()
                    else:
                        real_records.append(item)

                if real_records:
                    params = [
                        (
                            r['uuid'], r['ip_address'], r['hwid'],
                            r['os'], r['os_version'], r['model'],
                            r['user_agent'], r['access_time'],
                            r['method'], r['path'],
                            r['status_code'], r['response_size'],
                        )
                        for r in real_records
                    ]
                    try:
                        if any(
                            is_brn_android_client(
                                r.get('os') or '', r.get('model') or '',
                                r.get('user_agent') or '', r.get('hwid') or '',
                            )
                            or r.get('happ_ios_rebind')
                            for r in real_records
                        ):
                            # По одной: сначала подмена HWID той же модели, потом INSERT.
                            # Иначе общий executemany вставил бы вторую строку.
                            for record, rec_params in zip(real_records, params):
                                await rebind_brn_android_hwid(db, record)
                                if record.get('happ_ios_rebind'):
                                    await rebind_happ_ios_hwid(db, record)
                                await db.execute(_SQL, rec_params)
                            await db.commit()
                        else:
                            await db.executemany(_SQL, params)
                            await db.commit()
                        logger.debug(f"[DEVICES] Батч записан: {len(real_records)} записей")
                        for _ in real_records:
                            _write_queue.task_done()
                    except Exception as batch_err:
                        logger.warning(f"[DEVICES] Ошибка батч-записи ({len(real_records)} записей): {batch_err} — пробуем по одной")
                        try:
                            await db.rollback()
                        except Exception:
                            pass
                        saved = 0
                        for record, rec_params in zip(real_records, params):
                            try:
                                await rebind_brn_android_hwid(db, record)
                                if record.get('happ_ios_rebind'):
                                    await rebind_happ_ios_hwid(db, record)
                                await db.execute(_SQL, rec_params)
                                await db.commit()
                                saved += 1
                            except Exception as single_err:
                                logger.error(f"[DEVICES] Не удалось записать строку uuid={rec_params[0]}: {single_err}")
                                try:
                                    await db.rollback()
                                except Exception:
                                    pass
                            finally:
                                _write_queue.task_done()
                        if saved:
                            logger.info(f"[DEVICES] Fallback: сохранено {saved}/{len(real_records)} записей")

                    batches_since_open += 1
                    await _wal_checkpoint(
                        db,
                        truncate=(batches_since_open % _CHECKPOINT_EVERY_BATCHES == 0),
                    )
                    if batches_since_open >= _REOPEN_EVERY_BATCHES:
                        reopen = True

                if stop_after:
                    stop_worker = True
                    break
                if reopen:
                    break

            if stop_worker:
                await _wal_checkpoint(db, truncate=True)
                break
            if reopen:
                await _wal_checkpoint(db, truncate=True)


def _classify_user_agent(user_agent: str) -> str:
    """Классифицирует User-Agent → читаемое название приложения для статистики."""
    if not user_agent or not user_agent.strip():
        return 'Неизвестно'
    ua = user_agent.lower()
    browsers = ('mozilla', 'chrome', 'safari', 'firefox', 'edge', 'opera', 'yandex', 'brave', 'vivaldi')
    for b in browsers:
        if b in ua:
            return 'Браузер'
    # Порядок важен: более специфичные — первее
    _MAP = (
        ('happ',          'Happ'),
        ('brn-node',      'BRN-NODE'),
        ('brnnode',       'BRN-NODE'),
        ('tutnet',        'TutNet'),
        ('titan',         'Titan'),
        ('v2raytun',      'V2RayTun'),
        ('hiddifynext',   'Hiddify Next'),
        ('hiddify',       'Hiddify'),
        ('streisand',     'Streisand'),
        ('v2box',         'V2Box'),
        ('incy',          'Incy'),
        ('foxray',        'FoxRay'),
        # Remnawave community forks
        ('koalaclash',    'Koala Clash'),
        ('koala-clash',   'Koala Clash'),
        ('koala',         'Koala Clash'),
        ('flclashx',      'FlClashX'),
        ('flclash',       'FlClashX'),
        ('prizrak',       'Prizrak-Box'),
        ('pandora-box',   'Prizrak-Box'),
        ('pandorabox',    'Prizrak-Box'),
        ('throne',        'Throne'),
        ('passwall',      'Passwall'),
        ('clashmi',       'Clash Mi'),
        ('clash-mi',      'Clash Mi'),
        ('karing',        'Karing'),
        # Go-based клиенты (UA = Go-http-client/x.x)
        # определяем их по OS/model, здесь ловим общий паттерн Go
        ('go-http-client', 'Go-клиент (Sing-box / Clash)'),
        # Широко известные
        ('shadowrocket',  'Shadowrocket'),
        ('quantumult',    'Quantumult X'),
        ('surge',         'Surge'),
        ('v2rayng',       'v2rayNG'),
        ('sing-box',      'Sing-box'),
        ('singbox',       'Sing-box'),
        ('clashmeta',     'Clash Meta'),
        ('clash.meta',    'Clash Meta'),
        ('clash',         'Clash'),
        ('nekoray',       'NekoRay'),
        ('matsuri',       'Matsuri'),
        ('shadowsocks',   'Shadowsocks'),
        ('outline',       'Outline'),
        ('psiphon',       'Psiphon'),
        ('trojan',        'Trojan'),
        ('v2fly',         'V2Fly'),
        ('xray',          'Xray'),
        ('v2ray',         'V2Ray'),
    )
    for keyword, name in _MAP:
        if keyword in ua:
            return name
    return 'Другие'


def normalize_os_name(raw: str | None) -> str:
    """Единая группа ОС для статистики (Windows 10/11/windows → Windows и т.д.)."""
    s = (raw or '').strip()
    if not s or s in ('—', '-'):
        return 'Неизвестно'
    lower = s.lower()

    if lower.startswith('windows'):
        return 'Windows'
    if lower.startswith('macos') or lower in ('mac os', 'mac os x', 'osx', 'os x'):
        return 'macOS'
    if 'android tv' in lower or lower.replace(' ', '') == 'androidtv':
        return 'AndroidTV'
    if lower.startswith('android'):
        return 'Android'
    if lower.startswith('ipados'):
        return 'iPadOS'
    if lower.startswith('ios'):
        return 'iOS'
    if lower.startswith('linux'):
        return 'Linux'
    if lower.startswith('chrome os') or lower.replace(' ', '') == 'chromeos':
        return 'Chrome OS'
    if lower.startswith('tvos'):
        return 'tvOS'
    if lower in ('unknown', 'неизвестно', 'other', 'n/a', 'na'):
        return 'Неизвестно'

    return s


_VERSION_APPS = (
    ('Happ', 'Happ'),
    ('Incy', 'INCY'),
    ('BRN-NODE', 'BRN-Node'),
    ('Titan', 'Titan'),
)
_VERSION_APP_RE = re.compile(r'(?i)(happ|incy|brn-?node|titan)[/ :]+v?(\d+(?:\.\d+){0,3})')
_NO_VERSION = 'Без версии'


def _ua_app_version(user_agent: str) -> str:
    m = _VERSION_APP_RE.search(user_agent or '')
    return m.group(2) if m else _NO_VERSION


def _version_sort_key(version: str) -> tuple:
    if version == _NO_VERSION:
        return (0, ())
    return (1, tuple(int(p) for p in version.split('.')))


def _build_app_versions(rows) -> list:
    """Версии Happ / INCY / BRN-Node / Titan с разбивкой по ОС."""
    labels = dict(_VERSION_APPS)
    buckets: dict[str, dict[str, dict[str, int]]] = {key: {} for key, _ in _VERSION_APPS}
    for row in rows:
        ua = row['user_agent'] or ''
        app = _classify_user_agent(ua)
        if app not in buckets:
            continue
        cnt = int(row['cnt'] or 0)
        platforms = buckets[app].setdefault(_ua_app_version(ua), {})
        os_name = normalize_os_name(row['os_raw'])
        platforms[os_name] = platforms.get(os_name, 0) + cnt

    out = []
    for key, label in _VERSION_APPS:
        versions = []
        for version, platforms in buckets[key].items():
            versions.append({
                'version': version,
                'count': sum(platforms.values()),
                'platforms': sorted(
                    [{'name': n, 'count': c} for n, c in platforms.items()],
                    key=lambda x: x['count'],
                    reverse=True,
                ),
            })
        versions.sort(key=lambda v: _version_sort_key(v['version']), reverse=True)
        out.append({
            'app': label,
            'total': sum(v['count'] for v in versions),
            'versions': versions,
        })
    return out


async def get_device_stats() -> dict:
    """Статистика устройств по ОС и приложениям (только VPN-клиенты, уникальные hwid)."""
    async with get_db_connection(read_only=True) as db:
        db.row_factory = aiosqlite.Row

        # ОС-статистика: группируем по нормализованному имени ОС
        cursor = await db.execute("""
            SELECT
                CASE WHEN os IS NULL OR os = '' THEN '' ELSE os END AS os_raw,
                COUNT(*) AS cnt
            FROM REDACTED_CONFIG_VALUE_access
            GROUP BY os_raw
        """)
        os_rows = await cursor.fetchall()

        # Приложения: все записи, группируем по user_agent, классифицируем в Python
        cursor = await db.execute("""
            SELECT user_agent, COUNT(*) AS cnt
            FROM REDACTED_CONFIG_VALUE_access
            GROUP BY user_agent
        """)
        ua_rows = await cursor.fetchall()

        cursor = await db.execute("""
            SELECT
                user_agent,
                CASE WHEN os IS NULL OR os = '' THEN '' ELSE os END AS os_raw,
                COUNT(*) AS cnt
            FROM REDACTED_CONFIG_VALUE_access
            WHERE LOWER(COALESCE(user_agent, '')) LIKE '%happ%'
               OR LOWER(COALESCE(user_agent, '')) LIKE '%incy%'
               OR LOWER(COALESCE(user_agent, '')) LIKE '%brn%node%'
               OR LOWER(COALESCE(user_agent, '')) LIKE '%titan%'
            GROUP BY user_agent, os_raw
        """)
        version_rows = await cursor.fetchall()

        # Общая сводка
        cursor = await db.execute("""
            SELECT
                COUNT(*) AS total_records,
                COUNT(DISTINCT uuid) AS total_users,
                COUNT(CASE WHEN hwid != '' THEN hwid END) AS total_hwids
            FROM REDACTED_CONFIG_VALUE_access
        """)
        total_row = await cursor.fetchone()

    os_counts: dict[str, int] = {}
    for row in os_rows:
        name = normalize_os_name(row['os_raw'])
        os_counts[name] = os_counts.get(name, 0) + int(row['cnt'] or 0)
    os_stats = sorted(
        [{'name': k, 'count': v} for k, v in os_counts.items()],
        key=lambda x: x['count'],
        reverse=True,
    )

    app_counts: dict[str, int] = {}
    for row in ua_rows:
        app_name = _classify_user_agent(row['user_agent'] or '')
        app_counts[app_name] = app_counts.get(app_name, 0) + row['cnt']
    app_stats = sorted(
        [{'name': k, 'count': v} for k, v in app_counts.items()],
        key=lambda x: x['count'],
        reverse=True,
    )

    return {
        'os_stats': os_stats,
        'app_stats': app_stats,
        'app_versions': _build_app_versions(version_rows),
        'total_records': total_row['total_records'] if total_row else 0,
        'total_users':   total_row['total_users']   if total_row else 0,
        'total_hwids':   total_row['total_hwids']   if total_row else 0,
    }


def _new_vpn_device_hwid_clause() -> str:
    """Устройство с реальным HWID (как в списках клиента)."""
    return """
        TRIM(COALESCE(hwid, '')) != ''
        AND LOWER(TRIM(hwid)) != '-'
    """


def _first_seen_on_utc_today_clause() -> str:
    """
    День первой записи устройства в таблице (created_at), календарный UTC.
    Не использовать access_time — он обновляется при каждом обращении к подписке.
    """
    return """
        COALESCE(TRIM(created_at), '') != ''
        AND date(created_at) = date('now', 'utc')
    """


async def count_new_vpn_devices_first_seen_today() -> int:
    """Сколько новых (первый INSERT) VPN-устройств с HWID за текущие сутки UTC."""
    vpn_filter = _get_vpn_user_agents_sql_filter()
    hwid_clause = _new_vpn_device_hwid_clause()
    date_clause = _first_seen_on_utc_today_clause()
    sql = f'''
        SELECT COUNT(*) AS cnt
        FROM REDACTED_CONFIG_VALUE_access
        WHERE {hwid_clause}
          AND {date_clause}
          {vpn_filter}
    '''
    async with get_db_connection(read_only=True) as db:
        cursor = await db.execute(sql)
        row = await cursor.fetchone()
        return int(row[0]) if row and row[0] is not None else 0


async def get_new_vpn_devices_first_seen_today_paginated(
    page: int = 1,
    per_page: int = 20,
) -> Dict:
    """
    Новые устройства за сегодня (UTC): первая запись uuid+hwid с фильтром VPN-клиентов.
    Сортировка: самые свежие первые по времени первого появления.
    """
    page = max(1, page)
    per_page = max(1, min(per_page, 100))
    offset = (page - 1) * per_page
    vpn_filter = _get_vpn_user_agents_sql_filter()
    hwid_clause = _new_vpn_device_hwid_clause()
    date_clause = _first_seen_on_utc_today_clause()

    base_where = f'''
        WHERE {hwid_clause}
          AND {date_clause}
          {vpn_filter}
    '''

    async with get_db_connection(read_only=True) as db:
        db.row_factory = aiosqlite.Row

        cur_total = await db.execute(
            f'SELECT COUNT(*) FROM REDACTED_CONFIG_VALUE_access {base_where}',
        )
        total_row = await cur_total.fetchone()
        total = int(total_row[0]) if total_row and total_row[0] is not None else 0

        cur = await db.execute(f'''
            SELECT uuid, hwid, os, os_version, model, user_agent, ip_address,
                   access_time, created_at, access_count
            FROM REDACTED_CONFIG_VALUE_access
            {base_where}
            ORDER BY datetime(created_at) DESC
            LIMIT ? OFFSET ?
        ''', (per_page, offset))
        rows = await cur.fetchall()

    items = []
    for row in rows:
        hwid_val = (row['hwid'] or '').strip()
        if hwid_val == '-':
            hwid_val = ''
        first_ts = row['created_at'] or ''
        items.append({
            'uuid': row['uuid'] or '',
            'hwid': hwid_val,
            'os': row['os'] or '',
            'os_version': row['os_version'] or '',
            'model': row['model'] or '',
            'user_agent': row['user_agent'] or '',
            'ip_address': row['ip_address'] or '',
            'access_time': row['access_time'] or '',
            'created_at': row['created_at'] or '',
            'first_seen_raw': first_ts,
            'access_count': row['access_count'] or 1,
        })

    pages = max(1, (total + per_page - 1) // per_page)
    return {
        'items': items,
        'total': total,
        'page': page,
        'per_page': per_page,
        'pages': pages,
    }


def _parse_access_time_utc(value: str | None) -> datetime | None:
    if not value or not str(value).strip():
        return None
    try:
        s = str(value).replace('Z', '+00:00')
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def _subscription_stale_cutoff(*, stale_hours: int) -> datetime:
    return datetime.now(timezone.utc) - timedelta(hours=max(1, int(stale_hours)))


def _is_subscription_access_stale(last_access: str | None, *, stale_hours: int) -> bool:
    dt = _parse_access_time_utc(last_access)
    if dt is None:
        return True
    return dt < _subscription_stale_cutoff(stale_hours=stale_hours)


async def _get_active_subscription_users() -> List[Dict]:
    """Активные подписки из vpn_bot.db (не истекли, не заблокированы, есть UUID)."""
    import db_helpers
    return await db_helpers.get_active_subscription_users(require_uuid=True)


async def get_max_vpn_subscription_access_by_uuid() -> Dict[str, str]:
    """Последнее обращение VPN-клиента к подписке по uuid."""
    vpn_filter = _get_vpn_user_agents_sql_filter()
    async with get_db_connection(read_only=True) as db:
        cursor = await db.execute(f'''
            SELECT uuid, MAX(access_time) AS last_access
            FROM REDACTED_CONFIG_VALUE_access
            WHERE TRIM(COALESCE(uuid, '')) != ''
              {vpn_filter}
            GROUP BY uuid
        ''')
        rows = await cursor.fetchall()
    return {
        str(row[0]): str(row[1])
        for row in rows
        if row[0] and row[1]
    }


async def count_stale_active_subscription_users(*, stale_hours: int = 24) -> Dict:
    """
    Активные клиенты, не обновлявшие подписку дольше stale_hours (VPN-обращения).
    Без записей в REDACTED_CONFIG_VALUE_access считаются «не обновляли».
    """
    active = await _get_active_subscription_users()
    last_map = await get_max_vpn_subscription_access_by_uuid()
    stale = sum(
        1 for u in active
        if _is_subscription_access_stale(last_map.get(u['uuid']), stale_hours=stale_hours)
    )
    return {
        'active_REDACTED_CONFIG_VALUE_users': len(active),
        'stale_REDACTED_CONFIG_VALUE_users': stale,
        'stale_hours': int(stale_hours),
    }


async def get_stale_active_subscription_users_paginated(
    *,
    page: int = 1,
    per_page: int = 20,
    stale_hours: int = 24,
) -> Dict:
    """Список активных клиентов без обновления подписки > stale_hours."""
    page = max(1, page)
    per_page = max(1, min(per_page, 100))
    active = await _get_active_subscription_users()
    last_map = await get_max_vpn_subscription_access_by_uuid()

    stale_rows: List[Dict] = []
    for u in active:
        last_raw = last_map.get(u['uuid']) or ''
        if not _is_subscription_access_stale(last_raw or None, stale_hours=stale_hours):
            continue
        stale_rows.append({
            **u,
            'last_access_raw': last_raw,
            'never_accessed': not bool(last_raw),
        })

    stale_rows.sort(
        key=lambda row: (
            0 if row['never_accessed'] else 1,
            row['last_access_raw'] or '',
        ),
    )

    total = len(stale_rows)
    offset = (page - 1) * per_page
    items = stale_rows[offset:offset + per_page]
    pages = max(1, (total + per_page - 1) // per_page)
    return {
        'items': items,
        'total': total,
        'page': page,
        'per_page': per_page,
        'pages': pages,
        'stale_hours': int(stale_hours),
        'active_REDACTED_CONFIG_VALUE_users': len(active),
    }


def classify_subscription_user_agent(user_agent: str) -> str:
    """Публичная обёртка для подписок к классификатору приложений."""
    return _classify_user_agent(user_agent or '')


def _is_vpn_client_user_agent(user_agent: str) -> bool:
    """Проверяет, является ли User-Agent VPN-клиентом (исключает браузеры)"""
    if not user_agent or user_agent == '':
        return False

    ua = user_agent.lower()
    vpn_clients = [
        'happ', 'brn-node', 'brnnode', 'titan', 'tutnet', 'v2raytun', 'v2ray', 'hiddify', 'hiddifynext',
        'clash', 'clashmeta', 'shadowrocket', 'quantumult', 'surge',
        'v2rayng', 'sing-box', 'singbox', 'v2fly', 'xray', 'trojan',
        'shadowsocks',
    ]
    browsers = [
        'mozilla', 'chrome', 'safari', 'firefox', 'edge',
        'opera', 'yandex', 'brave', 'vivaldi',
    ]
    for b in browsers:
        if b in ua:
            return False
    for c in vpn_clients:
        if c in ua:
            return True
    return True


def _subscription_requests_visibility_sql() -> str:
    """Подзапрос для списка «Запросы подписки»: всё, кроме браузеров и Telegram (логика как subpage/run.py is_browser)."""
    return """
        AND NOT (
            LOWER(COALESCE(user_agent, '')) LIKE '%telegram%'
        )
        AND NOT (
            (
                (
                    LOWER(COALESCE(user_agent,'')) LIKE '%mozilla%'
                    OR LOWER(COALESCE(user_agent,'')) LIKE '%chrome%'
                    OR LOWER(COALESCE(user_agent,'')) LIKE '%safari%'
                    OR LOWER(COALESCE(user_agent,'')) LIKE '%firefox%'
                    OR LOWER(COALESCE(user_agent,'')) LIKE '%edge%'
                    OR LOWER(COALESCE(user_agent,'')) LIKE '%opera%'
                    OR LOWER(COALESCE(user_agent,'')) LIKE '%msie%'
                    OR LOWER(COALESCE(user_agent,'')) LIKE '%yabrowser%'
                    OR LOWER(COALESCE(user_agent,'')) LIKE '%ya-browser%'
                )
                AND NOT (
                    LOWER(COALESCE(user_agent,'')) LIKE '%clash%'
                    OR LOWER(COALESCE(user_agent,'')) LIKE '%v2ray%'
                    OR LOWER(COALESCE(user_agent,'')) LIKE '%v2raytun%'
                    OR LOWER(COALESCE(user_agent,'')) LIKE '%v2rayn%'
                    OR LOWER(COALESCE(user_agent,'')) LIKE '%v2rayng%'
                    OR LOWER(COALESCE(user_agent,'')) LIKE '%v2box%'
                    OR LOWER(COALESCE(user_agent,'')) LIKE '%sing-box%'
                    OR LOWER(COALESCE(user_agent,'')) LIKE '%singbox%'
                    OR                     LOWER(COALESCE(user_agent,'')) LIKE '%shadowrocket%'
                    OR LOWER(COALESCE(user_agent,'')) LIKE '%happ%'
                    OR LOWER(COALESCE(user_agent,'')) LIKE '%brn-node%'
                    OR LOWER(COALESCE(user_agent,'')) LIKE '%brnnode%'
                    OR LOWER(COALESCE(user_agent,'')) LIKE '%incy%'
                    OR LOWER(COALESCE(user_agent,'')) LIKE '%titan%'
                    OR LOWER(COALESCE(user_agent,'')) LIKE '%tutnet%'
                    OR LOWER(COALESCE(user_agent,'')) LIKE '%hiddify%'
                    OR LOWER(COALESCE(user_agent,'')) LIKE '%shadowsocks%'
                    OR LOWER(COALESCE(user_agent,'')) LIKE '%nekoray%'
                    OR LOWER(COALESCE(user_agent,'')) LIKE '%nekobox%'
                    OR LOWER(COALESCE(user_agent,'')) LIKE '%mihomo%'
                    OR LOWER(COALESCE(user_agent,'')) LIKE '%clash-verge%'
                    OR LOWER(COALESCE(user_agent,'')) LIKE '%clash-meta%'
                )
            )
        )
    """


def _get_vpn_user_agents_sql_filter() -> str:
    """SQL-условие для фильтрации только VPN-клиентов"""
    return """
        AND (
            NOT (
                LOWER(user_agent) LIKE '%mozilla%'
                OR LOWER(user_agent) LIKE '%chrome%'
                OR LOWER(user_agent) LIKE '%safari%'
                OR LOWER(user_agent) LIKE '%firefox%'
                OR LOWER(user_agent) LIKE '%edge%'
                OR LOWER(user_agent) LIKE '%opera%'
                OR LOWER(user_agent) LIKE '%yandex%'
                OR LOWER(user_agent) LIKE '%brave%'
                OR LOWER(user_agent) LIKE '%vivaldi%'
                OR LOWER(user_agent) LIKE '%webkit%'
            )
            AND NOT (
                LOWER(user_agent) LIKE '%telegrambot%'
                OR LOWER(user_agent) LIKE '%twitterbot%'
                OR LOWER(user_agent) LIKE '%bot%'
                OR LOWER(user_agent) LIKE '%crawler%'
                OR LOWER(user_agent) LIKE '%spider%'
                OR LOWER(user_agent) LIKE '%scraper%'
            )
            AND (
                LOWER(user_agent) LIKE '%happ%'
                OR LOWER(user_agent) LIKE '%brn-node%'
                OR LOWER(user_agent) LIKE '%brnnode%'
                OR LOWER(user_agent) LIKE '%titan%'
                OR LOWER(user_agent) LIKE '%tutnet%'
                OR LOWER(user_agent) LIKE '%v2raytun%'
                OR LOWER(user_agent) LIKE '%v2ray%'
                OR LOWER(user_agent) LIKE '%hiddify%'
                OR LOWER(user_agent) LIKE '%hiddifynext%'
                OR LOWER(user_agent) LIKE '%clash%'
                OR LOWER(user_agent) LIKE '%clashmeta%'
                OR LOWER(user_agent) LIKE '%shadowrocket%'
                OR LOWER(user_agent) LIKE '%quantumult%'
                OR LOWER(user_agent) LIKE '%surge%'
                OR LOWER(user_agent) LIKE '%v2rayng%'
                OR LOWER(user_agent) LIKE '%sing-box%'
                OR LOWER(user_agent) LIKE '%singbox%'
                OR LOWER(user_agent) LIKE '%v2fly%'
                OR LOWER(user_agent) LIKE '%xray%'
                OR LOWER(user_agent) LIKE '%trojan%'
                OR LOWER(user_agent) LIKE '%shadowsocks%'
                OR (user_agent IS NULL AND hwid IS NOT NULL AND hwid != '' AND LENGTH(hwid) > 0)
                OR (user_agent = '' AND hwid IS NOT NULL AND hwid != '' AND LENGTH(hwid) > 0)
            )
        )
    """


@asynccontextmanager
async def get_db_connection(read_only: bool = False):
    """Контекстный менеджер подключения к devices.db.

    WAL включаем и для чтения — иначе read-only иногда не видит свежие
    записи из -wal (Windows, копирование только devices.db без -wal/-shm).
    """
    if not read_only:
        os.makedirs(os.path.dirname(DEVICES_DB_PATH) or '.', exist_ok=True)

    conn = await aiosqlite.connect(DEVICES_DB_PATH, timeout=30)

    try:
        await conn.execute("PRAGMA busy_timeout=30000;")
        await conn.execute("PRAGMA journal_mode=WAL;")
        if not read_only:
            await conn.execute("PRAGMA synchronous=NORMAL;")
            await conn.execute("PRAGMA foreign_keys=ON;")
            await conn.execute("PRAGMA wal_autocheckpoint=1000;")
        yield conn
    finally:
        try:
            await conn.close()
        except Exception as e:
            logger.debug(f"Ошибка закрытия соединения: {e}")
        if hasattr(conn, '_connection') and conn._connection:
            try:
                conn._connection.close()
            except Exception:
                pass
        await asyncio.sleep(0.01)


async def init_database(*, start_writer: bool = False):
    """Инициализация схемы devices.db.

    Write-воркер (очередь insert_access_record) запускать только в xuiweb:
    вечное соединение в админке не даёт обрезать devices.db-wal.
    """
    global _writer_task

    async with get_db_connection() as db:
        # Основная таблица — одна строка на устройство (uuid+hwid уникальны)
        await db.execute('''
            CREATE TABLE IF NOT EXISTS REDACTED_CONFIG_VALUE_access (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                uuid TEXT NOT NULL,
                ip_address TEXT NOT NULL,
                hwid TEXT NOT NULL DEFAULT '',
                os TEXT,
                os_version TEXT,
                model TEXT,
                user_agent TEXT,
                access_time TEXT NOT NULL,
                method TEXT,
                path TEXT,
                status_code INTEGER,
                response_size INTEGER,
                access_count INTEGER NOT NULL DEFAULT 1,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(uuid, hwid)
            )
        ''')
        # Миграция: добавить access_count если таблица уже существует без неё
        try:
            await db.execute('ALTER TABLE REDACTED_CONFIG_VALUE_access ADD COLUMN access_count INTEGER NOT NULL DEFAULT 1')
        except Exception:
            pass
        # Миграция: created_at для старых БД (без столбца или с пустым значением)
        try:
            await db.execute(
                'ALTER TABLE REDACTED_CONFIG_VALUE_access ADD COLUMN created_at TEXT DEFAULT CURRENT_TIMESTAMP'
            )
        except Exception:
            pass
        # Миграция: пользовательское имя устройства (задаётся клиентом из бота)
        try:
            await db.execute('ALTER TABLE REDACTED_CONFIG_VALUE_access ADD COLUMN custom_name TEXT')
        except Exception:
            pass
        # Одноразово заполняем пустой created_at текущим access_time — дальше он не меняется при UPSERT.
        # Иначе отчёт «новые за сегодня» ошибочно опирался бы на последнее обновление подписки.
        await db.execute('''
            UPDATE REDACTED_CONFIG_VALUE_access
            SET created_at = access_time
            WHERE COALESCE(TRIM(created_at), '') = ''
        ''')
        await db.execute('CREATE INDEX IF NOT EXISTS idx_uuid ON REDACTED_CONFIG_VALUE_access(uuid)')
        await db.execute('CREATE INDEX IF NOT EXISTS idx_access_time ON REDACTED_CONFIG_VALUE_access(access_time)')
        await db.execute('CREATE INDEX IF NOT EXISTS idx_hwid ON REDACTED_CONFIG_VALUE_access(hwid)')
        await db.execute('CREATE INDEX IF NOT EXISTS idx_uuid_hwid ON REDACTED_CONFIG_VALUE_access(uuid, hwid)')
        await db.execute(
            'CREATE INDEX IF NOT EXISTS idx_REDACTED_CONFIG_VALUE_access_created_at ON REDACTED_CONFIG_VALUE_access(created_at)'
        )
        await db.execute('''
            CREATE TABLE IF NOT EXISTS hwid_blocklist (
                hwid TEXT PRIMARY KEY,
                reason TEXT,
                blocked_by TEXT,
                blocked_at TEXT NOT NULL,
                is_active INTEGER NOT NULL DEFAULT 1,
                accounts_json TEXT
            )
        ''')
        await db.execute('''
            CREATE TABLE IF NOT EXISTS hwid_blocklist_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                hwid TEXT NOT NULL,
                action TEXT NOT NULL,
                reason TEXT,
                actor TEXT,
                created_at TEXT NOT NULL,
                accounts_json TEXT
            )
        ''')
        for _col_sql in (
            'ALTER TABLE hwid_blocklist ADD COLUMN accounts_json TEXT',
            'ALTER TABLE hwid_blocklist_log ADD COLUMN accounts_json TEXT',
        ):
            try:
                await db.execute(_col_sql)
            except Exception:
                pass
        await db.execute(
            'CREATE INDEX IF NOT EXISTS idx_hwid_blocklist_active ON hwid_blocklist(is_active)'
        )
        await db.execute(
            'CREATE INDEX IF NOT EXISTS idx_hwid_blocklist_log_hwid ON hwid_blocklist_log(hwid)'
        )
        await db.execute(
            'CREATE INDEX IF NOT EXISTS idx_hwid_blocklist_log_created ON hwid_blocklist_log(created_at DESC)'
        )
        # Корзина устройств: удалённые клиентом (uuid+hwid) не регистрируются заново
        await db.execute('''
            CREATE TABLE IF NOT EXISTS device_trash (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                uuid TEXT NOT NULL,
                hwid TEXT NOT NULL,
                os TEXT, os_version TEXT, model TEXT, user_agent TEXT, custom_name TEXT,
                ip_address TEXT,
                first_seen_at TEXT,
                last_access_at TEXT,
                deleted_at TEXT NOT NULL,
                deleted_by TEXT NOT NULL DEFAULT 'client',
                hit_count INTEGER NOT NULL DEFAULT 0,
                last_hit_at TEXT,
                UNIQUE(uuid, hwid)
            )
        ''')
        await db.execute('CREATE INDEX IF NOT EXISTS idx_trash_uuid ON device_trash(uuid)')
        await db.commit()
        logger.info(f"База данных устройств инициализирована: {DEVICES_DB_PATH}")

    if start_writer and (_writer_task is None or _writer_task.done()):
        _writer_task = asyncio.ensure_future(_writer_worker())
        logger.info("[DEVICES] Write worker запущен")


async def insert_access_record(
    uuid: str,
    ip_address: str,
    hwid: str,
    os: str,
    os_version: str,
    model: str,
    user_agent: str,
    access_time: str,
    method: str,
    path: str,
    status_code: int,
    response_size: int,
    happ_ios_rebind: bool = False,
):
    """Кладёт запись в очередь — write-воркер запишет в БД без блокировок."""
    await _write_queue.put({
        'uuid': uuid,
        'ip_address': clean_device_text(ip_address, 64),
        'hwid': clean_logged_hwid(hwid),
        'os': clean_device_text(os, 64),
        'os_version': clean_device_text(os_version, 64),
        'model': clean_device_text(model, 128),
        'user_agent': clean_device_text(user_agent, 512),
        'access_time': access_time,
        'method': method,
        'path': path,
        'status_code': status_code,
        'response_size': response_size,
        'happ_ios_rebind': bool(happ_ios_rebind),
    })


DEVICE_NAME_MAX_LEN = 15
_HWID_UNSAFE = re.compile(r'[<>"\'`\\\x00-\x1f\x7f]')


def clean_logged_hwid(raw: str) -> str:
    """HWID с кавычками или тегами не сохраняем: карточка клиента вставила бы его в HTML."""
    text = (raw or '').strip()
    if not text or _HWID_UNSAFE.search(text):
        return ''
    return text[:256]


def clean_device_text(raw: str, limit: int = 512) -> str:
    """ОС, модель, User-Agent, IP: вырезаем кавычки и теги, остальное оставляем."""
    text = _HWID_UNSAFE.sub('', raw or '')
    text = re.sub(r'\s+', ' ', text).strip()
    return text[:limit]


def sanitize_device_name(raw: str) -> str:
    """Приводит пользовательское имя устройства к безопасному виду.

    Записи в БД идут через параметризованные запросы (SQL-инъекция невозможна),
    но дополнительно чистим ввод: убираем управляющие символы, угловые скобки
    (безопасность для HTML-вывода), схлопываем пробелы и режем до лимита.
    """
    s = str(raw or '')
    s = re.sub(r'[\x00-\x1f\x7f]', ' ', s)   # управляющие символы / переводы строк
    s = s.replace('<', '').replace('>', '')  # чтобы не ломать HTML-разметку сообщений
    s = re.sub(r'\s+', ' ', s).strip()
    return s[:DEVICE_NAME_MAX_LEN]


async def set_device_custom_name(uuid: str, hwid: str, custom_name: str) -> bool:
    """Задаёт/очищает пользовательское имя устройства (uuid+hwid). True — если строка найдена."""
    name = sanitize_device_name(custom_name)
    async with get_db_connection(read_only=False) as db:
        cursor = await db.execute(
            "UPDATE REDACTED_CONFIG_VALUE_access SET custom_name = ? WHERE uuid = ? AND hwid = ?",
            (name or None, uuid, hwid),
        )
        await db.commit()
        updated = cursor.rowcount > 0
    if updated:
        logger.info(f"[DEVICES] custom_name обновлён uuid={uuid} hwid={hwid[:16]}... -> {name!r}")
    return updated


async def get_devices_preview_by_uuids(uuids: List[str]) -> Dict[str, List[Dict]]:
    """Пакетно: устройства по списку uuid (только UA / HWID / модель / ОС).

    Ключ результата — uuid как в БД. Пустые и браузерные UA отсекаются.
    """
    clean = []
    seen = set()
    for raw in uuids or []:
        uid = (raw or '').strip()
        if not uid:
            continue
        key = uid.lower()
        if key in seen:
            continue
        seen.add(key)
        clean.append(uid)
    if not clean:
        return {}

    vpn_filter = _get_vpn_user_agents_sql_filter()
    placeholders = ','.join('?' * len(clean))
    out: Dict[str, List[Dict]] = {u: [] for u in clean}

    async with get_db_connection(read_only=True) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            f'''
            SELECT uuid, hwid, os, os_version, model, user_agent, created_at, access_time
            FROM REDACTED_CONFIG_VALUE_access
            WHERE uuid IN ({placeholders})
                AND hwid IS NOT NULL
                AND hwid != ''
                AND hwid != '-'
                {vpn_filter}
            ORDER BY datetime(created_at) ASC, access_time ASC
            ''',
            clean,
        )
        rows = await cursor.fetchall()

    uuid_index = {u.lower(): u for u in clean}
    for row in rows:
        raw_uuid = (row['uuid'] or '').strip()
        key = uuid_index.get(raw_uuid.lower())
        if not key:
            continue
        hwid_value = (row['hwid'] or '').strip()
        if hwid_value == '-':
            hwid_value = ''
        os_name = (row['os'] or '').strip()
        os_ver = (row['os_version'] or '').strip()
        os_full = (os_name + (' ' + os_ver if os_ver else '')).strip()
        out[key].append({
            'user_agent': (row['user_agent'] or '').strip(),
            'hwid': hwid_value,
            'model': (row['model'] or '').strip(),
            'os': os_full,
        })
    return out


async def get_devices_by_uuid(uuid: str) -> List[Dict]:
    """Уникальные устройства пользователя (одна строка = одно устройство)"""
    async with get_db_connection(read_only=True) as db:
        db.row_factory = aiosqlite.Row
        vpn_filter = _get_vpn_user_agents_sql_filter()

        cursor = await db.execute(f'''
            SELECT hwid, os, os_version, model, user_agent, ip_address,
                   access_time, access_count, created_at, custom_name
            FROM REDACTED_CONFIG_VALUE_access
            WHERE uuid = ?
                {vpn_filter}
            ORDER BY datetime(created_at) ASC, access_time ASC
        ''', (uuid,))

        rows = await cursor.fetchall()
        result = []
        for row in rows:
            hwid_value = (row['hwid'] or '').strip()
            if hwid_value == '-':
                hwid_value = ''
            created = row['created_at']
            last_t = row['access_time']
            result.append({
                'hwid': hwid_value,
                'os': row['os'] or '',
                'os_version': row['os_version'] or '',
                'model': row['model'] or '',
                'user_agent': row['user_agent'] or '',
                'ip_address': row['ip_address'] or '',
                'last_access': last_t,
                'first_access': (created or last_t or ''),
                'access_count': row['access_count'] or 1,
                'custom_name': row['custom_name'] or '',
            })
        return result


async def get_latest_access_by_uuid(uuid: str) -> Optional[Dict]:
    """Последнее обращение к подписке (только VPN-клиенты)"""
    async with get_db_connection(read_only=True) as db:
        db.row_factory = aiosqlite.Row
        vpn_filter = _get_vpn_user_agents_sql_filter()

        cursor = await db.execute(f'''
            SELECT
                id, uuid, ip_address, hwid, os, os_version, model, user_agent,
                access_time, method, path, status_code, response_size, created_at, custom_name
            FROM REDACTED_CONFIG_VALUE_access
            WHERE uuid = ?
                {vpn_filter}
            ORDER BY access_time DESC
            LIMIT 1
        ''', (uuid,))

        row = await cursor.fetchone()
        return dict(row) if row else None


async def get_recent_access_records(limit: int = 30) -> List[Dict]:
    """Последние N записей обращений к подпискам"""
    async with get_db_connection(read_only=True) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute('''
            SELECT
                id, uuid, ip_address, hwid, os, os_version, model, user_agent,
                access_time, method, path, status_code, response_size, created_at
            FROM REDACTED_CONFIG_VALUE_access
            ORDER BY access_time DESC
            LIMIT ?
        ''', (limit,))

        rows = await cursor.fetchall()
        return [dict(row) for row in rows]


async def get_subscription_requests_paginated(
    uuid: str,
    page: int = 1,
    per_page: int = 30,
) -> Dict:
    """Запросы подписки для uuid с пагинацией: не браузер и не Telegram; включает записи без hwid."""
    page = max(1, page)
    offset = (page - 1) * per_page
    vis = _subscription_requests_visibility_sql()

    async with get_db_connection(read_only=True) as db:
        db.row_factory = aiosqlite.Row

        count_cursor = await db.execute(
            f'SELECT COUNT(*) FROM REDACTED_CONFIG_VALUE_access WHERE uuid = ? {vis}', (uuid,)
        )
        total = (await count_cursor.fetchone())[0]

        cursor = await db.execute(f'''
            SELECT hwid, os, os_version, model, user_agent, ip_address,
                   access_time, access_count, status_code, method, path
            FROM REDACTED_CONFIG_VALUE_access
            WHERE uuid = ?
                {vis}
            ORDER BY access_time DESC
            LIMIT ? OFFSET ?
        ''', (uuid, per_page, offset))

        rows = await cursor.fetchall()
        items = []
        for row in rows:
            hwid_val = (row['hwid'] or '').strip()
            if hwid_val == '-':
                hwid_val = ''
            items.append({
                'hwid': hwid_val,
                'os': row['os'] or '',
                'os_version': row['os_version'] or '',
                'model': row['model'] or '',
                'user_agent': row['user_agent'] or '',
                'ip_address': row['ip_address'] or '',
                'access_time': row['access_time'] or '',
                'access_count': row['access_count'] or 1,
                'status_code': row['status_code'],
                'method': row['method'] or '',
                'path': row['path'] or '',
            })

        return {
            'items': items,
            'total': total,
            'page': page,
            'per_page': per_page,
            'pages': max(1, (total + per_page - 1) // per_page),
        }


async def get_device_violations(include_hwid_list: bool = False) -> List[Dict]:
    """Список UUID с количеством уникальных устройств (для проверки нарушителей лимита)"""
    async with get_db_connection(read_only=True) as db:
        db.row_factory = aiosqlite.Row
        vpn_filter = _get_vpn_user_agents_sql_filter()

        cursor = await db.execute(f'''
            SELECT
                uuid,
                COUNT(DISTINCT
                    CASE
                        WHEN hwid IS NOT NULL AND hwid != '' AND LENGTH(hwid) > 0 AND hwid != '-'
                        THEN hwid
                        ELSE COALESCE(user_agent, '') || '|' || COALESCE(os, '') || '|' || COALESCE(model, '')
                    END
                ) as device_count,
                MIN(access_time) as first_access,
                MAX(access_time) as last_access
            FROM REDACTED_CONFIG_VALUE_access
            WHERE uuid IS NOT NULL AND uuid != ''
                {vpn_filter}
            GROUP BY uuid
            HAVING device_count > 0
            ORDER BY device_count DESC
        ''')

        rows = await cursor.fetchall()
        violations = []

        for row in rows:
            try:
                uuid = row['uuid']
                device_count = row['device_count']
                first_access = row['first_access']
                last_access = row['last_access']
            except (KeyError, TypeError, IndexError):
                continue

            if not uuid or device_count == 0:
                continue

            violation = {
                'uuid': uuid,
                'device_count': device_count,
                'first_access': first_access,
                'last_access': last_access,
                'hwid_list': [],
            }

            if include_hwid_list:
                hwid_list = await get_hwid_list_for_uuid(uuid)
                violation['hwid_list'] = hwid_list
                violation['device_count'] = len(hwid_list)

            violations.append(violation)

        return violations


async def get_hwid_list_for_uuid(uuid: str) -> List[str]:
    """Список уникальных идентификаторов устройств для UUID"""
    vpn_filter = _get_vpn_user_agents_sql_filter()

    async with get_db_connection(read_only=True) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(f'''
            SELECT DISTINCT
                CASE
                    WHEN hwid IS NOT NULL AND hwid != '' AND LENGTH(hwid) > 0 AND hwid != '-'
                    THEN hwid
                    ELSE COALESCE(user_agent, '') || '|' || COALESCE(os, '') || '|' || COALESCE(model, '')
                END as device_id
            FROM REDACTED_CONFIG_VALUE_access
            WHERE uuid = ?
                {vpn_filter}
        ''', (uuid,))

        rows = await cursor.fetchall()
        device_list = []
        for row in rows:
            try:
                device_id = row['device_id']
            except (KeyError, TypeError, IndexError):
                continue
            if device_id:
                clean = device_id.strip()
                if clean and clean != '-':
                    device_list.append(clean)

        logger.debug(f"UUID {uuid}: уникальных устройств={len(device_list)}")
        return device_list


def _normalize_hwid_value(hwid: str) -> str:
    return (hwid or '').strip().lower()


def _hwid_sql_match(column: str = 'hwid') -> str:
    """Сравнение HWID без учёта регистра и пробелов по краям."""
    return f"LOWER(TRIM({column})) = LOWER(TRIM(?))"


async def get_hwid_blocklist_entry(hwid: str) -> Optional[Dict]:
    """Активная запись blocklist для HWID или None (единый источник правды)."""
    h = _normalize_hwid_value(hwid)
    if not h or h == '-':
        return None
    async with get_db_connection(read_only=True) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            f'''
            SELECT hwid, reason, blocked_by, blocked_at, is_active, accounts_json
            FROM hwid_blocklist
            WHERE {_hwid_sql_match('hwid')}
            LIMIT 1
            ''',
            (h,),
        )
        row = await cursor.fetchone()
    if not row:
        return None
    accounts = _row_accounts(row)
    return {
        'hwid': row['hwid'],
        'reason': row['reason'] or '',
        'blocked_by': row['blocked_by'] or '',
        'blocked_at': row['blocked_at'],
        'is_active': True,
        'accounts': accounts,
        'accounts_count': len(accounts),
    }


async def is_hwid_blocked(hwid: str) -> bool:
    """True, если HWID активно в blocklist (разблокировка удаляет строку)."""
    return await get_hwid_blocklist_entry(hwid) is not None


def _accounts_to_json(accounts) -> str:
    if not accounts:
        return ''
    try:
        import json as _json
        return _json.dumps(accounts, ensure_ascii=False)
    except Exception:
        return ''


def _accounts_from_json(raw) -> List[Dict]:
    if not raw:
        return []
    try:
        import json as _json
        data = _json.loads(raw)
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _row_accounts(row) -> List[Dict]:
    try:
        raw = row['accounts_json'] if 'accounts_json' in row.keys() else ''
    except Exception:
        raw = ''
    return _accounts_from_json(raw)


async def block_hwid(
    hwid: str,
    reason: str = '',
    actor: str = '',
    accounts: Optional[List[Dict]] = None,
) -> bool:
    """Добавляет HWID в blocklist или реактивирует ранее разблокированный."""
    h = _normalize_hwid_value(hwid)
    if not h or h == '-':
        return False
    now = datetime.now(timezone.utc).isoformat()
    reason = (reason or '').strip()
    actor = (actor or '').strip()
    accounts_json = _accounts_to_json(accounts)
    async with get_db_connection(read_only=False) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            f'SELECT hwid, accounts_json FROM hwid_blocklist WHERE {_hwid_sql_match("hwid")}',
            (h,),
        )
        existing = await cursor.fetchone()
        if existing:
            row_hwid = existing['hwid']
            keep_json = accounts_json or (existing['accounts_json'] or '')
            await db.execute(
                '''
                UPDATE hwid_blocklist
                SET reason = ?,
                    blocked_by = ?,
                    blocked_at = ?,
                    is_active = 1,
                    accounts_json = ?
                WHERE hwid = ?
                ''',
                (reason, actor, now, keep_json, row_hwid),
            )
            accounts_json = keep_json
            h = row_hwid
        else:
            await db.execute(
                '''
                INSERT INTO hwid_blocklist
                    (hwid, reason, blocked_by, blocked_at, is_active, accounts_json)
                VALUES (?, ?, ?, ?, 1, ?)
                ''',
                (h, reason, actor, now, accounts_json),
            )
        await db.execute(
            '''
            INSERT INTO hwid_blocklist_log
                (hwid, action, reason, actor, created_at, accounts_json)
            VALUES (?, 'block', ?, ?, ?, ?)
            ''',
            (h, reason, actor, now, accounts_json),
        )
        await db.commit()
    logger.info(
        f"[HWID] Заблокирован hwid={h[:16]}... actor={actor or '—'} "
        f"accounts={len(accounts or [])}"
    )
    return True


async def unblock_hwid(hwid: str, actor: str = '') -> bool:
    """Удаляет HWID из blocklist. Снимок аккаунтов остаётся в журнале."""
    h = _normalize_hwid_value(hwid)
    if not h or h == '-':
        return False
    now = datetime.now(timezone.utc).isoformat()
    actor = (actor or '').strip()
    async with get_db_connection(read_only=False) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            f'SELECT hwid, accounts_json, reason FROM hwid_blocklist WHERE {_hwid_sql_match("hwid")}',
            (h,),
        )
        row = await cursor.fetchone()
        if not row:
            return False
        row_hwid = row['hwid']
        accounts_json = row['accounts_json'] or ''
        await db.execute('DELETE FROM hwid_blocklist WHERE hwid = ?', (row_hwid,))
        await db.execute(
            '''
            INSERT INTO hwid_blocklist_log
                (hwid, action, reason, actor, created_at, accounts_json)
            VALUES (?, 'unblock', '', ?, ?, ?)
            ''',
            (row_hwid, actor, now, accounts_json),
        )
        await db.commit()
    logger.info(f"[HWID] Разблокирован (удалён из blocklist) hwid={h[:16]}... actor={actor or '—'}")
    return True


async def list_hwid_blocklist(
    search: str = '',
    limit: int = 200,
) -> List[Dict]:
    """Список активного blocklist (разблокировка удаляет строку)."""
    limit = max(1, min(int(limit or 200), 500))
    q = (search or '').strip()
    sql = '''
        SELECT hwid, reason, blocked_by, blocked_at, is_active, accounts_json
        FROM hwid_blocklist
        WHERE 1=1
    '''
    params: list = []
    if q:
        like = f'%{q}%'
        sql += ''' AND (
            hwid LIKE ? OR IFNULL(reason,'') LIKE ? OR IFNULL(blocked_by,'') LIKE ?
            OR IFNULL(accounts_json,'') LIKE ?
        )'''
        params.extend([like, like, like, like])
    sql += ' ORDER BY blocked_at DESC LIMIT ?'
    params.append(limit)

    async with get_db_connection(read_only=True) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(sql, tuple(params))
        rows = await cursor.fetchall()

    out: List[Dict] = []
    for row in rows:
        accounts = _row_accounts(row)
        out.append({
            'hwid': row['hwid'],
            'reason': row['reason'] or '',
            'blocked_by': row['blocked_by'] or '',
            'blocked_at': row['blocked_at'],
            'is_active': True,
            'accounts': accounts,
            'accounts_count': len(accounts),
        })
    return out


async def get_hwid_blocklist_log(limit: int = 100, search: str = '') -> List[Dict]:
    """Журнал block / unblock с поиском по HWID, клиентам, причине, актору."""
    limit = max(1, min(int(limit or 100), 500))
    q = (search or '').strip()
    sql = '''
        SELECT id, hwid, action, reason, actor, created_at, accounts_json
        FROM hwid_blocklist_log
        WHERE 1=1
    '''
    params: list = []
    if q:
        like = f'%{q}%'
        sql += ''' AND (
            hwid LIKE ? OR IFNULL(reason,'') LIKE ? OR IFNULL(actor,'') LIKE ?
            OR IFNULL(accounts_json,'') LIKE ? OR action LIKE ?
        )'''
        params.extend([like, like, like, like, like])
    sql += ' ORDER BY id DESC LIMIT ?'
    params.append(limit)

    async with get_db_connection(read_only=True) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(sql, tuple(params))
        rows = await cursor.fetchall()

    out: List[Dict] = []
    for row in rows:
        accounts = _accounts_from_json(row['accounts_json'] if 'accounts_json' in row.keys() else '')
        out.append({
            'id': row['id'],
            'hwid': row['hwid'],
            'action': row['action'],
            'reason': row['reason'] or '',
            'actor': row['actor'] or '',
            'created_at': row['created_at'],
            'accounts': accounts,
            'accounts_count': len(accounts),
        })
    return out


async def get_blocked_hwid_set(hwids: List[str]) -> set:
    """Подмножество hwids, которые сейчас заблокированы."""
    cleaned = [_normalize_hwid_value(h) for h in hwids if _normalize_hwid_value(h) and _normalize_hwid_value(h) != '-']
    if not cleaned:
        return set()
    placeholders = ','.join(['?'] * len(cleaned))
    async with get_db_connection(read_only=True) as db:
        cursor = await db.execute(
            f'''SELECT hwid FROM hwid_blocklist
                WHERE LOWER(TRIM(hwid)) IN ({placeholders})''',
            tuple(cleaned),
        )
        rows = await cursor.fetchall()
    return {_normalize_hwid_value(row[0]) for row in rows}


async def get_hwids_multi_accounts(min_accounts: int = 2) -> List[Dict]:
    """HWID на min_accounts+ UUID (только VPN-клиенты)."""
    min_accounts = max(2, int(min_accounts or 2))
    vpn_filter = _get_vpn_user_agents_sql_filter()

    async with get_db_connection(read_only=True) as db:
        db.row_factory = aiosqlite.Row

        cursor = await db.execute(f'''
            SELECT hwid, COUNT(DISTINCT uuid) AS client_count
            FROM REDACTED_CONFIG_VALUE_access
            WHERE hwid IS NOT NULL AND hwid != '' AND hwid != '-'
                AND LENGTH(hwid) > 0
                AND uuid IS NOT NULL AND uuid != ''
                {vpn_filter}
            GROUP BY hwid
            HAVING client_count >= ?
            ORDER BY client_count DESC, hwid
        ''', (min_accounts,))
        dup_rows = await cursor.fetchall()
        if not dup_rows:
            return []

        hwids = [row['hwid'] for row in dup_rows]
        placeholders = ','.join(['?'] * len(hwids))

        cursor = await db.execute(f'''
            SELECT
                hwid,
                uuid,
                MIN(access_time) AS first_access,
                MAX(access_time) AS last_access,
                MAX(os) AS os,
                MAX(model) AS model,
                MAX(user_agent) AS user_agent,
                SUM(COALESCE(access_count, 1)) AS total_accesses
            FROM REDACTED_CONFIG_VALUE_access
            WHERE hwid IN ({placeholders})
                {vpn_filter}
            GROUP BY hwid, uuid
            ORDER BY hwid, last_access DESC
        ''', tuple(hwids))

        detail_rows = await cursor.fetchall()

    by_hwid: Dict[str, Dict] = {
        row['hwid']: {
            'hwid': row['hwid'],
            'client_count': row['client_count'],
            'clients': [],
        }
        for row in dup_rows
    }

    for row in detail_rows:
        entry = by_hwid.get(row['hwid'])
        if not entry:
            continue
        entry['clients'].append({
            'uuid': row['uuid'],
            'first_access': row['first_access'],
            'last_access': row['last_access'],
            'os': row['os'] or '',
            'model': row['model'] or '',
            'user_agent': row['user_agent'] or '',
            'total_accesses': int(row['total_accesses'] or 0),
        })

    return list(by_hwid.values())


async def get_duplicate_hwids() -> List[Dict]:
    """HWID, встречающиеся у нескольких UUID (только реальные HWID, VPN-клиенты)."""
    return await get_hwids_multi_accounts(2)


async def search_clients_by_hwid(hwid_query: str) -> List[Dict]:
    """Все клиенты (UUID) с указанным HWID в REDACTED_CONFIG_VALUE_access — без фильтров VPN/БД users."""
    q = (hwid_query or '').strip()
    if not q or q in ('-', '—'):
        return []

    async with get_db_connection(read_only=True) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            '''
            SELECT
                uuid,
                hwid,
                MIN(access_time) AS first_access,
                MAX(access_time) AS last_access,
                MAX(os) AS os,
                MAX(model) AS model,
                MAX(user_agent) AS user_agent,
                MAX(ip_address) AS ip_address,
                SUM(COALESCE(access_count, 1)) AS total_accesses
            FROM REDACTED_CONFIG_VALUE_access
            WHERE hwid IS NOT NULL
              AND TRIM(hwid) != ''
              AND TRIM(hwid) != '-'
              AND TRIM(hwid) = ?
            GROUP BY uuid, hwid
            ORDER BY last_access DESC
            ''',
            (q,),
        )
        rows = await cursor.fetchall()

        if not rows and len(q) >= 6:
            cursor = await db.execute(
                '''
                SELECT
                    uuid,
                    hwid,
                    MIN(access_time) AS first_access,
                    MAX(access_time) AS last_access,
                    MAX(os) AS os,
                    MAX(model) AS model,
                    MAX(user_agent) AS user_agent,
                    MAX(ip_address) AS ip_address,
                    SUM(COALESCE(access_count, 1)) AS total_accesses
                FROM REDACTED_CONFIG_VALUE_access
                WHERE hwid IS NOT NULL
                  AND TRIM(hwid) != ''
                  AND TRIM(hwid) != '-'
                  AND hwid LIKE ?
                GROUP BY uuid, hwid
                ORDER BY last_access DESC
                LIMIT 200
                ''',
                (f'%{q}%',),
            )
            rows = await cursor.fetchall()

    out: List[Dict] = []
    for row in rows:
        hwid_val = (row['hwid'] or '').strip()
        if hwid_val == '-':
            hwid_val = ''
        out.append({
            'uuid': row['uuid'],
            'hwid': hwid_val,
            'first_access': row['first_access'],
            'last_access': row['last_access'],
            'os': row['os'] or '',
            'model': row['model'] or '',
            'user_agent': row['user_agent'] or '',
            'ip_address': row['ip_address'] or '',
            'total_accesses': int(row['total_accesses'] or 0),
        })
    return out


async def count_subscription_access_records() -> int:
    """Количество записей устройств в REDACTED_CONFIG_VALUE_access."""
    async with get_db_connection(read_only=True) as db:
        cursor = await db.execute("SELECT COUNT(*) FROM REDACTED_CONFIG_VALUE_access")
        row = await cursor.fetchone()
        return int(row[0] if row else 0)


async def delete_subscription_request(uuid: str, user_agent: str) -> int:
    """Удаляет записи запросов подписки по uuid + user_agent.

    Возвращает число удалённых строк. Совпадение по точному user_agent —
    удаляются все записи этого клиента (одинаковый UA) в пределах uuid.
    """
    if not uuid or not user_agent:
        return 0
    async with get_db_connection(read_only=False) as db:
        cursor = await db.execute(
            "DELETE FROM REDACTED_CONFIG_VALUE_access WHERE uuid = ? AND user_agent = ?",
            (uuid, user_agent),
        )
        await db.commit()
        deleted = cursor.rowcount or 0
        if deleted:
            logger.info(f"[DEVICES] Удалено запросов подписки: {deleted} (uuid={uuid}, ua={user_agent[:60]})")
        return deleted


async def delete_subscription_access_by_uuid(uuid: str) -> int:
    """Удаляет устройства клиента и его корзину по uuid подписки."""
    uid = (uuid or '').strip()
    if not uid:
        return 0
    async with get_db_connection(read_only=False) as db:
        cursor = await db.execute(
            "DELETE FROM REDACTED_CONFIG_VALUE_access WHERE LOWER(uuid) = LOWER(?)",
            (uid,),
        )
        trash_deleted = 0
        try:
            trash_cur = await db.execute(
                "DELETE FROM device_trash WHERE LOWER(uuid) = LOWER(?)",
                (uid,),
            )
            trash_deleted = int(trash_cur.rowcount or 0)
        except Exception as e:
            logger.warning(f"[DEVICES] Корзина не очищена uuid={uid}: {e}")
        await db.commit()
        deleted = int(cursor.rowcount or 0)
        if deleted or trash_deleted:
            logger.info(
                f"[DEVICES] Удалены устройства клиента: {deleted}, корзина: {trash_deleted} (uuid={uid})"
            )
        return deleted


async def clear_all_subscription_access() -> int:
    """Полная очистка таблицы REDACTED_CONFIG_VALUE_access. Возвращает число удалённых строк."""
    async with get_db_connection(read_only=False) as db:
        cursor = await db.execute("SELECT COUNT(*) FROM REDACTED_CONFIG_VALUE_access")
        row = await cursor.fetchone()
        deleted_count = int(row[0] if row else 0)
        await db.execute("DELETE FROM REDACTED_CONFIG_VALUE_access")
        await db.commit()
        logger.info(f"[DEVICES] REDACTED_CONFIG_VALUE_access очищена, удалено записей: {deleted_count}")
        return deleted_count


async def clear_hwid_blocklist() -> int:
    """Полная очистка hwid_blocklist. Возвращает число удалённых строк."""
    async with get_db_connection(read_only=False) as db:
        cursor = await db.execute("SELECT COUNT(*) FROM hwid_blocklist")
        row = await cursor.fetchone()
        deleted_count = int(row[0] if row else 0)
        await db.execute("DELETE FROM hwid_blocklist")
        await db.commit()
        logger.info(f"[HWID] hwid_blocklist очищена, удалено: {deleted_count}")
        return deleted_count


async def clear_hwid_blocklist_log() -> int:
    """Полная очистка журнала hwid_blocklist_log. Возвращает число удалённых строк."""
    async with get_db_connection(read_only=False) as db:
        cursor = await db.execute("SELECT COUNT(*) FROM hwid_blocklist_log")
        row = await cursor.fetchone()
        deleted_count = int(row[0] if row else 0)
        await db.execute("DELETE FROM hwid_blocklist_log")
        await db.commit()
        logger.info(f"[HWID] hwid_blocklist_log очищен, удалено: {deleted_count}")
        return deleted_count




# ── Корзина устройств ─────────────────────────────────────────────────────
DEVICE_TRASH_MAX_PER_UUID = 50


def _trash_now() -> str:
    return datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')


async def move_device_to_trash(uuid: str, hwid: str, deleted_by: str = 'client') -> int:
    """Переносит устройство (uuid+hwid) из REDACTED_CONFIG_VALUE_access в device_trash.

    Возвращает число удалённых строк REDACTED_CONFIG_VALUE_access (запись в корзине
    создаётся/обновляется в любом случае).
    """
    uuid = (uuid or '').strip()
    hwid = (hwid or '').strip()
    if not uuid or not hwid:
        return 0
    now = _trash_now()
    async with get_db_connection() as db:
        cur = await db.execute(
            "SELECT os, os_version, model, user_agent, custom_name, ip_address, created_at, access_time "
            "FROM REDACTED_CONFIG_VALUE_access WHERE uuid = ? AND hwid = ? LIMIT 1",
            (uuid, hwid),
        )
        row = await cur.fetchone()
        vals = tuple(row) if row else (None,) * 8
        await db.execute(
            """INSERT INTO device_trash
                   (uuid, hwid, os, os_version, model, user_agent, custom_name, ip_address,
                    first_seen_at, last_access_at, deleted_at, deleted_by)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(uuid, hwid) DO UPDATE SET
                   os = COALESCE(excluded.os, device_trash.os),
                   os_version = COALESCE(excluded.os_version, device_trash.os_version),
                   model = COALESCE(excluded.model, device_trash.model),
                   user_agent = COALESCE(excluded.user_agent, device_trash.user_agent),
                   custom_name = COALESCE(excluded.custom_name, device_trash.custom_name),
                   ip_address = COALESCE(excluded.ip_address, device_trash.ip_address),
                   first_seen_at = COALESCE(excluded.first_seen_at, device_trash.first_seen_at),
                   last_access_at = COALESCE(excluded.last_access_at, device_trash.last_access_at),
                   deleted_at = excluded.deleted_at,
                   deleted_by = excluded.deleted_by""",
            (uuid, hwid, *vals, now, deleted_by or 'client'),
        )
        cur = await db.execute(
            "DELETE FROM REDACTED_CONFIG_VALUE_access WHERE uuid = ? AND hwid = ?", (uuid, hwid)
        )
        deleted = cur.rowcount or 0
        await db.execute(
            """DELETE FROM device_trash WHERE uuid = ? AND id NOT IN (
                   SELECT id FROM device_trash WHERE uuid = ? ORDER BY deleted_at DESC, id DESC LIMIT ?
               )""",
            (uuid, uuid, DEVICE_TRASH_MAX_PER_UUID),
        )
        await db.commit()
    logger.info(f"[TRASH] В корзину: uuid={uuid} hwid={hwid[:16]}… by={deleted_by}")
    return deleted


async def is_device_trashed(uuid: str, hwid: str) -> bool:
    uuid = (uuid or '').strip()
    hwid = (hwid or '').strip()
    if not uuid or not hwid:
        return False
    async with get_db_connection(read_only=True) as db:
        cur = await db.execute(
            "SELECT 1 FROM device_trash WHERE uuid = ? AND hwid = ? LIMIT 1", (uuid, hwid)
        )
        return (await cur.fetchone()) is not None


async def touch_trash_hit(uuid: str, hwid: str) -> None:
    """Счётчик попыток удалённого устройства обновить подписку."""
    try:
        async with get_db_connection() as db:
            await db.execute(
                "UPDATE device_trash SET hit_count = hit_count + 1, last_hit_at = ? "
                "WHERE uuid = ? AND hwid = ?",
                (_trash_now(), uuid, hwid),
            )
            await db.commit()
    except Exception as e:
        logger.debug(f"[TRASH] touch_trash_hit: {e}")


async def list_trash(uuid: str) -> List[Dict]:
    uuid = (uuid or '').strip()
    if not uuid:
        return []
    async with get_db_connection(read_only=True) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT uuid, hwid, os, os_version, model, user_agent, custom_name, ip_address, "
            "first_seen_at, last_access_at, deleted_at, deleted_by, hit_count, last_hit_at "
            "FROM device_trash WHERE uuid = ? ORDER BY deleted_at DESC, id DESC",
            (uuid,),
        )
        return [dict(r) for r in await cur.fetchall()]


async def count_trash(uuid: str) -> int:
    uuid = (uuid or '').strip()
    if not uuid:
        return 0
    async with get_db_connection(read_only=True) as db:
        cur = await db.execute("SELECT COUNT(*) FROM device_trash WHERE uuid = ?", (uuid,))
        row = await cur.fetchone()
        return int(row[0] or 0) if row else 0


async def restore_from_trash(uuid: str, hwid: str) -> bool:
    """Убирает устройство из корзины — при следующем обновлении подписки оно зарегистрируется."""
    async with get_db_connection() as db:
        cur = await db.execute(
            "DELETE FROM device_trash WHERE uuid = ? AND hwid = ?",
            ((uuid or '').strip(), (hwid or '').strip()),
        )
        await db.commit()
        return (cur.rowcount or 0) > 0


async def clear_trash(uuid: str) -> int:
    async with get_db_connection() as db:
        cur = await db.execute("DELETE FROM device_trash WHERE uuid = ?", ((uuid or '').strip(),))
        await db.commit()
        return cur.rowcount or 0


async def migrate_device_uuid(old_uuid: str, new_uuid: str) -> None:
    """Перенос корзины на новый uuid подписки (при перевыпуске/смене uuid)."""
    old_uuid = (old_uuid or '').strip()
    new_uuid = (new_uuid or '').strip()
    if not old_uuid or not new_uuid or old_uuid == new_uuid:
        return
    async with get_db_connection() as db:
        await db.execute(
            "UPDATE OR IGNORE device_trash SET uuid = ? WHERE uuid = ?", (new_uuid, old_uuid)
        )
        await db.execute("DELETE FROM device_trash WHERE uuid = ?", (old_uuid,))
        await db.commit()
