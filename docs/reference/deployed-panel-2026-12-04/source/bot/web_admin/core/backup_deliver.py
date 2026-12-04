"""Отправка файла бэкапа в топик «Бекап» или в S3."""
from __future__ import annotations

import logging
from typing import Any

from web_admin.core.s3_uploader import (
    S3NotConfigured,
    S3UploadError,
    upload_file_async,
)

logger = logging.getLogger(__name__)


async def deliver_backup_file(
    file_path: str,
    filename: str,
    caption: str,
    *,
    telegram_ready: bool,
    s3_enabled: bool,
    row: dict[str, Any],
    content_type: str = "application/zip",
) -> tuple[list[str], list[str]]:
    results: list[str] = []
    errors: list[str] = []

    if telegram_ready:
        try:
            from web_admin.core.notify_bot import send_backup_archive
            sent = await send_backup_archive(file_path, filename, caption)
            if sent:
                results.append(f"Telegram ({sent}): {filename}")
            else:
                errors.append(f"Telegram: нет доставок ({filename})")
        except Exception as e:
            logger.error("[BACKUP] Telegram send failed: %s", e, exc_info=True)
            errors.append(f"Telegram: {e}")

    if s3_enabled:
        try:
            s3_key = await upload_file_async(
                file_path,
                endpoint_url=(row.get("s3_endpoint") or "").strip() or None,
                region_name=(row.get("s3_region") or "").strip() or None,
                bucket=(row.get("s3_bucket") or "").strip(),
                access_key=(row.get("s3_access_key") or "").strip(),
                secret_key=(row.get("s3_secret_key") or "").strip(),
                prefix=(row.get("s3_prefix") or "").strip(),
                filename=filename,
                content_type=content_type,
            )
            results.append(f"S3 ({s3_key})")
        except S3NotConfigured as e:
            errors.append(f"S3: {e}")
        except S3UploadError as e:
            errors.append(f"S3: {e}")
        except Exception as e:
            logger.error("[BACKUP] S3 upload failed: %s", e, exc_info=True)
            errors.append(f"S3: {e}")

    return results, errors
