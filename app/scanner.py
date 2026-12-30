"""
Scanner EV+ — scraping direct des books (Winamax, PMU, Betclic, Unibet) + Pinnacle.

Pipeline :
  1. Pinnacle guest API  -> moneylines de TOUS les matchs des sports configurés,
                            de-vig de SHIN (marge retirée + correction du biais
                            favori-outsider) -> probas "vraies"
  2. Matching fuzzy Pinnacle <-> cotes books (nom + horaire)
  3. EV = p_vraie * cote_book - 1 ; mise = 1/4 Kelly

Dépendances : requests, rapidfuzz
"""

import logging
import re
import time
import unicodedata
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

import requests

log = logging.getLogger(__name__)

try:
    from rapidfuzz import fuzz
    def similarity(a, b):
        # token_set gere les noms partiels (sponsors, prefixes : 'HC Verva Litvinov' vs 'Litvinov')
        # legere penalite pour ne pas sur-matcher ; le filtre horaire ecarte les faux positifs restants
        return max(fuzz.token_sort_ratio(a, b), fuzz.token_set_ratio(a, b) * 0.93)
except ImportError:
    from difflib import SequenceMatcher
    def similarity(a, b): return SequenceMatcher(None, a, b).ratio() * 100


# ---------------- config Pinnacle ----------------
PIN = "https://guest.api.arcadia.pinnacle.com/0.1"

HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/130.0"}
PIN_HEADERS = {"User-Agent": HEADERS["User-Agent"], "Referer": "https://www.pinnacle.com/",
               "X-API-Key": "CmX2KcMrXuFmNg6YFbmTxE0y9CIrOi0R"}

# Fraicheur REELLE des dernieres donnees Pinnacle servies par le CDN.
# L'API guest est cachee (Cache-Control max-age=905) : une URL unique renvoie
# donc des cotes vieilles de ~15 min. Mais une entree EXPIREE est revalidee a
# l'origine (donnees fraiches). On entretient donc PLUSIEURS URL EQUIVALENTES
# (memes marches, seuls les parametres et leur ordre changent) : chacune a sa
# propre entree de cache, et on interroge toujours la plus vieille, qui est le
# plus souvent expiree -> lecture fraiche sans compte Pinnacle.
PIN_FRESHNESS = {"age_s": None, "at": 0.0}
PIN_CACHE_STATE = {}       # chemin -> (age observe, ts de l'observation)
PIN_DEAD_PATHS = set()     # URL equivalentes refusees par l'API : hors pool
PIN_ROTATION = [0]         # rotation des cles jamais lues (thread-safe en pratique)

PIN_TTL_S = 905            # duree de cache annoncee par le CDN
PIN_FRESH_S = 60           # en dessous, la lecture de LIGUE est jugee fraiche
PIN_MATCH_FRESH_S = 10     # lecture par MATCH (cote affichee) : quasi origine

PIN_MARKET_QUERIES = (
    "?primaryOnly=false&withSpecials=false",
    "?withSpecials=false&primaryOnly=false",
    "?withSpecials=false",
    "?primaryOnly=false&withSpecials=true",
    "?withSpecials=true&primaryOnly=false",
    "?withSpecials=true",
    "?primaryOnly=false",
    "",                       # defauts de l'API (primaryOnly=false, withSpecials=true)
)
PIN_MATCHUP_QUERIES = (
    "?withSpecials=false",
    "?primaryOnly=false&withSpecials=false",
    "?withSpecials=false&primaryOnly=false",
)
# IMPORTANT (28/11) : Pinnacle ne sert plus les variantes de chemin. Zero-padding
# (/sports/029/...) et double slash (/sports/29//...) renvoient 403, ce qui
# epuisait les 3 tentatives de _pin_fetch_fresh : des sports entiers etaient
# sautes, load_pinnacle renvoyait 0 match, et le moteur devenait silencieux.
# Seul le chemin exact est valide ; le cache est contourne par les QUERIES
# ci-dessus (8 variantes, toutes acceptees en 200).
PIN_MARKET_PREFIXES = (
    "/sports/{sid}/markets/straight",
)
PIN_MATCHUP_PREFIXES = (
    "/sports/{sid}/matchups",
)
# Endpoint PAR MATCH : meme contenu que le marche de ligue pour ce match
# (verifie : 25/25 marches identiques), mais payload minuscule (~25 marches au
# lieu de 9 000) et TTL plus court a l'approche du coup d'envoi. C'est la
# source des cotes AFFICHEES (alerte, reverification, cloture).
# Formes "simples" : 1 a 5 marches (ML tennis/basket, VIDE en foot).
PIN_MATCH_PREFIXES = (
    "/matchups/{mid}/markets/straight",
)
# Photo COMPLETE d'un match (echelle alternative incluse). Le chemin simple
# /markets/straight ne sert que 1 a 5 marches (verifie : 1 seul total en basket,
# ML + total sets en tennis) ; /markets/related/straight sert tout (130 marches
# en basket, totals JEUX tennis 19.5 -> 21.5).
PIN_MATCH_RELATED_PREFIXES = (
    "/matchups/{mid}/markets/related/straight",
)
# Taille du pool : il faut nb_cles * cadence_par_sport > PIN_TTL_S pour que
# chaque cle ait le temps d'expirer avant d'etre relue. Ici 8 cles marches
# (1 chemin x 8 queries), 16 cles par match (2 chemins x 8 queries) et 3 cles
# matchups (1 x 3) : a 120 s de cadence, 8*120=960 s > 905 s de TTL.


def refresh_pin_key():
    """Re-scrape la cle API guest dans le frontend pinnacle.com (si l'actuelle tourne).
    Retourne True si une nouvelle cle a ete trouvee et installee."""
    try:
        r = requests.get("https://www.pinnacle.com/fr/", headers={"User-Agent": HEADERS["User-Agent"]}, timeout=15)
        # cle dans le HTML ou dans un bundle JS reference
        m = re.search(r'["\']X-API-Key["\']\s*[:=]\s*["\']([A-Za-z0-9]{20,40})["\']', r.text) \
            or re.search(r'apiKey["\']?\s*[:=]\s*["\']([A-Za-z0-9]{20,40})["\']', r.text)
        if not m:
            for js_url in re.findall(r'src="(https://[^"]+\.js)"', r.text)[:8]:
                try:
                    js = requests.get(js_url, headers={"User-Agent": HEADERS["User-Agent"]}, timeout=15).text
                except Exception:
                    continue
                m = re.search(r'["\']X-API-Key["\']\s*[:=]\s*["\']([A-Za-z0-9]{20,40})["\']', js) \
                    or re.search(r'apiKey["\']?\s*[:=]\s*["\']([A-Za-z0-9]{20,40})["\']', js)
                if m:
                    break
        if m and m.group(1) != PIN_HEADERS["X-API-Key"]:
            PIN_HEADERS["X-API-Key"] = m.group(1)
            return True
    except Exception:
        pass
    return False


def _pin_age_of(r):
    """Age reel (s) des donnees de CETTE reponse.
    Pinnacle garde un instantane interne par ressource et renvoie dans
    Cache-Control un max-age DECROISSANT = TTL restant de cet instantane (ex.
    max-age=752 => instantane vieux de 905-752=153 s cote origine). Le cache
    CDN ajoute ensuite son propre Age. Un MISS/DYNAMIC peut donc etre neuf cote
    CDN tout en servant des cotes vieilles de 10 min : l'ancien code les
    declarait "age=0" et acceptait n'importe quel instantane perime.
    Age reel = (PIN_TTL_S - max-age) + Age CDN.
    Sans max-age exploitable, on retombe sur Age puis Date - Last-Modified.
    Renvoie toujours un float >= 0."""
    h = r.headers
    origin_age = 0.0
    m = re.search(r"max-age=(\d+)", h.get("Cache-Control") or "")
    if m:
        try:
            ma = float(m.group(1))
            if 0.0 <= ma <= PIN_TTL_S:
                origin_age = PIN_TTL_S - ma
        except (TypeError, ValueError):
            pass
    age = None
    try:
        if h.get("Age") is not None:
            age = float(h["Age"])
        elif h.get("Date") and h.get("Last-Modified"):
            age = (parsedate_to_datetime(h["Date"])
                   - parsedate_to_datetime(h["Last-Modified"])).total_seconds()
    except (TypeError, ValueError):
        age = None
    if age is None or age < 0:
        age = 0.0
    total = origin_age + age
    # Un HIT sans en-tete Age ne peut pas etre date de facon fiable : certaines
    # reponses gardent un vieux corps tout en annoncant max-age~905. On la
    # classe comme perimee pour ne jamais la preferer a une photo datee.
    cf = h.get("CF-Cache-Status") or h.get("cf-cache-status") or ""
    if str(cf).upper() == "HIT" and h.get("Age") is None:
        return max(total, float(PIN_TTL_S))
    return total


def _note_pin_age(r):
    """Memorise (pour l'affichage) l'age de la derniere lecture Pinnacle.
    L'age de DECISION est desormais transporte avec chaque reponse (voir
    pin_get) : plus de variable globale mutable partagee entre threads."""
    age = _pin_age_of(r)
    PIN_FRESHNESS["age_s"] = age
    PIN_FRESHNESS["at"] = time.time()
    return age


