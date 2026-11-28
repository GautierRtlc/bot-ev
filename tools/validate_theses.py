#!/usr/bin/env python3
"""Validation des hypotheses de l'audit Bot-Ev. A LANCER CHEZ VOUS (acces reseau requis).

Usage :
    python tools/validate_theses.py [--db data/bets.db] [--no-net] > rapport.md

Lecture seule : aucune ecriture en base, aucune requete vers les books FR.
Appels reseau : Pinnacle guest (2 lectures) et ESPN (statuts HTTP). Collez le
rapport dans la conversation pour analyse.
Dependances : requests (deja requis par le bot), rapidfuzz (optionnel).
"""
import argparse
import json
import math
import os
import sqlite3
import sys
import time

APP = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app")
sys.path.insert(0, APP)

UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/130.0"}


def h(t):
    print(f"\n## {t}\n")


# ---------------------------------------------------------------- 1. environnement
def check_env():
    h("1. Environnement")
    try:
        import rapidfuzz
        print(f"- rapidfuzz {rapidfuzz.__version__} : OK")
    except ImportError:
        print("- rapidfuzz ABSENT : le bot utilise le repli difflib (scores differents)")
    try:
        import scanner as sc
        for a, b in [("Barcelona", "Barcelona W"), ("Ajax", "Jong Ajax"),
                     ("Real Madrid", "Real Madrid Castilla"), ("Lyon", "Lyon U19")]:
            print(f"- {a!r} vs {b!r}: sim={sc.similarity(sc.norm(a), sc.norm(b)):.0f} "
                  f"tier=({sc.squad_tier(a)!r},{sc.squad_tier(b)!r})")
    except Exception as e:
        print(f"- import scanner impossible : {e}")


# ---------------------------------------------------------------- 2. Pinnacle / cache
def check_pinnacle():
    h("2. Pinnacle guest API : cle, cache CDN, fraicheur, EQUIVALENCE des variantes")
    import requests
    import scanner as sc
    from collections import Counter
    base = sc.PIN + "/sports/29/markets/straight"
    variants = ["?primaryOnly=false&withSpecials=false", "?withSpecials=false",
                "?primaryOnly=false&withSpecials=true", "?withSpecials=true", ""]
    print("| URL | HTTP | Cache | Age s | MB decompresse | MB transfere | parse s | ML/total/spread p0 | autres types |")
    print("|---|---|---|---|---|---|---|---|---|")
    ok = 0
    for q in variants:
        try:
            r = requests.get(base + q, headers=sc.PIN_HEADERS, timeout=60)
            ok += r.status_code == 200
            t0 = time.time()
            data = r.json()
            dt = time.time() - t0
            cnt = Counter((m.get("type"), m.get("period")) for m in data)
            used = {k: v for k, v in cnt.items()
                    if k[1] == 0 and k[0] in ("moneyline", "total", "spread")}
            other = sum(v for k, v in cnt.items() if k not in used)
            print(f"| {q or '(defaut)'} | {r.status_code} | {r.headers.get('CF-Cache-Status','-')} | "
                  f"{r.headers.get('Age','-')} | {len(r.content)/1e6:.1f} | "
                  f"{r.headers.get('Content-Length','?')} | {dt:.1f} | "
                  f"{sorted((k[0], v) for k, v in used.items())} | {other} |")
        except Exception as e:
            print(f"| {q or '(defaut)'} | ERR {type(e).__name__} | - | - | - | - | - | - | - |")
    print(f"\n- Cle guest valide : {'OUI' if ok else 'NON'}")
    print("- Si les comptes ML/total/spread sont IDENTIQUES entre variantes, les variantes "
          "`withSpecials=true` ne servent qu'a alourdir (octets, CPU) : on peut les retirer du pool.")


