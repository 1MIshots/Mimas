import copy
import unittest

from readv_cost_tools import (VARIANTS, copy_path_ok, counters_cover, process_cpu_ticks, summarize,
                              trial_metrics, trial_order, with_user_stats)

GIB = 1024 ** 3


def stat_line(comm="xray", utime=150, stime=50):
    # Fields after comm: state ppid pgrp session tty tpgid flags minflt cminflt majflt cmajflt utime stime ...
    rest = ["S", "1", "1", "1", "0", "-1", "4194560", "10", "0", "0", "0", str(utime), str(stime),
            "0", "0", "20", "0", "9", "0", "100"]
    return f"1234 ({comm}) " + " ".join(rest) + "\n"


def trial(variant, direction, mib_per_s, cpu_ms_per_gib, passed=True):
    return dict(variant=variant, direction=direction, passed=passed,
                metrics=dict(mib_per_s=mib_per_s, server_cpu_ms_per_gib=cpu_ms_per_gib))


class ProcStatTests(unittest.TestCase):
    def test_utime_plus_stime_after_the_last_parenthesis(self):
        self.assertEqual(process_cpu_ticks(stat_line()), 200)
        # comm may contain spaces and parentheses; only the last ')' ends it.
        self.assertEqual(process_cpu_ticks(stat_line("x ) (y", utime=7, stime=3)), 10)

    def test_malformed_or_negative_stat_is_rejected(self):
        for text in ("", "1234 xray S 1", stat_line(utime=-1), stat_line(stime="1.5"),
                     "1234 (xray) S 1 2"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                process_cpu_ticks(text)


class CopyPathTests(unittest.TestCase):
    def test_counted_path_requires_counted_markers_and_no_splice(self):
        self.assertTrue(copy_path_ok("counted", counted=2, splice=0))
        self.assertFalse(copy_path_ok("counted", counted=2, splice=1))
        self.assertFalse(copy_path_ok("counted", counted=0, splice=0))

    def test_splice_path_requires_splice_markers_and_no_counted(self):
        self.assertTrue(copy_path_ok("splice", counted=0, splice=2))
        self.assertFalse(copy_path_ok("splice", counted=1, splice=2))
        self.assertFalse(copy_path_ok("splice", counted=0, splice=0))

    def test_unknown_path_and_non_integer_markers_are_rejected(self):
        for arguments in (("other", 1, 0), ("counted", 1.0, 0), ("splice", 0, True), ("counted", -1, 0)):
            with self.subTest(arguments=arguments), self.assertRaises(ValueError):
                copy_path_ok(arguments[0], counted=arguments[1], splice=arguments[2])

    def test_variants_compare_the_counted_path_with_both_splice_baselines(self):
        self.assertEqual({name: v["expected_path"] for name, v in VARIANTS.items()},
                         {"patched-stats": "counted", "patched-nostats": "splice", "stock-stats": "splice"})
        self.assertEqual({name: v["user_stats"] for name, v in VARIANTS.items()},
                         {"patched-stats": True, "patched-nostats": False, "stock-stats": True})


class ConfigTests(unittest.TestCase):
    BASE = {"api": {"tag": "api", "services": ["HandlerService"]}, "inbounds": [], "outbounds": []}

    def test_enabled_stats_add_service_and_user_policy_without_mutating_input(self):
        base = copy.deepcopy(self.BASE)
        enabled = with_user_stats(base, True)
        self.assertEqual(base, self.BASE)
        self.assertEqual(enabled["api"]["services"], ["HandlerService", "StatsService"])
        self.assertEqual(enabled["stats"], {})
        self.assertEqual(enabled["policy"]["levels"]["0"], {"statsUserUplink": True, "statsUserDownlink": True})
        self.assertEqual(with_user_stats(enabled, True), enabled)

    def test_disabled_stats_remove_every_user_counter_source(self):
        disabled = with_user_stats(with_user_stats(self.BASE, True), False)
        self.assertNotIn("stats", disabled)
        self.assertNotIn("policy", disabled)
        self.assertEqual(disabled["api"]["services"], ["HandlerService"])


class MetricTests(unittest.TestCase):
    def test_throughput_and_cpu_per_gib(self):
        metrics = trial_metrics(expected_bytes=GIB, moved_bytes=GIB, wall_seconds=2.0, cpu_ticks=150, clk_tck=100)
        self.assertEqual(metrics["mib_per_s"], 512.0)
        self.assertEqual(metrics["server_cpu_ms_per_gib"], 1500.0)

    def test_partial_transfer_or_invalid_time_is_not_a_measurement(self):
        for arguments in (dict(moved_bytes=GIB - 1), dict(wall_seconds=0), dict(cpu_ticks=-1),
                          dict(clk_tck=0), dict(moved_bytes=True)):
            values = dict(expected_bytes=GIB, moved_bytes=GIB, wall_seconds=1.0, cpu_ticks=1, clk_tck=100)
            values.update(arguments)
            with self.subTest(arguments=arguments), self.assertRaises(ValueError):
                trial_metrics(**values)

    def test_counters_must_cover_the_payload_or_be_absent(self):
        self.assertTrue(counters_cover(True, 1000, 1000))
        self.assertTrue(counters_cover(True, 1000, 1200))
        self.assertFalse(counters_cover(True, 1000, 999))
        self.assertFalse(counters_cover(True, 1000, None))
        self.assertTrue(counters_cover(False, 1000, None))
        self.assertFalse(counters_cover(False, 1000, 0))


class OrderTests(unittest.TestCase):
    def test_each_repetition_runs_every_variant_and_positions_rotate(self):
        order = trial_order(3)
        self.assertEqual(len(order), 9)
        for repetition in range(3):
            self.assertEqual(sorted(v for r, v in order if r == repetition), sorted(VARIANTS))
        first = [order[r * 3][1] for r in range(3)]
        self.assertEqual(sorted(first), sorted(VARIANTS))

    def test_repeat_must_be_positive(self):
        with self.assertRaises(ValueError):
            trial_order(0)


class SummaryTests(unittest.TestCase):
    def complete(self):
        trials = []
        for direction in ("download", "upload"):
            for value in (100.0, 200.0, 300.0):
                trials.append(trial("patched-stats", direction, value, 2 * value))
                trials.append(trial("patched-nostats", direction, 2 * value, value))
                trials.append(trial("stock-stats", direction, 4 * value, value / 2))
        return trials

    def test_medians_and_ratios_against_both_baselines(self):
        result = summarize(self.complete(), repeat=3)
        download = result["download"]
        self.assertEqual(download["patched-stats"]["mib_per_s"], dict(n=3, min=100.0, median=200.0, max=300.0))
        self.assertEqual(download["patched-stats"]["server_cpu_ms_per_gib"]["median"], 400.0)
        self.assertEqual(download["ratios"]["cpu_counted_vs_patched_nostats"], 2.0)
        self.assertEqual(download["ratios"]["cpu_counted_vs_stock_stats"], 4.0)
        self.assertEqual(download["ratios"]["throughput_counted_vs_patched_nostats"], 0.5)
        self.assertEqual(download["ratios"]["throughput_counted_vs_stock_stats"], 0.25)

    def test_incomplete_or_failed_series_has_no_summary(self):
        incomplete = self.complete()[:-1]
        failed = self.complete()
        failed[0]["passed"] = False
        extra = self.complete() + [trial("patched-stats", "download", 1.0, 1.0)]
        unknown = self.complete()
        unknown[0]["variant"] = "other"
        for trials in (incomplete, failed, extra, unknown, []):
            with self.subTest(size=len(trials)), self.assertRaises(ValueError):
                summarize(trials, repeat=3)


if __name__ == "__main__":
    unittest.main()