def pin_data_age():
    """Age (s) de la derniere donnee Pinnacle lue (affichage indicatif).
    Pour une alerte, utiliser l'age transporte dans le dict renvoye par
    get_pin_quote (fiable meme si d'autres lectures tournent en parallele)."""
    return PIN_FRESHNESS.get("age_s")


def _pin_paths(kind, ident):
    """Toutes les URL equivalentes d'un endpoint (cles de cache distinctes).
    kind : 'markets' (ligue), 'matchups' (ligue), 'match' (UN match)."""
    if kind == "markets":
        prefixes, queries = PIN_MARKET_PREFIXES, PIN_MARKET_QUERIES
    elif kind == "match":
        # Les deux familles de payloads d'un match : formes simples ET
        # /related/straight. Sans les 5 ecritures de related, une selection qui
        # n'y vit que la (AH alternative, totals JEUX) ne disposerait que de 8
        # cles de cache -> souvent servie en HIT, donc jamais vraiment fraiche.
        prefixes = PIN_MATCH_PREFIXES + PIN_MATCH_RELATED_PREFIXES
        queries = PIN_MARKET_QUERIES
    else:
        prefixes, queries = PIN_MATCHUP_PREFIXES, PIN_MATCHUP_QUERIES
    return [p.format(sid=ident, mid=ident) + q for p in prefixes for q in queries]


def _pin_predicted_age(path):
    """Age probable de l'entree de cache : age observe + temps ecoule."""
    st = PIN_CACHE_STATE.get(path)
    if not st:
        return float("inf")     # jamais vue : a essayer en priorite
    return st[0] + (time.time() - st[1])


def _pin_ordered(paths):
    """Ordre de lecture des URL equivalentes.
    1) les cles JAMAIS lues par ce process (elles ont le plus de chances d'etre
       absentes du CDN, donc servies par l'origine) ; on les fait tourner pour
       ne pas toujours taper la meme (le CDN est partage entre clients).
    2) puis les cles connues, de la plus ancienne a la plus recente (une entree
       perimee est revalidee a l'origine)."""
    unseen = [p for p in paths if p not in PIN_CACHE_STATE]
    seen = sorted((p for p in paths if p in PIN_CACHE_STATE),
                  key=_pin_predicted_age, reverse=True)
    if unseen:
        k = PIN_ROTATION[0] % len(unseen)
        unseen = unseen[k:] + unseen[:k]
        PIN_ROTATION[0] += 1
    return unseen + seen


def _pin_fetch(path):
    data, age = pin_get(path)
    # le pool par match cree ~40 cles par match : on borne la memoire (les
    # entrees oubliees redeviennent "jamais vues", donc relues a l'origine)
    if len(PIN_CACHE_STATE) > 20000:
        oldest = sorted(PIN_CACHE_STATE.items(), key=lambda kv: kv[1][1])[:10000]
        for k, _v in oldest:
            PIN_CACHE_STATE.pop(k, None)
    PIN_CACHE_STATE[path] = (age, time.time())
    return data, age



def _pin_err_status(e):
    """Code HTTP d'une exception requests (None si erreur reseau/timeout)."""
    resp = getattr(e, "response", None)
    return getattr(resp, "status_code", None)


def _pin_fetch_fresh(kind, ident):
    """Lit un endpoint via la cle de cache la PLUS VIEILLE : son entree a le
    plus de chances d'etre expiree, donc d'etre revalidee a l'origine (cotes
    fraiches). Si la donnee servie est encore vieille (rotation ratee, trafic
    externe), on tente la cle suivante de la meme facon, jusqu'a 8 essais."""
    paths = [p for p in _pin_paths(kind, ident) if p not in PIN_DEAD_PATHS]
    ordered = _pin_ordered(paths)
    data = age = None
    for cand in ordered[:3]:
        try:
            d, a = _pin_fetch(cand)
        except Exception as e:
            # Seuls 400/404/410 indiquent un chemin mort ; 429 = rate-limit (backoff).
            code = _pin_err_status(e)
            if code in (400, 404, 410):
                PIN_DEAD_PATHS.add(cand)
            elif code == 429:
                time.sleep(2.0)
                break
            print(f"  [warn] pinnacle {kind} {ident}: cle en echec ({type(e).__name__})")
            continue
        if data is None or a < age:
            data, age = d, a
        if age <= PIN_FRESH_S:
            break
    if data is None:
        raise RuntimeError(f"pinnacle {kind} {ident}: aucune cle valide")
    if age > 180:
        # anormal : le CDN sert des donnees de plus de 3 min
        print(f"  [warn] pinnacle {kind} {ident}: donnees vieilles de {age:.0f}s (> 180s)")
    return data


# ---- scan de LIGUE : instantanes mis en cache jusqu'a leur expiration reelle ----
# L'API guest renvoie un instantane par ressource qui ne change qu'a l'expiration
# du TTL (~905 s), et son max-age indique le temps restant (voir _pin_age_of).
# Re-telecharger toutes les 2 min les 9 Mo du foot ne rafraichit donc RIEN :
# c'est le meme instantane, ou un autre plus vieux, et ca gaspille la bande
# passante. On garde le dernier instantane en memoire et on ne relit l'API
# qu'une fois son TTL ecoule (la requete suivante declenche le rafraichissement
# origine/CDN). L'endpoint /upcoming couvre l'horizon du bot (~36 h) avec un
# payload 4 a 5x plus leger que /markets/straight ; repli sur /straight si
# /upcoming ne repond rien (sports sans evenement proche, ex. MMA/CS).
PIN_SCAN_CACHE = {}        # (kind, ident) -> (donnees, snap_ts estime)
PIN_SCAN_AGE = {}          # (kind, ident) -> age reel (s) du dernier instantane servi
PIN_SCAN_MARGIN_S = 5      # marge apres expiration avant de relire l'API


def _pin_cached(kind, ident, paths):
    key = (kind, ident)
    now = time.time()
    ent = PIN_SCAN_CACHE.get(key)
    if ent is not None:
        age_now = max(0.0, now - ent[1])
        if age_now < PIN_TTL_S + PIN_SCAN_MARGIN_S:
            PIN_SCAN_AGE[key] = age_now
            return ent[0]
    last_exc = None
    for path in paths:
        try:
            d, a = pin_get(path)
        except Exception as e:
            last_exc = e
            continue
        if not d:
            continue
        snap_ts = time.time() - (a if a is not None else 0.0)
        PIN_SCAN_CACHE[key] = (d, snap_ts)
        PIN_SCAN_AGE[key] = max(0.0, time.time() - snap_ts)
        return d
    if ent is not None:
        # echec reseau au refresh : on conserve le dernier instantane connu
        PIN_SCAN_AGE[key] = max(0.0, time.time() - ent[1])
        return ent[0]
    if last_exc is not None:
        raise last_exc
    PIN_SCAN_AGE[key] = 0.0
    return []


def _pin_scan_age(kind, ident):
    """Age reel (s) de l'instantane de LIGUE utilise pour le dernier scan."""
    return PIN_SCAN_AGE.get((kind, ident))


def pin_markets(sid):
    """Marches d'un sport : instantane /upcoming (horizon ~36 h) si disponible,
    sinon /markets/straight. Relu seulement quand son TTL origine est ecoule."""
    q = "?primaryOnly=false&withSpecials=false"
    return _pin_cached("markets", sid, [
        f"/sports/{sid}/markets/upcoming/straight{q}",
        f"/sports/{sid}/markets/straight?withSpecials=false",
    ])


def pin_matchups(sid):
    """Matchups d'un sport, instantane mis en cache jusqu'a expiration."""
    return _pin_cached("matchups", sid, [
        f"/sports/{sid}/matchups?withSpecials=false",
    ])


