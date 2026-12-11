"""Client public Polymarket Gamma API (gratuite, sans cle ni auth).

Sert de confirmation sharp complementaire a Smarkets sur les ligues majeures
(NBA, NFL, UFC, EPL, UCL, ATP/WTA) avec liquidite carnet ($1k+) et spread <= 4%.
Appele uniquement a la demande dans _refresh_alert_quote.
"""

import json
import logging
import re
import threading
import time
from datetime import datetime, timezone

import requests

import scanner

log = logging.getLogger("polymarket")

POLY_API = "https://gamma-api.polymarket.com"
HEADERS = {"User-Agent": scanner.HEADERS["User-Agent"], "Accept": "application/json"}

SPORT_SERIES_SLUGS = {
    "foot": ("epl", "ucl", "uel", "laliga", "bun", "sea", "fl1", "mls"),
    "basket": ("nba", "cbb"),
    "foot-us": ("nfl",),
    "mma": ("ufc",),
    "tennis": ("atp", "wta"),
}

SPORTS_CACHE_TTL = 21600   # 6 h
EVENT_CACHE_TTL = 600      # 10 min
MIN_LIQUIDITY = 1000.0
MAX_SPREAD = 0.04

_lock = threading.Lock()
_series_map = {"ts": 0.0, "data": {}}   # poly_slug -> series_id
_events_cache = {}                       # sport_slug -> (ts, [parsed_events])
_down_until = 0.0                        # coupure apres echec reseau (evite 8x10 s d'attente)


def _get(path, params=None, timeout=10):
    global _down_until
    if time.time() < _down_until:
        raise RuntimeError("polymarket cooldown")
    try:
        r = requests.get(f"{POLY_API}{path}", params=params, headers=HEADERS, timeout=timeout)
        r.raise_for_status()
        return r.json()
    except Exception:
        _down_until = time.time() + 120
        raise


def _load_series_map():
    now = time.time()
    with _lock:
        if _series_map["data"] and now - _series_map["ts"] < SPORTS_CACHE_TTL:
            return _series_map["data"]
    try:
        rows = _get("/sports", timeout=10)
        mp = {str(r.get("sport")).lower(): r.get("series")
              for r in (rows or []) if r.get("sport") and r.get("series")}
        with _lock:
            _series_map["ts"] = time.time()
            _series_map["data"] = mp
        return mp
    except Exception as e:
        log.debug("polymarket /sports: %s", e)
        with _lock:
            return _series_map["data"]


