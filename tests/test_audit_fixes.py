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
            "seg": {("Winamax", "foot", "ml"): {"n": 50, "mean": -2.0, "post": -1.5, "post_se": 0.3}},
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

    async def test_sbtake_refuses_started_match_and_double_click(self):
        bot.PENDING_ALERTS["sb1"] = {
            "match": "A vs B", "sport": "basket", "rencid": 1, "league": "",
            "profit": 2.0, "start": "2020-01-01T12:00:00Z",
            "legs": [{"choice": "1", "sel": "A", "odd": 2.1, "book": "Winamax", "stake_pct": 50},
                     {"choice": "2", "sel": "B", "odd": 2.1, "book": "PMU", "stake_pct": 50}],
        }
        upd = mock.MagicMock()
        q = upd.callback_query
        q.message.chat_id = bot.CHAT_ID
        q.from_user.id = bot.CHAT_ID
        q.data = "sbtake|sb1"
        q.answer = mock.AsyncMock()
        q.edit_message_text = mock.AsyncMock()
        q.message.text_html = "Surebet"
        ctx = mock.MagicMock()
        await bot.on_button(upd, ctx)
        self.assertIn("déjà commencé", q.edit_message_text.call_args[0][0])

        bot._TAKING_KEYS.add("sb1")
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
