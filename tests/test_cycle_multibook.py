"""Cycle moteur complet (books et Pinnacle factices) : alerte Mystake + alerte ANJ separee."""
import os
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
os.environ["DB_PATH"] = os.path.join(tempfile.mkdtemp(), "t.db")

import db  # noqa: E402
import engine  # noqa: E402


def _setup(multi="1"):
    db.reset_all()
    db.set_setting("sports", "basket")
    db.set_setting("multi_book", multi)
    db.set_setting("min_ev", "2.0")
    start = datetime.now(timezone.utc) + timedelta(hours=5)
    iso = start.strftime("%Y-%m-%dT%H:%M:%SZ")
    pin = {"id": 7, "home": "Aaa", "away": "Bbb", "nhome": "aaa", "naway": "bbb", "league": "L",
           "start": iso, "margin": 2.0, "probs": {"1": 0.50, "2": 0.50},
           "pin_odds": {"1": 2.0, "2": 2.0}, "ou": {}, "ah": {}}
    snaps = {
        "Mystake": {"k": {"home": "Aaa", "away": "Bbb", "start_ts": start.timestamp(),
                          "markets": {"main": {"1": 2.10, "2": 1.80}}}},      # EV +5 %
        "Winamax": {"k": {"home": "Aaa", "away": "Bbb", "start_ts": start.timestamp(),
                          "markets": {"main": {"1": 2.07, "2": 1.80}}}},      # EV +3.5 %
    }
    got = []
    e = engine.Engine(on_value=got.append, get_settings=db.all_settings)
    e.pin_games = [pin]
    e.pin_loaded_at = time.time()
    return e, got, snaps, pin


def _run(e, snaps, pin):
    def read(book, slug, force=False):
        return snaps.get(book, {})
    with mock.patch.object(engine.books, "read_book", side_effect=read), \
            mock.patch.object(engine.scanner, "match_pinnacle", return_value=(pin, 100)), \
            mock.patch.object(engine.scanner, "get_pin_quote",
                              return_value={"odd": 2.0, "p": 0.50, "age": 0.0}), \
            mock.patch.object(engine, "BOOKS_ACTIVE", ("Winamax", "Mystake")):
        e._run_cycle()


