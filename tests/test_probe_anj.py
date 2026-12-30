"""[probe-anj] collecte silencieuse des candidats ANJ sous le seuil d'alerte."""
import os
import sqlite3
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
os.environ["DB_PATH"] = os.path.join(tempfile.mkdtemp(), "t.db")

import db  # noqa: E402
import engine  # noqa: E402


def _eng():
    e = engine.Engine.__new__(engine.Engine)
    e.pin_loaded_at = time.time()
    return e


def _pin():
    return {"id": 7, "home": "Aaa", "away": "Bbb", "league": "L", "start": "2026-12-05T18:00:00Z",
            "margin": 2.0, "probs": {"1": 0.50, "2": 0.50}, "pin_odds": {"1": 2.0, "2": 2.0}}


def _ev(odd1, odd2):
    return {"home": "Aaa", "away": "Bbb", "markets": {"main": {"1": odd1, "2": odd2}}, "start_ts": None}


S = {"probe_min_ev": "0.5", "probe_books": "Winamax,PMU"}


class TestProbe(unittest.TestCase):
    def setUp(self):
        db.reset_all()

    def rows(self):
        with db.conn() as c:
            return [dict(r) for r in c.execute("SELECT * FROM probe_log")]

    def test_logs_between_probe_and_min_ev_only_once(self):
        e = _eng()
        for _ in range(3):
            e._probe_anj("basket", "Winamax", _ev(2.02, 1.9), _pin(), "k", S, 2.0, 12, True)
        r = self.rows()
        self.assertEqual(len(r), 1)
        self.assertEqual(r[0]["choice"], "1")
        self.assertAlmostEqual(r[0]["ev"], 1.0, places=6)

    def test_keeps_alert_level_candidates_but_not_below_floor(self):
        e = _eng()
        # EV 5 % (>= min_ev) : journalise aussi, car le flux d'alertes peut l'ecarter au profit de Mystake
        e._probe_anj("basket", "Winamax", _ev(2.10, 1.9), _pin(), "k1", S, 2.0, 12, True)
        # EV 0.05 % : sous le plancher probe_min_ev
        e._probe_anj("basket", "Winamax", _ev(2.001, 1.9), _pin(), "k2", S, 2.0, 12, True)
        r = self.rows()
        self.assertEqual(len(r), 1)
        self.assertAlmostEqual(r[0]["ev"], 5.0, places=6)

    def test_only_configured_books_and_disabled(self):
        e = _eng()
        e._probe_anj("basket", "Mystake", _ev(2.02, 1.9), _pin(), "k", S, 2.0, 12, True)
        e._probe_anj("basket", "Winamax", _ev(2.02, 1.9), _pin(), "k", dict(S, probe_min_ev="0"), 2.0, 12, True)
        self.assertEqual(self.rows(), [])

    def test_unique_survives_restart(self):
        _eng()._probe_anj("basket", "PMU", _ev(2.02, 1.9), _pin(), "k", S, 2.0, 12, True)
        _eng()._probe_anj("basket", "PMU", _ev(2.02, 1.9), _pin(), "k", S, 2.0, 12, True)   # nouvelle instance
        self.assertEqual(len(self.rows()), 1)

    def test_never_raises(self):
        _eng()._probe_anj("basket", "PMU", {"bad": 1}, _pin(), "k", S, 2.0, 12, True)

    def test_pin_age_fallback_uses_pin_loaded_at(self):
        e = _eng()
        e.pin_loaded_at = time.time() - 5.0
        e._probe_anj("basket", "Winamax", _ev(2.02, 1.9), _pin(), "k", S, 2.0, 12, True)
        r = self.rows()
        self.assertEqual(len(r), 1)
        self.assertIsNotNone(r[0]["pin_age_s"])
        self.assertGreaterEqual(r[0]["pin_age_s"], 4.0)
        self.assertLess(r[0]["pin_age_s"], 15.0)

    def test_stale_pin_age_is_logged_honestly(self):
        # L'API Pinnacle ne sert que des instantanes caches (souvent vieux de
        # plusieurs minutes) : la collecte silencieuse garde la ligne mais trace
        # l'age reel au lieu de la jeter.
        e = _eng()
        e.pin_loaded_at = time.time() - 45.0
        e._probe_anj("basket", "Winamax", _ev(2.02, 1.9), _pin(), "k", S, 2.0, 12, True)
        r = self.rows()
        self.assertEqual(len(r), 1)
        self.assertGreaterEqual(r[0]["pin_age_s"], 44.0)

    def test_migration_adds_pin_age_s_to_probe_log(self):
        tmp = tempfile.mkdtemp()
        orig = db.DB_PATH
        try:
            db.DB_PATH = os.path.join(tmp, "legacy.db")
            con = sqlite3.connect(db.DB_PATH)
            con.execute("CREATE TABLE probe_log (id INTEGER PRIMARY KEY, created_at INTEGER, "
                        "ckey TEXT UNIQUE)")
            con.commit()
            con.close()
            db.init()
            with db.conn() as c:
                cols = {r["name"] for r in c.execute("PRAGMA table_info(probe_log)")}
            self.assertIn("pin_age_s", cols)
        finally:
            db.DB_PATH = orig

    def test_clv_queue_includes_probe_rows(self):
        _eng()._probe_anj("basket", "PMU", _ev(2.02, 1.9), _pin(), "k", S, 2.0, 12, True)
        self.assertEqual(len(db.bets_needing_clv("probe_log")), 1)
        rid = db.bets_needing_clv("probe_log")[0]["id"]
        db.set_clv("probe_log", rid, 1.98, 2.02)
        self.assertAlmostEqual(self.rows()[0]["clv"], (2.02 / 1.98 - 1) * 100, places=6)

    def test_default_probes_only_unibet(self):
        db.reset_all()
        self.assertEqual(db.get_setting("probe_books"), "Unibet")

    def test_migration_narrows_legacy_probe_books_once(self):
        orig = db.DB_PATH
        try:
            for legacy, expected in (("Winamax,PMU,Betclic,Unibet", "Unibet"),
                                     ("PMU,Unibet", "PMU,Unibet")):
                tmp = tempfile.mkdtemp()
                db.DB_PATH = os.path.join(tmp, "legacy.db")
                con = sqlite3.connect(db.DB_PATH)
                con.execute("CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT)")
                con.execute("INSERT INTO settings(key, value) VALUES ('probe_books', ?)",
                            (legacy,))
                con.commit()
                con.close()
                db.init()
                self.assertEqual(db.get_setting("probe_books"), expected)
                # un reglage explicite posterieur n'est jamais ecrase par init()
                db.set_setting("probe_books", "Winamax,PMU,Betclic,Unibet")
                db.init()
                self.assertEqual(db.get_setting("probe_books"), "Winamax,PMU,Betclic,Unibet")
        finally:
            db.DB_PATH = orig


if __name__ == "__main__":
    unittest.main()
