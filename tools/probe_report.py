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
    # une ligne probe deja ALERTEE (meme match + choix + book dans alert_log, live ou ombre) est
    # exclue : sinon la meme selection serait comptee deux fois
    try:
        akeys = {(r[0], r[1], r[2]) for r in c.execute("SELECT match, choice, book FROM alert_log")}
    except sqlite3.OperationalError:
        akeys = set()
    dup = [r for r in rows if (r["match"], r["choice"], r["book"]) in akeys]
    rows = [r for r in rows if (r["match"], r["choice"], r["book"]) not in akeys]
    done = [r for r in rows if r["clv"] is not None and not r["clv_late"]]
    print(f"probe_log : {len(rows)} lignes propres ({len(dup)} deja alertees, exclues), "
          f"{len(done)} avec CLV, {sum(1 for r in rows if r['clv_missed'])} abandonnees\n")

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
    # --- [multi-book] hypothese « book en retard sur un mouvement » : le CLV depend-il du
    # mouvement recent de Pinnacle et de l'ecart avec les autres books ?
    feats = list(done)
    try:
        feats += [dict(r, src="alert") for r in c.execute(
            "SELECT book, choice, odd, clv, others, pin_move FROM alert_log WHERE clv IS NOT NULL "
            "AND COALESCE(clv_late,0)=0")]
    except sqlite3.OperationalError:
        pass
    import json as _json

    def gap(r):
        try:
            o = _json.loads(r.get("others") or "{}")
        except ValueError:
            return None
        return (r["odd"] / max(o.values()) - 1) * 100 if o else None

    mv = [r for r in feats if r.get("pin_move") is not None]
    print("\n== Mouvement Pinnacle recent (pin_move = variation % de la proba, ~10-20 min) ==")
    print(f"   (lignes avec pin_move : {len(mv)} / {len(feats)} ; probe_log hors doublons + alertes live et ombre)")
    for lab, f in (("Pinnacle a MONTE la selection (>= +1 %)", lambda r: r["pin_move"] >= 1),
                   ("stable (-1 % a +1 %)", lambda r: -1 < r["pin_move"] < 1),
                   ("Pinnacle a BAISSE la selection (<= -1 %)", lambda r: r["pin_move"] <= -1)):
        print(f"  {lab:<44}{stat([r['clv'] for r in mv if f(r)])}")
    gp = [r for r in feats if gap(r) is not None]
    print("\n== Ecart avec les autres books (cote / meilleure autre cote - 1) ==")
    print(f"   (lignes avec autres books : {len(gp)})")
    for lab, f in (("au-dessus des autres (> +2 %)", lambda g: g > 2),
                   ("proche (-2 % a +2 %)", lambda g: -2 <= g <= 2),
                   ("en dessous (< -2 %)", lambda g: g < -2)):
        print(f"  {lab:<44}{stat([r['clv'] for r in gp if f(gap(r))])}")
    both = [r for r in gp if r.get("pin_move") is not None and r["pin_move"] >= 1 and gap(r) > 0]
    print(f"\n  HYPOTHESE « book en retard » (Pinnacle monte ET book >= autres) : "
          f"{stat([r['clv'] for r in both])}")
    try:
        al = [dict(r) for r in c.execute(
            "SELECT book, clv FROM alert_log WHERE clv IS NOT NULL AND COALESCE(clv_late,0)=0 "
            "AND book != 'Mystake'")]
        print("\n-- reference : alertes ANJ deja envoyees (>= min_ev)", stat([r["clv"] for r in al]))
    except sqlite3.OperationalError:
        pass


if __name__ == "__main__":
    main()
