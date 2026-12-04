"""
Защищённые API xuiweb (APP_SECRET из корневого .env).

Новые endpoint'ы — в api/routes/, подключение в router ниже.
"""

from __future__ import annotations

from fastapi import APIRouter

from .auth import require_app_secret
from .config import get_app_secret, read_project_version
from .routes import (
    version_router,
    devices_router,
    client_info_router,
    client_payments_router,
    client_limit_router,
    client_block_router,
    client_subscription_router,
    client_squads_router,
    client_devices_router,
    tariffs_router,
    client_pay_router,
    system_stats_router,
    business_stats_router,
    client_notify_router,
    admin_feed_router,
    payments_router,
)

router = APIRouter()
router.include_router(version_router)
router.include_router(devices_router)
router.include_router(client_info_router)
router.include_router(client_payments_router)
router.include_router(client_limit_router)
router.include_router(client_block_router)
router.include_router(client_subscription_router)
router.include_router(client_squads_router)
router.include_router(client_devices_router)
router.include_router(tariffs_router)
router.include_router(client_pay_router)
router.include_router(system_stats_router)
router.include_router(business_stats_router)
router.include_router(client_notify_router)
router.include_router(admin_feed_router)
router.include_router(payments_router)

__all__ = [
    "router",
    "require_app_secret",
    "get_app_secret",
    "read_project_version",
]
