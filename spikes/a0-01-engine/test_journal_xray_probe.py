import unittest

from journal_xray_probe import last_cumulative


def record(seq, epoch, user, up, down):
    return {"seq": seq, "counter_epoch": epoch, "user": user, "cum_up": up, "cum_down": down}


class LastCumulativeTests(unittest.TestCase):
    def test_highest_sequence_wins_per_epoch_and_user(self):
        records = [record(3, 1, "alice", 30, 300), record(1, 1, "alice", 10, 100),
                   record(2, 2, "alice", 5, 50), record(4, 1, "bob", 1, 2)]
        self.assertEqual(last_cumulative(records), {(1, "alice"): (30, 300), (2, "alice"): (5, 50),
                                                    (1, "bob"): (1, 2)})

    def test_empty_ledger_has_no_counters(self):
        self.assertEqual(last_cumulative([]), {})


if __name__ == "__main__":
    unittest.main()
