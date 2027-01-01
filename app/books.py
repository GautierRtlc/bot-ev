"""
Lecteurs de cotes DIRECTS chez les books (source de verite au moment de l'alerte).

  - read_winamax / read_pmu / read_betclic / read_unibet / read_mystake :
    snapshots complets des matchs + cotes reelles par sport (caches courts
    pour rester discret).
  - confirm_book(...) : confirme une selection precise (cote reelle a l'instant T).

Format commun d'un snapshot book :
  {wina_match_id: {"home": str, "away": str, "nhome": str, "naway": str,
                   "start_ts": float|None, "url": str,
                   "markets": {"main": {"1": odd, "0": odd, "2": odd}}}}
"""

import json
import logging
import threading
import time

import scanner

try:
    from curl_cffi import requests as cr
except ImportError:
    cr = None

log = logging.getLogger("books")

WINA_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
           "(KHTML, like Gecko) Chrome/130.0 Safari/537.36")
# IDs verifies dans le PRELOADED_STATE (state['sports']).
# hockey = 4 : marche principal "Resultat" 3 issues temps reglementaire,
# comparable a Pinnacle period 6.
# hand exclu : marche principal books = 1N2 (3 issues), Pinnacle ML = 2 issues.
WINA_SPORT_IDS = {"foot": 1, "basket": 2, "baseball": 3, "hockey": 4, "tennis": 5,
                  "boxe": 10, "rugby": 12, "foot-us": 16, "volley": 23,
                  "mma": 117}

_wina_cache = {}          # slug -> {"ts": float, "snap": dict}
_wina_lock = threading.Lock()
WINA_TTL = 25             # un snapshot reste valide 25 s (aligne sur le cycle)

# Cache des pages match enrichies (OU+AH) : mid -> {"ts": float, "ou": dict, "ah": dict}
_wina_match_cache: dict = {}
WINA_MATCH_TTL = 60       # cotes OU/AH par match : valides 60 s
# Par cycle, on enrichit au plus N matchs pre-match pour eviter le ban (1 req/match)
WINA_ENRICH_MAX = 50

# Age maximal d'un cache de secours servi apres un ECHEC de lecture (reseau,
# anti-bot, page cassee). Au-dela, le lecteur leve BookUnavailable : mieux vaut
# suspendre les alertes du book que d'alerter sur des cotes perimees (le moteur
# compte les echecs et previent l'utilisateur via un message de sante).
STALE_CACHE_MAX = 300

# Enrichissement O/U-AH (pages match) : priorite aux matchs proches. Au-dela
# de ENRICH_NEAR_S, cap reduit (max // ENRICH_FAR_DIV) et cache plus long :
# les lignes d'un match a J-1/J-2 bougent lentement.
ENRICH_NEAR_S = 6 * 3600
ENRICH_FAR_DIV = 4
ENRICH_FAR_TTL = 300


def _enrich_is_far(start, now_ts):
    return (not start) or start > now_ts + ENRICH_NEAR_S


def _enrich_ttl(start, now_ts, ttl_near):
    """TTL du cache match : normal si proche, allonge pour un match lointain."""
    return max(ttl_near, ENRICH_FAR_TTL) if _enrich_is_far(start, now_ts) else ttl_near


