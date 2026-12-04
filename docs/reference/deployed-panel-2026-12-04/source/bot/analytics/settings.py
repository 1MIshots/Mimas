"""
Конфигурация для сервиса аналитики
"""
import os
from pathlib import Path

# Путь к основной БД с серверами
# analytics/ находится в корне проекта, поэтому parent.parent = корень проекта
BASE_DIR = Path(__file__).parent.parent
MAIN_DB_PATH = BASE_DIR / "vpn_bot.db"

# Проверяем существование основной БД при импорте
if not MAIN_DB_PATH.exists():
    import warnings
    warnings.warn(f"Основная БД не найдена: {MAIN_DB_PATH}. Убедитесь, что путь правильный.")

# Пути к БД аналитики
ANALYTICS_DIR = BASE_DIR / "analytics"
ANALYTICS_DIR.mkdir(exist_ok=True)

TRAFFIC_DB_PATH = ANALYTICS_DIR / "traffic.db"
ONLINE_DB_PATH = ANALYTICS_DIR / "online.db"
ANALYTICS_DB_PATH = ANALYTICS_DIR / "analytics.db"

# Интервалы обновления (в секундах)
TRAFFIC_UPDATE_INTERVAL = 10 * 60   # 10 минут — сбор трафика с панелей 3X-UI
ONLINE_UPDATE_INTERVAL = 5 * 60     # 5 минут — онлайн
ANALYTICS_UPDATE_INTERVAL = 20 * 60  # 20 минут — снимки в analytics.db из traffic.db

# Очистка analytics.db (daily_traffic / daily_traffic_per_server по полю date, UTC)
# Храним только последние N календарных дней, включая сегодня (при 2 — «вчера» и «сегодня»).
ANALYTICS_RETAIN_CALENDAR_DAYS = 2
ANALYTICS_CLEANUP_INTERVAL = 24 * 60 * 60  # раз в сутки (достаточно при отсечке по дате)

# Настройки FastAPI
API_HOST = "REDACTED_CONFIG_VALUE"
API_PORT = 8001

# Таймауты для запросов к 3X-UI API
XUI_API_TIMEOUT = 10.0
XUI_LOGIN_TIMEOUT = 10.0

# Максимальное количество одновременных запросов к серверам
MAX_CONCURRENT_REQUESTS = 10

# Настройки логирования
LOG_LEVEL = "INFO"
LOG_FILE = ANALYTICS_DIR / "analytics.log"
