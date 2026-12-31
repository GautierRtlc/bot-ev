"""Tests du parseur O/U+AH Unibet (serverApp-state et page)."""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

import books       # noqa: E402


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

    def test_period_markets_do_not_override_full_match_lines(self):
        import json
        state = {"EventsDetail": {"events": [{
            "parsedStart": "2026-12-30T16:30:00.000Z",
            "groupedMarkets": [{"markets": [
                {"description": "Plus / Moins 5.5 But(s)", "period": "Temps Réglementaire",
                 "outcomes": [
                     {"description": "Plus 5,5", "price": "1,70", "hidden": False, "suspended": False},
                     {"description": "Moins 5,5", "price": "1,70", "hidden": False, "suspended": False}]},
                {"description": "Face à Face Handicap Buts [-0,5]", "period": "Temps Réglementaire",
                 "outcomes": [
                     {"description": "SaiPa [-0,5]", "price": "1,70", "hidden": False, "suspended": False},
                     {"description": "Lukko [+0,5]", "price": "1,70", "hidden": False, "suspended": False}]},
                # 3e tiers-temps : memes descriptions, cotes differentes -> ne doit
                # jamais ecraser la ligne match complet.
                {"description": "Plus / Moins 5.5 But(s)", "period": "3ème Tiers-Temps",
                 "outcomes": [
                     {"description": "Plus 5,5", "price": "1,40", "hidden": False, "suspended": False},
                     {"description": "Moins 5,5", "price": "2,20", "hidden": False, "suspended": False}]},
                {"description": "Face à Face Handicap Buts [-0,5]", "period": "3ème Tiers-Temps",
                 "outcomes": [
                     {"description": "SaiPa [-0,5]", "price": "2,00", "hidden": False, "suspended": False},
                     {"description": "Lukko [+0,5]", "price": "1,50", "hidden": False, "suspended": False}]},
                # Prolongations incluses = match complet (basket / foot-us)
                {"description": "Plus / Moins 215.5 Points", "period": "Prolongations incluses",
                 "outcomes": [
                     {"description": "Plus 215,5", "price": "1,90", "hidden": False, "suspended": False},
                     {"description": "Moins 215,5", "price": "1,80", "hidden": False, "suspended": False}]},
            ]}]
        }]}}
        html_doc = f'<script id="serverApp-state">{json.dumps(state)}</script>'
        ou, ah, ts = books._unibet_parse_match_markets(html_doc)
        self.assertEqual(ou, {5.5: {"over": 1.70, "under": 1.70},
                              215.5: {"over": 1.90, "under": 1.80}})
        self.assertEqual(ah, {-0.5: {"home": 1.70, "away": 1.70}})
        self.assertIsNotNone(ts)

    def test_unibet_parse_page_no_bleed_and_rejects_handicap(self):
        html_doc = (
            '<a href="/paris-basketball/france/d1-france-h/100/paris-vs-saint-quentin">'
            'À 18h30 <span class="psel-outcome__label">Saint Quentin</span>'
            '<span class="psel-outcome__data">6,20</span>'
            '</a>'
            '<a href="/paris-basketball/usa/nba/200/atl-hawks-vs-cha-hornets">'
            'À 21h30 <span class="psel-outcome__label">ATL Hawks</span>'
            '<span class="psel-outcome__data">1,44</span>'
            '<span class="psel-outcome__label">CHA Hornets</span>'
            '<span class="psel-outcome__data">2,65</span>'
            '</a>'
            '<a href="/paris-basketball/usa/nba/300/lakers-vs-celtics">'
            '<span class="psel-outcome__label">Lakers [-8,5]</span>'
            '<span class="psel-outcome__data">1,85</span>'
            '<span class="psel-outcome__label">Celtics [+8,5]</span>'
            '<span class="psel-outcome__data">1,85</span>'
            '</a>'
            '<a href="/paris-basketball/cotes-boostees/nba/400/okc-vs-den">'
            '<span class="psel-outcome__label">OKC</span>'
            '<span class="psel-outcome__data">1,50</span>'
            '<span class="psel-outcome__label">DEN</span>'
            '<span class="psel-outcome__data">2,40</span>'
            '</a>'
        )
        res = books._unibet_parse_page(html_doc, "paris-basketball", draw_expected=False)
        self.assertNotIn(100, res)
        self.assertNotIn(300, res)
        self.assertNotIn(400, res)
        self.assertIn(200, res)
        self.assertEqual(res[200]["markets"]["main"], {"1": 1.44, "2": 2.65})


if __name__ == "__main__":
    unittest.main()
