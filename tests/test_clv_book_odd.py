"""Cote book a la cloture reprise du snapshot moteur (aucune lecture reseau)."""
import os
import sys
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

import engine  # noqa: E402


def _eng():
    e = engine.Engine.__new__(engine.Engine)
    e._last_snaps = {}
    e._last_snaps_ts = {}
    return e


def _entry(start, markets):
    return {"home": "Paris SG", "away": "Marseille", "nhome": "paris sg",
            "naway": "marseille", "start_ts": start, "markets": markets}


class TestLastBookOdd(unittest.TestCase):
    def setUp(self):
        self.now = time.time()
        self.start = self.now + 300
        e = self.e = _eng()
        e._last_snaps = {"foot": {"Winamax": {
            "k": _entry(self.start, {
                "main": {"1": 2.05, "0": 3.4, "2": 3.6},
                "ou": {2.5: {"over": 1.95, "under": 1.85}},
                "ah": {-0.5: {"home": 1.9, "away": 1.95}},
            }),
        }}}
        e._last_snaps_ts = {"foot": self.now}

    def test_reads_main_ou_and_ah_from_snapshot(self):
        args = ("Winamax", "foot", "Paris SG", "Marseille", self.start)
        self.assertEqual(self.e.last_book_odd(*args, "1"), 2.05)
        self.assertEqual(self.e.last_book_odd(*args, "ou2.5over"), 1.95)
        self.assertEqual(self.e.last_book_odd(*args, "ou2.5under"), 1.85)
        self.assertEqual(self.e.last_book_odd(*args, "ah-0.5home"), 1.9)
        self.assertEqual(self.e.last_book_odd(*args, "ah-0.5away"), 1.95)
        self.assertIsNone(self.e.last_book_odd(*args, "ou3.5over"))

    def test_rejects_unknown_match_or_wrong_time_or_book(self):
        self.assertIsNone(self.e.last_book_odd(
            "Winamax", "foot", "Lyon", "Lille", self.start, "1"))
        self.assertIsNone(self.e.last_book_odd(
            "Winamax", "foot", "Paris SG", "Marseille", self.start + 7200, "1"))
        self.assertIsNone(self.e.last_book_odd(
            "PMU", "foot", "Paris SG", "Marseille", self.start, "1"))

    def test_stale_snapshot_is_ignored(self):
        self.e._last_snaps_ts["foot"] = self.now - 3600
        self.assertIsNone(self.e.last_book_odd(
            "Winamax", "foot", "Paris SG", "Marseille", self.start, "1"))


if __name__ == "__main__":
    unittest.main()