def pin_match_markets(mid, attempts=3, want=None, draw=False, period=0):
    """Marches d'UN SEUL match, lecture fraiche, avec l'age des donnees.
    Retourne (marches, age_s). Pool de 72 URL equivalentes (9 chemins x 8
    queries) : les jamais lues sont servies par l'origine (MISS), donc
    reellement a jour. On insiste jusqu'a 8 cles car le CDN est partage : une
    cle peut etre deja chaude. On ne s'arrete que sur une lecture quasi a
    l'origine (<= PIN_MATCH_FRESH_S) et, a defaut, on garde la PLUS FRAICHE des
    reponses obtenues. L'age est ensuite affiche tel quel : jamais de cote
    presentee comme live a tort.

    want : selection attendue ('1'/'0'/'2', 'ou<pts><over|under>',
    'ah<pts><home|away>'). Les chemins equivalents ne servent PAS la meme
    chose : /markets/straight renvoie 1 a 5 marches, /markets/related/straight
    l'echelle complete. Sans filtre, la photo la plus fraiche peut etre une
    photo PARTIELLE ou la ligne alternative n'existe pas : la selection semble
    avoir disparu (CLV marque manque, alerte annulee a tort, totals jeux tennis
    invisibles). Avec want, on ne retient que les photos QUI CONTIENNENT la
    selection ; si aucune ne la contient apres tous les essais, on renvoie la
    plus fraiche (la selection a reellement disparu : l'appelant annule).

    Scan adaptatif en 2 phases (quand want est fourni) : on amorce avec 2 cles
    de chaque famille pour decouvrir OU vit la selection, puis on depense les
    essais restants dans cette famille. Une selection absente d'une famille ne
    peut pas y apparaitre : insister ailleurs ne ferait que gaspiller le budget
    et renvoyer une photo plus vieille."""
    paths = [p for p in _pin_paths("match", mid) if p not in PIN_DEAD_PATHS]
    if not want:
        ordered = _pin_ordered(paths)
        rs = ss = None
    else:
        # Deux familles de payloads, qui ne servent PAS la meme chose :
        # - /markets/straight : 1 a 5 marches (ML en tennis/basket, VIDE en foot) ;
        # - /markets/related/straight : l'echelle complete (ML en foot, lignes
        #   alternatives et totals jeux partout).
        # Phase 1 : 2 cles par famille -> on decouvre OU vit la selection.
        # Phase 2 : on depense les essais restants dans CETTE famille (une
        # selection qui n'existe pas dans une famille ne peut pas y apparaitre).
        related = [p for p in paths if "/related/" in p]
        simple = [p for p in paths if "/related/" not in p]
        rs, ss = _pin_ordered(related), _pin_ordered(simple)
        ordered = []
    best = None        # (age, marches) la plus fraiche CONTENANT want
    fallback = None    # (age, marches) la plus fraiche, want absent
    best_fam = None
    fetches = [0]

    def _scan(cands, fam):
        nonlocal best, fallback, best_fam
        for cand in cands:
            if fetches[0] >= attempts:
                return
            fetches[0] += 1
            try:
                d, a = _pin_fetch(cand)
            except Exception as e:
                code = _pin_err_status(e)
                if code == 404:
                    # le match n'existe plus (retire/termine) : inutile d'insister
                    best = ([], 0.0)
                    fetches[0] = attempts
                    return
                if code in (400, 404, 410):
                    PIN_DEAD_PATHS.add(cand)
                elif code == 429:
                    time.sleep(2.0)
                    fetches[0] = attempts
                    return
                print(f"  [warn] pinnacle match {mid}: cle en echec ({type(e).__name__})")
                continue
            if want and _extract_quote(d, want, draw, period=period) is None:
                if fallback is None or a < fallback[0]:
                    fallback = (a, d)
                continue
            if best is None or a < best[0]:
                best = (a, d)
                best_fam = fam
            if a <= PIN_MATCH_FRESH_S:
                fetches[0] = attempts
                return

    if not want:
        _scan(ordered, None)
    else:
        # amorcage : une cle de chaque famille, puis la deuxieme
        seed = [p for pair in zip(ss[:2], rs[:2]) for p in pair]
        _scan(seed, None)
        if best is not None and best[0] <= PIN_MATCH_FRESH_S:
            return best[1], best[0]
        used_s, used_r = set(ss[:2]), set(rs[:2])
        rest_s = [p for p in ss if p not in used_s]
        rest_r = [p for p in rs if p not in used_r]
        if best_fam == "related":
            rest = rest_r + rest_s
        elif best_fam == "simple":
            rest = rest_s + rest_r
        else:
            rest = [p for pair in zip(rest_s, rest_r) for p in pair]
            rest += rest_s[len(rest_r):] + rest_r[len(rest_s):]
        _scan(rest, best_fam)
    if best is not None:
        return best[1], best[0]
    if fallback is not None:
        return fallback[1], fallback[0]
    log.warning("pinnacle match %s: aucune cle valide parmi %d tentatives", mid, attempts)
    return [], 0.0


def pin_match_related(mid, attempts=3):
    """Photo COMPLETE des marches d'un match (echelle alternative incluse).
    A utiliser quand la ligne cherchee n'existe QUE dans le payload complet :
    totals JEUX tennis, lignes AH alternatives en basket. Meme logique de
    fraicheur que pin_match_markets (pool de cles equivalentes, age honnete)."""
    paths = [p.format(mid=mid) + q
             for p in PIN_MATCH_RELATED_PREFIXES for q in PIN_MARKET_QUERIES]
    paths = [p for p in paths if p not in PIN_DEAD_PATHS]
    ordered = _pin_ordered(paths)
    data = age = None
    for cand in ordered[:attempts]:
        try:
            d, a = _pin_fetch(cand)
        except Exception as e:
            code = _pin_err_status(e)
            if code == 404:
                return [], 0.0
            if code in (400, 404, 410):
                PIN_DEAD_PATHS.add(cand)
            elif code == 429:
                time.sleep(2.0)
                break
            print(f"  [warn] pinnacle related {mid}: cle en echec ({type(e).__name__})")
            continue
        if data is None or a < age:
            data, age = d, a
        if age <= PIN_MATCH_FRESH_S:
            break
    if data is None:
        log.warning("pinnacle related %s: aucune cle valide parmi %d tentatives", mid, attempts)
        return [], 0.0
    return data, age



def pin_get(path, timeout=20):
    """GET Pinnacle avec retry auto si la cle API a tourne (401/403).
    Retourne (donnees, age_s) : l'age est celui de CETTE reponse, ce qui rend
    la fraicheur fiable meme quand plusieurs lectures tournent en parallele."""
    r = requests.get(f"{PIN}{path}", headers=PIN_HEADERS, timeout=timeout)
    if r.status_code in (401, 403) and refresh_pin_key():
        r = requests.get(f"{PIN}{path}", headers=PIN_HEADERS, timeout=timeout)
    r.raise_for_status()
    try:
        age = _note_pin_age(r)
    except Exception:
        age = 0.0
    if r.status_code == 204 or not r.content:
        return [], age
    return r.json(), age

# sport (slug) -> sport Pinnacle (id).
# draw=True : moneyline 3 issues (foot, temps reglementaire)
# draw=False : moneyline 2 issues ; hockey = 3 issues temps reglementaire (period 6)
# ou=True : totals (over/under) ; ah=True : handicaps asiatiques demi-lignes (spreads).
SPORTS = {
    "foot":     {"pin_id": 29, "draw": True,  "markets": ("1n2",), "ou": True,  "ah": True},
    "tennis":   {"pin_id": 33, "draw": False, "markets": ("12",),  "ou": False, "ah": False},
    "basket":   {"pin_id": 4,  "draw": False, "markets": ("12",),  "ou": False, "ah": True},
    # hockey : books FR cotent le 1N2 temps reglementaire (3 issues). Pinnacle
    # publie ce marche en period 6 ; period 0 est la ML OT incluse (2 issues),
    # incompatible (comparer les deux fabrique de faux EV a 20-30%).
    "hockey":   {"pin_id": 19, "draw": True,  "markets": ("1n2",), "ou": True,  "ah": True,
                 "period": 6, "main_label": "Vainqueur / Nul (temps réglementaire)"},
    "foot-us":  {"pin_id": 15, "draw": False, "markets": ("12",),  "ou": True,  "ah": True},
    "volley":   {"pin_id": 34, "draw": False, "markets": ("12",),  "ou": False, "ah": False},
    # handball / rugby : moneyline Pinnacle = 2 issues (Draw No Bet, nul
    # rembourse). Verifie en direct sur le rugby : les cotes Pinnacle collent au
    # DNB deduit d'un 1X2. Les books publiant un 1X2, la comparaison est refusee
    # par le moteur (voir _find_candidates) : jamais de fausse value.
    "hand":     {"pin_id": 18, "draw": False, "markets": ("DNB",), "ou": False, "ah": False},
    "baseball": {"pin_id": 3,  "draw": False, "markets": ("12",),  "ou": True,  "ah": False},
    "mma":      {"pin_id": 22, "draw": False, "markets": ("12", "DNB"), "ou": False, "ah": False},
    "boxe":     {"pin_id": 6,  "draw": False, "markets": ("12",),  "ou": False, "ah": False},
    # rugby : Pinnacle ne publie que du 2 issues -> aucun match charge avec
    # draw=True (donc aucune alerte value).
    "rugby":    {"pin_id": (26, 27), "draw": True, "markets": ("1n2",), "ou": False, "ah": False},
    # esport (CS2) : filtre league_re indispensable car sid=12 melange CS2/Dota2/LoL
    "cs":       {"pin_id": 12, "draw": False, "markets": ("12",), "ou": False, "ah": False,
                 "league_re": re.compile(r"\bCS2?\b|Counter-Strike", re.I)},
}


def pin_ids(slug):
    """Liste des sport-ids Pinnacle d'un slug (support multi-ids, ex rugby league+union)."""
    pid = SPORTS[slug]["pin_id"]
    return list(pid) if isinstance(pid, (tuple, list)) else [pid]


MATCH_THRESHOLD = 78      # score fuzzy minimal (prudent : faux positif = faux EV)
KELLY_FRACTION = 0.25     # quart de Kelly, figé
MIN_STAKE = 1.0           # mise minimale (EUR) : en-dessous, l'alerte est ignoree
                          # (filtre naturel des petites value et des tres grosses cotes)


