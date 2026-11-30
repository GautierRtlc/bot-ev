#!/usr/bin/env python3
"""[probe-anj] CLV des candidats ANJ sous le seuil d'alerte (table probe_log), lecture seule.
    python3 tools/probe_report.py --db data/bets.db
Lecture : un CLV moyen n'est exploitable qu'avec n >= 300 et une erreur-type < 0.5 ; comparer
aux alertes ANJ deja envoyees (alert_log) pour juger si baisser min_ev pour ces books a un sens."""
import argparse
import math
import sqlite3


def stat(xs):
    n = len(xs)
    if n == 0:
        return "n=0"
    m = sum(xs) / n
    se = (sum((x - m) ** 2 for x in xs) / (n - 1)) ** 0.5 / math.sqrt(n) if n > 1 else float("nan")
    return f"n={n:<4} CLV {m:+6.2f} +- {se:4.2f}  ({100*sum(x > 0 for x in xs)/n:.0f}% > 0)"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="data/bets.db")
    a = ap.parse_args()
    c = sqlite3.connect(f"file:{a.db}?mode=ro", uri=True)
    c.row_factory = sqlite3.Row
    rows = [dict(r) for r in c.execute("SELECT * FROM probe_log")]
    done = [r for r in rows if r["clv"] is not None and not r["clv_late"]]
    print(f"probe_log : {len(rows)} lignes, {len(done)} avec CLV, "
          f"{sum(1 for r in rows if r['clv_missed'])} abandonnees\n")

    def mkt(ch):
        return "ou" if ch.startswith("ou") else "ah" if ch.startswith("ah") else "ml"
    groups = {
        "book": lambda r: r["book"], "sport": lambda r: r["sport"], "marche": lambda r: mkt(r["choice"]),
        "tranche EV": lambda r: ("0.5-1" if r["ev"] < 1 else "1-1.5" if r["ev"] < 1.5 else
                                 "1.5-2" if r["ev"] < 2 else ">=2 (niveau alerte)"),
        "ligne alt": lambda r: "alt" if r["alt_line"] else "principale",
    }
    print("TOUS", stat([r["clv"] for r in done]))
    for name, fn in groups.items():
        print(f"\n-- par {name}")
        for k in sorted({fn(r) for r in done}):
            print(f"  {k:<12}{stat([r['clv'] for r in done if fn(r) == k])}")
    try:
        al = [dict(r) for r in c.execute(
            "SELECT book, clv FROM alert_log WHERE clv IS NOT NULL AND COALESCE(clv_late,0)=0 "
            "AND book != 'Mystake'")]
        print("\n-- reference : alertes ANJ deja envoyees (>= min_ev)", stat([r["clv"] for r in al]))
    except sqlite3.OperationalError:
        pass


if __name__ == "__main__":
    main()
