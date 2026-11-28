"""
Scanner EV+ — version figée.

Pipeline INVERSÉ (exhaustif) :
  1. Pinnacle guest API  -> moneylines de TOUS les matchs des sports configurés,
                            de-vig de SHIN (marge retirée + correction du biais
                            favori-outsider) -> probas "vraies"
  2. Coteur (pages compétitions) -> rencId + équipes de tous les matchs cotés FR
  3. Matching fuzzy Pinnacle <-> Coteur
  4. Coteur getFullOdds  -> meilleures cotes FR du marché principal (1n2 / 12)
  5. EV = p_vraie * cote_FR - 1 ; mise = 1/4 Kelly

Usage : py ev_scan.py [--min-ev 2] [--bankroll 1000] [--sports foot,tennis,basket,hockey]
Dépendances : requests, pycryptodome, rapidfuzz
"""

import argparse
import base64
import re
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from hashlib import md5

import requests
from Crypto.Cipher import AES
from Crypto.Random import get_random_bytes

try:
    from rapidfuzz import fuzz
    def similarity(a, b): return fuzz.token_sort_ratio(a, b)
except ImportError:
    from difflib import SequenceMatcher
    def similarity(a, b): return SequenceMatcher(None, a, b).ratio() * 100

# ---------------- config ----------------
COTEUR = "https://www.coteur.com"
ODDS = "https://oddsv2.coteur.com"
PIN = "https://guest.api.arcadia.pinnacle.com/0.1"

HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/130.0",
           "Referer": "https://www.coteur.com/", "X-Requested-With": "XMLHttpRequest"}
PIN_HEADERS = {"User-Agent": HEADERS["User-Agent"], "Referer": "https://www.pinnacle.com/",
               "X-API-Key": "CmX2KcMrXuFmNg6YFbmTxE0y9CIrOi0R"}

# sport Coteur (slug) -> sport Pinnacle (id).
# draw=True : moneyline 3 issues (foot, temps reglementaire), marche Coteur "1n2".
# draw=False : moneyline 2 issues ; hockey = prolongation incluse -> marche Coteur "12" uniquement.
SPORTS = {
    "foot":   {"pin_id": 29, "draw": True,  "markets": ("1n2",)},
    "tennis": {"pin_id": 33, "draw": False, "markets": ("12",)},
    "basket": {"pin_id": 4,  "draw": False, "markets": ("12",)},
    "hockey": {"pin_id": 19, "draw": False, "markets": ("12",)},  # ML Pin period 0 = OT incluse = 12 Coteur
    # "baseball": {"pin_id": 3, "draw": False, "markets": ("12",)},  # slug coteur a verifier en saison MLB
}

# Mes books — IDs verifies via coteur.com/api/bookmakers/all (champ "nom")
# NE PAS MODIFIER : seuls ces books sont consideres pour les cotes jouables.
MY_BOOKS = {24: "Betclic", 33: "Winamax", 20: "Unibet", 21: "PMU"}

MATCH_THRESHOLD = 78      # score fuzzy minimal (prudent : faux positif = faux EV)
KELLY_FRACTION = 0.25     # quart de Kelly, figé
SLEEP_ODDS = 0.25         # pause entre appels getFullOdds
WORKERS = 6               # requêtes parallèles pour le scrape des compétitions
TIME_TOLERANCE = 3600     # ecart max (s) entre coups d'envoi Pinnacle et Coteur
EV_SUSPECT = 15           # au-dela de cet EV (%), quasi toujours une erreur de matching
STAKE_CAP_PCT = 0.02      # mise max : 2% du bankroll, meme si Kelly en veut plus

