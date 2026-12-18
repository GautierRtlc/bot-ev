"""Tests unitaires de Polymarket Gamma API et du parseur O/U+AH Unibet."""
import os
import sys
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

import books       # noqa: E402
import polymarket  # noqa: E402


class TestPolymarket(unittest.TestCase):
    def test_parse_two_way_moneyline_and_totals(self):
        ev = {
            "id": "1", "home": "Bucks", "away": "Grizzlies",
            "nhome": "bucks", "naway": "grizzlies",
            "fhome": "bucks", "faway": "grizzlies",
            "start_ts": time.time() + 3600,
            "markets": [
                {"sportsMarketType": "moneyline", "question": "Bucks vs. Grizzlies",
                 "outcomes": '["Bucks", "Grizzlies"]', "outcomePrices": '["0.22", "0.78"]',
                 "liquidity": "50000", "spread": 0.02},
                {"sportsMarketType": "totals", "question": "Bucks vs. Grizzlies: O/U 227.5",
                 "outcomes": '["Over", "Under"]', "outcomePrices": '["0.52", "0.48"]',
                 "liquidity": "12000", "spread": 0.02},
                {"sportsMarketType": "spreads", "question": "Spread: Grizzlies (-4.5)",
                 "outcomes": '["Grizzlies", "Bucks"]', "outcomePrices": '["0.55", "0.45"]',
                 "liquidity": "8000", "spread": 0.03},
            ],
        }
        q1 = polymarket.parse_event_quote(ev, "basket", "1")
        self.assertAlmostEqual(q1["p"], 0.22, places=3)
        qou = polymarket.parse_event_quote(ev, "basket", "ou227.5over")
        self.assertAlmostEqual(qou["p"], 0.52, places=3)
        # Grizzlies -4.5 <=> Bucks (home) +4.5
        qah = polymarket.parse_event_quote(ev, "basket", "ah4.5home")
        self.assertAlmostEqual(qah["p"], 0.45, places=3)

    def test_rejects_illiquid_or_wide_spread(self):
        ev = {
            "id": "2", "home": "A", "away": "B",
            "nhome": "a", "naway": "b", "fhome": "a", "faway": "b",
            "markets": [
                {"sportsMarketType": "moneyline", "question": "A vs. B",
                 "outcomes": '["A", "B"]', "outcomePrices": '["0.5", "0.5"]',
                 "liquidity": "200", "spread": 0.01},
            ],
        }
        self.assertIsNone(polymarket.parse_event_quote(ev, "basket", "1"))


class TestUnibetJsonParser(unittest.TestCase):
    def test_parses_ou_and_ah_from_server_app_state(self):
        import json
        state = {"EventsDetail": {"events": [{
            "parsedStart": "2026-12-12T15:00:00.000Z",
            "groupedMarkets": [
                {"markets": [
                    {"description": "Plus / Moins 2.5 But(s)", "period": "90 Mins",
                     "outcomes": [{"description": "Plus 2,5", "price": "1,95", "hidden": False, "suspended": False},
                                  {"description": "Moins 2,5", "price": "1,65", "hidden": False, "suspended": False}]},
                    {"description": "Face à Face Handicap [-0,5]", "period": "90 Mins",
                     "outcomes": [{"description": "Team A [-0,5]", "price": "2,10", "hidden": False, "suspended": False},
                                  {"description": "Team B [+0,5]", "price": "1,55", "hidden": False, "suspended": False}]},
                    {"description": "Plus / Moins 1.5 But(s)", "period": "1ère Mi-temps",
                     "outcomes": [{"description": "Plus 1,5", "price": "2,50", "hidden": False, "suspended": False},
                                  {"description": "Moins 1,5", "price": "1,35", "hidden": False, "suspended": False}]},
                ]}
            ],
        }]}}
        html_doc = f'<script id="serverApp-state">{json.dumps(state)}</script>'
        ou, ah, ts = books._unibet_parse_match_markets(html_doc)
        self.assertEqual(ou, {2.5: {"over": 1.95, "under": 1.65}})
        self.assertEqual(ah, {-0.5: {"home": 2.10, "away": 1.55}})
        self.assertIsNotNone(ts)


if __name__ == "__main__":
    unittest.main()
