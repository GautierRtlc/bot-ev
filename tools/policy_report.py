#!/usr/bin/env python3
"""Suivi de la politique, a relancer chaque semaine :
    python tools/policy_report.py --db data/bets.db [--fade]
1) CLV par segment + decision courante ; 2) backtest pas-a-pas (sans voir le futur) ;
3) --fade : CLV de l'AUTRE cote chez les books francais (table fade_log, collecte ombre).
Lecture seule."""
import argparse, os, sqlite3, sys, time
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))
import policy  # noqa: E402


def se(xs):
    n = len(xs)
    if n < 2:
        return float("nan")
    m = sum(xs) / n
    return (sum((x - m) ** 2 for x in xs) / (n - 1) / n) ** .5


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="data/bets.db")
    ap.add_argument("--fade", action="store_true")
    a = ap.parse_args()
    c = sqlite3.connect(f"file:{a.db}?mode=ro", uri=True)
    c.row_factory = sqlite3.Row
    cols = {r[1] for r in c.execute("PRAGMA table_info(alert_log)")}
    extra = ", pin_move_now" if "pin_move_now" in cols else ""
    pm_col = ", pin_move" if "pin_move" in cols else ""
    rows = [dict(r) for r in c.execute(
        f"SELECT created_at, start_iso, book, sport, choice, alt_line, clv{pm_col}{extra} "
        "FROM alert_log WHERE clv IS NOT NULL AND COALESCE(clv_late,0)=0 ORDER BY created_at")]
    from datetime import datetime
    for r in rows:
        try:
            r["start_ts"] = datetime.fromisoformat(r["start_iso"].replace("Z", "+00:00")).timestamp()
        except Exception:
            r["start_ts"] = r["created_at"] + 3600
    print(f"# Politique : {len(rows)} alertes avec CLV\n")
    tb = policy.build_table(rows)
    print("| segment | n | CLV | attendu | +- | steam n / attendu | decision (steam) |\n|---|---|---|---|---|---|---|")
    for k, t in sorted(tb["seg"].items(), key=lambda kv: -kv[1]["post"]):
        if t["n"] < 10:
            continue
        ch = {"ml": "1", "ou": "ou0over", "ah": "ah0home"}[k[2]]
        dec, _ = policy.decide(tb, {"book": k[0], "sport": k[1], "choice": ch, "alt_line": k[3], "pin_move": 1.0})
        ts = tb.get("seg_steam", {}).get(k)
        st_s = f"{ts['n']} / {ts['post']:+.2f}" if ts else "-"
        print(f"| {'/'.join(map(str, k))} | {t['n']} | {t['mean']:+.2f} | {t['post']:+.2f} | "
              f"{t['post_se']:.2f} | {st_s} | {dec} |")
    if len(rows) > 200:
        t0 = rows[0]["created_at"] + 2 * 86400
        res = {"live": [], "probe": [], "shadow": []}
        for r in rows:
            if r["created_at"] < t0:
                continue
            h = [x for x in rows if x["start_ts"] < r["created_at"]]
            if len(h) < 150:
                continue
            d, _ = policy.decide(policy.build_table(h), r)
            res[d].append(r["clv"])
        print("\n## Backtest pas-a-pas (CLV hors-echantillon)\n")
        for k, v in res.items():
            if v:
                print(f"- {k}: n={len(v)} CLV {sum(v)/len(v):+.2f} +- {se(v):.2f}")
    if a.fade:
        print("\n## Collecte 'autre cote' (books francais)\n")
        try:
            f = [dict(r) for r in c.execute(
                "SELECT f.fb_book, f.fb_odd, f.sport, a.closing_fair, a.alt_line FROM fade_log f "
                "JOIN alert_log a ON a.match=f.match AND a.choice=f.src_choice AND a.book=f.src_book "
                "WHERE a.closing_fair IS NOT NULL AND COALESCE(a.clv_late,0)=0")]
        except sqlite3.OperationalError:
            f = []
            print("(table fade_log absente : lancer d'abord la nouvelle version du bot)")
        by = {}
        for r in f:
            by.setdefault(r["fb_book"], []).append((r["fb_odd"] * (1 - 1 / r["closing_fair"]) - 1) * 100)
        print("| book | n | CLV autre cote | +- |\n|---|---|---|---|")
        for b, xs in by.items():
            print(f"| {b} | {len(xs)} | {sum(xs)/len(xs):+.2f} | {se(xs):.2f} |")
        if not by:
            print("(pas encore de lignes avec cloture : laisser tourner quelques jours)")


if __name__ == "__main__":
    main()
