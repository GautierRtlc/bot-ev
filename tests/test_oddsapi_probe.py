"""Tests hors reseau du sondage The Odds API (tools/oddsapi_probe.py)."""
import importlib.util
import os
import unittest

_PATH = os.path.join(os.path.dirname(__file__), "..", "tools", "oddsapi_probe.py")
_spec = importlib.util.spec_from_file_location("oddsapi_probe", _PATH)
probe = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(probe)

NOW = 1_800_000_000.0


class TestOddsApiProbe(unittest.TestCase):
    def test_credit_cost(self):
        # 1 appel avec 5 books (<=10) = 1 groupe region
        self.assertEqual(probe.credit_cost(["h2h", "spreads", "totals"],
                                           list(probe.DEFAULT_BOOKS)), 3)
        self.assertEqual(probe.credit_cost(["h2h"], ["winamax_fr"]), 1)
        self.assertEqual(probe.credit_cost(["h2h"], [f"b{i}" for i in range(11)]), 2)
        self.assertEqual(probe.credit_cost([], ["winamax_fr"]), 0)

    def test_parse_payload_coverage_and_freshness(self):
        payload = [
            {
                "id": "e1", "sport_key": "soccer_france_ligue_one",
                "commence_time": NOW - 600,
                "home_team": "A", "away_team": "B",
                "bookmakers": [
                    {"key": "winamax_fr", "last_update": NOW - 30,
                     "markets": [{"key": "h2h", "outcomes": []}]},
                    {"key": "pinnacle", "last_update": NOW - 5,
                     "markets": [{"key": "h2h", "outcomes": []},
                                 {"key": "totals", "last_update": NOW - 60,
                                  "outcomes": []}]},
                    {"key": "pmu_fr", "last_update": NOW - 20, "link": "https://pmu/x",
                     "markets": [{"key": "h2h", "outcomes": []}]},
                ],
            },
            {
                "id": "e2", "sport_key": "soccer_france_ligue_one",
                "commence_time": NOW + 3600,
                "home_team": "C", "away_team": "D",
                "bookmakers": [
                    {"key": "unibet_fr", "last_update": "2027-01-15T08:00:00Z",
                     "markets": [{"key": "h2h", "outcomes": []},
                                 {"key": "spreads", "outcomes": []}]},
                ],
            },
        ]
        s = probe.parse_odds_payload("soccer_france_ligue_one", payload, now=NOW)
        self.assertEqual(s["events"], 2)
        self.assertEqual(s["events_with_fr"], 2)
        self.assertEqual(s["events_with_pinnacle"], 1)
        self.assertEqual(s["events_with_links"], 1)
        self.assertEqual(s["live_events"], 1)
        self.assertEqual(s["market_rows"], {"h2h": 4, "spreads": 1, "totals": 1})
        self.assertEqual(s["books"]["winamax_fr"]["events"], 1)
        self.assertEqual(s["books"]["winamax_fr"]["age_median_s"], 30.0)
        self.assertEqual(s["books"]["pinnacle"]["markets"], {"h2h": 1, "totals": 1})
        # l'age le plus frais entre last_update book et marche est retenu
        self.assertEqual(s["books"]["pinnacle"]["age_median_s"], 5.0)
        self.assertEqual(s["books"]["unibet_fr"]["markets"], {"h2h": 1, "spreads": 1})

    def test_int_header(self):
        self.assertEqual(probe._int_header({"x-requests-remaining": "493"}, "x-requests-remaining"), 493)
        self.assertEqual(probe._int_header({"x-requests-remaining": "12.0"}, "x-requests-remaining"), 12)
        self.assertIsNone(probe._int_header({}, "x-requests-remaining"))
        self.assertIsNone(probe._int_header({"x-requests-remaining": "n/a"}, "x-requests-remaining"))

    def test_filter_active_sports(self):
        sports = [
            {"key": "soccer_a", "group": "Soccer", "active": True, "has_outrights": False},
            {"key": "soccer_b", "group": "Soccer", "active": False, "has_outrights": False},
            {"key": "golf_x", "group": "Golf", "active": True, "has_outrights": True},
            {"key": "mma_x", "group": "Mixed Martial Arts", "active": True, "has_outrights": False},
        ]
        out = probe.filter_active_sports(sports)
        self.assertEqual(out, {"Mixed Martial Arts": ["mma_x"], "Soccer": ["soccer_a"]})


if __name__ == "__main__":
    unittest.main()
