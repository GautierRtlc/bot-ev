"""[multi-book] alerte ANJ separee, mise partagee, cotes des autres books et mouvement Pinnacle."""
import json
import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
os.environ["DB_PATH"] = os.path.join(tempfile.mkdtemp(), "t.db")

import db  # noqa: E402
import engine  # noqa: E402


def c(book, ev):
    return {"book": book, "ev": ev, "choice": "1", "stake": 1.5}


class TestPick(unittest.TestCase):
    def test_offshore_best_adds_best_anj(self):
        p = engine.pick_alerts([c("Mystake", 4.0), c("Winamax", 2.5), c("PMU", 2.1)])
        self.assertEqual([(x["book"], suf) for x, suf in p], [("Mystake", ""), ("Winamax", "|anj")])

    def test_anj_best_single_alert(self):
        p = engine.pick_alerts([c("Winamax", 4.0), c("Mystake", 3.0)])
        self.assertEqual([(x["book"], suf) for x, suf in p], [("Winamax", "")])

    def test_offshore_only_single(self):
        self.assertEqual(len(engine.pick_alerts([c("Mystake", 4.0)])), 1)

    def test_disabled_restores_old_behaviour(self):
        p = engine.pick_alerts([c("Mystake", 4.0), c("Winamax", 2.5)], multi_book=False)
        self.assertEqual([x["book"] for x, _ in p], ["Mystake"])


class TestFeatures(unittest.TestCase):
    def test_pin_flat_and_choice_odd(self):
        pin = {"probs": {"1": 0.5, "2": 0.5}, "ou": {150.5: {"p_over": 0.52, "p_under": 0.48}},
               "ah": {-1.5: {"p_home": 0.45, "p_away": 0.55}}}
        f = engine.pin_flat(pin)
        self.assertEqual(f["ou150.5over"], 0.52)
        self.assertEqual(f["ah-1.5away"], 0.55)
        mk = {"main": {"1": 2.0, "2": 1.9}, "ou": {150.5: {"over": 1.95, "under": 1.85}},
              "ah": {-1.5: {"home": 2.1, "away": 1.8}}}
        self.assertEqual(engine.choice_odd(mk, "1"), 2.0)
        self.assertEqual(engine.choice_odd(mk, "ou150.5under"), 1.85)
        self.assertEqual(engine.choice_odd(mk, "ah-1.5home"), 2.1)
        self.assertIsNone(engine.choice_odd(mk, "ou151.5over"))
        self.assertIsNone(engine.choice_odd(mk, "zzz"))

    def test_others_excludes_self(self):
        e = engine.Engine.__new__(engine.Engine)
        obm = {"k": {"Mystake": {"main": {"1": 2.2}}, "Winamax": {"main": {"1": 2.0}}, "PMU": {"main": {"2": 1.8}}}}
        self.assertEqual(e._others(obm, "k", "Winamax", "1"), {"Mystake": 2.2})

    def test_pin_move(self):
        e = engine.Engine.__new__(engine.Engine)
        pin = {"id": 5, "probs": {"1": 0.50, "2": 0.50}}
        now = time.time()
        e._pin_hist_old = (now - 900, {5: {"1": 0.50}})
        e._pin_hist_cur = (now - 100, {5: {"1": 0.52}})
        self.assertAlmostEqual(e._pin_move(pin, "1", 0.55), 10.0, places=2)   # vs l'instantane OLD
        self.assertIsNone(e._pin_move(pin, "2", 0.5))                          # selection inconnue
        e2 = engine.Engine.__new__(engine.Engine)
        self.assertIsNone(e2._pin_move(pin, "1", 0.5))                         # pas d'historique

    def test_hist_rotation(self):
        e = engine.Engine.__new__(engine.Engine)
        g = [{"id": 1, "probs": {"1": 0.5}}]
        e._pin_hist_update(g)
        first = e._pin_hist_cur
        e._pin_hist_update(g)                      # < 10 min : pas de rotation
        self.assertIs(e._pin_hist_cur, first)
        e._pin_hist_cur = (time.time() - 700, first[1])
        e._pin_hist_update(g)                      # >= 10 min : l'ancien devient reference
        self.assertIsNotNone(e._pin_hist_old)


class TestDb(unittest.TestCase):
    def setUp(self):
        db.reset_all()

    def test_alert_log_stores_features(self):
        db.log_alert({"choice": "1", "sport": "foot", "match": "A vs B", "odd": 2.0, "book": "Winamax",
                      "p": 0.5, "ev": 1.0, "start": "2026-12-05T18:00:00Z",
                      "others": {"Mystake": 2.2}, "pin_move": 1.5,
                      "pin_move_now": 0.8, "p_scan": 0.496, "margin": 2.5,
                      "smarkets_p": 0.51, "smarkets_spread": 0.02, "smarkets_ev": 2.0})
        with db.conn() as c_:
            r = dict(c_.execute("SELECT others, pin_move, pin_move_now, p_scan, margin, "
                                "smarkets_p, smarkets_spread, smarkets_ev FROM alert_log").fetchone())
        self.assertEqual(json.loads(r["others"]), {"Mystake": 2.2})
        self.assertEqual(r["pin_move"], 1.5)
        self.assertEqual(r["pin_move_now"], 0.8)
        self.assertEqual(r["p_scan"], 0.496)
        self.assertEqual(r["margin"], 2.5)
        self.assertEqual(r["smarkets_p"], 0.51)
        self.assertEqual(r["smarkets_spread"], 0.02)
        self.assertEqual(r["smarkets_ev"], 2.0)

    def test_has_bet_book_filter(self):
        with db.conn() as c_:
            c_.execute("INSERT INTO bets(created_at, choice, sport, match, sel, odd, book, p, ev, stake, "
                       "start_iso, status) VALUES (?,?,?,?,?,?,?,?,?,?,?, 'open')",
                       (int(time.time()), "1", "foot", "Aaa vs Bbb", "Aaa", 2.0, "Mystake", .5, 1, 1,
                        "2026-12-05T18:00:00Z"))
        args = dict(choice="1", start_iso="2026-12-05T18:00:00Z")
        self.assertIsNotNone(db.has_bet_for_match("Aaa", "Bbb", **args))                    # tous books
        self.assertIsNotNone(db.has_bet_for_match("Aaa", "Bbb", book="Mystake", **args))
        self.assertIsNone(db.has_bet_for_match("Aaa", "Bbb", book="Winamax", **args))       # autre book : libre

    def test_migration_adds_columns_to_existing_probe_log(self):
        with db.conn() as c_:
            c_.execute("DROP TABLE probe_log")
            c_.execute("CREATE TABLE probe_log (id INTEGER PRIMARY KEY AUTOINCREMENT, created_at INTEGER, "
                       "choice TEXT, ckey TEXT UNIQUE)")
        db.init()
        with db.conn() as c_:
            cols = {r["name"] for r in c_.execute("PRAGMA table_info(probe_log)")}
        self.assertTrue({"others", "pin_move"} <= cols)


if __name__ == "__main__":
    unittest.main()
