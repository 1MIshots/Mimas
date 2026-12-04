"""
Модуль для работы с онлайн-статусом пользователей.
Содержит функции для получения и кэширования данных об онлайн пользователях из X-UI и Remnawave.
"""
import asyncio
import time as _time
from typing import Dict, List, Optional
from loguru import logger

# Кэши в памяти
_ONLINE_SNAPSHOT: dict = { 'ts': 0, 'server_emails': {}, 'emails_flat': [] }
_ONLINE_TTL_SECONDS = 300  # 5 минут вместо 10 секунд для фонового обновления
_XUI_ONLINE_COUNT_CACHE: dict = { 'ts': 0, 'server_counts': {}, 'total': 0 }
_XUI_ONLINE_COUNT_TTL_SECONDS = 60  # 1 минута для кэша онлайн пользователей X-UI
_REMNAWAVE_ONLINE_CACHE: dict = { 'ts': 0, 'online_count': 0 }
_REMNAWAVE_ONLINE_TTL_SECONDS = 60  # 1 минута для Remnawave (быстрее обновляем)
_EMAIL_INDEX_ENSURED = False


async def ensure_email_index():
    """Создает индекс по email (lower) для быстрого поиска онлайн пользователей."""
    global _EMAIL_INDEX_ENSURED
    if _EMAIL_INDEX_ENSURED:
        return
    try:
        from web_admin.async_db import async_execute_db
        await async_execute_db("CREATE INDEX IF NOT EXISTS idx_users_email_lower ON users(lower(xui_client_email))", ())
    except Exception:
        pass
    _EMAIL_INDEX_ENSURED = True


async def get_online_snapshot(servers: list[dict]) -> dict:
    """Асинхронно собирает онлайн-емейлы по серверам с кэшем TTL.
    Использует кэш, если он свежий (TTL не истёк).
    
    Args:
        servers: Список серверов с настройками
        
    Returns:
        dict: {
            'ts': int,  # timestamp последнего обновления
            'server_emails': {server_id: set[str]},  # email'ы по серверам
            'emails_flat': list[str]  # плоский список всех email'ов
        }
    """
    now_ts = int(_time.time())
    cache_age = now_ts - int(_ONLINE_SNAPSHOT.get('ts', 0))
    if _ONLINE_SNAPSHOT.get('ts', 0) and cache_age <= _ONLINE_TTL_SECONDS:
        # Кэш свежий, используем его
        return _ONLINE_SNAPSHOT
    # Если кэш устарел, обновляем его
    logger.debug(f"[ONLINE_SNAPSHOT] Кэш устарел (возраст: {cache_age}с), обновляем...")
    return await refresh_online_snapshot(servers)


async def refresh_online_snapshot(servers: list[dict]) -> dict:
    """Принудительно обновляет кэш онлайн пользователей, опрашивая все серверы.
    
    Args:
        servers: Список серверов с настройками
        
    Returns:
        dict: Обновленный снимок онлайн пользователей
    """
    now_ts = int(_time.time())
    if not servers:
        data = { 'ts': now_ts, 'server_emails': {}, 'emails_flat': [] }
        _ONLINE_SNAPSHOT.update(data)
        return _ONLINE_SNAPSHOT
    logger.debug(f"[ONLINE_SNAPSHOT] Обновление кэша для {len(servers)} серверов...")
    from x_ui_manager import xui_manager_instance as _xui
    async def _one(s):
        try:
            # Таймаут 6 секунд на получение онлайн клиентов (2 попытки логина по 3 сек)
            emails = await asyncio.wait_for(_xui.get_online_clients_emails(s), timeout=6.0)
            lst = [ (e or '').strip().lower() for e in (emails or []) if (e or '').strip() ]
            return s.get('id'), lst
        except asyncio.TimeoutError:
            logger.warning(f"[ONLINE_SNAPSHOT] Таймаут при получении онлайн клиентов с сервера {s.get('id')} ({s.get('name', 'Unknown')})")
            return s.get('id'), []
        except Exception as e:
            logger.warning(f"[ONLINE_SNAPSHOT] Ошибка при получении онлайн клиентов с сервера {s.get('id')} ({s.get('name', 'Unknown')}): {e}")
            return s.get('id'), []
    results = await asyncio.gather(*(_one(s) for s in servers), return_exceptions=True)
    server_map: dict[int, set[str]] = {}
    flat: set[str] = set()
    for sid, lst in results:
        if sid is None:
            continue
        try:
            sid_int = int(sid)
        except Exception:
            continue
        sset = set(lst or [])
        server_map[sid_int] = sset
        flat.update(sset)
    data = { 'ts': now_ts, 'server_emails': server_map, 'emails_flat': list(flat) }
    _ONLINE_SNAPSHOT.update(data)
    logger.debug(f"[ONLINE_SNAPSHOT] Кэш обновлён: {len(flat)} уникальных email'ов на {len(server_map)} серверах")
    return _ONLINE_SNAPSHOT


