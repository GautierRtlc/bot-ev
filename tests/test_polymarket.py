"""Tests du client Polymarket (parsing local, sans reseau) :
python -m unittest discover -s tests -v"""
import os, sys, time, unittest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
os.environ.setdefault("DB_PATH", os.path.join(os.path.dirname(__file__), "unused.db"))
import polymarket  # noqa: E402


def _ev(markets, home="Bucks", away="Grizzlies"):
    return {"home": home, "away": away, "fhome": home.lower(),
            "faway": away.lower(), "markets": markets}


def _mk(kind, question, outs, prices, liq=5000.0, spread=0.01):
    return {"sportsMarketType": kind, "question": question,
            "outcomes": outs, "outcomePrices": prices,
            "liquidity": liq, "spread": spread}


class TestParse(unittest.TestCase):
    def test_moneyline_two_way(self):
        ev = _ev([_mk("moneyline", "Bucks vs Grizzlies",
                      ["Bucks", "Grizzlies"], ["0.22", "0.78"])])
        q = polymarket.parse_event_quote(ev, "basket", "1")
        self.assertAlmostEqual(q["p"], 0.22, places=3)
        self.assertAlmostEqual(q["fair"], 1 / 0.22, places=2)
        self.assertAlmostEqual(polymarket.parse_event_quote(ev, "basket", "2")["p"], 0.78)

    def test_low_liquidity_or_wide_spread_rejected(self):
        ev = _ev([_mk("moneyline", "Bucks vs Grizzlies",
                      ["Bucks", "Grizzlies"], ["0.5", "0.5"], liq=10)])
        self.assertIsNone(polymarket.parse_event_quote(ev, "basket", "1"))
        ev = _ev([_mk("moneyline", "Bucks vs Grizzlies",
                      ["Bucks", "Grizzlies"], ["0.5", "0.5"], spread=0.10)])
        self.assertIsNone(polymarket.parse_event_quote(ev, "basket", "1"))

    def test_total_line_exact(self):
        ev = _ev([_mk("totals", "Total Points O/U 220.5", ["Over", "Under"],
                      ["0.55", "0.45"])])
        self.assertAlmostEqual(
            polymarket.parse_event_quote(ev, "basket", "ou220.5over")["p"], 0.55)
        self.assertIsNone(polymarket.parse_event_quote(ev, "basket", "ou221.5over"))

    def test_spread_home_away(self):
        ev = _ev([_mk("spreads", "Spread: Bucks (-4.5)", ["Bucks", "Grizzlies"],
                      ["0.5", "0.5"])])
        self.assertAlmostEqual(
            polymarket.parse_event_quote(ev, "basket", "ah-4.5home")["p"], 0.5)
        self.assertIsNone(polymarket.parse_event_quote(ev, "basket", "ah-3.5home"))

    def test_network_cooldown(self):
        old = polymarket._down_until
        try:
            polymarket._down_until = time.time() + 60
            with self.assertRaises(RuntimeError):
                polymarket._get("/events")
        finally:
            polymarket._down_until = old


if __name__ == "__main__":
    unittest.main()
