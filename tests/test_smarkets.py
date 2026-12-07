"""Tests unitaires du client Smarkets Exchange (sans appels reseau)."""
import os
import sys
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

import smarkets  # noqa: E402


class TestSmarketsQuote(unittest.TestCase):
    def test_parse_market_quote_normalizes_and_computes_spread(self):
        quotes = {
            "1": {"bids": [{"price": 4900}], "offers": [{"price": 5100}]},
            "2": {"bids": [{"price": 4900}], "offers": [{"price": 5100}]},
        }
        q = smarkets.parse_market_quote(quotes, "1", ["1", "2"])
        self.assertIsNotNone(q)
        self.assertAlmostEqual(q["p"], 0.5, places=4)
        self.assertAlmostEqual(q["fair"], 2.0, places=3)
        self.assertAlmostEqual(q["spread"], 0.02, places=4)
        self.assertAlmostEqual(q["back_odd"], 1 / 0.51, places=2)
        self.assertAlmostEqual(q["lay_odd"], 1 / 0.49, places=2)

    def test_one_sided_book_returns_none(self):
        quotes = {"1": {"bids": [], "offers": [{"price": 5000}]}}
        self.assertIsNone(smarkets.parse_market_quote(quotes, "1", ["1"]))


class TestSmarketsMatching(unittest.TestCase):
    def test_find_event_handles_at_format_and_tiers(self):
        ts = time.time() + 3600
        events = [
            {"id": "10", "home": "Denver Broncos", "away": "Buffalo Bills",
             "nhome": "denver broncos", "naway": "buffalo bills",
             "fhome": "denver broncos", "faway": "buffalo bills",
             "tier_h": "", "tier_a": "", "start_ts": ts},
            {"id": "11", "home": "Lyon U19", "away": "Paris FC U19",
             "nhome": "lyon u19", "naway": "paris u19",
             "fhome": "lyon u19", "faway": "paris u19",
             "tier_h": "youth", "tier_a": "youth", "start_ts": ts},
        ]
        ev = smarkets.find_event("foot-us", "Denver Broncos", "Buffalo Bills", ts, events=events)
        self.assertEqual(ev["id"], "10")
        # Echelon different -> pas de match
        self.assertIsNone(smarkets.find_event("foot", "Lyon", "Paris FC", ts, events=events))

    def test_parse_event_teams_at_and_vs(self):
        self.assertEqual(smarkets._parse_event_teams("Arsenal vs Chelsea"), ("Arsenal", "Chelsea"))
        self.assertEqual(smarkets._parse_event_teams("Bills at Broncos"), ("Broncos", "Bills"))

    def test_get_quote_ah_and_ou(self):
        ts = 1796500000.0
        with mock.patch.object(smarkets, "find_event", return_value={
            "id": "e1", "home": "Abha", "away": "Al-Kholood",
            "nhome": "abha", "naway": "kholood", "fhome": "abha", "faway": "kholood",
            "tier_h": "", "tier_a": "", "start_ts": ts,
        }), mock.patch.object(smarkets, "_load_markets", return_value=[
            {"id": "m_ou", "market_type": {"name": "OVER_UNDER"}, "name": "Over/under 2.5"},
            {"id": "m_ah", "market_type": {"name": "ASIAN_HANDICAP"}, "name": "Asian Handicap Abha +0.5 / Al-Kholood -0.5"},
        ]), mock.patch.object(smarkets, "_load_contracts", side_effect=lambda mid: (
            [{"id": "c1", "name": "Over 2.5 goals", "contract_type": {"name": "OVER"}},
             {"id": "c2", "name": "Under 2.5 goals", "contract_type": {"name": "UNDER"}}]
            if mid == "m_ou" else
            [{"id": "c3", "name": "Abha +0.5", "contract_type": {"name": "HOME"}},
             {"id": "c4", "name": "Al-Kholood -0.5", "contract_type": {"name": "AWAY"}}]
        )), mock.patch.object(smarkets, "_get", return_value={
            "c1": {"bids": [{"price": 5300}], "offers": [{"price": 5500}]},
            "c2": {"bids": [{"price": 4500}], "offers": [{"price": 4700}]},
            "c3": {"bids": [{"price": 6000}], "offers": [{"price": 6200}]},
            "c4": {"bids": [{"price": 3800}], "offers": [{"price": 4000}]},
        }):
            q_ou = smarkets.get_quote("foot", "Abha", "Al-Kholood", ts, "ou2.5over")
            q_ah = smarkets.get_quote("foot", "Abha", "Al-Kholood", ts, "ah0.5home")
            self.assertAlmostEqual(q_ou["p"], 0.54, places=3)
            self.assertAlmostEqual(q_ah["p"], 0.61, places=3)


if __name__ == "__main__":
    unittest.main()
