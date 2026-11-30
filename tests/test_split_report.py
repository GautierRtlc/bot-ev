"""split_stake (une seule division) et probe_report sans double comptage."""
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(__file__)
sys.path.insert(0, os.path.join(HERE, "..", "app"))
os.environ.setdefault("DB_PATH", os.path.join(tempfile.mkdtemp(), "t.db"))

import scanner  # noqa: E402


class TestSplit(unittest.TestCase):
    def test_split(self):
        self.assertEqual(scanner.split_stake(1.5, 1), 1.5)
        self.assertEqual(scanner.split_stake(1.5, 2), 1.0)      # plancher MIN_STAKE
        self.assertEqual(scanner.split_stake(6.0, 2), 3.0)
        self.assertEqual(scanner.split_stake(5.0, 2), 2.5)
        self.assertEqual(scanner.split_stake(0, 2), 0)

    def test_split_applied_once_is_not_idempotent(self):
        # garde-fou documentaire : diviser deux fois change le resultat -> une seule division
        self.assertNotEqual(scanner.split_stake(scanner.split_stake(8.0, 2), 2), scanner.split_stake(8.0, 2))


class TestReportDedup(unittest.TestCase):
    def test_probe_rows_already_alerted_are_excluded(self):
        d = tempfile.mkdtemp()
        path = os.path.join(d, "r.db")
        c = sqlite3.connect(path)
        c.execute("CREATE TABLE alert_log(id INTEGER PRIMARY KEY, match TEXT, choice TEXT, book TEXT, odd REAL, "
                  "clv REAL, clv_late INTEGER, shadow INTEGER, others TEXT, pin_move REAL)")
        c.execute("CREATE TABLE probe_log(id INTEGER PRIMARY KEY, match TEXT, choice TEXT, book TEXT, sport TEXT, "
                  "odd REAL, ev REAL, clv REAL, clv_late INTEGER DEFAULT 0, clv_missed INTEGER DEFAULT 0, "
                  "alt_line INTEGER, others TEXT, pin_move REAL)")
        c.execute("INSERT INTO alert_log(match, choice, book, odd, clv, clv_late, shadow) "
                  "VALUES ('A vs B','1','Winamax',2.0,1.0,0,0)")
        c.execute("INSERT INTO probe_log(match, choice, book, sport, odd, ev, clv) VALUES ('A vs B','1','Winamax','foot',2.0,3,1.0)")
        c.execute("INSERT INTO probe_log(match, choice, book, sport, odd, ev, clv) VALUES ('C vs D','2','PMU','foot',2.0,1,-1.0)")
        c.commit(); c.close()
        out = subprocess.run([sys.executable, os.path.join(HERE, "..", "tools", "probe_report.py"), "--db", path],
                             capture_output=True, text=True).stdout
        self.assertIn("1 lignes propres (1 deja alertees, exclues)", out)
        self.assertIn("TOUS n=1", out)


if __name__ == "__main__":
    unittest.main()