def _select_enrich(items, now_ts, max_n):
    """Selection des matchs a enrichir : tri par imminence, cap complet pour
    les matchs proches, cap reduit pour les lointains, total <= max_n."""
    near, far = [], []
    for it in sorted(items, key=lambda x: x[0]):
        (far if _enrich_is_far(it[0], now_ts) else near).append(it)
    take_near = near[:max_n]
    far_cap = min(max(1, max_n // ENRICH_FAR_DIV), max_n - len(take_near))
    return take_near + (far[:far_cap] if far_cap > 0 else [])


class BookUnavailable(Exception):
    """Lecteur en echec prolonge : pas de donnees fraiches disponibles."""


# Etat de la derniere lecture, PAR THREAD : permet a confirm_book de savoir si
# le snapshot recu vient d'un cache de secours (cote potentiellement vieille de
# plusieurs minutes) ou d'une lecture reelle. Un thread-local evite qu'une
# lecture du moteur (autre thread) ecrase l'info de la lecture d'alerte.
_serve_state = threading.local()


def _serve_or_fail(cached, book, sport_slug):
    """Apres un echec de lecture : sert le cache de secours seulement s'il est
    frais (< STALE_CACHE_MAX), sinon leve BookUnavailable.
    Le recours au cache est TRACE (age reel) : l'appelant peut refuser
    d'afficher une cote perimee au lieu de la presenter comme fraiche."""
    if cached and time.time() - cached["ts"] <= STALE_CACHE_MAX:
        _serve_state.stale = {"book": book, "sport": sport_slug,
                              "age": time.time() - cached["ts"]}
        return cached["snap"]
    raise BookUnavailable(f"{book}/{sport_slug} : lecture en echec et cache "
                          f"perime (> {int(STALE_CACHE_MAX)} s)")


def _reset_serve_state():
    _serve_state.stale = None


def last_serve_stale():
    """Cache de secours utilise par la derniere lecture de CE thread :
    dict {book, sport, age} ou None si la lecture a reellement abouti."""
    return getattr(_serve_state, "stale", None)


def _extract_preloaded(text):
    i = text.find("PRELOADED_STATE")
    if i < 0:
        return None
    start = text.find("{", i)
    depth = 0
    for j in range(start, min(len(text), start + 6_000_000)):
        if text[j] == "{":
            depth += 1
        elif text[j] == "}":
            depth -= 1
            if depth == 0:
                return json.loads(text[start:j + 1])
    return None


def _wina_parse_match_markets(state, sport_slug=None):
    """Extrait les marches OU (Over/Under) et AH (Handicap Asiatique) depuis le
    PRELOADED_STATE d'une page match Winamax.
    Retourne (ou_lines, ah_lines) :
      ou_lines : {2.5: {"over": 1.64, "under": 1.82}, ...}  demi-lignes seulement
      ah_lines : {-1.5: {"home": 1.90, "away": 1.60}, ...}  demi-lignes seulement

    En hockey, Pinnacle est compare en period 6 (temps reglementaire) : les
    marches Winamax "Nombre de buts" et "Ecart de buts" incluent les
    prolongations/tirs au but. Les accepter comparait deux marches differents
    et fabriquait une fausse value systematique sur les "Moins de 4.5". On ne
    garde donc que les marches explicitement temps reglementaire.
    """
    bets = state.get("bets", {})
    outcomes = state.get("outcomes", {})
    odds = state.get("odds", {})
    ou_lines: dict = {}
    ah_lines: dict = {}
    wina_ou_types = {"nombre buts", "nombre points", "nombre jeux"}
    wina_ah_types = {"ecart buts", "ecart points", "ecart jeux"}
    for b in bets.values():
        tmpl = b.get("template")
        bname = scanner.norm(b.get("betTypeName") or "")
        sval = b.get("specialBetValue") or ""
        if sport_slug == "hockey":
            help_txt = scanner.norm(b.get("betTypeHelp") or "")
            if ("hors prolongation" not in help_txt
                    and "temps reglementaire" not in help_txt):
                continue
        # ---- Over/Under (match complet uniquement, jamais mi-temps/QT/equipe) ----
        if tmpl == "OverUnder" and bname in wina_ou_types and sval.startswith("total="):
            try:
                pts = float(sval.split("=", 1)[1])
            except ValueError:
                continue
            if (pts * 2) % 2 != 1:   # demi-lignes uniquement (pas de push)
                continue
            over_odd = under_odd = None
            for oid in b.get("outcomes", []):
                out = outcomes.get(str(oid))
                if not out:
                    continue
                code = out.get("code")
                val = odds.get(str(oid))
                if not val or float(val) <= 1.01:
                    continue
                if code == "over":
                    over_odd = float(val)
                elif code == "under":
                    under_odd = float(val)
            if over_odd and under_odd:
                inv = 1 / over_odd + 1 / under_odd
                if 1.00 <= inv <= 1.25:
                    ou_lines[pts] = {"over": over_odd, "under": under_odd}
        # ---- Asian Handicap (match complet uniquement) ----
        elif tmpl == "asian_handicap" and bname in wina_ah_types and sval.startswith("hcp="):
            try:
                hcap = float(sval.split("=", 1)[1])
            except ValueError:
                continue
            if (hcap * 2) % 2 != 1:  # demi-lignes uniquement
                continue
            b_outs = b.get("outcomes", [])
            if len(b_outs) != 2:
                continue
            val1 = odds.get(str(b_outs[0]))
            val2 = odds.get(str(b_outs[1]))
            if val1 and val2 and float(val1) > 1.01 and float(val2) > 1.01:
                inv = 1 / float(val1) + 1 / float(val2)
                if 1.00 <= inv <= 1.25:
                    ah_lines[hcap] = {"home": float(val1), "away": float(val2)}
    return ou_lines, ah_lines


def _wina_enrich_match(mid, force=False, sport_slug=None):
    """Charge la page match Winamax (ou lit le cache) et retourne (ou_lines, ah_lines).
    Priorite au cache court (60 s) sauf si force=True (relecture avant alerte)."""
    now = time.time()
    cached = _wina_match_cache.get(mid)
    if not force and cached and now - cached["ts"] < WINA_MATCH_TTL:
        return cached["ou"], cached["ah"]
    if cr is None:
        return {}, {}
    try:
        r = cr.get(f"https://www.winamax.fr/paris-sportifs/match/{mid}",
                   impersonate="chrome124", timeout=12,
                   headers={"User-Agent": WINA_UA})
        if r.status_code != 200:
            return {}, {}
        state = _extract_preloaded(r.text)
        if not state:
            return {}, {}
        ou, ah = _wina_parse_match_markets(state, sport_slug)
        _wina_match_cache[mid] = {"ts": now, "ou": ou, "ah": ah}
        return ou, ah
    except Exception:
        return {}, {}


def read_winamax(sport_slug, force=False):
    """Snapshot des matchs + cotes 1N2/ML reelles Winamax du sport (cache 45 s)."""
    if cr is None:
        return {}
    wid = WINA_SPORT_IDS.get(sport_slug)
    if wid is None:
        return {}
    with _wina_lock:
        cached = _wina_cache.get(sport_slug)
        if not force and cached and time.time() - cached["ts"] < WINA_TTL:
            return cached["snap"]
    try:
        r = cr.get(f"https://www.winamax.fr/paris-sportifs/sports/{wid}",
                   impersonate="chrome124", timeout=15,
                   headers={"User-Agent": WINA_UA})
        if r.status_code != 200:
            log.warning("winamax %s -> %d", sport_slug, r.status_code)
            return _serve_or_fail(cached, "Winamax", sport_slug)
        state = _extract_preloaded(r.text)
        if not state:
            return _serve_or_fail(cached, "Winamax", sport_slug)
    except Exception:
        log.exception("read_winamax %s", sport_slug)
        return _serve_or_fail(cached, "Winamax", sport_slug)

    matches = state.get("matches", {})
    bets = state.get("bets", {})
    odds = state.get("odds", {})
    snap = {}
    # Collecte des matchs a enrichir (ceux sans cache OU/AH frais) trie par imminence
    to_enrich = []
    now_ts = time.time()
    for mid, m in matches.items():
        title = m.get("title") or ""
        if " - " not in title:
            continue
        dom, ext = (x.strip() for x in title.split(" - ", 1))
        bet = bets.get(str(m.get("mainBetId", "")))
        if not bet:
            continue
        outcomes = bet.get("outcomes", [])
        cotes = [odds.get(str(o)) for o in outcomes]
        if not cotes or not all(cotes):
            continue
        if len(cotes) == 3:
            market = {"1": float(cotes[0]), "0": float(cotes[1]), "2": float(cotes[2])}
        elif len(cotes) == 2:
            market = {"1": float(cotes[0]), "2": float(cotes[1])}
        else:
            continue
        mid_i = int(mid)
        start = m.get("matchStart")
        if sport_slug == "hockey":
            # Winamax hockey : O/U et AH incluent prolongations/tirs au but,
            # incomparables avec Pinnacle period 6 (temps reglementaire).
            # Aucune page match a charger, on garde seulement le 1N2.
            ou, ah = {}, {}
        else:
            cached_m = _wina_match_cache.get(mid_i)
            fresh_m = (cached_m and now_ts - cached_m["ts"]
                       < _enrich_ttl(start, now_ts, WINA_MATCH_TTL))
            ou = cached_m["ou"] if fresh_m else None
            ah = cached_m["ah"] if fresh_m else None
        snap[mid_i] = {
            "home": dom, "away": ext,
            "nhome": scanner.norm(dom), "naway": scanner.norm(ext),
            "start_ts": m.get("matchStart"),
            "url": f"https://www.winamax.fr/paris-sportifs/match/{mid}",
            "markets": {"main": market},
            "_ou": ou,  # None = a enrichir ; dict = cache frais
            "_ah": ah,
        }
        if ou is None:
            st = start or now_ts + 999999
            if st >= now_ts + 300:     # ne pas gaspiller le quota sur des matchs live/imminents
                to_enrich.append((st, mid_i))
    # Enrichissement parallele : proches d'abord, cap reduit pour les lointains
    to_fetch = [mid for _, mid in _select_enrich(to_enrich, now_ts, WINA_ENRICH_MAX)]
    if to_fetch:
        from concurrent.futures import ThreadPoolExecutor, as_completed
        with ThreadPoolExecutor(max_workers=4, thread_name_prefix="wina_enrich") as ex:
            futs = {ex.submit(_wina_enrich_match, mid): mid for mid in to_fetch}
            for f in as_completed(futs):
                mid = futs[f]
                try:
                    ou, ah = f.result()
                except Exception:
                    ou, ah = {}, {}
                snap[mid]["_ou"] = ou
                snap[mid]["_ah"] = ah
    # Finalise les marches de chaque match
    n_ou = n_ah = 0
    for e in snap.values():
        ou = e.pop("_ou") or {}
        ah = e.pop("_ah") or {}
        if ou:
            e["markets"]["ou"] = ou
            n_ou += 1
        if ah:
            e["markets"]["ah"] = ah
            n_ah += 1
    with _wina_lock:
        _wina_cache[sport_slug] = {"ts": time.time(), "snap": snap}
    log.info("winamax %s : %d matchs lus en direct (%d avec O/U, %d avec AH)",
             sport_slug, len(snap), n_ou, n_ah)
    return snap


# ===================== PMU (Kambi) =====================
KAMBI_PMU = "https://eu.offering-api.kambicdn.com/offering/v2018/pmusportsfr"
KAMBI_SPORTS = {"foot": "football", "tennis": "tennis", "basket": "basketball",
                "hockey": "ice_hockey", "foot-us": "american_football",
                "volley": "volleyball", "hand": "handball", "baseball": "baseball",
                "mma": "ufc_mma", "boxe": "boxing", "rugby": "rugby_union"}
_pmu_cache = {}
_pmu_lock = threading.Lock()
PMU_TTL = 30


def _pmu_slug(name):
    import re as _re
    import unicodedata as _u
    s = _u.normalize("NFD", name.lower())
    s = "".join(ch for ch in s if _u.category(ch) != "Mn")
    s = s.replace("'", "").replace("\u2019", "")
    return _re.sub(r"[^a-z0-9]+", "-", s).strip("-")


# arbre Kambi : group ids par sport (pour decouvrir les pays et leurs eventCount)
KAMBI_GROUP_IDS = {
    "foot": 1000093190,
    "basket": 1000093204,
    "foot-us": 1000093199,
    "tennis": 1000093193,
}
_kambi_countries = {}      # sport -> [(termKey, eventCount)], rafraichi toutes les 30 min
_kambi_countries_ts = {}


def _pmu_country_keys(sport_slug, kambi):
    """Liste des pays (termKeys) du sport, tries par volume. Cache 30 min."""
    import requests
    now = time.time()
    if now - _kambi_countries_ts.get(sport_slug, 0) < 1800:
        return _kambi_countries.get(sport_slug, [])
    gid = KAMBI_GROUP_IDS.get(sport_slug)
    keys = []
    if gid:
        try:
            r = requests.get(f"{KAMBI_PMU}/group/{gid}.json?lang=fr_MC&market=FR",
                             headers={"User-Agent": WINA_UA}, timeout=15)
            if r.status_code == 200:
                for c in (r.json().get("group", {}).get("groups") or []):
                    if c.get("termKey") and (c.get("eventCount") or 0) > 0:
                        keys.append((c["termKey"], c.get("eventCount", 0)))
                keys.sort(key=lambda x: -x[1])
        except Exception:
            pass
    _kambi_countries[sport_slug] = keys
    _kambi_countries_ts[sport_slug] = now
    return keys


PMU_MAX_COUNTRIES = 12   # pays les plus fournis requetes individuellement par cycle


def read_pmu(sport_slug, force=False):
    """Snapshot PMU via Kambi (cache 60 s). Le listView all/all/all etant tronque,
    on requete en plus les N pays les plus fournis (foot)."""
    import requests
    kambi = KAMBI_SPORTS.get(sport_slug)
    if not kambi:
        return {}
    with _pmu_lock:
        cached = _pmu_cache.get(sport_slug)
        if not force and cached and time.time() - cached["ts"] < PMU_TTL:
            return cached["snap"]
    events = []
    try:
        r = requests.get(
            f"{KAMBI_PMU}/listView/{kambi}/all/all/all/matches.json"
            f"?channel_id=1&client_id=200&lang=fr_MC&market=FR&useCombined=true",
            headers={"User-Agent": WINA_UA}, timeout=15)
        if r.status_code == 200:
            events += r.json().get("events", [])
        else:
            log.warning("pmu %s -> %d", sport_slug, r.status_code)
            return _serve_or_fail(cached, "PMU", sport_slug)
        from concurrent.futures import ThreadPoolExecutor, as_completed
        country_keys = [tk for tk, _n in _pmu_country_keys(sport_slug, kambi)[:PMU_MAX_COUNTRIES]]
        def _fetch_country(tk):
            try:
                rc = requests.get(
                    f"{KAMBI_PMU}/listView/{kambi}/{tk}/all/all/matches.json"
                    f"?channel_id=1&client_id=200&lang=fr_MC&market=FR&useCombined=true",
                    headers={"User-Agent": WINA_UA}, timeout=12)
                if rc.status_code == 200:
                    return rc.json().get("events", [])
            except Exception:
                pass
            return []
        if country_keys:
            with ThreadPoolExecutor(max_workers=5, thread_name_prefix="pmu_country") as ex:
                futs = [ex.submit(_fetch_country, tk) for tk in country_keys]
                for f in as_completed(futs):
                    events += f.result()
    except Exception:
        log.exception("read_pmu %s", sport_slug)
        return _serve_or_fail(cached, "PMU", sport_slug)
    if not events:
        # reponse valide mais aucun match pour ce sport : legitime (sport vide).
        # On vide le cache plutot que de servir indefiniment un vieux snapshot.
        with _pmu_lock:
            _pmu_cache[sport_slug] = {"ts": time.time(), "snap": {}}
        return {}

    # structure du marche attendu par sport : doit correspondre au moneyline Pinnacle
    # (foot/hockey = 3 issues temps reglementaire, aligne sur Pinnacle period 0 / 6)
    draw_expected = scanner.SPORTS.get(sport_slug, {}).get("draw", False)
    if sport_slug in ("hand",):   # 1N2 book vs ML Pinnacle 2 issues : incomparable
        return {}

    snap = {}
    for item in events:
        e = item.get("event") or {}
        home, away = e.get("homeName"), e.get("awayName")
        if not home or not away:
            continue
        market = {}
        ou_lines = {}   # pts -> {"over": odd, "under": odd}
        ah_lines = {}   # hcap -> {"home": odd, "away": odd}
        for bo in item.get("betOffers") or []:
            bt_id = (bo.get("betOfferType") or {}).get("id")
            crit = ((bo.get("criterion") or {}).get("label") or "").lower()
            if bt_id == 2 and not market:   # 2 = Match (1N2/12)
                for o in bo.get("outcomes") or []:
                    odds = o.get("odds")
                    if odds is None or o.get("status") != "OPEN":
                        continue
                    # Au basket/tennis le label est le nom d'equipe/joueur :
                    # on parse le type standard Kambi (OT_ONE/OT_CROSS/OT_TWO),
                    # avec fallback sur les labels 1/X/N/2 (foot).
                    otype, lbl = o.get("type"), o.get("label")
                    if otype == "OT_ONE" or (otype is None and lbl == "1"):
                        market["1"] = odds / 1000
                    elif otype == "OT_CROSS" or (otype is None and lbl in ("X", "N")):
                        market["0"] = odds / 1000
                    elif otype == "OT_TWO" or (otype is None and lbl == "2"):
                        market["2"] = odds / 1000
            elif bt_id == 6 and not any(x in crit for x in ("mi-temps", "quart", "set", "intervalle")):
                over = under = pts = None
                for o in bo.get("outcomes") or []:
                    if o.get("odds") is None or o.get("status") != "OPEN":
                        continue
                    line = o.get("line")
                    if line is None:
                        continue
                    pts = line / 1000
                    lbl = (o.get("label") or "").lower()
                    if lbl.startswith("plus") or lbl.startswith("over"):
                        over = o["odds"] / 1000
                    elif lbl.startswith("moins") or lbl.startswith("under"):
                        under = o["odds"] / 1000
                if over and under and pts and abs(pts * 2) % 2 == 1:   # demi-lignes only
                    ou_lines[pts] = {"over": over, "under": under}
            elif bt_id == 1 and not any(x in crit for x in ("mi-temps", "quart", "set")):
                # 1 = Handicap 2-voies (basket / foot-us : Prol. inc.)
                outs = bo.get("outcomes") or []
                if len(outs) == 2:
                    o1 = next((o for o in outs if o.get("type") == "OT_ONE" and o.get("status") == "OPEN"), None)
                    o2 = next((o for o in outs if o.get("type") == "OT_TWO" and o.get("status") == "OPEN"), None)
                    if (o1 and o2 and o1.get("odds") and o2.get("odds")
                            and o1.get("line") is not None and o2.get("line") is not None
                            and o1["line"] == -o2["line"]):
                        hcap = o1["line"] / 1000
                        if abs(hcap * 2) % 2 == 1:
                            ah_lines[hcap] = {"home": o1["odds"] / 1000, "away": o2["odds"] / 1000}
        if not market:
            continue
        # coherence de structure : nb d'issues du book = nb d'issues Pinnacle
        has_draw = "0" in market
        if has_draw != draw_expected:
            continue
        try:
            from datetime import datetime as _dt
            start_ts = _dt.fromisoformat(e.get("start", "")[:19] + "+00:00").timestamp()
        except (ValueError, TypeError):
            start_ts = None
        path = e.get("path") or []
        path_items = [p.get("name", "") for p in path if p.get("name")]
        if not path_items:
            path_items = [sport_slug]
        path_str = "/".join(_pmu_slug(x) for x in path_items)
        match_slug = f"{_pmu_slug(home)}---{_pmu_slug(away)}"
        url = f"https://www.pmu.fr/sport/{path_str}/{match_slug}/{e['id']}"
        markets = {"main": market}
        if ou_lines:
            markets["ou"] = ou_lines
        if ah_lines:
            markets["ah"] = ah_lines
        snap[int(e["id"])] = {
            "home": home, "away": away,
            "nhome": scanner.norm(home), "naway": scanner.norm(away),
            "start_ts": start_ts, "url": url,
            "markets": markets,
        }
    with _pmu_lock:
        _pmu_cache[sport_slug] = {"ts": time.time(), "snap": snap}
    n_ou = sum(1 for v in snap.values() if v["markets"].get("ou"))
    n_ah = sum(1 for v in snap.values() if v["markets"].get("ah"))
    log.info("pmu %s : %d matchs lus en direct (%d avec O/U, %d avec AH)",
             sport_slug, len(snap), n_ou, n_ah)
    return snap


# ===================== BETCLIC (m.betclic.fr, JSON inline) =====================
BETCLIC_SECTIONS = {
    "foot": "football-sfootball", "tennis": "tennis-stennis",
    "basket": "basketball-sbasketball", "hockey": "hockey-sur-glace-sice-hockey",
    "volley": "volleyball-svolleyball", "hand": "handball-shandball",
    "baseball": "baseball-sbaseball", "boxe": "boxe-sboxing",
    "rugby": "rugby-a-xv-srugby-union",
}
# Betclic foot-us/mma retires : leurs pages ne renvoient aucun match (0 lu).
# Enrichissement O/U utile seulement sur les sports ou Betclic publie ces marches
# (tennis : aucune ligne O/U lue malgre les lectures de pages match -> coupe).
BETCLIC_OU_SPORTS = {"foot", "basket"}
BETCLIC_UA = ("Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/155.0.0.0 Mobile Safari/537.36")
_betclic_cache = {}
_betclic_lock = threading.Lock()
BETCLIC_TTL = 45
_betclic_match_cache = {}
BETCLIC_MATCH_TTL = 60
BETCLIC_ENRICH_MAX = 30
BETCLIC_MAX_COMPS = 20


def _betclic_parse_page(html, section):
    """Extrait les matchs + cotes du JSON inline Betclic.
    Structure : blocs JSON contenant matchId, contestants [{name},...],
    matchDateUtc et market{mainSelections:[{name, odds},...]} +
    specialOddsBlock pour les OU/AH."""
    import re as _re
    out = {}
    # decouper par bloc mainSelections, remonter dans les 8000 chars precedents
    for ms in _re.finditer(r'"mainSelections"\s*:\s*\[(.{0,4000}?)\}\s*\]', html, _re.S):
        before = html[max(0, ms.start() - 8000):ms.start()]
        mid_m = _re.findall(r'"matchId"\s*:\s*"?(\d{10,20})"?', before)
        if not mid_m:
            continue
        mid = int(mid_m[-1])
        if mid in out:
            continue
        cont = _re.findall(r'"contestants"\s*:\s*\[(.{0,1200}?)\]\s*,', before, _re.S)
        names = _re.findall(r'"name"\s*:\s*"([^"]+)"', cont[-1]) if cont else []
        if len(names) < 2:
            # fallback : les selections 1 et 3 du mainSelections sont les equipes
            sel_names = _re.findall(r'"name"\s*:\s*"([^"]{1,40})"\s*,\s*"betslipName"',
                                    ms.group(1))
            if len(sel_names) >= 2:
                names = [sel_names[0], sel_names[-1]]
            else:
                continue
        home, away = names[0], names[1]
        dates = _re.findall(r'"matchDateUtc"\s*:\s*"([^"]+)"', before)
        start_ts = None
        if dates:
            try:
                from datetime import datetime as _dt
                start_ts = _dt.fromisoformat(dates[-1][:19] + "+00:00").timestamp()
            except ValueError:
                pass
        entries = _re.findall(
            r'"name"\s*:\s*"([^"]{1,40})"\s*,\s*"betslipName"[^{}]*?"odds"\s*:\s*([\d.]+)',
            ms.group(1))
        market = {}
        for name, odd in entries[:3]:
            low = name.lower()
            if low in ("nul", "match nul", "x", "egalite"):
                market["0"] = float(odd)
            elif scanner.norm(name) == scanner.norm(home) and "1" not in market:
                market["1"] = float(odd)
            elif "2" not in market:
                market["2"] = float(odd)
        if "1" not in market or "2" not in market:
            continue
        # url : lien -m<mid> si present dans la page, sinon rien
        # (le slug de section des liens Betclic peut differer de celui de l'URL :
        #  ex. hockey-sur-glace-sice_hockey vs hockey-sur-glace-sice-hockey)
        url_m = _re.search(
            rf'href="(/[a-z0-9_\-]+/[a-z0-9_\-]+-c\d+/[a-z0-9_\-]+-m{mid})"', html)
        url = f"https://www.betclic.fr{url_m.group(1)}" if url_m else f"https://www.betclic.fr/{section}"
        out[mid] = {
            "home": home, "away": away,
            "nhome": scanner.norm(home), "naway": scanner.norm(away),
            "start_ts": start_ts,
            "url": url,
            "markets": {"main": market},
        }
    return out


def _betclic_parse_match_ou(html):
    """Extrait les lignes Over/Under d'une page match Betclic (HTML SSR)."""
    import re as _re
    ou_lines = {}
    targets = ("nombre total buts", "nombre total points")
    parts = html.split('marketBox_headTitleWrapper">')
    for part in parts[1:]:
        title = scanner.norm(part.split("<", 1)[0])
        if title not in targets:
            continue
        pairs = _re.findall(
            r'marketBox_label[^>]*>(?:<span[^>]*>)?\s*([+\-])\s*de\s*([\d,]+)\s*<.*?btn_label[^>]*>\s*([\d,]+)',
            part, _re.S)
        tmp = {}
        for sign, pts_s, odd_s in pairs:
            try:
                pts = float(pts_s.replace(",", "."))
                odd = float(odd_s.replace(",", "."))
            except ValueError:
                continue
            if (pts * 2) % 2 != 1 or odd <= 1.01:
                continue
            side = "over" if sign == "+" else "under"
            tmp.setdefault(pts, {})[side] = odd
        for pts, sides in tmp.items():
            over, under = sides.get("over"), sides.get("under")
            if over and under and 1.00 <= (1 / over + 1 / under) <= 1.25:
                ou_lines[pts] = {"over": over, "under": under}
    return ou_lines


def _betclic_enrich_match(mid, url, force=False):
    """Lit la page match Betclic et met en cache les cotes O/U."""
    cached = _betclic_match_cache.get(mid)
    now_ts = time.time()
    if not force and cached and now_ts - cached["ts"] < BETCLIC_MATCH_TTL:
        return cached["ou"]
    ou = {}
    try:
        m_url = url.replace("https://www.betclic.fr", "https://m.betclic.fr")
        r = cr.get(m_url, impersonate="chrome124", timeout=12,
                   headers={"User-Agent": BETCLIC_UA})
        if r.status_code == 200:
            ou = _betclic_parse_match_ou(r.text)
    except Exception:
        pass
    _betclic_match_cache[mid] = {"ts": time.time(), "ou": ou}
    return ou


def _betclic_comp_urls(html_text, section):
    """URLs des pages competition d'une section Betclic.
    Deux sources : liens href, et ids du JSON inline (dont le format hockey
    'competitionId + sportCode ice_hockey' qui n'a pas de bloc 'competition')."""
    import re as _re
    comp_ids = set(_re.findall(r'"competition"\s*:\s*\{"id"\s*:\s*"(\d+)"', html_text))
    comp_ids |= set(_re.findall(
        r'"competitionId"\s*:\s*"?(\d+)"?(?=[^{}]{0,400}?"sportCode"\s*:\s*"ice_hockey")',
        html_text))
    comp_ids |= set(_re.findall(
        r'"sportCode"\s*:\s*"ice_hockey"[^{}]{0,400}?"competitionId"\s*:\s*"?(\d+)"?',
        html_text))
    comp_urls = {f"/{section}/x-c{cid}" for cid in comp_ids}
    comp_urls |= set(_re.findall(rf'href="(/{section}/[a-z0-9_\-]+-c\d+)"', html_text))
    return sorted(comp_urls)


def read_betclic(sport_slug, force=False):
    """Snapshot Betclic : crawl leger des pages competition (cotes inline). Cache 75 s."""
    if cr is None:
        return {}
    section = BETCLIC_SECTIONS.get(sport_slug)
    if not section:
        return {}
    with _betclic_lock:
        cached = _betclic_cache.get(sport_slug)
        if not force and cached and time.time() - cached["ts"] < BETCLIC_TTL:
            return cached["snap"]
    import re as _re
    from concurrent.futures import ThreadPoolExecutor, as_completed
    snap = {}
    try:
        r = cr.get(f"https://m.betclic.fr/{section}", impersonate="chrome124",
                   timeout=15, headers={"User-Agent": BETCLIC_UA})
        if r.status_code != 200:
            return _serve_or_fail(cached, "Betclic", sport_slug)
        snap.update(_betclic_parse_page(r.text, section))
        # decouverte via les competition ids du JSON inline (plus complets que les liens)
        # l'URL accepte un slug arbitraire : /x-c<id> fonctionne
        comp_list = _betclic_comp_urls(r.text, section)[:BETCLIC_MAX_COMPS]
        if comp_list:
            def _fetch_betclic_comp(comp):
                try:
                    rc = cr.get(f"https://m.betclic.fr{comp}", impersonate="chrome124",
                                timeout=12, headers={"User-Agent": BETCLIC_UA})
                    if rc.status_code == 200:
                        return _betclic_parse_page(rc.text, section)
                except Exception:
                    pass
                return {}
            with ThreadPoolExecutor(max_workers=5, thread_name_prefix="betclic_comp") as ex:
                futs = [ex.submit(_fetch_betclic_comp, c) for c in comp_list]
                for f in as_completed(futs):
                    snap.update(f.result())
        # Enrichissement O/U sur les matchs les plus proches ayant une URL match
        # (sports ou Betclic publie effectivement des lignes O/U uniquement)
        now_ts = time.time()
        to_enrich = []
        for mid, e in (snap.items() if sport_slug in BETCLIC_OU_SPORTS else ()):
            if f"-m{mid}" not in e.get("url", ""):
                continue
            st = e.get("start_ts") or now_ts + 999999
            cm = _betclic_match_cache.get(mid)
            if cm and now_ts - cm["ts"] < _enrich_ttl(st, now_ts, BETCLIC_MATCH_TTL):
                if cm["ou"]:
                    e["markets"]["ou"] = cm["ou"]
            elif st >= now_ts + 300:
                to_enrich.append((st, mid, e["url"]))
        selected = _select_enrich(to_enrich, now_ts, BETCLIC_ENRICH_MAX)
        if selected:
            with ThreadPoolExecutor(max_workers=4, thread_name_prefix="betclic_ou") as ex:
                futs = {ex.submit(_betclic_enrich_match, mid, url): mid
                        for _, mid, url in selected}
                for f in as_completed(futs):
                    mid = futs[f]
                    try:
                        ou = f.result()
                        if ou:
                            snap[mid]["markets"]["ou"] = ou
                    except Exception:
                        pass
    except Exception:
        log.exception("read_betclic %s", sport_slug)
        return _serve_or_fail(cached, "Betclic", sport_slug)
    n_ou = sum(1 for e in snap.values() if e["markets"].get("ou"))
    with _betclic_lock:
        _betclic_cache[sport_slug] = {"ts": time.time(), "snap": snap}
    log.info("betclic %s : %d matchs lus en direct (%d avec O/U)", sport_slug, len(snap), n_ou)
    return snap


# ===================== UNIBET (pages SSR) =====================
UNIBET_SECTIONS = {
    "foot": "paris-football", "tennis": "paris-tennis", "basket": "paris-basketball",
    "hockey": "paris-hockey-sur-glace", "foot-us": "paris-foot-americain",
    "volley": "paris-volley-ball", "hand": "paris-handball", "baseball": "paris-baseball",
    "mma": "paris-ufc-mma", "boxe": "paris-boxe", "rugby": "paris-rugby",
}
_unibet_cache = {}
_unibet_lock = threading.Lock()
UNIBET_TTL = 45
UNIBET_MAX_COMPS = 15
_unibet_match_cache = {}
UNIBET_MATCH_TTL = 60
UNIBET_ENRICH_MAX = 25
# sports dont l'ordre/structure des cotes HTML Unibet n'est PAS le simple 1(/N)/2 :
# rugby (ordre different), foot-us (cotes multiples)
UNIBET_UNSUPPORTED = {"rugby", "foot-us", "hand"}


def _unibet_parse_page(html, section, draw_expected):
    import re as _re
    out = {}
    for m in _re.finditer(
            rf'href="(/{section}/[a-z0-9\-/]+/(\d+)/([a-z0-9\-]+)-vs-([a-z0-9\-]+))"', html):
        url, uid, hslug, aslug = m.group(1), int(m.group(2)), m.group(3), m.group(4)
        if uid in out or "cotes-boostees" in url:
            continue
        seg = html[m.end():m.end() + 3500]
        # Ne jamais déborder sur le match suivant (évite les faux 1/2 quand Unibet masque le favori)
        next_ev = _re.search(rf'href="/{section}/', seg)
        if next_ev:
            seg = seg[:next_ev.start()]
        # Extraction robuste basée sur les balises de label et de données Unibet
        # Exemple : class="psel-outcome__label">Real Madrid</span>...class="psel-outcome__data">1,14</span>
        # Gère les entiers ("11") et les décimaux ("7,30")
        raw_items = _re.findall(
            r'class="psel-outcome__label">([^<]+)</span>.*?class="psel-outcome__data">([^<]+)</span>',
            seg, _re.S)
        # Rejette les labels de handicap / total / paris spéciaux
        bad_lbl_re = _re.compile(r'[\[\]]|[+-]\s*\d|\b(?:plus|moins|over|under|oui|non|yes|no)\b', _re.I)
        raw_items = [(lbl, odd) for lbl, odd in raw_items if not bad_lbl_re.search(lbl)]
        if not raw_items:
            continue

        home = hslug.replace("-", " ")
        away = aslug.replace("-", " ")
        nhome = scanner.norm(home)
        naway = scanner.norm(away)

        market = {}
        for lbl_raw, odd_raw in raw_items[:4]:
            lbl = lbl_raw.strip().lower()
            try:
                val = float(odd_raw.strip().replace(",", "."))
            except ValueError:
                continue
            if val <= 1.01:
                continue
            nlbl = scanner.norm(lbl)
            if lbl in ("n", "nul", "match nul", "x", "egalite"):
                market["0"] = val
            elif scanner.similarity(nlbl, nhome) >= 60 and "1" not in market:
                market["1"] = val
            elif scanner.similarity(nlbl, naway) >= 60 and "2" not in market:
                market["2"] = val
            elif draw_expected and len(market) == 0 and lbl == "1":
                market["1"] = val
            elif draw_expected and len(market) == 1 and lbl in ("x", "n"):
                market["0"] = val
            elif len(market) == 2 and lbl == "2":
                market["2"] = val

        # Fallback pour sports à 2 issues (tennis / basket) si les noms complets diffèrent des slugs
        if not draw_expected and ("1" not in market or "2" not in market) and len(raw_items) >= 2:
            try:
                v1 = float(raw_items[0][1].strip().replace(",", "."))
                v2 = float(raw_items[1][1].strip().replace(",", "."))
                nl0 = scanner.norm(raw_items[0][0])
                nl1 = scanner.norm(raw_items[1][0])
                # Détermine qui est home et qui est away en comparant les sommes de similarités
                if scanner.similarity(nl0, nhome) + scanner.similarity(nl1, naway) >= \
                   scanner.similarity(nl0, naway) + scanner.similarity(nl1, nhome):
                    market = {"1": v1, "2": v2}
                else:
                    market = {"1": v2, "2": v1}
            except Exception:
                pass

        need = ("1", "0", "2") if draw_expected else ("1", "2")
        if not all(k in market for k in need):
            continue
        inv = sum(1 / market[k] for k in need)
        if not (1.00 <= inv <= 1.25):      # marge bookmaker cohérente requise
            continue

        out[uid] = {
            "home": home, "away": away,
            "nhome": nhome, "naway": naway,
            "start_ts": _unibet_start_ts(seg),
            "url": f"https://www.unibet.fr{url}",
            "markets": {"main": market},
        }
    return out


def _unibet_start_ts(seg):
    """Horaire d'un event Unibet a partir de la page SSR ('À 09h30',
    'Demain à 01h00'). La page ne donne pas toujours la date : on utilise le
    marqueur 'Demain'/'Aujourd'hui' quand il existe, sinon on prend le prochain
    passage de cette heure (aujourd'hui si encore a venir, sinon demain). Un
    event reellement plus lointain ne trouvera aucun match Pinnacle dans la
    tolerance horaire -> aucune alerte (jamais de mauvais match)."""
    import re as _re
    from datetime import datetime as _dt
    from datetime import timedelta as _td
    try:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo("Europe/Paris")
    except Exception:
        # repli : heure locale du conteneur (TZ=Europe/Paris dans docker-compose)
        tz = None
    head = seg.split("href=", 1)[0]
    m = _re.search(r"(demain|aujourd'?hui)?\s*(?:à|a)\s*(\d{1,2})\s*[h:]\s*(\d{2})",
                   head, _re.I)
    if not m:
        return None
    try:
        now = _dt.now(tz)
        day = (m.group(1) or "").lower()
        cand = now.replace(hour=int(m.group(2)), minute=int(m.group(3)),
                           second=0, microsecond=0)
        if day.startswith("demain"):
            cand = cand + _td(days=1)
        elif day.startswith("aujourd"):
            pass
        elif cand.timestamp() < now.timestamp() - 1800:
            cand = cand + _td(days=1)
        return cand.timestamp()
    except Exception:
        return None


def _unibet_full_match_period(period):
    """Vrai uniquement pour une periode de match complet (pas mi-temps,
    quart-temps, tiers-temps ni set). Unibet range ces lignes dans la meme
    page avec des descriptions identiques : les melanger faussait les cotes
    (ex. handicap -0,5 du 3e tiers-temps alerte comme handicap du match)."""
    import unicodedata
    p = (period or "").strip().lower()
    p = "".join(ch for ch in unicodedata.normalize("NFKD", p)
                if not unicodedata.combining(ch))
    p = " ".join(p.split())
    return p in ("", "match", "90 mins", "90 minutes", "temps reglementaire",
                 "prolongations incluses")


def _unibet_parse_match_markets(html_text):
    """Extrait O/U, AH 2-voies et parsedStart depuis le JSON serverApp-state d'une page match Unibet."""
    import html as _html
    import re as _re
    m = _re.search(r'<script[^>]*id="serverApp-state"[^>]*>(.*?)</script>', html_text, _re.S)
    if not m:
        return {}, {}, None
    raw = (m.group(1).replace("&q;", '"').replace("&s;", "'")
           .replace("&a;", "&").replace("&l;", "<").replace("&g;", ">"))
    try:
        ed = json.loads(_html.unescape(raw)).get("EventsDetail") or {}
        evs = ed.get("events") or []
        ev0 = evs[0] if isinstance(evs, list) and evs else None
    except Exception:
        return {}, {}, None
    if not ev0:
        return {}, {}, None
    parsed_ts = None
    if ev0.get("parsedStart"):
        try:
            from datetime import datetime as _dt
            parsed_ts = _dt.fromisoformat(str(ev0["parsedStart"]).replace("Z", "+00:00")).timestamp()
        except ValueError:
            pass
    ou_lines, ah_lines = {}, {}
    for g in ev0.get("groupedMarkets") or []:
        for mk in g.get("markets") or []:
            if not _unibet_full_match_period(mk.get("period")):
                continue
            raw_desc = mk.get("description") or ""
            desc = raw_desc.strip().lower()
            outs = [o for o in (mk.get("outcomes") or [])
                    if not o.get("hidden") and not o.get("suspended") and o.get("price")]
            if len(outs) != 2:
                continue
            # ---- Over/Under match complet ----
            if (desc.startswith("plus / moins") or "total de buts" in desc
                    or "total de points" in desc or "nombre total" in desc) and " - " not in raw_desc:
                tmp = {}
                for o in outs:
                    odesc = (o.get("description") or "").strip().lower()
                    mo = _re.match(r"^(plus|moins|over|under)\s+(?:de\s+)?([\d.,]+)$", odesc)
                    if not mo:
                        continue
                    try:
                        pts = float(mo.group(2).replace(",", "."))
                        odd = float(str(o["price"]).replace(",", "."))
                    except ValueError:
                        continue
                    if abs(pts * 2) % 2 != 1 or odd <= 1.01:
                        continue
                    side = "over" if mo.group(1) in ("plus", "over") else "under"
                    tmp[side] = (pts, odd)
                if "over" in tmp and "under" in tmp and tmp["over"][0] == tmp["under"][0]:
                    pts = tmp["over"][0]
                    ov, un = tmp["over"][1], tmp["under"][1]
                    if 1.00 <= (1 / ov + 1 / un) <= 1.25:
                        ou_lines[pts] = {"over": ov, "under": un}
            # ---- Asian Handicap 2-voies : 'Face à Face Handicap [-1,5]' ----
            elif desc.startswith("face à face handicap") or desc.startswith("face a face handicap"):
                mh = _re.search(r"\[([+-]?[\d.,]+)\]", raw_desc)
                if not mh:
                    continue
                try:
                    hcap = float(mh.group(1).replace(",", "."))
                    o1 = float(str(outs[0]["price"]).replace(",", "."))
                    o2 = float(str(outs[1]["price"]).replace(",", "."))
                except ValueError:
                    continue
                if abs(hcap * 2) % 2 == 1 and o1 > 1.01 and o2 > 1.01:
                    if 1.00 <= (1 / o1 + 1 / o2) <= 1.25:
                        ah_lines[hcap] = {"home": o1, "away": o2}
    return ou_lines, ah_lines, parsed_ts


def _unibet_enrich_match(uid, url, force=False):
    import requests
    cached = _unibet_match_cache.get(uid)
    now_ts = time.time()
    if not force and cached and now_ts - cached["ts"] < UNIBET_MATCH_TTL:
        return cached["ou"], cached["ah"], cached["start_ts"]
    ou, ah, pts_ts = {}, {}, None
    client = cr if cr is not None else requests
    kwargs = {"impersonate": "chrome124"} if cr is not None else {}
    try:
        r = client.get(url, headers={"User-Agent": WINA_UA}, timeout=12, **kwargs)
        if r.status_code == 200:
            ou, ah, pts_ts = _unibet_parse_match_markets(r.text)
    except Exception:
        pass
    _unibet_match_cache[uid] = {"ts": time.time(), "ou": ou, "ah": ah, "start_ts": pts_ts}
    return ou, ah, pts_ts


def read_unibet(sport_slug, force=False):
    """Snapshot Unibet : pages SSR (cotes HTML ordonnees 1/N/2). Cache 75 s."""
    import requests
    if sport_slug in UNIBET_UNSUPPORTED:
        return {}
    section = UNIBET_SECTIONS.get(sport_slug)
    if not section:
        return {}
    with _unibet_lock:
        cached = _unibet_cache.get(sport_slug)
        if not force and cached and time.time() - cached["ts"] < UNIBET_TTL:
            return cached["snap"]
    import re as _re
    draw_expected = scanner.SPORTS.get(sport_slug, {}).get("draw", False)
    snap = {}
    client = cr if cr is not None else requests
    kwargs = {"impersonate": "chrome124"} if cr is not None else {}
    try:
        r = client.get(f"https://www.unibet.fr/{section}",
                       headers={"User-Agent": WINA_UA}, timeout=15, **kwargs)
        if r.status_code != 200:
            return _serve_or_fail(cached, "Unibet", sport_slug)
        snap.update(_unibet_parse_page(r.text, section, draw_expected))
        comps = set()
        for c in _re.findall(rf'href="(/{section}/[a-z0-9\-]+/[a-z0-9\-]+)"', r.text):
            if not _re.search(r"/\d", c):
                comps.add(c)
        for c in _re.findall(rf'href="(/{section}/[a-z0-9\-]+/[a-z0-9\-]+)/\d+/', r.text):
            comps.add(c)
        comp_list = sorted(comps)[:UNIBET_MAX_COMPS]
        if comp_list:
            from concurrent.futures import ThreadPoolExecutor, as_completed
            def _fetch_unibet_comp(comp):
                try:
                    rc = client.get(f"https://www.unibet.fr{comp}",
                                    headers={"User-Agent": WINA_UA}, timeout=12, **kwargs)
                    if rc.status_code == 200:
                        return _unibet_parse_page(rc.text, section, draw_expected)
                except Exception:
                    pass
                return {}
            with ThreadPoolExecutor(max_workers=5, thread_name_prefix="unibet_comp") as ex:
                futs = [ex.submit(_fetch_unibet_comp, c) for c in comp_list]
                for f in as_completed(futs):
                    snap.update(f.result())
        # Enrichissement O/U sur les matchs les plus proches
        now_ts = time.time()
        to_enrich = []
        for uid, e in snap.items():
            cm = _unibet_match_cache.get(uid)
            st = (e.get("start_ts") or (cm.get("start_ts") if cm else None)
                  or now_ts + 999999)
            if cm and now_ts - cm["ts"] < _enrich_ttl(st, now_ts, UNIBET_MATCH_TTL):
                if cm["ou"]:
                    e["markets"]["ou"] = cm["ou"]
                if cm.get("ah"):
                    e["markets"]["ah"] = cm["ah"]
                if cm["start_ts"] and not e.get("start_ts"):
                    e["start_ts"] = cm["start_ts"]
            elif st >= now_ts + 300:
                to_enrich.append((st, uid, e["url"]))
        selected = _select_enrich(to_enrich, now_ts, UNIBET_ENRICH_MAX)
        if selected:
            with ThreadPoolExecutor(max_workers=4, thread_name_prefix="unibet_ou") as ex:
                futs = {ex.submit(_unibet_enrich_match, uid, url): uid
                        for _, uid, url in selected}
                for f in as_completed(futs):
                    uid = futs[f]
                    try:
                        ou, ah, pts_ts = f.result()
                        if ou:
                            snap[uid]["markets"]["ou"] = ou
                        if ah:
                            snap[uid]["markets"]["ah"] = ah
                        if pts_ts and not snap[uid].get("start_ts"):
                            snap[uid]["start_ts"] = pts_ts
                    except Exception:
                        pass
    except Exception:
        log.exception("read_unibet %s", sport_slug)
        return _serve_or_fail(cached, "Unibet", sport_slug)
    n_ou = sum(1 for e in snap.values() if e["markets"].get("ou"))
    n_ah = sum(1 for e in snap.values() if e["markets"].get("ah"))
    with _unibet_lock:
        _unibet_cache[sport_slug] = {"ts": time.time(), "snap": snap}
    log.info("unibet %s : %d matchs lus en direct (%d avec O/U, %d avec AH)",
             sport_slug, len(snap), n_ou, n_ah)
    return snap


# ===================== MYSTAKE (API REST prematch, plateforme UpGaming) =====================
# Reverse du site : mystake.com integre le sportsbook UpGaming dans une iframe
# (/sportsbookv4/index.html, app 7.8.2). Le prematch passe par une API REST publique
# (analytics-sp.googleserv.tech, miroir sportservice.inplaynet.tech) :
#   - GET /api/sport/getheader/fr : arborescence Sports -> Regions -> Champs ->
#     GameSmallItems {ID, t1, t2, StartTime ISO} (IDs negatifs = outrights)
#   - GET /api/prematch/getprematchgameall/fr/28/?games=,ID1,ID2,... :
#     cotes par batch {game:[{id,t1,t2,st,ev:{marketID:{priceID:{pos,coef,h,lock}}}}],
#     teams:[{ID,Name}]} ; reponses double-encodees (JSON-string dans JSON,
#     champs game/teams eux-memes re-serialises en JSON-string).
MYSTAKE_HOST = "https://analytics-sp.googleserv.tech"
MYSTAKE_HEADERS = {"User-Agent": WINA_UA, "Accept-Language": "fr-FR,fr;q=0.9,en;q=0.8",
                   "Origin": "https://mystake.com", "Referer": "https://mystake.com/"}
MYSTAKE_BRAND = 28          # brandID mystake (en clair dans le bundle du site)
# sportIds verifies sur getheader/fr. hockey exclu : marche reel = 291 "Resultat a
# temps plein" (3 issues temps reglementaire), le 2-voies incl. OT (290) n'est pas
# offre sur les matchs testes ; hand exclu (258 = 1N2) -> memes exclusions que les
# books FR reglementaires.
MYSTAKE_SPORT_IDS = {"foot": 1, "basket": 2, "tennis": 5, "cs": 63}
# (sportId, marketID principal, {posID: cle}, marketID total, posID over, posID under,
#  marketID handicap asiatique, posID home AH, posID away AH)
# verifies via getprematchheadermarketswithsport (idrm=True) et marche ou=True de
# plus petit n (getprematchmarketsbysport) : foot 448 "Resultat du match" +
# 537 "Total buts" (pos 1/2/3 = 1/N/2, 81/82 = Over/Under, h = ligne),
# basket 103 "2 voies" + 140 "Total des spreads", tennis 566 "Vainqueur du
# match" + 578 "Nombre total de jeux". StartTime/st en UTC (verifie vs Pinnacle).
# AH (dump empirique de getprematchgameall, lignes en h = handicap du DOMICILE,
# le cote away porte le handicap oppose) : foot 451 (pos 70/71, lignes autour
# de 0 : -1.5..+0.5), basket 135 (pos 715/716). Tennis 572 = handicap de JEUX,
# sans equivalent Pinnacle period 0 -> ignore.
MYSTAKE_MARKETS = {
    "foot":   (1, 448, {1: "1", 2: "0", 3: "2"}, 537, 81, 82, 451, 70, 71),
    "basket": (2, 103, {697: "1", 698: "2"}, 140, 717, 718, 135, 715, 716),
    "tennis": (5, 566, {1053: "1", 1054: "2"}, 578, 1077, 1078, None, None, None),
    "cs":     (63, 3764, {70937: "1", 70976: "2"}, None, None, None, None, None, None),
}
# URL de la page match (format confirme par l'utilisateur dans son navigateur) :
# https://mystake.win/fr/sportsbook/prematch/match/<gameId> — route du site
# principal mystake.win qui ouvre directement l'app sportsbook sur ce match
# (meme plateforme UpGaming, memes game IDs que l'API prematch).
MYSTAKE_URL = "https://mystake.win/fr/sportsbook/prematch/match/"
MYSTAKE_TTL = 30            # 1 snapshot par sport / 30s
MYSTAKE_TREE_TTL = 120      # arborescence getheader partagee entre sports (~868 KB)
MYSTAKE_BATCH = 120         # game IDs par requete de cotes
_mystake_cache = {}         # slug -> {"ts": float, "snap": dict}
_mystake_tree = {"ts": 0.0, "sports": None}
_mystake_lock = threading.Lock()


def _mystake_decode(r):
    """Reponse Mystake double-encodee (string JSON dans JSON) : boucle json.loads."""
    txt = r.text
    for _ in range(3):
        if isinstance(txt, str) and txt[:1] in ('"', '[', '{'):
            try:
                txt = json.loads(txt)
            except Exception:
                break
        else:
            break
    return txt


def _mystake_json(x):
    """Champs de la reponse (game, teams) eux-memes seriales en JSON-string."""
    if isinstance(x, str):
        try:
            return json.loads(x)
        except Exception:
            return None
    return x


def _mystake_ts(iso):
    from datetime import datetime as _dt
    try:
        return _dt.fromisoformat((iso or "")[:19] + "+00:00").timestamp()
    except ValueError:
        return None


def _mystake_tree_get():
    """Arborescence prematch partagee entre les sports : 1 seul getheader
    pour tout le cycle (verrou tenu pendant le fetch -> les autres sports
    attendent l'arborescence au lieu de la re-telecharger)."""
    with _mystake_lock:
        sports = _mystake_tree["sports"]
        if sports is not None and time.time() - _mystake_tree["ts"] < MYSTAKE_TREE_TTL:
            return sports
        r = cr.get(f"{MYSTAKE_HOST}/api/sport/getheader/fr",
                   impersonate="chrome124", timeout=40, headers=MYSTAKE_HEADERS)
        r.raise_for_status()
        sports = _mystake_decode(r).get("FR", {}).get("Sports") or {}
        _mystake_tree["ts"] = time.time()
        _mystake_tree["sports"] = sports
        return sports


def read_mystake(sport_slug, force=False):
    """Snapshot Mystake : getheader (liste des matchs) + getprematchgameall
    (cotes par batch). Cache 60 s par sport, arborescence partagee 120 s.
    Matchs filtres sur [maintenant - 15 min, +60 h] pour borner les requetes."""
    if cr is None or sport_slug not in MYSTAKE_MARKETS:
        return {}
    (sport_id, main_id, main_pos, ou_id, pos_over, pos_under,
     ah_id, ah_pos_home, ah_pos_away) = MYSTAKE_MARKETS[sport_slug]
    with _mystake_lock:
        cached = _mystake_cache.get(sport_slug)
        if not force and cached and time.time() - cached["ts"] < MYSTAKE_TTL:
            return cached["snap"]
    draw_expected = scanner.SPORTS.get(sport_slug, {}).get("draw", False)
    need = ("1", "0", "2") if draw_expected else ("1", "2")
    snap = {}
    try:
        sp = _mystake_tree_get().get(str(sport_id)) or {}
        now = time.time()
        games_meta = {}          # gameID -> start_ts (fallback si st absent)
        for reg in sp.get("Regions", {}).values():
            for ch in reg.get("Champs", {}).values():
                for g in (ch.get("GameSmallItems") or {}).values():
                    gid = g.get("ID", 0)
                    if gid <= 0:                     # IDs negatifs = outrights
                        continue
                    ts = _mystake_ts(g.get("StartTime"))
                    if ts and now - 900 <= ts <= now + 60 * 3600:
                        games_meta[gid] = ts
        ids = list(games_meta)
        for i in range(0, len(ids), MYSTAKE_BATCH):
            batch = ids[i:i + MYSTAKE_BATCH]
            url = (f"{MYSTAKE_HOST}/api/prematch/getprematchgameall/fr/"
                   f"{MYSTAKE_BRAND}/?games=,{','.join(str(g) for g in batch)}")
            r = cr.get(url, impersonate="chrome124", timeout=60,
                       headers=MYSTAKE_HEADERS)
            if r.status_code != 200:
                continue
            d = _mystake_decode(r)
            if not isinstance(d, dict):
                continue
            teams_raw = _mystake_json(d.get("teams")) or []
            teams = {t.get("ID"): t.get("Name") for t in teams_raw
                     if isinstance(t, dict) and t.get("ID")}
            for g0 in _mystake_json(d.get("game")) or []:
                if not isinstance(g0, dict):
                    continue
                gid = g0.get("id")
                home, away = teams.get(g0.get("t1")), teams.get(g0.get("t2"))
                if not gid or not home or not away:
                    continue
                ev = g0.get("ev") or {}
                market = {}
                for p in (ev.get(str(main_id)) or {}).values():
                    key = main_pos.get(p.get("pos"))
                    if key and p.get("coef") and not p.get("lock"):
                        market[key] = float(p["coef"])
                if not all(k in market for k in need):
                    continue
                ou_lines = {}
                if ou_id:
                    for p in (ev.get(str(ou_id)) or {}).values():
                        if not p.get("coef") or p.get("lock") or p.get("h") is None:
                            continue
                        try:
                            pts = float(p["h"])
                        except (TypeError, ValueError):
                            continue
                        if (pts * 2) % 2 != 1:           # demi-lignes only (pas de push)
                            continue
                        if p.get("pos") == pos_over:
                            ou_lines.setdefault(pts, {})["over"] = float(p["coef"])
                        elif p.get("pos") == pos_under:
                            ou_lines.setdefault(pts, {})["under"] = float(p["coef"])
                ou_lines = {pts: s for pts, s in ou_lines.items()
                            if "over" in s and "under" in s}
                # handicaps asiatiques : h = handicap du DOMICILE pour les DEUX
                # positions (verifie empiriquement sur 4 matchs : pos home et
                # pos away portent le meme h ; le cote away joue -h) ;
                # demi-lignes uniquement, les deux cotes requis (pas de push)
                ah_lines = {}
                if ah_id:
                    for p in (ev.get(str(ah_id)) or {}).values():
                        if not p.get("coef") or p.get("lock") or p.get("h") is None:
                            continue
                        try:
                            hcap = float(p["h"])
                        except (TypeError, ValueError):
                            continue
                        if (hcap * 2) % 2 != 1:       # demi-lignes only (pas de push)
                            continue
                        if p.get("pos") == ah_pos_home:
                            ah_lines.setdefault(hcap, {})["home"] = float(p["coef"])
                        elif p.get("pos") == ah_pos_away:
                            ah_lines.setdefault(hcap, {})["away"] = float(p["coef"])
                    ah_lines = {h: s for h, s in ah_lines.items()
                                if "home" in s and "away" in s}
                markets = {"main": market}
                if ou_lines:
                    markets["ou"] = ou_lines
                if ah_lines:
                    markets["ah"] = ah_lines
                snap[gid] = {
                    "home": home, "away": away,
                    "nhome": scanner.norm(home), "naway": scanner.norm(away),
                    "start_ts": _mystake_ts(g0.get("st")) or games_meta.get(gid),
                    "url": MYSTAKE_URL + str(gid),
                    "markets": markets,
                }
    except Exception:
        log.exception("read_mystake %s", sport_slug)
        return _serve_or_fail(cached, "Mystake", sport_slug)
    with _mystake_lock:
        _mystake_cache[sport_slug] = {"ts": time.time(), "snap": snap}
    n_ou = sum(1 for v in snap.values() if v["markets"].get("ou"))
    n_ah = sum(1 for v in snap.values() if v["markets"].get("ah"))
    log.info("mystake %s : %d matchs lus en direct (%d avec O/U, %d avec AH)",
             sport_slug, len(snap), n_ou, n_ah)
    return snap


# ===================== validation de structure (garde-fou central) =====================
def _validate_snap(snap, sport_slug, book):
    """Ne garde que les entrees structurellement coherentes :
    - marche principal : nb d'issues conforme (2/3) + marge 1.00-1.25
    - lignes O/U : 2 cotes > 1.01, marge plausible, sinon la LIGNE est retiree
    Une entree incoherente = mauvaise lecture -> EV fantome garanti."""
    draw = scanner.SPORTS.get(sport_slug, {}).get("draw", False)
    expected = 3 if draw else 2
    out = {}
    dropped = 0
    for k, e in snap.items():
        mk = e.get("markets", {}).get("main") or {}
        if len(mk) != expected:
            dropped += 1
            continue
        try:
            inv = sum(1 / o for o in mk.values())
        except ZeroDivisionError:
            dropped += 1
            continue
        if not (1.00 <= inv <= 1.25):
            dropped += 1
            continue
        # validation des lignes O/U individuellement
        ou = e.get("markets", {}).get("ou") or {}
        clean_ou = {}
        for pts, sides in ou.items():
            o, u = sides.get("over"), sides.get("under")
            if not o or not u or o <= 1.01 or u <= 1.01:
                continue
            inv2 = 1 / o + 1 / u
            if 1.00 <= inv2 <= 1.25:
                clean_ou[pts] = sides
        if clean_ou:
            e["markets"]["ou"] = clean_ou
        elif "ou" in e.get("markets", {}):
            del e["markets"]["ou"]
        # validation des lignes AH individuellement (meme logique que l'O/U)
        ah = e.get("markets", {}).get("ah") or {}
        clean_ah = {}
        for hcap, sides in ah.items():
            ho, aw = sides.get("home"), sides.get("away")
            if not ho or not aw or ho <= 1.01 or aw <= 1.01:
                continue
            inv2 = 1 / ho + 1 / aw
            if 1.00 <= inv2 <= 1.25:
                clean_ah[hcap] = sides
        if clean_ah:
            e["markets"]["ah"] = clean_ah
        elif "ah" in e.get("markets", {}):
            del e["markets"]["ah"]
        out[k] = e
    if dropped:
        log.info("%s %s : %d entrees invalides ecartees (structure/marge)",
                 book, sport_slug, dropped)
    return out


# ===================== lecteurs generiques =====================
READERS = {"Winamax": None, "PMU": None, "Betclic": None, "Unibet": None,
           "Mystake": None}


def read_book(book, sport_slug, force=False):
    _reset_serve_state()
    fn = READERS.get(book)
    if not fn:
        return {}
    return _validate_snap(fn(sport_slug, force) or {}, sport_slug, book)


def confirm_book(book, sport_slug, team_dom, team_ext, start_ts, choice, force=False,
                 detail=False):
    """Confirme une selection (marche principal ou Over/Under) chez un book migre.
    Retourne (cote_reelle, url) ou (None, ''). force=True : ignore le cache court
    du book (lecture juste avant d'envoyer une alerte).
    detail=True : retourne en plus un etat, pour distinguer
      'ok'          : la selection existe et sa cote est lue (lecture reelle),
      'missing'     : le match est bien trouve mais la selection n'existe plus
                      (marche retire/suspendu) -> l'alerte doit etre annulee,
      'stale'       : la lecture a echoue et le cache de secours a ete servi
                      (cote possiblement vieille de plusieurs minutes) -> ne
                      jamais l'afficher comme une cote disponible maintenant,
      'unavailable' : aucune donnee exploitable (lecture en echec, cache perime),
      'unknown'     : match non reconnu -> on ne conclut rien.
    Cette distinction evite d'annoncer une cote qui n'existe plus (ou qui n'est
    plus a jour) tout en ne supprimant pas les alertes quand c'est simplement la
    lecture qui echoue."""
    def _ret(odd, url, state):
        return (odd, url, state) if detail else (odd, url)

    if choice not in ("1", "0", "2") and not choice.startswith(("ou", "ah")):
        return _ret(None, "", "unknown")
    snap = read_book(book, sport_slug, force=force)
    # cache de secours = cote potentiellement perimee : on refuse de la
    # presenter comme la cote actuelle
    if last_serve_stale():
        return _ret(None, "", "stale")
    if not snap:
        return _ret(None, "", "unknown")
    nd, ne = scanner.norm(team_dom), scanner.norm(team_ext)
    best, best_score, second_score = None, 0, 0
    for e in snap.values():
        if start_ts and e.get("start_ts") and abs(e["start_ts"] - start_ts) > scanner.TIME_TOLERANCE:
            continue
        score = (scanner.similarity(nd, e["nhome"]) + scanner.similarity(ne, e["naway"])) / 2
        if score > best_score:
            best, best_score, second_score = e, score, best_score
        elif score > second_score:
            second_score = score
    if best is None or best_score < scanner.MATCH_THRESHOLD:
        return _ret(None, "", "unknown")
    # sans horaire comparable, un nom seul ne suffit pas : si un autre event du
    # book ressemble presque autant, on ne confirme pas (mauvais match/date)
    if (not start_ts or not best.get("start_ts")) and second_score >= best_score - 5:
        return _ret(None, "", "unknown")
    url = best.get("url", "")
    # Relecture directe de la page match pour O/U & AH quand force=True (evite le cache 60s)
    if force and choice.startswith(("ou", "ah")):
        if book == "Winamax" and "/match/" in url:
            try:
                mid = int(url.rsplit("/", 1)[-1])
                ou, ah = _wina_enrich_match(mid, force=True,
                                            sport_slug=sport_slug)
                best["markets"]["ou"] = ou
                best["markets"]["ah"] = ah
            except (ValueError, Exception):
                pass
        elif book == "Betclic" and "-m" in url and choice.startswith("ou"):
            try:
                mid = int(url.rsplit("-m", 1)[-1])
                ou = _betclic_enrich_match(mid, url, force=True)
                if ou:
                    best["markets"]["ou"] = ou
            except (ValueError, Exception):
                pass
        elif book == "Unibet" and url:
            try:
                uid = int(url.rsplit("/", 2)[-2])
                ou, ah, _ = _unibet_enrich_match(uid, url, force=True)
                if ou:
                    best["markets"]["ou"] = ou
                if ah:
                    best["markets"]["ah"] = ah
            except (ValueError, Exception):
                pass
    if choice in ("1", "0", "2"):
        odd = best.get("markets", {}).get("main", {}).get(choice)
        return _ret((float(odd) if odd else None), url, "ok" if odd else "missing")
    elif choice.startswith("ou"):
        import re as _re
        m = _re.match(r"^ou([\d.]+)(over|under)$", choice)
        if not m:
            return _ret(None, "", "unknown")
        pts, side = float(m.group(1)), m.group(2)
        ou_lines = best.get("markets", {}).get("ou", {})
        odd = ou_lines.get(pts, {}).get(side)
        return _ret((float(odd) if odd else None), url, "ok" if odd else "missing")
    elif choice.startswith("ah"):
        import re as _re
        m = _re.match(r"^ah(-?[\d.]+)(home|away)$", choice)
        if not m:
            return _ret(None, "", "unknown")
        hcap, side = float(m.group(1)), m.group(2)
        ah_lines = best.get("markets", {}).get("ah", {})
        odd = ah_lines.get(hcap, {}).get(side)
        return _ret((float(odd) if odd else None), url, "ok" if odd else "missing")
    return _ret(None, "", "unknown")


READERS["Winamax"] = read_winamax
READERS["PMU"] = read_pmu
READERS["Betclic"] = read_betclic
READERS["Unibet"] = read_unibet
READERS["Mystake"] = read_mystake
