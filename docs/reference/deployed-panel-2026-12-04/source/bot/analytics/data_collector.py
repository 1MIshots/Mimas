"""
Модуль для сбора данных с серверов 3X-UI
"""
import asyncio
import json
import aiosqlite
import sys
from pathlib import Path
from typing import Dict, List, Optional, Any, Tuple
from datetime import datetime, timezone, timedelta
from loguru import logger
# Пути
ANALYTICS_DIR = Path(__file__).parent
BASE_DIR = ANALYTICS_DIR.parent

# 1. Явно добавляем venv/site-packages ПЕРВЫМ — pip-пакеты имеют приоритет
#    над локальными папками проекта (py3xui/ и т.д.)
for _venv_sp in ANALYTICS_DIR.glob("venv/lib/python*/site-packages"):
    if str(_venv_sp) not in sys.path:
        sys.path.insert(0, str(_venv_sp))
    break

# 2. Корень проекта — в конец, для py3xui/ и других локальных модулей
if str(BASE_DIR) not in sys.path:
    sys.path.append(str(BASE_DIR))

# Импортируем py3xui (устанавливается через pip со всеми зависимостями)
from py3xui.async_api.async_api import AsyncApi

from settings import MAIN_DB_PATH, XUI_API_TIMEOUT, XUI_LOGIN_TIMEOUT, MAX_CONCURRENT_REQUESTS
from database import TrafficDB, OnlineDB, AnalyticsDB


