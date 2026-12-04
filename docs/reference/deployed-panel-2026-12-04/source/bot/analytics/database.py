"""
Модуль для работы с базами данных аналитики
"""
import aiosqlite
from pathlib import Path
from typing import Optional, List, Dict, Any, Tuple
from datetime import datetime, timezone, timedelta
from loguru import logger

from settings import TRAFFIC_DB_PATH, ONLINE_DB_PATH, ANALYTICS_DB_PATH


class TrafficDB:
    """Работа с БД актуального трафика"""
    
    def __init__(self, db_path: Path = TRAFFIC_DB_PATH):
        self.db_path = db_path
    
    async def init_db(self):
        """Инициализация БД"""
        async with aiosqlite.connect(self.db_path) as db:
            # Оптимизация SQLite для производительности
            await db.execute("PRAGMA cache_size=-64000;")  # 64 MB кеша
            await db.execute("PRAGMA temp_store=MEMORY;")
            await db.execute("PRAGMA mmap_size=268435456;")  # 256 MB memory-mapped I/O
            
            await db.execute("""
                CREATE TABLE IF NOT EXISTS user_traffic (
                    email TEXT PRIMARY KEY,
                    total_up INTEGER NOT NULL DEFAULT 0,
                    total_down INTEGER NOT NULL DEFAULT 0,
                    total_traffic INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL
                )
            """)
            await db.execute("CREATE INDEX IF NOT EXISTS idx_updated_at ON user_traffic(updated_at)")
            await db.execute("CREATE INDEX IF NOT EXISTS idx_email ON user_traffic(email)")

            # Таблица 3X-UI трафик по серверам (email + server_id)
            await db.execute("""
                CREATE TABLE IF NOT EXISTS user_traffic_per_server (
                    email TEXT NOT NULL,
                    server_id TEXT NOT NULL,
                    server_name TEXT NOT NULL DEFAULT '',
                    total_up INTEGER NOT NULL DEFAULT 0,
                    total_down INTEGER NOT NULL DEFAULT 0,
                    total_traffic INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (email, server_id)
                )
            """)
            await db.execute("CREATE INDEX IF NOT EXISTS idx_tps_email ON user_traffic_per_server(email)")
            await db.execute("CREATE INDEX IF NOT EXISTS idx_tps_server ON user_traffic_per_server(server_id)")

            await db.commit()
            logger.info(f"Инициализирована БД трафика: {self.db_path}")
    
    async def update_user_traffic(self, email: str, total_up: int, total_down: int):
        """Обновить трафик пользователя по email"""
        total_traffic = total_up + total_down
        updated_at = datetime.now(timezone.utc).isoformat()
        
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute("""
                INSERT OR REPLACE INTO user_traffic 
                (email, total_up, total_down, total_traffic, updated_at)
                VALUES (?, ?, ?, ?, ?)
            """, (email, total_up, total_down, total_traffic, updated_at))
            await db.commit()

    async def bulk_replace_user_traffic(self, rows: List[Tuple[str, int, int]]) -> None:
        """Массовое обновление агрегированного трафика одной транзакцией.

        rows: (email, total_up, total_down).
        """
        if not rows:
            return
        updated_at = datetime.now(timezone.utc).isoformat()
        payload = [
            (email, total_up, total_down, total_up + total_down, updated_at)
            for email, total_up, total_down in rows
        ]
        async with aiosqlite.connect(self.db_path, timeout=120) as db:
            await db.execute("PRAGMA journal_mode=WAL;")
            await db.execute("PRAGMA busy_timeout=60000;")
            await db.execute("BEGIN")
            try:
                await db.executemany(
                    """
                    INSERT OR REPLACE INTO user_traffic
                    (email, total_up, total_down, total_traffic, updated_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    payload,
                )
                await db.commit()
            except Exception:
                await db.rollback()
                raise
    
    async def get_user_traffic(self, email: str) -> Optional[Dict[str, Any]]:
        """Получить трафик пользователя по email"""
        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT * FROM user_traffic WHERE email = ?",
                (email,)
            ) as cursor:
                row = await cursor.fetchone()
                if row:
                    return {
                        'email': row['email'],
                        'total_up': row['total_up'],
                        'total_down': row['total_down'],
                        'total_traffic': row['total_traffic'],
                        'updated_at': row['updated_at']
                    }
                return None
    
    async def get_all_users_traffic(self) -> List[Dict[str, Any]]:
        """Получить трафик всех пользователей"""
        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute("SELECT * FROM user_traffic ORDER BY email") as cursor:
                rows = await cursor.fetchall()
                return [dict(row) for row in rows]

    # ── Per-server (3X-UI) ────────────────────────────────────────────────────

    async def update_server_traffic(
        self, email: str, server_id: str, server_name: str, up: int, down: int
    ):
        """Обновить трафик пользователя на конкретном сервере 3X-UI"""
        total = up + down
        updated_at = datetime.now(timezone.utc).isoformat()
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute("""
                INSERT OR REPLACE INTO user_traffic_per_server
                (email, server_id, server_name, total_up, total_down, total_traffic, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (email, server_id, server_name, up, down, total, updated_at))
            await db.commit()

    async def bulk_replace_server_traffic(
        self, rows: List[Tuple[str, str, str, int, int]]
    ) -> None:
        """Массовое обновление трафика по серверам одной транзакцией.

        rows: (email, server_id, server_name, total_up, total_down).
        """
        if not rows:
            return
        updated_at = datetime.now(timezone.utc).isoformat()
        payload = [
            (email, server_id, server_name, up, down, up + down, updated_at)
            for email, server_id, server_name, up, down in rows
        ]
        async with aiosqlite.connect(self.db_path, timeout=120) as db:
            await db.execute("PRAGMA journal_mode=WAL;")
            await db.execute("PRAGMA busy_timeout=60000;")
            await db.execute("BEGIN")
            try:
                await db.executemany(
                    """
                    INSERT OR REPLACE INTO user_traffic_per_server
                    (email, server_id, server_name, total_up, total_down, total_traffic, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    payload,
                )
                await db.commit()
            except Exception:
                await db.rollback()
                raise

    async def get_user_servers_traffic(self, email: str) -> List[Dict[str, Any]]:
        """Получить трафик пользователя по серверам 3X-UI"""
        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute("""
                SELECT server_id, server_name, total_up, total_down, total_traffic, updated_at
                FROM user_traffic_per_server WHERE email = ?
                ORDER BY total_traffic DESC
            """, (email,)) as cursor:
                return [dict(r) for r in await cursor.fetchall()]


class OnlineDB:
    """Работа с БД онлайн статуса"""
    
    def __init__(self, db_path: Path = ONLINE_DB_PATH):
        self.db_path = db_path
    
    async def init_db(self):
        """Инициализация БД"""
        async with aiosqlite.connect(self.db_path) as db:
            # Оптимизация SQLite для производительности
            await db.execute("PRAGMA cache_size=-32000;")  # 32 MB кеша
            await db.execute("PRAGMA temp_store=MEMORY;")
            await db.execute("PRAGMA mmap_size=134217728;")  # 128 MB memory-mapped I/O
            
            await db.execute("""
                CREATE TABLE IF NOT EXISTS user_online (
                    email TEXT NOT NULL,
                    server_id INTEGER NOT NULL,
                    server_name TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (email, server_id)
                )
            """)
            await db.execute("CREATE INDEX IF NOT EXISTS idx_email ON user_online(email)")
            await db.execute("CREATE INDEX IF NOT EXISTS idx_updated_at ON user_online(updated_at)")
            
            await db.commit()
            logger.info(f"Инициализирована БД онлайн статуса: {self.db_path}")
    
    async def update_user_online(self, email: str, server_id: int, server_name: str):
        """Обновить онлайн статус пользователя на сервере по email"""
        updated_at = datetime.now(timezone.utc).isoformat()
        
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute("""
                INSERT OR REPLACE INTO user_online 
                (email, server_id, server_name, updated_at)
                VALUES (?, ?, ?, ?)
            """, (email, server_id, server_name, updated_at))
            await db.commit()

    async def bulk_replace_user_online(
        self, rows: List[Tuple[str, int, str]]
    ) -> None:
        """Массовая запись онлайна одной транзакцией.

        rows: (email, server_id, server_name).
        """
        if not rows:
            return
        updated_at = datetime.now(timezone.utc).isoformat()
        payload = [(email, sid, sname, updated_at) for email, sid, sname in rows]
        async with aiosqlite.connect(self.db_path, timeout=120) as db:
            await db.execute("PRAGMA journal_mode=WAL;")
            await db.execute("PRAGMA busy_timeout=60000;")
            await db.execute("BEGIN")
            try:
                await db.executemany(
                    """
                    INSERT OR REPLACE INTO user_online
                    (email, server_id, server_name, updated_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    payload,
                )
                await db.commit()
            except Exception:
                await db.rollback()
                raise
    
    async def clear_user_online(self, email: str):
        """Очистить онлайн статус пользователя (удалить все записи)"""
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute("DELETE FROM user_online WHERE email = ?", (email,))
            await db.commit()
    
    async def get_user_online_servers(self, email: str) -> List[Dict[str, Any]]:
        """Получить список серверов, на которых пользователь онлайн"""
        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT server_id, server_name, updated_at FROM user_online WHERE email = ?",
                (email,)
            ) as cursor:
                rows = await cursor.fetchall()
                return [dict(row) for row in rows]
    
    async def get_user_online_count(self, email: str) -> int:
        """Получить количество серверов, на которых пользователь онлайн"""
        async with aiosqlite.connect(self.db_path) as db:
            async with db.execute(
                "SELECT COUNT(*) FROM user_online WHERE email = ?",
                (email,)
            ) as cursor:
                row = await cursor.fetchone()
                return row[0] if row else 0
    
    async def cleanup_old_records(self, max_age_minutes: int = 10):
        """Удалить записи старше указанного времени"""
        cutoff_time = datetime.now(timezone.utc).timestamp() - (max_age_minutes * 60)
        cutoff_iso = datetime.fromtimestamp(cutoff_time, tz=timezone.utc).isoformat()
        
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                "DELETE FROM user_online WHERE updated_at < ?",
                (cutoff_iso,)
            )
            await db.commit()
    