# Whitelist de ligues (regex, insensible a la casse) appliquee sur le nom de ligue Pinnacle.
# Utilisee seulement avec --tier1. Sans ce flag, toutes les ligues sont scannees.
TIER1_PATTERNS = [
    # Foot
    r"England - (Premier League|Championship|EFL Cup|FA Cup)",
    r"France - (Ligue 1|Ligue 2|Cup)", r"Spain - (La Liga|Segunda|Copa del Rey)",
    r"Italy - (Serie A|Serie B|Coppa)", r"Germany - (Bundesliga|Cup)",
    r"UEFA - ", r"Portugal - Primeira", r"Netherlands - Eredivisie",
    r"Belgium - Pro League", r"Scotland - Premiership", r"Turkey - Super Lig",
    r"USA - Major League Soccer", r"Brazil - Serie A", r"Argentina - (Liga Pro|Primera)",
    r"Mexico - Liga MX", r"Saudi Arabia - Pro League",
    # Basket
    r"NBA", r"Euroleague", r"Eurocup", r"NCAA",
    # Tennis (tout l'ATP/WTA, pas les ITF/Challengers)
    r"^ATP ", r"^WTA ",
    # Hockey
    r"NHL", r"KHL", r"\bSHL\b", r"Finland - Liiga",
]


# ---------------- token coteur (AES CryptoJS, passphrase "1231") ----------------
def make_token():
    date_fr = datetime.now(timezone.utc).strftime("%d/%m/%Y")
    salt = get_random_bytes(8)
    derived, block = b"", b""
    while len(derived) < 48:
        block = md5(block + b"1231" + salt).digest()
        derived += block
    key, iv = derived[:32], derived[32:48]
    data = date_fr.encode()
    pad = 16 - len(data) % 16
    data += bytes([pad]) * pad
    ct = AES.new(key, AES.MODE_CBC, iv).encrypt(data)
    return base64.b64encode(b"Salted__" + salt + ct).decode()


# ---------------- normalisation noms ----------------
STOPWORDS = {"fc", "cf", "sc", "ac", "as", "sk", "fk", "bk", "if", "club", "de", "le", "la", "les",
             "real", "cd", "ca", "us", "uc", "ud", "afc", "cfc", "ssc", "rc", "stade", "hnk", "nk",
             "tsg", "vfb", "vfl", "bsc", "u", "al"}

def norm(name: str) -> str:
    s = unicodedata.normalize("NFD", name.lower())
    s = "".join(c for c in s if unicodedata.category(c) != "Mn")
    s = re.sub(r"\(.*?\)", " ", s)
    s = re.sub(r"[^a-z0-9 ]", " ", s)
    words = [w for w in s.split() if w not in STOPWORDS]
    return " ".join(words)


# ---------------- pinnacle ----------------
def american_to_decimal(am):
    am = float(am)
    return 1 + (am / 100 if am > 0 else 100 / abs(am))


def devig_shin(pis):
    """De-vig de Shin. pis = probabilites implicites (1/cote). Retourne les probas corrigees.
    Resout z (proportion d'insiders) par bissection pour que les probas somment a 1.
    Corrige le favourite-longshot bias : retire plus de marge aux outsiders.
    Fallback proportionnel si pas de solution (marche deja sans marge, cas degenere)."""
    S = sum(pis)
    if S <= 1.0:                      # pas de marge -> rien a retirer
        return [p / S for p in pis]

    def shin_probs(z):
        return [(((z * z + 4 * (1 - z) * p * p / S) ** 0.5) - z) / (2 * (1 - z)) for p in pis]

    lo, hi = 0.0, 0.5
    for _ in range(60):               # bissection sur z : somme(probas) = 1
        mid = (lo + hi) / 2
        if sum(shin_probs(mid)) > 1:
            lo = mid
        else:
            hi = mid
    z = (lo + hi) / 2
    probs = shin_probs(z)
    total = sum(probs)
    if not (0.999 <= total <= 1.001):  # convergence douteuse -> proportionnel
        return [p / S for p in pis]
    return [p / total for p in probs]  # renormalisation fine

