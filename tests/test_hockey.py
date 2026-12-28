"""Tests du support hockey : Pinnacle period 6 (1N2 temps reglementaire)."""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

import scanner   # noqa: E402


def _mk(period, mtype="moneyline", alt=False, prices=None, mid=99):
    return {"matchupId": mid, "type": mtype, "period": period,
            "isAlternate": alt, "prices": prices or []}


class TestHockeyPinnaclePeriod(unittest.TestCase):
    def test_sports_config_hockey_is_regulation_three_way(self):
        cfg = scanner.SPORTS["hockey"]
        self.assertTrue(cfg["draw"])
        self.assertEqual(cfg["period"], 6)
        self.assertEqual(cfg["markets"], ("1n2",))

    def test_extract_quote_uses_period_and_three_way(self):
        mk = [
            _mk(0, prices=[{"designation": "home", "price": -115},
                           {"designation": "away", "price": -108}]),
            _mk(6, prices=[{"designation": "home", "price": 140},
                           {"designation": "away", "price": 148},
                           {"designation": "draw", "price": 288}]),
            _mk(0, "total", prices=[{"designation": "over", "points": 5.5, "price": 110},
                                    {"designation": "under", "points": 5.5, "price": -130}]),
            _mk(6, "total", prices=[{"designation": "over", "points": 5.5, "price": 114},
                                    {"designation": "under", "points": 5.5, "price": -150}]),
            _mk(6, "spread", prices=[{"designation": "home", "points": -1.5, "price": 150},
                                     {"designation": "away", "points": 1.5, "price": -209}]),
            _mk(0, "spread", prices=[{"designation": "home", "points": -0.5, "price": 150},
                                     {"designation": "away", "points": 0.5, "price": -209}]),
        ]
        q1 = scanner._extract_quote(mk, "1", True, period=6)
        self.assertAlmostEqual(q1["odd"], 2.40, places=6)
        q0 = scanner._extract_quote(mk, "0", True, period=6)
        self.assertIsNotNone(q0)
        self.assertAlmostEqual(q0["odd"], 3.88, places=6)
        # en period 0, pas de nul : la ML 2 issues est ignoree pour un choix 3-way
        self.assertIsNone(scanner._extract_quote(mk, "0", True, period=0))
        q_ou = scanner._extract_quote(mk, "ou5.5over", True, period=6)
        self.assertAlmostEqual(q_ou["odd"], 2.14, places=6)
        q_ah = scanner._extract_quote(mk, "ah-1.5home", True, period=6)
        self.assertAlmostEqual(q_ah["odd"], 2.50, places=6)
        self.assertIsNone(scanner._extract_quote(mk, "ah-0.5home", True, period=6))

    def test_load_pinnacle_filters_period_6_and_devigs_three_way(self):
        matchups = [{
            "id": 77, "type": "matchup", "participants": [
                {"name": "Kiekko-Espoo", "alignment": "home"},
                {"name": "Tappara", "alignment": "away"}],
            "startTime": "2026-12-28T15:30:00Z",
            "league": {"name": "Finland - SM Liiga"},
        }]
        markets = [
            _mk(0, prices=[{"designation": "home", "price": -115},
                           {"designation": "away", "price": -108}], mid=77),
            _mk(6, prices=[{"designation": "home", "price": 140},
                           {"designation": "away", "price": 148},
                           {"designation": "draw", "price": 288}], mid=77),
            _mk(6, "total", alt=False,
                prices=[{"designation": "over", "points": 5.0, "price": -118},
                        {"designation": "under", "points": 5.0, "price": -104}], mid=77),
            _mk(6, "total", alt=True,
                prices=[{"designation": "over", "points": 5.5, "price": 114},
                        {"designation": "under", "points": 5.5, "price": -150}], mid=77),
            _mk(0, "total", alt=False,
                prices=[{"designation": "over", "points": 6.5, "price": -105},
                        {"designation": "under", "points": 6.5, "price": -105}], mid=77),
            _mk(6, "spread", alt=True,
                prices=[{"designation": "home", "points": -1.5, "price": 181},
                        {"designation": "away", "points": 1.5, "price": -257}], mid=77),
        ]
        with mock.patch.object(scanner, "pin_matchups", return_value=matchups), \
                mock.patch.object(scanner, "pin_markets", return_value=markets):
            games = scanner.load_pinnacle([(19, True, 6)])
        self.assertEqual(len(games), 1)
        g = games[0]
        self.assertEqual(set(g["probs"]), {"1", "0", "2"})
        self.assertAlmostEqual(g["pin_odds"]["1"], 2.40, places=6)
        self.assertAlmostEqual(g["pin_odds"]["0"], 3.88, places=6)
        self.assertAlmostEqual(g["pin_odds"]["2"], 2.48, places=6)
        self.assertAlmostEqual(sum(g["probs"].values()), 1.0, places=6)
        self.assertIn(5.5, g["ou"])           # demi-ligne period 6
        self.assertNotIn(5.0, g["ou"])        # ligne entiere ignoree (push)
        self.assertNotIn(6.5, g["ou"])        # ligne period 0 ignoree
        self.assertIn(-1.5, g["ah"])

    def test_get_closing_odds_hockey_asks_period_6(self):
        markets = [_mk(6, prices=[{"designation": "home", "price": 140},
                                  {"designation": "away", "price": 148},
                                  {"designation": "draw", "price": 288}])]
        with mock.patch.object(scanner, "pin_match_markets",
                               return_value=(markets, 1.0)) as pm:
            odd = scanner.get_closing_odds("hockey", "Kiekko-Espoo", "Tappara",
                                           0.0, "0", pin_id=77)
        self.assertIsNotNone(odd)
        self.assertGreater(odd, 1.0)
        args, kwargs = pm.call_args
        self.assertEqual(kwargs.get("draw"), True)
        self.assertEqual(kwargs.get("period"), 6)


if __name__ == "__main__":
    unittest.main()
