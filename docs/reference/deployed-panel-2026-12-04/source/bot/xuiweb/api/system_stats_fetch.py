"""Системные метрики хоста для GET /api/system/stats."""

from __future__ import annotations

import os
import shutil


def get_system_stats() -> dict:
    """CPU, память и диск текущего сервера.

    CPU: psutil.cpu_percent — загрузка всех логических ядер, 0–100%.
    load1: os.getloadavg()[0] — очередь процессов за 1 мин (не % CPU).
    """
    result = {
        'cpu_percent': None,
        'load1': None,
        'cores': os.cpu_count() or 1,
        'mem_used_gb': None,
        'mem_total_gb': None,
        'mem_percent': None,
        'disk_used_gb': None,
        'disk_total_gb': None,
        'disk_percent': None,
    }
    try:
        import psutil  # type: ignore

        try:
            cores_ps = psutil.cpu_count(logical=True)
            if cores_ps and cores_ps > 0:
                result['cores'] = cores_ps
        except Exception:
            pass
    except Exception:
        pass

    try:
        import psutil  # type: ignore

        if not getattr(get_system_stats, '_cpu_sampler_ready', False):
            psutil.cpu_percent(interval=0.15)
            get_system_stats._cpu_sampler_ready = True  # type: ignore[attr-defined]
        cpu_p = psutil.cpu_percent(interval=0)
        if cpu_p is not None:
            result['cpu_percent'] = round(max(0.0, min(float(cpu_p), 100.0)), 1)
    except Exception:
        pass

    try:
        load1, _load5, _load15 = os.getloadavg()
        result['load1'] = round(load1, 2)
    except (AttributeError, OSError):
        pass

    mem_filled = False
    try:
        meminfo = {}
        with open('/proc/meminfo') as f:
            for line in f:
                if ':' in line:
                    k, v = line.split(':', 1)
                    meminfo[k.strip()] = v.strip()
        if 'MemTotal' in meminfo and 'MemAvailable' in meminfo:
            def kb_to_gb(kb_str: str) -> float:
                val_kb = float(kb_str.split()[0])
                return val_kb / (1024 ** 2)

            total_gb = kb_to_gb(meminfo['MemTotal'])
            avail_gb = kb_to_gb(meminfo['MemAvailable'])
            used_gb = max(total_gb - avail_gb, 0)
            percent = round((used_gb / total_gb) * 100, 1) if total_gb > 0 else None
            result.update({
                'mem_used_gb': round(used_gb, 2),
                'mem_total_gb': round(total_gb, 2),
                'mem_percent': percent,
            })
            mem_filled = True
    except Exception:
        pass

    if not mem_filled:
        try:
            import psutil  # type: ignore

            vm = psutil.virtual_memory()
            total_gb = vm.total / (1024 ** 3)
            used_gb = (vm.total - vm.available) / (1024 ** 3)
            result.update({
                'mem_used_gb': round(used_gb, 2),
                'mem_total_gb': round(total_gb, 2),
                'mem_percent': round(vm.percent, 1),
            })
        except Exception:
            pass

    try:
        du = shutil.disk_usage('/')
        total_gb = du.total / (1024 ** 3)
        used_gb = du.used / (1024 ** 3)
        percent = round((used_gb / total_gb) * 100, 1) if total_gb > 0 else None
        result.update({
            'disk_used_gb': round(used_gb, 2),
            'disk_total_gb': round(total_gb, 2),
            'disk_percent': percent,
        })
    except Exception:
        pass

    return result
