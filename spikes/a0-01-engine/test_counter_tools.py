import unittest

from counter_tools import NAMES, alice_stable, parse_stats


def response(value="123"):
    return {"stat": [{"name": name, "value": value} for name in NAMES]}


class CounterTests(unittest.TestCase):
    def test_int64_json_strings_remain_exact_above_float_precision(self):
        for number in (2**53 + 1, 2**63 - 1):
            self.assertEqual(set(parse_stats(response(str(number))).values()), {number})
        self.assertEqual(set(parse_stats(response(0)).values()), {0})
        raw = response()
        for row in raw["stat"]:
            del row["value"]
        self.assertEqual(set(parse_stats(raw).values()), {0})

    def test_negative_float_boolean_and_overflow_are_rejected(self):
        for value in (-1, "-1", 2**63, str(2**63), 1.5, 1.0, True, "1e3", "+1", None):
            with self.subTest(value=value), self.assertRaises(ValueError):
                parse_stats(response(value))

    def test_missing_and_duplicate_counter_cannot_be_reported_as_zero(self):
        missing = response()
        missing["stat"].pop()
        duplicate = response()
        duplicate["stat"].append(duplicate["stat"][0])
        for raw in (missing, duplicate):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                parse_stats(raw)

    def test_unknown_counter_does_not_belong_to_the_measured_users(self):
        raw = response()
        raw["stat"][0]["name"] = "user>>>other>>>traffic>>>uplink"
        with self.assertRaises(ValueError):
            parse_stats(raw)

    def test_any_late_addition_or_reset_invalidates_quiescence(self):
        initial = parse_stats(response())
        changed = dict(initial)
        for amount in (-1, 1):
            changed["alice_uplink"] = initial["alice_uplink"] + amount
            self.assertFalse(alice_stable(initial, [initial, changed, initial]))
        changed = dict(initial, bob_downlink=1000)
        self.assertTrue(alice_stable(initial, [initial, changed]))
        self.assertFalse(alice_stable(initial, []))