async def get_xui_online_count(servers: list[dict]) -> dict:
    """Получает количество онлайн пользователей с каждого X-UI сервера с кэшированием.
    Использует get_online_clients_count() как на странице серверов.
    
    Args:
        servers: Список серверов с настройками
        
    Returns:
        dict: {
            'server_counts': {server_id: count},
            'total': int,
            'cached': bool,
            'cache_age': int
        }
    """
    logger.debug(f"[XUI_ONLINE_COUNT] Вызов функции для {len(servers)} серверов")
    
    now_ts = int(_time.time())
    cache_age = now_ts - int(_XUI_ONLINE_COUNT_CACHE.get('ts', 0))
    
    if _XUI_ONLINE_COUNT_CACHE.get('ts', 0) and cache_age <= _XUI_ONLINE_COUNT_TTL_SECONDS:
        # Кэш свежий, используем его
        cached_counts = _XUI_ONLINE_COUNT_CACHE.get('server_counts', {})
        cached_total = _XUI_ONLINE_COUNT_CACHE.get('total', 0)
        logger.debug(f"[XUI_ONLINE_COUNT] Используется кэш (возраст: {cache_age}с): {len(cached_counts)} серверов, всего: {cached_total}")
        return {
            'server_counts': cached_counts,
            'total': cached_total,
            'cached': True,
            'cache_age': cache_age
        }
    
    # Если кэш устарел, обновляем его
    if not servers:
        logger.debug(f"[XUI_ONLINE_COUNT] Список серверов пуст")
        return {
            'server_counts': {},
            'total': 0,
            'cached': False,
            'cache_age': 0
        }
    
    logger.info(f"[XUI_ONLINE_COUNT] Кэш устарел (возраст: {cache_age}с), обновляем для {len(servers)} серверов")
    logger.debug(f"[XUI_ONLINE_COUNT] ID серверов: {[s.get('id') for s in servers]}")
    logger.debug(f"[XUI_ONLINE_COUNT] Имена серверов: {[s.get('name', 'Unknown') for s in servers]}")
    
    async def _get_one_server_count(server):
        """Получает количество онлайн пользователей с одного сервера."""
        server_id = server.get('id')
        server_name = server.get('name', 'Unknown')
        try:
            from x_ui_manager import xui_manager_instance
            online_count = await asyncio.wait_for(
                xui_manager_instance.get_online_clients_count(server),
                timeout=6.0
            )
            count = online_count if online_count is not None else 0
            logger.debug(f"[XUI_ONLINE_COUNT] Сервер {server_id} ({server_name}): {count} онлайн пользователей")
            return server_id, count
        except asyncio.TimeoutError:
            logger.warning(f"[XUI_ONLINE_COUNT] Таймаут при получении онлайн пользователей с сервера {server_id} ({server_name})")
            return server_id, 0
        except Exception as e:
            logger.warning(f"[XUI_ONLINE_COUNT] Ошибка при получении онлайн пользователей с сервера {server_id} ({server_name}): {e}")
            return server_id, 0
    
    # Запускаем параллельные запросы ко всем серверам
    tasks = [_get_one_server_count(s) for s in servers]
    logger.debug(f"[XUI_ONLINE_COUNT] Запущено {len(tasks)} задач для серверов")
    results = await asyncio.gather(*tasks, return_exceptions=True)
    logger.debug(f"[XUI_ONLINE_COUNT] Получено {len(results)} результатов")
    
    server_counts = {}
    total = 0
    processed_count = 0
    error_count = 0
    
    for i, result in enumerate(results):
        server_info = servers[i] if i < len(servers) else None
        server_id_str = server_info.get('id', 'Unknown') if server_info else 'Unknown'
        
        if isinstance(result, Exception):
            logger.warning(f"[XUI_ONLINE_COUNT] Исключение при обработке сервера {server_id_str}: {result}")
            error_count += 1
            continue
        
        if result is None:
            logger.warning(f"[XUI_ONLINE_COUNT] Результат None для сервера {server_id_str}")
            error_count += 1
            continue
        
        # Проверяем, что результат - это кортеж из двух элементов
        if not isinstance(result, tuple) or len(result) != 2:
            logger.warning(f"[XUI_ONLINE_COUNT] Неверный формат результата для сервера {server_id_str}: {result} (тип: {type(result)})")
            error_count += 1
            continue
        
        server_id, count = result
        
        if server_id is None:
            logger.warning(f"[XUI_ONLINE_COUNT] server_id is None для результата: {result}")
            error_count += 1
            continue
        
        try:
            server_id_int = int(server_id)
            server_counts[server_id_int] = count
            total += count
            processed_count += 1
            logger.debug(f"[XUI_ONLINE_COUNT] Добавлен сервер {server_id_int}: {count} пользователей, всего: {total}")
        except (ValueError, TypeError) as e:
            logger.warning(f"[XUI_ONLINE_COUNT] Ошибка при преобразовании server_id '{server_id}' в int: {e}")
            error_count += 1
            continue
        except Exception as e:
            logger.warning(f"[XUI_ONLINE_COUNT] Неожиданная ошибка при обработке результата для сервера {server_id}: {e}")
            error_count += 1
            continue
    
    logger.info(f"[XUI_ONLINE_COUNT] Обработка завершена: обработано {processed_count} серверов, ошибок {error_count}, всего серверов {len(servers)}, итоговый total: {total}")
    
    # Обновляем кэш
    _XUI_ONLINE_COUNT_CACHE.update({
        'ts': now_ts,
        'server_counts': server_counts,
        'total': total
    })
    
    logger.debug(f"[XUI_ONLINE_COUNT] Кэш обновлён: всего {total} онлайн пользователей на {len(server_counts)} серверах")
    
    return {
        'server_counts': server_counts,
        'total': total,
        'cached': False,
        'cache_age': 0
    }


