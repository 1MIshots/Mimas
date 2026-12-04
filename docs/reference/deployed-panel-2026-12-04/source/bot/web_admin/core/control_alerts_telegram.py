"""Telegram-форум: алерты Control (IP / HWID / GB) в отдельные топики."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, Literal, Set

from loguru import logger

ControlAlertChannel = Literal['ip', 'hwid', 'gb']

_SETTING_BOT_TOKEN = 'REDACTED_CONFIG_VALUE'
_SETTING_CHAT_ID = 'control_alerts_chat_id'
_SETTING_SETUP_ADMIN_IDS = 'control_alerts_setup_admin_ids'
_SETTING_TOPIC_KEYS: Dict[ControlAlertChannel, str] = {
    'ip': 'control_alerts_topic_ip_thread_id',
    'hwid': 'control_alerts_topic_hwid_thread_id',
    'gb': 'control_alerts_topic_gb_thread_id',
}
_TOPIC_NAMES: Dict[ControlAlertChannel, str] = {
    'ip': '🌐 IP Control',
    'hwid': '📱 HWID Control',
    'gb': '📶 GB Control',
}


@dataclass
class ControlAlertsConfig:
    bot_token: str
    chat_id: int
    setup_admin_ids: Set[int]
    topic_thread_ids: Dict[ControlAlertChannel, int]

    @property
    def enabled(self) -> bool:
        return bool(
            self.bot_token
            and self.chat_id
            and self.topic_thread_ids.get('ip')
            and self.topic_thread_ids.get('hwid')
        )


def parse_control_alerts_admin_ids(raw: str) -> Set[int]:
    out: Set[int] = set()
    for part in (raw or '').replace(';', ',').split(','):
        p = part.strip()
        if p.isdigit():
            out.add(int(p))
    return out


async def _update_setting_value(key: str, value: str) -> None:
    import db_helpers
    from app_config import app_conf

    await db_helpers.async_update_setting(key, value)
    await app_conf.load_settings()


async def ensure_control_alerts_settings() -> None:
    import db_helpers

    defaults = [
        (_SETTING_BOT_TOKEN, '', 'Control alerts: токен бота для уведомлений о нарушениях'),
        (_SETTING_SETUP_ADMIN_IDS, '', 'Control alerts: TG ID админов для привязки группы (/link_control_alerts)'),
        (_SETTING_CHAT_ID, '', 'Control alerts: ID супергруппы с топиками (форум)'),
        (_SETTING_TOPIC_KEYS['ip'], '', 'Control alerts: message_thread_id топика IP Control'),
        (_SETTING_TOPIC_KEYS['hwid'], '', 'Control alerts: message_thread_id топика HWID Control'),
        (_SETTING_TOPIC_KEYS['gb'], '', 'Control alerts: message_thread_id топика GB Control'),
    ]
    async with db_helpers.get_db_connection_safe() as db:
        for key, value, desc in defaults:
            await db.execute(
                'INSERT OR IGNORE INTO settings (key, value, description) VALUES (?, ?, ?)',
                (key, value, desc),
            )
        await db.commit()


async def load_control_alerts_config() -> ControlAlertsConfig:
    from app_config import app_conf

    await ensure_control_alerts_settings()
    await app_conf.load_settings()

    token = str(app_conf.get(_SETTING_BOT_TOKEN, '') or '').strip()
    chat_raw = str(app_conf.get(_SETTING_CHAT_ID, '') or '').strip()
    chat_id = 0
    if chat_raw:
        try:
            chat_id = int(chat_raw)
        except (TypeError, ValueError):
            chat_id = 0

    setup_admin_ids = parse_control_alerts_admin_ids(
        str(app_conf.get(_SETTING_SETUP_ADMIN_IDS, '') or '')
    )

    thread_ids: Dict[ControlAlertChannel, int] = {}
    for ch, skey in _SETTING_TOPIC_KEYS.items():
        raw = str(app_conf.get(skey, '') or '').strip()
        if raw:
            try:
                thread_ids[ch] = int(raw)
            except (TypeError, ValueError):
                pass

    return ControlAlertsConfig(
        bot_token=token,
        chat_id=chat_id,
        setup_admin_ids=setup_admin_ids,
        topic_thread_ids=thread_ids,
    )


async def is_control_alerts_setup_admin(telegram_id: int) -> bool:
    cfg = await load_control_alerts_config()
    if not cfg.setup_admin_ids:
        return False
    return int(telegram_id) in cfg.setup_admin_ids


async def is_control_alerts_enabled() -> bool:
    cfg = await load_control_alerts_config()
    return cfg.enabled


async def send_control_alert_to_topic(
    channel: ControlAlertChannel,
    text: str,
    *,
    parse_mode: str = 'HTML',
    disable_web_page_preview: bool = False,
) -> bool:
    """Отправить алерт в топик форума. False — не настроено или ошибка."""
    cfg = await load_control_alerts_config()
    if not cfg.enabled:
        return False
    thread_id = cfg.topic_thread_ids.get(channel)
    if not thread_id:
        logger.warning(f"[CONTROL_ALERTS] topic thread_id missing for {channel}")
        return False

    from app_config import app_conf
    from src.telegram_bot_factory import make_aiogram_bot

    proxy_url = (app_conf.get('telegram_proxy_url') or '').strip() or None
    bot = make_aiogram_bot(cfg.bot_token, proxy_url)
    try:
        await bot.send_message(
            cfg.chat_id,
            text,
            message_thread_id=thread_id,
            parse_mode=parse_mode,
            disable_web_page_preview=disable_web_page_preview,
        )
        return True
    except Exception as e:
        logger.error(f"[CONTROL_ALERTS] send {channel} failed: {e}")
        return False
    finally:
        await bot.session.close()


async def setup_control_alert_topics(
    *,
    chat_id: int | None = None,
    recreate: bool = False,
) -> Dict[str, object]:
    """
    Создать (или пересоздать) топики форума.
    Бот должен быть админом с правом «Управление топиками».
    """
    from app_config import app_conf
    from src.telegram_bot_factory import make_aiogram_bot

    cfg = await load_control_alerts_config()
    if not cfg.bot_token:
        return {'ok': False, 'error': 'Укажите токен бота Control alerts'}
    target_chat_id = int(chat_id or cfg.chat_id or 0)
    if not target_chat_id:
        return {
            'ok': False,
            'error': 'Группа не привязана. В форуме выполните /link_control_alerts',
        }

    proxy_url = (app_conf.get('telegram_proxy_url') or '').strip() or None
    bot = make_aiogram_bot(cfg.bot_token, proxy_url)
    created: Dict[str, int] = {}
    errors: Dict[str, str] = {}

    try:
        for channel, name in _TOPIC_NAMES.items():
            skey = _SETTING_TOPIC_KEYS[channel]
            existing = cfg.topic_thread_ids.get(channel)
            if existing and not recreate:
                created[channel] = existing
                continue
            try:
                topic = await bot.create_forum_topic(chat_id=target_chat_id, name=name)
                thread_id = int(topic.message_thread_id)
                await _update_setting_value(skey, str(thread_id))
                created[channel] = thread_id
            except Exception as e:
                errors[channel] = str(e)
                logger.error(f"[CONTROL_ALERTS] create topic {channel}: {e}")
    finally:
        await bot.session.close()

    if errors and not created:
        return {'ok': False, 'error': '; '.join(f'{k}: {v}' for k, v in errors.items())}

    return {
        'ok': True,
        'topics': created,
        'errors': errors or None,
        'recreated': recreate,
        'chat_id': target_chat_id,
    }


async def link_control_alerts_chat(chat_id: int, *, recreate: bool = False) -> Dict[str, object]:
    """Привязать супергруппу и создать топики (команда /link_control_alerts)."""
    await _update_setting_value(_SETTING_CHAT_ID, str(int(chat_id)))
    return await setup_control_alert_topics(chat_id=int(chat_id), recreate=recreate)
