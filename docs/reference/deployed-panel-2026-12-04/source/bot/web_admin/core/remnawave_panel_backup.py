"""
Архив панели Remnawave в формате distillium/remnawave-backup-restore.

Стандарт: каталог /opt/remnawave, контейнер remnawave-db, пользователь postgres.
Итоговый файл restore принимает скрипт backup-restore.sh (локально или из S3).
"""
from __future__ import annotations

import gzip
import logging
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
from typing import Optional

logger = logging.getLogger(__name__)

PANEL_DIR = "/opt/remnawave"
EXPORTER_DIR = "/opt/remnawave_node_exporter"
DB_CONTAINER = "remnawave-db"
PANEL_CONTAINER = "remnawave"
DB_USER = "postgres"
SCRIPT_BACKUP_VERSION = "4.1.1"
DUMP_TYPE = "dumpall"
DB_CONNECTION_TYPE = "docker"
DB_NAME = "postgres"

_EXCLUDE_SUFFIXES = (".log", ".tmp")
_EXCLUDE_NAMES = {".git"}
_DOCKER_TIMEOUT_DUMP = 300
_DOCKER_TIMEOUT_SHORT = 15


class PanelBackupUnavailable(Exception):
    """Панели на этом хосте нет — бекап панели пропускаем."""


class PanelBackupFailed(Exception):
    """Панель есть, но снять архив не удалось."""


def inspect_local_panel() -> dict:
    """Статус для UI: каталог и контейнер БД."""
    docker_ok = shutil.which("docker") is not None
    db_running = False
    if docker_ok:
        try:
            db_running = _container_running(DB_CONTAINER)
        except Exception:
            db_running = False
    return {
        "dir_ok": os.path.isdir(PANEL_DIR),
        "docker_ok": docker_ok,
        "db_running": db_running,
        "panel_dir": PANEL_DIR,
        "db_container": DB_CONTAINER,
    }


def panel_backup_ready() -> bool:
    info = inspect_local_panel()
    return bool(info["dir_ok"] and info["docker_ok"] and info["db_running"])


