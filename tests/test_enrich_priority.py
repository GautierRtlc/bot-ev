"""Priorisation des enrichissements O/U-AH : proches d'abord, lointains plafonnes."""
import os
import sys
import time
import unittest
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

import books       # noqa: E402


class TestEnrichSelection(unittest.TestCase):
    def test_near_first_and_far_capped_within_max(self):
        now = 1_000_000.0
        items = [(now + 10 * 3600 + i, f"far{i}") for i in range(10)]
        items += [(now + 3600 + i, f"near{i}") for i in range(3)]
        got = books._select_enrich(items, now, max_n=20)
        # max_n=20 -> far cap 5 ; les 3 proches passent avant les lointains
        self.assertEqual([k for _, k in got[:3]], ["near0", "near1", "near2"])
        self.assertEqual(len(got), 3 + 5)
        self.assertEqual(got[3], (now + 10 * 3600, "far0"))

    def test_far_starved_when_near_fills_cap(self):
        now = 1_000_000.0
        items = [(now + 3600 + i, f"near{i}") for i in range(10)]
        items += [(now + 10 * 3600, "far")]
        got = books._select_enrich(items, now, max_n=10)
        self.assertEqual(len(got), 10)
        self.assertTrue(all(k.startswith("near") for _, k in got))

    def test_far_ttl_is_longer_and_unknown_start_is_far(self):
        now = 1_000_000.0
        self.assertEqual(books._enrich_ttl(now + 1800, now, 60), 60)
        self.assertEqual(books._enrich_ttl(now + 8 * 3600, now, 60),
                         books.ENRICH_FAR_TTL)
        self.assertEqual(books._enrich_ttl(None, now, 60), books.ENRICH_FAR_TTL)
        self.assertTrue(books._enrich_is_far(None, now))

    def test_winamax_read_prioritizes_near_and_keeps_far_cache(self):
        now = time.time()
        far_old = now + 20 * 3600
        near_stale = now + 3600
        far_new = now + 30 * 3600
        state = {"matches": {}, "bets": {}, "odds": {}}
        rows = {1: near_stale, 2: far_old, 3: far_new}
        for mid, st in rows.items():
            bid = mid * 10
            state["matches"][str(mid)] = {
                "title": f"Dom{mid} - Ext{mid}", "mainBetId": bid,
                "matchStart": st,
            }
            state["bets"][str(bid)] = {"outcomes": [1, 2, 3]}
            state["odds"].update({"1": 2.0, "2": 3.5, "3": 4.0})
        # far_old a un cache de 100 s : frais pour un lointain (300 s), perime pour un proche
        books._wina_match_cache[2] = {"ts": now - 100, "ou": {2.5: {"over": 2.0, "under": 1.8}},
                                      "ah": {}}
        books._wina_match_cache.pop(1, None)
        books._wina_match_cache.pop(3, None)
        fetched = []

        def fake_enrich(mid, force=False):
            fetched.append(mid)
            return {}, {}

        fake_cr = SimpleNamespace(get=lambda *a, **k: SimpleNamespace(status_code=200, text="x"))
        with mock.patch.object(books, "cr", fake_cr), \
                mock.patch.object(books, "_extract_preloaded", return_value=state), \
                mock.patch.object(books, "_wina_enrich_match", side_effect=fake_enrich), \
                mock.patch.object(books, "WINA_ENRICH_MAX", 2):
            snap = books.read_winamax("foot", force=True)
        expected_ou = {2.5: {"over": 2.0, "under": 1.8}}
        try:
            self.assertEqual(sorted(fetched), [1, 3])
            self.assertIn(2.5, snap[2]["markets"]["ou"])
            self.assertNotIn("ou", snap[1]["markets"])
        finally:
            for mid in rows:
                books._wina_match_cache.pop(mid, None)
            books._wina_cache.pop("foot", None)


if __name__ == "__main__":
    unittest.main()