# ---------------------------------------------------------------- 3. ESPN reglement
ESPN = "https://site.api.espn.com/apis/site/v2/sports"
ENDPOINTS = {
    "foot": ["soccer/all"],
    "basket": ["basketball/nba", "basketball/mens-college-basketball",
               "basketball/euroleague", "basketball/fiba", "basketball/nbl",
               "basketball/wnba", "basketball/womens-college-basketball"],
    "hockey": ["hockey/nhl"], "rugby": ["rugby", "rugby/rugbyunion"],
    "tennis": ["tennis/atp", "tennis/wta"],
    "foot-us": ["football/nfl"], "mma": ["mma/ufc"], "baseball": ["baseball/mlb"],
}


def check_espn():
    h("3. ESPN : endpoints utilises par settle.py + statuts de fin de match")
    import requests
    from datetime import datetime, timedelta, timezone
    print("| sport | endpoint | HTTP | events |\n|---|---|---|---|")
    statuses = {}
    for sport, eps in ENDPOINTS.items():
        for ep in eps:
            try:
                r = requests.get(f"{ESPN}/{ep}/scoreboard", headers=UA, timeout=15)
                n = len(r.json().get("events", [])) if r.status_code == 200 else "-"
                print(f"| {sport} | {ep} | {r.status_code} | {n} |")
            except Exception as e:
                print(f"| {sport} | {ep} | ERR {type(e).__name__} | - |")
    # statuts de fin en foot sur les 10 derniers jours (prolongations / tirs au but ?)
    for d in range(1, 11):
        ds = (datetime.now(timezone.utc) - timedelta(days=d)).strftime("%Y%m%d")
        try:
            r = requests.get(f"{ESPN}/soccer/all/scoreboard?dates={ds}", headers=UA, timeout=15)
            for e in r.json().get("events", []):
                st = (e.get("status") or {}).get("type") or {}
                key = st.get("name", "?")
                statuses.setdefault(key, []).append(
                    f"{e.get('name')} {[c.get('score') for c in e['competitions'][0]['competitors']]}")
        except Exception:
            pass
    print("\nStatuts foot (10 j) :", {k: len(v) for k, v in statuses.items()})
    for k, v in statuses.items():
        if any(x in k for x in ("AET", "PEN", "EXTRA")):
            print(f"- {k} : exemples {v[:3]}  <- score = 90 min ou apres prolongations ?")


# ---------------------------------------------------------------- 4. base de donnees
def _mean_se(xs):
    n = len(xs)
    if n < 2:
        return (xs[0] if xs else float("nan")), float("nan")
    m = sum(xs) / n
    var = sum((x - m) ** 2 for x in xs) / (n - 1)
    return m, math.sqrt(var / n)