class TestCycle(unittest.TestCase):
    def test_two_alerts_with_shared_stake_and_features(self):
        e, got, snaps, pin = _setup("1")
        _run(e, snaps, pin)
        by = {g["book"]: g for g in got}
        self.assertEqual(set(by), {"Mystake", "Winamax"})
        for g in got:
            self.assertEqual(g["split"], 2)
        self.assertEqual(by["Winamax"]["others"], {"Mystake": 2.10})
        self.assertEqual(by["Mystake"]["others"], {"Winamax": 2.07})
        self.assertNotEqual(by["Winamax"]["ckey"], by["Mystake"]["ckey"])
        # pas de re-alerte au cycle suivant
        n = len(got)
        _run(e, snaps, pin)
        self.assertEqual(len(got), n)

    def test_payload_carries_full_stake_not_divided(self):
        """Le moteur envoie la mise PLEINE ; le bot divise une seule fois (split_stake)."""
        e, got, snaps, pin = _setup("1")
        _run(e, snaps, pin)
        for g in got:
            full = engine.scanner.compute_stake(g["p"], g["odd"], 300.0)
            self.assertEqual(g["stake"], full)
            self.assertGreater(full, 0)

    def test_budget_counts_the_real_share(self):
        """Budget serre : la PART (et non la mise pleine) est testee et debitee."""
        e, got, snaps, pin = _setup("1")
        db.set_setting("max_daily_pct", "0.35")       # 300 * 0.35 % = 1.05 EUR de budget
        _run(e, snaps, pin)
        # mise pleine 1.5 > 1.05 : l'ancien test refusait les DEUX ; la part (1.0) passe pour la 1re
        self.assertEqual(len(got), 1)

    def test_sport_is_processed_as_soon_as_its_books_finish(self):
        """Un sport rapide alerte sans attendre la lecture lente d'un autre sport."""
        db.reset_all()
        db.set_setting("sports", "basket,tennis")
        db.set_setting("multi_book", "1")
        db.set_setting("min_ev", "2.0")
        start = datetime.now(timezone.utc) + timedelta(hours=5)
        iso = start.strftime("%Y-%m-%dT%H:%M:%SZ")
        pin = {"id": 7, "home": "Aaa", "away": "Bbb", "nhome": "aaa", "naway": "bbb",
               "league": "L", "start": iso, "margin": 2.0,
               "probs": {"1": 0.50, "2": 0.50}, "pin_odds": {"1": 2.0, "2": 2.0},
               "ou": {}, "ah": {}}
        basket = {"Mystake": {"k": {"home": "Aaa", "away": "Bbb", "start_ts": start.timestamp(),
                                    "markets": {"main": {"1": 2.10, "2": 1.80}}}},
                  "Winamax": {"k": {"home": "Aaa", "away": "Bbb", "start_ts": start.timestamp(),
                                    "markets": {"main": {"1": 2.07, "2": 1.80}}}}}
        slow_done = [False]
        release = threading.Event()
        early = []

        def on_value(_r):
            early.append(not slow_done[0])
            release.set()

        def read(book, slug, force=False):
            if slug == "tennis" and book == "Mystake":
                release.wait(timeout=2.0)   # ancien code : attendu jusqu'au timeout
                slow_done[0] = True
                return {}
            return basket.get(book, {}) if slug == "basket" else {}

        e = engine.Engine(on_value=on_value, get_settings=db.all_settings)
        e.pin_games = [pin]
        e.pin_loaded_at = time.time()
        with mock.patch.object(engine.books, "read_book", side_effect=read), \
                mock.patch.object(engine.scanner, "match_pinnacle", return_value=(pin, 100)), \
                mock.patch.object(engine.scanner, "get_pin_quote",
                                  return_value={"odd": 2.0, "p": 0.50, "age": 0.0}), \
                mock.patch.object(engine, "BOOKS_ACTIVE", ("Winamax", "Mystake")):
            e._run_cycle()
        self.assertTrue(early)
        self.assertTrue(any(early))

    def test_disabled_gives_only_best_book(self):
        e, got, snaps, pin = _setup("0")
        _run(e, snaps, pin)
        self.assertEqual([g["book"] for g in got], ["Mystake"])
        self.assertEqual(got[0]["split"], 1)

    def test_probe_rows_carry_others(self):
        e, got, snaps, pin = _setup("1")
        db.set_setting("probe_min_ev", "0.5")
        db.set_setting("probe_books", "Winamax")
        _run(e, snaps, pin)
        with db.conn() as c:
            rows = [dict(r) for r in c.execute("SELECT book, others FROM probe_log")]
        self.assertEqual([r["book"] for r in rows], ["Winamax"])
        self.assertIn("Mystake", rows[0]["others"])

    def test_freebet_converter(self):
        e, _got, snaps, _pin = _setup("1")
        ts = snaps["Mystake"]["k"]["start_ts"]
        # Freebet converter : Winamax Over 160.5? No, Winamax Under @ 2.15 + Mystake Over @ 2.15 -> (2.15-1)*(1-1/2.15)=61.5%
        e._last_snaps = {"basket": {
            "Winamax": {"k": {"home": "Aaa", "away": "Bbb", "nhome": "aaa", "naway": "bbb",
                              "start_ts": ts, "markets": {"main": {"1": 4.5, "2": 1.2},
                                                          "ou": {160.5: {"over": 1.70, "under": 2.15}}}}},
            "PMU": {"k": {"home": "Aaa", "away": "Bbb", "nhome": "aaa", "naway": "bbb",
                          "start_ts": ts, "markets": {"main": {"1": 3.8, "2": 1.35}}}},
            "Mystake": {"k": {"home": "Aaa", "away": "Bbb", "nhome": "aaa", "naway": "bbb",
                              "start_ts": ts, "markets": {"main": {"1": 3.5, "2": 1.30},
                                                          "ou": {160.5: {"over": 2.15, "under": 1.75}}}}},
        }}
        fbs = e.find_freebets(target_book="Winamax", stake=20.0, min_rate=60.0)
        self.assertGreaterEqual(len(fbs), 1)
        # Top : Winamax '1' @ 4.50 couvert par PMU '2' @ 1.35 (Mystake exclu) -> 90.74%
        self.assertEqual(fbs[0]["hd_book"], "PMU")
        self.assertAlmostEqual(fbs[0]["rate"], (4.5 - 1) * (1 - 1 / 1.35) * 100, places=2)
        self.assertAlmostEqual(fbs[0]["profit"], round(20.0 * fbs[0]["rate"] / 100.0, 2), places=2)

    def test_freebet_hedge_never_uses_mystake(self):
        """Meme avec la meilleure cote de couverture, Mystake reste exclu du convertisseur."""
        e, _got, snaps, _pin = _setup("1")
        ts = snaps["Mystake"]["k"]["start_ts"]
        def entry(home_odd, away_odd):
            return {"home": "Aaa", "away": "Bbb", "nhome": "aaa", "naway": "bbb",
                    "start_ts": ts, "markets": {"main": {"1": home_odd, "2": away_odd}}}
        e._last_snaps = {"basket": {
            "Winamax": {"k": entry(4.5, 1.20)},
            "PMU": {"k": entry(3.8, 1.35)},
            "Mystake": {"k": entry(3.5, 1.37)},   # meilleure couverture mais offshore -> ignoree
        }}
        fbs = e.find_freebets(target_book="Winamax", stake=20.0, min_rate=60.0)
        self.assertGreaterEqual(len(fbs), 1)
        self.assertTrue(all(o["hd_book"] != "Mystake" for o in fbs))
        self.assertTrue(all(o["fb_book"] != "Mystake" for o in fbs))
        self.assertEqual(fbs[0]["hd_book"], "PMU")
        self.assertAlmostEqual(fbs[0]["rate"], (4.5 - 1) * (1 - 1 / 1.35) * 100, places=2)

    def test_one_side_and_one_ou_per_match(self):
        """Jamais 1N2 + AH ni deux O/U differents sur le meme match."""
        e, got, snaps, pin = _setup("0")
        db.set_setting("ou_enabled", "1")
        pin["ou"] = {
            150.5: {"p_over": 0.50, "p_under": 0.50, "odd_over": 1.95, "odd_under": 1.95, "main": True},
            155.5: {"p_over": 0.30, "p_under": 0.70, "odd_over": 3.20, "odd_under": 1.40, "main": False},
        }
        pin["ah"] = {-0.5: {"p_home": 0.50, "p_away": 0.50, "odd_home": 1.95, "odd_away": 1.95, "main": True}}
        snaps["Mystake"]["k"]["markets"]["ou"] = {
            150.5: {"over": 2.12, "under": 1.75},   # +6% EV
            155.5: {"over": 1.70, "under": 1.50},   # +5% EV (under)
        }
        snaps["Mystake"]["k"]["markets"]["ah"] = {-0.5: {"home": 2.08, "away": 1.80}}  # +4% EV (vs '1' +5% EV)
        _run(e, snaps, pin)
        choices = {g["choice"] for g in got}
        self.assertEqual(choices, {"1", "ou150.5over"})


if __name__ == "__main__":
    unittest.main()
