#!/usr/bin/env python3
"""Sondage leger The Odds API pour test de faisabilite (hors bot, aucune ecriture DB).

But : mesurer couverture (books ANJ + Pinnacle), fraicheur et cout en credits avant
de decider si l'API peut remplacer/completer les lectures directes.

Cle : variable d'environnement ODDS_API_KEY, sinon --key, sinon data/oddsapi.key.
Exemples :
    python tools/oddsapi_probe.py --list-sports
    python tools/oddsapi_probe.py --sport soccer_france_ligue_one
    python tools/oddsapi_probe.py --sport soccer_france_ligue_one --polls 3 --interval 60
    python tools/oddsapi_probe.py --sport basketball_euroleague --markets h2h

Cout : 1 credit par marche et par groupe de 10 bookmakers (1 appel odds avec les
5 books ci-dessous = 1 region). /sports est gratuit. Le script s'arrete seul quand
le budget --max-credits (defaut 30) ou le quota restant de la cle est atteint.
"""
import argparse
import gzip
import json
import math
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict

BASE = "https://api.the-odds-api.com/v4"
DEFAULT_BOOKS = ("winamax_fr", "pmu_fr", "betclic_fr", "unibet_fr", "pinnacle")
FR_BOOKS = ("winamax_fr", "pmu_fr", "betclic_fr", "unibet_fr")
BOOK_ALIASES = {
    "winamax_fr": "Winamax",
    "pmu_fr": "PMU",
    "betclic_fr": "Betclic",
    "unibet_fr": "Unibet",
    "pinnacle": "Pinnacle",
}
KEY_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "data", "oddsapi.key")


def credit_cost(markets, bookmakers):
    """Cout d'un appel /odds : 1 credit par marche et par groupe de 10 books."""
    n_mk = len(markets)
    n_bk = len(bookmakers)
    if n_mk == 0:
        return 0
    groups = max(1, math.ceil(n_bk / 10)) if n_bk else 1
    return n_mk * groups


