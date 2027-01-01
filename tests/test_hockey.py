"""Tests du support hockey : Pinnacle period 6 (1N2 temps reglementaire),
lecteurs ANJ, alias et reglement sur le temps reglementaire."""
import os
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
os.environ.setdefault("DB_PATH", os.path.join(tempfile.mkdtemp(), "t.db"))

import books     # noqa: E402
import engine    # noqa: E402
import scanner   # noqa: E402
import settle    # noqa: E402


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


class TestHockeyReaders(unittest.TestCase):
    def test_winamax_hockey_rejects_ot_inclusive_totals_and_handicap(self):
        self.assertEqual(books.WINA_SPORT_IDS.get("hockey"), 4)
        ot_incl = " (prolongations et tirs au but éventuels inclus)."
        state = {
            "bets": {
                # Nombre de buts Winamax hockey : prolongations incluses -> rejete
                "1": {"template": "OverUnder", "betTypeName": "Nombre de buts",
                      "betTypeHelp": "Pariez sur le nombre de buts dans le match" + ot_incl,
                      "specialBetValue": "total=4.5", "outcomes": [1, 2]},
                # marche explicitement temps reglementaire -> accepte
                "11": {"template": "OverUnder", "betTypeName": "Nombre de buts",
                       "betTypeHelp": "Hors prolongations et tirs au but éventuels",
                       "specialBetValue": "total=5.5", "outcomes": [11, 12]},
                # total d'une equipe : doit etre ignore
                "2": {"template": "OverUnder", "betTypeName": "Nombre de buts de K-Espoo",
                      "betTypeHelp": "Hors prolongations et tirs au but éventuels",
                      "specialBetValue": "total=2.5", "outcomes": [3, 4]},
                # total d'un tiers-temps : doit etre ignore
                "3": {"template": "OverUnder", "betTypeName": "1er tiers-temps - Nombre de buts",
                      "betTypeHelp": "", "specialBetValue": "periodnr=1|total=1.5",
                      "outcomes": [5, 6]},
                # Ecart de buts Winamax hockey : prolongations incluses -> rejete
                "4": {"template": "asian_handicap", "betTypeName": "Écart de buts",
                      "betTypeHelp": "Pariez sur l'écart de buts entre les deux équipes"
                                     " à la fin du match" + ot_incl,
                      "specialBetValue": "hcp=-1.5", "outcomes": [7, 8]},
                # handicap temps reglementaire -> accepte
                "14": {"template": "asian_handicap", "betTypeName": "Écart de buts",
                       "betTypeHelp": "Hors prolongations et tirs au but éventuels",
                       "specialBetValue": "hcp=-2.5", "outcomes": [17, 18]},
                # handicap d'un tiers-temps : doit etre ignore
                "5": {"template": "asian_handicap",
                      "betTypeName": "1er tiers-temps - Écart de buts (handicap)",
                      "betTypeHelp": "", "specialBetValue": "periodnr=1|hcp=0.5",
                      "outcomes": [9, 10]},
            },
            "outcomes": {
                "1": {"code": "over"}, "2": {"code": "under"},
                "3": {"code": "over"}, "4": {"code": "under"},
                "5": {"code": "over"}, "6": {"code": "under"},
                "7": {"code": "yes"}, "8": {"code": "no"},
                "9": {"code": "yes"}, "10": {"code": "no"},
                "11": {"code": "over"}, "12": {"code": "under"},
                "17": {"code": "yes"}, "18": {"code": "no"},
            },
            "odds": {"1": "1.38", "2": "2.40", "3": "1.80", "4": "1.90",
                     "5": "1.70", "6": "2.00", "7": "2.65", "8": "1.32",
                     "9": "1.90", "10": "1.80", "11": "2.05", "12": "1.50",
                     "17": "3.00", "18": "1.26"},
        }
        ou, ah = books._wina_parse_match_markets(state, "hockey")
        self.assertEqual(ou, {5.5: {"over": 2.05, "under": 1.50}})
        self.assertEqual(ah, {-2.5: {"home": 3.00, "away": 1.26}})
        # les autres sports ne sont pas filtres par ce garde-fou hockey
        ou_f, ah_f = books._wina_parse_match_markets(state, "foot")
        self.assertIn(4.5, ou_f)
        self.assertIn(5.5, ou_f)
        self.assertIn(-1.5, ah_f)
        self.assertIn(-2.5, ah_f)

    def test_winamax_hockey_skips_match_page_enrichment(self):
        now = time.time()
        state = {
            "matches": {"42": {"title": "Dom - Ext", "mainBetId": 420,
                               "matchStart": now + 7200}},
            "bets": {"420": {"outcomes": [1, 2, 3]}},
            "odds": {"1": "2.0", "2": "3.5", "3": "4.0"},
        }
        fetched = []

        def fake_enrich(mid, force=False, *a, **k):
            fetched.append(mid)
            return {}, {}

        fake_cr = SimpleNamespace(
            get=lambda *a, **k: SimpleNamespace(status_code=200, text="x"))
        try:
            with mock.patch.object(books, "cr", fake_cr), \
                    mock.patch.object(books, "_extract_preloaded", return_value=state), \
                    mock.patch.object(books, "_wina_enrich_match", side_effect=fake_enrich):
                snap = books.read_winamax("hockey", force=True)
            self.assertEqual(fetched, [])
            self.assertEqual(snap[42]["markets"]["main"],
                             {"1": 2.0, "0": 3.5, "2": 4.0})
            self.assertNotIn("ou", snap[42]["markets"])
            self.assertNotIn("ah", snap[42]["markets"])
        finally:
            books._wina_cache.pop("hockey", None)
            books._wina_match_cache.pop(42, None)

    def test_pmu_hockey_three_way_totals_handicap(self):
        payload = {"events": [{
            "event": {"id": 1028022282, "homeName": "Kiekko-Espoo", "awayName": "Tappara",
                      "start": "2026-12-28T15:30:00Z",
                      "path": [{"name": "Finlande"}, {"name": "Liiga"}]},
            "betOffers": [
                {"betOfferType": {"id": 2}, "criterion": {"label": "1N2 - Temps rég."},
                 "outcomes": [
                     {"type": "OT_ONE", "odds": 2380, "status": "OPEN"},
                     {"type": "OT_CROSS", "odds": 3500, "status": "OPEN"},
                     {"type": "OT_TWO", "odds": 2250, "status": "OPEN"}]},
                {"betOfferType": {"id": 6},
                 "criterion": {"label": "Nombre de buts - Temps rég."},
                 "outcomes": [
                     {"type": "OT_OVER", "line": 5500, "odds": 2050, "status": "OPEN",
                      "label": "Plus de 5,5"},
                     {"type": "OT_UNDER", "line": 5500, "odds": 1480, "status": "OPEN",
                      "label": "Moins de 5,5"}]},
                {"betOfferType": {"id": 1},
                 "criterion": {"label": "1 2 avec handicap - Temps rég."},
                 "outcomes": [
                     {"type": "OT_ONE", "line": -1500, "odds": 3250, "status": "OPEN"},
                     {"type": "OT_TWO", "line": 1500, "odds": 1170, "status": "OPEN"}]},
            ],
        }]}
        resp = mock.Mock(status_code=200)
        resp.json.return_value = payload
        books._pmu_cache.clear()
        with mock.patch("requests.get", return_value=resp):
            snap = books.read_pmu("hockey", force=True)
        self.assertEqual(len(snap), 1)
        e = snap[1028022282]
        self.assertEqual(e["markets"]["main"], {"1": 2.38, "0": 3.50, "2": 2.25})
        self.assertEqual(e["markets"]["ou"][5.5], {"over": 2.05, "under": 1.48})
        self.assertEqual(e["markets"]["ah"][-1.5], {"home": 3.25, "away": 1.17})

    def test_betclic_hockey_comp_discovery_and_page_parse(self):
        self.assertEqual(books.BETCLIC_SECTIONS.get("hockey"),
                         "hockey-sur-glace-sice-hockey")
        comp_html = ('"competitionId":"544","competitionName":"Liiga",'
                     '"sportCode":"ice_hockey" ... '
                     '"competitionId":"1977","competitionName":"KHL",'
                     '"sportCode":"ice_hockey"')
        urls = books._betclic_comp_urls(comp_html, "hockey-sur-glace-sice-hockey")
        self.assertIn("/hockey-sur-glace-sice-hockey/x-c544", urls)
        self.assertIn("/hockey-sur-glace-sice-hockey/x-c1977", urls)
        page = (
            '{"matchId":"1318880988377088","contestants":[{"name":"K-Espoo"},'
            '{"name":"Tappara Tampere"}],"matchDateUtc":"2026-12-28T17:30:00Z"}'
            '<a href="/hockey-sur-glace-sice_hockey/finlande-liiga-c544/'
            'k-espoo-tappara-tampere-m1318880988377088">'
            '"mainSelections":['
            '{"name":"K-Espoo","betslipName":"K-Espoo","odds":2.31},'
            '{"name":"Nul","betslipName":"Nul","odds":3.77},'
            '{"name":"Tappara Tampere","betslipName":"Tappara Tampere","odds":2.43}]}')
        res = books._betclic_parse_page(page, "hockey-sur-glace-sice-hockey")
        self.assertIn(1318880988377088, res)
        e = res[1318880988377088]
        self.assertEqual(e["markets"]["main"], {"1": 2.31, "0": 3.77, "2": 2.43})
        self.assertIn("-m1318880988377088", e["url"])

    def test_unibet_hockey_enabled_three_way_and_match_markets(self):
        self.assertNotIn("hockey", books.UNIBET_UNSUPPORTED)
        page = (
            '<a href="/paris-hockey-sur-glace/finlande/liiga/3400772/'
            'kiekko-espoo-vs-tappara">Demain à 17h30'
            '<span class="psel-outcome__label">1</span>'
            '<span class="psel-outcome__data">2,25</span>'
            '<span class="psel-outcome__label">N</span>'
            '<span class="psel-outcome__data">3,60</span>'
            '<span class="psel-outcome__label">2</span>'
            '<span class="psel-outcome__data">2,35</span></a>')
        snap = books._unibet_parse_page(page, "paris-hockey-sur-glace", True)
        self.assertIn(3400772, snap)
        self.assertEqual(snap[3400772]["markets"]["main"],
                         {"1": 2.25, "0": 3.60, "2": 2.35})
        self.assertEqual(snap[3400772]["nhome"], "kiekko espoo")
        self.assertEqual(snap[3400772]["naway"], "tappara")
        import json
        state = {"EventsDetail": {"events": [{
            "parsedStart": "2026-12-28T17:30:00.000Z",
            "groupedMarkets": [{"markets": [
                {"description": "Plus / Moins Buts", "period": "Temps Réglementaire",
                 "outcomes": [
                     {"description": "Plus 5,5", "price": "2,05",
                      "hidden": False, "suspended": False},
                     {"description": "Moins 5,5", "price": "1,50",
                      "hidden": False, "suspended": False}]},
                {"description": "Face à Face Handicap Buts [-1,5]",
                 "period": "Temps Réglementaire",
                 "outcomes": [
                     {"description": "Kiekko-Espoo [-1,5]", "price": "2,90",
                      "hidden": False, "suspended": False},
                     {"description": "Tappara [+1,5]", "price": "1,47",
                      "hidden": False, "suspended": False}]},
            ]}],
        }]}}
        html_doc = f'<script id="serverApp-state">{json.dumps(state)}</script>'
        ou, ah, ts = books._unibet_parse_match_markets(html_doc)
        self.assertEqual(ou, {5.5: {"over": 2.05, "under": 1.50}})
        self.assertEqual(ah, {-1.5: {"home": 2.90, "away": 1.47}})
        self.assertIsNotNone(ts)

    def test_hockey_aliases_match_pinnacle_names(self):
        self.assertEqual(scanner.norm("K-Espoo"), scanner.norm("Kiekko-Espoo"))
        self.assertEqual(scanner.norm("HV71"), scanner.norm("HV 71"))
        self.assertEqual(scanner.norm("Man moose"), scanner.norm("Manitoba Moose"))
        self.assertEqual(scanner.norm("Fehervar AV19"),
                         scanner.norm("SAPA Fehervar AV19"))
        self.assertEqual(scanner.norm("Ferencvaros Budapest"),
                         scanner.norm("FTC-Telecom"))
        self.assertEqual(scanner.norm("EC Villacher SV"), scanner.norm("EC VSV"))
        self.assertEqual(scanner.norm("Schwenninger Wild Wings"),
                         scanner.norm("SERC Wild Wings"))
        self.assertEqual(scanner.norm("Khabarovsk"), scanner.norm("Amur Khabarovsk"))
        self.assertEqual(scanner.norm("EC Red Bull Salzburg"),
                         scanner.norm("RB Salzburg"))
        # alias foot existant non casse
        self.assertEqual(scanner.norm("Salzburg"), scanner.norm("RB Salzburg"))
        self.assertEqual(scanner.norm("Nice"), "nice")