def _container_running(name: str) -> bool:
    try:
        proc = subprocess.run(
            ["docker", "inspect", "-f", "{{.State.Running}}", name],
            capture_output=True,
            text=True,
            timeout=_DOCKER_TIMEOUT_SHORT,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return False
    return proc.returncode == 0 and proc.stdout.strip().lower() == "true"


def _panel_version() -> str:
    try:
        proc = subprocess.run(
            [
                "docker", "exec", PANEL_CONTAINER,
                "sed", "-n",
                r's/.*"version"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p',
                "package.json",
            ],
            capture_output=True,
            text=True,
            timeout=_DOCKER_TIMEOUT_SHORT,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return ""
    if proc.returncode != 0:
        return ""
    line = (proc.stdout or "").strip().splitlines()
    return line[0].strip() if line else ""


def _tar_filter(ti: tarfile.TarInfo) -> Optional[tarfile.TarInfo]:
    name = ti.name.replace("\\", "/")
    parts = [p for p in name.split("/") if p]
    if any(p in _EXCLUDE_NAMES for p in parts):
        return None
    base = parts[-1] if parts else ""
    if any(base.endswith(suf) for suf in _EXCLUDE_SUFFIXES):
        return None
    return ti


def _write_db_dump(dump_gz_path: str) -> None:
    try:
        proc = subprocess.run(
            ["docker", "exec", DB_CONTAINER, "pg_dumpall", "-c", "-U", DB_USER],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=_DOCKER_TIMEOUT_DUMP,
        )
    except FileNotFoundError as e:
        raise PanelBackupUnavailable("docker не найден") from e
    except subprocess.TimeoutExpired as e:
        raise PanelBackupFailed("pg_dumpall: таймаут") from e
    except OSError as e:
        raise PanelBackupFailed(f"pg_dumpall: {e}") from e

    if proc.returncode != 0:
        err = (proc.stderr or b"").decode("utf-8", errors="replace").strip()
        err = re.sub(r"\s+", " ", err)[:400]
        raise PanelBackupFailed(f"pg_dumpall: {err or proc.returncode}")

    if len(proc.stdout) < 100:
        raise PanelBackupFailed("pg_dumpall: дамп слишком маленький")

    with gzip.open(dump_gz_path, "wb", compresslevel=9) as gz:
        gz.write(proc.stdout)


def _write_dir_archive(src_dir: str, dest_archive: str) -> None:
    parent = os.path.dirname(src_dir)
    basename = os.path.basename(src_dir)
    with tarfile.open(dest_archive, "w:gz", compresslevel=9) as tar:
        tar.add(
            os.path.join(parent, basename),
            arcname=basename,
            filter=_tar_filter,
        )


def build_panel_backup_archive(dest_path: str, timestamp: str) -> str:
    """
    Собрать remnawave_backup_panel_<timestamp>.tar.gz в dest_path.

    Returns:
        имя файла (не путь) для Telegram / S3.
    """
    if not os.path.isdir(PANEL_DIR):
        raise PanelBackupUnavailable(f"нет каталога {PANEL_DIR}")
    if shutil.which("docker") is None:
        raise PanelBackupUnavailable("docker не найден")
    if not _container_running(DB_CONTAINER):
        raise PanelBackupUnavailable(f"контейнер {DB_CONTAINER} не запущен")

    filename = f"remnawave_backup_panel_{timestamp}.tar.gz"
    dump_name = f"dump_{timestamp}.sql.gz"
    dir_name = f"remnawave_dir_{timestamp}.tar.gz"
    exporter_name = f"remnawave_node_exporter_dir_{timestamp}.tar.gz"

    work = tempfile.mkdtemp(prefix="rw-panel-bk-")
    try:
        dump_path = os.path.join(work, dump_name)
        dir_path = os.path.join(work, dir_name)
        meta_path = os.path.join(work, "backup_meta.info")
        exporter_path = os.path.join(work, exporter_name)
        exporter_ok = False

        logger.info("[BACKUP] Remnawave: pg_dumpall из %s", DB_CONTAINER)
        _write_db_dump(dump_path)

        logger.info("[BACKUP] Remnawave: архив %s", PANEL_DIR)
        _write_dir_archive(PANEL_DIR, dir_path)

        if os.path.isdir(EXPORTER_DIR):
            logger.info("[BACKUP] Remnawave: архив %s", EXPORTER_DIR)
            _write_dir_archive(EXPORTER_DIR, exporter_path)
            exporter_ok = os.path.isfile(exporter_path) and os.path.getsize(exporter_path) > 20
        else:
            logger.info("[BACKUP] Remnawave: %s нет — пропускаю", EXPORTER_DIR)

        panel_ver = _panel_version()
        with open(meta_path, "w", encoding="utf-8", newline="\n") as f:
            f.write(
                f'DUMP_TYPE="{DUMP_TYPE}"\n'
                f'DB_CONNECTION_TYPE="{DB_CONNECTION_TYPE}"\n'
                f'DB_NAME="{DB_NAME}"\n'
                f'BACKUP_VERSION="{SCRIPT_BACKUP_VERSION}"\n'
                f'PANEL_VERSION="{panel_ver}"\n'
                f'TIMESTAMP="{timestamp}"\n'
                f'NODE_EXPORTER_INCLUDED="{"true" if exporter_ok else "false"}"\n'
            )

        with tarfile.open(dest_path, "w:gz", compresslevel=9) as tar:
            tar.add(dump_path, arcname=dump_name)
            tar.add(dir_path, arcname=dir_name)
            tar.add(meta_path, arcname="backup_meta.info")
            if exporter_ok:
                tar.add(exporter_path, arcname=exporter_name)
    except (PanelBackupUnavailable, PanelBackupFailed):
        raise
    except Exception as e:
        raise PanelBackupFailed(str(e)) from e
    finally:
        shutil.rmtree(work, ignore_errors=True)

    if not os.path.isfile(dest_path) or os.path.getsize(dest_path) < 50:
        raise PanelBackupFailed("итоговый архив панели пустой")

    logger.info("[BACKUP] Remnawave: готов %s (%s байт)", filename, os.path.getsize(dest_path))
    return filename


def try_build_panel_backup(dest_path: str, timestamp: str) -> tuple[Optional[str], Optional[str]]:
    """
    Собрать архив, не роняя бекап бота.

    Returns:
        (filename, None) — ок;
        (None, None) — панели нет, пропуск;
        (None, error) — пробовали и упали.
    """
    try:
        return build_panel_backup_archive(dest_path, timestamp), None
    except PanelBackupUnavailable as e:
        logger.info("[BACKUP] Remnawave пропущен: %s", e)
        return None, None
    except PanelBackupFailed as e:
        logger.error("[BACKUP] Remnawave не собран: %s", e)
        return None, str(e)
