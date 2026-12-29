"""Tests de la politique de selection : python -m unittest discover -s tests -v"""
import os, sys, tempfile, unittest, random
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
os.environ.setdefault("DB_PATH", os.path.join(tempfile.mkdtemp(), "p.db"))
import policy, scanner, db   # noqa: E402


def rows(book, sport, choice, alt, n, mean, sd=4.0, seed=1):
    rnd = random.Random(seed)
    return [{"book": book, "sport": sport, "choice": choice, "alt_line": alt,
             "clv": rnd.gauss(mean, sd)} for _ in range(n)]


class TestOpposite(unittest.TestCase):
    def test_pairs(self):
        o = policy.opposite_choice
        self.assertEqual(o("1", False), "2")
        self.assertEqual(o("2", False), "1")
        self.assertIsNone(o("1", True))            # 1X2 foot : 3 issues
        self.assertEqual(o("ou2.5over", True), "ou2.5under")
        self.assertEqual(o("ou166.5under", False), "ou166.5over")
        self.assertEqual(o("ah-1.5home", True), "ah-1.5away")
        self.assertEqual(o("ah0.5away", True), "ah0.5home")
        self.assertIsNone(o("0", False))


class TestDecide(unittest.TestCase):
    def setUp(self):
        self.tb = policy.build_table(
            rows("Mystake", "basket", "1", 0, 400, -3.0)           # perdant etabli
            + rows("Mystake", "foot", "ou2.5over", 1, 300, +3.0, seed=2)   # gagnant etabli
            + rows("Mystake", "tennis", "1", 0, 15, +5.0, seed=3)   # prometteur, peu de donnees
            + rows("Mystake", "foot", "1", 0, 15, -6.0, seed=4))    # mauvais, peu de donnees
        self.st = {}

    def d(self, **r):
        return policy.decide(self.tb, r, self.st)[0]

    def test_losing_segment_is_shadow(self):
        self.assertEqual(self.d(book="Mystake", sport="basket", choice="1", alt_line=0), "shadow")

    def test_winning_segment_is_live(self):
        self.assertEqual(self.d(book="Mystake", sport="foot", choice="ou2.5over", alt_line=1), "live")

    def test_few_data(self):
        # promesse sur peu de donnees : explore -> probe (mise reduite), strict -> ombre
        self.assertEqual(self.d(book="Mystake", sport="tennis", choice="1", alt_line=0), "probe")
        self.assertEqual(self.d(book="Mystake", sport="foot", choice="1", alt_line=0), "shadow")
        self.st = {"policy_mode": "strict"}
        self.assertEqual(self.d(book="Mystake", sport="tennis", choice="1", alt_line=0), "shadow")

    def test_unknown_book_is_probe_then_strict_shadow(self):
        self.assertEqual(self.d(book="Betclic", sport="foot", choice="1", alt_line=0), "probe")
        self.st = {"policy_mode": "strict"}
        self.assertEqual(self.d(book="Betclic", sport="foot", choice="1", alt_line=0), "shadow")

    def test_off_mode_never_filters(self):
        self.st = {"policy_mode": "off"}
        self.assertEqual(self.d(book="Mystake", sport="basket", choice="1", alt_line=0), "live")

    def test_shrinkage_pulls_small_samples_toward_prior(self):
        t = self.tb["seg"][("Mystake", "tennis", "ml", 0)]
        self.assertLess(t["post"], t["mean"] - 1.0)   # +5 observe -> nettement reduit

    def test_steam_gate_and_book_sport_prior(self):
        # Un basket tres perdant (-3%) ne doit pas empoisonner Mystake/foot/ou/0 (+3.5%, n=18)
        rws = (rows("Mystake", "basket", "1", 0, 400, -3.0, seed=1)
               + rows("Mystake", "foot", "ou2.5over", 1, 80, +2.0, seed=2)
               + rows("Mystake", "foot", "ou2.5over", 0, 18, +3.5, seed=3))
        tb = policy.build_table(rws)
        t_ou0 = tb["seg"][("Mystake", "foot", "ou", 0)]
        self.assertGreater(t_ou0["prior"], 0.0)
        self.assertGreater(t_ou0["post"], 0.5)
        # Sans steam (pin_move = 0.0 ou -1.0) -> shadow meme sur un segment gagnant
        dec0, info0 = policy.decide(tb, {"book": "Mystake", "sport": "foot",
                                         "choice": "ou2.5over", "alt_line": 1, "pin_move": 0.0})
        self.assertEqual(dec0, "shadow")
        self.assertEqual(info0["reason"], "no_steam")
        # Chute immediate au refresh sans historique -> shadow
        dec_drop, info_drop = policy.decide(tb, {"book": "Mystake", "sport": "foot",
                                                 "choice": "ou2.5over", "alt_line": 1,
                                                 "pin_move_now": -1.2})
        self.assertEqual(dec_drop, "shadow")
        self.assertEqual(info_drop["reason"], "drop_now")

    def test_steam_regime_unlocks_segment(self):
        # Segment globalement negatif (-1%) mais positif en regime steam (+4% sur n=20)
        r_bad = [dict(x, pin_move=0.0) for x in rows("Mystake", "foot", "ah-0.5home", 1, 40, -5.0, seed=5)]
        r_good = [dict(x, pin_move=1.5) for x in rows("Mystake", "foot", "ah-0.5home", 1, 25, +4.5, seed=6)]
        tb = policy.build_table(r_bad + r_good)
        self.assertEqual(policy.decide(tb, {"book": "Mystake", "sport": "foot",
                                            "choice": "ah-0.5home", "alt_line": 1,
                                            "pin_move": 1.2})[0], "live")
        self.assertEqual(policy.decide(tb, {"book": "Mystake", "sport": "foot",
                                            "choice": "ah-0.5home", "alt_line": 1,
                                            "pin_move": 0.0})[0], "shadow")

    def test_unknown_book_probe_without_steam(self):
        # Book inconnu (ANJ) : sans mouvement Pinnacle, on part quand meme en
        # probe a mise reduite pour mesurer le CLV (le probe n'est plus tue par
        # le filtre steam), mais un pic de mouvement reste bloque.
        r = {"book": "Betclic", "sport": "foot", "choice": "1", "alt_line": 0,
             "pin_move": 0.0}
        self.assertEqual(policy.decide(self.tb, r, self.st)[0], "probe")
        r_spike = dict(r, pin_move=20.0)
        d, info = policy.decide(self.tb, r_spike, self.st)
        self.assertEqual(d, "shadow")
        self.assertEqual(info["reason"], "steam_spike")

    def test_probe_blocked_on_negative_book_sport(self):
        tb = policy.build_table(
            rows("Mystake", "basket", "1", 0, 400, -3.0, seed=1)
            + rows("Betclic", "basket", "1", 0, 20, -5.0, seed=2))
        r = {"book": "Betclic", "sport": "basket", "choice": "1", "alt_line": 0,
             "pin_move": 0.0}
        d, info = policy.decide(tb, r, self.st)
        self.assertEqual(d, "shadow")
        self.assertEqual(info["reason"], "no_steam")
        # Avec steam, un segment non etabli sur un couple book/sport negatif
        # ne declenche pas de probe non plus.
        d2, _ = policy.decide(tb, dict(r, pin_move=1.5), self.st)
        self.assertEqual(d2, "shadow")

    def test_known_positive_book_probes_without_steam_but_live_needs_steam(self):
        # Book evalue (>=100 obs) et couple book/sport positif : les probes
        # continuent sans steam (mise reduite), mais un segment etabli positif
        # ne passe en live qu'avec confirmation steam.
        tb = policy.build_table(rows("Unibet", "hockey", "ah0.5away", 1, 120, +4.0, seed=8))
        new_seg = {"book": "Unibet", "sport": "hockey", "choice": "ou4.5under",
                   "alt_line": 0, "pin_move": 0.0}
        self.assertEqual(policy.decide(tb, new_seg, self.st)[0], "probe")
        established = {"book": "Unibet", "sport": "hockey", "choice": "ah0.5away",
                       "alt_line": 1, "pin_move": 0.0}
        self.assertEqual(policy.decide(tb, established, self.st)[0], "probe")
        self.assertEqual(policy.decide(tb, dict(established, pin_move=1.5), self.st)[0],
                         "live")

    def test_explore_books_send_probes_even_when_segment_negative(self):
        # Mystake en exploration : sort en probe a mise reduite meme sans steam
        # ou sur un segment deja negatif ; les garde-fous restent actifs.
        tb = policy.build_table(
            rows("Mystake", "basket", "1", 0, 400, -4.0, seed=1)
            + rows("Winamax", "foot", "1", 0, 400, -4.0, seed=2))
        st = {"explore_books": "Mystake"}
        mys = {"book": "Mystake", "sport": "basket", "choice": "1", "alt_line": 0}
        dec, _ = policy.decide(tb, dict(mys, pin_move=0.0), st)
        self.assertEqual(dec, "probe")
        dec, _ = policy.decide(tb, dict(mys, pin_move=2.0), st)
        self.assertEqual(dec, "probe")
        d_sp, i_sp = policy.decide(tb, dict(mys, pin_move=20.0), st)
        self.assertEqual(d_sp, "shadow")
        self.assertEqual(i_sp["reason"], "steam_spike")
        d_v, i_v = policy.decide(tb, dict(mys, pin_move=2.0, odd=2.0, smarkets_p=0.48,
                                          smarkets_spread=0.02, smarkets_ev=-4.0), st)
        self.assertEqual(d_v, "shadow")
        self.assertEqual(i_v["reason"], "smarkets_veto")
        # Un autre book (non liste) garde le comportement strict.
        win = {"book": "Winamax", "sport": "foot", "choice": "1", "alt_line": 0,
               "pin_move": 2.0}
        self.assertEqual(policy.decide(tb, win, st)[0], "shadow")
        self.assertEqual(policy.decide(tb, win, {"explore_books": ""})[0], "shadow")

    def test_smarkets_veto_and_consensus(self):
        r_good = [dict(x, pin_move=1.5) for x in rows("Mystake", "foot", "ou2.5over", 1, 30, +3.0, seed=7)]
        tb = policy.build_table(r_good)
        # Smarkets liquide (spread 0.02) avec EV -3.5% -> shadow (smarkets_veto)
        d_veto, i_veto = policy.decide(tb, {"book": "Mystake", "sport": "foot", "choice": "ou2.5over",
                                            "alt_line": 1, "pin_move": 1.2, "odd": 2.0,
                                            "smarkets_p": 0.48, "smarkets_spread": 0.02, "smarkets_ev": -4.0})
        self.assertEqual(d_veto, "shadow")
        self.assertEqual(i_veto["reason"], "smarkets_veto")
        # Smarkets illiquide (spread 0.10) ne veto pas
        d_ill, _ = policy.decide(tb, {"book": "Mystake", "sport": "foot", "choice": "ou2.5over",
                                      "alt_line": 1, "pin_move": 1.2, "odd": 2.0,
                                      "smarkets_p": 0.48, "smarkets_spread": 0.10, "smarkets_ev": -4.0})
        self.assertEqual(d_ill, "live")
        # Smarkets spread moyen (0.06) mais desaccord massif (EV -6%) -> veto
        d_wide, i_wide = policy.decide(tb, {"book": "Mystake", "sport": "foot", "choice": "ou2.5over",
                                            "alt_line": 1, "pin_move": 1.2, "odd": 2.0,
                                            "smarkets_p": 0.47, "smarkets_spread": 0.06, "smarkets_ev": -6.0})
        self.assertEqual(d_wide, "shadow")
        self.assertEqual(i_wide["reason"], "smarkets_veto")
        # Sans pin_move et >=2 autres books >= odd -> shadow (consensus_against)
        d_cons, i_cons = policy.decide(tb, {"book": "Mystake", "sport": "foot", "choice": "ou2.5over",
                                            "alt_line": 1, "odd": 2.0,
                                            "others": {"Winamax": 2.05, "PMU": 2.02}})
        self.assertEqual(d_cons, "shadow")
        self.assertEqual(i_cons["reason"], "consensus_against")