def analyse_db(path):
    h(f"4. Analyse de {path}")
    if not os.path.exists(path):
        print("- fichier introuvable")
        return
    c = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    c.row_factory = sqlite3.Row
    q = lambda s, *a: [dict(r) for r in c.execute(s, a)]

    tot = q("SELECT COUNT(*) n, SUM(clv IS NOT NULL) n_clv FROM alert_log")[0]
    print(f"- alertes : {tot['n']} dont {tot['n_clv']} avec CLV")

    rows = q("SELECT ev, clv, sport, book, choice, alt_line, tier FROM alert_log "
             "WHERE clv IS NOT NULL AND COALESCE(clv_late,0)=0")
    if rows:
        def bucket(ev):
            return "2-3" if ev < 3 else "3-5" if ev < 5 else "5-8" if ev < 8 else \
                   "8-15" if ev < 15 else "15+"
        print("\n### CLV par tranche d'EV nominal (moyenne +- erreur standard)\n")
        print("| EV nominal | n | EV moyen | CLV moyen | +- SE | % CLV>0 |\n|---|---|---|---|---|---|")
        for b in ("2-3", "3-5", "5-8", "8-15", "15+"):
            sub = [r for r in rows if bucket(r["ev"]) == b]
            if not sub:
                continue
            m, se = _mean_se([r["clv"] for r in sub])
            pos = 100 * sum(r["clv"] > 0 for r in sub) / len(sub)
            print(f"| {b} | {len(sub)} | {sum(r['ev'] for r in sub)/len(sub):.1f} | "
                  f"{m:+.2f} | {se:.2f} | {pos:.0f} |")
        # lambda : pente de CLV sur EV nominal (MCO sans constante et avec constante)
        xs, ys = [r["ev"] for r in rows], [r["clv"] for r in rows]
        mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
        sxx = sum((x - mx) ** 2 for x in xs)
        slope = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sxx if sxx else float("nan")
        print(f"\n- Regression CLV = a + lambda*EV : lambda = {slope:.2f}, "
              f"a = {my - slope * mx:+.2f}  (n={len(rows)})")
        print("  lambda ~ 1 : l'EV nominal est fiable ; lambda ~ 0 ou a << 0 : artefact.")

        print("\n### CLV par segment (n >= 15)\n\n| segment | n | CLV | +- SE |\n|---|---|---|---|")
        for key in ("sport", "book", "tier"):
            for v in sorted({r[key] for r in rows if r[key] is not None}, key=str):
                sub = [r["clv"] for r in rows if r[key] == v]
                if len(sub) >= 15:
                    m, se = _mean_se(sub)
                    print(f"| {key}={v} | {len(sub)} | {m:+.2f} | {se:.2f} |")
        for lab, cond in (("alt_line=1", lambda r: r["alt_line"] == 1),
                          ("O/U", lambda r: str(r["choice"]).startswith("ou")),
                          ("AH", lambda r: str(r["choice"]).startswith("ah"))):
            sub = [r["clv"] for r in rows if cond(r)]
            if len(sub) >= 15:
                m, se = _mean_se(sub)
                print(f"| {lab} | {len(sub)} | {m:+.2f} | {se:.2f} |")

    print("\n### Survie des alertes a 2 min")
    sv = q("SELECT COUNT(alive_2min) n, SUM(alive_2min) a FROM alert_log WHERE alive_2min IS NOT NULL")[0]
    if sv["n"]:
        print(f"- {sv['a']}/{sv['n']} vivantes ({100 * sv['a'] / sv['n']:.0f} %)")

    print("\n### Alertes annulees avant envoi (raisons)")
    for r in q("SELECT reason, COUNT(*) n FROM alert_skipped GROUP BY reason ORDER BY n DESC"):
        print(f"- {r['reason']} : {r['n']}")

    print("\n### Paris : couverture du reglement par sport")
    print("| sport | total | ouverts | ouverts > 48 h apres coup d'envoi |\n|---|---|---|---|")
    now = int(time.time())
    for r in q("SELECT sport, COUNT(*) n, SUM(status='open') o FROM bets GROUP BY sport"):
        late = q("SELECT COUNT(*) n FROM bets WHERE sport=? AND status='open' AND "
                 "start_iso!='' AND CAST(strftime('%s', replace(replace(start_iso,'T',' '),'Z','')) AS INTEGER) < ?",
                 r["sport"], now - 48 * 3600)[0]["n"]
        print(f"| {r['sport']} | {r['n']} | {r['o']} | {late} |")

    st = q("SELECT COUNT(*) n, SUM(stake) s, SUM(profit) p FROM bets WHERE status!='open'")[0]
    if st["n"]:
        print(f"\n- Regles : {st['n']} paris, mise {st['s']:.0f}, profit {st['p']:+.2f} "
              f"(ROI {100 * st['p'] / st['s']:+.1f} %). Variance : un ROI sur < 1000 paris "
              f"n'est PAS significatif ; se fier au CLV.")
    br = q("SELECT key, value FROM settings WHERE key IN ('bankroll','bankroll_base','max_ev','min_ev')")
    print("- Reglages :", {r["key"]: r["value"] for r in br})


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=os.path.join(APP, "..", "data", "bets.db"))
    ap.add_argument("--no-net", action="store_true", help="saute les tests reseau")
    a = ap.parse_args()
    print(f"# Rapport de validation Bot-Ev ({time.strftime('%Y-%m-%d %H:%M')})")
    check_env()
    if not a.no_net:
        for fn in (check_pinnacle, check_espn):
            try:
                fn()
            except Exception as e:
                print(f"\n(erreur {fn.__name__}: {e!r})")
    analyse_db(a.db)


if __name__ == "__main__":
    main()
