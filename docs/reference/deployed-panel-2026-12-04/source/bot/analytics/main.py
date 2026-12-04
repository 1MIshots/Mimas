"""
FastAPI приложение для сервиса аналитики
"""
import asyncio
import os
from contextlib import asynccontextmanager
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from typing import Optional, Dict, Any, List
from loguru import logger
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.interval import IntervalTrigger

from settings import (
    API_HOST, API_PORT, TRAFFIC_UPDATE_INTERVAL, ONLINE_UPDATE_INTERVAL, 
    ANALYTICS_UPDATE_INTERVAL, ANALYTICS_CLEANUP_INTERVAL, ANALYTICS_RETAIN_CALENDAR_DAYS,
    LOG_FILE, LOG_LEVEL
)
from database import TrafficDB, OnlineDB, AnalyticsDB
from data_collector import DataCollector

# Настройка логирования
logger.remove()
logger.add(
    LOG_FILE,
    rotation="10 MB",
    retention="10 days",
    encoding="utf-8",
    level=LOG_LEVEL,
    enqueue=True,
    backtrace=True,
    diagnose=True
)
logger.add(
    lambda msg: print(msg, end=""),
    level=LOG_LEVEL,
    colorize=True
)


# Инициализация БД и коллектора
traffic_db = TrafficDB()
online_db = OnlineDB()
analytics_db = AnalyticsDB()
collector = DataCollector()