def _get_json(url, timeout=25):
    req = urllib.request.Request(url, headers={
        "Accept": "application/json",
        "Accept-Encoding": "gzip",
        "User-Agent": "bot-ev-oddsapi-probe/1.0",
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            if resp.headers.get("Content-Encoding") == "gzip":
                raw = gzip.decompress(raw)
            headers = {k.lower(): v for k, v in resp.headers.items()}
            return json.loads(raw.decode("utf-8")), headers
    except urllib.error.HTTPError as e:
        body = ""
        try:
            body = e.read().decode("utf-8", "replace")[:300]
        except Exception:
            pass
        raise RuntimeError(f"HTTP {e.code}: {body}") from e


def _ts(value, default=None):
    """Timestamp API (unix ou ISO 8601) -> float."""
    if value is None:
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        pass
    s = str(value).strip().replace("Z", "+00:00")
    try:
        from datetime import datetime
        return datetime.fromisoformat(s).timestamp()
    except ValueError:
        return default


def _market_keys(mk):
    return [m.get("key") for m in (mk.get("markets") or []) if m.get("key")]


def _book_age(bm, now):
    ages = []
    lu = _ts(bm.get("last_update"))
    if lu is not None:
        ages.append(max(0.0, now - lu))
    for mk in bm.get("markets") or []:
        mlu = _ts(mk.get("last_update"))
        if mlu is not None:
            ages.append(max(0.0, now - mlu))
    return min(ages) if ages else None


def _has_link(obj):
    """includeLinks : lien au niveau bookmaker, marche ou outcome."""
    if not isinstance(obj, dict):
        return False
    if obj.get("link"):
        return True
    for mk in obj.get("markets") or []:
        if mk.get("link"):
            return True
        for o in mk.get("outcomes") or []:
            if o.get("link"):
                return True
    return False


def parse_odds_payload(sport, payload, now=None):
    """Statistiques de couverture/fraicheur d'une reponse /odds (testable hors reseau)."""
    now = time.time() if now is None else float(now)
    events = payload if isinstance(payload, list) else []
    per_book = defaultdict(lambda: {"events": 0, "markets": defaultdict(int), "ages": []})
    per_market = defaultdict(int)
    events_fr = 0
    events_pin = 0
    events_links = 0
    live = 0
    samples = []
    fr_set = set(FR_BOOKS)
    for ev in events:
        books = ev.get("bookmakers") or []
        keys = [b.get("key") for b in books if b.get("key")]
        if any(k in fr_set for k in keys):
            events_fr += 1
        if "pinnacle" in keys:
            events_pin += 1
        if any(_has_link(b) for b in books):
            events_links += 1
        ct = _ts(ev.get("commence_time"))
        if ct is not None and ct <= now:
            live += 1
        ev_markets = set()
        for bm in books:
            key = bm.get("key")
            if not key:
                continue
            st = per_book[key]
            st["events"] += 1
            mks = _market_keys(bm)
            for mk in mks:
                st["markets"][mk] += 1
                per_market[mk] += 1
                ev_markets.add(mk)
            age = _book_age(bm, now)
            if age is not None:
                st["ages"].append(age)
        if len(samples) < 6:
            samples.append({
                "match": f"{ev.get('home_team', '?')} vs {ev.get('away_team', '?')}",
                "commence": ct,
                "books": keys,
                "markets": sorted(ev_markets),
            })
    book_summary = {}
    for key, st in sorted(per_book.items()):
        ages = sorted(st["ages"])
        book_summary[key] = {
            "events": st["events"],
            "markets": dict(sorted(st["markets"].items())),
            "age_median_s": round(ages[len(ages) // 2], 1) if ages else None,
            "age_max_s": round(ages[-1], 1) if ages else None,
        }
    return {
        "sport": sport,
        "events": len(events),
        "events_with_fr": events_fr,
        "events_with_pinnacle": events_pin,
        "events_with_links": events_links,
        "live_events": live,
        "market_rows": dict(sorted(per_market.items())),
        "books": book_summary,
        "samples": samples,
    }


def fetch_odds(key, sport, markets, bookmakers, use_links=True, timeout=25):
    params = {
        "apiKey": key,
        "bookmakers": ",".join(bookmakers),
        "markets": ",".join(markets),
        "oddsFormat": "decimal",
        "dateFormat": "unix",
    }
    if use_links:
        params["includeLinks"] = "true"
    url = f"{BASE}/sports/{urllib.parse.quote(sport)}/odds/?" + urllib.parse.urlencode(params)
    payload, headers = _get_json(url, timeout=timeout)
    return payload, headers


def fetch_sports(key, timeout=25):
    url = f"{BASE}/sports/?apiKey={urllib.parse.quote(key)}"
    payload, headers = _get_json(url, timeout=timeout)
    return payload, headers


def filter_active_sports(sports):
    """Sports en saison, regroupes par grand groupe (foot, basket, tennis, mma)."""
    out = defaultdict(list)
    for s in sports or []:
        if not s.get("active") or s.get("has_outrights"):
            continue
        out[s.get("group", "?")].append(s.get("key"))
    return {g: sorted(ks) for g, ks in sorted(out.items())}


def resolve_key(args):
    key = args.key or os.environ.get("ODDS_API_KEY")
    if not key and os.path.isfile(KEY_FILE):
        try:
            with open(KEY_FILE, encoding="utf-8") as f:
                key = f.read().strip()
        except OSError:
            key = None
    return (key or "").strip()


def _int_header(headers, name):
    try:
        return int(float(headers.get(name)))
    except (TypeError, ValueError):
        return None


def _fmt_age(v):
    if v is None:
        return "n/a"
    if v < 120:
        return f"{v:.0f}s"
    return f"{v / 60:.1f}min"


def print_sports(sports):
    active = filter_active_sports(sports)
    print(f"Sports actifs : {sum(len(v) for v in active.values())} (endpoint gratuit)")
    for group, keys in active.items():
        print(f"\n[{group}] ({len(keys)})")
        for k in keys:
            print("  " + k)


def print_summary(sport, summary, credits, polls, remaining, used):
    print(f"\n=== {sport} | appel #{polls} | cout {credits} credits "
          f"(restant {remaining}, utilise {used}) ===")
    print(f"Evenements: {summary['events']} "
          f"(FR>=1: {summary['events_with_fr']}, Pinnacle: {summary['events_with_pinnacle']}, "
          f"live: {summary['live_events']}, liens: {summary['events_with_links']})")
    print("Marches (lignes book x event): " + (
        ", ".join(f"{k}={v}" for k, v in summary["market_rows"].items()) or "aucun"))
    print("Books:")
    for key, st in summary["books"].items():
        label = BOOK_ALIASES.get(key, key)
        mks = ", ".join(f"{m}={n}" for m, n in st["markets"].items()) or "-"
        print(f"  {key:<14} {label:<8} ev={st['events']:<3} age med={_fmt_age(st['age_median_s'])} "
              f"max={_fmt_age(st['age_max_s'])} | {mks}")
    missing = [b for b in DEFAULT_BOOKS if b not in summary["books"]]
    if missing:
        print("  absents: " + ", ".join(missing))
    for s in summary["samples"][:3]:
        print(f"  ex: {s['match']} | books={len(s['books'])} | mk={','.join(s['markets'])}")


def main(argv=None):
    ap = argparse.ArgumentParser(description="Sondage The Odds API (test de faisabilite)")
    ap.add_argument("--key", help="cle API (sinon ODDS_API_KEY ou data/oddsapi.key)")
    ap.add_argument("--list-sports", action="store_true", help="lister les sports actifs (gratuit)")
    ap.add_argument("--sport", action="append", default=[],
                    help="sport key (repetable), ex: soccer_france_ligue_one")
    ap.add_argument("--markets", default="h2h,spreads,totals",
                    help="marches separes par virgule (defaut: h2h,spreads,totals)")
    ap.add_argument("--books", default=",".join(DEFAULT_BOOKS),
                    help="bookmakers separes par virgule (defaut: 4 FR + pinnacle)")
    ap.add_argument("--polls", type=int, default=1, help="nombre de lectures par sport (defaut 1)")
    ap.add_argument("--interval", type=float, default=60.0,
                    help="secondes entre deux lectures (defaut 60)")
    ap.add_argument("--max-credits", type=int, default=30,
                    help="budget max de credits pour ce run (defaut 30)")
    ap.add_argument("--no-links", action="store_true", help="desactiver includeLinks")
    ap.add_argument("--save-dir", default="data/oddsapi_probe",
                    help="dossier ou sauvegarder les reponses brutes (vide = pas de sauvegarde)")
    args = ap.parse_args(argv)

    key = resolve_key(args)
    if not key:
        print("Cle absente : definis ODDS_API_KEY, --key, ou cree data/oddsapi.key "
              "(fichier non versionne).", file=sys.stderr)
        return 2

    markets = [m.strip() for m in args.markets.split(",") if m.strip()]
    books = [b.strip() for b in args.books.split(",") if b.strip()]
    if not markets or not books:
        print("markets/books vides.", file=sys.stderr)
        return 2

    if args.list_sports or not args.sport:
        sports, headers = fetch_sports(key)
        print_sports(sports)
        if not args.sport:
            print(f"\nQuota cle : utilise={_int_header(headers, 'x-requests-used')} "
                  f"restant={_int_header(headers, 'x-requests-remaining')}")
            print("Relance avec --sport <sport_key> pour un appel odds.")
            return 0

    cost = credit_cost(markets, books)
    max_polls = max(1, args.max_credits // cost) if cost else 1
    spent = 0
    total_polls = 0
    remaining = None
    used = None
    print(f"Books={','.join(books)} | marches={','.join(markets)} | cout/appel={cost} credit(s) "
          f"| budget={args.max_credits} -> max {max_polls} appel(s) par sport")

    for sport in args.sport:
        for poll in range(1, args.polls + 1):
            if spent + cost > args.max_credits:
                print(f"\nBudget atteint ({spent}/{args.max_credits} credits), arret.")
                return 0
            if remaining is not None and remaining < cost:
                print(f"\nQuota restant insuffisant ({remaining} < {cost}), arret.")
                return 0
            try:
                payload, headers = fetch_odds(
                    key, sport, markets, books, use_links=not args.no_links)
            except Exception as e:
                print(f"\nErreur {sport} poll {poll}: {e}", file=sys.stderr)
                if "HTTP 401" in str(e) or "HTTP 429" in str(e):
                    return 1
                continue
            spent += cost
            total_polls += 1
            r_new = _int_header(headers, "x-requests-remaining")
            u_new = _int_header(headers, "x-requests-used")
            if r_new is not None:
                remaining = r_new
            if u_new is not None:
                used = u_new
            summary = parse_odds_payload(sport, payload)
            print_summary(sport, summary, cost, total_polls, remaining, used)
            if args.save_dir:
                try:
                    os.makedirs(args.save_dir, exist_ok=True)
                    fn = os.path.join(
                        args.save_dir,
                        f"{time.strftime('%Y%m%d_%H%M%S')}_{sport}_p{poll}.json")
                    with open(fn, "w", encoding="utf-8") as f:
                        json.dump({"summary": summary, "payload": payload,
                                   "headers": headers}, f, ensure_ascii=False, indent=1)
                    print(f"  sauvegarde: {fn}")
                except OSError as e:
                    print(f"  (sauvegarde impossible: {e})")
            if poll < args.polls:
                time.sleep(max(0.0, args.interval))
    print(f"\nTermine : {total_polls} appel(s), {spent} credit(s) consommes.")
    print("Rappel : cycle prod = 1,25 min (~1152/jour) ; 1 sport x 3 marches = 3 credits/appel "
          "= ~3456 credits/jour.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