# Plafond de l'EV pris en compte pour DIMENSIONNER la mise (fraction, 0.04 = 4 %).
# Provisoire : les EV nominaux eleves sont surtout des artefacts (CLV median
# -8.6 % sur la tranche 5-8 %, mesure sur 108 alertes) et Kelly leur donnerait
# les plus grosses mises. A remplacer par un facteur de calibration lambda
# mesure sur le CLV (voir calibration.py) quand >= 200 alertes avec CLV.
STAKE_EV_CAP = 0.02


def compute_stake(p, odd, bankroll, ev_cap=None):
    """Mise 1/4 Kelly, cap 2% bankroll, sur un EV plafonne (STAKE_EV_CAP).
    - bankroll < 500 EUR : paliers naturels de 0.50 EUR (ex: 1.50, 2.00, 2.50)
    - bankroll >= 500 EUR : arrondi a l'euro inferieur (montants ronds)
    Retourne 0 si sous MIN_STAKE -> le pari ne merite pas d'alerte."""
    import math
    if odd <= 1:
        return 0.0
    cap = STAKE_EV_CAP if ev_cap is None else ev_cap
    ev = p * odd - 1
    if cap and ev > cap:
        ev = cap                 # edge effectif : on ne mise pas sur l'artefact
    kelly = ev / (odd - 1)
    raw = min(max(0.0, kelly * KELLY_FRACTION * bankroll), STAKE_CAP_PCT * bankroll)
    if bankroll < 500:
        stake = round(raw * 2) / 2
    else:
        stake = float(math.floor(raw))
    return stake if stake >= MIN_STAKE else 0.0

def split_stake(stake, n):
    """[multi-book] Part d'une mise Kelly PARTAGEE entre n alertes sur la meme issue
    (pas de 0.50, plancher MIN_STAKE). n <= 1 : mise inchangee. Une seule division, ici."""
    if not stake or n <= 1:
        return stake
    import math
    return max(MIN_STAKE, math.floor(stake / n * 2 + 0.5) / 2)


TIME_TOLERANCE = 3600     # ecart max (s) entre coups d'envoi Pinnacle et book
EV_SUSPECT = 15           # au-dela de cet EV (%), quasi toujours une erreur de matching
STAKE_CAP_PCT = 0.02      # mise max : 2% du bankroll, meme si Kelly en veut plus

# Whitelist de ligues (regex, insensible a la casse) appliquee sur le nom de ligue Pinnacle.
# Utilisee seulement avec --tier1. Sans ce flag, toutes les ligues sont scannees.
# Regle : on n'EXCLUT rien sans donnees de CLV suffisantes (>= ~30 alertes par ligue).
# Ce bloc ne fait qu'ajouter des ligues liquides et reparer des motifs morts.
TIER1_PATTERNS = [
    # Foot
    r"England - (Premier League|Championship|EFL Cup|FA Cup|League One|League Two)\b",
    r"France - (Ligue 1|Ligue 2|Cup)", r"Spain - (La Liga|Segunda|Copa del Rey)",
    r"Italy - (Serie A|Serie B|Coppa)", r"Germany - (Bundesliga|Cup)",
    r"UEFA - ", r"Portugal - Primeira", r"Netherlands - Eredivisie",
    r"Belgium - Pro League", r"Scotland - Premiership", r"Turkey - Super Lig",
    r"USA - Major League Soccer", r"Brazil - Serie A", r"Argentina - (Liga Pro|Primera)",
    r"Mexico - Liga MX", r"Saudi Arabia - Pro League",
    r"CONCACAF - Nations League", r"CONMEBOL - ",
    r"CAF - (Africa Cup of Nations|Champions League)", r"Colombia - Primera A",
    # Basket
    r"\bNBA\b", r"Euroleague", r"Eurocup", r"NCAA",
    r"Turkey - Super League\b", r"Japan - B\.League",
    r"ABA - Adriatic League", r"Greek Basket League", r"Brazil - Novo Basquete Brasil",
    # Tennis (tout l'ATP/WTA, Challengers et doubles inclus)
    r"^ATP ", r"^WTA ",
    # Hockey
    r"NHL", r"KHL|Kontinental Hockey League", r"\bSHL\b", r"Finland - (SM )?Liiga",
    r"Czech Republic - Extraliga\b(?! U)", r"USA - American Hockey League",
    # Rugby
    r"Six Nations", r"Top 14", r"Premiership", r"Champions Cup", r"World Cup",
    r"Nations Championship",
    # MMA / Baseball
    r"\bUFC\b", r"\bMLB\b",
]

# Regex precompilee (perf : evite de recompiler/rejoindre les patterns pour
# CHAQUE match de CHAQUE book a chaque cycle du moteur).
TIER1_RE = re.compile("|".join(TIER1_PATTERNS), re.IGNORECASE)


# ---------------- normalisation noms ----------------
STOPWORDS = {"fc", "cf", "sc", "ac", "as", "sk", "fk", "bk", "if", "club", "de", "le", "la", "les",
             "real", "cd", "ca", "us", "uc", "ud", "afc", "cfc", "ssc", "rc", "stade", "hnk", "nk",
             "tsg", "vfb", "vfl", "bsc", "u", "al",
             # hockey
             "hc", "hk", "ehc", "ihc", "khk", "hokej", "hockey"}

