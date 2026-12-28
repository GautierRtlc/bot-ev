"""Tests du coeur Bot-Ev : python -m unittest discover -s tests -v"""
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
_tmp = tempfile.mkdtemp()
os.environ["DB_PATH"] = os.path.join(_tmp, "t.db")

import db        # noqa: E402
import scanner   # noqa: E402
import settle    # noqa: E402


class TestDevig(unittest.TestCase):
    def test_sum_to_one(self):
        for pis in ([1/1.9, 1/2.0], [1/1.5, 1/2.6, 1/6.0], [1/1.2, 1/5.5]):
            self.assertAlmostEqual(sum(scanner.devig_shin(pis)), 1.0, places=6)

    def test_longshot_gets_less_than_proportional(self):
        pis = [1/1.2, 1/5.5]
        shin, s = scanner.devig_shin(pis), sum(pis)
        self.assertLess(shin[1], pis[1] / s)       # outsider : marge retiree en plus

    def test_no_margin(self):
        self.assertEqual(scanner.devig_shin([0.5, 0.5]), [0.5, 0.5])


class TestStake(unittest.TestCase):
    def test_cap_2pct(self):
        self.assertLessEqual(scanner.compute_stake(0.9, 2.0, 300), 0.02 * 300)

    def test_ev_cap_neutralises_artefacts(self):
        # EV nominal 4 % et 20 % -> meme mise (edge effectif plafonne)
        a = scanner.compute_stake(1.04 / 2.0, 2.0, 1000)
        b = scanner.compute_stake(1.20 / 2.0, 2.0, 1000)
        self.assertEqual(a, b)

    def test_zero_when_no_edge_or_tiny(self):
        self.assertEqual(scanner.compute_stake(0.4, 2.0, 300), 0.0)
        self.assertEqual(scanner.compute_stake(0.52, 2.0, 20), 0.0)   # < MIN_STAKE


class TestSettleChoice(unittest.TestCase):
    def test_markets(self):
        sc = scanner.settle_choice
        self.assertEqual(sc("1", (2, 1)), "won")
        self.assertEqual(sc("0", (1, 1)), "won")
        self.assertEqual(sc("2", (2, 1)), "lost")
        self.assertEqual(sc("ou2.5over", (2, 1)), "won")
        self.assertEqual(sc("ou2.5under", (2, 1)), "lost")
        self.assertEqual(sc("ah-0.5home", (1, 1)), "lost")
        self.assertEqual(sc("ah0.5home", (1, 1)), "won")
        self.assertEqual(sc("ah-1.5away", (2, 1)), "won")


class TestSquadTier(unittest.TestCase):
    def test_tiers(self):
        t = scanner.squad_tier
        self.assertEqual(t("Barcelona W"), "fem")
        self.assertEqual(t("Arsenal Women"), "fem")
        self.assertEqual(t("Jong Ajax"), "res")
        self.assertEqual(t("Real Madrid Castilla"), "res")
        self.assertEqual(t("Lyon U19"), "youth")
        self.assertEqual(t("Barcelona"), "")
        self.assertEqual(t("Paris Saint-Germain"), "")
        self.assertEqual(t("Morocco W. U20"), "fem+youth")
        self.assertNotEqual(t("Morocco W. U20"), t("Mali U20"))