def load_pinnacle(sport_ids):
    """2 requêtes par sport : matchups + markets. De-vig proportionnel du moneyline period 0."""
    out = []
    for sid, draw in sport_ids:
        try:
            matchups = requests.get(f"{PIN}/sports/{sid}/matchups?withSpecials=false",
                                    headers=PIN_HEADERS, timeout=20).json()
            markets = requests.get(f"{PIN}/sports/{sid}/markets/straight?primaryOnly=false&withSpecials=false",
                                   headers=PIN_HEADERS, timeout=20).json()
        except Exception as e:
            print(f"  [warn] pinnacle sport {sid}: {e}")
            continue
        games = {m["id"]: m for m in matchups
                 if m.get("type") == "matchup" and not m.get("parent") and m.get("participants")}
        ml = {m["matchupId"]: m for m in markets
              if m.get("type") == "moneyline" and m.get("period") == 0 and m.get("matchupId") in games}
        n = 0
        for mid, g in games.items():
            m = ml.get(mid)
            if not m:
                continue
            try:
                prices = {p["designation"]: american_to_decimal(p["price"]) for p in m.get("prices", [])}
            except (TypeError, ValueError):
                continue
            keys = ("home", "draw", "away") if draw else ("home", "away")
            if not all(k in prices for k in keys):
                continue
            pis = [1 / prices[k] for k in keys]
            s = sum(pis)                               # 1 + marge
            shin = devig_shin(pis)                     # de-vig de Shin
            if draw:
                probs = {"1": shin[0], "0": shin[1], "2": shin[2]}
            else:
                probs = {"1": shin[0], "2": shin[1]}
            home = next((p["name"] for p in g["participants"] if p.get("alignment") == "home"),
                        g["participants"][0].get("name", "?"))
            away = next((p["name"] for p in g["participants"] if p.get("alignment") == "away"),
                        g["participants"][-1].get("name", "?"))
            out.append({"sid": sid, "home": home, "away": away,
                        "nhome": norm(home), "naway": norm(away),
                        "start": g.get("startTime"), "probs": probs,
                        "league": (g.get("league") or {}).get("name", "?"),
                        "margin": (s - 1) * 100})
            n += 1
        print(f"  pinnacle sport {sid}: {n} matchs")
        time.sleep(0.5)
    return out


# ---------------- coteur ----------------
def coteur_competitions(sport_slug):
    r = requests.get(f"{COTEUR}/api/cotes-competitions/{sport_slug}", headers=HEADERS, timeout=10)
    r.raise_for_status()
    return r.json()

def _scrape_comp(sport_slug, comp):
    url = f"{COTEUR}/cotes/{sport_slug}/{comp['countrySlug']}/{comp['slug']}"
    found = {}
    try:
        r = requests.get(url, headers=HEADERS, timeout=10)
        if r.status_code != 200:
            return found
    except Exception:
        return found
    for m in re.finditer(r'data-eventname="([^"]+)"\s+data-eventdate="(\d+)"', r.text):
        name, ts = m.group(1), int(m.group(2))
        seg = r.text[m.end():m.end() + 3000]
        rid = re.search(r'data-rencid="(\d+)"', seg)
        if rid and " - " in name:
            dom, ext = name.split(" - ", 1)
            found[int(rid.group(1))] = (dom.strip(), ext.strip(), ts)
    return found

def coteur_matches(sport_slug):
    """Scrape les pages compétition en parallèle -> {rencid: (team_dom, team_ext)}."""
    comps = coteur_competitions(sport_slug)
    matches = {}
    with ThreadPoolExecutor(max_workers=WORKERS) as ex:
        futs = [ex.submit(_scrape_comp, sport_slug, c) for c in comps]
        for f in as_completed(futs):
            matches.update(f.result())
    return matches