# alias d'equipes : forme courte -> forme developpee (comparee a Pinnacle)
ALIASES = {
    "psg": "paris saint germain",
    "paris sg": "paris saint germain",
    "om": "olympique marseille",
    "ol": "olympique lyonnais",
    "lyon": "olympique lyonnais",
    "ucd": "university college dublin",
    "saski baskonia": "baskonia",
    "etoile rouge": "crvena zvezda",
    "etoile rouge belgrade": "crvena zvezda",
    "red star belgrade": "crvena zvezda",
    "maccabi electra tel aviv": "maccabi tel aviv",
    "inter milan": "inter",
    "internazionale": "inter",
    "ac milan": "milan",
    "sl benfica": "benfica",
    "benfica lisbonne": "benfica",
    "sporting lisbonne": "sporting cp",
    "sporting portugal": "sporting cp",
    "porto": "fc porto",
    "bayern munich": "bayern munchen",
    "bayern": "bayern munchen",
    "leverkusen": "bayer leverkusen",
    "bayer 04 leverkusen": "bayer leverkusen",
    "dortmund": "borussia dortmund",
    "gladbach": "borussia monchengladbach",
    "m gladbach": "borussia monchengladbach",
    "leipzig": "rb leipzig",
    "salzbourg": "rb salzburg",
    "salzburg": "rb salzburg",
    "juventus turin": "juventus",
    "as rome": "as roma",
    "lazio rome": "lazio",
    "atletico madrid": "atletico de madrid",
    "ath bilbao": "athletic bilbao",
    "athletic club": "athletic bilbao",
    "athletic club bilbao": "athletic bilbao",
    "man city": "manchester city",
    "manchester city fc": "manchester city",
    "man united": "manchester united",
    "man utd": "manchester united",
    "manchester utd": "manchester united",
    "wolverhampton": "wolves",
    "wolverhampton wanderers": "wolves",
    "brighton & hove albion": "brighton",
    "shakhtar": "shakhtar donetsk",
    "dynamo kiev": "dynamo kyiv",
    # basket
    "fenerbahce": "fenerbahce bko",
    "panathinaikos": "panathinaikos bc",
    "partizan belgrade": "partizan",
    "virtus bologne": "virtus bologna",
    "asvel": "asvel lyon villeurbanne",
    "monaco": "as monaco",
    # NBA (abreviations 3 lettres des books -> nom complet)
    "atl hawks": "atlanta hawks",
    "bos celtics": "boston celtics",
    "bkn nets": "brooklyn nets",
    "cha hornets": "charlotte hornets",
    "chi bulls": "chicago bulls",
    "cle cavaliers": "cleveland cavaliers",
    "dal mavericks": "dallas mavericks",
    "den nuggets": "denver nuggets",
    "det pistons": "detroit pistons",
    "gs warriors": "golden state warriors",
    "gsw warriors": "golden state warriors",
    "hou rockets": "houston rockets",
    "ind pacers": "indiana pacers",
    "lac clippers": "clippers",
    "lal lakers": "los angeles lakers",
    "mem grizzlies": "memphis grizzlies",
    "mia heat": "miami heat",
    "mil bucks": "milwaukee bucks",
    "min timberwolves": "minnesota timberwolves",
    "no pelicans": "new orleans pelicans",
    "nop pelicans": "new orleans pelicans",
    "ny knicks": "new york knicks",
    "nyk knicks": "new york knicks",
    "okc thunder": "oklahoma city thunder",
    "orl magic": "orlando magic",
    "phi 76ers": "philadelphia 76ers",
    "phi sixers": "philadelphia 76ers",
    "phx suns": "phoenix suns",
    "pho suns": "phoenix suns",
    "por blazers": "portland trail blazers",
    "por trail blazers": "portland trail blazers",
    "sac kings": "sacramento kings",
    "sa spurs": "san antonio spurs",
    "sas spurs": "san antonio spurs",
    "tor raptors": "toronto raptors",
    "uta jazz": "utah jazz",
    "was wizards": "washington wizards",
    "wsh wizards": "washington wizards",
    # finlande (abreviations vs noms complets)
    "vps": "vaasa ps",
    "kups": "kuopio ps",
    "hjk": "hjk helsinki",
    "sjk": "seinajoen jk",
    "ilves": "ilves tampere",
    # hockey (formes courtes / translitterations des books -> graphie Pinnacle)
    "hv 71": "hv71",
    "lulea hf": "lulea",
    "malmo redhawks": "malmo",
    "farjestad": "farjestads",
    # Liiga
    "k espoo": "kiekko espoo",
    "jyp jyvaskyla": "jyp",
    "oulun karpat": "karpat",
    "karpat oulu": "karpat",
    "hameenlinna": "hpk",
    "tps turku": "tps",
    "mikkelin jukurit": "jukurit",
    # KHL (slugs Unibet tronques / villes)
    "khabarovsk": "amur khabarovsk",
    "vladivostok": "admiral vladivostok",
    "sibir novosib": "sibir novosibirsk",
    "ekaterinbourg": "avtomobilist yekaterinburg",
    "magnitogorsk": "metallurg magnitogorsk",
    "t novgorod": "torpedo n novgorod",
    "s cherepovets": "severstal cherepovets",
    "lok yaroslavl": "lokomotiv yaroslavl",
    "bars kazan": "ak bars kazan",
    "cska moscou": "cska moscow",
    "dynamo moscou": "dynamo moscow",
    "spartak moscou": "spartak moscow",
    "st petersbourg": "ska saint petersburg",
    "nef niznekamsk": "neftekhimik nizhnekamsk",
    "salavat ufa": "salavat yulaev ufa",
    "shang dragons": "shanghai dragons",
    # NHL / AHL (abreviations Unibet)
    "min wild": "minnesota wild",
    "veg gknights": "vegas golden knights",
    "win jets": "winnipeg jets",
    "sj sharks": "san jose sharks",
    "was capitals": "washington capitals",
    "edm oilers": "edmonton oilers",
    "buf sabres": "buffalo sabres",
    "car hurricanes": "carolina hurricanes",
    "det red wings": "detroit red wings",
    "flo panthers": "florida panthers",
    "nas predators": "nashville predators",
    "tb lightning": "tampa bay lightning",
    "van canucks": "vancouver canucks",
    "man moose": "manitoba moose",
    "abb canucks": "abbotsford canucks",
    "cal wranglers": "calgary wranglers",
    "cha checkers": "charlotte checkers",
    "cle monsters": "cleveland monsters",
    "col eagles": "colorado eagles",
    "ham hammers": "hamilton hammers",
    "har wolfpack": "hartford wolf pack",
    "hen sknights": "henderson silver knights",
    "iow wild": "iowa wild",
    "lav rocket": "laval rocket",
    "lv phantoms": "lehigh valley phantoms",
    "mil admirals": "milwaukee admirals",
    "pro bruins": "providence bruins",
    "rch americans": "rochester americans",
    "rck icehogs": "rockford icehogs",
    "sd gulls": "san diego gulls",
    "sj barracuda": "san jose barracuda",
    "spr thbirds": "springfield thunderbirds",
    "syr crunch": "syracuse crunch",
    "tex stars": "texas stars",
    "tor marlies": "toronto marlies",
    "tuc roadrunner": "tucson roadrunners",
    "uti comets": "utica comets",
    "bel senators": "belleville senators",
    "wbs penguins": "wilkes barre scranton penguins",
    # DEL / Autriche / Tchequie / Slovaquie / France
    "schwenninger wild wings": "serc wild wings",
    "schwenninger": "serc wild wings",
    "francfort lions": "lowen frankfurt",
    "lowen francfort": "lowen frankfurt",
    "bremerhaven": "fischtown pinguins",
    "ec villach sv": "ec vsv",
    "ec villacher sv": "ec vsv",
    "villach": "ec vsv",
    "vienna capitals": "upc vienna capitals",
    "viennacapitals": "upc vienna capitals",
    "sapa fehervar av19": "fehervar av19",
    "hydro fehervar av19": "fehervar av19",
    "ftc telecom": "ferencvaros",
    "ferencvarosi tc": "ferencvaros",
    "ferencvaros budapest": "ferencvaros",
    "hcb alperia": "bolzano bozen foxes",
    "val pusteria": "pustertal",
    "twk innsbruck": "innsbruck",
    "bemer pioneers vorarlberg": "pio vorarlberg",
    "moser medical graz 99ers": "graz 99ers",
    "olimpija ljubljana": "olimpija",
    "ec red bull salzburg": "rb salzburg",
    "trinec": "ocelari trinec",
    "kladno": "rytiri kladno",
    "karlovy vary": "energie karlovy vary",
    "liberec": "bili tygri liberec",
    "plzen 1929": "plzen",
    "skoda plzen": "plzen",
    "pardubice": "dynamo pardubice",
    "ces budejovice": "ceske budejovice",
    "motor ceske budejovice": "ceske budejovice",
    "verva litvinov": "litvinov",
    "hkm zvolen": "zvolen",
    "s bratislava": "slovan bratislava",
    "dukla michalov": "dukla michalovce",
    "banskabystrica": "banska bystrica",
    "05 banska bystrica": "banska bystrica",
    "21 presov": "presov",
    "spisska nova ves": "spisska nova",
    "rouen dragons": "rouen",
    "nice aigles": "nice",
}

# selections nationales : nom FR normalise des books -> graphie anglaise
# Pinnacle normalisee. Utile pour tous les books FR (Winamax, PMU, Mystake...)
# dont les noms de pays different trop du fuzzy ("Angleterre" vs "England",
# "Turquie" vs "Turkiye", "Tchequie" vs "Czechia", "Taiwan" vs "Chinese Taipei").
# Les cles sont les formes APRES norm() (accents retires, stopwords retires,
# apostrophes/tirets -> espaces).
COUNTRY_ALIASES = {
    "allemagne": "germany", "angleterre": "england", "espagne": "spain",
    "italie": "italy", "belgique": "belgium", "pays bas": "netherlands",
    "hollande": "netherlands", "suisse": "switzerland", "suede": "sweden",
    "danemark": "denmark", "norvege": "norway", "finlande": "finland",
    "islande": "iceland", "irlande": "ireland", "ecosse": "scotland",
    "pays galles": "wales", "turquie": "turkiye", "grece": "greece",
    "autriche": "austria", "hongrie": "hungary", "roumanie": "romania",
    "bulgarie": "bulgaria", "serbie": "serbia", "croatie": "croatia",
    "slovenie": "slovenia", "slovaquie": "slovakia", "tchequie": "czechia",
    "republique tcheque": "czechia", "pologne": "poland", "russie": "russia",
    "bielorussie": "belarus", "bosnie herzegovine": "bosnia and herzegovina",
    "macedoine": "north macedonia", "albanie": "albania", "chypre": "cyprus",
    "malte": "malta", "georgie": "georgia", "azerbaidjan": "azerbaijan",
    "moldavie": "moldova", "andorre": "andorra", "saint marin": "san marino",
    "iles feroe": "faroe islands", "irlande du nord": "northern ireland",
    "egypte": "egypt", "algerie": "algeria", "tunisie": "tunisia",
    "libye": "libya", "cameroun": "cameroon", "guinee": "guinea",
    "guinee bissau": "guinea bissau", "guinee equatoriale": "equatorial guinea",
    "cote d ivoire": "ivory coast", "afrique du sud": "south africa",
    "ethiopie": "ethiopia", "erythree": "eritrea", "somalie": "somalia",
    "zambie": "zambia", "namibie": "namibia", "gambie": "gambia",
    "ouganda": "uganda", "rd congo": "dr congo",
    "republique democratique du congo": "dr congo",
    "republique centrafricaine": "central african republic",
    "cap vert": "cape verde", "bresil": "brazil", "argentine": "argentina",
    "chili": "chile", "colombie": "colombia", "perou": "peru",
    "equateur": "ecuador", "bolivie": "bolivia", "mexique": "mexico",
    "etats unis": "usa", "jamaique": "jamaica", "salvador": "el salvador",
    "guyane": "french guiana", "iles caimans": "cayman islands",
    "trinite et tobago": "trinidad and tobago", "barbade": "barbados",
    "japon": "japan", "chine": "china", "coree du sud": "south korea",
    "coree du nord": "north korea", "inde": "india",
    "nouvelle zelande": "new zealand", "australie": "australia",
    "arabie saoudite": "saudi arabia", "koweit": "kuwait",
    "bahrein": "bahrain", "irak": "iraq", "syrie": "syria",
    "jordanie": "jordan", "taiwan": "chinese taipei",
    "chine taipei": "chinese taipei", "thailande": "thailand",
    "malaisie": "malaysia", "singapour": "singapore",
    "indonesie": "indonesia", "ouzbekistan": "uzbekistan",
    "kirghizistan": "kyrgyzstan", "bhoutan": "bhutan",
}
ALIASES.update(COUNTRY_ALIASES)


