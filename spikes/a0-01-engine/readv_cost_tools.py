"""Strict helpers for the counted-readv cost experiment; not an Agent or a benchmark claim."""

import copy
import statistics

MIB = 1024 ** 2
GIB = 1024 ** 3
DIRECTIONS = ("download", "upload")
# Same patched binary with and without per-user stats isolates the copy path;
# the same-toolchain stock build with stats is the upstream accounting baseline.
VARIANTS = {
    "patched-stats": dict(server="selective", user_stats=True, expected_path="counted"),
    "patched-nostats": dict(server="selective", user_stats=False, expected_path="splice"),
    "stock-stats": dict(server="stock", user_stats=True, expected_path="splice"),
}


def exact_nonnegative(value):
    return type(value) is int and value >= 0


def process_cpu_ticks(stat_text):
    """utime + stime of all threads from /proc/<pid>/stat, in clock ticks."""
    end = stat_text.rfind(")")
    if end < 0:
        raise ValueError("process stat has no command field")
    fields = stat_text[end + 1:].split()
    if len(fields) < 13:
        raise ValueError("process stat is truncated")
    total = 0
    for raw in fields[11:13]:
        if not raw.isascii() or not raw.isdigit():
            raise ValueError("process CPU time must be a nonnegative integer")
        total += int(raw)
    return total


def copy_path_ok(expected, counted, splice):
    if expected not in ("counted", "splice"):
        raise ValueError("unknown copy path")
    if not exact_nonnegative(counted) or not exact_nonnegative(splice):
        raise ValueError("marker counts must be exact nonnegative integers")
    if expected == "counted":
        return counted > 0 and splice == 0
    return splice > 0 and counted == 0


def with_user_stats(server, enabled):
    config = copy.deepcopy(server)
    services = [s for s in config["api"]["services"] if s != "StatsService"]
    config.pop("stats", None)
    config.pop("policy", None)
    if enabled:
        services.append("StatsService")
        config["stats"] = {}
        config["policy"] = {"levels": {"0": {"statsUserUplink": True, "statsUserDownlink": True}}}
    config["api"]["services"] = services
    return config


def trial_metrics(expected_bytes, moved_bytes, wall_seconds, cpu_ticks, clk_tck):
    if not exact_nonnegative(expected_bytes) or expected_bytes == 0 or type(moved_bytes) is not int \
            or moved_bytes != expected_bytes:
        raise ValueError("partial or inexact transfer is not a measurement")
    if type(wall_seconds) not in (int, float) or not wall_seconds > 0:
        raise ValueError("wall time must be positive")
    if not exact_nonnegative(cpu_ticks) or not exact_nonnegative(clk_tck) or clk_tck == 0:
        raise ValueError("CPU ticks must be exact")
    cpu_ms = cpu_ticks * 1000 / clk_tck
    return dict(mib_per_s=round(moved_bytes / MIB / wall_seconds, 3),
                server_cpu_ms_per_gib=round(cpu_ms * GIB / moved_bytes, 3))


def counters_cover(user_stats, payload_bytes, counter):
    """A counter includes framing, so it may exceed the payload but never fall short."""
    if not user_stats:
        return counter is None
    return exact_nonnegative(counter) and counter >= payload_bytes


def trial_order(repeat):
    if type(repeat) is not int or repeat < 1:
        raise ValueError("repeat must be a positive integer")
    names = list(VARIANTS)
    order = []
    for repetition in range(repeat):
        shift = repetition % len(names)
        order += [(repetition, name) for name in names[shift:] + names[:shift]]
    return order


def spread(values):
    return dict(n=len(values), min=min(values), median=statistics.median(values), max=max(values))


def summarize(trials, repeat):
    expected = repeat * len(VARIANTS) * len(DIRECTIONS)
    if len(trials) != expected:
        raise ValueError(f"expected {expected} trials, got {len(trials)}")
    groups = {(d, v): [] for d in DIRECTIONS for v in VARIANTS}
    for item in trials:
        key = (item.get("direction"), item.get("variant"))
        if key not in groups or item.get("passed") is not True:
            raise ValueError("failed or unknown trial; no summary for a partial series")
        groups[key].append(item["metrics"])
    result = {}
    for direction in DIRECTIONS:
        section = {}
        for variant in VARIANTS:
            metrics = groups[(direction, variant)]
            if len(metrics) != repeat:
                raise ValueError("unbalanced series")
            section[variant] = {name: spread([m[name] for m in metrics])
                                for name in ("mib_per_s", "server_cpu_ms_per_gib")}
        counted = section["patched-stats"]
        ratios = {}
        for baseline, label in (("patched-nostats", "patched_nostats"), ("stock-stats", "stock_stats")):
            ratios["cpu_counted_vs_" + label] = round(
                counted["server_cpu_ms_per_gib"]["median"] / section[baseline]["server_cpu_ms_per_gib"]["median"], 3)
            ratios["throughput_counted_vs_" + label] = round(
                counted["mib_per_s"]["median"] / section[baseline]["mib_per_s"]["median"], 3)
        section["ratios"] = ratios
        result[direction] = section
    return result
