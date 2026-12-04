import asyncio
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Union
from uuid import UUID

from loguru import logger
from remnawave import RemnawaveSDK
from remnawave.models import CreateUserBodyDto, UpdateUserBodyDto
from remnawave.models import CreateConfigProfileRequestDto, UpdateConfigProfileRequestDto
from remnawave.models import BulkDeleteUsersRequestDto, BulkUpdateUsersRequestDto, UpdateUserFields
from remnawave.exceptions import ApiError, NotFoundError

from app_config import app_conf


def _vless_uuid_str(user: Any) -> Optional[str]:
    raw = getattr(user, 'vless_uuid', None)
    return str(raw) if raw is not None else None


def _hwid_limit_from_bot(value: Any) -> Optional[int]:
    """users.limit_ip → hwidDeviceLimit. 0 = без лимита. None = поле не задавать."""
    if value is None:
        return None
    try:
        n = int(value)
    except (TypeError, ValueError):
        return None
    return n if n >= 0 else 0


def _local_user_rw_ref(user: Optional[Dict[str, Any]]) -> Any:
    """numeric remnawave_user_id, иначе xui_client_uuid."""
    if not user:
        return None
    rw_id = user.get('remnawave_user_id')
    if rw_id is not None:
        try:
            return int(rw_id)
        except (TypeError, ValueError):
            pass
    uuid_val = str(user.get('xui_client_uuid') or '').strip()
    return uuid_val or None


def _user_model_to_dict(user: Any) -> Dict[str, Any]:
    """UserResponseDto (v3) → dict, совместимый с локальной схемой бота."""
    vless = _vless_uuid_str(user)
    ut = getattr(user, 'user_traffic', None)
    return {
        "remnawave_user_id": user.id,
        "uuid": vless,
        "vless_uuid": vless,
        "short_uuid": user.short_uuid,
        "username": user.username,
        "email": user.email,
        "expiry_timestamp_ms": int(user.expire_at.timestamp() * 1000) if user.expire_at else None,
        "traffic_limit_bytes": user.traffic_limit_bytes,
        "status": user.status,
        "REDACTED_CONFIG_VALUE_url": getattr(user, 'REDACTED_CONFIG_VALUE_url', None),
        "used_traffic_bytes": getattr(ut, 'used_traffic_bytes', None) if ut else None,
    }


_METRIC_BYTE_UNITS = {
    'b': 1,
    'kb': 1000, 'mb': 1000 ** 2, 'gb': 1000 ** 3, 'tb': 1000 ** 4, 'pb': 1000 ** 5,
    'kib': 1024, 'mib': 1024 ** 2, 'gib': 1024 ** 3, 'tib': 1024 ** 4, 'pib': 1024 ** 5,
}


def _parse_metric_counter_string(val: Optional[str]) -> float:
    """Счётчик из /system/nodes/metrics: число байт или строка вида «10.36 TiB»."""
    if val is None:
        return 0.0
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return float(val)
    s = str(val).strip().replace('\xa0', '').replace(' ', '').replace(',', '.')
    if not s:
        return 0.0
    match = re.fullmatch(r'([+-]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)([A-Za-z]*)', s)
    if not match:
        return 0.0
    number = float(match.group(1))
    unit = (match.group(2) or 'b').lower()
    if unit in ('b', 'byte', 'bytes'):
        return number
    scale = _METRIC_BYTE_UNITS.get(unit)
    if scale is None:
        return 0.0
    return number * scale


def _sum_traffic_stat_list(stats: Any) -> tuple[float, float]:
    """Суммирует upload/download по списку TrafficStatDto или dict."""
    up = dn = 0.0
    if not stats:
        return up, dn
    for st in stats:
        if st is None:
            continue
        if isinstance(st, dict):
            up += _parse_metric_counter_string(st.get('upload'))
            dn += _parse_metric_counter_string(st.get('download'))
        else:
            up += _parse_metric_counter_string(getattr(st, 'upload', None))
            dn += _parse_metric_counter_string(getattr(st, 'download', None))
    return up, dn


def _traffic_stat_rows(stats: Any) -> List[Dict[str, Any]]:
    """Теги инбаундов/аутбаундов и байты upload/download из /system/nodes/metrics."""
    rows: List[Dict[str, Any]] = []
    for st in stats or []:
        if st is None:
            continue
        if isinstance(st, dict):
            tag = str(st.get('tag') or '').strip()
            up = _parse_metric_counter_string(st.get('upload'))
            dn = _parse_metric_counter_string(st.get('download'))
        else:
            tag = str(getattr(st, 'tag', '') or '').strip()
            up = _parse_metric_counter_string(getattr(st, 'upload', None))
            dn = _parse_metric_counter_string(getattr(st, 'download', None))
        if not tag and up <= 0 and dn <= 0:
            continue
        rows.append({'tag': tag or '—', 'upload': up, 'download': dn})
    rows.sort(key=lambda row: -(row['upload'] + row['download']))
    return rows


def normalize_remnawave_node_uuid(uid: Optional[str]) -> str:
    """Единый ключ для сопоставления ноды из /nodes и /bandwidth-stats/nodes/realtime."""
    if uid is None:
        return ''
    s = str(uid).strip().lower()
    if not s:
        return ''
    compact = s.replace('-', '')
    if len(compact) == 32:
        try:
            return str(UUID(hex=compact)).lower()
        except ValueError:
            return s
    try:
        return str(UUID(s)).lower()
    except ValueError:
        return s


def _realtime_bandwidth_row_as_dict(row: Any) -> Dict[str, Any]:
    """Строка realtime-stats: pydantic-модель, dict или обёртка с model_dump."""
    if row is None:
        return {}
    if isinstance(row, dict):
        return row
    md = getattr(row, 'model_dump', None)
    if callable(md):
        try:
            return md(by_alias=True)
        except TypeError:
            return md()
    dct = getattr(row, 'dict', None)
    if callable(dct):
        try:
            return dct(by_alias=True)
        except TypeError:
            return dct()
    return {}


def _coalesce_float(d: Dict[str, Any], *keys: str) -> float:
    for k in keys:
        if k not in d:
            continue
        v = d.get(k)
        if v is None:
            continue
        try:
            return float(v)
        except (TypeError, ValueError):
            continue
    return 0.0