class AnalyticsDB:
    """Работа с БД ежедневной аналитики"""
    
    def __init__(self, db_path: Path = ANALYTICS_DB_PATH):
        self.db_path = db_path
    
    async def init_db(self):
        """Инициализация БД"""
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute("PRAGMA journal_mode=WAL;")
            await db.execute("PRAGMA synchronous=NORMAL;")
            await db.execute("PRAGMA busy_timeout=30000;")
            await db.execute("PRAGMA cache_size=-128000;")
            await db.execute("PRAGMA temp_store=MEMORY;")
            await db.execute("PRAGMA mmap_size=536870912;")
            
            # Создаем таблицу без UNIQUE constraint (теперь сохраняем все снимки)
            await db.execute("""
                CREATE TABLE IF NOT EXISTS daily_traffic (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    email TEXT NOT NULL,
                    date TEXT NOT NULL,
                    total_up INTEGER NOT NULL DEFAULT 0,
                    total_down INTEGER NOT NULL DEFAULT 0,
                    total_traffic INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL
                )
            """)
            
            # Миграция: удаляем старый UNIQUE constraint, если он существует
            # SQLite не поддерживает DROP CONSTRAINT напрямую, поэтому создаем новую таблицу
            try:
                # Проверяем, есть ли старая таблица с UNIQUE
                async with db.execute("""
                    SELECT sql FROM sqlite_master 
                    WHERE type='table' AND name='daily_traffic'
                """) as cursor:
                    old_sql = await cursor.fetchone()
                    if old_sql and 'UNIQUE(email, date)' in old_sql[0]:
                        logger.info("Обнаружена старая структура таблицы с UNIQUE constraint, выполняем миграцию...")
                        # Создаем временную таблицу с новой структурой
                        await db.execute("""
                            CREATE TABLE IF NOT EXISTS daily_traffic_new (
                                id INTEGER PRIMARY KEY AUTOINCREMENT,
                                email TEXT NOT NULL,
                                date TEXT NOT NULL,
                                total_up INTEGER NOT NULL DEFAULT 0,
                                total_down INTEGER NOT NULL DEFAULT 0,
                                total_traffic INTEGER NOT NULL DEFAULT 0,
                                created_at TEXT NOT NULL
                            )
                        """)
                        # Копируем данные (берем последний снимок для каждой комбинации email+date)
                        await db.execute("""
                            INSERT INTO daily_traffic_new 
                            SELECT * FROM daily_traffic
                            WHERE id IN (
                                SELECT MAX(id) FROM daily_traffic
                                GROUP BY email, date
                            )
                        """)
                        # Удаляем старую таблицу
                        await db.execute("DROP TABLE daily_traffic")
                        # Переименовываем новую таблицу
                        await db.execute("ALTER TABLE daily_traffic_new RENAME TO daily_traffic")
                        logger.info("Миграция завершена успешно")
            except Exception as e:
                logger.warning(f"Ошибка при миграции таблицы (возможно, уже обновлена): {e}")
            
            await db.execute("CREATE INDEX IF NOT EXISTS idx_email_date ON daily_traffic(email, date)")
            await db.execute("CREATE INDEX IF NOT EXISTS idx_email_date_created ON daily_traffic(email, date, created_at)")
            await db.execute("CREATE INDEX IF NOT EXISTS idx_date ON daily_traffic(date)")
            # Оптимизированный индекс для запроса get_daily_consumption_by_emails (email IN + date IN + ORDER BY)
            await db.execute("CREATE INDEX IF NOT EXISTS idx_daily_email_date_created_optimized ON daily_traffic(email, date DESC, created_at ASC)")

            # Снимки трафика 3X-UI по серверам
            await db.execute("""
                CREATE TABLE IF NOT EXISTS daily_traffic_per_server (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    email TEXT NOT NULL,
                    server_id TEXT NOT NULL,
                    server_name TEXT NOT NULL DEFAULT '',
                    date TEXT NOT NULL,
                    total_up INTEGER NOT NULL DEFAULT 0,
                    total_down INTEGER NOT NULL DEFAULT 0,
                    total_traffic INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL
                )
            """)
            await db.execute("CREATE INDEX IF NOT EXISTS idx_dps_email_date ON daily_traffic_per_server(email, date)")
            await db.execute("CREATE INDEX IF NOT EXISTS idx_dps_email_server_date ON daily_traffic_per_server(email, server_id, date)")

            await db.commit()
            logger.info(f"Инициализирована БД аналитики: {self.db_path}")
    
    async def save_daily_traffic(self, email: str, date: str, total_up: int, total_down: int):
        """Сохранить дневной трафик пользователя по email
        
        Сохраняет снимок общего (накопительного) трафика на указанную дату.
        ВАЖНО: Теперь сохраняются ВСЕ снимки в течение дня (каждые 15 минут),
        а не перезаписывается один снимок. Это позволяет отслеживать движение трафика в течение дня.
        """
        total_traffic = total_up + total_down
        created_at = datetime.now(timezone.utc).isoformat()
        
        async with aiosqlite.connect(self.db_path, timeout=30) as db:
            await db.execute("PRAGMA journal_mode=WAL;")
            await db.execute("PRAGMA busy_timeout=30000;")
            await db.execute("""
                INSERT INTO daily_traffic 
                (email, date, total_up, total_down, total_traffic, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
            """, (email, date, total_up, total_down, total_traffic, created_at))
            await db.commit()
    
    async def cleanup_old_snapshots(self, retain_calendar_days: int = 2):
        """Удалить снимки в analytics.db старше окна хранения.

        По полю ``date`` (календарный день UTC). Остаются только последние
        ``retain_calendar_days`` календарных дней **включая сегодня**.
        Например, при retain_calendar_days=2 сохраняются только «вчера» и «сегодня».

        Args:
            retain_calendar_days: сколько календарных дней держим (минимум 1).

        Returns:
            Количество удалённых строк (сумма по таблицам).
        """
        n = max(1, int(retain_calendar_days))
        today = datetime.now(timezone.utc).date()
        smallest_kept = today - timedelta(days=n - 1)
        cutoff_date = smallest_kept.isoformat()

        logger.info(
            f"[CLEANUP] Удерживаем date >= {cutoff_date} (окно {n} календ. дн., UTC); "
            f"удаляем строки с date < {cutoff_date}"
        )
        
        tables = [
            ("daily_traffic",                    "date"),
            ("daily_traffic_per_server",          "date"),
        ]
        
        total_deleted = 0
        
        async with aiosqlite.connect(self.db_path, timeout=60) as db:
            await db.execute("PRAGMA journal_mode=WAL;")
            await db.execute("PRAGMA busy_timeout=30000;")

            for table, date_col in tables:
                async with db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
                    (table,)
                ) as cursor:
                    if not await cursor.fetchone():
                        continue
                
                async with db.execute(
                    f"SELECT COUNT(*) FROM {table} WHERE {date_col} < ?",
                    (cutoff_date,)
                ) as cursor:
                    count_row = await cursor.fetchone()
                    count = count_row[0] if count_row else 0
                
                if count == 0:
                    logger.info(f"[CLEANUP] {table}: нет записей старше {cutoff_date}")
                    continue
                
                logger.info(f"[CLEANUP] {table}: удаление {count} записей старше {cutoff_date}")
                await db.execute(
                    f"DELETE FROM {table} WHERE {date_col} < ?",
                    (cutoff_date,)
                )
                await db.commit()
                total_deleted += count
            
            if total_deleted > 0:
                # В WAL-режиме вместо VACUUM делаем checkpoint для освобождения WAL-файла.
                # VACUUM требует эксклюзивный замок и может конфликтовать с коллектором.
                try:
                    await db.execute("PRAGMA wal_checkpoint(TRUNCATE);")
                    logger.info(f"[CLEANUP] Очистка завершена: удалено {total_deleted} записей из всех таблиц")
                except Exception as e:
                    logger.warning(f"[CLEANUP] WAL checkpoint не удался (не критично): {e}")
                    logger.info(f"[CLEANUP] Очистка завершена: удалено {total_deleted} записей из всех таблиц")
            else:
                logger.info("[CLEANUP] Нет старых записей для удаления")
            
            return total_deleted
    
    async def get_latest_traffic_snapshots_for_date(
        self, emails: List[str], date: str
    ) -> Dict[str, Dict[str, Any]]:
        """Последний снимок (по created_at) для каждого email за указанную дату — один проход по БД.

        Нужен для ежедневной аналитики вместо тысяч отдельных get_traffic_for_date (меньше блокировок и CancelledError).
        """
        if not emails:
            return {}
        result: Dict[str, Dict[str, Any]] = {}
        async with aiosqlite.connect(self.db_path, timeout=60) as db:
            db.row_factory = aiosqlite.Row
            batch_size = 400
            for i in range(0, len(emails), batch_size):
                batch = emails[i : i + batch_size]
                placeholders = ",".join("?" * len(batch))
                async with db.execute(
                    f"""
                    SELECT email, total_up, total_down, total_traffic, created_at
                    FROM daily_traffic
                    WHERE date = ? AND email IN ({placeholders})
                    ORDER BY email ASC, created_at DESC
                    """,
                    [date, *batch],
                ) as cursor:
                    rows = await cursor.fetchall()
                for row in rows:
                    em = row["email"]
                    if em not in result:
                        result[em] = {
                            "total_up": row["total_up"],
                            "total_down": row["total_down"],
                            "total_traffic": row["total_traffic"],
                            "created_at": row["created_at"],
                        }
        return result

    async def bulk_save_daily_traffic(self, snapshots: List[tuple]) -> None:
        """Массовое сохранение снимков daily_traffic одной транзакцией.

        snapshots: список кортежей (email, date_iso, total_up, total_down).
        """
        if not snapshots:
            return
        async with aiosqlite.connect(self.db_path, timeout=120) as db:
            await db.execute("PRAGMA journal_mode=WAL;")
            await db.execute("PRAGMA busy_timeout=60000;")
            await db.execute("BEGIN")
            try:
                for email, date_s, total_up, total_down in snapshots:
                    total_traffic = total_up + total_down
                    created_at = datetime.now(timezone.utc).isoformat()
                    await db.execute(
                        """
                        INSERT INTO daily_traffic
                        (email, date, total_up, total_down, total_traffic, created_at)
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (email, date_s, total_up, total_down, total_traffic, created_at),
                    )
                await db.commit()
            except Exception:
                await db.rollback()
                raise

    async def get_traffic_for_date(self, email: str, date: str) -> Optional[Dict[str, Any]]:
        """Получить последний снимок трафика пользователя за конкретную дату"""
        async with aiosqlite.connect(self.db_path, timeout=30) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute("""
                SELECT total_up, total_down, total_traffic, created_at
                FROM daily_traffic
                WHERE email = ? AND date = ?
                ORDER BY created_at DESC
                LIMIT 1
            """, (email, date)) as cursor:
                row = await cursor.fetchone()
                if row:
                    return {
                        'total_up': row['total_up'],
                        'total_down': row['total_down'],
                        'total_traffic': row['total_traffic'],
                        'created_at': row['created_at']
                    }
                return None
    
    async def get_user_analytics(self, email: str, days: int = 30) -> Dict[str, Any]:
        """Получить аналитику пользователя за указанный период"""
        from datetime import timedelta
        
        end_date = datetime.now(timezone.utc).date()
        start_date = end_date - timedelta(days=days)
        
        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute("""
                SELECT 
                    date,
                    total_up,
                    total_down,
                    total_traffic
                FROM daily_traffic
                WHERE email = ? AND date >= ? AND date <= ?
                ORDER BY date ASC
            """, (email, start_date.isoformat(), end_date.isoformat())) as cursor:
                rows = await cursor.fetchall()
                
                if not rows:
                    return {
                        'period_days': days,
                        'avg_daily_traffic': 0,
                        'total_traffic': 0,
                        'days_count': 0,
                        'daily_data': []
                    }
                
                daily_data = [dict(row) for row in rows]
                total_traffic = sum(row['total_traffic'] for row in rows)
                avg_daily = total_traffic / len(rows) if rows else 0
                
                return {
                    'period_days': days,
                    'avg_daily_traffic': int(avg_daily),
                    'total_traffic': total_traffic,
                    'days_count': len(rows),
                    'daily_data': daily_data
                }
    
    async def get_user_stats_period(self, email: str, period: str = 'day') -> Dict[str, Any]:
        """Получить статистику за период (day/week/month)
        
        Для расчета потребления за сутки используется разница между снимками трафика:
        - За день: разница между сегодня и вчера
        - За неделю/месяц: сумма приращений за каждый день
        """
        from datetime import timedelta
        
        end_date = datetime.now(timezone.utc).date()
        
        if period == 'day':
            # Для дня: считаем разницу между сегодня и вчера
            today = end_date
            yesterday = end_date - timedelta(days=1)
            
            async with aiosqlite.connect(self.db_path) as db:
                db.row_factory = aiosqlite.Row
                
                # Получаем трафик за сегодня
                async with db.execute("""
                    SELECT total_up, total_down, total_traffic
                    FROM daily_traffic
                    WHERE email = ? AND date = ?
                """, (email, today.isoformat())) as cursor:
                    today_row = await cursor.fetchone()
                
                # Получаем трафик за вчера
                async with db.execute("""
                    SELECT total_up, total_down, total_traffic
                    FROM daily_traffic
                    WHERE email = ? AND date = ?
                """, (email, yesterday.isoformat())) as cursor:
                    yesterday_row = await cursor.fetchone()
                
                if today_row:
                    today_up = today_row['total_up'] or 0
                    today_down = today_row['total_down'] or 0
                    today_total = today_row['total_traffic'] or 0
                    
                    if yesterday_row:
                        # Есть данные за вчера - считаем приращение
                        yesterday_up = yesterday_row['total_up'] or 0
                        yesterday_down = yesterday_row['total_down'] or 0
                        yesterday_total = yesterday_row['total_traffic'] or 0
                        
                        consumed_up = max(0, today_up - yesterday_up)
                        consumed_down = max(0, today_down - yesterday_down)
                        consumed_total = max(0, today_total - yesterday_total)
                        
                        return {
                            'period': period,
                            'total_up': consumed_up,
                            'total_down': consumed_down,
                            'total_traffic': consumed_total,
                            'days_count': 1,
                            'avg_daily_traffic': consumed_total,
                            'today_total': today_total,
                            'yesterday_total': yesterday_total
                        }
                    else:
                        # Нет данных за вчера - возвращаем сегодняшний трафик как есть
                        return {
                            'period': period,
                            'total_up': today_up,
                            'total_down': today_down,
                            'total_traffic': today_total,
                            'days_count': 1,
                            'avg_daily_traffic': today_total,
                            'today_total': today_total,
                            'yesterday_total': 0,
                            'note': 'Нет данных за вчера, показан общий трафик'
                        }
                
                return {
                    'period': period,
                    'total_up': 0,
                    'total_down': 0,
                    'total_traffic': 0,
                    'days_count': 0,
                    'avg_daily_traffic': 0
                }
        
        elif period == 'week':
            start_date = end_date - timedelta(days=7)
        elif period == 'month':
            start_date = end_date - timedelta(days=30)
        else:
            start_date = end_date - timedelta(days=30)
        
        # Для недели и месяца: считаем сумму приращений за каждый день
        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            
            # Получаем все записи за период, отсортированные по дате
            async with db.execute("""
                SELECT date, total_up, total_down, total_traffic
                FROM daily_traffic
                WHERE email = ? AND date >= ? AND date <= ?
                ORDER BY date ASC
            """, (email, start_date.isoformat(), end_date.isoformat())) as cursor:
                rows = await cursor.fetchall()
            
            if not rows or len(rows) < 2:
                # Недостаточно данных для расчета приращений
                if rows:
                    # Есть только одна запись - возвращаем её
                    row = rows[0]
                    return {
                        'period': period,
                        'total_up': row['total_up'] or 0,
                        'total_down': row['total_down'] or 0,
                        'total_traffic': row['total_traffic'] or 0,
                        'days_count': 1,
                        'avg_daily_traffic': row['total_traffic'] or 0,
                        'note': 'Недостаточно данных для расчета приращений'
                    }
                return {
                    'period': period,
                    'total_up': 0,
                    'total_down': 0,
                    'total_traffic': 0,
                    'days_count': 0,
                    'avg_daily_traffic': 0
                }
            
            # Считаем приращения между соседними днями
            total_consumed_up = 0
            total_consumed_down = 0
            total_consumed_traffic = 0
            days_with_data = 0
            
            prev_row = None
            for row in rows:
                if prev_row:
                    # Считаем приращение между днями
                    delta_up = max(0, (row['total_up'] or 0) - (prev_row['total_up'] or 0))
                    delta_down = max(0, (row['total_down'] or 0) - (prev_row['total_down'] or 0))
                    delta_total = max(0, (row['total_traffic'] or 0) - (prev_row['total_traffic'] or 0))
                    
                    total_consumed_up += delta_up
                    total_consumed_down += delta_down
                    total_consumed_traffic += delta_total
                    days_with_data += 1
                
                prev_row = row
            
            avg_daily = total_consumed_traffic / days_with_data if days_with_data > 0 else 0
            
            return {
                'period': period,
                'total_up': total_consumed_up,
                'total_down': total_consumed_down,
                'total_traffic': total_consumed_traffic,
                'days_count': days_with_data,
                'avg_daily_traffic': int(avg_daily)
            }

    # ── Снимки и потребление по серверам 3X-UI ────────────────────────────────

    async def save_server_daily_traffic(
        self, email: str, server_id: str, server_name: str,
        date: str, up: int, down: int
    ):
        """Сохранить снимок трафика пользователя на конкретном сервере 3X-UI"""
        created_at = datetime.now(timezone.utc).isoformat()
        total = up + down
        async with aiosqlite.connect(self.db_path, timeout=30) as db:
            await db.execute("PRAGMA journal_mode=WAL;")
            await db.execute("PRAGMA busy_timeout=30000;")
            await db.execute("""
                INSERT INTO daily_traffic_per_server
                (email, server_id, server_name, date, total_up, total_down, total_traffic, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, (email, server_id, server_name, date, up, down, total, created_at))
            await db.commit()

    async def get_user_server_consumption_today(self, email: str) -> List[Dict[str, Any]]:
        """Получить потребление пользователя по серверам за сегодня (дельта снимков).

        Для каждого сервера: первый снимок сегодня (или последний вчера) → current → delta.
        Возвращает список серверов с полями:
          server_id, server_name, today_up, today_down, today_total, current_total
        """
        today = datetime.now(timezone.utc).date().isoformat()
        yesterday = (datetime.now(timezone.utc).date() - timedelta(days=1)).isoformat()

        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row

            # Все пары (server_id, server_name) для этого пользователя
            async with db.execute("""
                SELECT DISTINCT server_id, server_name FROM daily_traffic_per_server
                WHERE email = ?
            """, (email,)) as cur:
                servers = await cur.fetchall()

            result = []
            for srv in servers:
                sid = srv['server_id']
                sname = srv['server_name']

                # Текущий (последний) снимок сегодня
                async with db.execute("""
                    SELECT total_up, total_down, total_traffic FROM daily_traffic_per_server
                    WHERE email = ? AND server_id = ? AND date = ?
                    ORDER BY created_at DESC LIMIT 1
                """, (email, sid, today)) as cur:
                    current_row = await cur.fetchone()

                if not current_row:
                    continue

                cur_up    = current_row['total_up'] or 0
                cur_down  = current_row['total_down'] or 0
                cur_total = current_row['total_traffic'] or 0

                # Первый снимок сегодня (start-of-day)
                async with db.execute("""
                    SELECT total_up, total_down, total_traffic FROM daily_traffic_per_server
                    WHERE email = ? AND server_id = ? AND date = ?
                    ORDER BY created_at ASC LIMIT 1
                """, (email, sid, today)) as cur:
                    sod_row = await cur.fetchone()

                # Fallback — последний снимок вчера
                if not sod_row:
                    async with db.execute("""
                        SELECT total_up, total_down, total_traffic FROM daily_traffic_per_server
                        WHERE email = ? AND server_id = ? AND date = ?
                        ORDER BY created_at DESC LIMIT 1
                    """, (email, sid, yesterday)) as cur:
                        sod_row = await cur.fetchone()

                sod_up    = sod_row['total_up']    or 0 if sod_row else 0
                sod_down  = sod_row['total_down']  or 0 if sod_row else 0
                sod_total = sod_row['total_traffic'] or 0 if sod_row else 0

                result.append({
                    'server_id':    sid,
                    'server_name':  sname,
                    'today_up':     max(0, cur_up    - sod_up),
                    'today_down':   max(0, cur_down  - sod_down),
                    'today_total':  max(0, cur_total - sod_total),
                    'current_total': cur_total,
                })

            result.sort(key=lambda x: x['today_total'], reverse=True)
            return result
