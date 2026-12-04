"""Подключена ли Remnawave Admin.

Заполнены RWA_ADMIN_URL и RWA_ADMIN_API_KEY в .env — контроль нарушений (IP Control,
HWID Control, Traffic Control, накрутка триалов) ведёт админка: анализаторы бота не
работают и скрыты из настроек, заглушки выдаются по её решению (xuiweb/admin_gate.py).
"""
import os


def connected() -> bool:
    url = (os.getenv('RWA_ADMIN_URL') or '').strip()
    key = (os.getenv('RWA_ADMIN_API_KEY') or '').strip()
    return bool(url and key)