class TestHockeyEngineLabel(unittest.TestCase):
    def test_main_label_hockey_reglementaire(self):
        eng = engine.Engine.__new__(engine.Engine)
        eng._cooldown = {}
        pin = {"probs": {"1": 0.50, "0": 0.25, "2": 0.25},
               "pin_odds": {"1": 2.0, "0": 4.0, "2": 4.0},
               "pin_limit": 1000, "league": "Finland - SM Liiga",
               "start": "2026-12-28T15:30:00Z", "url": "", "id": 1,
               "ou": {}, "ah": {}}
        e = {"home": "Kiekko-Espoo", "away": "Tappara",
             "markets": {"main": {"1": 2.10, "0": 3.50, "2": 2.20}}, "url": ""}
        cands = eng._find_candidates("hockey", "Winamax", e, pin, 2.0, 500.0, 50.0,
                                     "mkey", max_ev=0.0)
        self.assertEqual(len(cands), 1)
        self.assertEqual(cands[0]["market_label"],
                         "Vainqueur / Nul (temps réglementaire)")
        cands_foot = eng._find_candidates("foot", "Winamax", e, pin, 2.0, 500.0, 50.0,
                                          "mkey", max_ev=0.0)
        self.assertEqual(cands_foot[0]["market_label"], "Vainqueur / Nul (1N2)")