async def get_remnawave_online_count() -> dict:
    """Получает количество онлайн пользователей из Remnawave с кэшированием.
    
    Returns:
        dict: {
            'online_count': int,
            'cached': bool,
            'cache_age': int,
            'error': str (optional)
        }
    """
    now_ts = int(_time.time())
    cache_age = now_ts - int(_REMNAWAVE_ONLINE_CACHE.get('ts', 0))
    
    if _REMNAWAVE_ONLINE_CACHE.get('ts', 0) and cache_age <= _REMNAWAVE_ONLINE_TTL_SECONDS:
        # Кэш свежий, используем его
        return {
            'online_count': _REMNAWAVE_ONLINE_CACHE.get('online_count', 0),
            'cached': True,
            'cache_age': cache_age
        }
    
    # Если кэш устарел, обновляем его
    logger.debug(f"[REMNAWAVE_ONLINE] Кэш устарел (возраст: {cache_age}с), обновляем...")
    try:
        # Загружаем настройки из БД перед использованием Remnawave
        from app_config import app_conf
        await app_conf.load_settings()
        
        from remnawave_manager import remnawave_manager_instance
        await remnawave_manager_instance._ensure_initialized()
        if not remnawave_manager_instance._sdk:
            raise Exception("Remnawave SDK не инициализирован")
        
        stats = await asyncio.wait_for(
            remnawave_manager_instance.get_system_stats(),
            timeout=5.0
        )
        
        if not stats:
            logger.warning(f"[REMNAWAVE_ONLINE] get_system_stats() вернул None")
            return {
                'online_count': _REMNAWAVE_ONLINE_CACHE.get('online_count', 0),
                'cached': True,
                'cache_age': cache_age,
                'error': 'stats_is_none'
            }
        
        # Получаем total_online_nodes (Онлайн нод) из Remnawave
        online_nodes_count = 0
        if 'total_online_nodes' in stats:
            online_nodes_count = stats.get('total_online_nodes', 0) or 0
        elif 'nodes' in stats and isinstance(stats.get('nodes'), dict):
            online_nodes_count = stats.get('nodes', {}).get('total_online', 0) or 0
        
        # Преобразуем в int на случай если это float или другой тип
        try:
            online_nodes_count = int(online_nodes_count) if online_nodes_count else 0
        except (ValueError, TypeError):
            online_nodes_count = 0
        
        _REMNAWAVE_ONLINE_CACHE.update({ 'ts': now_ts, 'online_count': online_nodes_count })
        logger.debug(f"[REMNAWAVE_ONLINE] Кэш обновлён: {online_nodes_count} онлайн нод (из stats: {stats})")
        return {
            'online_count': online_nodes_count,
            'cached': False,
            'cache_age': 0
        }
    except asyncio.TimeoutError:
        logger.warning(f"[REMNAWAVE_ONLINE] Таймаут при получении онлайн пользователей из Remnawave")
        # Возвращаем последнее известное значение из кэша, если есть
        return {
            'online_count': _REMNAWAVE_ONLINE_CACHE.get('online_count', 0),
            'cached': True,
            'cache_age': cache_age,
            'error': 'timeout'
        }
    except Exception as e:
        logger.warning(f"[REMNAWAVE_ONLINE] Ошибка при получении онлайн пользователей из Remnawave: {e}")
        import traceback
        logger.debug(f"[REMNAWAVE_ONLINE] Traceback: {traceback.format_exc()}")
        # Возвращаем последнее известное значение из кэша, если есть
        return {
            'online_count': _REMNAWAVE_ONLINE_CACHE.get('online_count', 0),
            'cached': True,
            'cache_age': cache_age,
            'error': str(e)
        }