def norm(name: str) -> str:
    s = unicodedata.normalize("NFD", name.lower())
    s = "".join(c for c in s if unicodedata.category(c) != "Mn")
    s = re.sub(r"\(.*?\)", " ", s)
    s = re.sub(r"[^a-z0-9 ]", " ", s)
    words = [w for w in s.split() if w not in STOPWORDS]
    out = " ".join(words)
    return ALIASES.get(out, out)


def squad_tier(name: str) -> str:
    """Identifie l'echelon d'une equipe : 'youth' (U19...), 'res' (reserve/II/B),
    'fem' (feminines), combine ('fem+youth') ou '' (equipe premiere).
    Deux echelons differents = jamais le meme match.
    Couvre les notations alternatives : '19' sans U, Genclik/Juvenil/Juniors,
    Res./Reserva, Academy/Academia..."""
    s = unicodedata.normalize("NFD", name.lower())
    s = "".join(c for c in s if unicodedata.category(c) != "Mn")
    tags = []
    # U19 / U-19 / '19' isole en fin de nom / youth / juniors / genclik (TR) / juvenil (ES/PT)
    if (re.search(r"\bu-?\s?(1[6-9]|2[0-3])\b", s)
            or re.search(r"\b(1[6-9]|2[0-3])\b\s*$", s.strip())
            or re.search(r"\b(youth|junior[se]?|genclik|juvenil|primavera|academy|academia)\b", s)):
        tags.append("youth")
    if re.search(r"\b(feminin\w*|women|ladies|femenino|feminino)\b|\(f\)|\(w\)"
                 r"|\s[wf](?:\b|$)", s.strip()):
        tags.append("fem")
    if (re.search(r"\b(reserves?|reserva|castilla|jong|ii|iii|res)\b", s)
            or re.search(r"\sb$", s.strip())):
        tags.append("res")
    return "+".join(sorted(tags))


def choice_group(choice):
    """Groupe logique d'une selection pour le dedup et la detection de doublons :
    - 'ou' : tous les Over/Under d'un match forment UN seul groupe (1 seul O/U par match)
    - 'side' : victoire seche (1/0/2) + tous les handicaps asiatiques (ah*) forment
      UN seul groupe (jamais 1N2 + AH ni deux AH sur le meme match).
    Les paris gardent leur choice exact en base."""
    c = (choice or "").replace("sb:", "").strip()
    if c.startswith("ou"):
        return "ou"
    if c.startswith("ah") or c in ("1", "0", "2"):
        return "side"
    return c


def norm_tennis(name: str) -> str:
    """Normalisation tennis : reduit au NOM DE FAMILLE (+ initiale si dispo).
    Gere 'Norrie C.', 'Fernandez, Leylah Annie', 'Cameron Norrie', et les
    paires de doubles 'A / B' (normalise chaque joueur et trie)."""
    if "/" in name:
        parts = [norm_tennis(p) for p in name.split("/") if p.strip()]
        return " / ".join(sorted(p for p in parts if p))
    s = unicodedata.normalize("NFD", name.lower())
    s = "".join(c for c in s if unicodedata.category(c) != "Mn")
    s = re.sub(r"\(.*?\)", " ", s)
    if "," in s:                      # 'Fernandez, Leylah Annie' -> nom = avant la virgule
        last = s.split(",")[0]
        first = s.split(",", 1)[1]
    else:
        s2 = re.sub(r"[^a-z ]", " ", s)
        words = [w for w in s2.split() if w]
        if not words:
            return ""
        # si le dernier mot est une initiale ('norrie c') -> nom = avant-dernier bloc
        if len(words[-1]) == 1:
            last, first = " ".join(words[:-1]), words[-1]
        else:
            # convention Pinnacle/books long : le nom de famille est le DERNIER mot
            # (les noms composes perdent un bout, mais la comparaison reste discriminante)
            last, first = words[-1], " ".join(words[:-1])
    last = re.sub(r"[^a-z ]", " ", last).strip()
    first_initial = first.strip()[:1]
    return f"{last} {first_initial}".strip()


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

def pin_slug(s):
    """Slug Pinnacle, identique a la fonction du front (Yv) : minuscules,
    espaces -> '-', tout caractere hors [A-Za-z0-9_-] supprime (les lettres
    accentuees disparaissent donc au lieu d'etre translitterees), tirets
    multiples collapses, tirets de bord retires. NB : on n'utilise pas \\w de
    Python, qui garde les lettres accentuees."""
    s = str(s or "").lower()
    s = re.sub(r"\s+", "-", s)
    s = re.sub(r"[^A-Za-z0-9_\-]+", "", s)
    s = re.sub(r"-{2,}", "-", s)
    return s.strip("-")


def pinnacle_event_url(g, mid):
    """URL de la fiche du match sur pinnacle.com. Reproduit la route du front
    (:sportName/:leagueName/:participant/:matchupId) : l'id en dernier segment
    est ce qui identifie le match, le reste est cosmetique (SEO).
    Ex : /en/basketball/nba/atlanta-hawks-vs-cleveland-cavaliers/1639313823/"""
    try:
        lg = g.get("league") or {}
        sport = (lg.get("sport") or {}).get("name") or ""
        # ordre d'affichage Pinnacle (0 avant 1), comme le front
        parts = sorted(g.get("participants") or [],
                       key=lambda p: p.get("order") or 0)
        names = [p.get("name") for p in parts if p.get("name")]
        if not names:
            return ""
        return (f"https://www.pinnacle.com/en/{pin_slug(sport)}/"
                f"{pin_slug(lg.get('name'))}/"
                f"{pin_slug(' vs '.join(names))}/{mid}/")
    except Exception:
        return ""