def get_main_market_fr(renc_id, markets=("1n2", "12")):
    """{choice: (cote, book)} = MEILLEURE cote parmi MES books uniquement (MY_BOOKS).
    Utilise POST /odds/getOdds qui renvoie la grille complete par book."""
    h = dict(HEADERS)
    h["token"] = make_token()
    h["Content-Type"] = "application/json; charset=utf-8"
    for typename in markets:
        try:
            r = requests.post(f"{ODDS}/odds/getOdds", headers=h,
                              json={"rencId": renc_id, "typename": typename, "special": ""},
                              timeout=10)
            if r.status_code != 200:
                continue
            data = r.json()
        except Exception:
            continue
        values = data.get("values") or []
        out = {}
        for v in values:
            try:
                bid = int(v.get("bookId"))
            except (TypeError, ValueError):
                continue
            if bid not in MY_BOOKS or v.get("disable"):
                continue
            current = v.get("current") or {}
            for c in ("1", "0", "2"):
                cote = current.get(c)
                if cote is None:
                    continue
                try:
                    cote = float(cote)
                except (TypeError, ValueError):
                    continue
                if cote <= 1:
                    continue
                if c not in out or cote > out[c][0]:
                    out[c] = (cote, MY_BOOKS[bid])
        if out:
            return out
    return {}


# ---------------- matching ----------------
def parse_pin_start(iso_str):
    try:
        return datetime.fromisoformat(iso_str.replace("Z", "+00:00")).timestamp()
    except (ValueError, AttributeError):
        return None

def match_pinnacle(pin_games, sid, team_dom, team_ext, coteur_ts):
    """Matching nom + coherence horaire (+-TIME_TOLERANCE) pour tuer les homonymes
    (equipes feminines/reserves, derbys)."""
    nd, ne = norm(team_dom), norm(team_ext)
    best, best_score = None, 0
    for g in pin_games:
        if g["sid"] != sid:
            continue
        pin_ts = parse_pin_start(g.get("start"))
        if pin_ts is None or coteur_ts is None or abs(pin_ts - coteur_ts) > TIME_TOLERANCE:
            continue
        score = (similarity(nd, g["nhome"]) + similarity(ne, g["naway"])) / 2
        if score > best_score:
            best, best_score = g, score
    return (best, best_score) if best_score >= MATCH_THRESHOLD else (None, best_score)