def _parse_ts(iso_str):
    try:
        return datetime.fromisoformat((iso_str or "").replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return None


def _parse_event_teams(title):
    t = re.sub(r"^UFC\s+\d+\s*:\s*", "", str(title or ""), flags=re.I)
    t = re.sub(r"\([^)]*\)", "", t).strip()
    if re.search(r"\bvs\.?\b", t, re.I):
        h, a = re.split(r"\bvs\.?\b", t, maxsplit=1, flags=re.I)
        return h.strip(), a.strip()
    if " at " in t:
        a, h = t.split(" at ", 1)
        return h.strip(), a.strip()
    return None, None


def load_events(sport_slug, force=False):
    slugs = SPORT_SERIES_SLUGS.get(sport_slug)
    if not slugs:
        return []
    now = time.time()
    with _lock:
        hit = _events_cache.get(sport_slug)
        if not force and hit and now - hit[0] < EVENT_CACHE_TTL:
            return hit[1]

    smap = _load_series_map()
    sids = [smap[s] for s in slugs if s in smap]
    if not sids:
        return []

    tennis = sport_slug == "tennis"
    nf = scanner.norm_tennis if tennis else scanner.norm
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    out = []
    for sid in sids:
        try:
            evs = _get("/events", params={
                "active": "true", "closed": "false", "series_id": sid,
                "end_date_min": now_iso, "limit": 40,
            }, timeout=10)
            for ev in evs or []:
                home, away = _parse_event_teams(ev.get("title") or "")
                if not home or not away:
                    continue
                out.append({
                    "id": ev.get("id"),
                    "home": home, "away": away,
                    "nhome": nf(home), "naway": nf(away),
                    "fhome": scanner.norm(home), "faway": scanner.norm(away),
                    "start_ts": _parse_ts(ev.get("startTime") or ev.get("endDate")),
                    "markets": ev.get("markets") or [],
                })
        except Exception as e:
            log.debug("polymarket events %s/%s: %s", sport_slug, sid, e)

    with _lock:
        _events_cache[sport_slug] = (time.time(), out)
    return out


def find_event(sport_slug, team_dom, team_ext, start_ts, events=None):
    evs = load_events(sport_slug) if events is None else events
    if not evs:
        return None
    tennis = sport_slug == "tennis"
    nf = scanner.norm_tennis if tennis else scanner.norm
    nd, ne = nf(team_dom), nf(team_ext)
    fd, fe = scanner.norm(team_dom), scanner.norm(team_ext)
    tol = 6 * 3600 if sport_slug in ("tennis", "mma") else 12 * 3600

    best, best_sc = None, 0.0
    for ev in evs:
        if start_ts is not None and ev["start_ts"] is not None:
            if abs(ev["start_ts"] - start_ts) > tol:
                continue
        if tennis:
            sh = max(scanner.similarity(nd, ev["nhome"]), scanner.similarity(fd, ev["fhome"]))
            sa = max(scanner.similarity(ne, ev["naway"]), scanner.similarity(fe, ev["faway"]))
        else:
            sh = scanner.similarity(nd, ev["nhome"])
            sa = scanner.similarity(ne, ev["naway"])
        sc = (sh + sa) / 2.0
        if sc > best_sc:
            best, best_sc = ev, sc
    return best if best and best_sc >= scanner.MATCH_THRESHOLD else None


def _parse_json_list(val):
    if isinstance(val, list):
        return val
    if isinstance(val, str):
        try:
            return json.loads(val)
        except ValueError:
            return []
    return []


def _valid_mkt(mk):
    try:
        liq = float(mk.get("liquidity") or 0)
        sp = float(mk.get("spread") if mk.get("spread") is not None else 1.0)
        outs = _parse_json_list(mk.get("outcomes"))
        prices = [float(x) for x in _parse_json_list(mk.get("outcomePrices"))]
    except (TypeError, ValueError):
        return None
    if liq < MIN_LIQUIDITY or sp > MAX_SPREAD or len(outs) != 2 or len(prices) != 2:
        return None
    if not (0.01 <= prices[0] <= 0.99 and 0.01 <= prices[1] <= 0.99):
        return None
    return outs, prices, sp, liq


def parse_event_quote(ev, sport_slug, choice):
    """Extrait {p, fair, spread, liquidity} d'un evenement Polymarket, ou None."""
    mkts = ev.get("markets") or []
    draw = scanner.SPORTS.get(sport_slug, {}).get("draw", False)

    if choice in ("1", "0", "2"):
        ml_mkts = [m for m in mkts if m.get("sportsMarketType") == "moneyline"]
        if not draw:
            for mk in ml_mkts:
                parsed = _valid_mkt(mk)
                if not parsed:
                    continue
                outs, prices, sp, liq = parsed
                n0, n1 = scanner.norm(outs[0]), scanner.norm(outs[1])
                s_direct = scanner.similarity(n0, ev["fhome"]) + scanner.similarity(n1, ev["faway"])
                s_inv = scanner.similarity(n0, ev["faway"]) + scanner.similarity(n1, ev["fhome"])
                idx = (0 if choice == "1" else 1) if s_direct >= s_inv else (1 if choice == "1" else 0)
                p = prices[idx] / (prices[0] + prices[1])
                return {"p": round(p, 6), "fair": round(1 / p, 4), "spread": round(sp, 4), "liquidity": round(liq, 0)}
            return None
        # Foot 3-voies : 3 marches binaires (Will X win / draw / Will Y win)
        by_side = {}
        for mk in ml_mkts:
            parsed = _valid_mkt(mk)
            if not parsed:
                continue
            outs, prices, sp, liq = parsed
            q = (mk.get("question") or "").lower()
            if "draw" in q:
                by_side["0"] = (prices[0], sp, liq)
            else:
                sh = scanner.similarity(scanner.norm(q), ev["fhome"])
                sa = scanner.similarity(scanner.norm(q), ev["faway"])
                by_side["1" if sh >= sa else "2"] = (prices[0], sp, liq)
        if len(by_side) == 3 and choice in by_side:
            tot = sum(v[0] for v in by_side.values())
            p = by_side[choice][0] / tot
            sp = max(v[1] for v in by_side.values())
            liq = min(v[2] for v in by_side.values())
            return {"p": round(p, 6), "fair": round(1 / p, 4), "spread": round(sp, 4), "liquidity": round(liq, 0)}
        return None

    m_ou = re.match(r"^ou([\d.]+)(over|under)$", choice)
    if m_ou:
        pts, side = float(m_ou.group(1)), m_ou.group(2)
        for mk in mkts:
            if mk.get("sportsMarketType") != "totals":
                continue
            q = mk.get("question") or ""
            ln = re.search(r"O/U\s+(\d+(?:\.\d+)?)", q, re.I)
            if not ln or abs(float(ln.group(1)) - pts) >= 1e-6:
                continue
            parsed = _valid_mkt(mk)
            if not parsed:
                continue
            outs, prices, sp, liq = parsed
            idx = 0 if outs[0].lower().startswith(side) else 1
            p = prices[idx] / (prices[0] + prices[1])
            return {"p": round(p, 6), "fair": round(1 / p, 4), "spread": round(sp, 4), "liquidity": round(liq, 0)}
        return None

    m_ah = re.match(r"^ah(-?[\d.]+)(home|away)$", choice)
    if m_ah:
        pts, side = float(m_ah.group(1)), m_ah.group(2)
        for mk in mkts:
            if mk.get("sportsMarketType") != "spreads":
                continue
            q = mk.get("question") or ""
            ms = re.search(r"Spread:\s*(.+?)\s*\(([+-]?\d+(?:\.\d+)?)\)", q, re.I)
            if not ms:
                continue
            team_q, h_q = scanner.norm(ms.group(1)), float(ms.group(2))
            is_home_q = scanner.similarity(team_q, ev["fhome"]) >= scanner.similarity(team_q, ev["faway"])
            h_home = h_q if is_home_q else -h_q
            if abs(h_home - pts) >= 1e-6:
                continue
            parsed = _valid_mkt(mk)
            if not parsed:
                continue
            outs, prices, sp, liq = parsed
            want_name = ev["fhome"] if side == "home" else ev["faway"]
            idx = 0 if scanner.similarity(scanner.norm(outs[0]), want_name) >= scanner.similarity(scanner.norm(outs[1]), want_name) else 1
            p = prices[idx] / (prices[0] + prices[1])
            return {"p": round(p, 6), "fair": round(1 / p, 4), "spread": round(sp, 4), "liquidity": round(liq, 0)}
        return None

    return None


def get_quote(sport_slug, team_dom, team_ext, start_ts, choice):
    if sport_slug not in SPORT_SERIES_SLUGS or not choice:
        return None
    try:
        ev = find_event(sport_slug, team_dom, team_ext, start_ts)
        if not ev:
            return None
        return parse_event_quote(ev, sport_slug, choice)
    except Exception as e:
        log.debug("polymarket get_quote %s %s: %s", sport_slug, choice, e)
        return None