class TestStake(unittest.TestCase):
    def test_shadow_zero_probe_small_live_floor(self):
        cs = scanner.compute_stake
        self.assertEqual(policy.stake_for("shadow", {}, .5, 2.0, 300, 3.0, cs), 0.0)
        probe = policy.stake_for("probe", {"post": None}, .5, 2.0, 300, 3.0, cs)
        self.assertEqual(probe, 1.0)
        live = policy.stake_for("live", {"post": 4.0}, .52, 2.0, 1000, 4.0, cs)
        self.assertGreaterEqual(live, 1.0)
        self.assertLessEqual(live, 0.02 * 1000)

    def test_stake_uses_expected_clv_not_nominal_ev(self):
        cs = scanner.compute_stake
        a = policy.stake_for("live", {"post": 1.0}, .6, 2.0, 1000, 20.0, cs)   # EV nominal 20 %
        b = policy.stake_for("live", {"post": 1.0}, .51, 2.0, 1000, 2.0, cs)
        self.assertEqual(a, b)


class TestDbPolicy(unittest.TestCase):
    def test_shadow_roundtrip(self):
        db.reset_all()
        r = {"match": "A vs B", "choice": "1", "sport": "basket", "book": "Mystake",
             "odd": 2.0, "p": .5, "ev": 3.0, "start": "2026-12-01T10:00:00Z"}
        db.log_alert(r, shadow=1)
        with db.conn() as c:
            self.assertEqual(c.execute("SELECT shadow FROM alert_log").fetchone()[0], 1)
        self.assertEqual(db.policy_rows(), [])      # pas de CLV encore

    def test_policy_rows_include_alert_level_probes_without_duplicates(self):
        db.reset_all()
        db.set_setting("min_ev", "2.0")
        db.log_alert({"match": "A vs B", "choice": "1", "sport": "basket", "book": "Unibet",
                      "odd": 2.0, "p": .5, "ev": 3.0, "start": "2026-12-01T10:00:00Z"})
        with db.conn() as c:
            c.execute("UPDATE alert_log SET clv=1.5, clv_late=0")
            ins = ("INSERT INTO probe_log(created_at, match, start_iso, sport, choice, book, "
                   "ev, clv, clv_late, alt_line) VALUES (?,?,?,?,?,?,?,?,?,?)")
            # candidat ANJ masque par le multi-book, au niveau alerte -> inclus
            c.execute(ins, (1, "C vs D", "2026-12-01T12:00:00Z", "basket", "1", "Unibet",
                            2.5, 2.0, 0, 0))
            # meme pari que l'alerte -> pas de doublon
            c.execute(ins, (1, "A vs B", "2026-12-01T10:00:00Z", "basket", "1", "Unibet",
                            3.0, 1.5, 0, 0))
            # sous min_ev -> exclu (population differente)
            c.execute(ins, (1, "E vs F", "2026-12-01T14:00:00Z", "basket", "1", "Unibet",
                            1.0, -5.0, 0, 0))
            # CLV tardif -> exclu
            c.execute(ins, (1, "G vs H", "2026-12-01T16:00:00Z", "basket", "1", "Unibet",
                            2.5, 4.0, 1, 0))
        rows = db.policy_rows()
        self.assertEqual(len(rows), 2)
        self.assertEqual(sorted(round(r["clv"], 1) for r in rows), [1.5, 2.0])
        tb = policy.build_table(rows)
        self.assertEqual(tb["book"]["Unibet"]["n"], 2)


if __name__ == "__main__":
    unittest.main()