class TestHockeySettlement(unittest.TestCase):
    def _ev(self, ls_h, ls_a, score_h=2, score_a=3):
        return {
            "home": "Columbus Blue Jackets", "away": "Edmonton Oilers",
            "nhome": scanner.norm("Columbus Blue Jackets"),
            "naway": scanner.norm("Edmonton Oilers"),
            "score_home": score_h, "score_away": score_a,
            "reg_home": None, "reg_away": None,
            "completed": True, "cancelled": False, "extra_time": True,
            "date": "2026-12-27T23:00:00Z",
        }

    def test_hockey_uses_regulation_score_from_periods(self):
        resp = mock.Mock(status_code=200)
        resp.json.return_value = {"events": [{
            "date": "2026-12-27T23:00:00Z",
            "status": {"type": {"name": "STATUS_FINAL", "completed": True}},
            "competitions": [{"competitors": [
                {"homeAway": "home", "score": "3",
                 "team": {"displayName": "Columbus Blue Jackets"},
                 "linescores": [{"value": 1.0}, {"value": 0.0}, {"value": 2.0},
                                {"value": 0.0}]},
                {"homeAway": "away", "score": "4",
                 "team": {"displayName": "Edmonton Oilers"},
                 "linescores": [{"value": 1.0}, {"value": 0.0}, {"value": 2.0},
                                {"value": 1.0}]},
            ]}],
        }]}
        settle._score_cache.clear()
        settle._score_cache_ts.clear()
        with mock.patch.object(settle.requests, "get", return_value=resp):
            evs = settle._fetch_espn_scores("hockey", "20261227")
        self.assertEqual(len(evs), 1)
        self.assertEqual((evs[0]["score_home"], evs[0]["score_away"]), (3, 4))
        self.assertEqual((evs[0]["reg_home"], evs[0]["reg_away"]), (3, 3))
        with mock.patch.object(settle, "_fetch_livescore_scores", return_value=[]), \
             mock.patch.object(settle, "_fetch_flashscore_scores", return_value=[]), \
             mock.patch.object(settle, "_fetch_espn_scores", return_value=evs):
            res = settle.find_match_result("hockey", "Columbus Blue Jackets",
                                           "Edmonton Oilers", "2026-12-27T23:00:00Z")
        self.assertEqual(res, (3, 3, False))
        self.assertEqual(scanner.settle_choice("0", (3, 3)), "won")
        self.assertEqual(scanner.settle_choice("2", (3, 3)), "lost")
        # pas de detail par tiers -> pari laisse ouvert (jamais de faux reglement)
        ev_bad = [dict(evs[0], reg_home=None, reg_away=None)]
        with mock.patch.object(settle, "_fetch_livescore_scores", return_value=[]), \
             mock.patch.object(settle, "_fetch_flashscore_scores", return_value=[]), \
             mock.patch.object(settle, "_fetch_espn_scores", return_value=ev_bad):
            self.assertIsNone(settle.find_match_result(
                "hockey", "Columbus Blue Jackets", "Edmonton Oilers",
                "2026-12-27T23:00:00Z"))


if __name__ == "__main__":
    unittest.main()