# ---------------- main ----------------
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--min-ev", type=float, default=2, help="EV minimal en pourcent")
    ap.add_argument("--bankroll", type=float, default=1000, help="bankroll pour le calcul de mise (EUR)")
    ap.add_argument("--sports", default="foot,tennis,basket,hockey")
    ap.add_argument("--max-odds", type=float, default=12, help="cote max (au-dela, variance/limites)")
    ap.add_argument("--hours", type=float, default=48, help="ne scanner que les matchs dans les N prochaines heures")
    ap.add_argument("--tier1", action="store_true", help="restreindre aux ligues reconnues (whitelist)")
    args = ap.parse_args()

    tier1_re = re.compile("|".join(TIER1_PATTERNS), re.I) if args.tier1 else None
    now_ts = datetime.now(timezone.utc).timestamp()
    horizon = now_ts + args.hours * 3600

    slugs = [s.strip() for s in args.sports.split(",") if s.strip() in SPORTS]
    sport_ids = [(SPORTS[s]["pin_id"], SPORTS[s]["draw"]) for s in slugs]

    print("1) Chargement Pinnacle (de-vig proportionnel)...")
    pin_games = load_pinnacle(sport_ids)
    print(f"   {len(pin_games)} matchs Pinnacle\n")

    print("2) Scrape des matchs Coteur par competition...")
    all_matches = {}   # rencid -> (slug, dom, ext, ts)
    for slug in slugs:
        m = coteur_matches(slug)
        for rid, (dom, ext, ts) in m.items():
            all_matches[rid] = (slug, dom, ext, ts)
        print(f"   {slug}: {len(m)} matchs")
    print(f"   total: {len(all_matches)} matchs Coteur\n")

    print("3) Matching (nom + horaire) + cotes FR + calcul EV...")
    # Matching d'abord (local, rapide) pour ne requeter que les matchs apparies
    matched = []
    nomatch, skipped_time, skipped_league = 0, 0, 0
    for rid, (slug, dom, ext, ts) in all_matches.items():
        if not (now_ts - 300 <= ts <= horizon):   # fenetre temporelle
            skipped_time += 1
            continue
        sid = SPORTS[slug]["pin_id"]
        pin, score = match_pinnacle(pin_games, sid, dom, ext, ts)
        if not pin:
            nomatch += 1
            continue
        if tier1_re and not tier1_re.search(pin["league"]):
            skipped_league += 1
            continue
        matched.append((rid, slug, dom, ext, pin, score))
    mode = "tier1" if tier1_re else "toutes ligues"
    print(f"   {len(matched)} matchs a scanner ({mode}, <{args.hours:.0f}h) | "
          f"hors fenetre: {skipped_time}, hors whitelist: {skipped_league}, non apparies: {nomatch}\n")

    def fetch_one(item):
        rid, slug, dom, ext, pin, score = item
        try:
            return item, get_main_market_fr(rid, SPORTS[slug]["markets"])
        except Exception:
            return item, {}

    results = []
    done = 0
    with ThreadPoolExecutor(max_workers=4) as ex:
        for (item, fr) in ex.map(fetch_one, matched):
            rid, slug, dom, ext, pin, score = item
            done += 1
            if done % 50 == 0:
                print(f"   ... {done}/{len(matched)}", flush=True)
            if not fr:
                continue
            sel_names = {"1": dom, "0": "Nul", "2": ext}
            for choice, (odd, book) in fr.items():
                p = pin["probs"].get(choice)
                if p is None or odd > args.max_odds:
                    continue
                ev = p * odd - 1
                if ev * 100 < args.min_ev:
                    continue
                suspect = ev * 100 > EV_SUSPECT
                kelly = (p * odd - 1) / (odd - 1) if odd > 1 else 0
                stake = max(0.0, kelly * KELLY_FRACTION * args.bankroll)
                stake = min(stake, STAKE_CAP_PCT * args.bankroll)   # cap 2% du bankroll
                results.append({
                    "sport": slug, "match": f"{dom} vs {ext}", "league": pin["league"],
                    "sel": sel_names[choice], "odd": odd, "book": book,
                    "p": p, "fair": 1 / p, "ev": ev * 100, "stake": stake,
                    "fuzzy": score, "start": pin["start"], "margin": pin["margin"],
                    "suspect": suspect,
                })

    results.sort(key=lambda r: r["ev"], reverse=True)
    now = datetime.now().strftime("%d/%m %H:%M")
    print(f"{'='*72}\n  EV+ >= {args.min_ev}%  |  {now}  |  bankroll {args.bankroll:.0f} EUR  |  1/4 Kelly\n{'='*72}\n")
    if not results:
        print("  Aucun pari EV+ actuellement. (C'est normal la plupart du temps.)")
    for r in results:
        tag = "/!\\ SUSPECT (verifier le match a la main)" if r["suspect"] else ""
        print(f">>> {r['ev']:+.1f}%  [{r['sport']}] {r['match']}  ({r['league']})  {tag}")
        print(f"    Parier : {r['sel']} @ {r['odd']:.2f} chez {r['book']}")
        print(f"    Proba vraie {r['p']*100:.1f}% (cote juste {r['fair']:.2f}, marge pin {r['margin']:.1f}% retiree, de-vig Shin)")
        print(f"    Mise 1/4 Kelly (cap 2%) : {r['stake']:.0f} EUR  |  debut {r['start']}  |  fuzzy {r['fuzzy']:.0f}%\n")
    print(f"({nomatch} matchs Coteur sans correspondance Pinnacle)")


if __name__ == "__main__":
    main()