class RemnawaveManager:
    """Менеджер для работы с Remnawave API"""
    
    def __init__(self):
        self._sdk: Optional[RemnawaveSDK] = None
        self._initialized = False
    
    async def _ensure_initialized(self):
        """Инициализирует SDK, если еще не инициализирован"""
        if self._initialized and self._sdk:
            return
        
        base_url = app_conf.get('remnawave_base_url')
        api_token = app_conf.get('remnawave_api_token')
        
        if not base_url or not api_token:
            logger.error("[REMNAWAVE] Не указаны base_url или api_token в настройках")
            raise ValueError("Remnawave не настроен: отсутствуют base_url или api_token")
        
        try:
            self._sdk = RemnawaveSDK(
                base_url=base_url,
                token=api_token,
                ssl_ignore=False
            )
            self._initialized = True
            logger.info(f"[REMNAWAVE] SDK инициализирован: {base_url}")
        except Exception as e:
            logger.error(f"[REMNAWAVE] Ошибка инициализации SDK: {e}")
            raise
    
    @property
    def sdk(self) -> Optional[RemnawaveSDK]:
        """Возвращает SDK (для доступа из других модулей)"""
        return self._sdk
    
    async def create_user(
        self,
        telegram_id: int,
        username: str,
        days_valid: int,
        total_gb: int = 0,
        description: Optional[str] = None,
        internal_squad_uuid: Optional[str] = None,
        short_uuid: Optional[str] = None,
        user_uuid: Optional[str] = None,
        base_expiry: Optional[datetime] = None,
        hwid_device_limit: Optional[int] = None,
        tag: Optional[str] = None,
        exact_expire_at: Optional[datetime] = None,
        email: Optional[str] = None,
        traffic_limit_bytes_exact: Optional[int] = None,
    ) -> Optional[Dict[str, Any]]:
        """
        Создает пользователя в Remnawave
        
        Args:
            telegram_id: Telegram ID пользователя
            username: Имя пользователя (должно соответствовать паттерну ^[a-zA-Z0-9_-]+$)
            days_valid: Количество дней действия подписки
            total_gb: Лимит трафика в ГБ (0 = безлимит)
            description: Описание пользователя
            internal_squad_uuid: UUID внутреннего сквада (опционально)
            short_uuid: Короткий UUID пользователя (опционально)
            user_uuid: Полный UUID пользователя (опционально)
            base_expiry: Базовое время для расчета даты окончания (опционально, для синхронизации с X-UI)
            hwid_device_limit: Лимит устройств (users.limit_ip; 0 = без лимита)
            tag: Тег панели (TRIAL / PAID, см. src/panel_tags.py); None — без тега
            exact_expire_at: Готовая дата окончания, в том числе в прошлом.
                Если задана — days_valid и base_expiry не используются.

        Returns:
            Dict с данными пользователя или None при ошибке
        """
        await self._ensure_initialized()
        
        try:
            # Вычисляем дату окончания подписки.
            # exact_expire_at — как в базе, без сдвига на сутки и без подстановки «сейчас».
            # Иначе base_expiry только если он в будущем (активная подписка).
            # Если base_expiry в прошлом — считаем от текущего момента,
            # чтобы не выдать пользователю уже истёкшую дату окончания.
            now_utc = datetime.now(timezone.utc)
            if exact_expire_at is not None:
                expire_at = exact_expire_at
                if expire_at.tzinfo is None:
                    expire_at = expire_at.replace(tzinfo=timezone.utc)
                else:
                    expire_at = expire_at.astimezone(timezone.utc)
            elif base_expiry:
                if base_expiry.tzinfo is None:
                    base_expiry = base_expiry.replace(tzinfo=timezone.utc)
                else:
                    base_expiry = base_expiry.astimezone(timezone.utc)

                if base_expiry > now_utc:
                    # Активная подписка — продлеваем от текущего конца
                    expire_at = base_expiry + timedelta(days=days_valid)
                    logger.debug(f"[REMNAWAVE] base_expiry в будущем ({base_expiry}), продлеваем от него")
                else:
                    # Истёкшая — считаем от сейчас
                    expire_at = now_utc + timedelta(days=days_valid)
                    logger.debug(f"[REMNAWAVE] base_expiry в прошлом ({base_expiry}), считаем от now")
            else:
                expire_at = now_utc + timedelta(days=days_valid)
                logger.debug(f"[REMNAWAVE] base_expiry не передан, используем текущее время")

            if exact_expire_at is None and expire_at <= now_utc:
                expire_at = now_utc + timedelta(seconds=5)
                logger.info(
                    f"[REMNAWAVE] Дата окончания при создании была в прошлом — выставляем expire_at через 5с ({expire_at.isoformat()})"
                )
            
            # Переводим трафик из ГБ в байты. Точные байты имеют приоритет (объединение клиентов).
            if traffic_limit_bytes_exact is not None:
                exact_bytes = int(traffic_limit_bytes_exact)
                traffic_limit_bytes = exact_bytes if exact_bytes > 0 else None
            else:
                traffic_limit_bytes = total_gb * 1024 * 1024 * 1024 if total_gb > 0 else None
            
            # Подготавливаем список внутренних сквадов
            active_internal_squads_list = []
            if internal_squad_uuid:
                try:
                    # Поддерживаем несколько UUID через запятую
                    squad_uuids_str = [s.strip() for s in internal_squad_uuid.split(',')]
                    for squad_uuid_str in squad_uuids_str:
                        if squad_uuid_str:  # Пропускаем пустые строки
                            squad_uuid_obj = UUID(squad_uuid_str)
                            active_internal_squads_list.append(squad_uuid_obj)
                    if active_internal_squads_list:
                        logger.info(f"[REMNAWAVE] Используется {len(active_internal_squads_list)} internal squad(s): {internal_squad_uuid}")
                except ValueError as e:
                    logger.warning(f"[REMNAWAVE] Неверный формат UUID для internal squad: {internal_squad_uuid}, ошибка: {e}")
            
            # Если не указан internal_squad_uuid, пробуем взять из настроек
            if not active_internal_squads_list:
                default_squad_uuid = app_conf.get('remnawave_default_internal_squad_uuid')
                if default_squad_uuid:
                    try:
                        # Поддерживаем несколько UUID через запятую
                        squad_uuids_str = [s.strip() for s in default_squad_uuid.split(',')]
                        for squad_uuid_str in squad_uuids_str:
                            if squad_uuid_str:  # Пропускаем пустые строки
                                squad_uuid_obj = UUID(squad_uuid_str)
                                active_internal_squads_list.append(squad_uuid_obj)
                        if active_internal_squads_list:
                            logger.info(f"[REMNAWAVE] Используется {len(active_internal_squads_list)} default internal squad(s) из настроек: {default_squad_uuid}")
                    except ValueError as e:
                        logger.warning(f"[REMNAWAVE] Неверный формат UUID для default internal squad: {default_squad_uuid}, ошибка: {e}")
            
            # Формируем описание
            if not description:
                description = f"Telegram ID: {telegram_id}"
            
            # Подготавливаем UUID пользователя, если передан
            user_uuid_obj = None
            if user_uuid:
                try:
                    user_uuid_obj = UUID(user_uuid)
                    logger.info(f"[REMNAWAVE] Используется переданный UUID пользователя: {user_uuid_obj}")
                except ValueError as e:
                    logger.warning(f"[REMNAWAVE] Неверный формат UUID для user_uuid: {user_uuid}, ошибка: {e}")
            
            # Создаем запрос на создание пользователя
            # vless_uuid берём из того же xui_client_uuid (user_uuid), чтобы VLESS использовал тот же UUID
            create_kwargs: Dict[str, Any] = {
                "username": username,
                "expire_at": expire_at,
                "traffic_limit_bytes": traffic_limit_bytes,
                "description": description,
                "telegram_id": telegram_id,
                "active_internal_squads": active_internal_squads_list if active_internal_squads_list else None,
                "short_uuid": short_uuid,
                "vless_uuid": user_uuid_obj,
            }
            hwid_limit = _hwid_limit_from_bot(hwid_device_limit)
            if hwid_limit is not None:
                create_kwargs["hwid_device_limit"] = hwid_limit
            if tag:
                create_kwargs["tag"] = tag
            mail = (email or '').strip()
            if mail:
                create_kwargs["email"] = mail
            create_request = CreateUserBodyDto(**create_kwargs)
            
            logger.info(
                f"[REMNAWAVE] Создание пользователя: username={username}, days={days_valid}, "
                f"traffic_gb={total_gb}, hwid_limit={hwid_limit}, short_uuid={short_uuid}, "
                f"user_uuid={user_uuid_obj}, vless_uuid={user_uuid_obj}"
            )
            
            # Создаем пользователя
            try:
                user_response = await self._sdk.users.create_user(create_request)
            except ApiError as create_error:
                # Если ошибка связана с internal_squad, пробуем без него
                if active_internal_squads_list and create_error.code in ['A018', 'INTERNAL_SQUAD_NOT_FOUND', 'NOT_FOUND']:
                    logger.warning(f"[REMNAWAVE] Ошибка при создании с Internal Squad: {create_error.message}, пробуем без squad")
                    create_request.active_internal_squads = None
                    user_response = await self._sdk.users.create_user(create_request)
                    logger.info(f"[REMNAWAVE] Пользователь создан без Internal Squad")
                else:
                    raise
            
            # Проверяем, был ли передан short_uuid и соответствует ли он тому, что вернул Remnawave
            if short_uuid and user_response.short_uuid != short_uuid:
                logger.warning(f"[REMNAWAVE] ВНИМАНИЕ: Переданный short_uuid ({short_uuid}) не совпадает с возвращенным Remnawave ({user_response.short_uuid}). Remnawave может игнорировать переданный short_uuid.")
            elif short_uuid and user_response.short_uuid == short_uuid:
                logger.success(f"[REMNAWAVE] Short UUID успешно установлен: {short_uuid}")
            
            logger.success(
                f"[REMNAWAVE] Пользователь создан: id={user_response.id}, "
                f"vless_uuid={_vless_uuid_str(user_response)}, Short UUID={user_response.short_uuid}"
            )
            
            # Возвращаем данные в формате, совместимом с X-UI
            # ВАЖНО: Если мы передали short_uuid, но Remnawave вернул другой, используем переданный
            final_short_uuid = short_uuid if short_uuid else user_response.short_uuid
            result = _user_model_to_dict(user_response)
            result["short_uuid"] = final_short_uuid
            result["email"] = user_response.email or f"tg{telegram_id}@remnawave.local"
            return result
            
        except ApiError as e:
            logger.error(f"[REMNAWAVE] Ошибка API при создании пользователя: код={e.code}, сообщение={e.message}, HTTP={e.status_code}")
            if e.path:
                logger.error(f"[REMNAWAVE] Путь: {e.path}")
            return None
        except Exception as e:
            logger.error(f"[REMNAWAVE] Неожиданная ошибка при создании пользователя: {type(e).__name__}: {e}")
            import traceback
            traceback.print_exc()
            return None
    
    async def get_user_by_telegram_id(self, telegram_id: int) -> Optional[Dict[str, Any]]:
        """
        Получает пользователя по Telegram ID
        
        Args:
            telegram_id: Telegram ID пользователя
        
        Returns:
            Dict с данными пользователя или None
        """
        await self._ensure_initialized()
        
        try:
            resp = await self._sdk.users.get_users_stream(
                telegram_id=str(int(telegram_id)),
                size=10,
            )
            if resp.users:
                return _user_model_to_dict(resp.users[0])
            return None
            
        except ApiError as e:
            logger.error(f"[REMNAWAVE] Ошибка API при получении пользователя: код={e.code}, сообщение={e.message}")
            return None
        except Exception as e:
            logger.error(f"[REMNAWAVE] Ошибка при получении пользователя: {type(e).__name__}: {e}")
            return None
    
    async def get_user_by_uuid(self, user_uuid: str) -> Optional[Dict[str, Any]]:
        """Legacy lookup: shortUuid или vless UUID (xui_client_uuid)."""
        await self._ensure_initialized()
        try:
            user_response = await self._get_user_model(user_uuid)
            if not user_response:
                return None
            return _user_model_to_dict(user_response)
        except ApiError as e:
            if e.code == "A063" or e.status_code == 404:
                logger.debug(f"[REMNAWAVE] Пользователь с токеном {user_uuid} не найден")
            else:
                logger.error(f"[REMNAWAVE] Ошибка API при получении пользователя: код={e.code}, сообщение={e.message}")
            return None
        except Exception as e:
            logger.error(f"[REMNAWAVE] Ошибка при получении пользователя: {type(e).__name__}: {e}")
            return None

    async def get_user_by_remnawave_id(self, user_id: int) -> Optional[Dict[str, Any]]:
        await self._ensure_initialized()
        try:
            user = await self._sdk.users.get_user_by_id(int(user_id))
            return _user_model_to_dict(user)
        except ApiError as e:
            if e.status_code == 404 or e.code in ('A063', 'A006', 'USER_NOT_FOUND', 'NOT_FOUND'):
                return None
            logger.error(f"[REMNAWAVE] get_user_by_remnawave_id({user_id}): {e.message}")
            return None

    async def get_user_by_username(self, username: str) -> Optional[Dict[str, Any]]:
        await self._ensure_initialized()
        name = (username or '').strip()
        if not name:
            return None
        try:
            user = await self._sdk.users.get_user_by_username(name)
            return _user_model_to_dict(user)
        except ApiError as e:
            if e.status_code == 404 or e.code in ('A063', 'A006', 'USER_NOT_FOUND', 'NOT_FOUND'):
                return None
            logger.error(f"[REMNAWAVE] get_user_by_username({name}): {e.message}")
            return None

    async def get_user_credentials(self, user_id: int) -> Optional[Dict[str, Any]]:
        """id / username / vless_uuid / ss_password — только для ROUTADMIN."""
        await self._ensure_initialized()
        try:
            user = await self._sdk.users.get_user_by_id(int(user_id))
        except ApiError as e:
            if e.status_code == 404 or e.code in ('A063', 'A006', 'USER_NOT_FOUND', 'NOT_FOUND'):
                return None
            logger.error(f"[REMNAWAVE] get_user_credentials({user_id}): {e.message}")
            return None
        except Exception as e:
            logger.error(f"[REMNAWAVE] get_user_credentials({user_id}): {type(e).__name__}: {e}")
            return None
        vless = _vless_uuid_str(user) or ''
        return {
            'id': getattr(user, 'id', None),
            'username': getattr(user, 'username', None) or '',
            'vless_uuid': vless,
            'ss_password': getattr(user, 'ss_password', None) or '',
            'short_uuid': getattr(user, 'short_uuid', None) or '',
        }

    async def create_service_user(
        self,
        username: str,
        squad_uuid: Optional[str] = None,
        description: Optional[str] = None,
        days_valid: int = 36500,
    ) -> tuple[Optional[Dict[str, Any]], Optional[str]]:
        """Служебный пользователь панели (без telegram_id)."""
        await self._ensure_initialized()
        try:
            expire_at = datetime.now(timezone.utc) + timedelta(days=max(1, int(days_valid)))
            squads: List[UUID] = []
            if squad_uuid:
                squads.append(UUID(str(squad_uuid)))
            body = CreateUserBodyDto(
                username=(username or '').strip(),
                expire_at=expire_at,
                description=description or username,
                active_internal_squads=squads or None,
                hwid_device_limit=0,
            )
            user = await self._sdk.users.create_user(body)
            return _user_model_to_dict(user), None
        except ApiError as e:
            logger.error(f"[REMNAWAVE] create_service_user ApiError: {e.message}")
            return None, e.message
        except Exception as e:
            logger.error(f"[REMNAWAVE] create_service_user: {type(e).__name__}: {e}")
            return None, str(e)

    async def add_internal_squad_to_user(
        self,
        user_id: int,
        squad_uuid: str,
    ) -> tuple[bool, Optional[str]]:
        """Добавляет squad пользователю, не снимая остальные."""
        await self._ensure_initialized()
        try:
            user = await self._sdk.users.get_user_by_id(int(user_id))
            current: List[UUID] = []
            seen = set()
            for sq in getattr(user, 'active_internal_squads', None) or []:
                raw = getattr(sq, 'uuid', None) or getattr(sq, 'internal_squad_uuid', None)
                if not raw:
                    continue
                uid = UUID(str(raw))
                key = str(uid)
                if key in seen:
                    continue
                seen.add(key)
                current.append(uid)
            target = UUID(str(squad_uuid))
            if str(target) not in seen:
                current.append(target)
            await self._sdk.users.update_user(
                UpdateUserBodyDto(id=user.id, active_internal_squads=current)
            )
            return True, None
        except ApiError as e:
            logger.error(f"[REMNAWAVE] add_internal_squad_to_user ApiError: {e.message}")
            return False, e.message
        except Exception as e:
            logger.error(f"[REMNAWAVE] add_internal_squad_to_user: {type(e).__name__}: {e}")
            return False, str(e)

    @staticmethod
    def _looks_like_full_uuid(token: str) -> bool:
        return len(token) == 36 and token.count('-') == 4

    @staticmethod
    def _extract_user_id_from_sdk_user(user_response: Any) -> Optional[int]:
        raw_id = getattr(user_response, 'id', None)
        if raw_id is None:
            return None
        try:
            return int(raw_id)
        except (TypeError, ValueError):
            return None

    async def _find_user_id_by_vless_uuid(self, vless_uuid: str) -> Optional[int]:
        target = str(vless_uuid or '').strip().lower()
        if not target:
            return None
        cursor: Optional[int] = None
        while True:
            resp = await self._sdk.users.get_users_stream(size=1000, cursor=cursor)
            for user in resp.users or []:
                vless = getattr(user, 'vless_uuid', None)
                if vless is not None and str(vless).lower() == target:
                    return self._extract_user_id_from_sdk_user(user)
            if not getattr(resp, 'has_more', False) or getattr(resp, 'next_cursor', None) is None:
                break
            cursor = resp.next_cursor
        return None

    async def _resolve_user_id(self, user_ref: Any) -> Optional[int]:
        if user_ref is None:
            return None
        if isinstance(user_ref, int):
            return user_ref
        s = str(user_ref).strip()
        if not s:
            return None
        if s.isdigit():
            return int(s)
        if self._looks_like_full_uuid(s):
            return await self._find_user_id_by_vless_uuid(s)
        try:
            user = await self._sdk.users.get_user_by_short_uuid(s)
            return self._extract_user_id_from_sdk_user(user)
        except ApiError as e:
            if e.status_code == 404 or e.code in ('A063', 'A006', 'USER_NOT_FOUND', 'NOT_FOUND'):
                return None
            raise

    async def _get_user_model(self, user_ref: Any) -> Optional[Any]:
        uid = await self._resolve_user_id(user_ref)
        if uid is None:
            return None
        try:
            return await self._sdk.users.get_user_by_id(uid)
        except ApiError as e:
            if e.status_code == 404 or e.code in ('A063', 'A006', 'USER_NOT_FOUND', 'NOT_FOUND'):
                return None
            raise

    async def _stream_first_user(self, **filters: Any) -> Optional[Any]:
        resp = await self._sdk.users.get_users_stream(size=10, **filters)
        users = resp.users or []
        return users[0] if users else None

    async def index_existing_user_ids(self) -> dict[str, dict]:
        """Один проход по панели: vless UUID, short UUID и Telegram ID → numeric id."""
        await self._ensure_initialized()
        by_vless: dict[str, int] = {}
        by_short: dict[str, int] = {}
        by_tg: dict[int, int] = {}
        cursor: Optional[int] = None
        while True:
            resp = await self._sdk.users.get_users_stream(size=1000, cursor=cursor)
            for user in resp.users or []:
                uid = self._extract_user_id_from_sdk_user(user)
                if uid is None:
                    continue
                vless = getattr(user, 'vless_uuid', None)
                if vless is not None:
                    by_vless[str(vless).lower()] = uid
                short = getattr(user, 'short_uuid', None)
                if short:
                    by_short[str(short)] = uid
                    by_short[str(short).lower()] = uid
                tg = getattr(user, 'telegram_id', None)
                if tg is not None:
                    try:
                        by_tg[int(tg)] = uid
                    except (TypeError, ValueError):
                        pass
            if not getattr(resp, 'has_more', False) or getattr(resp, 'next_cursor', None) is None:
                break
            cursor = resp.next_cursor
        return {'vless': by_vless, 'short': by_short, 'tg': by_tg}

    async def get_sdk_user_for_local_record(self, user: Dict[str, Any]) -> Optional[Any]:
        """UserResponseDto по локальной записи users."""
        await self._ensure_initialized()
        rw_id = user.get('remnawave_user_id')
        if rw_id is not None:
            try:
                return await self._sdk.users.get_user_by_id(int(rw_id))
            except ApiError as e:
                if e.status_code != 404 and e.code not in ('A063', 'A006', 'USER_NOT_FOUND', 'NOT_FOUND'):
                    raise
        if user.get('remnawave_short_uuid'):
            try:
                return await self._sdk.users.get_user_by_short_uuid(user['remnawave_short_uuid'])
            except ApiError as e:
                if e.status_code != 404 and e.code not in ('A063', 'A006', 'USER_NOT_FOUND', 'NOT_FOUND'):
                    raise
        vless = user.get('xui_client_uuid')
        if vless:
            model = await self._get_user_model(vless)
            if model:
                return model
        tg = user.get('telegram_id')
        if tg is not None:
            u = await self._stream_first_user(telegram_id=str(int(tg)))
            if u:
                return u
        email = user.get('xui_client_email')
        if email:
            u = await self._stream_first_user(email=str(email))
            if u:
                return u
        username = user.get('remnawave_username')
        if username:
            try:
                return await self._sdk.users.get_user_by_username(username)
            except ApiError as e:
                if e.status_code != 404 and e.code not in ('A063', 'A006', 'USER_NOT_FOUND', 'NOT_FOUND'):
                    raise
        return None

    async def _fetch_user_id_by_vless_uuid(self, token: str) -> Optional[int]:
        return await self._find_user_id_by_vless_uuid(token)

    async def _fetch_user_id_by_short_uuid(self, token: str) -> Optional[int]:
        user_response = await self._sdk.users.get_user_by_short_uuid(token)
        return self._extract_user_id_from_sdk_user(user_response)

    async def resolve_remnawave_user_id(self, client_uuid: str) -> Optional[int]:
        """
        Ищет numeric id пользователя в Remnawave по токену подписки (vless UUID или shortUuid).
        """
        await self._ensure_initialized()
        token = str(client_uuid or '').strip()
        if not token:
            return None

        attempts = (
            self._fetch_user_id_by_vless_uuid,
            self._fetch_user_id_by_short_uuid,
        )
        if not self._looks_like_full_uuid(token):
            attempts = (attempts[1], attempts[0])

        for fetcher in attempts:
            try:
                user_id = await fetcher(token)
                if user_id is not None:
                    return user_id
            except ApiError as e:
                if e.status_code == 404 or e.code in ('A063', 'A006', 'USER_NOT_FOUND', 'NOT_FOUND'):
                    continue
                raise

        return None
    
    async def update_user_subscription(
        self,
        user_uuid: str,
        days_to_add: int,
        traffic_limit_gb: Optional[int] = None,
        traffic_to_add_gb: Optional[int] = None,
        current_expiry: Optional[datetime] = None,
        apply_default_squad: bool = False,
        hwid_device_limit: Optional[int] = None,
        target_expiry: Optional[datetime] = None,
        tag: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """
        Продлевает подписку пользователя
        
        Args:
            user_uuid: UUID пользователя
            days_to_add: Количество дней для добавления
            traffic_limit_gb: Новый лимит трафика в ГБ (0 = безлимит; None = не задавать абсолютный лимит)
            traffic_to_add_gb: Количество ГБ трафика для добавления к текущему лимиту (опционально)
            current_expiry: Текущая дата окончания подписки из БД (опционально, если не указана, берется из Remnawave API)
            hwid_device_limit: Лимит устройств из бота (users.limit_ip). None — оставить текущий в панели.
            tag: Новый тег панели (TRIAL / PAID). None — оставить текущий.

        Returns:
            Обновленные данные пользователя или None
        """
        await self._ensure_initialized()
        
        try:
            # Получаем текущие данные пользователя
            current_user = await self._get_user_model(user_uuid)
            if not current_user:
                logger.error(f"[REMNAWAVE] Пользователь {user_uuid} не найден для обновления")
                return None
            user_id = current_user.id
            
            # Вычисляем новую дату окончания
            # Используем current_expiry из БД, если передан, иначе берем из Remnawave API
            if current_expiry:
                # Приводим к UTC, если нужно
                if current_expiry.tzinfo is None:
                    current_expiry = current_expiry.replace(tzinfo=timezone.utc)
                else:
                    current_expiry = current_expiry.astimezone(timezone.utc)
                
                # Используем время из БД как базовое
                if current_expiry > datetime.now(timezone.utc):
                    new_expire_at = current_expiry + timedelta(days=days_to_add)
                else:
                    new_expire_at = datetime.now(timezone.utc) + timedelta(days=days_to_add)
                logger.debug(f"[REMNAWAVE] Используем время из БД ({current_expiry}) как базовое для расчета новой даты окончания")
            else:
                # Fallback: используем время из Remnawave API
                current_expire = current_user.expire_at
                if current_expire and current_expire > datetime.now(timezone.utc):
                    new_expire_at = current_expire + timedelta(days=days_to_add)
                else:
                    new_expire_at = datetime.now(timezone.utc) + timedelta(days=days_to_add)
                logger.debug(f"[REMNAWAVE] Используем время из Remnawave API ({current_expire}) как базовое для расчета новой даты окончания")

            if target_expiry is not None:
                if target_expiry.tzinfo is None:
                    new_expire_at = target_expiry.replace(tzinfo=timezone.utc)
                else:
                    new_expire_at = target_expiry.astimezone(timezone.utc)

            # Remnawave не принимает expire_at в прошлом — при уменьшении «ниже сейчас» ставим почти сразу.
            now_utc = datetime.now(timezone.utc)
            if new_expire_at <= now_utc:
                new_expire_at = now_utc + timedelta(seconds=5)
                logger.info(
                    f"[REMNAWAVE] Новая дата окончания была в прошлом — выставляем expire_at через 5с ({new_expire_at.isoformat()})"
                )
            
            # Вычисляем новый лимит трафика
            new_traffic_limit_bytes = None
            set_unlimited = False
            if traffic_limit_gb is not None:
                if traffic_limit_gb > 0:
                    new_traffic_limit_bytes = int(traffic_limit_gb * 1024 * 1024 * 1024)
                else:
                    # 0 ГБ в тарифе = безлимит в Remnawave
                    new_traffic_limit_bytes = 0
                    set_unlimited = True
                    logger.info(f"[REMNAWAVE] Тариф 0 GB — ставим безлимит трафика")
            elif traffic_to_add_gb is not None and traffic_to_add_gb > 0:
                # Если указано количество для добавления, добавляем к текущему лимиту
                current_limit_bytes = current_user.traffic_limit_bytes
                if current_limit_bytes and current_limit_bytes > 0:
                    # Текущий лимит в ГБ
                    current_limit_gb = current_limit_bytes / (1024 ** 3)
                    # Новый лимит = текущий + добавленный
                    new_limit_gb = current_limit_gb + traffic_to_add_gb
                    new_traffic_limit_bytes = int(new_limit_gb * 1024 * 1024 * 1024)
                    logger.info(f"[REMNAWAVE] Продление трафика: текущий лимит {current_limit_gb:.1f}GB, добавляем {traffic_to_add_gb}GB, новый лимит {new_limit_gb:.1f}GB")
                else:
                    # Если текущий лимит безлимит (0 или None), убираем безлимит и устанавливаем лимит = купленные GB
                    # Использованный трафик будет обнулен после обновления пользователя
                    new_traffic_limit_bytes = int(traffic_to_add_gb * 1024 * 1024 * 1024)
                    logger.info(f"[REMNAWAVE] Текущий лимит безлимит, убираем безлимит и устанавливаем лимит = {traffic_to_add_gb}GB (купленные GB)")
            else:
                # Сохраняем текущий лимит
                new_traffic_limit_bytes = current_user.traffic_limit_bytes
            
            # Определяем, какие internal squads использовать
            if apply_default_squad:
                # Применяем squad из настроек (для платного продления и покупки гигабайт)
                current_squads = []
                default_squad_uuid = app_conf.get('remnawave_default_internal_squad_uuid')
                if default_squad_uuid:
                    try:
                        # Поддерживаем несколько UUID через запятую
                        squad_uuids_str = [s.strip() for s in default_squad_uuid.split(',')]
                        for squad_uuid_str in squad_uuids_str:
                            if squad_uuid_str:  # Пропускаем пустые строки
                                squad_uuid_obj = UUID(squad_uuid_str)
                                current_squads.append(squad_uuid_obj)
                        if current_squads:
                            logger.info(f"[REMNAWAVE] Применяется {len(current_squads)} default internal squad(s) из настроек: {default_squad_uuid}")
                    except ValueError as e:
                        logger.warning(f"[REMNAWAVE] Неверный формат UUID для default internal squad: {default_squad_uuid}, ошибка: {e}")
                        # Fallback: сохраняем текущие squads
                        current_squads = [s.uuid for s in current_user.active_internal_squads] if current_user.active_internal_squads else []
                else:
                    # Если настройка не указана, сохраняем текущие squads
                    current_squads = [s.uuid for s in current_user.active_internal_squads] if current_user.active_internal_squads else []
            else:
                # Сохраняем текущие internal squads (для промо кодов, бонусов, бесплатного продления)
                current_squads = [s.uuid for s in current_user.active_internal_squads] if current_user.active_internal_squads else []
            
            # Подготавливаем данные для обновления, исключая None и невалидные значения
            # Проверяем tag на соответствие паттерну (только заглавные буквы, цифры и подчеркивания)
            tag_value = None
            if current_user.tag:
                tag_pattern = r"^[A-Z0-9_]+$"
                if re.match(tag_pattern, current_user.tag):
                    tag_value = current_user.tag
                else:
                    logger.warning(f"[REMNAWAVE] Тег '{current_user.tag}' не соответствует паттерну, будет пропущен")
            
            # Создаем словарь с данными для обновления, исключая None значения для полей с ограничениями
            update_data = {
                "id": user_id,
                "expire_at": new_expire_at,
            }
            
            # Добавляем только не-None значения для полей с ограничениями
            if new_traffic_limit_bytes is not None:
                update_data["traffic_limit_bytes"] = new_traffic_limit_bytes
            
            if current_squads:
                update_data["active_internal_squads"] = current_squads
            
            # Не передаем статус EXPIRED или LIMITED - они управляются Remnawave автоматически
            # Разрешаем передавать только ACTIVE или DISABLED
            if current_user.status is not None and current_user.status not in ["EXPIRED", "LIMITED"]:
                update_data["status"] = current_user.status
            elif current_user.status in ["EXPIRED", "LIMITED"]:
                logger.debug(f"[REMNAWAVE] Статус '{current_user.status}' не передается в запрос обновления (управляется Remnawave)")
            
            if current_user.description is not None:
                update_data["description"] = current_user.description
            
            if current_user.email is not None:
                update_data["email"] = current_user.email
            
            if current_user.telegram_id is not None:
                update_data["telegram_id"] = current_user.telegram_id
            
            if current_user.traffic_limit_strategy is not None:
                update_data["traffic_limit_strategy"] = current_user.traffic_limit_strategy

            if tag:
                tag_value = tag
            if tag_value is not None:
                update_data["tag"] = tag_value
            
            hwid_limit = _hwid_limit_from_bot(hwid_device_limit)
            if hwid_limit is None and current_user.hwid_device_limit is not None and current_user.hwid_device_limit >= 0:
                hwid_limit = current_user.hwid_device_limit
            if hwid_limit is not None:
                update_data["hwid_device_limit"] = hwid_limit
            
            # Создаем запрос на обновление
            update_request = UpdateUserBodyDto(**update_data)
            
            logger.info(
                f"[REMNAWAVE] Обновление подписки: user_id={user_id}, +{days_to_add} дней, "
                f"hwid_limit={hwid_limit}"
            )
            logger.debug(f"[REMNAWAVE] Данные для обновления: {update_data}")
            
            # Сохраняем информацию о том, был ли безлимит, для последующего обнуления трафика
            was_unlimited = not current_user.traffic_limit_bytes or current_user.traffic_limit_bytes == 0
            traffic_was_added = traffic_to_add_gb is not None and traffic_to_add_gb > 0
            
            updated_user = await self._sdk.users.update_user(update_request)
            
            # Если был безлимит и мы добавили трафик, нужно обнулить использованный трафик
            # Это делается после обновления лимита, чтобы не потерять изменения
            if was_unlimited and traffic_was_added:
                try:
                    # Обнуляем использованный трафик после установки лимита
                    await self._sdk.users.reset_user_traffic(user_id)
                    logger.info(f"[REMNAWAVE] Использованный трафик обнулен после установки лимита {traffic_to_add_gb}GB (был безлимит)")
                    updated_user = await self._sdk.users.get_user_by_id(user_id)
                except Exception as e:
                    logger.warning(f"[REMNAWAVE] Не удалось обнулить использованный трафик после установки лимита: {e}")
            elif set_unlimited:
                try:
                    await self._sdk.users.reset_user_traffic(user_id)
                    logger.info(f"[REMNAWAVE] Использованный трафик сброшен после перехода на безлимит")
                    updated_user = await self._sdk.users.get_user_by_id(user_id)
                except Exception as e:
                    logger.warning(f"[REMNAWAVE] Не удалось сбросить трафик после безлимита: {e}")
            
            logger.success(f"[REMNAWAVE] Подписка обновлена: новый срок до {updated_user.expire_at}")
            
            return _user_model_to_dict(updated_user)
            
        except ApiError as e:
            error_details = ""
            if hasattr(e, 'error') and hasattr(e.error, 'errors') and e.error.errors:
                error_details = f", детали: {e.error.errors}"
            logger.error(f"[REMNAWAVE] Ошибка API при обновлении подписки: код={e.code}, сообщение={e.message}{error_details}")
            logger.debug(f"[REMNAWAVE] Полный ответ ошибки: {e.error if hasattr(e, 'error') else 'N/A'}")
            return None
        except Exception as e:
            logger.error(f"[REMNAWAVE] Ошибка при обновлении подписки: {type(e).__name__}: {e}")
            import traceback
            traceback.print_exc()
            return None

    async def extend_user_expire_at(
        self,
        user_uuid: str,
        expire_at: datetime,
    ) -> Dict[str, Any]:
        """Продлевает только expire_at одним PATCH без предварительного GET."""
        await self._ensure_initialized()
        if expire_at.tzinfo is None:
            expire_at = expire_at.replace(tzinfo=timezone.utc)
        else:
            expire_at = expire_at.astimezone(timezone.utc)
        try:
            user_id = await self._resolve_user_id(user_uuid)
            if user_id is None:
                raise NotFoundError(message=f"User not found: {user_uuid}")
            update_request = UpdateUserBodyDto(
                id=user_id,
                expire_at=expire_at,
            )
            updated_user = await self._sdk.users.update_user(update_request)
            return {
                "remnawave_user_id": updated_user.id,
                "uuid": _vless_uuid_str(updated_user),
                "expire_at": updated_user.expire_at,
            }
        except NotFoundError:
            raise
        except ApiError as e:
            logger.error(
                f"[REMNAWAVE] extend_user_expire_at {user_uuid}: "
                f"код={e.code}, сообщение={e.message}"
            )
            raise
        except Exception as e:
            logger.error(
                f"[REMNAWAVE] extend_user_expire_at {user_uuid}: "
                f"{type(e).__name__}: {e}"
            )
            raise

    async def set_hwid_device_limit(self, user_ref: Any, limit_ip: int) -> bool:
        """PATCH только hwidDeviceLimit. 0 = без лимита. Ошибка панели не бросается наружу."""
        hwid_limit = _hwid_limit_from_bot(limit_ip)
        if hwid_limit is None:
            logger.warning(f"[REMNAWAVE] set_hwid_device_limit: некорректный лимит {limit_ip!r}")
            return False
        await self._ensure_initialized()
        try:
            user_id = await self._resolve_user_id(user_ref)
            if user_id is None:
                logger.warning(f"[REMNAWAVE] set_hwid_device_limit: пользователь не найден ({user_ref})")
                return False
            update_request = UpdateUserBodyDto(
                id=user_id,
                hwid_device_limit=hwid_limit,
            )
            await self._sdk.users.update_user(update_request)
            logger.info(f"[REMNAWAVE] hwidDeviceLimit={hwid_limit} для user_id={user_id}")
            return True
        except ApiError as e:
            logger.error(
                f"[REMNAWAVE] set_hwid_device_limit {user_ref}: код={e.code}, сообщение={e.message}"
            )
            return False
        except Exception as e:
            logger.error(
                f"[REMNAWAVE] set_hwid_device_limit {user_ref}: {type(e).__name__}: {e}"
            )
            return False

    async def set_hwid_device_limit_for_telegram_id(self, telegram_id: int, limit_ip: int) -> bool:
        """Синхронизирует users.limit_ip → Remnawave по записи в БД бота."""
        try:
            import db_helpers
            user = await db_helpers.get_user(telegram_id)
        except Exception as e:
            logger.warning(f"[REMNAWAVE] set_hwid_device_limit_for_telegram_id {telegram_id}: {e}")
            return False
        user_ref = _local_user_rw_ref(user)
        if user_ref is None:
            logger.info(
                f"[REMNAWAVE] set_hwid_device_limit_for_telegram_id {telegram_id}: "
                f"нет remnawave_user_id / xui_client_uuid — пропуск"
            )
            return False
        return await self.set_hwid_device_limit(user_ref, limit_ip)

    async def set_user_tag(self, user_ref: Any, tag: str) -> bool:
        """PATCH только тега (TRIAL / PAID). Ошибка панели не бросается наружу."""
        await self._ensure_initialized()
        try:
            user_id = await self._resolve_user_id(user_ref)
            if user_id is None:
                logger.info(f"[REMNAWAVE] set_user_tag: пользователь не найден ({user_ref})")
                return False
            await self._sdk.users.update_user(UpdateUserBodyDto(id=user_id, tag=tag))
            logger.info(f"[REMNAWAVE] tag={tag} для user_id={user_id}")
            return True
        except ApiError as e:
            logger.error(f"[REMNAWAVE] set_user_tag {user_ref}: код={e.code}, сообщение={e.message}")
            return False
        except Exception as e:
            logger.error(f"[REMNAWAVE] set_user_tag {user_ref}: {type(e).__name__}: {e}")
            return False

    async def get_all_user_tags(self) -> List[str]:
        """Теги, которые уже есть в панели (GET /users/tags)."""
        await self._ensure_initialized()
        try:
            resp = await self._sdk.users.get_all_tags()
            return sorted(str(t) for t in (getattr(resp, 'tags', None) or []) if t)
        except Exception as e:
            logger.warning(f"[REMNAWAVE] get_all_user_tags: {type(e).__name__}: {e}")
            return []

    async def set_user_tag_for_telegram_id(self, telegram_id: int, tag: str) -> bool:
        """Тег по записи в БД бота; нет пользователя в панели — пропуск."""
        try:
            import db_helpers
            user = await db_helpers.get_user(telegram_id)
        except Exception as e:
            logger.warning(f"[REMNAWAVE] set_user_tag_for_telegram_id {telegram_id}: {e}")
            return False
        user_ref = _local_user_rw_ref(user)
        if user_ref is None:
            return False
        return await self.set_user_tag(user_ref, tag)

    async def bulk_set_user_tag(self, user_ids: List[int], tag: str) -> Dict[str, int]:
        """Тег пачками по 1000 (POST /users/bulk/update); при ошибке пачки — по одному."""
        out = {'synced': 0, 'failed': 0}
        ids = [int(uid) for uid in user_ids or []]
        if not ids:
            return out
        await self._ensure_initialized()
        fields = UpdateUserFields(tag=tag)
        for offset in range(0, len(ids), 1000):
            chunk = ids[offset:offset + 1000]
            try:
                await self._sdk.users_bulk_actions.bulk_update_users(
                    BulkUpdateUsersRequestDto(user_ids=chunk, fields=fields)
                )
                out['synced'] += len(chunk)
            except Exception as e:
                logger.warning(f"[REMNAWAVE] bulk tag={tag} chunk={len(chunk)}: {e}; по одному")
                for uid in chunk:
                    if await self.set_user_tag(uid, tag):
                        out['synced'] += 1
                    else:
                        out['failed'] += 1
        return out

    async def bulk_delete_users(self, user_ids: List[int]) -> int:
        """Удаляет пользователей пачками до 1000 (POST /users/bulk/delete).

        На вход — числовые id панели. Наличие каждого в Remnawave не проверяется.
        Возвращает, сколько id отправлено.
        """
        unique: List[int] = []
        seen: set[int] = set()
        for raw in user_ids or []:
            try:
                uid = int(raw)
            except (TypeError, ValueError):
                continue
            if uid in seen:
                continue
            seen.add(uid)
            unique.append(uid)
        if not unique:
            return 0
        await self._ensure_initialized()
        for offset in range(0, len(unique), 1000):
            chunk = unique[offset:offset + 1000]
            await self._sdk.users_bulk_actions.bulk_delete_users(
                BulkDeleteUsersRequestDto(user_ids=chunk)
            )
            logger.info(f"[REMNAWAVE] bulk delete: отправлено {len(chunk)} id")
        return len(unique)

    async def collect_panel_user_ids(self) -> Optional[set]:
        """Numeric id всех пользователей в панели. None — стрим не удался."""
        await self._ensure_initialized()
        ids: set = set()
        try:
            cursor: Optional[int] = None
            while True:
                resp = await self._sdk.users.get_users_stream(size=1000, cursor=cursor)
                for user in resp.users or []:
                    uid = getattr(user, 'id', None)
                    if uid is not None:
                        try:
                            ids.add(int(uid))
                        except (TypeError, ValueError):
                            continue
                if not getattr(resp, 'has_more', False) or getattr(resp, 'next_cursor', None) is None:
                    break
                cursor = resp.next_cursor
            logger.info(f"[REMNAWAVE] collect_panel_user_ids: {len(ids)} пользователей в панели")
            return ids
        except Exception as e:
            logger.error(f"[REMNAWAVE] collect_panel_user_ids: {type(e).__name__}: {e}")
            return None

    async def bulk_set_hwid_device_limit(
        self,
        user_ids: List[int],
        limit_ip: int,
    ) -> Dict[str, int]:
        """
        Выставляет hwidDeviceLimit пачками по 1000 (POST /users/bulk/update).
        При ошибке пачки — PATCH по одному; не найденные считаются skipped.
        """
        out = {'synced': 0, 'skipped': 0, 'failed': 0}
        hwid_limit = _hwid_limit_from_bot(limit_ip)
        if hwid_limit is None:
            out['failed'] = len(user_ids or [])
            return out
        ids: List[int] = []
        for raw in user_ids or []:
            try:
                ids.append(int(raw))
            except (TypeError, ValueError):
                out['skipped'] += 1
        if not ids:
            return out
        await self._ensure_initialized()
        fields = UpdateUserFields(hwid_device_limit=hwid_limit)
        chunk_size = 1000
        for offset in range(0, len(ids), chunk_size):
            chunk = ids[offset:offset + chunk_size]
            try:
                await self._sdk.users_bulk_actions.bulk_update_users(
                    BulkUpdateUsersRequestDto(user_ids=chunk, fields=fields)
                )
                out['synced'] += len(chunk)
                logger.info(
                    f"[REMNAWAVE] bulk hwidDeviceLimit={hwid_limit} "
                    f"chunk={len(chunk)} ok"
                )
            except Exception as e:
                logger.warning(
                    f"[REMNAWAVE] bulk hwidDeviceLimit={hwid_limit} "
                    f"chunk={len(chunk)}: {e}; fallback по одному"
                )
                for uid in chunk:
                    try:
                        ok = await self.set_hwid_device_limit(uid, hwid_limit)
                        if ok:
                            out['synced'] += 1
                        else:
                            out['skipped'] += 1
                    except Exception:
                        out['failed'] += 1
            if offset + chunk_size < len(ids):
                await asyncio.sleep(0.15)
        return out
    
    async def get_subscription_link(self, short_uuid: str) -> Optional[str]:
        """
        Получает ссылку на подписку для пользователя
        
        Args:
            short_uuid: Short UUID пользователя
        
        Returns:
            URL подписки или None
        """
        await self._ensure_initialized()
        
        try:
            subscription_info = await self._sdk.subscriptions.get_subscription_by_short_uuid(short_uuid)
            if subscription_info.is_found and subscription_info.subscription_url:
                return subscription_info.subscription_url
            return None
        except ApiError as e:
            logger.error(f"[REMNAWAVE] Ошибка API при получении ссылки подписки: код={e.code}, сообщение={e.message}")
            return None
        except Exception as e:
            logger.error(f"[REMNAWAVE] Ошибка при получении ссылки подписки: {type(e).__name__}: {e}")
            return None
    
    async def get_raw_subscription(self, short_uuid: str) -> Optional[Dict[str, Any]]:
        """
        Получает сырые данные подписки (с серверами/хостами)
        
        Args:
            short_uuid: Short UUID пользователя
        
        Returns:
            Dict с данными подписки или None
        """
        await self._ensure_initialized()
        
        try:
            raw_subscription = await self._sdk.subscriptions.get_raw_subscription(
                short_uuid, with_disabled_hosts=False
            )
            
            # Преобразуем в удобный формат
            hosts = []
            for host in raw_subscription.raw_hosts:
                hosts.append({
                    "address": host.address,
                    "port": host.port,
                    "protocol": host.protocol,
                    "remark": host.remark,
                    "network": host.network,
                    "host": host.host,
                    "path": host.path,
                    "tls": host.tls,
                    "sni": host.sni,
                    "alpn": host.alpn,
                    "flow": host.flow,
                    "password": {
                        "vless": host.password.vless_password,
                        "trojan": host.password.trojan_password,
                        "ss": host.password.ss_password,
                    }
                })
            
            return {
                "user": {
                    "id": raw_subscription.user.id,
                    "uuid": _vless_uuid_str(raw_subscription.user),
                    "short_uuid": raw_subscription.user.short_uuid,
                    "username": raw_subscription.user.username,
                    "vless_uuid": _vless_uuid_str(raw_subscription.user),
                },
                "hosts": hosts,
                "REDACTED_CONFIG_VALUE_url": raw_subscription.subscription_url if hasattr(raw_subscription, 'REDACTED_CONFIG_VALUE_url') else None,
            }
            
        except ApiError as e:
            logger.error(f"[REMNAWAVE] Ошибка API при получении сырой подписки: код={e.code}, сообщение={e.message}")
            return None
        except Exception as e:
            logger.error(f"[REMNAWAVE] Ошибка при получении сырой подписки: {type(e).__name__}: {e}")
            return None
    
    async def delete_user(self, user_uuid: str) -> bool:
        """
        Удаляет пользователя
        
        Args:
            user_uuid: UUID пользователя
        
        Returns:
            True если успешно, False иначе
        """
        await self._ensure_initialized()
        
        try:
            user_id = await self._resolve_user_id(user_uuid)
            if user_id is None:
                logger.warning(f"[REMNAWAVE] delete_user: не найден id для {user_uuid}")
                return False
            await self._sdk.users.delete_user(user_id)
            logger.info(f"[REMNAWAVE] Пользователь id={user_id} удален")
            return True
        except ApiError as e:
            logger.error(f"[REMNAWAVE] Ошибка API при удалении пользователя: код={e.code}, сообщение={e.message}")
            return False
        except Exception as e:
            logger.error(f"[REMNAWAVE] Ошибка при удалении пользователя: {type(e).__name__}: {e}")
            return False
    
    async def reset_user_traffic(self, user_uuid: str, apply_default_squad: bool = False) -> Optional[Dict[str, Any]]:
        """
        Сбрасывает использованный трафик пользователя
        
        Args:
            user_uuid: UUID пользователя в Remnawave
            apply_default_squad: Применить squad из настроек после сброса трафика (для платных операций)
        
        Returns:
            Обновленные данные пользователя или None при ошибке
        """
        await self._ensure_initialized()
        
        try:
            user_id = await self._resolve_user_id(user_uuid)
            if user_id is None:
                logger.error(f"[REMNAWAVE] reset_user_traffic: не найден id для {user_uuid}")
                return None
            updated_user = await self._sdk.users.reset_user_traffic(user_id)
            logger.success(f"[REMNAWAVE] Трафик сброшен для пользователя id={user_id}")
            
            # Если нужно применить squad из настроек (для платных операций)
            if apply_default_squad:
                try:
                    default_squad_uuid = app_conf.get('remnawave_default_internal_squad_uuid')
                    if default_squad_uuid:
                        # Получаем текущего пользователя для обновления
                        current_user = await self._sdk.users.get_user_by_id(user_id)
                        if current_user:
                            # Подготавливаем список squads из настроек
                            squad_uuids_list = []
                            try:
                                squad_uuids_str = [s.strip() for s in default_squad_uuid.split(',')]
                                for squad_uuid_str in squad_uuids_str:
                                    if squad_uuid_str:
                                        squad_uuid_obj = UUID(squad_uuid_str)
                                        squad_uuids_list.append(squad_uuid_obj)
                                if squad_uuids_list:
                                    update_request = UpdateUserBodyDto(
                                        id=user_id,
                                        active_internal_squads=squad_uuids_list,
                                        expire_at=current_user.expire_at,
                                        traffic_limit_bytes=current_user.traffic_limit_bytes,
                                        traffic_limit_strategy=current_user.traffic_limit_strategy,
                                        status=current_user.status if current_user.status not in ["EXPIRED", "LIMITED"] else None,
                                        description=current_user.description,
                                        email=current_user.email,
                                        telegram_id=current_user.telegram_id,
                                        hwid_device_limit=current_user.hwid_device_limit,
                                        tag=current_user.tag if current_user.tag and re.match(r"^[A-Z0-9_]+$", current_user.tag) else None
                                    )
                                    updated_user = await self._sdk.users.update_user(update_request)
                                    logger.info(f"[REMNAWAVE] Применен squad из настроек при сбросе трафика для user_id={user_id}")
                            except ValueError as e:
                                logger.warning(f"[REMNAWAVE] Неверный формат UUID для default internal squad при сбросе трафика: {default_squad_uuid}, ошибка: {e}")
                except Exception as e:
                    logger.warning(f"[REMNAWAVE] Ошибка применения squad при сбросе трафика: {e}")
                    # Продолжаем выполнение, даже если не удалось применить squad
            
            result = _user_model_to_dict(updated_user)
            result["traffic_used_bytes"] = getattr(updated_user, 'traffic_used_bytes', 0)
            result["last_traffic_reset_at"] = getattr(updated_user, 'last_traffic_reset_at', None)
            return result
        except ApiError as e:
            logger.error(f"[REMNAWAVE] Ошибка API при сбросе трафика: код={e.code}, сообщение={e.message}")
            return None
        except Exception as e:
            logger.error(f"[REMNAWAVE] Ошибка при сбросе трафика: {type(e).__name__}: {e}")
            import traceback
            traceback.print_exc()
            return None
    
    async def get_nodes_metrics(self) -> Optional[Dict[str, Any]]:
        """
        Метрики нод: GET /system/nodes/metrics (Prometheus / Xray).

        В актуальном API ответ — NodeMetric с inboundsStats / outboundsStats (счётчики по тегам).
        Поля cpu_usage / network_* на уровне ноды в модели отсутствуют (возвращают None).

        Дополнительно считаем сумму байт по инбаундам и аутбандам для отображения на дашборде,
        когда недоступен realtime bandwidth.
        """
        await self._ensure_initialized()

        try:
            metrics_response = await self._sdk.system.get_nodes_metrics()

            nodes_data: List[Dict[str, Any]] = []
            for node in metrics_response.nodes:
                node_uuid = str(node.node_uuid) if getattr(node, 'node_uuid', None) else None

                users_online = getattr(node, 'users_online', None)
                connected_users = getattr(node, 'connected_users', users_online)

                in_stats = getattr(node, 'inbounds_stats', None) or []
                out_stats = getattr(node, 'outbounds_stats', None) or []
                in_up, in_dn = _sum_traffic_stat_list(in_stats)
                out_up, out_dn = _sum_traffic_stat_list(out_stats)

                nodes_data.append({
                    'uuid': node_uuid,
                    'node_uuid': node_uuid,
                    'name': getattr(node, 'node_name', None) or getattr(node, 'name', None),
                    'connected_users': connected_users,
                    'users_online': users_online,
                    'cpu_usage': getattr(node, 'cpu_usage', None),
                    'memory_usage': getattr(node, 'memory_usage', None),
                    'network_upload': getattr(node, 'network_upload', None),
                    'network_download': getattr(node, 'network_download', None),
                    'uptime': getattr(node, 'uptime', None),
                    'last_seen': getattr(node, 'last_seen', None),
                    'is_online': bool(users_online) if users_online is not None else None,
                    'upload': getattr(node, 'upload', None),
                    'download': getattr(node, 'download', None),
                    'metrics_inbound_upload_bytes': in_up,
                    'metrics_inbound_download_bytes': in_dn,
                    'metrics_outbound_upload_bytes': out_up,
                    'metrics_outbound_download_bytes': out_dn,
                    'inbound_stats': _traffic_stat_rows(in_stats),
                    'outbound_stats': _traffic_stat_rows(out_stats),
                })
                logger.debug(
                    f'[REMNAWAVE] Метрика ноды: UUID={node_uuid}, users_online={users_online}, '
                    f'inbound Σ↑{in_up:.0f} ↓{in_dn:.0f} B'
                )

            return {'nodes': nodes_data}

        except ApiError as e:
            logger.error(f'[REMNAWAVE] Ошибка API при получении метрик нод: код={e.code}, сообщение={e.message}')
            return None
        except Exception as e:
            logger.error(f'[REMNAWAVE] Ошибка при получении метрик нод: {type(e).__name__}: {e}')
            import traceback
            traceback.print_exc()
            return None

    async def get_nodes_realtime_speed_by_uuid(self) -> Dict[str, Dict[str, float]]:
        """Текущая скорость трафика по нодам: GET /bandwidth-stats/nodes/realtime.

        Дополняет ``get_nodes_metrics`` (там — накопительные счётчики; здесь — мгновенная скорость,
        если роут включён на панели).

        Returns:
            ``{ normalized_uuid: {"network_upload": float, "network_download": float} }``
            значения в **байтах/сек** (как ожидает веб-админка: ``* 8`` → bps).
        """
        await self._ensure_initialized()
        try:
            items: list = []
            fn = getattr(self._sdk.bandwidthstats, 'get_nodes_realtime_usage', None)
            if callable(fn):
                try:
                    resp = await fn()
                    if resp:
                        items = getattr(resp, 'root', None)
                        if items is None:
                            try:
                                items = list(resp)
                            except TypeError:
                                items = []
                except ApiError:
                    raise
                except Exception:
                    items = []
            if not items:
                resp = await self._sdk.bandwidthstats.client.get('/bandwidth-stats/nodes/realtime')
                resp.raise_for_status()
                payload = resp.json()
                raw = payload.get('response', payload) if isinstance(payload, dict) else payload
                items = raw if isinstance(raw, list) else []
            if not items:
                return {}
            out: Dict[str, Dict[str, float]] = {}
            skipped_uid = 0
            for item in items:
                d = _realtime_bandwidth_row_as_dict(item)
                uid_raw = d.get('nodeUuid') or d.get('node_uuid')
                uid = normalize_remnawave_node_uuid(uid_raw)
                if not uid:
                    skipped_uid += 1
                    continue
                up_bps = _coalesce_float(d, 'uploadSpeedBps', 'upload_speed_bps')
                dn_bps = _coalesce_float(d, 'downloadSpeedBps', 'download_speed_bps')
                total_bps = _coalesce_float(d, 'totalSpeedBps', 'total_speed_bps')
                # Некоторые сборки панели заполняют только aggregate speed
                if up_bps <= 0 and dn_bps <= 0 and total_bps > 0:
                    half = total_bps / 2.0
                    up_bps = half
                    dn_bps = half
                out[uid] = {
                    'network_upload': up_bps / 8.0,
                    'network_download': dn_bps / 8.0,
                }
            if items and not out:
                logger.warning(
                    f'[REMNAWAVE] realtime bandwidth: получено {len(items)} строк, '
                    f'но ни одна не сопоставилась по UUID (skipped_uid={skipped_uid}). '
                    f'Проверьте формат nodeUuid в ответе панели.'
                )
            elif out:
                logger.debug(f'[REMNAWAVE] realtime bandwidth: {len(out)} нод')
            return out
        except ApiError as e:
            logger.warning(f'[REMNAWAVE] realtime bandwidth ApiError: код={e.code}, {e.message}')
            return {}
        except Exception as e:
            logger.warning(f'[REMNAWAVE] realtime bandwidth: {type(e).__name__}: {e}')
            return {}
    
    async def get_online_telegram_ids(
        self,
        window_seconds: int = 180,
        page_size: int = 500,
        max_pages: int = 1000,
    ) -> set:
        """Множество telegram_id клиентов, онлайн «сейчас».

        Листает /api/users постранично и берёт тех, у кого ``onlineAt`` свежее
        ``window_seconds`` и есть ``telegram_id``. Используется фоновой задачей
        веб-админки (раз в ~10 мин) для бейджа «Онлайн» в таблице клиентов.
        """
        await self._ensure_initialized()

        def _parse_iso(v):
            if not v:
                return None
            try:
                return datetime.fromisoformat(str(v).replace('Z', '+00:00'))
            except (ValueError, TypeError):
                return None

        online: set = set()
        now = datetime.now(timezone.utc)
        threshold = now - timedelta(seconds=max(30, int(window_seconds)))
        start = 0
        pages = 0
        try:
            while pages < max_pages:
                # Сырой GET /users — устойчиво к изменениям SDK-модели (userTraffic и т.п.)
                resp = await self._sdk.users.client.get(
                    '/users', params={'start': start, 'size': page_size}
                )
                resp.raise_for_status()
                data = resp.json()
                body = data.get('response', data) if isinstance(data, dict) else data
                if isinstance(body, dict):
                    users = body.get('users') or []
                elif isinstance(body, list):
                    users = body
                else:
                    users = []
                if not users:
                    break
                for u in users:
                    if not isinstance(u, dict):
                        continue
                    tg = u.get('telegramId', u.get('telegram_id'))
                    if tg is None:
                        continue
                    ut = u.get('userTraffic') if isinstance(u.get('userTraffic'), dict) else {}
                    oa = _parse_iso(ut.get('onlineAt') or u.get('onlineAt'))
                    if oa is None:
                        continue
                    if oa.tzinfo is None:
                        oa = oa.replace(tzinfo=timezone.utc)
                    if oa >= threshold:
                        try:
                            online.add(int(tg))
                        except (TypeError, ValueError):
                            continue
                if len(users) < page_size:
                    break
                start += page_size
                pages += 1
            logger.info(f"[REMNAWAVE] Онлайн-опрос: {len(online)} онлайн (страниц={pages + 1})")
        except Exception as e:
            logger.warning(f"[REMNAWAVE] get_online_telegram_ids: {type(e).__name__}: {e}")
        return online

    async def get_remnawave_active_users_by_id(
        self,
        *,
        page_size: int = 500,
        max_pages: int = 2000,
        active_only: bool = True,
    ) -> Dict[str, Dict[str, Any]]:
        """Индекс клиентов Remnawave по /users (пагинация start/size).

        ip-control fetch-users-ips на панели с Telegram-ботом возвращает userId = telegram_id.
        Индекс нужен для колонки RW ID и fallback hwidDeviceLimit.
        """
        await self._ensure_initialized()

        def _parse_iso(v):
            if not v:
                return None
            try:
                dt = datetime.fromisoformat(str(v).replace('Z', '+00:00'))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                else:
                    dt = dt.astimezone(timezone.utc)
                return dt
            except (ValueError, TypeError):
                return None

        now = datetime.now(timezone.utc)
        out: Dict[str, Dict[str, Any]] = {}
        start = 0
        pages = 0
        try:
            while pages < max_pages:
                resp = await self._sdk.users.client.get(
                    '/users', params={'start': start, 'size': page_size}
                )
                resp.raise_for_status()
                data = resp.json()
                body = data.get('response', data) if isinstance(data, dict) else data
                if isinstance(body, dict):
                    users = body.get('users') or []
                elif isinstance(body, list):
                    users = body
                else:
                    users = []

                if not users:
                    break

                for u in users:
                    if not isinstance(u, dict):
                        continue
                    rw_id = u.get('id')
                    if rw_id is None:
                        continue
                    if active_only:
                        expire_at = _parse_iso(u.get('expireAt'))
                        if expire_at is None or expire_at <= now:
                            continue
                        status = str(u.get('status') or 'ACTIVE').upper()
                        if status in ('DISABLED', 'EXPIRED'):
                            continue
                    tg_raw = u.get('telegramId', u.get('telegram_id'))
                    telegram_id: Optional[int] = None
                    if tg_raw is not None:
                        try:
                            telegram_id = int(tg_raw)
                        except (TypeError, ValueError):
                            telegram_id = None
                    meta = {
                        'remnawave_id': int(rw_id),
                        'telegram_id': telegram_id,
                        'uuid': str(u.get('uuid') or ''),
                        'username': str(u.get('username') or '').strip(),
                        'hwid_device_limit': u.get('hwidDeviceLimit'),
                    }
                    out[str(int(rw_id))] = meta
                    if telegram_id is not None:
                        out[str(int(telegram_id))] = meta

                if len(users) < page_size:
                    break
                start += page_size
                pages += 1

            logger.info(
                f"[REMNAWAVE] Индекс пользователей Remnawave: {len(out)} ключей "
                f"(страниц /users={pages + 1}, active_only={active_only})"
            )
        except Exception as e:
            logger.warning(
                f"[REMNAWAVE] get_remnawave_active_users_by_id: {type(e).__name__}: {e}"
            )
        return out

    async def health_ping(self, timeout_seconds: float = 6.0) -> bool:
        """Лёгкая проверка доступности панели Remnawave (GET /system/health).

        Возвращает True, если панель ответила 2xx за timeout. Любая ошибка/таймаут → False.
        Используется фоновой проверкой здоровья в веб-админке.
        """
        import asyncio as _aio
        try:
            await self._ensure_initialized()
            resp = await _aio.wait_for(
                self._sdk.users.client.get('/system/health'),
                timeout=float(timeout_seconds),
            )
            return 200 <= resp.status_code < 300
        except Exception as e:
            logger.debug(f"[REMNAWAVE] health_ping fail: {type(e).__name__}: {e}")
            return False

    async def get_panel_version(self) -> Optional[str]:
        """Версия панели Remnawave из GET /system/metadata."""
        try:
            await self._ensure_initialized()
        except Exception:
            return None
        if not self._sdk:
            return None
        try:
            meta = await self._sdk.system.get_metadata()
            ver = getattr(meta, 'version', None)
            if ver:
                return str(ver).strip() or None
        except Exception as e:
            logger.debug(f"[REMNAWAVE] get_metadata: {type(e).__name__}: {e}")
        try:
            resp = await self._sdk.system.client.get('/system/metadata')
            payload = resp.json() if resp is not None else {}
            data = payload.get('response', payload) if isinstance(payload, dict) else {}
            ver = data.get('version') if isinstance(data, dict) else None
            return str(ver).strip() if ver else None
        except Exception as e:
            logger.debug(f"[REMNAWAVE] /system/metadata: {type(e).__name__}: {e}")
            return None

    async def get_user_card(self, telegram_id: int) -> Optional[Dict[str, Any]]:
        """Карточка Remnawave-пользователя по telegram_id (GET /users/stream?telegramId=)."""
        await self._ensure_initialized()
        try:
            resp = await self._sdk.users.get_users_stream(telegram_id=str(int(telegram_id)), size=5)
            if not resp.users:
                return None
            u = resp.users[0]
            ut = getattr(u, 'user_traffic', None)
            return {
                'id': u.id,
                'uuid': _vless_uuid_str(u),
                'username': u.username,
                'status': u.status,
                'traffic_limit_bytes': int(u.traffic_limit_bytes or 0),
                'used_traffic_bytes': int(getattr(ut, 'used_traffic_bytes', 0) or 0),
                'lifetime_used_traffic_bytes': int(getattr(ut, 'lifetime_used_traffic_bytes', 0) or 0),
                'online_at': getattr(ut, 'online_at', None),
                'expire_at': u.expire_at,
                'tag': getattr(u, 'tag', None) or '',
                'sub_last_opened_at': getattr(u, 'sub_last_opened_at', None),
            }
        except Exception as e:
            logger.warning(f"[REMNAWAVE] get_user_card({telegram_id}): {type(e).__name__}: {e}")
            return None

    @staticmethod
    def _bandwidth_stats_date(value: str) -> str:
        """Remnawave 3.0 bandwidth-stats принимает YYYY-MM-DD, не ISO datetime."""
        text = str(value or '').strip()
        if len(text) >= 10 and text[4] == '-' and text[7] == '-':
            return text[:10]
        return text

    @staticmethod
    def _normalize_connection_ips(raw_ips) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        for item in raw_ips or []:
            if isinstance(item, str):
                ip = item.strip()
                if ip:
                    out.append({'ip': ip, 'last_seen': None})
                continue
            if isinstance(item, dict):
                ip = str(item.get('ip') or item.get('address') or '').strip()
                if ip:
                    out.append({
                        'ip': ip,
                        'last_seen': item.get('lastSeen') or item.get('last_seen'),
                    })
                continue
            ip = str(getattr(item, 'ip', '') or '').strip()
            if ip:
                out.append({
                    'ip': ip,
                    'last_seen': getattr(item, 'last_seen', None),
                })
        return out

    @staticmethod
    def _unwrap_api_json(data: Any) -> Dict[str, Any]:
        if isinstance(data, dict):
            inner = data.get('response')
            if isinstance(inner, dict):
                return inner
            return data
        return {}

    async def _connections_request_json(
        self,
        method: str,
        path: str,
        *,
        timeout: float = 30.0,
    ) -> tuple[int, Dict[str, Any], Optional[str]]:
        """Raw HTTP к /api/connections/* без Pydantic (устойчивее к смене формата)."""
        client = self._sdk.connections.client
        api_path = path if path.startswith('/') else f'/{path}'
        try:
            resp = await client.request(method, api_path, timeout=timeout)
        except Exception as e:
            return 0, {}, f'{type(e).__name__}: {e}'
        try:
            payload = resp.json()
        except Exception:
            payload = {}
        return resp.status_code, self._unwrap_api_json(payload), None

    async def _poll_connections_job(
        self,
        get_path: str,
        *,
        timeout_seconds: float = 45.0,
        initial_delay: float = 1.5,
        poll_interval: float = 0.8,
        scope_hint: str = '',
    ) -> Dict[str, Any]:
        import asyncio as _aio

        loop = _aio.get_event_loop()
        deadline = loop.time() + float(timeout_seconds)
        await _aio.sleep(initial_delay)
        last_body: Dict[str, Any] = {}
        while loop.time() < deadline:
            status, body, net_err = await self._connections_request_json('GET', get_path)
            if net_err:
                return {'ok': False, 'error': 'network', 'message': net_err}
            last_body = body
            if status == 403:
                msg = (
                    f'Нет доступа к результату опроса ({get_path}). '
                    f'Проверьте scope API-токена: {scope_hint or "connections:*"}.'
                )
                return {'ok': False, 'error': 'forbidden', 'message': msg, 'status': 403}
            if status >= 400:
                return {
                    'ok': False,
                    'error': 'http',
                    'status': status,
                    'message': str(body.get('message') or body.get('error') or f'HTTP {status}'),
                }
            if body.get('isFailed') or body.get('is_failed'):
                return {'ok': False, 'error': 'job_failed', 'message': 'Джоба connections завершилась с ошибкой.'}

            is_done = bool(body.get('isCompleted') or body.get('is_completed'))
            progress = body.get('progress') or {}
            if not is_done and isinstance(progress, dict):
                try:
                    is_done = float(progress.get('percent') or 0) >= 100
                except (TypeError, ValueError):
                    pass
            if is_done:
                return {'ok': True, 'body': body}

            await _aio.sleep(poll_interval)

        return {
            'ok': False,
            'error': 'timeout',
            'message': 'Опрос нод не успел завершиться. Попробуйте ещё раз.',
            'body': last_body,
        }

    @staticmethod
    def _parse_connections_by_user_body(body: Dict[str, Any]) -> List[Dict[str, Any]]:
        result = body.get('result') if isinstance(body.get('result'), dict) else {}
        out: List[Dict[str, Any]] = []
        for node in result.get('nodes') or []:
            if not isinstance(node, dict):
                continue
            node_name = node.get('nodeName') or node.get('node_name') or '—'
            ips_norm = RemnawaveManager._normalize_connection_ips(node.get('ips'))
            if ips_norm:
                out.append({'node_name': node_name, 'ips': ips_norm})
        return out

    @staticmethod
    def _parse_connections_by_node_body(body: Dict[str, Any]) -> List[Dict[str, Any]]:
        result = body.get('result') if isinstance(body.get('result'), dict) else {}
        out: List[Dict[str, Any]] = []
        for user in result.get('users') or []:
            if not isinstance(user, dict):
                continue
            uid = user.get('userId') or user.get('user_id')
            ips_norm = RemnawaveManager._normalize_connection_ips(user.get('ips'))
            out.append({
                'user_id': str(uid).strip() if uid is not None else '',
                'ips': ips_norm,
            })
        return out

    async def _start_connections_job(
        self,
        post_path: str,
        *,
        scope_hint: str = '',
    ) -> Dict[str, Any]:
        status, body, net_err = await self._connections_request_json('POST', post_path)
        if net_err:
            return {'ok': False, 'error': 'network', 'message': net_err}
        if status == 403:
            msg = (
                f'Нет доступа к запуску опроса ({post_path}). '
                f'Проверьте scope API-токена: {scope_hint or "connections:*"}.'
            )
            return {'ok': False, 'error': 'forbidden', 'message': msg, 'status': 403}
        if status >= 400:
            return {
                'ok': False,
                'error': 'http',
                'status': status,
                'message': str(body.get('message') or body.get('error') or f'HTTP {status}'),
            }
        job_id = body.get('jobId') or body.get('job_id')
        if not job_id:
            return {'ok': False, 'error': 'no_job', 'message': 'Remnawave не вернул jobId.'}
        return {'ok': True, 'job_id': str(job_id)}

    async def get_user_node_usage(self, user_ref: Union[int, str], start_date: str, end_date: str) -> List[Dict[str, Any]]:
        """Трафик пользователя по нодам за период (GET /bandwidth-stats/users/{userId})."""
        await self._ensure_initialized()
        user_id = await self._resolve_user_id(user_ref)
        if user_id is None:
            return []
        start = self._bandwidth_stats_date(start_date)
        end = self._bandwidth_stats_date(end_date)
        out: List[Dict[str, Any]] = []
        try:
            resp = await self._sdk.bandwidthstats.get_stats_user_usage(
                user_id=user_id,
                start=start,
                end=end,
                top_nodes_limit=100,
            )
            data = getattr(resp, 'response', resp)
            top_nodes = getattr(data, 'top_nodes', None) or []
            for it in top_nodes:
                node_id = normalize_remnawave_node_uuid(getattr(it, 'uuid', None))
                if not node_id:
                    continue
                out.append({
                    'node_uuid': node_id,
                    'node_name': getattr(it, 'name', None) or '—',
                    'total': int(getattr(it, 'total', 0) or 0),
                })
        except Exception as e:
            logger.warning(
                f"[REMNAWAVE] get_user_node_usage stats({user_id}, {start}..{end}): "
                f"{type(e).__name__}: {e}"
            )

        if out:
            out.sort(key=lambda n: n.get('total', 0), reverse=True)
        return out

    async def get_user_usage_series(
        self,
        user_ref: Union[int, str],
        start_date: str,
        end_date: str,
    ) -> Optional[Dict[str, Any]]:
        """Дневной ряд трафика пользователя за период (GET /bandwidth-stats/users/{userId}).

        Returns:
            {'categories': [...], 'data': [байты по дням], 'total': байты, 'top_nodes': [...]}
            или None, если пользователь не найден / панель не ответила.
        """
        await self._ensure_initialized()
        user_id = await self._resolve_user_id(user_ref)
        if user_id is None:
            return None
        start = self._bandwidth_stats_date(start_date)
        end = self._bandwidth_stats_date(end_date)
        try:
            resp = await self._sdk.bandwidthstats.get_stats_user_usage(
                user_id=user_id,
                start=start,
                end=end,
                top_nodes_limit=5,
            )
            data = getattr(resp, 'response', resp)
            categories = [str(c) for c in (getattr(data, 'categories', None) or [])]
            series: List[int] = []
            for raw in (getattr(data, 'sparkline_data', None) or []):
                try:
                    series.append(int(raw or 0))
                except (TypeError, ValueError):
                    series.append(0)
            top_nodes: List[Dict[str, Any]] = []
            for it in (getattr(data, 'top_nodes', None) or []):
                top_nodes.append({
                    'name': getattr(it, 'name', None) or '—',
                    'total': int(getattr(it, 'total', 0) or 0),
                })
            return {
                'categories': categories,
                'data': series,
                'total': sum(series),
                'top_nodes': top_nodes,
            }
        except Exception as e:
            logger.warning(
                f"[REMNAWAVE] get_user_usage_series({user_id}, {start}..{end}): "
                f"{type(e).__name__}: {e}"
            )
            return None

    async def fetch_user_ips(
        self,
        user_ref: Union[int, str],
        timeout_seconds: float = 45.0,
    ) -> Dict[str, Any]:
        """IP пользователя по нодам через connections/by-user (джоба + поллинг).

        Returns:
            {'ok': True, 'nodes': [...]} или {'ok': False, 'error': ..., 'message': ...}
        """
        await self._ensure_initialized()
        user_id = await self._resolve_user_id(user_ref)
        if user_id is None:
            return {'ok': False, 'error': 'not_found', 'message': 'Пользователь не найден в Remnawave.'}

        started = await self._start_connections_job(
            f'/connections/by-user/{user_id}',
            scope_hint='connections:by-user',
        )
        if not started.get('ok'):
            logger.warning(
                f"[REMNAWAVE] fetch_user_ips start(user_id={user_id}): "
                f"{started.get('error')}: {started.get('message')}"
            )
            return started

        polled = await self._poll_connections_job(
            f'/connections/by-user/{started["job_id"]}',
            timeout_seconds=timeout_seconds,
            scope_hint='connections:by-user-result',
        )
        if not polled.get('ok'):
            logger.warning(
                f"[REMNAWAVE] fetch_user_ips poll(user_id={user_id}, job={started['job_id']}): "
                f"{polled.get('error')}: {polled.get('message')}"
            )
            return polled

        nodes = self._parse_connections_by_user_body(polled.get('body') or {})
        return {'ok': True, 'nodes': nodes}

    async def fetch_node_users_ips(
        self,
        node_uuid: str,
        timeout_seconds: float = 45.0,
    ) -> Dict[str, Any]:
        """IP всех пользователей на одной ноде (connections/by-node + поллинг)."""
        await self._ensure_initialized()
        node_uuid = str(node_uuid or '').strip()
        if not node_uuid:
            return {'ok': False, 'error': 'bad_node', 'message': 'Пустой UUID ноды.'}

        started = await self._start_connections_job(
            f'/connections/by-node/{node_uuid}',
            scope_hint='connections:by-node',
        )
        if not started.get('ok'):
            logger.warning(
                f"[REMNAWAVE] fetch_node_users_ips start({node_uuid}): "
                f"{started.get('error')}: {started.get('message')}"
            )
            return started

        polled = await self._poll_connections_job(
            f'/connections/by-node/{started["job_id"]}',
            timeout_seconds=timeout_seconds,
            scope_hint='connections:by-node-result',
        )
        if not polled.get('ok'):
            logger.warning(
                f"[REMNAWAVE] fetch_node_users_ips poll({node_uuid}, job={started['job_id']}): "
                f"{polled.get('error')}: {polled.get('message')}"
            )
            return polled

        users = self._parse_connections_by_node_body(polled.get('body') or {})
        return {'ok': True, 'users': users}

    async def fetch_all_nodes_users_ips(
        self,
        *,
        only_connected: bool = True,
        max_concurrent: int = 6,
        timeout_per_node: float = 45.0,
    ) -> Dict[str, Any]:
        """Сбор IP-сессий по всем (подключённым) нодам.

        Returns:
            {
              "nodes": [{"uuid","name","ok","users_count","error"}],
              "by_user_id": {
                "123": {"ips": {"192.0.2.1": "2026-...", ...}, "nodes": ["uuid", ...]}
              }
            }
        """
        import asyncio as _aio

        try:
            nodes = await _aio.wait_for(self.get_all_nodes(), timeout=30.0) or []
        except Exception as e:
            logger.warning(f"[REMNAWAVE] fetch_all_nodes_users_ips get_all_nodes: {type(e).__name__}: {e}")
            nodes = []
        targets = []
        for n in nodes:
            if not isinstance(n, dict):
                continue
            uuid = str(n.get('uuid') or '').strip()
            if not uuid:
                continue
            if only_connected and not n.get('is_connected'):
                continue
            if n.get('is_disabled'):
                continue
            targets.append({
                'uuid': uuid,
                'name': n.get('name') or uuid[:8],
            })

        sem = _aio.Semaphore(max(1, int(max_concurrent)))
        node_reports: List[Dict[str, Any]] = []
        by_user: Dict[str, Dict[str, Any]] = {}

        async def _one(node: Dict[str, str]) -> None:
            async with sem:
                fetched = await self.fetch_node_users_ips(
                    node['uuid'],
                    timeout_seconds=timeout_per_node,
                )
            ok = bool(fetched.get('ok'))
            users = fetched.get('users') if ok else None
            rep = {
                'uuid': node['uuid'],
                'name': node['name'],
                'ok': ok,
                'users_count': len(users) if users else 0,
                'error': None if ok else (fetched.get('error') or 'timeout_or_failed'),
                'message': fetched.get('message'),
            }
            node_reports.append(rep)
            if not ok or not users:
                return
            for u in users:
                uid = str(u.get('user_id') or '').strip()
                if not uid:
                    continue
                bucket = by_user.setdefault(uid, {'ips': {}, 'nodes': []})
                if node['uuid'] not in bucket['nodes']:
                    bucket['nodes'].append(node['uuid'])
                for ip_row in u.get('ips') or []:
                    if not isinstance(ip_row, dict):
                        continue
                    ip = str(ip_row.get('ip') or '').strip()
                    if not ip:
                        continue
                    seen = str(ip_row.get('last_seen') or '').strip()
                    prev = bucket['ips'].get(ip)
                    if not prev or (seen and seen > prev):
                        bucket['ips'][ip] = seen

        await _aio.gather(*[_one(t) for t in targets])
        failed_uuids = {r['uuid'] for r in node_reports if not r.get('ok')}
        if failed_uuids:
            retry_targets = [t for t in targets if t['uuid'] in failed_uuids]
            logger.warning(
                f"[REMNAWAVE] IP fetch: {len(retry_targets)}/{len(targets)} нод не ответили, повтор"
            )
            node_reports[:] = [r for r in node_reports if r.get('ok')]
            await _aio.gather(*[_one(t) for t in retry_targets])
        still_failed = sum(1 for r in node_reports if not r.get('ok'))
        if still_failed:
            logger.warning(
                f"[REMNAWAVE] IP fetch: после повтора недоступны {still_failed}/{len(targets)} нод"
            )
        node_reports.sort(key=lambda x: (x.get('name') or '').lower())
        return {'nodes': node_reports, 'by_user_id': by_user}

    async def get_system_stats(self) -> Optional[Dict[str, Any]]:
        """
        Получает общую статистику системы, включая общий онлайн
        
        Returns:
            Dict со статистикой системы или None при ошибке
            Формат: {
                "online_now": int,  # Общий онлайн пользователей
                "total_online_nodes": int,  # Количество онлайн нод
                "total_users": int,
                "cpu": {...},
                "memory": {...},
                "uptime": float,
                ...
            }
        """
        await self._ensure_initialized()
        
        try:
            stats_response = await self._sdk.system.get_stats()
            
            # SDK 2.7.0 возвращает числовые поля как float — приводим к int
            return {
                "online_now": int(stats_response.online_stats.online_now or 0),
                "total_online_nodes": int(stats_response.nodes.total_online or 0),
                "total_users": int(stats_response.users.total_users or 0),
                "cpu": {
                    "cores": stats_response.cpu.cores,
                    "physical_cores": stats_response.cpu.physical_cores,
                },
                "memory": {
                    "total": stats_response.memory.total,
                    "free": stats_response.memory.free,
                    "used": stats_response.memory.used,
                    "active": stats_response.memory.active,
                    "available": stats_response.memory.available,
                },
                "uptime": stats_response.uptime,
                "timestamp": stats_response.timestamp,
                "online_stats": {
                    "online_now": int(stats_response.online_stats.online_now or 0),
                    "last_day": int(stats_response.online_stats.last_day or 0),
                    "last_week": int(stats_response.online_stats.last_week or 0),
                    "never_online": int(stats_response.online_stats.never_online or 0),
                },
                "nodes": {
                    "total_online": int(stats_response.nodes.total_online or 0),
                    "total_bytes_lifetime": stats_response.nodes.total_bytes_lifetime,
                },
                "users": {
                    "total_users": int(stats_response.users.total_users or 0),
                    "status_counts": dict(stats_response.users.status_counts.model_dump()),
                },
            }
            
        except ApiError as e:
            logger.error(f"[REMNAWAVE] Ошибка API при получении статистики системы: код={e.code}, сообщение={e.message}")
            return None
        except Exception as e:
            logger.error(f"[REMNAWAVE] Ошибка при получении статистики системы: {type(e).__name__}: {e}")
            import traceback
            traceback.print_exc()
            return None
    
    def _map_node_provider(self, provider: Any, provider_uuid: Any = None) -> tuple[Optional[str], Optional[Dict[str, Any]]]:
        """Достаёт providerUuid + {uuid, name, favicon_link, login_url} из сырого JSON или SDK-модели."""
        uid = str(provider_uuid).strip() if provider_uuid else ''
        data: Optional[Dict[str, Any]] = None
        if isinstance(provider, dict):
            raw_uid = provider.get('uuid')
            if raw_uid:
                uid = uid or str(raw_uid)
            data = {
                'uuid': str(raw_uid or uid or ''),
                'name': provider.get('name') or '',
                'favicon_link': provider.get('faviconLink') or provider.get('favicon_link') or '',
                'login_url': provider.get('loginUrl') or provider.get('login_url') or '',
            }
        elif provider is not None:
            raw_uid = getattr(provider, 'uuid', None)
            if raw_uid:
                uid = uid or str(raw_uid)
            data = {
                'uuid': str(raw_uid or uid or ''),
                'name': getattr(provider, 'name', None) or '',
                'favicon_link': getattr(provider, 'favicon_link', None) or '',
                'login_url': getattr(provider, 'login_url', None) or '',
            }
        if data and not data.get('uuid'):
            data = None
        if not uid and data:
            uid = str(data.get('uuid') or '')
        return (uid or None), data

    def _map_node_tags(self, raw: Any) -> List[str]:
        """Теги ноды Remnawave (до 10, формат A-Z0-9_:). Порядок как в панели."""
        items: List[Any]
        if isinstance(raw, (list, tuple)):
            items = list(raw)
        elif raw:
            items = [raw]
        else:
            items = []
        out: List[str] = []
        seen: set[str] = set()
        for item in items:
            tag = str(item or '').strip()
            if not tag or tag in seen:
                continue
            seen.add(tag)
            out.append(tag)
        return out

    def _map_infra_provider(self, p: Any) -> Optional[Dict[str, Any]]:
        """Каталог infra providers → плоский dict для фильтра/селекта."""
        if isinstance(p, dict):
            uid = str(p.get('uuid') or '')
            if not uid:
                return None
            return {
                'uuid': uid,
                'name': p.get('name') or '',
                'favicon_link': p.get('faviconLink') or p.get('favicon_link') or '',
                'login_url': p.get('loginUrl') or p.get('login_url') or '',
            }
        uid = str(getattr(p, 'uuid', '') or '')
        if not uid:
            return None
        return {
            'uuid': uid,
            'name': getattr(p, 'name', None) or '',
            'favicon_link': getattr(p, 'favicon_link', None) or '',
            'login_url': getattr(p, 'login_url', None) or '',
        }

    def _map_raw_node(self, n: dict) -> Dict[str, Any]:
        """Маппит сырую ноду из /api/nodes (2.7.x) в плоский dict для дашборда.

        loadAvg/RAM/сеть/uptime в 2.7.x лежат во вложенном блоке ``system`` (info+stats),
        а версии xray/node — в ``versions``. SDK-модель их не парсит, поэтому берём из сырого JSON.
        """
        def _f(v):
            try:
                return float(v)
            except (TypeError, ValueError):
                return None

        def _ram_str(b):
            bf = _f(b)
            if not bf or bf <= 0:
                return None
            gb = bf / (1024 ** 3)
            if gb >= 1:
                return f"{gb:.1f} GB"
            return f"{bf / (1024 ** 2):.0f} MB"

        system = n.get('system') or {}
        info = system.get('info') or {}
        stats = system.get('stats') or {}
        versions = n.get('versions') or {}

        cpus = info.get('cpus')
        raw_load = stats.get('loadAvg') or stats.get('load_avg') or []
        load_vals = []
        if isinstance(raw_load, (list, tuple)):
            for item in raw_load[:3]:
                fv = _f(item)
                if fv is not None:
                    load_vals.append(round(fv, 2))
        load_avg_1 = load_vals[0] if load_vals else None
        load_avg_5 = load_vals[1] if len(load_vals) > 1 else None
        load_avg_15 = load_vals[2] if len(load_vals) > 2 else None
        iface = stats.get('interface') or {}
        if isinstance(iface, dict):
            iface_name = str(iface.get('interface') or '').strip()
            iface_rx_total = _f(iface.get('rxTotal')) if iface.get('rxTotal') is not None else _f(iface.get('rx_total'))
            iface_tx_total = _f(iface.get('txTotal')) if iface.get('txTotal') is not None else _f(iface.get('tx_total'))
        else:
            iface_name = ''
            iface_rx_total = None
            iface_tx_total = None

        # RAM %
        memory_usage = None
        mt, mu = _f(info.get('memoryTotal')), _f(stats.get('memoryUsed'))
        if mt and mt > 0 and mu is not None:
            memory_usage = round(mu / mt * 100.0, 1)

        try:
            users_online = int(n.get('usersOnline') or 0)
        except (TypeError, ValueError):
            users_online = 0

        provider_uuid, provider = self._map_node_provider(
            n.get('provider'),
            n.get('providerUuid') or n.get('provider_uuid'),
        )
        profile_fields = self._node_config_profile_fields_from_raw(n)

        return {
            "uuid": str(n.get('uuid') or ''),
            "name": n.get('name'),
            "address": n.get('address'),
            "port": n.get('port'),
            "proxy_url": n.get('proxyUrl') or n.get('proxy_url') or '',
            "is_connected": n.get('isConnected'),
            "is_disabled": n.get('isDisabled'),
            "is_connecting": n.get('isConnecting'),
            "last_status_change": n.get('lastStatusChange'),
            "last_status_message": n.get('lastStatusMessage'),
            "xray_version": versions.get('xray') or n.get('xrayVersion'),
            "node_version": versions.get('node') or n.get('nodeVersion'),
            "xray_uptime": n.get('xrayUptime'),
            "is_traffic_tracking_active": n.get('isTrafficTrackingActive'),
            "traffic_reset_day": n.get('trafficResetDay'),
            "traffic_limit_bytes": n.get('trafficLimitBytes'),
            "traffic_used_bytes": n.get('trafficUsedBytes'),
            "notify_percent": n.get('notifyPercent'),
            "users_online": users_online,
            "connected_users": users_online,
            "view_position": n.get('viewPosition'),
            "country_code": n.get('countryCode'),
            "consumption_multiplier": n.get('consumptionMultiplier'),
            "cpu_count": cpus,
            "cpu_model": info.get('cpuModel'),
            "total_ram": _ram_str(info.get('memoryTotal')),
            "created_at": n.get('createdAt'),
            "updated_at": n.get('updatedAt'),
            # системные метрики из /nodes (2.7.x): loadAvg, RAM%, сеть (байт/сек), uptime (сек)
            "load_avg_1": load_avg_1,
            "load_avg_5": load_avg_5,
            "load_avg_15": load_avg_15,
            "memory_usage": memory_usage,
            "network_upload": _f(iface.get('txBytesPerSec')) or 0.0,
            "network_download": _f(iface.get('rxBytesPerSec')) or 0.0,
            "interface_name": iface_name or None,
            "interface_rx_total": iface_rx_total if iface_rx_total is not None else 0.0,
            "interface_tx_total": iface_tx_total if iface_tx_total is not None else 0.0,
            "uptime": stats.get('uptime'),
            "provider_uuid": provider_uuid,
            "provider": provider,
            "tags": self._map_node_tags(n.get('tags')),
            **profile_fields,
        }

    @staticmethod
    def _map_squad_inbound(ib: Any) -> Dict[str, Any]:
        if isinstance(ib, dict):
            port = ib.get('port')
            profile = ib.get('profileUuid') or ib.get('profile_uuid') or ''
            return {
                'uuid': str(ib.get('uuid') or ''),
                'profileUuid': str(profile) if profile else '',
                'tag': ib.get('tag') or '',
                'type': ib.get('type') or '',
                'network': ib.get('network') or '',
                'security': ib.get('security') or '',
                'port': int(port) if isinstance(port, (int, float)) and float(port).is_integer() else port,
            }
        port = getattr(ib, 'port', None)
        profile = getattr(ib, 'profile_uuid', None) or ''
        return {
            'uuid': str(getattr(ib, 'uuid', '') or ''),
            'profileUuid': str(profile) if profile else '',
            'tag': getattr(ib, 'tag', '') or '',
            'type': getattr(ib, 'type', '') or '',
            'network': getattr(ib, 'network', None) or '',
            'security': getattr(ib, 'security', None) or '',
            'port': int(port) if isinstance(port, (int, float)) and float(port).is_integer() else port,
        }

    def _map_internal_squad(self, sq: Any) -> Dict[str, Any]:
        if isinstance(sq, dict):
            info = sq.get('info') if isinstance(sq.get('info'), dict) else {}
            raw_ibs = sq.get('inbounds') or []
            members = info.get('membersCount', info.get('members_count', 0))
            ib_count = info.get('inboundsCount', info.get('inbounds_count'))
            name = sq.get('name') or ''
            uid = sq.get('uuid') or ''
            view = sq.get('viewPosition', sq.get('view_position', 0))
        else:
            info = getattr(sq, 'info', None)
            raw_ibs = getattr(sq, 'inbounds', None) or []
            members = getattr(info, 'members_count', 0) if info is not None else 0
            ib_count = getattr(info, 'inbounds_count', None) if info is not None else None
            name = getattr(sq, 'name', '') or ''
            uid = getattr(sq, 'uuid', '') or ''
            view = getattr(sq, 'view_position', 0) or 0
        inbounds = []
        for ib in raw_ibs:
            item = self._map_squad_inbound(ib)
            if item['uuid']:
                inbounds.append(item)
        try:
            members_n = int(members or 0)
        except (TypeError, ValueError):
            members_n = 0
        try:
            count_n = int(ib_count) if ib_count is not None else len(inbounds)
        except (TypeError, ValueError):
            count_n = len(inbounds)
        try:
            view_n = int(view or 0)
        except (TypeError, ValueError):
            view_n = 0
        return {
            'uuid': str(uid),
            'name': name,
            'viewPosition': view_n,
            'membersCount': members_n,
            'inboundsCount': count_n,
            'inbounds': inbounds,
        }

    async def _fetch_internal_squad(self, squad_uuid: str) -> Optional[Dict[str, Any]]:
        resp = await self._sdk.internal_squads.get_internal_squad_by_uuid(str(squad_uuid))
        squad = getattr(resp, 'root', resp)
        if isinstance(squad, dict) and 'response' in squad and isinstance(squad['response'], dict):
            squad = squad['response']
        return self._map_internal_squad(squad)

    async def list_internal_squads_full(self) -> Optional[List[Dict[str, Any]]]:
        """Сквады с инбаундами и счётчиками для экрана админки."""
        await self._ensure_initialized()
        squads: Optional[List[Dict[str, Any]]] = None
        try:
            resp = await self._sdk.internal_squads.get_internal_squads()
            raw = getattr(resp, 'internal_squads', None) or []
            squads = [self._map_internal_squad(sq) for sq in raw]
        except Exception as e:
            logger.warning(f"[REMNAWAVE] list_internal_squads_full SDK: {type(e).__name__}: {e}")
            try:
                resp = await self._sdk.internal_squads.client.get('/internal-squads')
                resp.raise_for_status()
                data = resp.json()
                body = data.get('response', data) if isinstance(data, dict) else data
                raw = (body.get('internalSquads') or body.get('internal_squads') or []) if isinstance(body, dict) else []
                squads = [self._map_internal_squad(s) for s in raw if isinstance(s, dict) and s.get('uuid')]
            except Exception as e2:
                logger.warning(f"[REMNAWAVE] list_internal_squads_full fallback: {type(e2).__name__}: {e2}")
                return None

        async def fill(item: Dict[str, Any]) -> Dict[str, Any]:
            if item.get('inbounds') or not item.get('inboundsCount'):
                return item
            try:
                full = await self._fetch_internal_squad(item['uuid'])
                return full or item
            except Exception as e:
                logger.warning(f"[REMNAWAVE] squad detail {item.get('uuid')}: {type(e).__name__}: {e}")
                return item

        filled = list(await asyncio.gather(*(fill(item) for item in squads)))
        filled.sort(key=lambda item: (int(item.get('viewPosition') or 0), (item.get('name') or '').lower()))
        return filled

    async def update_internal_squad(
        self,
        squad_uuid: str,
        *,
        name: Optional[str] = None,
        inbound_uuids: Optional[List[str]] = None,
    ) -> tuple[Optional[Dict[str, Any]], Optional[str]]:
        """Заменяет имя и/или полный список инбаундов сквада."""
        await self._ensure_initialized()
        try:
            from remnawave.models import UpdateInternalSquadRequestDto

            current = None
            if name is None or inbound_uuids is None:
                current = await self._fetch_internal_squad(squad_uuid)
                if not current or not current.get('uuid'):
                    return None, 'Сквад не найден'
            uuids = inbound_uuids
            if uuids is None and current is not None:
                uuids = [ib['uuid'] for ib in current.get('inbounds') or [] if ib.get('uuid')]
            body = UpdateInternalSquadRequestDto(
                uuid=UUID(str(squad_uuid)),
                inbounds=[UUID(str(u)) for u in (uuids or []) if u],
                name=(name or '').strip() or None,
            )
            resp = await self._sdk.internal_squads.update_internal_squad(body)
            squad = getattr(resp, 'root', resp)
            return self._map_internal_squad(squad), None
        except ApiError as e:
            logger.error(f"[REMNAWAVE] update_internal_squad ApiError: {e.message}")
            return None, e.message
        except Exception as e:
            logger.error(f"[REMNAWAVE] update_internal_squad: {type(e).__name__}: {e}")
            return None, str(e)

    async def get_internal_squads(self) -> Optional[List[Dict[str, Any]]]:
        """Список internal squads из Remnawave."""
        await self._ensure_initialized()
        try:
            resp = await self._sdk.internal_squads.get_internal_squads()
            squads = getattr(resp, 'internal_squads', None) or []
            return [{'uuid': str(sq.uuid), 'name': sq.name} for sq in squads]
        except Exception as e:
            logger.warning(f"[REMNAWAVE] get_internal_squads SDK: {type(e).__name__}: {e}")
            try:
                resp = await self._sdk.internal_squads.client.get('/internal-squads')
                resp.raise_for_status()
                data = resp.json()
                body = data.get('response', data) if isinstance(data, dict) else data
                raw = (body.get('internalSquads') or body.get('internal_squads') or []) if isinstance(body, dict) else []
                return [
                    {'uuid': str(s.get('uuid')), 'name': s.get('name') or '—'}
                    for s in raw if isinstance(s, dict) and s.get('uuid')
                ]
            except Exception as e2:
                logger.warning(f"[REMNAWAVE] get_internal_squads fallback: {type(e2).__name__}: {e2}")
                return None

    async def get_internal_squad_detail(self, squad_uuid: str) -> Optional[Dict[str, Any]]:
        """Internal squad с привязанными inbounds."""
        await self._ensure_initialized()
        try:
            resp = await self._sdk.internal_squads.get_internal_squad_by_uuid(str(squad_uuid))
            squad = getattr(resp, 'root', resp)
            inbounds = []
            for ib in (getattr(squad, 'inbounds', None) or []):
                inbounds.append({
                    'uuid': str(getattr(ib, 'uuid', '')),
                    'tag': getattr(ib, 'tag', ''),
                })
            return {
                'uuid': str(getattr(squad, 'uuid', squad_uuid)),
                'name': getattr(squad, 'name', ''),
                'inbounds': inbounds,
            }
        except Exception as e:
            logger.error(f"[REMNAWAVE] get_internal_squad_detail({squad_uuid}): {type(e).__name__}: {e}")
            return None

    @staticmethod
    def _node_config_profile_fields_from_raw(n: dict) -> Dict[str, Any]:
        cp = n.get('configProfile') or n.get('config_profile') or {}
        if not isinstance(cp, dict):
            cp = {}
        raw_uuid = cp.get('activeConfigProfileUuid') or cp.get('active_config_profile_uuid') or ''
        inbounds: List[Dict[str, Any]] = []
        for ib in cp.get('activeInbounds') or cp.get('active_inbounds') or []:
            if isinstance(ib, dict):
                inbounds.append({
                    'uuid': str(ib.get('uuid') or ''),
                    'tag': ib.get('tag') or '',
                    'type': ib.get('type') or '',
                })
            elif ib:
                inbounds.append({'uuid': str(ib), 'tag': '', 'type': ''})
        return {
            'config_profile_uuid': str(raw_uuid) if raw_uuid else '',
            'active_inbounds': inbounds,
        }

    @staticmethod
    def _node_config_profile_fields_from_sdk(node: Any) -> Dict[str, Any]:
        cp = getattr(node, 'config_profile', None)
        uuid = ''
        inbounds: List[Dict[str, Any]] = []
        if cp is not None:
            raw = getattr(cp, 'active_config_profile_uuid', None)
            uuid = str(raw) if raw else ''
            for ib in getattr(cp, 'active_inbounds', None) or []:
                inbounds.append({
                    'uuid': str(getattr(ib, 'uuid', '') or ''),
                    'tag': getattr(ib, 'tag', '') or '',
                    'type': getattr(ib, 'type', '') or '',
                })
        return {'config_profile_uuid': uuid, 'active_inbounds': inbounds}

    async def create_internal_squad(
        self,
        name: str,
        inbound_uuids: Optional[List[str]] = None,
    ) -> tuple[Optional[Dict[str, Any]], Optional[str]]:
        """Создаёт internal squad. Имя: 2–30, [A-Za-z0-9_ -]."""
        await self._ensure_initialized()
        try:
            from remnawave.models import CreateInternalSquadRequestDto

            body = CreateInternalSquadRequestDto(
                name=(name or '').strip(),
                inbounds=[UUID(str(u)) for u in (inbound_uuids or []) if u],
            )
            resp = await self._sdk.internal_squads.create_internal_squad(body)
            squad = getattr(resp, 'root', resp)
            mapped = self._map_internal_squad(squad)
            if not mapped.get('name'):
                mapped['name'] = (name or '').strip()
            return mapped, None
        except ApiError as e:
            logger.error(f"[REMNAWAVE] create_internal_squad ApiError: {e.message}")
            return None, e.message
        except Exception as e:
            logger.error(f"[REMNAWAVE] create_internal_squad: {type(e).__name__}: {e}")
            return None, str(e)

    async def add_inbounds_to_internal_squad(
        self,
        squad_uuid: str,
        inbound_uuids: List[str],
    ) -> tuple[bool, Optional[str]]:
        """Добавляет inbounds в internal squad (сохраняя существующие)."""
        await self._ensure_initialized()
        if not inbound_uuids:
            return True, None
        try:
            from uuid import UUID

            from remnawave.models import UpdateInternalSquadRequestDto

            detail = await self.get_internal_squad_detail(squad_uuid)
            if not detail:
                return False, 'Internal squad не найден'
            existing = [ib['uuid'] for ib in detail.get('inbounds') or [] if ib.get('uuid')]
            merged = list(dict.fromkeys(existing + [str(u) for u in inbound_uuids]))
            body = UpdateInternalSquadRequestDto(
                uuid=UUID(str(squad_uuid)),
                inbounds=[UUID(u) for u in merged],
            )
            await self._sdk.internal_squads.update_internal_squad(body)
            logger.info(
                f"[REMNAWAVE] Squad {squad_uuid}: добавлены inbounds {inbound_uuids} "
                f'(всего {len(merged)})'
            )
            return True, None
        except ApiError as e:
            logger.error(f"[REMNAWAVE] add_inbounds_to_internal_squad ApiError: {e.message}")
            return False, f'API: {e.message}'
        except Exception as e:
            logger.error(f"[REMNAWAVE] add_inbounds_to_internal_squad: {type(e).__name__}: {e}")
            return False, str(e)

    async def create_host_simple(
        self,
        *,
        config_profile_uuid: str,
        inbound_uuid: str,
        remark: str,
        address: str,
        port: int,
        node_uuid: str,
        sni: Optional[str] = None,
        fingerprint: Optional[str] = None,
        path: Optional[str] = None,
        host: Optional[str] = None,
        alpn: Optional[str] = None,
        is_disabled: bool = False,
    ) -> tuple[Optional[Dict[str, Any]], Optional[str]]:
        """Создание Host для SSH-установки."""
        from uuid import UUID

        from remnawave.models import CreateHostInboundData

        remark = (remark or '').strip()[:40]
        if not remark:
            return None, 'Имя хоста не может быть пустым'
        body_kwargs: Dict[str, Any] = {
            'inbound': CreateHostInboundData(
                config_profile_uuid=UUID(str(config_profile_uuid)),
                config_profile_inbound_uuid=UUID(str(inbound_uuid)),
            ),
            'remark': remark,
            'address': address.strip(),
            'port': int(port),
            'nodes': [UUID(str(node_uuid))],
            'is_disabled': bool(is_disabled),
        }
        if sni:
            body_kwargs['sni'] = sni.strip()
        if fingerprint:
            body_kwargs['fingerprint'] = fingerprint.strip()
        if path:
            body_kwargs['path'] = path.strip()
        if host:
            body_kwargs['host'] = host.strip()
        if alpn:
            body_kwargs['alpn'] = alpn.strip()
        return await self._create_host_api(body_kwargs)

    async def get_all_nodes(self) -> Optional[List[Dict[str, Any]]]:
        """Список нод.

        Сначала пробуем СЫРОЙ GET /nodes через настроенный клиент SDK — там есть блок
        ``system`` (CPU/RAM/сеть/uptime) и ``versions``, которых нет в SDK-модели 2.7.x.
        При любой ошибке — fallback на парсинг через SDK-модель (без системных метрик).
        """
        await self._ensure_initialized()
        try:
            resp = await self._sdk.nodes.client.get('/nodes')
            resp.raise_for_status()
            data = resp.json()
            raw_nodes = data.get('response', data) if isinstance(data, dict) else data
            if not isinstance(raw_nodes, list):
                raise ValueError("неожиданный формат ответа /nodes")
            return [self._map_raw_node(n) for n in raw_nodes if isinstance(n, dict)]
        except Exception as e:
            logger.warning(
                f"[REMNAWAVE] Сырой GET /nodes недоступен ({type(e).__name__}: {e}); "
                f"fallback на SDK-модель (без CPU/RAM/сети)"
            )
            return await self._get_all_nodes_via_sdk()

    async def _get_all_nodes_via_sdk(self) -> Optional[List[Dict[str, Any]]]:
        """
        Получает список всех нод с их информацией
        
        Returns:
            List с данными нод или None при ошибке
            Формат: [
                {
                    "uuid": str,
                    "name": str,
                    "address": str,
                    "port": int,
                    "is_connected": bool,
                    "is_disabled": bool,
                    "users_online": int,
                    ...
                },
                ...
            ]
        """
        await self._ensure_initialized()
        
        try:
            nodes_response = await self._sdk.nodes.get_all_nodes()
            
            nodes_data = []
            for node in nodes_response.root:
                provider_uuid, provider = self._map_node_provider(
                    getattr(node, 'provider', None),
                    getattr(node, 'provider_uuid', None),
                )
                profile_fields = self._node_config_profile_fields_from_sdk(node)
                nodes_data.append({
                    "uuid": str(node.uuid),
                    "name": node.name,
                    "address": node.address,
                    "port": node.port,
                    "proxy_url": getattr(node, 'proxy_url', None) or '',
                    "is_connected": node.is_connected,
                    "is_disabled": node.is_disabled,
                    "is_connecting": node.is_connecting,
                    "last_status_change": node.last_status_change.isoformat() if node.last_status_change else None,
                    "last_status_message": node.last_status_message,
                    "xray_version": node.xray_version,
                    "node_version": node.node_version,
                    "xray_uptime": node.xray_uptime,
                    "is_traffic_tracking_active": node.is_traffic_tracking_active,
                    "traffic_reset_day": node.traffic_reset_day,
                    "traffic_limit_bytes": node.traffic_limit_bytes,
                    "traffic_used_bytes": node.traffic_used_bytes,
                    "notify_percent": node.notify_percent,
                    "users_online": node.users_online,
                    "view_position": node.view_position,
                    "country_code": node.country_code,
                    "consumption_multiplier": node.consumption_multiplier,
                    "cpu_count": node.cpu_count,
                    "cpu_model": node.cpu_model,
                    "total_ram": node.total_ram,
                    "created_at": node.created_at.isoformat() if node.created_at else None,
                    "updated_at": node.updated_at.isoformat() if node.updated_at else None,
                    "provider_uuid": provider_uuid,
                    "provider": provider,
                    "tags": self._map_node_tags(getattr(node, 'tags', None)),
                    **profile_fields,
                })
            
            return nodes_data
            
        except ApiError as e:
            logger.error(f"[REMNAWAVE] Ошибка API при получении списка нод: код={e.code}, сообщение={e.message}")
            return None
        except Exception as e:
            logger.error(f"[REMNAWAVE] Ошибка при получении списка нод: {type(e).__name__}: {e}")
            import traceback
            traceback.print_exc()
            return None
    
    async def get_subscription_info(self, short_uuid: str) -> Optional[Dict[str, Any]]:
        """
        Получает информацию о подписке по short_uuid через SDK.
        Возвращает dict с ключами: traffic_limit_bytes, traffic_used_bytes, days_left, is_active, user_status.
        """
        await self._ensure_initialized()
        try:
            response = await self._sdk.subscription.get_subscription_info_by_short_uuid(short_uuid)
            if not response or not response.user:
                return None
            u = response.user
            # SDK 2.7.0: traffic_*_bytes в UserSubscription возвращаются как str ("1500000000")
            def _to_int(val):
                try:
                    return int(float(val or 0))
                except (TypeError, ValueError):
                    return 0
            return {
                'trafficLimitBytes': _to_int(u.traffic_limit_bytes),
                'trafficUsedBytes': _to_int(u.traffic_used_bytes),
                'daysLeft': u.days_left,
                'isActive': u.is_active,
                'userStatus': str(u.user_status),
            }
        except ApiError as e:
            logger.error(f"[REMNAWAVE] Ошибка API get_REDACTED_CONFIG_VALUE_info: код={e.code}, сообщение={e.message}")
            return None
        except Exception as e:
            logger.error(f"[REMNAWAVE] Ошибка get_REDACTED_CONFIG_VALUE_info ({short_uuid}): {type(e).__name__}: {e}")
            return None

    # ---- Действия с нодами ---------------------------------------------------
    # Тонкие обёртки над SDK для админки. Возвращают (ok: bool, error: str|None),
    # чтобы веб-роуты могли единообразно их обрабатывать без знания SDK-моделей.

    async def restart_node(self, uuid: str, force_restart: bool = True) -> tuple[bool, Optional[str]]:
        """Перезапускает Xray на конкретной ноде.

        Идём сырым POST /nodes/{uuid}/actions/restart. Новые версии панели требуют
        в теле поле forceRestart (boolean), иначе — 400 "forceRestart Required".
        SDK (rapid_api_client) для эндпоинтов без body-параметра тело не отправлял.
        При ошибке логируем тело ответа — видно реальную причину.
        """
        await self._ensure_initialized()
        node_uuid = str(uuid).strip()
        try:
            resp = await self._sdk.nodes.client.post(
                f'/nodes/{node_uuid}/actions/restart',
                json={'forceRestart': bool(force_restart)},
            )
            if resp.status_code // 100 == 2:
                logger.info(f"[REMNAWAVE] Нода {node_uuid}: запрошен restart")
                return True, None
            body = ''
            try:
                body = (resp.text or '')[:500]
            except Exception:
                pass
            logger.error(
                f"[REMNAWAVE] restart_node({node_uuid}) HTTP {resp.status_code}: {body}"
            )
            return False, f"HTTP {resp.status_code}: {body}"
        except ApiError as e:
            logger.error(f"[REMNAWAVE] restart_node({node_uuid}) ApiError: код={e.code}, {e.message}")
            return False, f"API: {e.message}"
        except Exception as e:
            logger.error(f"[REMNAWAVE] restart_node({node_uuid}) error: {type(e).__name__}: {e}")
            return False, str(e)

    async def enable_node(self, uuid: str) -> tuple[bool, Optional[str]]:
        """Включает ноду (выводит из disabled)."""
        await self._ensure_initialized()
        try:
            await self._sdk.nodes.enable_node(uuid)
            logger.info(f"[REMNAWAVE] Нода {uuid}: enable")
            return True, None
        except ApiError as e:
            logger.error(f"[REMNAWAVE] enable_node({uuid}) ApiError: код={e.code}, {e.message}")
            return False, f"API: {e.message}"
        except Exception as e:
            logger.error(f"[REMNAWAVE] enable_node({uuid}) error: {type(e).__name__}: {e}")
            return False, str(e)

    async def disable_node(self, uuid: str) -> tuple[bool, Optional[str]]:
        """Выключает ноду (переводит в disabled)."""
        await self._ensure_initialized()
        try:
            await self._sdk.nodes.disable_node(uuid)
            logger.info(f"[REMNAWAVE] Нода {uuid}: disable")
            return True, None
        except ApiError as e:
            logger.error(f"[REMNAWAVE] disable_node({uuid}) ApiError: код={e.code}, {e.message}")
            return False, f"API: {e.message}"
        except Exception as e:
            logger.error(f"[REMNAWAVE] disable_node({uuid}) error: {type(e).__name__}: {e}")
            return False, str(e)

    async def delete_node(self, uuid: str) -> tuple[bool, Optional[str]]:
        """Удаляет ноду из панели Remnawave."""
        await self._ensure_initialized()
        node_uuid = str(uuid).strip()
        try:
            await self._sdk.nodes.delete_node(node_uuid)
            logger.info(f"[REMNAWAVE] Нода {node_uuid}: delete")
            return True, None
        except ApiError as e:
            logger.error(f"[REMNAWAVE] delete_node({node_uuid}) ApiError: код={e.code}, {e.message}")
            return False, f"API: {e.message}"
        except Exception as e:
            logger.error(f"[REMNAWAVE] delete_node({node_uuid}) error: {type(e).__name__}: {e}")
            return False, str(e)

    async def get_node_by_uuid(self, uuid: str) -> Optional[Dict[str, Any]]:
        """Одна нода по UUID (для редактирования имени)."""
        await self._ensure_initialized()
        try:
            resp = await self._sdk.nodes.get_one_node(uuid)
            node = getattr(resp, 'root', resp)
            return {
                'uuid': str(getattr(node, 'uuid', uuid)),
                'name': getattr(node, 'name', None),
            }
        except ApiError as e:
            logger.error(f"[REMNAWAVE] get_node_by_uuid({uuid}) ApiError: {e.message}")
            return None
        except Exception as e:
            logger.error(f"[REMNAWAVE] get_node_by_uuid({uuid}) error: {type(e).__name__}: {e}")
            return None

    async def get_infra_providers(self) -> List[Dict[str, Any]]:
        """Каталог инфраструктурных провайдеров Remnawave (хостеры)."""
        await self._ensure_initialized()
        try:
            resp = await self._sdk.infra_billing.get_infra_providers()
            raw = getattr(resp, 'providers', None) or []
            out = []
            for p in raw:
                mapped = self._map_infra_provider(p)
                if mapped:
                    out.append(mapped)
            return out
        except Exception as e:
            logger.warning(f"[REMNAWAVE] get_infra_providers SDK: {type(e).__name__}: {e}")
        try:
            resp = await self._sdk.infra_billing.client.get('/infra-billing/providers')
            resp.raise_for_status()
            data = resp.json()
            body = data.get('response', data) if isinstance(data, dict) else data
            raw = (body.get('providers') or []) if isinstance(body, dict) else []
            out = []
            for p in raw:
                mapped = self._map_infra_provider(p)
                if mapped:
                    out.append(mapped)
            return out
        except Exception as e:
            logger.warning(f"[REMNAWAVE] get_infra_providers fallback: {type(e).__name__}: {e}")
            return []

    async def get_all_nodes_tags(self) -> List[str]:
        """Все теги нод из панели Remnawave (GET /nodes/tags)."""
        await self._ensure_initialized()
        try:
            resp = await self._sdk.nodes.get_all_nodes_tags()
            raw = getattr(resp, 'tags', None)
            if raw is None and isinstance(resp, dict):
                raw = resp.get('tags')
            return self._map_node_tags(raw)
        except Exception as e:
            logger.warning(f"[REMNAWAVE] get_all_nodes_tags SDK: {type(e).__name__}: {e}")
        try:
            resp = await self._sdk.nodes.client.get('/nodes/tags')
            resp.raise_for_status()
            data = resp.json()
            body = data.get('response', data) if isinstance(data, dict) else data
            raw = body.get('tags') if isinstance(body, dict) else body
            return self._map_node_tags(raw)
        except Exception as e:
            logger.warning(f"[REMNAWAVE] get_all_nodes_tags fallback: {type(e).__name__}: {e}")
            return []

    _NODE_TAG_RE = re.compile(r'^[A-Z0-9_:]{1,36}$')

    async def update_node_tags(
        self,
        uuid: str,
        tags: List[str],
    ) -> tuple[bool, Optional[str], Optional[Dict[str, Any]]]:
        """Назначает теги ноды из уже существующих (PATCH /nodes, tags)."""
        await self._ensure_initialized()
        cleaned = self._map_node_tags(tags)
        if len(cleaned) > 10:
            return False, 'Не больше 10 тегов на ноду', None
        for tag in cleaned:
            if not self._NODE_TAG_RE.match(tag):
                return False, f'Недопустимый тег: {tag}', None
        known = set(await self.get_all_nodes_tags())
        try:
            resp = await self._sdk.nodes.client.get(f'/nodes/{uuid}')
            resp.raise_for_status()
            data = resp.json()
            raw = data.get('response', data) if isinstance(data, dict) else data
            if isinstance(raw, dict):
                known.update(self._map_node_tags(raw.get('tags')))
        except Exception as e:
            logger.debug(f"[REMNAWAVE] update_node_tags current({uuid}): {e}")
        unknown = [t for t in cleaned if t not in known]
        if unknown:
            extra_nodes = await self.get_all_nodes() or []
            for n in extra_nodes:
                known.update(n.get('tags') or [])
            unknown = [t for t in cleaned if t not in known]
        if unknown:
            return False, f'Можно назначить только существующий тег: {unknown[0]}', None
        body: Dict[str, Any] = {'uuid': str(uuid), 'tags': cleaned}
        try:
            resp = await self._sdk.nodes.client.patch('/nodes', json=body)
            resp.raise_for_status()
            data = resp.json()
            raw = data.get('response', data) if isinstance(data, dict) else data
            mapped = self._map_raw_node(raw) if isinstance(raw, dict) else None
            logger.info(f"[REMNAWAVE] Нода {uuid}: tags -> {cleaned!r}")
            return True, None, mapped
        except ApiError as e:
            logger.error(f"[REMNAWAVE] update_node_tags({uuid}) ApiError: {e.message}")
            return False, f"API: {e.message}", None
        except Exception as e:
            logger.error(f"[REMNAWAVE] update_node_tags({uuid}): {type(e).__name__}: {e}")
            return False, str(e), None

    async def update_node_provider(
        self,
        uuid: str,
        provider_uuid: Optional[str],
    ) -> tuple[bool, Optional[str], Optional[Dict[str, Any]]]:
        """Назначает или снимает провайдера ноды (PATCH /nodes, providerUuid)."""
        await self._ensure_initialized()
        body: Dict[str, Any] = {'uuid': str(uuid)}
        if provider_uuid:
            body['providerUuid'] = str(provider_uuid)
        else:
            body['providerUuid'] = None
        try:
            resp = await self._sdk.nodes.client.patch('/nodes', json=body)
            resp.raise_for_status()
            data = resp.json()
            raw = data.get('response', data) if isinstance(data, dict) else data
            mapped = self._map_raw_node(raw) if isinstance(raw, dict) else None
            logger.info(f"[REMNAWAVE] Нода {uuid}: provider -> {provider_uuid!r}")
            return True, None, mapped
        except ApiError as e:
            logger.error(f"[REMNAWAVE] update_node_provider({uuid}) ApiError: {e.message}")
            return False, f"API: {e.message}", None
        except Exception as e:
            logger.error(f"[REMNAWAVE] update_node_provider({uuid}): {type(e).__name__}: {e}")
            return False, str(e), None

    async def update_node_config_profile(
        self,
        uuid: str,
        profile_uuid: str,
        inbound_uuids: List[str],
    ) -> tuple[bool, Optional[str], Optional[Dict[str, Any]]]:
        """Меняет профиль ноды и активные инбаунды (PATCH /nodes, configProfile)."""
        await self._ensure_initialized()
        try:
            profile_id = str(UUID(str(profile_uuid)))
        except (TypeError, ValueError):
            return False, 'Некорректный UUID профиля', None
        wanted: List[str] = []
        seen = set()
        for raw in inbound_uuids or []:
            try:
                uid = str(UUID(str(raw)))
            except (TypeError, ValueError):
                continue
            key = uid.lower()
            if key in seen:
                continue
            seen.add(key)
            wanted.append(uid)
        if not wanted:
            return False, 'Выберите хотя бы один инбаунд', None
        profiles = await self.get_config_profiles_list() or []
        profile = next((p for p in profiles if str(p.get('uuid') or '').lower() == profile_id.lower()), None)
        if not profile:
            return False, 'Профиль не найден', None
        allowed = {
            str(ib.get('uuid') or '').lower(): str(ib.get('uuid') or '')
            for ib in (profile.get('inbounds') or [])
            if ib.get('uuid')
        }
        chosen = [allowed[uid.lower()] for uid in wanted if uid.lower() in allowed]
        if not chosen:
            return False, 'Инбаунды не принадлежат этому профилю', None
        body = {
            'uuid': str(uuid),
            'configProfile': {
                'activeConfigProfileUuid': profile_id,
                'activeInbounds': chosen,
            },
        }
        try:
            resp = await self._sdk.nodes.client.patch('/nodes', json=body)
            resp.raise_for_status()
            data = resp.json()
            raw = data.get('response', data) if isinstance(data, dict) else data
            mapped = self._map_raw_node(raw) if isinstance(raw, dict) else None
            if not mapped:
                by_uuid = {
                    str(ib.get('uuid') or '').lower(): ib
                    for ib in (profile.get('inbounds') or [])
                }
                mapped = {
                    'config_profile_uuid': profile_id,
                    'active_inbounds': [
                        {
                            'uuid': uid,
                            'tag': (by_uuid.get(uid.lower()) or {}).get('tag') or '',
                            'type': (by_uuid.get(uid.lower()) or {}).get('type') or '',
                        }
                        for uid in chosen
                    ],
                }
            logger.info(f"[REMNAWAVE] Нода {uuid}: profile {profile_id}, inbounds {len(chosen)}")
            return True, None, mapped
        except ApiError as e:
            logger.error(f"[REMNAWAVE] update_node_config_profile({uuid}) ApiError: {e.message}")
            return False, f"API: {e.message}", None
        except Exception as e:
            err_text = self._http_error_text(e)
            logger.error(f"[REMNAWAVE] update_node_config_profile({uuid}): {type(e).__name__}: {err_text}")
            return False, err_text, None

    async def update_node_name(
        self,
        uuid: str,
        new_name: str,
        country_code: Optional[str] = None,
        address: Optional[str] = None,
        port: Optional[int] = None,
        proxy_url: Optional[str] = None,
        clear_proxy: bool = False,
    ) -> tuple[bool, Optional[str]]:
        """Меняет имя, страну, адрес, порт и SOCKS ноды (PATCH /nodes)."""
        await self._ensure_initialized()
        try:
            from remnawave.models import UpdateNodeRequestDto

            payload = {'uuid': UUID(str(uuid)), 'name': new_name}
            code = (country_code or '').strip().upper()
            if code:
                payload['country_code'] = code[:2]
            addr = (address or '').strip()
            if addr:
                payload['address'] = addr
            if port is not None:
                payload['port'] = float(port)
            socks = (proxy_url or '').strip()
            if socks:
                payload['proxy_url'] = socks
            await self._sdk.nodes.update_node(UpdateNodeRequestDto(**payload))
            if clear_proxy and not socks:
                cleared, clear_err = await self._clear_node_proxy(uuid)
                if not cleared:
                    return False, clear_err or 'Не удалось снять SOCKS'
            logger.info(f"[REMNAWAVE] Нода {uuid}: имя -> {new_name!r}")
            return True, None
        except ApiError as e:
            msg = e.message or ''
            if 'socks5://' in msg:
                msg = 'Некорректный SOCKS'
            logger.error(f"[REMNAWAVE] update_node_name({uuid}) ApiError: код={e.code}, {msg}")
            return False, f"API: {msg}"
        except Exception as e:
            err = str(e)
            if 'socks5://' in err:
                err = 'Некорректный SOCKS'
            logger.error(f"[REMNAWAVE] update_node_name({uuid}) error: {type(e).__name__}")
            return False, err

    async def _clear_node_proxy(self, uuid: str) -> tuple[bool, Optional[str]]:
        """SDK не шлёт null, поэтому снятие SOCKS — отдельный PATCH с proxyUrl: null."""
        client = getattr(self._sdk.nodes, 'client', None) or self._sdk._client
        try:
            resp = await client.request(
                'PATCH',
                '/nodes',
                json={'uuid': str(uuid), 'proxyUrl': None},
                timeout=30.0,
            )
        except Exception as e:
            return False, f'{type(e).__name__}: {e}'
        if 200 <= resp.status_code < 300:
            return True, None
        detail = ''
        try:
            body = resp.json()
            if isinstance(body, dict):
                detail = str(body.get('message') or body.get('error') or '')
        except Exception:
            detail = (resp.text or '')[:200]
        return False, detail or f'HTTP {resp.status_code}'

    async def restart_all_nodes(self, force_restart: bool = False) -> tuple[bool, Optional[str]]:
        """Перезапускает Xray на всех нодах сразу."""
        await self._ensure_initialized()
        try:
            from remnawave.models import RestartAllNodesRequestBodyDto
            body = RestartAllNodesRequestBodyDto(force_restart=force_restart)
            await self._sdk.nodes.restart_all_nodes(body)
            logger.info(f"[REMNAWAVE] restart-all (force={force_restart})")
            return True, None
        except ApiError as e:
            logger.error(f"[REMNAWAVE] restart_all_nodes ApiError: код={e.code}, {e.message}")
            return False, f"API: {e.message}"
        except Exception as e:
            logger.error(f"[REMNAWAVE] restart_all_nodes error: {type(e).__name__}: {e}")
            return False, str(e)

    async def get_config_profiles_list(self) -> Optional[List[Dict[str, Any]]]:
        """Список config profiles с inbounds для UI установщика нод."""
        await self._ensure_initialized()
        try:
            resp = await self._sdk.config_profiles.get_config_profiles()
            profiles = getattr(resp, 'config_profiles', None) or []
            out = []
            for p in profiles:
                inbounds = []
                for ib in (getattr(p, 'inbounds', None) or []):
                    inbounds.append({
                        'uuid': str(getattr(ib, 'uuid', '')),
                        'tag': getattr(ib, 'tag', ''),
                        'type': getattr(ib, 'type', ''),
                    })
                out.append({
                    'uuid': str(getattr(p, 'uuid', '')),
                    'name': getattr(p, 'name', ''),
                    'inbounds': inbounds,
                })
            return out
        except ApiError as e:
            logger.error(f"[REMNAWAVE] get_config_profiles_list ApiError: {e.message}")
            return None
        except Exception as e:
            logger.error(f"[REMNAWAVE] get_config_profiles_list: {type(e).__name__}: {e}")
            return None

    def _config_profile_to_dict(self, p) -> Dict[str, Any]:
        def _dt(v):
            if v is None:
                return None
            if hasattr(v, 'isoformat'):
                return v.isoformat()
            return str(v)

        inbounds = []
        for ib in (getattr(p, 'inbounds', None) or []):
            inbounds.append({
                'uuid': str(getattr(ib, 'uuid', '')),
                'tag': getattr(ib, 'tag', ''),
                'type': getattr(ib, 'type', ''),
                'network': getattr(ib, 'network', None),
                'security': getattr(ib, 'security', None),
                'port': getattr(ib, 'port', None),
            })
        nodes = []
        for n in (getattr(p, 'nodes', None) or []):
            nodes.append({
                'uuid': str(getattr(n, 'uuid', '')),
                'name': getattr(n, 'name', ''),
                'country_code': getattr(n, 'country_code', None) or getattr(n, 'countryCode', None),
            })
        return {
            'uuid': str(getattr(p, 'uuid', '')),
            'name': getattr(p, 'name', ''),
            'view_position': int(getattr(p, 'view_position', 0) or 0),
            'config': getattr(p, 'config', None) or {},
            'inbounds_meta': inbounds,
            'nodes': nodes,
            'created_at': _dt(getattr(p, 'created_at', None)),
            'updated_at': _dt(getattr(p, 'updated_at', None)),
        }

    async def get_config_profiles_full(self) -> Optional[List[Dict[str, Any]]]:
        """Полный список config profiles для страницы «Профили»."""
        await self._ensure_initialized()
        try:
            resp = await self._sdk.config_profiles.get_config_profiles()
            profiles = getattr(resp, 'config_profiles', None) or []
            return [self._config_profile_to_dict(p) for p in profiles]
        except ApiError as e:
            logger.error(f"[REMNAWAVE] get_config_profiles_full ApiError: {e.message}")
            return None
        except Exception as e:
            logger.error(f"[REMNAWAVE] get_config_profiles_full: {type(e).__name__}: {e}")
            return None

    async def get_config_profile(self, profile_uuid: str) -> Optional[Dict[str, Any]]:
        await self._ensure_initialized()
        try:
            resp = await self._sdk.config_profiles.get_config_profile_by_uuid(str(profile_uuid))
            return self._config_profile_to_dict(resp)
        except ApiError as e:
            logger.error(f"[REMNAWAVE] get_config_profile({profile_uuid}) ApiError: {e.message}")
            return None
        except Exception as e:
            logger.error(f"[REMNAWAVE] get_config_profile: {type(e).__name__}: {e}")
            return None

    async def create_config_profile(self, name: str, config: dict) -> tuple[Optional[Dict[str, Any]], Optional[str]]:
        await self._ensure_initialized()
        try:
            body = CreateConfigProfileRequestDto(name=name.strip(), config=config or {})
            resp = await self._sdk.config_profiles.create_config_profile(body)
            return self._config_profile_to_dict(resp), None
        except ApiError as e:
            logger.error(f"[REMNAWAVE] create_config_profile ApiError: {e.message}")
            return None, e.message
        except Exception as e:
            logger.error(f"[REMNAWAVE] create_config_profile: {type(e).__name__}: {e}")
            return None, str(e)

    async def update_config_profile(
        self,
        profile_uuid: str,
        name: Optional[str] = None,
        config: Optional[dict] = None,
    ) -> tuple[Optional[Dict[str, Any]], Optional[str]]:
        await self._ensure_initialized()
        try:
            body = UpdateConfigProfileRequestDto(
                uuid=UUID(str(profile_uuid)),
                name=name.strip() if name else None,
                config=config,
            )
            resp = await self._sdk.config_profiles.update_config_profile(body)
            return self._config_profile_to_dict(resp), None
        except ApiError as e:
            logger.error(f"[REMNAWAVE] update_config_profile ApiError: {e.message}")
            return None, e.message
        except Exception as e:
            logger.error(f"[REMNAWAVE] update_config_profile: {type(e).__name__}: {e}")
            return None, str(e)

    async def delete_config_profile(self, profile_uuid: str) -> tuple[bool, Optional[str]]:
        await self._ensure_initialized()
        try:
            await self._sdk.config_profiles.delete_config_profile_by_uuid(str(profile_uuid))
            return True, None
        except ApiError as e:
            logger.error(f"[REMNAWAVE] delete_config_profile ApiError: {e.message}")
            return False, e.message
        except Exception as e:
            logger.error(f"[REMNAWAVE] delete_config_profile: {type(e).__name__}: {e}")
            return False, str(e)

    async def generate_x25519_keypair(self) -> tuple[Optional[str], Optional[str], Optional[str]]:
        """Пара ключей Reality (privateKey / publicKey) через Remnawave API."""
        await self._ensure_initialized()
        try:
            resp = await self._sdk.system.get_x25519_key_pair()
            pairs = getattr(resp, 'key_pairs', None) or []
            if not pairs:
                return None, None, 'Пустой ответ x25519'
            pair = pairs[0]
            priv = getattr(pair, 'private_key', None) or getattr(pair, 'privateKey', None)
            pub = getattr(pair, 'public_key', None) or getattr(pair, 'publicKey', None)
            if not priv or not pub:
                return None, None, 'Некорректный ответ x25519'
            return str(priv), str(pub), None
        except ApiError as e:
            logger.error(f"[REMNAWAVE] generate_x25519_keypair ApiError: {e.message}")
            return None, None, e.message
        except Exception as e:
            logger.error(f"[REMNAWAVE] generate_x25519_keypair: {type(e).__name__}: {e}")
            return None, None, str(e)

    async def generate_node_secret_key(self) -> tuple[Optional[str], Optional[str]]:
        """GET /keygen → pubKey (SECRET_KEY для docker-compose)."""
        await self._ensure_initialized()
        try:
            resp = await self._sdk._client.get('/keygen')
            resp.raise_for_status()
            data = resp.json()
            wrapped = data.get('response', data) if isinstance(data, dict) else data
            if isinstance(wrapped, dict):
                pub = wrapped.get('pubKey') or wrapped.get('pub_key')
            else:
                pub = getattr(wrapped, 'pub_key', None) or getattr(wrapped, 'pubKey', None)
            if not pub:
                return None, 'Пустой ответ /keygen'
            return str(pub), None
        except ApiError as e:
            logger.error(f"[REMNAWAVE] keygen ApiError: {e.message}")
            return None, f"API: {e.message}"
        except Exception as e:
            logger.error(f"[REMNAWAVE] keygen error: {type(e).__name__}: {e}")
            return None, str(e)

    async def create_node(
        self,
        *,
        name: str,
        address: str,
        port: int,
        country_code: str,
        config_profile_uuid: str,
        inbound_uuids: List[str],
    ) -> tuple[Optional[Dict[str, Any]], Optional[str]]:
        """POST /nodes — регистрация ноды на панели."""
        await self._ensure_initialized()
        if not inbound_uuids:
            return None, 'Выберите хотя бы один inbound профиля'
        try:
            from remnawave.models import CreateNodeRequestDto, NodeConfigProfileRequestDto

            config_profile = NodeConfigProfileRequestDto.model_validate({
                'activeConfigProfileUuid': str(config_profile_uuid),
                'activeInbounds': [str(u) for u in inbound_uuids],
            })
            body = CreateNodeRequestDto(
                name=name,
                address=address,
                port=int(port),
                country_code=country_code or 'XX',
                config_profile=config_profile,
            )
            resp = await self._sdk.nodes.create_node(body)
            node = getattr(resp, 'root', resp)
            return {
                'uuid': str(getattr(node, 'uuid', '')),
                'name': getattr(node, 'name', name),
                'address': getattr(node, 'address', address),
                'port': getattr(node, 'port', port),
                'is_connected': getattr(node, 'is_connected', False),
            }, None
        except ApiError as e:
            logger.error(f"[REMNAWAVE] create_node ApiError: код={e.code}, {e.message}")
            return None, f"API: {e.message}"
        except Exception as e:
            logger.error(f"[REMNAWAVE] create_node error: {type(e).__name__}: {e}")
            return None, str(e)

    async def get_node_connection_status(self, uuid: str) -> Optional[Dict[str, Any]]:
        """Статус подключения ноды к панели."""
        await self._ensure_initialized()
        try:
            resp = await self._sdk.nodes.get_one_node(uuid)
            node = getattr(resp, 'root', resp)
            return {
                'uuid': str(getattr(node, 'uuid', uuid)),
                'is_connected': getattr(node, 'is_connected', False),
                'is_connecting': getattr(node, 'is_connecting', False),
                'last_status_message': getattr(node, 'last_status_message', None),
            }
        except Exception as e:
            logger.debug(f"[REMNAWAVE] get_node_connection_status({uuid}): {e}")
            return None

    # ---- Хосты (балансировка текстовых ключей) -------------------------------

    def _normalize_host_dict(self, raw: dict) -> Dict[str, Any]:
        """Нормализует сырой JSON хоста (camelCase API → единый dict для админки)."""
        inbound_raw = raw.get('inbound') or {}
        inbound: Dict[str, Any] = {}
        if isinstance(inbound_raw, dict):
            inbound = {
                'configProfileUuid': inbound_raw.get('configProfileUuid') or inbound_raw.get('config_profile_uuid'),
                'configProfileInboundUuid': inbound_raw.get('configProfileInboundUuid') or inbound_raw.get('config_profile_inbound_uuid'),
                'config_profile_uuid': inbound_raw.get('configProfileUuid') or inbound_raw.get('config_profile_uuid'),
                'config_profile_inbound_uuid': inbound_raw.get('configProfileInboundUuid') or inbound_raw.get('config_profile_inbound_uuid'),
            }
        def _present(keys):
            for key in keys:
                if key in raw:
                    return raw.get(key)
            return None

        def _flag(*keys, default=False):
            for key in keys:
                if key in raw and raw.get(key) is not None:
                    return bool(raw.get(key))
            return default

        nodes = []
        for item in raw.get('nodes') or []:
            if isinstance(item, dict):
                item = item.get('uuid') or item.get('nodeUuid') or item.get('node_uuid') or ''
            text = str(item or '').strip()
            if text:
                nodes.append(text)
        excl = raw.get('excludedInternalSquads') or raw.get('excluded_internal_squads') or []
        excl_types = raw.get('excludeFromSubscriptionTypes') or raw.get('exclude_from_REDACTED_CONFIG_VALUE_types') or []
        tag_raw = raw.get('tags')
        if not isinstance(tag_raw, list) or not tag_raw:
            legacy = raw.get('tag')
            tag_raw = [legacy] if legacy else []
        tags = []
        for item in tag_raw:
            if isinstance(item, dict):
                item = item.get('tag') or item.get('name') or ''
            text = str(item).strip()
            if text:
                tags.append(text)
        xhttp = _present(('xhttpExtraParams', 'xHttpExtraParams', 'x_http_extra_params'))
        security = raw.get('securityLayer') or raw.get('security_layer')
        if not security:
            security = 'NONE' if _flag('allowInsecure', 'allow_insecure') else 'DEFAULT'
        xray_tpl = raw.get('xrayJsonTemplateUuid') or raw.get('xray_json_template_uuid')
        try:
            view_position = int(raw.get('viewPosition') if raw.get('viewPosition') is not None else raw.get('view_position') or 0)
        except (TypeError, ValueError):
            view_position = 0
        out: Dict[str, Any] = {
            'uuid': str(raw.get('uuid') or ''),
            'view_position': view_position,
            'viewPosition': view_position,
            'remark': raw.get('remark') or '',
            'address': raw.get('address') or '',
            'port': int(raw.get('port') or 0),
            'path': raw.get('path'),
            'sni': raw.get('sni'),
            'host': raw.get('host'),
            'tag': tags[0] if tags else raw.get('tag'),
            'tags': tags,
            'fingerprint': raw.get('fingerprint'),
            'alpn': raw.get('alpn'),
            'nodes': nodes,
            'inbound': inbound,
            'is_disabled': _flag('isDisabled', 'is_disabled'),
            'is_hidden': _flag('isHidden', 'is_hidden'),
            'allow_insecure': _flag('allowInsecure', 'allow_insecure') or str(security).upper() == 'NONE',
            'shuffle_host': _flag('shuffleHost', 'shuffle_host'),
            'mihomo_x25519': _flag('mihomoX25519', 'mihomo_x25519'),
            'override_sni_from_address': _flag('overrideSniFromAddress', 'override_sni_from_address'),
            'keep_blank_sni': _flag('keepSniBlank', 'keepBlankSni', 'keep_blank_sni'),
            'server_description': raw.get('serverDescription') or raw.get('server_description'),
            'vless_route_id': raw.get('vlessRouteId') if raw.get('vlessRouteId') is not None else raw.get('vless_route_id'),
            'x_http_extra_params': xhttp,
            'mux_params': _present(('muxParams', 'mux_params')),
            'sockopt_params': _present(('sockoptParams', 'sockopt_params')),
            'final_mask': _present(('finalMask', 'final_mask')),
            'security_layer': security,
            'mihomo_ip_version': raw.get('mihomoIpVersion') if raw.get('mihomoIpVersion') is not None else raw.get('mihomo_ip_version'),
            'pinned_peer_cert_sha256': raw.get('pinnedPeerCertSha256') or raw.get('pinned_peer_cert_sha256'),
            'verify_peer_cert_by_name': raw.get('verifyPeerCertByName') or raw.get('verify_peer_cert_by_name'),
            'xray_json_template_uuid': str(xray_tpl) if xray_tpl else None,
            'excluded_internal_squads': [str(x) for x in excl if x is not None],
            'excludedInternalSquads': [str(x) for x in excl if x is not None],
            'exclude_from_REDACTED_CONFIG_VALUE_types': [str(x) for x in excl_types if x is not None] if isinstance(excl_types, list) else [],
        }
        for alias, key in (
            ('isDisabled', 'is_disabled'),
            ('isHidden', 'is_hidden'),
            ('allowInsecure', 'allow_insecure'),
            ('shuffleHost', 'shuffle_host'),
            ('mihomoX25519', 'mihomo_x25519'),
            ('overrideSniFromAddress', 'override_sni_from_address'),
            ('keepBlankSni', 'keep_blank_sni'),
            ('keepSniBlank', 'keep_blank_sni'),
            ('serverDescription', 'server_description'),
            ('vlessRouteId', 'vless_route_id'),
            ('xhttpExtraParams', 'x_http_extra_params'),
            ('xHttpExtraParams', 'x_http_extra_params'),
            ('muxParams', 'mux_params'),
            ('sockoptParams', 'sockopt_params'),
            ('finalMask', 'final_mask'),
            ('securityLayer', 'security_layer'),
            ('mihomoIpVersion', 'mihomo_ip_version'),
            ('pinnedPeerCertSha256', 'pinned_peer_cert_sha256'),
            ('verifyPeerCertByName', 'verify_peer_cert_by_name'),
            ('xrayJsonTemplateUuid', 'xray_json_template_uuid'),
            ('excludeFromSubscriptionTypes', 'exclude_from_REDACTED_CONFIG_VALUE_types'),
        ):
            out[alias] = out[key]
        return out

    def _host_to_dict(self, host: Any) -> Dict[str, Any]:
        if host is None:
            return {}
        if isinstance(host, dict):
            return self._normalize_host_dict(host)
        md = getattr(host, 'model_dump', None)
        if callable(md):
            try:
                return self._normalize_host_dict(md(by_alias=True, mode='json'))
            except TypeError:
                return self._normalize_host_dict(md())
        return self._normalize_host_dict({
            'uuid': getattr(host, 'uuid', ''),
            'remark': getattr(host, 'remark', ''),
            'address': getattr(host, 'address', ''),
            'port': getattr(host, 'port', 0),
            'nodes': getattr(host, 'nodes', None) or [],
            'is_disabled': getattr(host, 'is_disabled', False),
            'is_hidden': getattr(host, 'is_hidden', False),
            'inbound': getattr(host, 'inbound', None) or {},
        })

    async def get_all_hosts(self) -> tuple[Optional[List[Dict[str, Any]]], Optional[str]]:
        """Список хостов Remnawave. Сначала сырой GET /hosts (как xuiweb), затем SDK."""
        await self._ensure_initialized()
        last_err: Optional[str] = None
        try:
            resp = await self._sdk.hosts.client.get('/hosts')
            resp.raise_for_status()
            data = resp.json()
            raw_hosts = data.get('response', data) if isinstance(data, dict) else data
            if not isinstance(raw_hosts, list):
                raise ValueError(f'неожиданный формат ответа /hosts: {type(raw_hosts).__name__}')
            return [self._normalize_host_dict(h) for h in raw_hosts if isinstance(h, dict)], None
        except ApiError as e:
            last_err = f'API: {e.message}'
            logger.warning(f"[REMNAWAVE] raw GET /hosts ApiError: {e.message}")
        except Exception as e:
            last_err = f'{type(e).__name__}: {e}'
            logger.warning(f"[REMNAWAVE] raw GET /hosts failed ({last_err}); fallback SDK")

        try:
            resp = await self._sdk.hosts.get_all_hosts()
            items = getattr(resp, 'root', resp)
            if not isinstance(items, list):
                items = list(items) if items else []
            return [self._host_to_dict(h) for h in items], None
        except ApiError as e:
            msg = f'API: {e.message}'
            logger.error(f"[REMNAWAVE] get_all_hosts ApiError: {e.message}")
            return None, last_err or msg
        except Exception as e:
            msg = f'{type(e).__name__}: {e}'
            logger.error(f"[REMNAWAVE] get_all_hosts: {msg}")
            return None, last_err or msg

    async def get_host_by_uuid(self, host_uuid: str) -> Optional[Dict[str, Any]]:
        await self._ensure_initialized()
        uid = str(host_uuid).strip()
        try:
            resp = await self._sdk.hosts.client.get(f'/hosts/{uid}')
            resp.raise_for_status()
            data = resp.json()
            raw = data.get('response', data) if isinstance(data, dict) else data
            if isinstance(raw, dict):
                return self._normalize_host_dict(raw)
        except Exception as e:
            logger.warning(f"[REMNAWAVE] raw GET /hosts/{uid}: {type(e).__name__}: {e}")
        try:
            resp = await self._sdk.hosts.get_one_host(uid)
            return self._host_to_dict(getattr(resp, 'root', resp))
        except ApiError as e:
            logger.error(f"[REMNAWAVE] get_host_by_uuid({uid}) ApiError: {e.message}")
            return None
        except Exception as e:
            logger.error(f"[REMNAWAVE] get_host_by_uuid: {type(e).__name__}: {e}")
            return None

    @staticmethod
    def _coerce_host_enum(enum_cls, val: Any):
        if val is None:
            return None
        s = str(val).strip()
        if not s:
            return None
        try:
            return enum_cls(s)
        except (ValueError, KeyError):
            pass
        low = s.lower()
        for member in enum_cls:
            if member.value.lower() == low or member.name.lower() == low.replace('/', '_').replace(',', '_'):
                return member
        return None

    async def _create_host_api(self, body_kwargs: Dict[str, Any]) -> tuple[Optional[Dict[str, Any]], Optional[str]]:
        from remnawave.models import CreateHostRequestDto

        try:
            dto = CreateHostRequestDto(**body_kwargs)
        except Exception as e:
            return None, f'Некорректные данные хоста: {e}'

        payload = dto.model_dump(exclude_none=True, by_alias=True, mode='json')
        last_err: Optional[str] = None
        try:
            resp = await self._sdk.hosts.client.post('/hosts', json=payload)
            resp.raise_for_status()
            data = resp.json()
            raw = data.get('response', data) if isinstance(data, dict) else data
            if isinstance(raw, dict):
                return self._normalize_host_dict(raw), None
            return self._host_to_dict(raw), None
        except ApiError as e:
            logger.error(f"[REMNAWAVE] raw POST /hosts ApiError: {e.message}")
            last_err = f'API: {e.message}'
        except Exception as e:
            err_text = str(e)
            resp = getattr(e, 'response', None)
            if resp is not None:
                try:
                    body = resp.json()
                    err_text = body.get('message') or body.get('error') or err_text
                except Exception:
                    err_text = getattr(resp, 'text', None) or err_text
            logger.warning(f"[REMNAWAVE] raw POST /hosts: {type(e).__name__}: {err_text}")
            last_err = f'API: {err_text}'

        try:
            resp = await self._sdk.hosts.create_host(dto)
            return self._host_to_dict(getattr(resp, 'root', resp)), None
        except ApiError as e:
            logger.error(f"[REMNAWAVE] create_host SDK ApiError: {e.message}")
            return None, f'API: {e.message}'
        except Exception as e:
            logger.error(f"[REMNAWAVE] create_host: {type(e).__name__}: {e}")
            return None, last_err or str(e)

    async def update_host_fields(
        self,
        host_uuid: str,
        *,
        remark: Optional[str] = None,
        address: Optional[str] = None,
        port: Optional[int] = None,
        node_uuid: Optional[str] = None,
        is_disabled: Optional[bool] = None,
        clear_nodes: bool = False,
    ) -> tuple[Optional[Dict[str, Any]], Optional[str]]:
        await self._ensure_initialized()
        try:
            from remnawave.models import UpdateHostRequestDto

            payload: Dict[str, Any] = {'uuid': UUID(str(host_uuid))}
            if remark is not None:
                payload['remark'] = remark
            if address is not None:
                payload['address'] = address
            if port is not None:
                payload['port'] = int(port)
            if is_disabled is not None:
                payload['is_disabled'] = is_disabled
            if clear_nodes:
                payload['nodes'] = []
            elif node_uuid is not None:
                payload['nodes'] = [UUID(str(node_uuid))]

            dto = UpdateHostRequestDto(**payload)
            try:
                resp = await self._sdk.hosts.update_host(dto)
                return self._host_to_dict(getattr(resp, 'root', resp)), None
            except ApiError:
                raise
            except Exception as parse_err:
                # Апдейт на сервере применяется (HTTP 200), но SDK может не распарсить
                # ответ (UpdateHostResponseDto требует xHttpExtraParams/tag, которых нет
                # в ответе API). Это не реальная ошибка — перечитываем хост сырым GET.
                from pydantic import ValidationError as _PydValErr
                if isinstance(parse_err, _PydValErr):
                    logger.warning(
                        f"[REMNAWAVE] update_host_fields({host_uuid}): апдейт применён, "
                        f"ответ SDK не распарсился — перечитываю хост"
                    )
                    host = await self.get_host_by_uuid(host_uuid)
                    return (host or {'uuid': str(host_uuid)}), None
                raise
        except ApiError as e:
            logger.error(f"[REMNAWAVE] update_host_fields({host_uuid}) ApiError: {e.message}")
            return None, f"API: {e.message}"
        except Exception as e:
            logger.error(f"[REMNAWAVE] update_host_fields: {type(e).__name__}: {e}")
            return None, str(e)

    @staticmethod
    def _parse_xray_template(template_json: Any) -> Dict[str, Any]:
        import json as _json

        empty = {'addVirtualHostAsOutbound': False, 'injectHosts': []}
        if isinstance(template_json, str):
            text = template_json.strip()
            if not text:
                return empty
            try:
                template_json = _json.loads(text)
            except _json.JSONDecodeError:
                return empty
        if not isinstance(template_json, dict):
            return empty
        remnawave = template_json.get('remnawave')
        if not isinstance(remnawave, dict):
            return empty
        groups = remnawave.get('injectHosts')
        out: List[Dict[str, Any]] = []
        if isinstance(groups, list):
            for group in groups:
                if not isinstance(group, dict):
                    continue
                selector = group.get('selector') if isinstance(group.get('selector'), dict) else {}
                if group.get('tagPrefix'):
                    tag = str(group.get('tagPrefix'))
                    tag_mode = 'prefix'
                elif group.get('useHostRemarkAsTag'):
                    tag = 'название'
                    tag_mode = 'remark'
                elif group.get('useHostTagAsTag'):
                    tag = 'тег хоста'
                    tag_mode = 'tag'
                else:
                    tag = ''
                    tag_mode = ''
                raw_values = selector.get('values') if isinstance(selector.get('values'), list) else []
                values = [str(item) for item in raw_values if item]
                pattern = str(selector.get('pattern') or '')
                out.append({
                    'type': str(selector.get('type') or ''),
                    'tag': tag,
                    'tagMode': tag_mode,
                    'selectFrom': str(group.get('selectFrom') or 'HIDDEN'),
                    'count': len(values) if values else None,
                    'values': values,
                    'pattern': pattern,
                })
        flag = remnawave.get('addVirtualHostAsOutbound')
        if isinstance(flag, str):
            flag = flag.strip().lower() in ('1', 'true', 'yes')
        return {
            'addVirtualHostAsOutbound': bool(flag),
            'injectHosts': out,
        }

    async def get_xray_json_templates(self) -> List[Dict[str, Any]]:
        """Шаблоны подписки XRAY_JSON: имя и группы injectHosts, если они есть в JSON."""
        await self._ensure_initialized()
        resp = await self._sdk.subscriptions_template.client.get('/REDACTED_CONFIG_VALUE-templates')
        resp.raise_for_status()
        parsed = resp.json()
        body = parsed.get('response', parsed) if isinstance(parsed, dict) else parsed
        raw = []
        if isinstance(body, dict):
            raw = body.get('templates') or []
        elif isinstance(body, list):
            raw = body
        xray = [
            item for item in raw
            if isinstance(item, dict) and str(item.get('templateType') or '').upper() == 'XRAY_JSON'
        ]

        async def one(item: dict) -> Dict[str, Any]:
            uuid = str(item.get('uuid') or '')
            name = item.get('name') or '—'
            template_json = item.get('templateJson') if 'templateJson' in item else item.get('template_json')
            if not template_json and uuid:
                try:
                    detail = await self._sdk.subscriptions_template.client.get(f'/REDACTED_CONFIG_VALUE-templates/{uuid}')
                    detail.raise_for_status()
                    payload = detail.json()
                    detail_body = payload.get('response', payload) if isinstance(payload, dict) else payload
                    if isinstance(detail_body, dict):
                        template_json = detail_body.get('templateJson')
                        if template_json is None:
                            template_json = detail_body.get('template_json')
                        if detail_body.get('name'):
                            name = detail_body.get('name')
                except Exception as e:
                    logger.warning(f"[REMNAWAVE] xray template {uuid}: {type(e).__name__}: {e}")
                    template_json = None
            parsed_tpl = self._parse_xray_template(template_json)
            return {
                'uuid': uuid,
                'name': name,
                'addVirtualHostAsOutbound': parsed_tpl['addVirtualHostAsOutbound'],
                'injectHosts': parsed_tpl['injectHosts'],
            }

        templates = [item for item in await asyncio.gather(*(one(item) for item in xray)) if item.get('uuid')]
        templates.sort(key=lambda item: (item.get('name') or '').lower())
        return templates

    async def _read_subscription_template(self, template_uuid: str) -> Optional[Dict[str, Any]]:
        detail = await self._sdk.subscriptions_template.client.get(
            f'/REDACTED_CONFIG_VALUE-templates/{template_uuid}',
        )
        detail.raise_for_status()
        payload = detail.json()
        body = payload.get('response', payload) if isinstance(payload, dict) else payload
        return body if isinstance(body, dict) else None

    @staticmethod
    def _template_json_value(raw: Any) -> Any:
        import json as _json

        if isinstance(raw, str):
            text = raw.strip()
            if not text:
                return None
            try:
                return _json.loads(text)
            except _json.JSONDecodeError:
                return None
        return raw

    def _map_subscription_template(self, body: Dict[str, Any]) -> Dict[str, Any]:
        template_json = body.get('templateJson')
        if template_json is None:
            template_json = body.get('template_json')
        template_json = self._template_json_value(template_json)
        parsed = self._parse_xray_template(template_json)
        try:
            view = int(body.get('viewPosition') if body.get('viewPosition') is not None else body.get('view_position') or 0)
        except (TypeError, ValueError):
            view = 0
        return {
            'uuid': str(body.get('uuid') or ''),
            'name': body.get('name') or '',
            'viewPosition': view,
            'templateType': str(body.get('templateType') or body.get('template_type') or ''),
            'templateJson': template_json if isinstance(template_json, dict) else {},
            'addVirtualHostAsOutbound': parsed['addVirtualHostAsOutbound'],
            'injectHosts': parsed['injectHosts'],
        }

    async def get_xray_json_template(self, template_uuid: str) -> tuple[Optional[Dict[str, Any]], Optional[str]]:
        await self._ensure_initialized()
        try:
            body = await self._read_subscription_template(template_uuid)
            if not body:
                return None, 'Шаблон не найден'
            mapped = self._map_subscription_template(body)
            if mapped['templateType'].upper() != 'XRAY_JSON':
                return None, 'Это не шаблон XRAY_JSON'
            return mapped, None
        except ApiError as e:
            logger.error(f"[REMNAWAVE] get_xray_json_template ApiError: {e.message}")
            return None, e.message
        except Exception as e:
            logger.error(f"[REMNAWAVE] get_xray_json_template: {type(e).__name__}: {e}")
            return None, str(e)

    async def create_xray_json_template(
        self,
        name: str,
        template_json: Dict[str, Any],
    ) -> tuple[Optional[Dict[str, Any]], Optional[str]]:
        await self._ensure_initialized()
        created_uuid = ''
        try:
            from remnawave.enums import TemplateType
            from remnawave.models import CreateSubscriptionTemplateRequestDto

            created = await self._sdk.subscriptions_template.create_template(
                CreateSubscriptionTemplateRequestDto(
                    name=(name or '').strip(),
                    template_type=TemplateType.XRAY_JSON,
                ),
            )
            created_uuid = str(getattr(created, 'uuid', '') or '')
            if not created_uuid:
                return None, 'Панель не вернула UUID шаблона'
            saved, save_err = await self.update_xray_json_template(
                created_uuid,
                name=(name or '').strip(),
                template_json=template_json,
            )
            if save_err or not saved:
                try:
                    await self._sdk.subscriptions_template.delete_template(created_uuid)
                except Exception:
                    pass
                return None, save_err or 'Не удалось записать JSON шаблона'
            return saved, None
        except ApiError as e:
            logger.error(f"[REMNAWAVE] create_xray_json_template ApiError: {e.message}")
            if created_uuid:
                try:
                    await self._sdk.subscriptions_template.delete_template(created_uuid)
                except Exception:
                    pass
            return None, e.message
        except Exception as e:
            logger.error(f"[REMNAWAVE] create_xray_json_template: {type(e).__name__}: {e}")
            if created_uuid:
                try:
                    await self._sdk.subscriptions_template.delete_template(created_uuid)
                except Exception:
                    pass
            return None, str(e)

    async def update_xray_json_template(
        self,
        template_uuid: str,
        *,
        name: Optional[str] = None,
        template_json: Optional[Dict[str, Any]] = None,
    ) -> tuple[Optional[Dict[str, Any]], Optional[str]]:
        await self._ensure_initialized()
        try:
            payload: Dict[str, Any] = {'uuid': str(template_uuid)}
            if name and name.strip():
                payload['name'] = name.strip()
            if template_json is not None:
                payload['templateJson'] = template_json
            resp = await self._sdk.subscriptions_template.client.patch(
                '/REDACTED_CONFIG_VALUE-templates',
                json=payload,
            )
            resp.raise_for_status()
            return await self.get_xray_json_template(template_uuid)
        except ApiError as e:
            logger.error(f"[REMNAWAVE] update_xray_json_template ApiError: {e.message}")
            return None, e.message
        except Exception as e:
            err_text = self._http_error_text(e)
            logger.error(f"[REMNAWAVE] update_xray_json_template: {type(e).__name__}: {err_text}")
            return None, err_text

    async def delete_xray_json_template(self, template_uuid: str) -> tuple[bool, Optional[str]]:
        await self._ensure_initialized()
        try:
            await self._sdk.subscriptions_template.delete_template(str(template_uuid))
            return True, None
        except ApiError as e:
            logger.error(f"[REMNAWAVE] delete_xray_json_template ApiError: {e.message}")
            return False, e.message
        except Exception as e:
            logger.error(f"[REMNAWAVE] delete_xray_json_template: {type(e).__name__}: {e}")
            return False, str(e)

    async def save_host(
        self,
        data: Dict[str, Any],
        host_uuid: Optional[str] = None,
    ) -> tuple[Optional[Dict[str, Any]], Optional[str]]:
        """Создать или полностью обновить хост. Сырой POST/PATCH /hosts, затем перечитывание."""
        await self._ensure_initialized()
        try:
            body = self._host_editor_payload(data or {}, host_uuid)
        except ValueError as e:
            return None, str(e)

        method = 'patch' if host_uuid else 'post'
        try:
            resp = await getattr(self._sdk.hosts.client, method)('/hosts', json=body)
            resp.raise_for_status()
            parsed = resp.json()
            raw = parsed.get('response', parsed) if isinstance(parsed, dict) else parsed
            uid = str(host_uuid or '')
            if isinstance(raw, dict) and raw.get('uuid'):
                uid = str(raw.get('uuid'))
            if uid:
                fresh = await self.get_host_by_uuid(uid)
                if fresh:
                    return fresh, None
            if isinstance(raw, dict):
                return self._normalize_host_dict(raw), None
            return None, 'Пустой ответ API'
        except ApiError as e:
            logger.error(f"[REMNAWAVE] save_host ApiError: {e.message}")
            return None, f'API: {e.message}'
        except Exception as e:
            err_text = self._http_error_text(e)
            logger.error(f"[REMNAWAVE] save_host: {type(e).__name__}: {err_text}")
            return None, f'API: {err_text}'

    @staticmethod
    def _http_error_text(exc: Exception) -> str:
        resp = getattr(exc, 'response', None)
        if resp is not None:
            try:
                body = resp.json()
                if isinstance(body, dict):
                    msg = body.get('message') or body.get('error')
                    if isinstance(msg, list):
                        msg = '; '.join(str(x) for x in msg)
                    if msg:
                        return str(msg)
            except Exception:
                text = getattr(resp, 'text', None)
                if text:
                    return str(text)[:500]
        return str(exc)

    @staticmethod
    def _host_editor_payload(data: Dict[str, Any], host_uuid: Optional[str]) -> Dict[str, Any]:
        import json as _json

        alpn_ok = {'h3', 'h2', 'http/1.1', 'h2,http/1.1', 'h3,h2,http/1.1', 'h3,h2'}
        fp_ok = {'chrome', 'firefox', 'safari', 'ios', 'android', 'edge', 'qq', 'random', 'randomized'}
        sec_ok = {'DEFAULT', 'TLS', 'NONE'}
        mihomo_ok = {'dual', 'ipv4', 'ipv6', 'ipv4-prefer', 'ipv6-prefer'}
        sub_ok = {'XRAY_JSON', 'XRAY_BASE64', 'MIHOMO', 'STASH', 'CLASH', 'SINGBOX'}
        tag_re = re.compile(r'^[A-Z0-9_:]{1,36}$')

        def pick(*keys):
            for key in keys:
                if key in data:
                    return data.get(key)
            return None

        def as_bool(*keys) -> bool:
            val = pick(*keys)
            if isinstance(val, bool):
                return val
            return str(val).strip().lower() in ('1', 'true', 'yes', 'on')

        def opt_str(val, limit: Optional[int] = None) -> Optional[str]:
            if val is None:
                return None
            text = str(val).strip()
            if not text:
                return None
            if limit is not None and len(text) > limit:
                raise ValueError(f'Не длиннее {limit} символов')
            return text

        def one_uuid(val, label: str, required: bool = False) -> Optional[str]:
            text = str(val or '').strip()
            if not text:
                if required:
                    raise ValueError(f'Укажите {label}')
                return None
            try:
                return str(UUID(text))
            except ValueError:
                raise ValueError(f'{label}: неверный UUID')

        def uuid_list(val, label: str) -> List[str]:
            if val is None or val == '':
                return []
            items = val
            if isinstance(val, str):
                items = [part.strip() for part in re.split(r'[,;\s]+', val) if part.strip()]
            if not isinstance(items, list):
                raise ValueError(f'{label}: ожидается список')
            out = []
            seen = set()
            for item in items:
                uid = one_uuid(item, label, required=True)
                if uid and uid not in seen:
                    seen.add(uid)
                    out.append(uid)
            return out

        def enum_or_none(val, allowed: set, label: str) -> Optional[str]:
            text = str(val or '').strip()
            if not text:
                return None
            if text not in allowed:
                raise ValueError(f'{label}: недопустимое значение')
            return text

        def json_field(val, label: str, obj: bool = False):
            if val is None:
                return None
            if isinstance(val, str):
                text = val.strip()
                if not text:
                    return None
                try:
                    val = _json.loads(text)
                except _json.JSONDecodeError:
                    raise ValueError(f'{label}: невалидный JSON')
            if obj and not isinstance(val, dict):
                raise ValueError(f'{label}: нужен JSON-объект')
            return val

        remark = str(pick('remark') or '').strip()
        if not remark:
            raise ValueError('Укажите название')
        if len(remark) > 40:
            raise ValueError('Название не длиннее 40 символов')

        address = str(pick('address') or '').strip()
        if not address:
            raise ValueError('Укажите адрес')

        try:
            port = int(pick('port'))
        except (TypeError, ValueError):
            raise ValueError('Укажите порт')
        if port < 1 or port > 65535:
            raise ValueError('Порт от 1 до 65535')

        profile_uuid = one_uuid(
            pick('configProfileUuid', 'config_profile_uuid'),
            'профиль',
            required=True,
        )
        inbound_uuid = one_uuid(
            pick('configProfileInboundUuid', 'config_profile_inbound_uuid'),
            'инбаунд',
            required=True,
        )

        desc = opt_str(pick('serverDescription', 'server_description'))
        if desc and len(desc) > 30:
            raise ValueError('Описание не длиннее 30 символов')

        tag_val = pick('tags')
        if isinstance(tag_val, str):
            tag_items = [part.strip().upper() for part in re.split(r'[,;\s]+', tag_val) if part.strip()]
        elif isinstance(tag_val, list):
            tag_items = [str(part).strip().upper() for part in tag_val if str(part).strip()]
        else:
            tag_items = []
        if len(tag_items) > 10:
            raise ValueError('Не больше 10 тегов')
        tags = []
        for tag in tag_items:
            if not tag_re.match(tag):
                raise ValueError(f'Тег «{tag}»: только A-Z, 0-9, _ и :, до 36 символов')
            if tag not in tags:
                tags.append(tag)

        vless_raw = pick('vlessRouteId', 'vless_route_id')
        if vless_raw is None or str(vless_raw).strip() == '':
            vless = None
        else:
            try:
                vless = int(vless_raw)
            except (TypeError, ValueError):
                raise ValueError('VLESS route id — число от 0 до 65535')
            if vless < 0 or vless > 65535:
                raise ValueError('VLESS route id — число от 0 до 65535')

        security = str(pick('securityLayer', 'security_layer') or 'DEFAULT').strip().upper()
        if security not in sec_ok:
            raise ValueError('Security layer: DEFAULT, TLS или NONE')

        fp_raw = opt_str(pick('fingerprint'))
        fingerprint = None
        if fp_raw:
            if len(fp_raw) > 64:
                raise ValueError('Fingerprint не длиннее 64 символов')
            fingerprint = fp_raw.lower() if fp_raw.lower() in fp_ok else fp_raw
        alpn = enum_or_none(str(pick('alpn') or '').strip(), alpn_ok, 'ALPN')
        mihomo_ip = enum_or_none(
            str(pick('mihomoIpVersion', 'mihomo_ip_version') or '').strip().lower(),
            mihomo_ok,
            'Mihomo IP',
        )

        sub_raw = pick('excludeFromSubscriptionTypes', 'exclude_from_REDACTED_CONFIG_VALUE_types') or []
        if isinstance(sub_raw, str):
            sub_raw = [part.strip() for part in re.split(r'[,;\s]+', sub_raw) if part.strip()]
        subtypes = []
        for item in sub_raw:
            code = str(item).strip().upper()
            if not code:
                continue
            if code not in sub_ok:
                raise ValueError(f'Тип подписки «{code}» не поддерживается')
            if code not in subtypes:
                subtypes.append(code)

        body: Dict[str, Any] = {
            'remark': remark,
            'address': address,
            'port': port,
            'inbound': {
                'configProfileUuid': profile_uuid,
                'configProfileInboundUuid': inbound_uuid,
            },
            'path': opt_str(pick('path')),
            'sni': opt_str(pick('sni')),
            'host': opt_str(pick('host')),
            'alpn': alpn,
            'fingerprint': fingerprint,
            'isDisabled': as_bool('isDisabled', 'is_disabled'),
            'securityLayer': security,
            'serverDescription': desc,
            'tags': tags,
            'isHidden': as_bool('isHidden', 'is_hidden'),
            'overrideSniFromAddress': as_bool('overrideSniFromAddress', 'override_sni_from_address'),
            'keepSniBlank': as_bool('keepSniBlank', 'keepBlankSni', 'keep_blank_sni'),
            'vlessRouteId': vless,
            'pinnedPeerCertSha256': opt_str(pick('pinnedPeerCertSha256', 'pinned_peer_cert_sha256')),
            'verifyPeerCertByName': opt_str(pick('verifyPeerCertByName', 'verify_peer_cert_by_name')),
            'shuffleHost': as_bool('shuffleHost', 'shuffle_host'),
            'mihomoX25519': as_bool('mihomoX25519', 'mihomo_x25519'),
            'mihomoIpVersion': mihomo_ip,
            'xhttpExtraParams': json_field(pick('xhttpExtraParams', 'xHttpExtraParams', 'x_http_extra_params'), 'XHTTP', obj=True),
            'muxParams': json_field(pick('muxParams', 'mux_params'), 'MUX', obj=True),
            'sockoptParams': json_field(pick('sockoptParams', 'sockopt_params'), 'Sockopt', obj=True),
            'finalMask': json_field(pick('finalMask', 'final_mask'), 'Final mask'),
            'nodes': uuid_list(pick('nodes'), 'Нода'),
            'xrayJsonTemplateUuid': one_uuid(pick('xrayJsonTemplateUuid', 'xray_json_template_uuid'), 'Xray JSON template'),
            'excludedInternalSquads': uuid_list(pick('excludedInternalSquads', 'excluded_internal_squads'), 'Сквад'),
            'excludeFromSubscriptionTypes': subtypes,
        }
        if host_uuid:
            body['uuid'] = str(UUID(str(host_uuid)))
            return body
        return {key: val for key, val in body.items() if val is not None}

    async def reorder_hosts(self, ordered_uuids: List[str]) -> tuple[bool, Optional[str]]:
        """Новый порядок хостов в подписке. POST /hosts/actions/reorder."""
        await self._ensure_initialized()
        uuids = []
        seen = set()
        for raw in ordered_uuids or []:
            try:
                uid = str(UUID(str(raw)))
            except ValueError:
                return False, 'В списке порядка есть неверный UUID'
            if uid in seen:
                continue
            seen.add(uid)
            uuids.append(uid)
        if not uuids:
            return False, 'Пустой порядок хостов'
        body = {
            'hosts': [
                {'uuid': uid, 'viewPosition': index}
                for index, uid in enumerate(uuids)
            ]
        }
        try:
            resp = await self._sdk.hosts.client.post('/hosts/actions/reorder', json=body)
            resp.raise_for_status()
            return True, None
        except ApiError as e:
            logger.error(f"[REMNAWAVE] reorder_hosts ApiError: {e.message}")
            return False, f'API: {e.message}'
        except Exception as e:
            err_text = self._http_error_text(e)
            logger.error(f"[REMNAWAVE] reorder_hosts: {type(e).__name__}: {err_text}")
            return False, f'API: {err_text}'

    async def delete_host(self, host_uuid: str) -> tuple[bool, Optional[str]]:
        await self._ensure_initialized()
        try:
            await self._sdk.hosts.delete_host(str(host_uuid))
            logger.info(f"[REMNAWAVE] Host {host_uuid} deleted")
            return True, None
        except ApiError as e:
            logger.error(f"[REMNAWAVE] delete_host({host_uuid}) ApiError: {e.message}")
            return False, f"API: {e.message}"
        except Exception as e:
            logger.error(f"[REMNAWAVE] delete_host: {type(e).__name__}: {e}")
            return False, str(e)

    @staticmethod
    def _editor_data_from_host(host: Dict[str, Any]) -> Dict[str, Any]:
        """Полный набор полей редактора, чтобы точечная правка не затёрла остальное."""
        inbound = host.get('inbound') or {}
        return {
            'remark': host.get('remark') or '',
            'address': host.get('address') or '',
            'port': host.get('port'),
            'configProfileUuid': inbound.get('configProfileUuid') or inbound.get('config_profile_uuid'),
            'configProfileInboundUuid': inbound.get('configProfileInboundUuid') or inbound.get('config_profile_inbound_uuid'),
            'nodes': list(host.get('nodes') or []),
            'serverDescription': host.get('serverDescription') or host.get('server_description') or '',
            'tags': list(host.get('tags') or []),
            'isDisabled': bool(host.get('isDisabled') if host.get('isDisabled') is not None else host.get('is_disabled')),
            'isHidden': bool(host.get('isHidden') if host.get('isHidden') is not None else host.get('is_hidden')),
            'path': host.get('path') or '',
            'sni': host.get('sni') or '',
            'host': host.get('host') or '',
            'alpn': host.get('alpn') or '',
            'fingerprint': host.get('fingerprint') or '',
            'securityLayer': host.get('securityLayer') or host.get('security_layer') or 'DEFAULT',
            'vlessRouteId': host.get('vlessRouteId') if host.get('vlessRouteId') is not None else host.get('vless_route_id'),
            'mihomoIpVersion': host.get('mihomoIpVersion') or host.get('mihomo_ip_version') or '',
            'pinnedPeerCertSha256': host.get('pinnedPeerCertSha256') or host.get('pinned_peer_cert_sha256') or '',
            'verifyPeerCertByName': host.get('verifyPeerCertByName') or host.get('verify_peer_cert_by_name') or '',
            'xrayJsonTemplateUuid': host.get('xrayJsonTemplateUuid') or host.get('xray_json_template_uuid') or '',
            'overrideSniFromAddress': bool(host.get('overrideSniFromAddress') or host.get('override_sni_from_address')),
            'keepSniBlank': bool(host.get('keepSniBlank') or host.get('keepBlankSni') or host.get('keep_blank_sni')),
            'shuffleHost': bool(host.get('shuffleHost') or host.get('shuffle_host')),
            'mihomoX25519': bool(host.get('mihomoX25519') or host.get('mihomo_x25519')),
            'excludedInternalSquads': list(host.get('excludedInternalSquads') or host.get('excluded_internal_squads') or []),
            'excludeFromSubscriptionTypes': list(host.get('excludeFromSubscriptionTypes') or host.get('exclude_from_REDACTED_CONFIG_VALUE_types') or []),
            'xhttpExtraParams': host.get('xhttpExtraParams') if host.get('xhttpExtraParams') is not None else host.get('x_http_extra_params'),
            'muxParams': host.get('muxParams') if host.get('muxParams') is not None else host.get('mux_params'),
            'sockoptParams': host.get('sockoptParams') if host.get('sockoptParams') is not None else host.get('sockopt_params'),
            'finalMask': host.get('finalMask') if host.get('finalMask') is not None else host.get('final_mask'),
        }

    async def bulk_apply_hosts(
        self,
        uuids: List[str],
        action: str,
        value: Any,
    ) -> tuple[Dict[str, Any], Optional[str]]:
        """Одно поле на выбранные хосты. Остальные поля читаются с панели и сохраняются."""
        await self._ensure_initialized()
        action = str(action or '').strip()
        allowed = {
            'port', 'address', 'profile', 'nodes', 'tag', 'delete', 'duplicate',
            'disable', 'hide', 'formats', 'squads', 'fingerprint', 'alpn', 'xray',
        }
        if action not in allowed:
            return {}, 'Неизвестное действие'
        clean: List[str] = []
        seen = set()
        for raw in uuids or []:
            try:
                uid = str(UUID(str(raw)))
            except ValueError:
                return {}, 'В списке есть неверный UUID хоста'
            if uid in seen:
                continue
            seen.add(uid)
            clean.append(uid)
        if not clean:
            return {}, 'Выберите хотя бы один хост'
        if len(clean) > 300:
            return {}, 'За один раз не больше 300 хостов'
        try:
            prepared = self._prepare_bulk_value(action, value)
        except ValueError as e:
            return {}, str(e)
        if action == 'duplicate':
            sample = f'{prepared} {len(clean)}'
            if len(sample) > 40:
                return {}, 'Имя с номером длиннее 40 символов. Сократите основу.'

        updated: List[Dict[str, Any]] = []
        deleted: List[str] = []
        failed: List[Dict[str, str]] = []
        for index, uid in enumerate(clean, start=1):
            if action == 'delete':
                ok, err = await self.delete_host(uid)
                if ok:
                    deleted.append(uid)
                else:
                    failed.append({'uuid': uid, 'error': err or 'Не удалось удалить'})
                continue
            host = await self.get_host_by_uuid(uid)
            if not host:
                failed.append({'uuid': uid, 'error': 'Хост не найден'})
                continue
            data = self._editor_data_from_host(host)
            if action == 'duplicate':
                data['remark'] = f'{prepared} {index}'
                saved, err = await self.save_host(data, None)
                if err or not saved:
                    failed.append({'uuid': uid, 'error': err or 'Не удалось создать копию'})
                else:
                    updated.append(saved)
                continue
            try:
                self._apply_bulk_value(data, action, prepared)
            except ValueError as e:
                failed.append({'uuid': uid, 'error': str(e)})
                continue
            saved, err = await self.save_host(data, uid)
            if err or not saved:
                failed.append({'uuid': uid, 'error': err or 'Не удалось сохранить'})
            else:
                updated.append(saved)
        return {'updated': updated, 'deleted': deleted, 'failed': failed}, None

    @staticmethod
    def _prepare_bulk_value(action: str, value: Any) -> Any:
        if action == 'delete':
            return None
        if action == 'duplicate':
            text = ' '.join(str(value or '').split())
            if not text:
                raise ValueError('Укажите имя для копий')
            if len(text) > 38:
                raise ValueError('Имя слишком длинное: с номером должно уложиться в 40 символов')
            return text
        if action == 'port':
            try:
                port = int(value)
            except (TypeError, ValueError):
                raise ValueError('Укажите порт')
            if port < 1 or port > 65535:
                raise ValueError('Порт от 1 до 65535')
            return port
        if action == 'address':
            text = str(value or '').strip()
            if not text:
                raise ValueError('Укажите адрес')
            return text
        if action == 'profile':
            raw = value if isinstance(value, dict) else {}
            profile = str(raw.get('profileUuid') or raw.get('configProfileUuid') or '').strip()
            inbound = str(raw.get('inboundUuid') or raw.get('configProfileInboundUuid') or '').strip()
            try:
                profile = str(UUID(profile))
                inbound = str(UUID(inbound))
            except ValueError:
                raise ValueError('Выберите профиль и инбаунд')
            return {'profileUuid': profile, 'inboundUuid': inbound}
        if action in ('nodes', 'squads'):
            items = value if isinstance(value, list) else []
            out = []
            seen = set()
            for item in items:
                try:
                    uid = str(UUID(str(item)))
                except ValueError:
                    raise ValueError('В списке есть неверный UUID')
                if uid not in seen:
                    seen.add(uid)
                    out.append(uid)
            return out
        if action == 'tag':
            tag = str(value or '').strip().upper()
            if not re.match(r'^[A-Z0-9_:]{1,36}$', tag):
                raise ValueError('Тег: только A-Z, 0-9, _ и :, до 36 символов')
            return tag
        if action in ('disable', 'hide'):
            if isinstance(value, bool):
                return value
            return str(value).strip().lower() in ('1', 'true', 'yes', 'on')
        if action == 'formats':
            allowed = {'XRAY_JSON', 'XRAY_BASE64', 'MIHOMO', 'STASH', 'CLASH', 'SINGBOX'}
            items = value if isinstance(value, list) else []
            out = []
            for item in items:
                code = str(item or '').strip().upper()
                if not code:
                    continue
                if code not in allowed:
                    raise ValueError(f'Тип подписки «{code}» не поддерживается')
                if code not in out:
                    out.append(code)
            return out
        if action == 'fingerprint':
            text = str(value or '').strip()
            if len(text) > 64:
                raise ValueError('Fingerprint не длиннее 64 символов')
            return text
        if action == 'alpn':
            text = str(value or '').strip()
            allowed = {'', 'h3', 'h2', 'http/1.1', 'h2,http/1.1', 'h3,h2', 'h3,h2,http/1.1'}
            if text not in allowed:
                raise ValueError('ALPN: недопустимое значение')
            return text
        if action == 'xray':
            text = str(value or '').strip()
            if not text:
                return ''
            try:
                return str(UUID(text))
            except ValueError:
                raise ValueError('Выберите шаблон Xray JSON')
        raise ValueError('Неизвестное действие')

    @staticmethod
    def _apply_bulk_value(data: Dict[str, Any], action: str, value: Any) -> None:
        if action == 'port':
            data['port'] = value
        elif action == 'address':
            data['address'] = value
        elif action == 'profile':
            data['configProfileUuid'] = value['profileUuid']
            data['configProfileInboundUuid'] = value['inboundUuid']
        elif action == 'nodes':
            data['nodes'] = value
        elif action == 'tag':
            tags = [str(tag).strip().upper() for tag in (data.get('tags') or []) if str(tag).strip()]
            if value not in tags:
                if len(tags) >= 10:
                    raise ValueError('Уже 10 тегов')
                tags.append(value)
            data['tags'] = tags
        elif action == 'disable':
            data['isDisabled'] = bool(value)
        elif action == 'hide':
            data['isHidden'] = bool(value)
        elif action == 'formats':
            data['excludeFromSubscriptionTypes'] = value
        elif action == 'squads':
            data['excludedInternalSquads'] = value
        elif action == 'fingerprint':
            data['fingerprint'] = value
        elif action == 'alpn':
            data['alpn'] = value
        elif action == 'xray':
            data['xrayJsonTemplateUuid'] = value

    async def init_balancer_pool(self, host_uuid: str) -> tuple[Optional[Dict[str, Any]], Optional[str]]:
        from xuiweb.dedup.link_dedup_grouping import base_name_for_grouping, extract_trailing_index, format_member_remark

        host = await self.get_host_by_uuid(host_uuid)
        if not host:
            return None, 'Хост не найден'
        remark = host.get('remark') or ''
        if extract_trailing_index(remark) is not None:
            return host, None
        base = base_name_for_grouping(remark)
        try:
            new_remark = format_member_remark(base, 1)
        except ValueError as e:
            return None, str(e)
        return await self.update_host_fields(host_uuid, remark=new_remark)

    async def _get_node_address(self, node_uuid: str) -> Optional[str]:
        nodes = await self.get_all_nodes()
        if not nodes:
            return None
        uid = str(node_uuid).lower()
        for n in nodes:
            if str(n.get('uuid') or '').lower() == uid:
                return (n.get('address') or '').strip() or None
        return None

    async def add_balancer_pool_member(
        self,
        pool_uuid: str,
        *,
        mode: str = 'new',
        source_uuid: Optional[str] = None,
        address: Optional[str] = None,
        port: Optional[int] = None,
        node_uuid: Optional[str] = None,
        clear_nodes: bool = False,
        pool_remarks: Optional[List[str]] = None,
    ) -> tuple[Optional[Dict[str, Any]], Optional[str]]:
        """Добавить члена пула: новый endpoint (из шаблона пула) или дубликат существующего хоста."""
        from xuiweb.dedup.link_dedup_grouping import base_name_for_grouping, format_member_remark, next_pool_index

        mode = (mode or 'new').strip().lower()
        if mode not in ('new', 'duplicate', 'from_node'):
            return None, 'Неверный mode (new | duplicate | from_node)'

        pool_ref = await self.get_host_by_uuid(pool_uuid)
        if not pool_ref:
            return None, 'Хост пула не найден'

        if mode == 'duplicate':
            if not source_uuid:
                return None, 'Укажите source_uuid — хост для дублирования'
            copy_from = await self.get_host_by_uuid(source_uuid)
            if not copy_from:
                return None, 'Исходный хост не найден'
        else:
            copy_from = pool_ref

        addr = (address or '').strip()
        if mode == 'from_node':
            if not node_uuid:
                return None, 'Выберите ноду'
            if not addr:
                node_addr = await self._get_node_address(str(node_uuid))
                addr = (node_addr or '').strip()
        if mode == 'new' and not addr:
            return None, 'Укажите address'
        if mode == 'duplicate' and not addr:
            addr = (copy_from.get('address') or '').strip()
        if not addr:
            return None, 'Укажите address'

        inbound = copy_from.get('inbound') or {}
        cp_uuid = inbound.get('configProfileUuid') or inbound.get('config_profile_uuid')
        in_uuid = inbound.get('configProfileInboundUuid') or inbound.get('config_profile_inbound_uuid')
        if not cp_uuid or not in_uuid:
            return None, 'У хоста не задан inbound config profile'

        base = base_name_for_grouping(pool_ref.get('remark') or '')
        remarks = pool_remarks or [pool_ref.get('remark') or '']
        try:
            new_remark = format_member_remark(base, next_pool_index(remarks))
        except ValueError as e:
            return None, str(e)

        if mode == 'from_node':
            nodes = [UUID(str(node_uuid))]
        elif clear_nodes:
            nodes: List[UUID] = []
        elif node_uuid:
            nodes = [UUID(str(node_uuid))]
        else:
            nodes = [UUID(str(x)) for x in (copy_from.get('nodes') or [])]

        body_kwargs = self._build_create_host_kwargs(
            copy_from,
            remark=new_remark,
            address=addr,
            port=int(port or copy_from.get('port') or 443),
            nodes=nodes,
        )

        try:
            created, err = await self._create_host_api(body_kwargs)
            return created, err
        except Exception as e:
            logger.error(f"[REMNAWAVE] add_balancer_pool_member: {type(e).__name__}: {e}")
            return None, str(e)

    def _build_create_host_kwargs(
        self,
        tpl: Dict[str, Any],
        *,
        remark: str,
        address: str,
        port: int,
        nodes: List[UUID],
    ) -> Dict[str, Any]:
        from remnawave.enums import ALPN, Fingerprint
        from remnawave.models import CreateHostInboundData

        inbound = tpl.get('inbound') or {}
        cp_uuid = inbound.get('configProfileUuid') or inbound.get('config_profile_uuid')
        in_uuid = inbound.get('configProfileInboundUuid') or inbound.get('config_profile_inbound_uuid')

        body_kwargs: Dict[str, Any] = {
            'inbound': CreateHostInboundData(
                config_profile_uuid=UUID(str(cp_uuid)),
                config_profile_inbound_uuid=UUID(str(in_uuid)),
            ),
            'remark': remark,
            'address': address,
            'port': int(port),
            'path': tpl.get('path') or None,
            'sni': tpl.get('sni') or None,
            'host': tpl.get('host') or None,
            'nodes': nodes,
            'allow_insecure': bool(tpl.get('allowInsecure') or tpl.get('allow_insecure')),
            'is_disabled': bool(tpl.get('isDisabled') or tpl.get('is_disabled')),
            'is_hidden': bool(tpl.get('isHidden') or tpl.get('is_hidden')),
            'shuffle_host': bool(tpl.get('shuffleHost') or tpl.get('shuffle_host')),
            'mihomo_x25519': bool(tpl.get('mihomoX25519') or tpl.get('mihomo_x25519')),
            'override_sni_from_address': bool(
                tpl.get('overrideSniFromAddress') or tpl.get('override_sni_from_address')
            ),
            'keep_blank_sni': bool(tpl.get('keepBlankSni') or tpl.get('keep_blank_sni')),
        }
        alpn = self._coerce_host_enum(ALPN, tpl.get('alpn'))
        if alpn is not None:
            body_kwargs['alpn'] = alpn
        fp = self._coerce_host_enum(Fingerprint, tpl.get('fingerprint'))
        if fp is not None:
            body_kwargs['fingerprint'] = fp
        for key in ('server_description', 'tag'):
            val = tpl.get(key)
            if not val and key == 'server_description':
                val = tpl.get('serverDescription')
            if val:
                body_kwargs[key] = val
        vless_id = tpl.get('vlessRouteId')
        if vless_id is None:
            vless_id = tpl.get('vless_route_id')
        if vless_id is not None:
            body_kwargs['vless_route_id'] = int(vless_id)
        x_http = tpl.get('xHttpExtraParams') or tpl.get('x_http_extra_params')
        if x_http:
            body_kwargs['x_http_extra_params'] = x_http
        mux = tpl.get('muxParams') or tpl.get('mux_params')
        if mux:
            body_kwargs['mux_params'] = mux
        sockopt = tpl.get('sockoptParams') or tpl.get('sockopt_params')
        if sockopt:
            body_kwargs['sockopt_params'] = sockopt
        excl = tpl.get('excludedInternalSquads') or tpl.get('excluded_internal_squads') or []
        if excl:
            body_kwargs['excluded_internal_squads'] = [UUID(str(x)) for x in excl]
        return body_kwargs

    async def close(self):
        """Закрывает соединение с API"""
        if self._sdk and self._sdk._client:
            await self._sdk._client.aclose()
            self._initialized = False
            logger.info("[REMNAWAVE] Соединение закрыто")


# Глобальный экземпляр менеджера
remnawave_manager_instance = RemnawaveManager()