async def get_combined_online_users(servers: list[dict]) -> dict:
    """Получает объединенные данные об онлайн пользователях из X-UI и Remnawave.
    Использует get_online_clients_count() для X-UI как на странице серверов.
    
    Args:
        servers: Список серверов с настройками
        
    Returns:
        dict: {
            'xui_online': {
                'total': int,
                'by_server': {server_id: count},
                'cached': bool,
                'cache_age': int
            },
            'remnawave_online': {
                'total': int,
                'cached': bool,
                'cache_age': int,
                'error': str (optional)
            },
            'total_online': int  # Примерная оценка (могут быть дубликаты)
        }
    """
    try:
        # Получаем данные из X-UI используя get_online_clients_count() как на странице серверов
        logger.debug(f"[COMBINED_ONLINE] Начало получения данных для {len(servers)} серверов")
        xui_data = await get_xui_online_count(servers)
        logger.debug(f"[COMBINED_ONLINE] X-UI данные получены: {xui_data}")
        
        # Получаем данные из Remnawave
        remnawave_data = await get_remnawave_online_count()
        logger.debug(f"[COMBINED_ONLINE] Remnawave данные получены: {remnawave_data}")
        
        # Примерная оценка общего онлайна (могут быть дубликаты между X-UI и Remnawave)
        # Просто суммируем, так как точное определение дубликатов требует сопоставления по telegram_id
        total_online_estimate = xui_data.get('total', 0) + remnawave_data.get('online_count', 0)
        
        result = {
            'xui_online': {
                'total': xui_data.get('total', 0),
                'by_server': xui_data.get('server_counts', {}),
                'cached': xui_data.get('cached', False),
                'cache_age': xui_data.get('cache_age', 0)
            },
            'remnawave_online': {
                'total': remnawave_data.get('online_count', 0),
                'cached': remnawave_data.get('cached', False),
                'cache_age': remnawave_data.get('cache_age', 0)
            },
            'total_online': total_online_estimate
        }
        
        # Добавляем ошибку, если есть
        if 'error' in remnawave_data:
            result['remnawave_online']['error'] = remnawave_data['error']
        
        logger.debug(f"[COMBINED_ONLINE] Итоговый результат: {result}")
        return result
    except Exception as e:
        logger.error(f"[COMBINED_ONLINE] Ошибка при получении объединенных данных об онлайн пользователях: {e}")
        import traceback
        logger.debug(f"[COMBINED_ONLINE] Traceback: {traceback.format_exc()}")
        # Возвращаем пустые данные при ошибке
        return {
            'xui_online': {
                'total': 0,
                'by_server': {},
                'cached': False,
                'cache_age': 0
            },
            'remnawave_online': {
                'total': 0,
                'cached': False,
                'cache_age': 0,
                'error': str(e)
            },
            'total_online': 0
        }

