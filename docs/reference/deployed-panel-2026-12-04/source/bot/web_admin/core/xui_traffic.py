"""
Модуль для получения трафика 3X-UI пользователей со всех серверов.
Содержит функции с подробным логированием для диагностики.
"""
import json
from datetime import datetime, timezone
from typing import Dict, List, Optional, Any
from loguru import logger

from web_admin.async_db import async_query_db
from app_config import app_conf
from x_ui_manager import xui_manager_instance


async def get_xui_servers_from_db() -> List[Dict[str, Any]]:
    """
    Получает список серверов 3X-UI из базы данных.
    Использует правильный ключ 'xui_servers'.
    
    Returns:
        Список серверов или пустой список при ошибке
    """
    try:
        logger.info("[XUI_TRAFFIC] Загрузка серверов из БД...")
        
        # Пробуем получить через app_conf
        await app_conf.load_settings()
        servers = app_conf.get('xui_servers', [])
        
        if servers:
            logger.info(f"[XUI_TRAFFIC] Получено {len(servers)} серверов через app_conf")
            return servers
        
        # Fallback: получаем напрямую из БД
        logger.info("[XUI_TRAFFIC] app_conf не вернул серверы, пробуем напрямую из БД...")
        row = await async_query_db(
            "SELECT value FROM settings WHERE key = 'xui_servers'", 
            (), 
            one=True
        )
        
        if row and row.get('value'):
            servers = json.loads(row['value'])
            logger.info(f"[XUI_TRAFFIC] Получено {len(servers)} серверов напрямую из БД")
            return servers if isinstance(servers, list) else []
        
        logger.warning("[XUI_TRAFFIC] Серверы не найдены ни в app_conf, ни в БД")
        return []
        
    except Exception as e:
        logger.error(f"[XUI_TRAFFIC] Ошибка при получении серверов: {e}")
        import traceback
        logger.debug(f"[XUI_TRAFFIC] Traceback: {traceback.format_exc()}")
        return []