# Планировщик задач
scheduler = AsyncIOScheduler()


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Управление жизненным циклом приложения"""
    # Инициализация при запуске
    logger.info("Инициализация сервиса аналитики...")
    
    # Инициализация БД
    await traffic_db.init_db()
    await online_db.init_db()
    await analytics_db.init_db()

    # VACUUM всех трёх БД при старте — освобождает место после предыдущих сессий
    import aiosqlite as _aiosqlite
    from settings import TRAFFIC_DB_PATH, ONLINE_DB_PATH, ANALYTICS_DB_PATH
    for _db_path, _db_name in [
        (TRAFFIC_DB_PATH, "traffic.db"),
        (ONLINE_DB_PATH, "online.db"),
        (ANALYTICS_DB_PATH, "analytics.db"),
    ]:
        if _db_path.exists():
            try:
                async with _aiosqlite.connect(str(_db_path), timeout=60) as _db:
                    await _db.execute("PRAGMA journal_mode=WAL;")
                    await _db.execute("VACUUM;")
                logger.info(f"VACUUM выполнен для {_db_name}")
            except Exception as _e:
                logger.warning(f"VACUUM для {_db_name} не удался (не критично): {_e}")
        else:
            logger.debug(f"VACUUM пропущен: {_db_name} не существует")

    # Провайдер по умолчанию: если remnawave — сбор трафика/онлайна с 3X-UI не нужен.
    from settings import MAIN_DB_PATH
    _provider = 'xui'
    try:
        async with _aiosqlite.connect(f'file:{MAIN_DB_PATH}?mode=ro', uri=True, timeout=10) as _pdb:
            async with _pdb.execute("SELECT value FROM settings WHERE key='REDACTED_CONFIG_VALUE_provider'") as _pcur:
                _prow = await _pcur.fetchone()
                if _prow and _prow[0]:
                    _provider = str(_prow[0]).strip().lower()
    except Exception as _pe:
        logger.warning(f"Не удалось прочитать REDACTED_CONFIG_VALUE_provider (считаем xui): {_pe}")
    collect_enabled = _provider != 'remnawave'
    if not collect_enabled:
        logger.info("Провайдер 'remnawave' — задачи сбора трафика/онлайна 3X-UI НЕ запускаются")

    # Запуск планировщика задач (сбор данных 3X-UI — только если провайдер не remnawave)
    if collect_enabled:
        scheduler.add_job(
            collector.collect_all_traffic,
            trigger=IntervalTrigger(seconds=TRAFFIC_UPDATE_INTERVAL),
            id='collect_traffic',
            replace_existing=True,
            max_instances=1,
            coalesce=True,
        )

        scheduler.add_job(
            collector.collect_online_status,
            trigger=IntervalTrigger(seconds=ONLINE_UPDATE_INTERVAL),
            id='collect_online',
            replace_existing=True,
            max_instances=1,
            coalesce=True,
        )

        scheduler.add_job(
            collector.collect_daily_analytics,
            trigger=IntervalTrigger(seconds=ANALYTICS_UPDATE_INTERVAL),
            id='collect_analytics',
            replace_existing=True,
            max_instances=1,
            coalesce=True,
        )
    
    # Задача очистки старых данных из analytics.db
    async def cleanup_old_analytics():
        """Очистка старых снимков из analytics.db"""
        try:
            deleted_count = await analytics_db.cleanup_old_snapshots(
                retain_calendar_days=ANALYTICS_RETAIN_CALENDAR_DAYS
            )
            logger.info(f"Очистка аналитики завершена: удалено {deleted_count} записей")
        except Exception as e:
            logger.error(f"Ошибка очистки аналитики: {e}", exc_info=True)
    
    scheduler.add_job(
        cleanup_old_analytics,
        trigger=IntervalTrigger(seconds=ANALYTICS_CLEANUP_INTERVAL),
        id='cleanup_analytics',
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )
    
    scheduler.start()
    logger.info("Планировщик задач запущен")
    
    # Прогрев: очистка старых данных сразу при старте
    logger.info("Прогрев: очистка старых снимков...")
    try:
        deleted = await analytics_db.cleanup_old_snapshots(
            retain_calendar_days=ANALYTICS_RETAIN_CALENDAR_DAYS
        )
        logger.info(f"Прогрев: очистка завершена, удалено {deleted} записей")
    except Exception as e:
        logger.warning(f"Прогрев: очистка не удалась (не критично): {e}")

    # Прогрев: первый сбор данных сразу после запуска (только для не-remnawave)
    if collect_enabled:
        logger.info("Начало прогрева: сбор начальных данных...")
        try:
            await asyncio.gather(
                collector.collect_all_traffic(),
                collector.collect_online_status(),
                return_exceptions=True
            )
            logger.info("Прогрев завершен: начальные данные собраны")

            logger.info("Сохранение начальных данных в ежедневную аналитику...")
            await asyncio.gather(
                collector.collect_daily_analytics(),
                return_exceptions=True
            )

        except Exception as e:
            logger.error(f"Ошибка при прогреве: {e}", exc_info=True)
    
    yield
    
    # Остановка при завершении
    scheduler.shutdown()
    logger.info("Сервис аналитики остановлен")


# Создание FastAPI приложения
app = FastAPI(
    title="Analytics Service",
    description="Сервис для сбора аналитики с серверов 3X-UI",
    version="1.0.0",
    lifespan=lifespan
)

# CORS middleware для доступа из веб-админки
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # В продакшене указать конкретные домены
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# Модели ответов
class TrafficResponse(BaseModel):
    email: str
    total_up: int
    total_down: int
    total_traffic: int
    updated_at: str


class OnlineResponse(BaseModel):
    email: str
    online_count: int
    servers: List[Dict[str, Any]]


class AnalyticsResponse(BaseModel):
    email: str
    period: str
    total_up: int  # Потреблено upload за период
    total_down: int  # Потреблено download за период
    total_traffic: int  # Потреблено всего за период
    days_count: int
    avg_daily_traffic: int  # Среднее потребление в день
    today_total: Optional[int] = None  # Общий трафик на сегодня (для day)
    yesterday_total: Optional[int] = None  # Общий трафик на вчера (для day)
    note: Optional[str] = None  # Дополнительная информация


# API Endpoints

@app.get("/health")
async def health_check():
    """Проверка здоровья сервиса"""
    return {"status": "ok", "service": "analytics"}


@app.get("/api/traffic/{email:path}", response_model=TrafficResponse)
async def get_user_traffic(email: str):
    """Получить актуальный трафик пользователя по email"""
    traffic = await traffic_db.get_user_traffic(email)
    if not traffic:
        raise HTTPException(status_code=404, detail="Traffic data not found")
    return TrafficResponse(**traffic)


@app.get("/api/online/{email:path}", response_model=OnlineResponse)
async def get_user_online(email: str):
    """Получить онлайн статус пользователя по email"""
    servers = await online_db.get_user_online_servers(email)
    online_count = len(servers)
    
    return OnlineResponse(
        email=email,
        online_count=online_count,
        servers=[{"server_id": s["server_id"], "server_name": s["server_name"]} for s in servers]
    )


@app.get("/api/analytics/{email:path}", response_model=AnalyticsResponse)
async def get_user_analytics(email: str, period: str = "day"):
    """Получить аналитику пользователя за период по email"""
    if period not in ["day", "week", "month"]:
        raise HTTPException(status_code=400, detail="Period must be: day, week, or month")
    
    stats = await analytics_db.get_user_stats_period(email, period)
    return AnalyticsResponse(
        email=email,
        period=period,
        **stats
    )


# Дополнительные endpoints для совместимости с веб-админкой (по telegram_id)
@app.get("/api/traffic/by-telegram/{telegram_id}")
async def get_user_traffic_by_telegram(telegram_id: int):
    """Получить трафик пользователя по telegram_id (требует основную БД для маппинга)"""
    import aiosqlite
    from settings import MAIN_DB_PATH
    
    # Получаем email из основной БД
    email = None
    try:
        async with aiosqlite.connect(str(MAIN_DB_PATH), timeout=5) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT xui_client_email FROM users WHERE telegram_id = ?",
                (telegram_id,)
            ) as cursor:
                row = await cursor.fetchone()
                if row and row['xui_client_email']:
                    email = row['xui_client_email']
    except Exception as e:
        logger.debug(f"Ошибка получения email для telegram_id {telegram_id}: {e}")
    
    if not email:
        raise HTTPException(status_code=404, detail="User email not found")
    
    traffic = await traffic_db.get_user_traffic(email)
    if not traffic:
        raise HTTPException(status_code=404, detail="Traffic data not found")
    
    return {"telegram_id": telegram_id, **traffic}


@app.get("/api/online/by-telegram/{telegram_id}")
async def get_user_online_by_telegram(telegram_id: int):
    """Получить онлайн статус пользователя по telegram_id (требует основную БД для маппинга)"""
    import aiosqlite
    from settings import MAIN_DB_PATH
    
    # Получаем email из основной БД
    email = None
    limit_ip = 0
    try:
        async with aiosqlite.connect(str(MAIN_DB_PATH), timeout=5) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT xui_client_email, limit_ip FROM users WHERE telegram_id = ?",
                (telegram_id,)
            ) as cursor:
                row = await cursor.fetchone()
                if row:
                    email = row['xui_client_email']
                    limit_ip = row['limit_ip'] or 0
    except Exception as e:
        logger.debug(f"Ошибка получения email для telegram_id {telegram_id}: {e}")
    
    if not email:
        raise HTTPException(status_code=404, detail="User email not found")
    
    servers = await online_db.get_user_online_servers(email)
    online_count = len(servers)
    exceeds_limit = limit_ip > 0 and online_count > limit_ip
    
    return {
        "telegram_id": telegram_id,
        "email": email,
        "online_count": online_count,
        "exceeds_limit": exceeds_limit,
        "servers": [{"server_id": s["server_id"], "server_name": s["server_name"]} for s in servers]
    }


@app.post("/api/force-refresh")
async def force_refresh_traffic():
    """Принудительно запустить сбор трафика"""
    asyncio.create_task(collector.collect_all_traffic())
    asyncio.create_task(collector.collect_online_status())
    return {"status": "started", "message": "Запущен, данные обновятся через ~30 сек"}


@app.get("/stats")
async def get_service_stats():
    """Получить статистику работы сервиса"""
    traffic_count = len(await traffic_db.get_all_users_traffic())
    return {
        "traffic_users_count": traffic_count,
        "scheduler_running": scheduler.running,
        "jobs": [
            {
                "id": job.id,
                "next_run": str(job.next_run_time) if job.next_run_time else None
            }
            for job in scheduler.get_jobs()
        ]
    }


if __name__ == "__main__":
    import uvicorn
    # Используем прямой импорт app вместо строки, чтобы избежать конфликта с корневым main.py
    uvicorn.run(
        app,  # Используем объект app напрямую
        host=API_HOST,
        port=API_PORT,
        log_level="info"
    )