class TestNormTennisAndQuote(unittest.TestCase):
    def test_doubles_normalized_consistently(self):
        a = scanner.norm_tennis("Kulambayeva Z / Strakhova V")
        b = scanner.norm_tennis("Strakhova, Viktoriya / Kulambayeva, Zhibek")
        self.assertEqual(a, b)
        self.assertNotEqual(a, scanner.norm_tennis("Strakhova, Viktoriya"))

    def test_extract_quote_includes_margin(self):
        mk = [{"type": "total", "period": 0, "isAlternate": False,
               "prices": [{"designation": "over", "points": 2.5, "price": -105},
                          {"designation": "under", "points": 2.5, "price": -105}]}]
        q = scanner._extract_quote(mk, "ou2.5over", True)
        self.assertIsNotNone(q)
        self.assertGreater(q["margin"], 2.0)

    def test_cs_league_filter_excludes_dota(self):
        lre = scanner.SPORTS["cs"]["league_re"]
        self.assertTrue(bool(lre.search("CS2 - ESL Challenger League")))
        self.assertFalse(bool(lre.search("Dota 2 - EPL Masters")))

    def test_choice_group_dedup_side_and_ou(self):
        cg = scanner.choice_group
        self.assertEqual(cg("1"), "side")
        self.assertEqual(cg("0"), "side")
        self.assertEqual(cg("2"), "side")
        self.assertEqual(cg("ah-0.5home"), "side")
        self.assertEqual(cg("ah1.5away"), "side")
        self.assertEqual(cg("ou2.5over"), "ou")
        self.assertEqual(cg("ou3.5under"), "ou")


def _game(home, away, status_name="STATUS_FINAL", date="2026-11-20T20:00Z", sh=2, sa=1):
    return {"home": home, "away": away, "nhome": scanner.norm(home),
            "naway": scanner.norm(away), "score_home": sh, "score_away": sa,
            "completed": True, "cancelled": False, "date": date,
            "extra_time": any(k in status_name for k in settle.EXTRA_TIME_MARKERS)}


class TestSettleMatching(unittest.TestCase):
    def run_find(self, games, dom="Barcelona", ext="Real Madrid"):
        with mock.patch.object(settle, "_fetch_livescore_scores", return_value=[]), \
             mock.patch.object(settle, "_fetch_flashscore_scores", return_value=[]), \
             mock.patch.object(settle, "_fetch_espn_scores", return_value=games):
            return settle.find_match_result("foot", dom, ext, "2026-11-20T20:00:00Z")

    def test_ok(self):
        self.assertEqual(self.run_find([_game("Barcelona", "Real Madrid")]), (2, 1, False))

    def test_womens_homonym_is_not_matched(self):
        self.assertIsNone(self.run_find([_game("Barcelona W", "Real Madrid W")]))

    def test_extra_time_left_open(self):
        self.assertIsNone(self.run_find([_game("Barcelona", "Real Madrid", "STATUS_FINAL_AET")]))

    def test_observed_espn_extra_time_statuses(self):
        for st in ("STATUS_FINAL_PEN", "STATUS_FINAL_OT", "STATUS_FINAL_2OT"):
            self.assertIsNone(self.run_find([_game("Barcelona", "Real Madrid", st)]), st)
        self.assertEqual(self.run_find([_game("Barcelona", "Real Madrid", "STATUS_FULL_TIME")]), (2, 1, False))

    def test_wrong_date_rejected(self):
        self.assertIsNone(self.run_find([_game("Barcelona", "Real Madrid", date="2026-10-01T20:00Z")]))


class TestExposure(unittest.TestCase):
    def setUp(self):
        db.reset_all()

    def _bet(self, stake, status="open", profit=0.0, t=None):
        with db.conn() as c:
            c.execute("INSERT INTO bets(created_at, odd, stake, status, profit, settled_at) "
                      "VALUES (?,?,?,?,?,?)",
                      (t or int(time.time()), 2.0, stake, status, profit, (t or int(time.time()))))

    def test_open_exposure_and_window(self):
        self._bet(5)
        self._bet(3, t=int(time.time()) - 3 * 86400)
        self.assertEqual(db.open_exposure(), 8.0)
        self.assertEqual(db.exposure_since(time.time() - 86400), 5.0)

    def test_drawdown(self):
        db.set_bankroll(300)
        self._bet(10, "won", +100, t=1000)    # pic 400 -> puis perte
        self._bet(10, "lost", -100, t=2000)
        db.set_bankroll(300)
        self.assertAlmostEqual(db.drawdown_pct(), 25.0, places=1)


if __name__ == "__main__":
    unittest.main()
