"""Tests de non-regression des correctifs d'audit P1/P2."""
import asyncio
import logging
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
_tmp = tempfile.mkdtemp()
os.environ.setdefault("DB_PATH", os.path.join(_tmp, "t.db"))

import db       # noqa: E402
import engine   # noqa: E402
import policy   # noqa: E402
import scanner  # noqa: E402

try:
    import bot  # noqa: E402
except ImportError:
    bot = None


class TestAuditFixes(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._orig_db = db.DB_PATH
        db.DB_PATH = os.path.join(self._tmp.name, "test.db")
        db.init()

    def tearDown(self):
        db.DB_PATH = self._orig_db
        self._tmp.cleanup()

    def test_tennis_ah_is_ignored_in_find_candidates(self):
        eng = engine.Engine(on_value=lambda _x: None, get_settings=lambda: {})
        e = {"home": "A", "away": "B", "markets": {"ah": {1.5: {"home": 1.94, "away": 1.94}}}}
        pin = {"probs": {}, "pin_odds": {}, "ah": {1.5: {"p_home": 0.61, "p_away": 0.39, "odd_home": 1.60}}}
        self.assertEqual(eng._find_candidates("tennis", "Winamax", e, pin, 1.0, 300.0, 12.0, "m1"), [])

    def test_freebet_refuses_mystake(self):
        eng = engine.Engine(on_value=lambda _x: None, get_settings=lambda: {})
        eng._last_snaps = {
            "basket": {
                "Mystake": {
                    1: {"home": "A", "away": "B", "nhome": "a", "naway": "b",
                        "start_ts": 9999999999, "url": "",
                        "markets": {"main": {"1": 4.0, "2": 1.3}}},
                },
                "Winamax": {
                    2: {"home": "A", "away": "B", "nhome": "a", "naway": "b",
                        "start_ts": 9999999999, "url": "",
                        "markets": {"main": {"1": 3.5, "2": 1.4}}},
                },
            }
        }
        self.assertEqual(eng.find_freebets(target_book="Mystake", stake=20), [])

    def test_freebet_dedup_per_match_and_cycle_cache(self):
        eng = engine.Engine(on_value=lambda _x: None, get_settings=lambda: {})
        ts = time.time() + 3600

        def entry(ou):
            return {"home": "A", "away": "B", "nhome": "a", "naway": "b",
                    "start_ts": ts, "url": "", "markets": {"ou": ou}}

        eng._last_snaps = {"basket": {
            "Winamax": {"k": entry({160.5: {"over": 2.5, "under": 1.7},
                                    161.5: {"over": 2.3, "under": 1.8}})},
            "PMU": {"k": entry({160.5: {"over": 1.8, "under": 2.2},
                                161.5: {"over": 1.9, "under": 1.9}})},
        }}
        fbs = eng.find_freebets(target_book="Winamax", stake=20.0, min_rate=55.0)
        # Deux lignes O/U adjacentes du meme match -> une seule (la meilleure).
        self.assertEqual(len(fbs), 1)
        self.assertAlmostEqual(fbs[0]["rate"], (2.5 - 1) * (1 - 1 / 2.2) * 100, places=2)
        self.assertEqual(fbs[0]["hd_book"], "PMU")
        self.assertIn(("Winamax", 20.0, 55.0, 5), eng._fb_cache["data"])
        # Modification du snapshot sans nouveau cycle : le cache reste utilise.
        for line in eng._last_snaps["basket"]["PMU"]["k"]["markets"]["ou"].values():
            line["under"] = 1.5
        cached = eng.find_freebets(target_book="Winamax", stake=20.0, min_rate=55.0)
        self.assertAlmostEqual(cached[0]["rate"], fbs[0]["rate"], places=6)
        # Nouveau cycle moteur : le cache est invalide et le resultat recalcule.
        eng._snaps_gen += 1
        self.assertEqual(eng.find_freebets(target_book="Winamax", stake=20.0, min_rate=55.0), [])

    def test_alert_counts_excludes_shadow(self):
        db.log_alert({"match": "A vs B", "sport": "foot", "choice": "1",
                      "book": "Winamax", "odd": 2.0, "ev": 4.0}, shadow=0)
        db.log_alert({"match": "C vs D", "sport": "foot", "choice": "2",
                      "book": "Winamax", "odd": 2.0, "ev": 10.0}, shadow=1)
        counts = db.alert_counts(0)
        self.assertEqual(counts["n"], 1)
        self.assertAlmostEqual(counts["avg_ev"], 4.0)
        self.assertEqual(counts["shadow_n"], 1)

    def test_settle_bet_rounds_profit_and_keeps_bankroll_invariant(self):
        base = float(db.get_setting("bankroll"))
        r = {"rencid": 1, "choice": "1", "sport": "foot", "match": "A vs B",
             "league": "", "sel": "A", "odd": 1.675, "book": "Winamax",
             "p": 0.62, "ev": 3.8, "start": ""}
        bid1 = db.add_bet(r, 1.0)
        bid2 = db.add_bet(r, 1.0)
        p1 = db.settle_bet(bid1, "won")
        p2 = db.settle_bet(bid2, "won")
        self.assertEqual(p1, 0.68)
        self.assertEqual(p2, 0.68)
        br = float(db.get_setting("bankroll"))
        self.assertAlmostEqual(br, base + p1 + p2, places=2)

    def test_settle_choice_pushes_return_void(self):
        self.assertEqual(scanner.settle_choice("ou2.0over", (1, 1)), "void")
        self.assertEqual(scanner.settle_choice("ou2.0under", (1, 1)), "void")
        self.assertEqual(scanner.settle_choice("ah-1.0home", (2, 1)), "void")
        self.assertEqual(scanner.settle_choice("ah-1.0away", (2, 1)), "void")

    def test_policy_decide_sets_shadow_reason_for_clv_neg(self):
        table = {
            "seg": {("Winamax", "foot", "ml", 0): {"n": 50, "mean": -2.0, "post": -1.5, "post_se": 0.3}},
            "book": {"Winamax": {"n": 120, "mean": -1.0}},
            "book_sport": {("Winamax", "foot"): {"n": 120, "mean": -1.0}},
            "seg_steam": {}, "book_sport_steam": {},
            "tau": 1.0, "prior_min_n": 100, "bs_prior_min_n": 40, "steam_min_move": 0.5,
        }
        r = {"book": "Winamax", "sport": "foot", "choice": "1", "pin_move": 2.0, "odd": 2.0}
        st = {"policy_mode": "explore", "policy_thr": 0.3, "policy_min_n": 30,
              "steam_min_move": 0.5, "steam_max_move": 15.0}
        dec, info = policy.decide(table, r, st)
        self.assertEqual(dec, "shadow")
        self.assertEqual(info.get("reason"), "clv_neg")

    def test_reset_all_drops_alert_skipped(self):
        db.log_skip({"match": "A vs B", "sport": "foot", "choice": "1",
                     "book": "Winamax", "odd": 2.0, "ev": 3.0}, "value")
        db.reset_all()
        with db.conn() as c:
            n = c.execute("SELECT COUNT(*) FROM alert_skipped").fetchone()[0]
        self.assertEqual(n, 0)

    def test_policy_lcb_and_probe_min_stake(self):
        table = {
            "seg": {("Winamax", "foot", "ml", 0): {"n": 40, "mean": 1.0, "post": 0.8, "post_se": 0.9}},
            "book": {"Winamax": {"n": 120, "mean": 0.5}},
            "book_sport": {("Winamax", "foot"): {"n": 120, "mean": 0.5}},
            "seg_steam": {}, "book_sport_steam": {},
            "tau": 1.0, "prior_min_n": 100, "bs_prior_min_n": 40, "steam_min_move": 0.5,
        }
        r = {"book": "Winamax", "sport": "foot", "choice": "1", "pin_move": 2.0, "odd": 2.0}
        st = {"policy_mode": "explore", "policy_thr": 0.3, "policy_min_n": 30,
              "steam_min_move": 0.5, "steam_max_move": 15.0, "policy_lcb_k": 1.0}
        dec, info = policy.decide(table, r, st)
        self.assertEqual(dec, "shadow")
        self.assertEqual(info.get("reason"), "clv_neg")
        # Petit edge mais LCB positif : live (le seuil et la borne basse sont deux
        # conditions distinctes ; exiger post - k*SE >= seuil masquait tout).
        table["seg"][("Winamax", "foot", "ml", 0)].update({"post": 0.31, "post_se": 0.42})
        st["policy_lcb_k"] = 0.5
        dec, info = policy.decide(table, r, st)
        self.assertEqual(dec, "live")
        # Sous le seuil ou avec une borne basse negative : shadow.
        table["seg"][("Winamax", "foot", "ml", 0)].update({"post": 0.25, "post_se": 0.10})
        dec, _ = policy.decide(table, r, st)
        self.assertEqual(dec, "shadow")
        table["seg"][("Winamax", "foot", "ml", 0)].update({"post": 0.31, "post_se": 0.80})
        dec, _ = policy.decide(table, r, st)
        self.assertEqual(dec, "shadow")

        # probe_min_stake differentiates probes from live 1 EUR floor and never exceeds min_stake
        st_probe = policy.stake_for("probe", {"post": None}, 0.5, 2.0, 300, 3.0,
                                    scanner.compute_stake, min_stake=1.0,
                                    probe_mult=0.25, probe_min_stake=0.5)
        self.assertEqual(st_probe, 0.5)
        st_clamped = policy.stake_for("probe", {"post": None}, 0.5, 2.0, 300, 3.0,
                                      scanner.compute_stake, min_stake=1.0,
                                      probe_mult=1.0, probe_min_stake=2.0)
        self.assertEqual(st_clamped, 1.0)
        # Fort Kelly sur un probe : la mise reste plafonnee au plancher live (1 EUR)
        st_high = policy.stake_for("probe", {"post": 20.0}, 0.55, 2.0, 300, 30.0,
                                   scanner.compute_stake, min_stake=1.0,
                                   probe_mult=1.0, probe_min_stake=0.5)
        self.assertEqual(st_high, 1.0)
        # Runtime defaults match approved configuration
        self.assertEqual(policy.DEFAULTS["policy_lcb_k"], 0.5)
        self.assertEqual(db.DEFAULT_SETTINGS["policy_lcb_k"], "0.5")
        self.assertEqual(db.DEFAULT_SETTINGS["probe_min_stake"], "0.5")
        self.assertEqual(db.DEFAULT_SETTINGS["steam_max_move"], "15.0")

    def test_log_probe_persists_pin_age_s(self):
        ok = db.log_probe({"choice": "1", "sport": "foot", "match": "A vs B",
                           "book": "Winamax", "odd": 2.0, "ev": 1.2, "pin_age_s": 12.5},
                          "ckage|Winamax")
        self.assertTrue(ok)
        with db.conn() as c:
            row = c.execute("SELECT pin_age_s FROM probe_log").fetchone()
        self.assertEqual(row["pin_age_s"], 12.5)

    def test_pending_alert_persists_and_marks_taken(self):
        r = {"match": "Guangdong vs Liaoning", "choice": "ou182.5over",
             "book": "Mystake", "sport": "basket", "sel": "Plus de 182.5",
             "odd": 1.87, "stake": 0.5, "start": "2026-12-31T12:00:00Z",
             "start_ts": 1798718400.0, "others": {"Winamax": 1.8}}
        db.save_pending_alert("abc", r)
        got, bet_id = db.get_pending_alert("abc")
        self.assertEqual(got["match"], r["match"])
        self.assertEqual(got["others"], r["others"])
        self.assertIsNone(bet_id)
        db.mark_pending_taken("abc", 245)
        got, bet_id = db.get_pending_alert("abc")
        self.assertEqual(bet_id, 245)
        self.assertIsNone(db.get_pending_alert("absent")[0])


@unittest.skipIf(bot is None, "python-telegram-bot non installe")
class TestBotHandlers(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._orig_db = db.DB_PATH
        db.DB_PATH = os.path.join(self._tmp.name, "test.db")
        db.init()
        bot.PENDING_ALERTS.clear()
        bot._TAKING_KEYS.clear()

    def tearDown(self):
        bot.PENDING_ALERTS.clear()
        bot._TAKING_KEYS.clear()
        db.DB_PATH = self._orig_db
        self._tmp.cleanup()

    def _fake_update(self, args=None):
        upd = mock.MagicMock()
        upd.message.reply_text = mock.AsyncMock()
        ctx = mock.MagicMock()
        ctx.args = args or []
        return upd, ctx

    def test_httpx_httpcore_silenced(self):
        self.assertGreaterEqual(logging.getLogger("httpx").level, logging.WARNING)
        self.assertGreaterEqual(logging.getLogger("httpcore").level, logging.WARNING)

    async def test_reset_db_aborts_when_backup_returns_none(self):
        upd, ctx = self._fake_update(["CONFIRM"])
        with mock.patch.object(db, "backup", return_value=None), \
             mock.patch.object(db, "reset_all") as m_reset:
            await bot.cmd_reset_db(upd, ctx)
            m_reset.assert_not_called()
        sent = upd.message.reply_text.call_args[0][0]
        self.assertIn("annulée", sent)

    async def test_set_validates_policy_lcb_k_and_probe_min_stake(self):
        self.assertIn("policy_lcb_k", bot.SETTABLE)
        self.assertIn("probe_min_stake", bot.SETTABLE)
        upd, ctx = self._fake_update(["policy_lcb_k", "-0.5"])
        await bot.cmd_set(upd, ctx)
        self.assertIn(">= 0", upd.message.reply_text.call_args[0][0])
        upd, ctx = self._fake_update(["probe_min_stake", "1.5"])
        await bot.cmd_set(upd, ctx)
        self.assertIn("0.1 et 1.0", upd.message.reply_text.call_args[0][0])
        upd, ctx = self._fake_update(["policy_lcb_k", "0.5"])
        await bot.cmd_set(upd, ctx)
        self.assertEqual(db.get_setting("policy_lcb_k"), "0.5")
        upd, ctx = self._fake_update(["probe_min_stake", "0.5"])
        await bot.cmd_set(upd, ctx)
        self.assertEqual(db.get_setting("probe_min_stake"), "0.5")

    async def test_freebet_command_rejects_mystake(self):
        upd, ctx = self._fake_update(["Mystake", "20"])
        with mock.patch.object(bot, "ENGINE", object()):
            await bot.cmd_freebet(upd, ctx)
        sent = upd.message.reply_text.call_args[0][0]
        self.assertIn("non autorisé", sent)
        self.assertNotIn("Mystake]", sent)

    async def test_take_refuses_started_match_and_double_click(self):
        # Fallback via start ISO string when start_ts is missing
        bot.PENDING_ALERTS["k1"] = {
            "match": "A vs B", "sport": "foot", "choice": "1",
            "book": "Winamax", "odd": 2.0, "stake": 5.0,
            "start": "2020-01-01T12:00:00Z",
        }
        upd = mock.MagicMock()
        q = upd.callback_query
        q.message.chat_id = bot.CHAT_ID
        q.from_user.id = bot.CHAT_ID
        q.data = "take|k1"
        q.answer = mock.AsyncMock()
        q.edit_message_text = mock.AsyncMock()
        q.message.text_html = "Alerte"
        ctx = mock.MagicMock()
        await bot.on_button(upd, ctx)
        self.assertIn("déjà commencé", q.edit_message_text.call_args[0][0])

        # Double-click guard
        bot.PENDING_ALERTS["k2"] = {
            "match": "C vs D", "sport": "foot", "choice": "1",
            "book": "Winamax", "odd": 2.0, "stake": 5.0,
            "start_ts": time.time() + 3600,
        }
        bot._TAKING_KEYS.add("k2")
        q.data = "take|k2"
        q.edit_message_text.reset_mock()
        await bot.on_button(upd, ctx)
        q.edit_message_text.assert_not_called()

    async def test_restart_and_post_shutdown_stop_engine_and_cancel_tasks(self):
        fake_eng = mock.MagicMock(running=True)
        upd, ctx = self._fake_update()
        with mock.patch.object(bot, "ENGINE", fake_eng):
            await bot.cmd_restart(upd, ctx)
        self.assertFalse(fake_eng.running)
        ctx.application.stop_running.assert_called_once()

        async def _sleeper():
            await asyncio.sleep(60)

        t = asyncio.create_task(_sleeper())
        bot._BG_TASKS.clear()
        bot._BG_TASKS.append(t)
        fake_eng.running = True
        with mock.patch.object(bot, "ENGINE", fake_eng):
            await bot.post_shutdown(ctx.application)
        self.assertFalse(fake_eng.running)
        self.assertTrue(t.cancelled())
        self.assertEqual(bot._BG_TASKS, [])


if __name__ == "__main__":
    unittest.main()
