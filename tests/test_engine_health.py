"""Le moteur ne doit jamais devenir silencieux sur une donnee Pinnacle vide."""
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
os.environ.setdefault("DB_PATH", os.path.join(tempfile.mkdtemp(), "t.db"))

import engine  # noqa: E402


def _engine(games=None):
    e = engine.Engine.__new__(engine.Engine)
    e.pin_games = list(games or [])
    e.pin_loaded_at = 0.0
    e._pin_empty_since = None
    e._pin_alerted = False
    e.last_cycle = None
    e.on_system = mock.Mock()
    return e


class TestRefreshPinnacle(unittest.TestCase):
    @mock.patch.object(engine.scanner, "load_pinnacle", return_value=[])
    def test_empty_refresh_keeps_last_games(self, load):
        e = _engine([{"id": 1}, {"id": 2}])
        e._refresh_pinnacle(["foot"])
        self.assertEqual(len(e.pin_games), 2)
        self.assertIsNotNone(e._pin_empty_since)
        self.assertGreater(e.pin_loaded_at, 0)

    @mock.patch.object(engine.scanner, "load_pinnacle")
    def test_recovery_restores_games_and_notifies(self, load):
        e = _engine([{"id": 1}])
        load.return_value = []
        e._refresh_pinnacle(["foot"])
        load.return_value = [{"id": 9}, {"id": 10}, {"id": 11}]
        e._refresh_pinnacle(["foot"])
        self.assertEqual(len(e.pin_games), 3)
        self.assertIsNone(e._pin_empty_since)
        e.on_system.assert_called_once()
        self.assertIn("Pinnacle de retour", e.on_system.call_args.args[0])

    @mock.patch.object(engine.scanner, "load_pinnacle", return_value=[])
    def test_long_outage_alerts_once(self, load):
        e = _engine([{"id": 1}])
        e._refresh_pinnacle(["foot"])
        e._pin_empty_since = time.time() - engine.BOOK_SILENT_S - 1
        e._refresh_pinnacle(["foot"])
        e._refresh_pinnacle(["foot"])
        self.assertEqual(e.on_system.call_count, 1)
        self.assertTrue(e._pin_alerted)


class TestHeartbeat(unittest.TestCase):
    def test_heartbeat_updates_last_cycle(self):
        e = _engine([{"id": 1}])
        e._heartbeat("pause")
        self.assertIsNotNone(e.last_cycle)


if __name__ == "__main__":
    unittest.main()
