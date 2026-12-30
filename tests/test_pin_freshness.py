"""Fraicheur reelle des instantanes Pinnacle (max-age decroissant + Age CDN)."""
import os
import sys
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

import scanner  # noqa: E402


class _Resp:
    def __init__(self, headers):
        self.headers = headers


class TestPinAge(unittest.TestCase):
    def test_fresh_origin_response_is_zero(self):
        r = _Resp({"CF-Cache-Status": "MISS",
                   "Cache-Control": "public, max-age=905, must-revalidate"})
        self.assertAlmostEqual(scanner._pin_age_of(r), 0.0, places=3)

    def test_miss_can_still_be_stale_at_origin(self):
        # max-age=283 => instantane origine vieux de 905-283=622 s
        r = _Resp({"CF-Cache-Status": "MISS",
                   "Cache-Control": "public, max-age=283, must-revalidate"})
        self.assertAlmostEqual(scanner._pin_age_of(r), 622.0, places=3)

    def test_cdn_age_adds_to_origin_age(self):
        # max-age=752 (153 s cote origine) + Age CDN 680 s = 833 s
        r = _Resp({"CF-Cache-Status": "HIT", "Age": "680",
                   "Cache-Control": "public, max-age=752, must-revalidate"})
        self.assertAlmostEqual(scanner._pin_age_of(r), 833.0, places=3)

    def test_fresh_cdn_hit_on_fresh_snapshot(self):
        r = _Resp({"CF-Cache-Status": "HIT", "Age": "793",
                   "Cache-Control": "public, max-age=905, must-revalidate"})
        self.assertAlmostEqual(scanner._pin_age_of(r), 793.0, places=3)

    def test_fallback_without_max_age(self):
        r = _Resp({"CF-Cache-Status": "HIT", "Age": "12"})
        self.assertAlmostEqual(scanner._pin_age_of(r), 12.0, places=3)

    def test_hit_without_age_is_never_treated_as_fresh(self):
        r = _Resp({"CF-Cache-Status": "HIT",
                   "Cache-Control": "public, max-age=904, must-revalidate"})
        self.assertGreaterEqual(scanner._pin_age_of(r), float(scanner.PIN_TTL_S))


class TestPinScanCache(unittest.TestCase):
    def setUp(self):
        scanner.PIN_SCAN_CACHE.clear()
        scanner.PIN_SCAN_AGE.clear()

    def tearDown(self):
        scanner.PIN_SCAN_CACHE.clear()
        scanner.PIN_SCAN_AGE.clear()

    def test_cache_avoids_refetching_until_ttl_elapsed(self):
        calls = []

        def fake_get(path):
            calls.append(path)
            return ([{"x": 1}], 100.0)   # instantane deja vieux de 100 s

        with mock.patch.object(scanner, "pin_get", side_effect=fake_get):
            d1 = scanner._pin_cached("markets", 99, ["/upcoming", "/straight"])
            d2 = scanner._pin_cached("markets", 99, ["/upcoming", "/straight"])
        self.assertEqual(d1, d2)
        self.assertEqual(len(calls), 1)
        # age servi = 100 s + temps ecoule
        self.assertGreaterEqual(scanner.PIN_SCAN_AGE[("markets", 99)], 100.0)
        # apres expiration du TTL, on relit l'API
        scanner.PIN_SCAN_CACHE[("markets", 99)] = (d1, time.time() - 1000.0)
        with mock.patch.object(scanner, "pin_get", side_effect=fake_get):
            scanner._pin_cached("markets", 99, ["/upcoming", "/straight"])
        self.assertEqual(len(calls), 2)

    def test_fallback_to_straight_when_upcoming_empty(self):
        calls = []

        def fake_get(path):
            calls.append(path)
            if "upcoming" in path:
                return ([], 0.0)      # 204 / aucun evenement proche
            return ([{"x": 2}], 0.0)

        with mock.patch.object(scanner, "pin_get", side_effect=fake_get):
            d = scanner._pin_cached("markets", 98, ["/upcoming", "/straight"])
        self.assertEqual(d, [{"x": 2}])
        self.assertEqual(calls, ["/upcoming", "/straight"])

    def test_load_pinnacle_carries_snapshot_age(self):
        matchups = [{
            "id": 77, "type": "matchup", "participants": [
                {"name": "Aaa", "alignment": "home"},
                {"name": "Bbb", "alignment": "away"}],
            "startTime": "2026-12-30T18:00:00Z",
            "league": {"name": "L"},
        }]
        markets = [{
            "matchupId": 77, "type": "moneyline", "period": 0,
            "isAlternate": False,
            "prices": [{"designation": "home", "price": 120},
                       {"designation": "away", "price": 120}],
        }]
        scanner.PIN_SCAN_AGE[("markets", 4)] = 321.0
        with mock.patch.object(scanner, "pin_matchups", return_value=matchups), \
                mock.patch.object(scanner, "pin_markets", return_value=markets):
            games = scanner.load_pinnacle([(4, False, 0)])
        self.assertEqual(len(games), 1)
        self.assertAlmostEqual(games[0]["pin_age"], 321.0, places=1)
        self.assertAlmostEqual(games[0]["pin_snap_ts"], time.time() - 321.0, delta=2.0)


if __name__ == "__main__":
    unittest.main()
