"""Client public Smarkets Exchange (API REST v3 gratuite, sans cle ni auth).

Sert de DEUXIEME source sharp independante (exchange carnet d'ordres) pour
confirmer les alertes detectees contre Pinnacle et filtrer les faux positifs
(outliers Pinnacle sur marches peu liquides).

Appele uniquement a la demande lors de _refresh_alert_quote (~10-30 fois/jour) :
aucun impact sur la vitesse du cycle moteur ni risque de rate-limit.
"""

import logging
import re
import threading
import time
from datetime import datetime, timedelta, timezone

import requests

import scanner

log = logging.getLogger("smarkets")

SMARKETS_API = "https://api.smarkets.com/v3"
HEADERS = {"User-Agent": scanner.HEADERS["User-Agent"], "Accept": "application/json"}

SMARKETS_TYPES = {
    "foot": "football_match",
    "basket": "basketball_match",
    "tennis": "tennis_match",
    "foot-us": "american_football_match",
    "mma": "mma_match",
}

EVENT_CACHE_TTL = 600     # liste des matchs a venir : 10 min
MARKET_CACHE_TTL = 120    # marches d'un match : 2 min
MAX_EVENT_PAGES = 10      # jusqu'a 500 matchs a venir (50/page) par sport

_lock = threading.Lock()
_events_cache = {}        # sport_slug -> (ts, [parsed_events])
_markets_cache = {}       # eid -> (ts, [markets])
_contracts_cache = {}     # mid -> [contracts]


def _get(path, params=None, timeout=10):
    r = requests.get(f"{SMARKETS_API}{path}", params=params, headers=HEADERS, timeout=timeout)
    r.raise_for_status()
    return r.json()


def _parse_event_teams(name):
    """Extrait (home, away) depuis 'Home vs Away' ou 'Away at Home' (sports US)."""
    if " vs " in name:
        h, a = name.split(" vs ", 1)
        return h.strip(), a.strip()
    if " at " in name:
        a, h = name.split(" at ", 1)
        return h.strip(), a.strip()
    return None, None


