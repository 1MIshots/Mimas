"""Сборка и отправка бэкапа без удержания HTTP-запроса админки."""
from __future__ import annotations

import asyncio
import logging
import os
import tempfile
from datetime import datetime
from typing import Any, Optional

from web_admin.core.backup_deliver import deliver_backup_file
from web_admin.core.remnawave_panel_backup import try_build_panel_backup
from web_admin.core.sqlite_hot_backup import build_backup_zip

logger = logging.getLogger(__name__)

_manual_running = False


def is_manual_backup_running() -> bool:
    return _manual_running


async def run_backup_pipeline(
    *,
    db_path: str,
    env_path: Optional[str],
    extra_dbs: list[str],
    row: dict[str, Any],
    telegram_ready: bool,
    s3_enabled: bool,
    now: datetime,
    zip_filename: str,
    caption_bot: str,
    caption_panel: str,
    panel_enabled: bool,
    skip_if_panel_missing: bool = True,
) -> tuple[list[str], list[str]]:
    """ZIP бота + опционально архив панели. Тяжёлая работа в executor."""
    loop = asyncio.get_running_loop()
    temp_zip = tempfile.NamedTemporaryFile(delete=False, suffix=".zip")
    temp_zip_path = temp_zip.name
    temp_zip.close()
    temp_panel_path: Optional[str] = None
    results: list[str] = []
    errors: list[str] = []

    try:
        await loop.run_in_executor(
            None,
            lambda: build_backup_zip(
                db_path,
                temp_zip_path,
                env_path=env_path,
                extra_db_paths=extra_dbs,
            ),
        )

        r1, e1 = await deliver_backup_file(
            temp_zip_path,
            zip_filename,
            caption_bot,
            telegram_ready=telegram_ready,
            s3_enabled=s3_enabled,
            row=row,
        )
        results.extend(r1)
        errors.extend(e1)

        if panel_enabled:
            panel_tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".tar.gz")
            temp_panel_path = panel_tmp.name
            panel_tmp.close()
            rw_ts = now.strftime("%Y-%m-%d_%H_%M_%S")
            rw_name, rw_err = await loop.run_in_executor(
                None, lambda: try_build_panel_backup(temp_panel_path, rw_ts),
            )
            if rw_err:
                errors.append(f"Remnawave: {rw_err}")
            elif rw_name:
                r2, e2 = await deliver_backup_file(
                    temp_panel_path,
                    rw_name,
                    caption_panel,
                    telegram_ready=telegram_ready,
                    s3_enabled=s3_enabled,
                    row=row,
                    content_type="application/gzip",
                )
                results.extend(r2)
                errors.extend(e2)
            elif not skip_if_panel_missing:
                errors.append(
                    "Remnawave: панели нет на этом сервере "
                    "(/opt/remnawave + remnawave-db)"
                )
    finally:
        for p in (temp_zip_path, temp_panel_path):
            if not p:
                continue
            try:
                os.unlink(p)
            except OSError:
                pass

    return results, errors


async def _manual_backup_task(
    *,
    db_path: str,
    env_path: Optional[str],
    extra_dbs: list[str],
    row: dict[str, Any],
    telegram_ready: bool,
    s3_enabled: bool,
    now: datetime,
    zip_filename: str,
    caption_bot: str,
    caption_panel: str,
    panel_enabled: bool,
) -> None:
    global _manual_running
    try:
        results, errors = await run_backup_pipeline(
            db_path=db_path,
            env_path=env_path,
            extra_dbs=extra_dbs,
            row=row,
            telegram_ready=telegram_ready,
            s3_enabled=s3_enabled,
            now=now,
            zip_filename=zip_filename,
            caption_bot=caption_bot,
            caption_panel=caption_panel,
            panel_enabled=panel_enabled,
            skip_if_panel_missing=False,
        )
        if results:
            from web_admin.async_db import async_execute_db
            await async_execute_db(
                "UPDATE backup_settings SET last_backup=? WHERE id=?",
                (now.strftime("%Y-%m-%d %H:%M:%S"), row["id"]),
            )
            if errors:
                logger.warning(
                    "[BACKUP] Ручной бэкап частично отправлен: %s; ошибки: %s",
                    results,
                    errors,
                )
            else:
                logger.info("[BACKUP] Ручной бэкап отправлен: %s", results)
        else:
            logger.error("[BACKUP] Ручной бэкап не отправлен. Ошибки: %s", errors)
            if telegram_ready and errors:
                try:
                    from web_admin.core.notify_bot import send_notify
                    await send_notify(
                        "backup",
                        "💾 <b>Ручной бэкап не отправлен</b>\n\n"
                        + "\n".join(errors[:8]),
                    )
                except Exception:
                    logger.exception("[BACKUP] не удалось отправить ошибку в топик")
    except Exception:
        logger.exception("[BACKUP] фоновый ручной бэкап упал")
    finally:
        _manual_running = False


def start_manual_backup_background(**kwargs: Any) -> bool:
    """Запустить ручной бэкап в фоне. False — уже идёт."""
    global _manual_running
    if _manual_running:
        return False
    _manual_running = True
    asyncio.create_task(_manual_backup_task(**kwargs), name="manual-backup")
    return True