def load_pinnacle(sport_ids):
    """2 requêtes par sport : matchups + markets. De-vig Shin du moneyline de la
    periode du sport (0 = match complet ; 6 = temps reglementaire hockey)."""
    out = []
    for ent in sport_ids:
        sid, draw = ent[0], ent[1]
        period = ent[2] if len(ent) > 2 else 0
        try:
            matchups = pin_matchups(sid)
            markets = pin_markets(sid)
        except Exception as e:
            print(f"  [warn] pinnacle sport {sid}: {e}")
            continue
        age_markets = _pin_scan_age("markets", sid)
        snap_age = float(age_markets) if age_markets is not None else 0.0
        snap_ts = time.time() - snap_age
        games = {m["id"]: m for m in matchups
                 if m.get("type") == "matchup" and not m.get("parent") and m.get("participants")}
        ml = {m["matchupId"]: m for m in markets
              if m.get("type") == "moneyline" and m.get("period") == period
              and m.get("matchupId") in games}
        # Totals (over/under) : demi-lignes uniquement (pas de push)
        totals = {}
        main_total = {}
        for m in markets:
            if m.get("type") != "total" or m.get("period") != period or m.get("matchupId") not in games:
                continue
            prices = m.get("prices") or []
            try:
                pts = prices[0].get("points")
            except (IndexError, AttributeError):
                continue
            if pts is None:
                continue
            if not m.get("isAlternate"):
                main_total[m["matchupId"]] = pts      # ligne principale Pinnacle
            if (pts * 2) % 2 != 1:    # garde x.5 seulement
                continue
            po = {p["designation"]: american_to_decimal(p["price"]) for p in prices
                  if p.get("designation") in ("over", "under") and p.get("price") is not None}
            if "over" in po and "under" in po:
                po["main"] = not m.get("isAlternate")   # ligne principale ?
                po["limit"] = _max_risk_stake(m)        # liquidite Pinnacle (USD)
                cur_mid = totals.setdefault(m["matchupId"], {})
                prev = cur_mid.get(pts)
                if prev is None or (po["main"] and not prev.get("main")):
                    cur_mid[pts] = po
                elif not prev.get("main") and (po.get("limit") or 0) > (prev.get("limit") or 0):
                    cur_mid[pts] = po
        # Spreads (handicaps asiatiques) : demi-lignes uniquement
        spreads = {}
        main_spread = {}
        for m in markets:
            if m.get("type") != "spread" or m.get("period") != period or m.get("matchupId") not in games:
                continue
            prices = m.get("prices") or []
            hp = next((p for p in prices if p.get("designation") == "home"), None)
            ap = next((p for p in prices if p.get("designation") == "away"), None)
            if not hp or not ap or hp.get("points") is None or hp.get("price") is None or ap.get("price") is None:
                continue
            pts = hp["points"]                        # handicap du domicile
            if not m.get("isAlternate"):
                main_spread[m["matchupId"]] = pts     # ligne principale Pinnacle
            if (pts * 2) % 2 != 1 and (pts * 2) % 2 != -1:   # demi-lignes seulement
                continue
            cur_mid = spreads.setdefault(m["matchupId"], {})
            prev = cur_mid.get(pts)
            entry = {
                "home": american_to_decimal(hp["price"]),
                "away": american_to_decimal(ap["price"]),
                "main": not m.get("isAlternate"),   # ligne principale ?
                "limit": _max_risk_stake(m),        # liquidite Pinnacle (USD)
            }
            if prev is None or (entry["main"] and not prev.get("main")):
                cur_mid[pts] = entry
            elif not prev.get("main") and (entry.get("limit") or 0) > (prev.get("limit") or 0):
                cur_mid[pts] = entry
        n = 0
        for mid, g in games.items():
            m = ml.get(mid)
            # Un match peut etre publie SANS moneyline (ex NCAA : spread/total
            # seulement, cas Vanderbilt). L'ancien code jetait ces matchs, donc
            # leurs handicaps et totals n'existaient pas pour nous. On garde le
            # match des qu'il a AU MOINS un marche exploitable ; probs/pin_odds
            # restent vides (aucune comparaison 1X2 possible) et margin = 0.
            probs, pin_odds, margin = {}, {}, 0.0
            pin_limit = None
            if m:
                try:
                    prices = {p["designation"]: american_to_decimal(p["price"])
                              for p in m.get("prices", [])}
                except (TypeError, ValueError):
                    prices = {}
                keys = ("home", "draw", "away") if draw else ("home", "away")
                if all(k in prices for k in keys):
                    pis = [1 / prices[k] for k in keys]
                    s = sum(pis)                       # 1 + marge
                    shin = devig_shin(pis)             # de-vig de Shin
                    pin_limit = _max_risk_stake(m)
                    if draw:
                        probs = {"1": shin[0], "0": shin[1], "2": shin[2]}
                        pin_odds = {"1": prices["home"], "0": prices["draw"],
                                    "2": prices["away"]}
                    else:
                        probs = {"1": shin[0], "2": shin[1]}
                        pin_odds = {"1": prices["home"], "2": prices["away"]}
                    margin = (s - 1) * 100
            if not probs and not totals.get(mid) and not spreads.get(mid):
                continue
            home = next((p["name"] for p in g["participants"] if p.get("alignment") == "home"),
                        g["participants"][0].get("name", "?"))
            away = next((p["name"] for p in g["participants"] if p.get("alignment") == "away"),
                        g["participants"][-1].get("name", "?"))
            # de-vig Shin des totals du match
            ou_lines = {}
            for pts, po in (totals.get(mid) or {}).items():
                sh = devig_shin([1 / po["over"], 1 / po["under"]])
                ou_lines[pts] = {"p_over": sh[0], "p_under": sh[1],
                                 "odd_over": po["over"], "odd_under": po["under"],
                                 "main": po.get("main", False),
                                 "limit": po.get("limit")}
            # de-vig Shin des spreads du match
            ah_lines = {}
            for pts, sp in (spreads.get(mid) or {}).items():
                sh = devig_shin([1 / sp["home"], 1 / sp["away"]])
                ah_lines[pts] = {"p_home": sh[0], "p_away": sh[1],
                                 "odd_home": sp["home"], "odd_away": sp["away"],
                                 "main": sp.get("main", False),
                                 "limit": sp.get("limit")}
            out.append({"sid": sid, "home": home, "away": away,
                        "nhome": norm(home), "naway": norm(away),
                        "start": g.get("startTime"), "probs": probs,
                        "pin_odds": pin_odds, "ou": ou_lines, "ah": ah_lines,
                        "pin_limit": pin_limit,
                        "league": (g.get("league") or {}).get("name", "?"),
                        "margin": margin,
                        # age reel / horodatage estime de l'instantane Pinnacle
                        # qui a servi a calculer probs et cotes
                        "pin_age": snap_age,
                        "pin_snap_ts": snap_ts,
                        "main_spread": main_spread.get(mid),
                        "main_total": main_total.get(mid),
                        "id": mid, "url": pinnacle_event_url(g, mid)})
            n += 1
        print(f"  pinnacle sport {sid}: {n} matchs")
        time.sleep(0.05)
    return out


# ---------------- matching ----------------
def parse_pin_start(iso_str):
    try:
        return datetime.fromisoformat(iso_str.replace("Z", "+00:00")).timestamp()
    except (ValueError, AttributeError):
        return None

TENNIS_SID = 33

def match_pinnacle(pin_games, sid, team_dom, team_ext, coteur_ts, unique=False):
    """Matching nom + coherence horaire (+-TIME_TOLERANCE) pour tuer les homonymes
    (equipes feminines/reserves, derbys). Tennis : normalisation par nom de famille.
    sid : int ou liste d'ids (sports multi-reseaux Pinnacle, ex rugby).
    unique : sans horaire pour trancher, exiger un candidat NETTEMENT devant les
    autres (sinon on prefere ne pas alerter plutot que de risquer le mauvais match)."""
    sids = set(sid) if isinstance(sid, (tuple, list)) else {sid}
    tennis = TENNIS_SID in sids
    nf = norm_tennis if tennis else norm
    # tennis/mma/boxe : horaires previsionnels (cartes de combat, courts) -> tolerance elargie
    tolerance = 6 * 3600 if (tennis or sids & {22, 6}) else TIME_TOLERANCE
    nd, ne = nf(team_dom), nf(team_ext)
    # echelon de l'equipe (senior / U19 / reserve / feminine) : doit correspondre
    tier_d, tier_e = squad_tier(team_dom), squad_tier(team_ext)
    best, best_score = None, 0
    second_score = 0
    for g in pin_games:
        if g["sid"] not in sids:
            continue
        if not tennis:
            g_tier_h, g_tier_a = squad_tier(g["home"]), squad_tier(g["away"])
            # la ligue Pinnacle peut porter le marqueur a la place des equipes
            # (ex 'Turkey - Super Lig U19', 'England - Premier League 2 U21')
            league_tier = squad_tier(g.get("league", ""))
            if league_tier:
                g_tier_h = "+".join(sorted(set(filter(None, (g_tier_h + "+" + league_tier).split("+")))))
                g_tier_a = "+".join(sorted(set(filter(None, (g_tier_a + "+" + league_tier).split("+")))))
            if g_tier_h != tier_d or g_tier_a != tier_e:
                continue   # U19 vs senior, reserve vs premiere, F vs M : jamais
        pin_ts = parse_pin_start(g.get("start"))
        if coteur_ts is not None:
            if pin_ts is None or abs(pin_ts - coteur_ts) > tolerance:
                continue
        # coteur_ts None (books sans horaire) : matching nom seul, seuil durci en aval
        if tennis:
            # hybride : nom de famille normalise OU fuzzy sur nom complet
            # (gere 'Alcaraz Garfia' vs 'Alcaraz', 'Fritz, Taylor Harry' vs 'Taylor Fritz')
            s_home = max(similarity(nd, nf(g["home"])),
                         similarity(norm(team_dom), g["nhome"]))
            s_away = max(similarity(ne, nf(g["away"])),
                         similarity(norm(team_ext), g["naway"]))
            score = (s_home + s_away) / 2
        else:
            score = (similarity(nd, g["nhome"]) + similarity(ne, g["naway"])) / 2
        if score > best_score:
            best, best_score = g, score
        elif score > second_score:
            second_score = score
    # sans coherence horaire, le fuzzy seul doit etre quasi parfait (anti-homonymes)
    threshold = MATCH_THRESHOLD if coteur_ts is not None else 88
    if best_score < threshold:
        return None, best_score
    if unique and second_score >= best_score - 5:
        # deux matchs se ressemblent et aucun horaire ne tranche : on s'abstient
        return None, best_score
    return best, best_score


# ---------------- compteurs du dernier cycle (watchdog du bot) ----------------
LAST_COUNTS = {"pin": 0}


# ---------------- CLV : cote de cloture Pinnacle ----------------
def _max_risk_stake(market):
    """Limite de mise publiee par Pinnacle pour un marche (maxRiskStake, USD),
    ou None. C'est la seule information de taille que l'API guest expose (pas
    de volume echange) : proxy de liquidite d'une selection."""
    for lim in (market.get("limits") or []):
        if lim.get("type") == "maxRiskStake":
            return lim.get("amount")
    return None


