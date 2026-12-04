"""Route modules for protected API."""

from __future__ import annotations

from .version import router as version_router
from .devices import router as devices_router
from .client_info import router as client_info_router
from .client_payments import router as client_payments_router
from .client_limit import router as client_limit_router
from .client_block import router as client_block_router
from .client_subscription import router as client_subscription_router
from .client_squads import router as client_squads_router
from .client_devices import router as client_devices_router
from .tariffs import router as tariffs_router
from .client_pay import router as client_pay_router
from .system_stats import router as system_stats_router
from .business_stats import router as business_stats_router
from .client_notify import router as client_notify_router
from .admin_feed import router as admin_feed_router
from .payments import router as payments_router

__all__ = [
    "version_router",
    "devices_router",
    "client_info_router",
    "client_payments_router",
    "client_limit_router",
    "client_block_router",
    "client_REDACTED_CONFIG_VALUE_router",
    "client_squads_router",
    "client_devices_router",
    "tariffs_router",
    "client_pay_router",
    "system_stats_router",
    "business_stats_router",
    "client_notify_router",
    "admin_feed_router",
    "payments_router",
]
