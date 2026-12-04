import os
from dotenv import dotenv_values, load_dotenv

_BASE_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(_BASE_DIR, '.env'))

# Единственный источник версии бота (админка, xuiweb GET /api/version).
APP_VERSION = 'RM-Only 1.7.5'

DATABASE_NAME = os.path.join(_BASE_DIR, 'vpn_bot.db')
IP_MMDB_PATH = os.path.join(_BASE_DIR, 'ip66.mmdb')
REMNAWAVE_DB_PATH = os.path.join(_BASE_DIR, 'remnawave.db')

# Settings-ключи, которые сначала берутся из .env, иначе из БД.
SETTING_ENV_KEYS = {
    'bot_token': 'REDACTED',
    'REDACTED_CONFIG_VALUE': 'REDACTED_CONFIG_VALUE',
    'remnawave_api_token': 'REDACTED_CONFIG_VALUE',
}

# Админка эти ключи не показывает и не сохраняет: только .env, БД — fallback.
SETTING_ENV_LOCKED_KEYS = frozenset(SETTING_ENV_KEYS)


def env_override_for_setting(key: str) -> str:
    """Непустой override из .env для ключа settings, иначе ''."""
    env_name = SETTING_ENV_KEYS.get(key)
    if not env_name:
        return ''
    return project_dotenv_value(env_name)


def project_dotenv_value(name: str) -> str:
    """Значение из окружения процесса или из .env в корне проекта."""
    current = (os.getenv(name) or '').strip()
    if current:
        return current
    path = os.path.join(_BASE_DIR, '.env')
    if not os.path.isfile(path):
        return ''
    try:
        data = dotenv_values(path)
    except OSError:
        return ''
    return (data.get(name) or '').strip()