def _extract_quote(markets, choice, draw, period=0):
    """Cote BRUTE + proba de-viguee (Shin) d'une selection, a partir d'UNE
    SEULE photo de marches (l'endpoint par match). On ne melange jamais deux
    sources : la cote affichee et la proba viennent du meme payload, donc de
    la meme date. period : periode Pinnacle du marche (0 = match complet,
    6 = temps reglementaire hockey).
    choice : '1'/'0'/'2', 'ou<pts><over|under>' ou 'ah<pts><home|away>'.
    Retourne {"odd": cote brute, "p": proba juste, "line": ligne} ou None
    (selection absente de cette photo : marche retire/suspendu)."""
    if not isinstance(markets, list):
        return None

    def _prices(m):
        out = {}
        for p in m.get("prices") or []:
            if p.get("designation") is None or p.get("price") is None:
                continue
            try:
                out[p["designation"]] = american_to_decimal(p["price"])
            except (TypeError, ValueError):
                continue
        return out

    if choice in ("1", "0", "2"):
        keys = ("home", "draw", "away") if draw else ("home", "away")
        idx = {"1": 0, "0": 1, "2": 2 if draw else 1}.get(choice)
        if idx is None or idx >= len(keys):
            return None
        # ligne principale d'abord (isAlternate ecarte), puis fallback
        for want_main in (True, False):
            for m in markets:
                if m.get("type") != "moneyline" or m.get("period") != period:
                    continue
                if want_main and m.get("isAlternate"):
                    continue
                prices = _prices(m)
                if not all(k in prices for k in keys):
                    continue
                sh = devig_shin([1 / prices[k] for k in keys])
                margin = round((sum(1 / prices[k] for k in keys) - 1) * 100, 3)
                return {"odd": prices[keys[idx]], "p": sh[idx], "line": None,
                        "limit": _max_risk_stake(m), "margin": margin}
        return None

    if choice.startswith("ou"):
        m = re.match(r"ou([\d.]+)(over|under)$", choice)
        if not m:
            return None
        pts, side = float(m.group(1)), m.group(2)
        for want_main in (True, False):
            for mk in markets:
                if mk.get("type") != "total" or mk.get("period") != period:
                    continue
                if want_main and mk.get("isAlternate"):
                    continue
                prices = _prices(mk)
                over = next((p for p in mk.get("prices") or []
                             if p.get("designation") == "over"), None)
                if over is None or over.get("points") != pts:
                    continue
                if "over" not in prices or "under" not in prices:
                    continue
                sh = devig_shin([1 / prices["over"], 1 / prices["under"]])
                margin = round((1 / prices["over"] + 1 / prices["under"] - 1) * 100, 3)
                i = 0 if side == "over" else 1
                return {"odd": prices[side], "p": sh[i], "line": pts,
                        "limit": _max_risk_stake(mk), "margin": margin}
        return None

    if choice.startswith("ah"):
        m = re.match(r"ah(-?[\d.]+)(home|away)$", choice)
        if not m:
            return None
        pts, side = float(m.group(1)), m.group(2)   # pts = handicap domicile
        for want_main in (True, False):
            for mk in markets:
                if mk.get("type") != "spread" or mk.get("period") != period:
                    continue
                if want_main and mk.get("isAlternate"):
                    continue
                hp = next((p for p in mk.get("prices") or []
                           if p.get("designation") == "home"), None)
                ap = next((p for p in mk.get("prices") or []
                           if p.get("designation") == "away"), None)
                if (not hp or not ap or hp.get("points") is None
                        or hp.get("price") is None or ap.get("price") is None):
                    continue
                if hp["points"] != pts:          # ligne EXACTE (handicap domicile)
                    continue
                prices = _prices(mk)
                if "home" not in prices or "away" not in prices:
                    continue
                sh = devig_shin([1 / prices["home"], 1 / prices["away"]])
                margin = round((1 / prices["home"] + 1 / prices["away"] - 1) * 100, 3)
                i = 0 if side == "home" else 1
                return {"odd": prices[side], "p": sh[i], "line": pts,
                        "limit": _max_risk_stake(mk), "margin": margin}
        return None
    return None


def get_pin_quote(sport_slug, team_dom, team_ext, start_ts, choice, pin_id=None):
    """Cote Pinnacle BRUTE et proba de-viguee relues MAINTENANT.
    Avec pin_id (recommande) : lecture de l'endpoint PAR MATCH, donc une photo
    fraiche et minuscule du seul match concerne. Sinon repli sur le scan de
    ligue (memes criteres de matching que le moteur).
    Retourne {"odd", "p", "url", "age", "mid"} ou None si la selection n'existe
    plus (marche retire / match commence) ou si le match est introuvable.
    Les erreurs reseau sont propagees : l'appelant distingue ainsi "selection
    disparue" (annuler) de "lecture impossible" (garder l'ancienne cote)."""
    cfg = SPORTS[sport_slug]
    draw = cfg["draw"]
    period = cfg.get("period", 0)
    if pin_id:
        # want : la photo doit CONTENIR la selection (les payloads partiels
        # /markets/straight n'ont pas les lignes alternatives -> faux "disparu")
        markets, age = pin_match_markets(pin_id, want=choice, draw=draw, period=period)
        q = _extract_quote(markets, choice, draw, period=period)
        if not q:
            return None
        q.update({"url": "", "age": age, "mid": pin_id})
        return q
    games = load_pinnacle([(sid, draw, period) for sid in pin_ids(sport_slug)])
    pin, _score = match_pinnacle(games, SPORTS[sport_slug]["pin_id"],
                                 team_dom, team_ext, start_ts)
    if not pin:
        return None
    odd = p = None
    if choice in ("1", "0", "2"):
        odd = pin["pin_odds"].get(choice)
        p = pin["probs"].get(choice)
    elif choice.startswith("ou"):
        m = re.match(r"ou([\d.]+)(over|under)", choice)
        if m:
            line = pin["ou"].get(float(m.group(1))) or {}
            odd = line.get(f"odd_{m.group(2)}")
            p = line.get(f"p_{m.group(2)}")
    elif choice.startswith("ah"):
        m = re.match(r"ah(-?[\d.]+)(home|away)", choice)
        if m:
            line = pin["ah"].get(float(m.group(1))) or {}
            odd = line.get(f"odd_{m.group(2)}")
            p = line.get(f"p_{m.group(2)}")
    if odd is None or p is None:
        return None
    return {"odd": odd, "p": p, "url": pin.get("url", ""),
            "age": pin_data_age(), "mid": pin.get("id")}


def get_closing_odds(sport_slug, team_dom, team_ext, start_ts, choice, pin_id=None):
    """Cote Pinnacle de-viguee (juste) actuelle pour une selection.
    Appele au coup d'envoi -> cote de cloture. Retourne la cote juste ou None.
    Source unique : l'endpoint PAR MATCH (la meme photo sert a la cote brute et
    a la proba). pin_id permet d'eviter tout re-matching par nom.
    choice : '1'/'0'/'2', 'ou<pts><over|under>' ou 'ah<pts><home|away>'."""
    cfg = SPORTS[sport_slug]
    draw = cfg["draw"]
    period = cfg.get("period", 0)
    mid = pin_id
    markets = None
    if not mid:
        # repli : retrouver le match par nom + horaire (memes criteres que le scan)
        matchups = []
        try:
            for sid in pin_ids(sport_slug):
                matchups += pin_matchups(sid)
        except Exception:
            return None
        nd, ne = norm(team_dom), norm(team_ext)
        best, best_score = None, 0
        for g in matchups:
            if g.get("type") != "matchup" or g.get("parent") or not g.get("participants"):
                continue
            pin_ts = parse_pin_start(g.get("startTime"))
            if pin_ts is None or abs(pin_ts - start_ts) > TIME_TOLERANCE:
                continue
            home = next((p["name"] for p in g["participants"] if p.get("alignment") == "home"), "")
            away = next((p["name"] for p in g["participants"] if p.get("alignment") == "away"), "")
            sc = (similarity(nd, norm(home)) + similarity(ne, norm(away))) / 2
            if sc > best_score:
                best, best_score = g, sc
        if not best or best_score < MATCH_THRESHOLD:
            return None
        mid = best["id"]

    try:
        markets, _age = pin_match_markets(mid, want=choice, draw=draw, period=period)
    except Exception:
        markets = None
    # pin_match_markets() renvoie une liste vide en cas d'echec : on doit alors
    # tenter le repli ligue ci-dessous au lieu de considerer la lecture reussie.
    if markets:
        q = _extract_quote(markets, choice, draw, period=period)
        return (1 / q["p"]) if q and q.get("p") else None

    # dernier recours : scan de ligue (si l'endpoint par match est indisponible)
    league = []
    try:
        for sid in pin_ids(sport_slug):
            league += pin_markets(sid)
    except Exception:
        return None
    q = _extract_quote([m for m in league if m.get("matchupId") == mid],
                       choice, draw, period=period)
    return (1 / q["p"]) if q and q.get("p") else None


# ---------------- reglement des paris ----------------
def settle_choice(choice, score):
    """won/lost pour un choix (1/0/2, 'ou<pts><side>', 'ah<pts><side>') et un score (dom, ext)."""
    dom, ext = score
    if choice.startswith("ou"):
        m = re.match(r"ou([\d.]+)(over|under)", choice)
        if not m:
            return "void"
        pts, side = float(m.group(1)), m.group(2)
        total = dom + ext
        if total == pts:
            return "void"
        if side == "over":
            return "won" if total > pts else "lost"
        return "won" if total < pts else "lost"
    if choice.startswith("ah"):
        m = re.match(r"ah(-?[\d.]+)(home|away)", choice)
        if not m:
            return "void"
        pts, side = float(m.group(1)), m.group(2)   # pts = handicap domicile
        adj = (dom + pts) - ext                     # score dom ajuste
        if adj == 0:
            return "void"
        if side == "home":
            return "won" if adj > 0 else "lost"
        return "won" if adj < 0 else "lost"         # away = handicap inverse
    if choice == "1":
        return "won" if dom > ext else "lost"
    if choice == "2":
        return "won" if ext > dom else "lost"
    return "won" if dom == ext else "lost"   # choice == "0"