def _parse_ts(iso_str):
    try:
        return datetime.fromisoformat((iso_str or "").replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return None


def load_events(sport_slug, force=False):
    """Charge les matchs a venir Smarkets d'un sport (cache 10 min)."""
    etype = SMARKETS_TYPES.get(sport_slug)
    if not etype:
        return []
    now = time.time()
    with _lock:
        hit = _events_cache.get(sport_slug)
        if not force and hit and now - hit[0] < EVENT_CACHE_TTL:
            return hit[1]

    tennis = sport_slug == "tennis"
    nf = scanner.norm_tennis if tennis else scanner.norm
    out = []
    now_dt = datetime.now(timezone.utc)
    params = {
        "state": "upcoming",
        "type": etype,
        "limit": 50,
        "start_datetime_min": (now_dt - timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "start_datetime_max": (now_dt + timedelta(hours=48)).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    path = "/events/"
    try:
        for _ in range(MAX_EVENT_PAGES):
            data = _get(path, params=params, timeout=10)
            for ev in data.get("events") or []:
                home, away = _parse_event_teams(ev.get("name") or "")
                if not home or not away:
                    continue
                out.append({
                    "id": ev["id"],
                    "home": home,
                    "away": away,
                    "nhome": nf(home),
                    "naway": nf(away),
                    "fhome": scanner.norm(home),
                    "faway": scanner.norm(away),
                    "tier_h": "" if tennis else scanner.squad_tier(home),
                    "tier_a": "" if tennis else scanner.squad_tier(away),
                    "start_ts": _parse_ts(ev.get("start_datetime")),
                })
            nxt = (data.get("pagination") or {}).get("next_page")
            if not nxt or not isinstance(nxt, str):
                break
            path = f"/events/{nxt}" if nxt.startswith("?") else nxt
            params = None
    except Exception as e:
        log.debug("smarkets events %s: %s", sport_slug, e)
        if not out:
            with _lock:
                hit = _events_cache.get(sport_slug)
                return hit[1] if hit else []

    with _lock:
        _events_cache[sport_slug] = (time.time(), out)
    return out


def find_event(sport_slug, team_dom, team_ext, start_ts, events=None):
    """Trouve l'evenement Smarkets correspondant au match (nom + horaire + tier)."""
    evs = load_events(sport_slug) if events is None else events
    if not evs:
        return None
    tennis = sport_slug == "tennis"
    nf = scanner.norm_tennis if tennis else scanner.norm
    nd, ne = nf(team_dom), nf(team_ext)
    fd, fe = scanner.norm(team_dom), scanner.norm(team_ext)
    tier_d = "" if tennis else scanner.squad_tier(team_dom)
    tier_e = "" if tennis else scanner.squad_tier(team_ext)
    tol = 6 * 3600 if sport_slug in ("tennis", "mma") else scanner.TIME_TOLERANCE

    best, best_sc, second_sc = None, 0.0, 0.0
    for ev in evs:
        if not tennis and (ev["tier_h"] != tier_d or ev["tier_a"] != tier_e):
            continue
        if start_ts is not None:
            if ev["start_ts"] is None or abs(ev["start_ts"] - start_ts) > tol:
                continue
        if tennis:
            sh = max(scanner.similarity(nd, ev["nhome"]), scanner.similarity(fd, ev["fhome"]))
            sa = max(scanner.similarity(ne, ev["naway"]), scanner.similarity(fe, ev["faway"]))
        else:
            sh = scanner.similarity(nd, ev["nhome"])
            sa = scanner.similarity(ne, ev["naway"])
        sc = (sh + sa) / 2.0
        if sc > best_sc:
            best, best_sc, second_sc = ev, sc, best_sc
        elif sc > second_sc:
            second_sc = sc

    thr = scanner.MATCH_THRESHOLD if start_ts is not None else 88
    if best is None or best_sc < thr:
        return None
    if start_ts is None and second_sc >= best_sc - 5:
        return None
    return best


def _load_markets(eid):
    now = time.time()
    with _lock:
        hit = _markets_cache.get(eid)
        if hit and now - hit[0] < MARKET_CACHE_TTL:
            return hit[1]
    mkts = _get(f"/events/{eid}/markets/", timeout=10).get("markets") or []
    with _lock:
        if len(_markets_cache) > 2000:
            _markets_cache.clear()
        _markets_cache[eid] = (time.time(), mkts)
    return mkts


def _load_contracts(mid):
    with _lock:
        hit = _contracts_cache.get(mid)
        if hit is not None:
            return hit
    cts = _get(f"/markets/{mid}/contracts/", timeout=10).get("contracts") or []
    with _lock:
        if len(_contracts_cache) > 5000:
            _contracts_cache.clear()
        _contracts_cache[mid] = cts
    return cts


def _match_market_and_side(mkts, sport_slug, choice, ev):
    """Retourne (market_dict, target_side_tag) pour le choix canonique, ou (None, None)."""
    draw = scanner.SPORTS.get(sport_slug, {}).get("draw", False)
    if choice in ("1", "0", "2"):
        want_types = ("WINNER_3_WAY",) if draw else ("WINNER_2_WAY", "WINNER_DNB")
        for m in mkts:
            mtype = (m.get("market_type") or {}).get("name") or ""
            if mtype in want_types:
                return m, choice
        return None, None

    m_ou = re.match(r"^ou([\d.]+)(over|under)$", choice)
    if m_ou:
        pts, side = float(m_ou.group(1)), m_ou.group(2)
        for m in mkts:
            mtype = (m.get("market_type") or {}).get("name") or ""
            if mtype != "OVER_UNDER":
                continue
            nm = m.get("name") or ""
            ln = re.search(r"over/under\s+(\d+(?:\.\d+)?)", nm, re.I)
            if ln and abs(float(ln.group(1)) - pts) < 1e-6:
                return m, side
        return None, None

    m_ah = re.match(r"^ah(-?[\d.]+)(home|away)$", choice)
    if m_ah:
        pts, side = float(m_ah.group(1)), m_ah.group(2)
        for m in mkts:
            mtype = (m.get("market_type") or {}).get("name") or ""
            if mtype not in ("ASIAN_HANDICAP", "HANDICAP"):
                continue
            nm = m.get("name") or ""
            # Format Smarkets : 'Asian Handicap Home +0.5 / Away -0.5'
            if "/" not in nm:
                continue
            left, right = nm.split("/", 1)
            ml = re.search(r"([+-]?\d+(?:\.\d+)?)\s*(?:\(|$)", left.strip())
            mr = re.search(r"([+-]?\d+(?:\.\d+)?)\s*(?:\(|$)", right.strip())
            if not ml or not mr:
                continue
            hl, hr = float(ml.group(1)), float(mr.group(1))
            # Identifier quel cote du slash correspond au domicile
            nl = scanner.norm(re.sub(r"[+-]?\d+(?:\.\d+)?", "", left))
            nr = scanner.norm(re.sub(r"[+-]?\d+(?:\.\d+)?", "", right))
            home_on_left = (scanner.similarity(nl, ev["nhome"]) + scanner.similarity(nr, ev["naway"])
                            >= scanner.similarity(nr, ev["nhome"]) + scanner.similarity(nl, ev["naway"]))
            h_home = hl if home_on_left else hr
            if abs(h_home - pts) < 1e-6:
                return m, side
        return None, None

    return None, None


def _resolve_contract_id(contracts, choice, target_side, ev):
    """Mappe chaque contrat d'un marche Smarkets vers sa cle canonique et renvoie l'id cible."""
    id_map = {}
    for c in contracts:
        cid = str(c.get("id"))
        ctype = ((c.get("contract_type") or {}).get("name") or "").upper()
        cname = c.get("name") or ""
        if choice in ("1", "0", "2"):
            if ctype == "HOME":
                id_map["1"] = cid
            elif ctype == "DRAW":
                id_map["0"] = cid
            elif ctype == "AWAY":
                id_map["2"] = cid
            elif ctype in ("PLAYER_A", "PLAYER_B"):
                nc = scanner.norm_tennis(cname) if " / " in cname or ev.get("nhome") != ev.get("fhome") else scanner.norm(cname)
                s1 = max(scanner.similarity(nc, ev["nhome"]), scanner.similarity(scanner.norm(cname), ev["fhome"]))
                s2 = max(scanner.similarity(nc, ev["naway"]), scanner.similarity(scanner.norm(cname), ev["faway"]))
                key = "1" if s1 >= s2 else "2"
                if key not in id_map:
                    id_map[key] = cid
        elif choice.startswith("ou"):
            if ctype == "OVER" or cname.lower().startswith("over"):
                id_map["over"] = cid
            elif ctype == "UNDER" or cname.lower().startswith("under"):
                id_map["under"] = cid
        elif choice.startswith("ah"):
            nc = scanner.norm(re.sub(r"[+-]?\d+(?:\.\d+)?", "", cname))
            s_home = scanner.similarity(nc, ev["nhome"])
            s_away = scanner.similarity(nc, ev["naway"])
            key = "home" if s_home >= s_away else "away"
            if key not in id_map:
                id_map[key] = cid
    return id_map.get(target_side), id_map


def parse_market_quote(quotes, target_cid, all_cids):
    """Calcule {p, fair, spread, back_odd, lay_odd} depuis les quotes Smarkets.
    Sur Smarkets : bids = backeurs (proba basse = cote lay), offers = layeurs (proba haute = cote back)."""
    qt = quotes.get(str(target_cid)) or {}
    bids = qt.get("bids") or []
    offers = qt.get("offers") or []
    if not bids or not offers:
        return None
    b = max(x["price"] for x in bids) / 10000.0
    o = min(x["price"] for x in offers) / 10000.0
    if b <= 0 or o <= 0 or o < b:
        return None
    mid = (b + o) / 2.0
    spread = o - b

    # Normalisation sur l'ensemble du marche si toutes les issues ont un carnet bid/offer
    mids = {}
    for cid in all_cids:
        qc = quotes.get(str(cid)) or {}
        cb, co = qc.get("bids") or [], qc.get("offers") or []
        if cb and co:
            mb = max(x["price"] for x in cb) / 10000.0
            mo = min(x["price"] for x in co) / 10000.0
            if mb > 0 and mo >= mb:
                mids[str(cid)] = (mb + mo) / 2.0
    if len(mids) == len(all_cids) and sum(mids.values()) > 0:
        p_fair = mids[str(target_cid)] / sum(mids.values())
    else:
        p_fair = mid

    if p_fair <= 0 or p_fair >= 1:
        return None
    return {
        "p": round(p_fair, 6),
        "fair": round(1.0 / p_fair, 4),
        "spread": round(spread, 4),
        "back_odd": round(1.0 / o, 3),
        "lay_odd": round(1.0 / b, 3),
    }


def get_quote(sport_slug, team_dom, team_ext, start_ts, choice):
    """Best-effort : cote juste + spread Smarkets Exchange pour une selection, ou None."""
    if sport_slug not in SMARKETS_TYPES or not choice:
        return None
    try:
        ev = find_event(sport_slug, team_dom, team_ext, start_ts)
        if not ev:
            return None
        mkts = _load_markets(ev["id"])
        mkt, target_side = _match_market_and_side(mkts, sport_slug, choice, ev)
        if not mkt:
            return None
        mid = mkt["id"]
        contracts = _load_contracts(mid)
        target_cid, id_map = _resolve_contract_id(contracts, choice, target_side, ev)
        if not target_cid:
            return None
        quotes = _get(f"/markets/{mid}/quotes/", timeout=10)
        res = parse_market_quote(quotes, target_cid, list(id_map.values()))
        if res:
            res["eid"] = ev["id"]
            res["mid"] = mid
        return res
    except Exception as e:
        log.debug("smarkets get_quote %s %s: %s", sport_slug, choice, e)
        return None