class DataCollector:
    """Класс для сбора данных с серверов 3X-UI"""
    
    def __init__(self):
        self.traffic_db = TrafficDB()
        self.online_db = OnlineDB()
        self.analytics_db = AnalyticsDB()
        self.semaphore = asyncio.Semaphore(MAX_CONCURRENT_REQUESTS)
        # Кеш клиентов API: {cache_key: (client, created_at)}
        # TTL сессий: 180 минут (10800 секунд)
        self._api_clients_cache: Dict[str, Tuple[AsyncApi, datetime]] = {}
        self._session_ttl_seconds = 180 * 60  # 180 минут

    @staticmethod
    def servers_eligible_for_collection(servers: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Серверы 3X-UI, с которых собираем данные (исключаем явно отключённые в JSON)."""
        if not servers:
            return []
        out: List[Dict[str, Any]] = []
        for s in servers:
            if s.get('disabled'):
                continue
            if 'enabled' in s and s.get('enabled') is False:
                continue
            out.append(s)
        return out

    @staticmethod
    def _stats_lookup_maps(client_stats: List[Any]) -> Tuple[Dict[Any, Any], Dict[str, Any]]:
        """Индексы client_stats по id и email для O(1) сопоставления с клиентами из settings."""
        by_id: Dict[Any, Any] = {}
        by_email_lower: Dict[str, Any] = {}
        if not client_stats:
            return by_id, by_email_lower
        for stat in client_stats:
            sid = getattr(stat, "id", None)
            if sid is not None:
                by_id[sid] = stat
            em = getattr(stat, "email", None)
            if em:
                by_email_lower[str(em).lower()] = stat
        return by_id, by_email_lower

    @staticmethod
    def _coerce_server_id_online(server: Dict[str, Any]) -> int:
        """Целочисленный server_id для user_online."""
        raw = server.get("id")
        if isinstance(raw, bool):
            raw = None
        if isinstance(raw, int):
            return raw
        if isinstance(raw, str) and raw.strip().lstrip("-").isdigit():
            return int(raw.strip())
        try:
            return int(raw)
        except (TypeError, ValueError):
            return abs(hash(str(server.get("name", "srv")))) % (2**31 - 1)

    async def get_servers_from_main_db(self) -> List[Dict[str, Any]]:
        """Получить список серверов из основной БД"""
        if not MAIN_DB_PATH.exists():
            logger.error(f"Основная БД не найдена: {MAIN_DB_PATH}")
            return []
        
        try:
            async with aiosqlite.connect(str(MAIN_DB_PATH), timeout=10) as db:
                await db.execute("PRAGMA journal_mode=WAL;")
                await db.execute("PRAGMA cache_size=-32000;")  # 32 MB кеша
                await db.execute("PRAGMA temp_store=MEMORY;")
                db.row_factory = aiosqlite.Row
                async with db.execute(
                    "SELECT value FROM settings WHERE key = 'xui_servers'"
                ) as cursor:
                    row = await cursor.fetchone()
                    if row and row['value']:
                        servers = json.loads(row['value'])
                        if isinstance(servers, list):
                            logger.debug(f"Загружено {len(servers)} серверов из основной БД")
                            return servers
        except json.JSONDecodeError as e:
            logger.error(f"Ошибка парсинга JSON серверов: {e}")
        except Exception as e:
            logger.error(f"Ошибка получения серверов из основной БД: {e}")
        return []
    
    async def get_all_clients_from_server(self, server: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Получить список всех клиентов с сервера через inbound.get_list() (со статистикой)"""
        client = await self.get_client_api(server)
        if not client:
            logger.warning(f"Не удалось подключиться к серверу {server.get('name')} для получения клиентов")
            return []
        
        clients_list = []
        server_name = server.get('name', 'Unknown')
        
        try:
            logger.debug(f"Сервер {server_name}: получаем инбаунды со статистикой клиентов...")
            all_inbounds = await client.inbound.get_list()
            logger.info(f"Сервер {server_name}: инбаундов {len(all_inbounds)}")
            
            for inbound in all_inbounds:
                inbound_id = getattr(inbound, 'id', '?')
                inbound_remark = getattr(inbound, 'remark', '') or getattr(inbound, 'tag', '') or f'ID {inbound_id}'
                
                clients_from_settings = []
                if hasattr(inbound, 'settings') and inbound.settings:
                    if hasattr(inbound.settings, 'clients') and inbound.settings.clients:
                        clients_from_settings = inbound.settings.clients
                
                client_stats = []
                if hasattr(inbound, 'client_stats') and inbound.client_stats:
                    client_stats = inbound.client_stats
                
                logger.debug(
                    f"Сервер {server_name}, inbound {inbound_id} ({inbound_remark}): "
                    f"{len(clients_from_settings)} клиентов в settings, {len(client_stats)} в clientStats"
                )
                
                by_id, by_email_l = self._stats_lookup_maps(client_stats)

                for client_obj in clients_from_settings:
                    email = getattr(client_obj, 'email', None)
                    if not email:
                        continue
                    
                    client_id = getattr(client_obj, 'id', None)
                    
                    stat = None
                    if client_id is not None and client_id in by_id:
                        stat = by_id[client_id]
                    else:
                        stat = by_email_l.get(str(email).lower())
                    
                    up = down = 0
                    if stat is not None:
                        up = getattr(stat, 'up', 0) or 0
                        down = getattr(stat, 'down', 0) or 0
                    
                    clients_list.append({
                        'email': email,
                        'id': client_id,
                        'uuid': client_id,
                        'up': up,
                        'down': down
                    })
            
            logger.info(f"Сервер {server_name}: собрано клиентов {len(clients_list)}")
                    
        except Exception as e:
            logger.error(f"Ошибка получения клиентов с сервера {server_name}: {e}", exc_info=True)
            # Инвалидируем кеш при ошибке, возможно сессия истекла
            self._invalidate_server_cache(server)
        
        return clients_list
    
    def _get_cache_key(self, server: Dict[str, Any]) -> str:
        """Генерирует уникальный ключ кеша для сервера"""
        url = server.get('url', '')
        if not url.startswith('http'):
            url = f"https://{url}"
        port = server.get('port', 8443)
        username = server.get('username', '')
        secret_path = server.get('secret_path', '')
        # Ключ на основе URL, порта, username и secret_path
        return f"{url}:{port}:{username}:{secret_path}"
    
    async def _is_session_valid(self, client: AsyncApi) -> bool:
        """Проверяет валидность сессии через легкий API запрос"""
        try:
            # Используем get_status() как легкий запрос для проверки сессии
            await asyncio.wait_for(client.server.get_status(), timeout=5.0)
            return True
        except (asyncio.TimeoutError, Exception) as e:
            logger.debug(f"Сессия невалидна: {e}")
            return False
    
    async def get_client_api(self, server: Dict[str, Any]) -> Optional[AsyncApi]:
        """Получить или создать клиент API для сервера с кешированием сессий"""
        cache_key = self._get_cache_key(server)
        server_name = server.get('name', 'Unknown')
        
        # Проверяем кеш
        if cache_key in self._api_clients_cache:
            client, created_at = self._api_clients_cache[cache_key]
            age_seconds = (datetime.now(timezone.utc) - created_at).total_seconds()
            
            # Если сессия не истекла, проверяем валидность
            if age_seconds < self._session_ttl_seconds:
                if await self._is_session_valid(client):
                    logger.debug(f"Используем кешированную сессию для сервера {server_name} (возраст: {age_seconds:.0f}с)")
                    return client
                else:
                    # Сессия невалидна, удаляем из кеша
                    logger.info(f"Сессия для сервера {server_name} невалидна, создаем новую")
                    del self._api_clients_cache[cache_key]
            else:
                # Сессия истекла по TTL
                logger.debug(f"Сессия для сервера {server_name} истекла (TTL), создаем новую")
                del self._api_clients_cache[cache_key]
        
        # Создаем новый клиент
        try:
            url = server.get('url', '')
            if not url.startswith('http'):
                url = f"https://{url}"
            
            api_url = f"{url}:{server.get('port', 8443)}"
            if server.get('secret_path'):
                api_url += f"/{server['secret_path'].strip('/')}"
            
            client = AsyncApi(
                api_url,
                server.get('username', ''),
                server.get('password', ''),
                use_tls_verify=False,
                timeout=XUI_API_TIMEOUT
            )
            
            # Логин с таймаутом
            await asyncio.wait_for(client.login(), timeout=XUI_LOGIN_TIMEOUT)
            
            # Сохраняем в кеш
            self._api_clients_cache[cache_key] = (client, datetime.now(timezone.utc))
            logger.debug(f"Создана новая сессия для сервера {server_name}, добавлена в кеш")
            
            return client
        except asyncio.TimeoutError:
            logger.warning(f"Таймаут подключения к серверу {server_name}")
            return None
        except Exception as e:
            logger.error(f"Ошибка создания клиента для {server_name}: {e}")
            # Удаляем из кеша при ошибке, если был там
            self._api_clients_cache.pop(cache_key, None)
            return None
    
    def _invalidate_server_cache(self, server: Dict[str, Any]):
        """Инвалидирует кеш для конкретного сервера (при ошибках)"""
        cache_key = self._get_cache_key(server)
        if cache_key in self._api_clients_cache:
            del self._api_clients_cache[cache_key]
            logger.debug(f"Кеш для сервера {server.get('name', 'Unknown')} инвалидирован")
    
    def _cleanup_expired_sessions(self):
        """Очищает истекшие сессии из кеша"""
        now = datetime.now(timezone.utc)
        expired_keys = []
        for cache_key, (client, created_at) in self._api_clients_cache.items():
            age_seconds = (now - created_at).total_seconds()
            if age_seconds >= self._session_ttl_seconds:
                expired_keys.append(cache_key)
        
        for key in expired_keys:
            del self._api_clients_cache[key]
        
        if expired_keys:
            logger.debug(f"Очищено {len(expired_keys)} истекших сессий из кеша")
    
    async def _fetch_clients_for_server_traffic(
        self, server: Dict[str, Any]
    ) -> Tuple[str, str, List[Dict[str, Any]]]:
        """Один сервер: inbound.get_list под семафором (параллельно с другими панелями)."""
        async with self.semaphore:
            server_name = server.get("name", "Unknown")
            server_id = str(server.get("id", server_name))
            clients = await self.get_all_clients_from_server(server)
            logger.info(f"Сервер {server_name}: получено клиентов из API: {len(clients)}")
            return server_id, server_name, clients

    async def collect_all_traffic(self):
        """Собрать трафик всех клиентов со всех серверов (по email от 3X-UI).

        Панели опрашиваются параллельно (семафор), SQLite — батчами.
        """
        logger.info("Начало сбора трафика")
        
        self._cleanup_expired_sessions()
        
        servers = self.servers_eligible_for_collection(await self.get_servers_from_main_db())

        if not servers:
            logger.warning("Нет доступных серверов 3X-UI для сбора трафика — пропуск")
            return

        logger.info(f"Сбор трафика с {len(servers)} серверов (параллельно, до {MAX_CONCURRENT_REQUESTS} одновременно)")
        logger.debug(f"Серверы: {[s.get('name', 'Unknown') for s in servers]}")
        
        traffic_aggregation: Dict[str, Dict[str, int]] = {}
        total_clients_found = 0
        per_server_traffic: Dict[str, Dict[str, Any]] = {}

        raw_results = await asyncio.gather(
            *[self._fetch_clients_for_server_traffic(s) for s in servers],
            return_exceptions=True,
        )

        for item in raw_results:
            if isinstance(item, Exception):
                logger.error(f"Ошибка задачи сбора трафика с сервера: {item}", exc_info=True)
                continue
            server_id, server_name, clients = item
            if not clients:
                logger.warning(f"Сервер {server_name}: клиенты не найдены")
                continue

            total_clients_found += len(clients)

            for client_info in clients:
                email = client_info["email"]
                up = client_info.get("up", 0) or 0
                down = client_info.get("down", 0) or 0

                if not email:
                    continue

                if email not in traffic_aggregation:
                    traffic_aggregation[email] = {"up": 0, "down": 0}
                traffic_aggregation[email]["up"] += up
                traffic_aggregation[email]["down"] += down

                if email not in per_server_traffic:
                    per_server_traffic[email] = {}
                per_server_traffic[email][server_id] = {
                    "up": up,
                    "down": down,
                    "server_name": server_name,
                }

        logger.info(
            f"Всего строк клиентов с панелей: {total_clients_found}, "
            f"уникальных email: {len(traffic_aggregation)}"
        )

        agg_rows = [
            (email, t["up"], t["down"]) for email, t in traffic_aggregation.items()
        ]
        server_rows: List[Tuple[str, str, str, int, int]] = []
        for email, servers_data in per_server_traffic.items():
            for sid, data in servers_data.items():
                server_rows.append(
                    (email, sid, data["server_name"], data["up"], data["down"])
                )

        try:
            await self.traffic_db.bulk_replace_user_traffic(agg_rows)
        except Exception as e:
            logger.error(f"Ошибка массового сохранения user_traffic: {e}", exc_info=True)

        try:
            await self.traffic_db.bulk_replace_server_traffic(server_rows)
        except Exception as e:
            logger.debug(f"Ошибка массового сохранения user_traffic_per_server: {e}")

        logger.info(f"Сбор трафика завершен. Записано агрегатов: {len(agg_rows)}, per-server строк: {len(server_rows)}")
    
    async def collect_online_status(self):
        """Собрать онлайн статус всех клиентов со всех серверов (по email от 3X-UI)"""
        logger.info("Начало сбора онлайн статуса")
        
        # Очищаем истекшие сессии перед началом сбора
        self._cleanup_expired_sessions()
        
        servers = self.servers_eligible_for_collection(await self.get_servers_from_main_db())

        if not servers:
            logger.warning("Нет доступных серверов 3X-UI для сбора онлайн статуса — пропуск")
            return

        logger.info(f"Сбор онлайн статуса с {len(servers)} серверов")

        async def collect_server_online(server: Dict[str, Any]) -> List[Tuple[str, int, str]]:
            async with self.semaphore:
                client = await self.get_client_api(server)
                if not client:
                    return []
                server_name = server.get("name", "Unknown")
                sid_int = self._coerce_server_id_online(server)
                try:
                    online_emails = await client.client.online()
                    if not online_emails:
                        return []
                    rows_local: List[Tuple[str, int, str]] = []
                    for email in online_emails:
                        if email:
                            rows_local.append((email, sid_int, server_name))
                    return rows_local
                except Exception as e:
                    logger.debug(
                        f"Ошибка сбора онлайн статуса с сервера {server.get('name')}: {e}"
                    )
                    self._invalidate_server_cache(server)
                    return []

        raw = await asyncio.gather(
            *[collect_server_online(s) for s in servers],
            return_exceptions=True,
        )
        online_rows: List[Tuple[str, int, str]] = []
        for part in raw:
            if isinstance(part, Exception):
                logger.error(f"Ошибка задачи онлайна: {part}", exc_info=True)
                continue
            online_rows.extend(part)

        try:
            await self.online_db.bulk_replace_user_online(online_rows)
        except Exception as e:
            logger.error(f"Ошибка массового сохранения онлайна: {e}", exc_info=True)

        await self.online_db.cleanup_old_records(max_age_minutes=10)

        logger.info(f"Сбор онлайн статуса завершен. Записей: {len(online_rows)}")
    
    async def collect_daily_analytics(self):
        """Собрать ежедневную аналитику (вызывается каждый час)
        
        Оптимизация: Используем данные из traffic.db, которые уже собираются каждые 10 минут.
        Это позволяет минимизировать количество запросов к API серверов.
        
        Сохраняет снимок текущего трафика за текущий день. Если данные уже есть за сегодня,
        они обновляются (INSERT OR REPLACE).
        
        ВАЖНО: Сохраняются снимки общего (накопительного) трафика. Для расчета потребления за сутки
        используется разница между снимками за разные дни (сегодня - вчера).
        """
        logger.info("Начало сбора ежедневной аналитики")

        servers = self.servers_eligible_for_collection(await self.get_servers_from_main_db())
        if not servers:
            logger.warning("Нет доступных серверов 3X-UI — пропуск ежедневной аналитики")
            return

        # Получаем актуальный трафик из traffic.db (уже агрегированный со всех серверов)
        all_traffic = await self.traffic_db.get_all_users_traffic()
        
        if not all_traffic:
            logger.warning("Нет данных трафика для сохранения ежедневной аналитики (traffic.db пуста)")
            logger.info("Подсказка: убедитесь, что сбор трафика работает корректно")
            return
        
        today = datetime.now(timezone.utc).date().isoformat()
        yesterday = (datetime.now(timezone.utc).date() - timedelta(days=1)).isoformat()

        logger.info(f"Сохраняем ежедневную аналитику для {len(all_traffic)} клиентов за дату {today}")
        logger.info("Примечание: сохраняются снимки общего трафика. Потребление за сутки = разница с предыдущим днем")

        snapshots: List[Tuple[str, str, int, int]] = []
        skipped_no_email = 0
        for user_traffic in all_traffic:
            email = user_traffic.get("email")
            if not email:
                skipped_no_email += 1
                logger.warning(f"Пропущен клиент без email: {user_traffic}")
                continue
            total_up = user_traffic.get("total_up", 0) or 0
            total_down = user_traffic.get("total_down", 0) or 0
            snapshots.append((email, today, total_up, total_down))

        if skipped_no_email:
            logger.warning(f"Ежедневная аналитика: пропущено записей без email: {skipped_no_email}")

        emails_for_prev = [s[0] for s in snapshots]
        prev_by_email: Dict[str, Any] = {}
        try:
            prev_by_email = await self.analytics_db.get_latest_traffic_snapshots_for_date(
                emails_for_prev, yesterday
            )
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning(f"Не удалось загрузить снимки за вчера ({yesterday}) батчем: {e}")

        for email, _today, total_up, total_down in snapshots[:3]:
            prev_traffic = prev_by_email.get(email)
            if prev_traffic:
                consumed = max(
                    0,
                    (total_up + total_down) - (prev_traffic.get("total_traffic", 0) or 0),
                )
                logger.debug(
                    f"Сохранена аналитика для {email}: общий={total_up + total_down}, потреблено за день={consumed}"
                )
            else:
                logger.debug(
                    f"Сохранена аналитика для {email}: общий={total_up + total_down} (нет данных за вчера)"
                )

        saved_count = 0
        error_count = 0
        try:
            await self.analytics_db.bulk_save_daily_traffic(snapshots)
            saved_count = len(snapshots)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            error_count = len(snapshots)
            logger.error(f"Ошибка массового сохранения ежедневной аналитики: {e}", exc_info=True)

        logger.info(
            f"Ежедневная аналитика сохранена: {saved_count} успешно, {error_count} ошибок из {len(all_traffic)} клиентов"
        )

        if saved_count == 0:
            logger.warning("Внимание: не удалось сохранить ни одной записи в analytics.db. Проверьте логи выше.")

        # Снимки per-server (из user_traffic_per_server)
        try:
            async with aiosqlite.connect(str(self.traffic_db.db_path), timeout=10) as db:
                db.row_factory = aiosqlite.Row
                async with db.execute(
                    "SELECT email, server_id, server_name, total_up, total_down FROM user_traffic_per_server"
                ) as cursor:
                    rows = await cursor.fetchall()
            for row in rows:
                try:
                    await self.analytics_db.save_server_daily_traffic(
                        row['email'], row['server_id'], row['server_name'],
                        today, row['total_up'], row['total_down']
                    )
                except Exception:
                    pass
            if rows:
                logger.debug(f"Сохранено {len(rows)} per-server снимков в analytics.db")
        except Exception as e:
            logger.debug(f"Ошибка сохранения per-server снимков: {e}")