async def get_user_xui_traffic(
    telegram_id: int,
    user_uuid: Optional[str] = None,
    user_email: Optional[str] = None
) -> Dict[str, Any]:
    """
    Получает детальную информацию о трафике 3X-UI пользователя со всех серверов.
    
    Args:
        telegram_id: Telegram ID пользователя
        user_uuid: UUID пользователя (опционально, будет получен из БД если не указан)
        user_email: Email пользователя (опционально, будет получен из БД если не указан)
    
    Returns:
        Словарь с данными трафика:
        {
            'ok': bool,
            'data': {
                'total': {'up': int, 'down': int, 'total': int, 'all_time': int},
                'servers': List[Dict],
                'servers_count': int,
                'user_email': str,
                'user_uuid': str,
                'message': str (опционально),
                'error': str (опционально)
            }
        }
    """
    try:
        logger.info(f"[XUI_TRAFFIC] === Начало получения трафика для пользователя {telegram_id} ===")
        
        # Получаем данные пользователя из БД
        if not user_uuid or not user_email:
            logger.info(f"[XUI_TRAFFIC] Получение данных пользователя из БД...")
            user_row = await async_query_db(
                "SELECT xui_client_uuid, xui_client_email, REDACTED_CONFIG_VALUE_mode FROM users WHERE telegram_id = ?",
                (telegram_id,), 
                one=True
            )
            
            if not user_row:
                logger.warning(f"[XUI_TRAFFIC] Пользователь {telegram_id} не найден в БД")
                return {
                    'ok': False,
                    'error': 'Пользователь не найден',
                    'data': {
                        'total': {'up': 0, 'down': 0, 'total': 0, 'all_time': 0},
                        'servers': [],
                        'servers_count': 0,
                        'user_email': user_email or '',
                        'user_uuid': user_uuid or ''
                    }
                }
            
            user = dict(user_row)
            user_uuid = user_uuid or user.get('xui_client_uuid')
            user_email = user_email or user.get('xui_client_email')
            subscription_mode = user.get('REDACTED_CONFIG_VALUE_mode', 'single')
            
            logger.info(f"[XUI_TRAFFIC] Данные пользователя: uuid={user_uuid}, email={user_email}, mode={subscription_mode}")
        else:
            logger.info(f"[XUI_TRAFFIC] Используются переданные данные: uuid={user_uuid}, email={user_email}")
        
        if not user_uuid and not user_email:
            logger.warning(f"[XUI_TRAFFIC] У пользователя {telegram_id} нет данных 3X-UI")
            return {
                'ok': True,
                'data': {
                    'total': {'up': 0, 'down': 0, 'total': 0, 'all_time': 0},
                    'servers': [],
                    'servers_count': 0,
                    'user_email': user_email or '',
                    'user_uuid': user_uuid or '',
                    'message': 'У пользователя нет данных 3X-UI'
                }
            }
        
        # Получаем список серверов
        logger.info("[XUI_TRAFFIC] Загрузка списка серверов...")
        all_servers = await get_xui_servers_from_db()
        
        logger.info(f"[XUI_TRAFFIC] Загружено серверов из БД: {len(all_servers)}")
        if all_servers:
            logger.info(f"[XUI_TRAFFIC] Первые 3 сервера для проверки: {[{'id': s.get('id'), 'name': s.get('name'), 'is_location': s.get('is_location')} for s in all_servers[:3]]}")
        
        if not all_servers:
            logger.warning("[XUI_TRAFFIC] Список серверов пуст")
            return {
                'ok': True,
                'data': {
                    'total': {'up': 0, 'down': 0, 'total': 0, 'all_time': 0},
                    'servers': [],
                    'servers_count': 0,
                    'user_email': user_email or '',
                    'user_uuid': user_uuid or '',
                    'message': 'Серверы не настроены'
                }
            }
        
        logger.info(f"[XUI_TRAFFIC] Всего серверов в конфиге: {len(all_servers)}")
        
        # Детальное логирование всех серверов
        for idx, s in enumerate(all_servers):
            logger.info(f"[XUI_TRAFFIC] Сервер #{idx+1}: ID={s.get('id')}, name={s.get('name')}, is_location={s.get('is_location', False)}, тип is_location={type(s.get('is_location', False))}")
        
        logger.debug(f"[XUI_TRAFFIC] Список всех серверов: {[{'id': s.get('id'), 'name': s.get('name'), 'is_location': s.get('is_location', False)} for s in all_servers]}")
        
        # Для получения трафика обрабатываем ВСЕ серверы, независимо от флага is_location
        # Потому что пользователь может быть на любом из них
        active_servers = all_servers.copy()
        location_servers = [s for s in all_servers if s.get('is_location', False) is True]
        
        logger.info(f"[XUI_TRAFFIC] Всего серверов для обработки: {len(active_servers)}")
        logger.info(f"[XUI_TRAFFIC] Из них локаций: {len(location_servers)}")
        logger.info(f"[XUI_TRAFFIC] ID всех серверов: {[s.get('id') for s in active_servers]}")
        
        if location_servers:
            location_ids = [s.get('id') for s in location_servers]
            logger.debug(f"[XUI_TRAFFIC] Локации в списке: IDs={location_ids}")
        
        if not active_servers:
            logger.warning("[XUI_TRAFFIC] Нет активных серверов после фильтрации")
            return {
                'ok': True,
                'data': {
                    'total': {'up': 0, 'down': 0, 'total': 0, 'all_time': 0},
                    'servers': [],
                    'servers_count': 0,
                    'user_email': user_email or '',
                    'user_uuid': user_uuid or '',
                    'message': 'Нет активных серверов'
                }
            }
        
        server_ids = [s.get('id') for s in active_servers]
        server_names = [s.get('name', f'Сервер {s.get("id")}') for s in active_servers]
        logger.info(f"[XUI_TRAFFIC] Запрос трафика на {len(active_servers)} серверах: IDs={server_ids}, Names={server_names}")
        
        # Получаем трафик параллельно со всех серверов
        logger.info(f"[XUI_TRAFFIC] Вызов get_user_traffic_stats_multi: uuid={user_uuid}, email={user_email}")
        try:
            traffic_data = await xui_manager_instance.get_user_traffic_stats_multi(
                user_uuid=user_uuid or '',
                servers=active_servers,
                user_email=user_email
            )
            
            logger.info(f"[XUI_TRAFFIC] get_user_traffic_stats_multi вернул: тип={type(traffic_data)}, количество серверов={len(traffic_data) if isinstance(traffic_data, dict) else 0}")
            
            if isinstance(traffic_data, dict):
                logger.info(f"[XUI_TRAFFIC] Ключи в traffic_data: {list(traffic_data.keys())}")
                for server_id, stats in traffic_data.items():
                    if isinstance(stats, dict):
                        logger.debug(f"[XUI_TRAFFIC] Сервер {server_id}: up={stats.get('up', 0)}, down={stats.get('down', 0)}, all_time={stats.get('all_time') or stats.get('allTime', 0)}")
                    else:
                        logger.warning(f"[XUI_TRAFFIC] Сервер {server_id}: неожиданный тип данных {type(stats)}")
            else:
                logger.warning(f"[XUI_TRAFFIC] get_user_traffic_stats_multi вернул не dict: {type(traffic_data)}")
                
        except Exception as traffic_err:
            import traceback
            traffic_traceback = traceback.format_exc()
            logger.error(f"[XUI_TRAFFIC] Ошибка при получении трафика из xui_manager: {traffic_err}\n{traffic_traceback}")
            return {
                'ok': True,
                'data': {
                    'total': {'up': 0, 'down': 0, 'total': 0, 'all_time': 0},
                    'servers': [],
                    'servers_count': 0,
                    'user_email': user_email or '',
                    'user_uuid': user_uuid or '',
                    'error': f'Ошибка получения трафика: {str(traffic_err)}'
                }
            }
        
        # Формируем ответ с общей статистикой и деталями по серверам
        total_up = 0
        total_down = 0
        total_all_time = 0
        servers_details = []
        
        if not isinstance(traffic_data, dict):
            logger.warning(f"[XUI_TRAFFIC] traffic_data не является dict, преобразуем в пустой dict")
            traffic_data = {}
        
        # Обрабатываем данные по каждому серверу
        logger.info(f"[XUI_TRAFFIC] Обработка данных трафика для {len(traffic_data)} серверов из {len(active_servers)} активных...")
        logger.info(f"[XUI_TRAFFIC] Ключи в traffic_data: {list(traffic_data.keys())}")
        logger.info(f"[XUI_TRAFFIC] ID активных серверов: {[s.get('id') for s in active_servers]}")
        
        # Убеждаемся, что все активные серверы включены в результат
        processed_server_ids = set()
        
        for server_id, server_result in traffic_data.items():
            logger.debug(f"[XUI_TRAFFIC] Обработка сервера ID={server_id} (тип: {type(server_id)}), тип данных={type(server_result)}")
            # Проверяем структуру данных - может быть обернута в {'server_name', 'stats', 'error'}
            if isinstance(server_result, dict) and 'stats' in server_result:
                # Данные обернуты в структуру с ключами server_name, stats, error
                stats = server_result.get('stats')
                server_error = server_result.get('error')
                logger.debug(f"[XUI_TRAFFIC] Сервер {server_id}: данные обернуты, stats={type(stats)}, error={server_error}")
            else:
                # Данные напрямую - это и есть stats
                stats = server_result
                server_error = None
                logger.debug(f"[XUI_TRAFFIC] Сервер {server_id}: данные напрямую, stats={type(stats)}")
            try:
                # Добавляем server_id в разных форматах для надежного сравнения
                processed_server_ids.add(server_id)
                if isinstance(server_id, (int, str)):
                    try:
                        processed_server_ids.add(int(server_id))
                        processed_server_ids.add(str(server_id))
                    except (ValueError, TypeError):
                        pass
                
                # Находим имя сервера
                server_name = 'Неизвестный сервер'
                server_config = None
                # Нормализуем server_id для сравнения
                server_id_normalized = None
                try:
                    server_id_int = int(server_id) if isinstance(server_id, (int, str)) and str(server_id).isdigit() else None
                    server_id_str = str(server_id) if server_id else None
                except (ValueError, TypeError):
                    server_id_int = None
                    server_id_str = str(server_id) if server_id else None
                
                for s in active_servers:
                    s_id = s.get('id')
                    # Сравниваем в разных форматах
                    if (s_id == server_id or 
                        s_id == server_id_int or 
                        str(s_id) == server_id_str or
                        str(s_id) == str(server_id) or
                        int(s_id) == server_id_int if server_id_int and isinstance(s_id, (int, str)) and str(s_id).isdigit() else False):
                        server_name = s.get('name', f'Сервер {server_id}')
                        server_config = s
                        logger.debug(f"[XUI_TRAFFIC] Найдено имя сервера для ID {server_id}: {server_name}")
                        break
                
                if stats and isinstance(stats, dict):
                    # Логируем все ключи в stats для отладки
                    logger.debug(f"[XUI_TRAFFIC] Сервер {server_id}: ключи в stats: {list(stats.keys())}")
                    logger.debug(f"[XUI_TRAFFIC] Сервер {server_id}: значения last_online/allTime: last_online={stats.get('last_online')}, lastOnline={stats.get('lastOnline')}, all_time={stats.get('all_time')}, allTime={stats.get('allTime')}")
                    
                    # Безопасное извлечение числовых значений
                    try:
                        up_bytes = int(stats.get('up', 0) or 0)
                    except (ValueError, TypeError):
                        up_bytes = 0
                    
                    try:
                        down_bytes = int(stats.get('down', 0) or 0)
                    except (ValueError, TypeError):
                        down_bytes = 0
                    
                    try:
                        # Проверяем все возможные варианты названий поля
                        all_time_raw = stats.get('all_time') or stats.get('allTime') or stats.get('all_time_bytes') or 0
                        all_time_bytes = int(all_time_raw) if all_time_raw else 0
                        if all_time_bytes > 0:
                            logger.debug(f"[XUI_TRAFFIC] Сервер {server_id}: найден all_time={all_time_bytes} (raw={all_time_raw})")
                    except (ValueError, TypeError) as e:
                        logger.debug(f"[XUI_TRAFFIC] Сервер {server_id}: ошибка извлечения all_time: {e}")
                        all_time_bytes = 0
                    
                    total_up += up_bytes
                    total_down += down_bytes
                    total_all_time += all_time_bytes
                    
                    # Извлекаем все доступные поля с безопасной конвертацией дат
                    expiry_time = None
                    try:
                        expiry_raw = stats.get('expiry_time') or stats.get('expiryTime')
                        if expiry_raw and isinstance(expiry_raw, (int, float)) and expiry_raw > 0:
                            if expiry_raw < 1e12:  # секунды
                                expiry_time = datetime.fromtimestamp(expiry_raw, tz=timezone.utc).isoformat()
                            else:  # миллисекунды
                                expiry_time = datetime.fromtimestamp(expiry_raw / 1000, tz=timezone.utc).isoformat()
                    except (ValueError, TypeError, OSError) as e:
                        logger.debug(f"[XUI_TRAFFIC] Ошибка конвертации expiry_time для сервера {server_id}: {e}")
                        expiry_time = None
                    
                    last_online = None
                    try:
                        # Проверяем все возможные варианты названий поля
                        last_online_raw = stats.get('last_online') or stats.get('lastOnline') or stats.get('last_online_ms')
                        logger.debug(f"[XUI_TRAFFIC] Сервер {server_id}: попытка извлечения last_online, raw={last_online_raw}, тип={type(last_online_raw)}")
                        
                        if last_online_raw and isinstance(last_online_raw, (int, float)) and last_online_raw > 0:
                            # Если timestamp в миллисекундах (больше 1e12), конвертируем в секунды
                            if last_online_raw > 1e12:  # миллисекунды
                                last_online = datetime.fromtimestamp(last_online_raw / 1000, tz=timezone.utc).isoformat()
                                logger.info(f"[XUI_TRAFFIC] Сервер {server_id}: last_online конвертирован из миллисекунд: {last_online} (raw={last_online_raw})")
                            else:  # секунды
                                last_online = datetime.fromtimestamp(last_online_raw, tz=timezone.utc).isoformat()
                                logger.info(f"[XUI_TRAFFIC] Сервер {server_id}: last_online конвертирован из секунд: {last_online} (raw={last_online_raw})")
                        else:
                            logger.debug(f"[XUI_TRAFFIC] Сервер {server_id}: last_online_raw невалиден или равен 0: {last_online_raw}")
                    except (ValueError, TypeError, OSError) as e:
                        logger.warning(f"[XUI_TRAFFIC] Ошибка конвертации last_online для сервера {server_id}: {e}, raw={last_online_raw if 'last_online_raw' in locals() else 'N/A'}")
                        import traceback
                        logger.debug(f"[XUI_TRAFFIC] Traceback: {traceback.format_exc()}")
                        last_online = None
                    
                    server_detail = {
                        'server_id': int(server_id) if isinstance(server_id, (int, str)) and str(server_id).isdigit() else server_id,
                        'server_name': server_name,
                        'up': up_bytes,
                        'down': down_bytes,
                        'total': up_bytes + down_bytes,
                        'all_time': all_time_bytes if all_time_bytes > 0 else None,  # Устанавливаем None если 0, чтобы не отображать
                        'allTime': all_time_bytes if all_time_bytes > 0 else None,  # Добавляем также в camelCase для совместимости
                        'enable': bool(stats.get('enable', False)),
                        'expiry_time': expiry_time,
                        'last_online': last_online,  # Может быть None или ISO строка
                        'lastOnline': last_online,  # Добавляем также в camelCase для совместимости
                        'reset': int(stats.get('reset', 0) or 0),
                        'sub_id': stats.get('sub_id') or stats.get('subId'),
                        'inbound_id': stats.get('inbound_id') or stats.get('inboundId'),
                        'error': server_error or stats.get('error')
                    }
                    
                    logger.info(f"[XUI_TRAFFIC] Сервер {server_id} ({server_name}): up={up_bytes}, down={down_bytes}, all_time={all_time_bytes}, last_online={last_online}")
                    logger.debug(f"[XUI_TRAFFIC] Полный объект сервера {server_id}: all_time={server_detail.get('all_time')}, last_online={server_detail.get('last_online')}")
                    
                    servers_details.append(server_detail)
                else:
                    # Если данных нет, добавляем сервер с ошибкой
                    error_msg = server_error or ('Данные не получены' if stats is None else str(stats))
                    servers_details.append({
                        'server_id': int(server_id) if isinstance(server_id, (int, str)) and str(server_id).isdigit() else server_id,
                        'server_name': server_name,
                        'up': 0,
                        'down': 0,
                        'total': 0,
                        'all_time': 0,
                        'enable': False,
                        'expiry_time': None,
                        'last_online': None,
                        'reset': 0,
                        'sub_id': None,
                        'inbound_id': None,
                        'error': error_msg
                    })
                    logger.warning(f"[XUI_TRAFFIC] Сервер {server_id} ({server_name}): данные не получены, error={error_msg}")
                    
            except Exception as e:
                logger.error(f"[XUI_TRAFFIC] Ошибка обработки данных сервера {server_id}: {e}")
                import traceback
                logger.debug(f"[XUI_TRAFFIC] Traceback: {traceback.format_exc()}")
        
        # Добавляем серверы, для которых не было данных в traffic_data
        logger.info(f"[XUI_TRAFFIC] Обработано серверов из traffic_data: {len(processed_server_ids)}")
        logger.info(f"[XUI_TRAFFIC] Обработанные ID: {list(processed_server_ids)}")
        
        missing_servers = []
        for server in active_servers:
            server_id = server.get('id')
            # Проверяем как int и как str
            server_id_int = int(server_id) if isinstance(server_id, (int, str)) and str(server_id).isdigit() else server_id
            server_id_str = str(server_id)
            
            # Проверяем, был ли этот сервер обработан
            is_processed = (
                server_id in processed_server_ids or 
                server_id_int in processed_server_ids or 
                server_id_str in processed_server_ids
            )
            
            if not is_processed:
                server_name = server.get('name', f'Сервер {server_id}')
                missing_servers.append((server_id, server_name))
                servers_details.append({
                    'server_id': server_id_int if isinstance(server_id_int, int) else server_id,
                    'server_name': server_name,
                    'up': 0,
                    'down': 0,
                    'total': 0,
                    'all_time': 0,
                    'enable': False,
                    'expiry_time': None,
                    'last_online': None,
                    'reset': 0,
                    'sub_id': None,
                    'inbound_id': None,
                    'error': 'Сервер не вернул данные'
                })
                logger.warning(f"[XUI_TRAFFIC] Сервер {server_id} ({server_name}): не вернул данные из get_user_traffic_stats_multi")
        
        if missing_servers:
            logger.info(f"[XUI_TRAFFIC] Добавлено {len(missing_servers)} серверов без данных: {missing_servers}")
        
        logger.info(f"[XUI_TRAFFIC] Итого обработано серверов: {len(servers_details)}")
        logger.info(f"[XUI_TRAFFIC] Общий трафик: up={total_up}, down={total_down}, all_time={total_all_time}")
        logger.info(f"[XUI_TRAFFIC] === Завершение получения трафика для пользователя {telegram_id} ===")
        
        return {
            'ok': True,
            'data': {
                'total': {
                    'up': total_up,
                    'down': total_down,
                    'total': total_up + total_down,
                    'all_time': total_all_time
                },
                'servers': servers_details,
                'servers_count': len(servers_details),
                'user_email': user_email or '',
                'user_uuid': user_uuid or ''
            }
        }
        
    except Exception as e:
        import traceback
        error_traceback = traceback.format_exc()
        logger.error(f"[XUI_TRAFFIC] Критическая ошибка при получении трафика: {e}\n{error_traceback}")
        return {
            'ok': False,
            'error': str(e),
            'data': {
                'total': {'up': 0, 'down': 0, 'total': 0, 'all_time': 0},
                'servers': [],
                'servers_count': 0,
                'user_email': user_email or '',
                'user_uuid': user_uuid or ''
            }
        }

