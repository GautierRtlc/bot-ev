"""
Module de reglement automatique des paris (auto-settlement).
Interroge les scoreboards officiels ouverts (ESPN) pour clore automatiquement
les paris termines (won / lost / void) et mettre a jour la bankroll.
Tennis couvert via les scoreboards ATP/WTA (vainqueur du match).
"""

import logging
import re
import time
from datetime import datetime, timedelta, timezone

import requests

import db
import scanner

log = logging.getLogger("settle")

# Sports pour lesquels _fetch_espn_scores a un endpoint : les autres ne peuvent
# JAMAIS etre regles automatiquement (paris laisses ouverts, a regler a la main).
SETTLE_SPORTS = {"foot", "basket", "hockey", "tennis", "foot-us"}
_warned_sports = set()

# Statuts ESPN de fin APRES prolongations / tirs au but : le score affiche n'est
# pas celui des 90 min, donc inutilisable pour un 1X2 / O/U / AH foot.
# Statuts observes en foot (10 j) : FINAL_PEN 15, FINAL_AET 5, FINAL_OT 4, FINAL_2OT 1
# sur 665 matchs finis (~3,8 %) : tous exclus du reglement automatique.
EXTRA_TIME_MARKERS = ("AET", "PEN", "EXTRA", "SHOOTOUT", "_OT", "_2OT", "_3OT")

# Cache court des scoreboards pour eviter les requetes repetees : (sport, date_str) -> [events]
_score_cache = {}
_score_cache_ts = {}
CACHE_TTL = 300   # 5 min

# ---- sources alternatives : LiveScore (API publique) + Flashscore (flux public) ----
# LiveScore : couverture large foot/basket/hockey + tennis, 1 requete par jour.
LS_SPORTS = {"foot": "soccer", "basket": "basketball", "hockey": "hockey", "tennis": "tennis"}
LS_URL = "https://prod-public-api.livescore.com/v1/api/app/date/{sport}/{day}/0?locale=en&MD=1"
_ls_cache = {}
_ls_cache_ts = {}

# Flashscore : tres large couverture (ligues exotiques, ITF...) mais historique 7 j.
FS_SPORTS = {"foot": 1, "basket": 3, "hockey": 4, "tennis": 2}
FS_URL = "https://local-global.flashscore.ninja/2/x/feed/f_{sport}_{off}_3_fr_1"
FS_HEADERS = {
    "x-fsign": "SW9D1eZo",
    "Accept": "*/*",
    "Referer": "https://www.flashscore.fr/",
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36",
}
REQ_HEADERS = {"User-Agent": FS_HEADERS["User-Agent"]}
_fs_cache = {}
_fs_cache_ts = {}
FS_MAX_DAYS = 7


def _to_int(v):
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return None


def _esd_to_iso(v):
    """'20261227230000' -> '2026-12-27T23:00:00Z'."""
    s = str(v or "")
    if len(s) < 14:
        return ""
    try:
        return (datetime.strptime(s[:14], "%Y%m%d%H%M%S")
                .replace(tzinfo=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
    except ValueError:
        return ""


def _ts_to_iso(v):
    try:
        return datetime.fromtimestamp(int(v), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (TypeError, ValueError, OSError):
        return ""


def _iso_ts(iso):
    try:
        return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()
    except (ValueError, AttributeError):
        return None


def _name_list(team):
    if not isinstance(team, list):
        return ""
    return " / ".join(t.get("Nm") for t in team if isinstance(t, dict) and t.get("Nm"))


def _parse_livescore_payload(sport, data):
    """Normalise la reponse LiveScore. Les champs de score sont cohesifs avec
    les autres sources : score_home/score_away = score final, reg_home/reg_away
    = score temps reglementaire (foot 90 min / hockey 60 min)."""
    out = []
    for stage in (data or {}).get("Stages", []) or []:
        for e in stage.get("Events", []) or []:
            home = _name_list(e.get("T1"))
            away = _name_list(e.get("T2"))
            if not home or not away:
                continue
            date_iso = _esd_to_iso(e.get("Esd"))
            st = str(e.get("Eps") or "")
            if sport == "tennis":
                sets_h = _to_int(e.get("Tr1"))
                sets_a = _to_int(e.get("Tr2"))
                gh, ga = [], []
                for k in range(1, 6):
                    vh = _to_int(e.get(f"Tr1S{k}"))
                    va = _to_int(e.get(f"Tr2S{k}"))
                    if vh is None and va is None:
                        continue
                    gh.append(vh)
                    ga.append(va)
                completed = st == "FT"
                cancelled = st in ("Postp.", "Canc.")
                has_lines = (
                    completed and sets_h is not None and sets_a is not None
                    and len(gh) == len(ga) and all(x is not None for x in gh + ga)
                    and len(gh) == sets_h + sets_a and sets_h != sets_a
                    and max(sets_h, sets_a) in (2, 3))
                score_h = score_a = None
                if completed and sets_h is not None and sets_a is not None and sets_h != sets_a:
                    score_h, score_a = (1, 0) if sets_h > sets_a else (0, 1)
                out.append({
                    "home": home, "away": away,
                    "nhome": scanner.norm_tennis(home), "naway": scanner.norm_tennis(away),
                    "fhome": scanner.norm(home), "faway": scanner.norm(away),
                    "date": date_iso, "score_home": score_h, "score_away": score_a,
                    "games_home": sum(gh) if has_lines else None,
                    "games_away": sum(ga) if has_lines else None,
                    "sets_home": sets_h, "sets_away": sets_a,
                    "has_lines": has_lines, "completed": completed,
                    "cancelled": cancelled,
                })
                continue
            final_h = _to_int(e.get("Tr1"))
            final_a = _to_int(e.get("Tr2"))
            or_h = _to_int(e.get("Tr1OR"))
            or_a = _to_int(e.get("Tr2OR"))
            reg_h = reg_a = None
            if sport == "hockey":
                if or_h is not None and or_a is not None:
                    reg_h, reg_a = or_h, or_a
                elif st == "FT":
                    reg_h, reg_a = final_h, final_a
                else:
                    ph = [_to_int(e.get(f"Tr1Pe{i}")) for i in (1, 2, 3)]
                    pa = [_to_int(e.get(f"Tr2Pe{i}")) for i in (1, 2, 3)]
                    if all(v is not None for v in ph + pa):
                        reg_h, reg_a = sum(ph), sum(pa)
            elif sport == "foot":
                if st == "FT":
                    reg_h, reg_a = final_h, final_a
                elif st in ("AET", "AP"):
                    reg_h, reg_a = or_h, or_a
            elif or_h is not None and or_a is not None:
                # basket : score fin de temps regullementaire (info, OT inclus dans le final)
                reg_h, reg_a = or_h, or_a
            if sport == "foot":
                completed = st in ("FT", "AET", "AP")
            elif sport == "basket":
                completed = st in ("FT", "OT")
            else:
                completed = st in ("FT", "OT", "AP")
            out.append({
                "home": home, "away": away,
                "nhome": scanner.norm(home), "naway": scanner.norm(away),
                "score_home": final_h, "score_away": final_a,
                "reg_home": reg_h, "reg_away": reg_a,
                "completed": completed, "cancelled": st in ("Postp.", "Canc."),
                "extra_time": st in ("AET", "AP", "OT"),
                "date": date_iso,
            })
    return out


def _fetch_livescore_scores(sport, date_str):
    if sport not in LS_SPORTS:
        return []
    key = (sport, date_str)
    now = time.time()
    if key in _ls_cache and now - _ls_cache_ts.get(key, 0) < CACHE_TTL:
        return _ls_cache[key]
    url = LS_URL.format(sport=LS_SPORTS[sport], day=date_str)
    try:
        r = requests.get(url, headers=REQ_HEADERS, timeout=12)
    except Exception:
        log.debug("livescore %s %s failed", sport, date_str)
        return []
    if r.status_code != 200:
        return []
    try:
        data = r.json()
    except ValueError:
        return []
    evs = _parse_livescore_payload(sport, data)
    _ls_cache[key] = evs
    _ls_cache_ts[key] = now
    return evs


def _parse_flashscore_feed(sport, text):
    """Decode le flux Flashscore (champs separes par les caracteres
    speciaux du protocole). Statuts : AC=3 termine, 10 prolongation,
    11 tabs (hockey/foot) ; 4 reporte, 5 annule. Pour le foot/hockey,
    AT/AU portent le score temps reglementaire."""
    out = []
    if not text or len(text.strip()) <= 1:
        return out
    for seg in text.split("~"):
        if not seg.startswith("AA"):
            continue
        d = {}
        for kv in seg.split("\u00ac"):
            if "\u00f7" in kv:
                k, v = kv.split("\u00f7", 1)
                d[k] = v
        home, away = d.get("AE"), d.get("AF")
        if not home or not away:
            continue
        ab = str(d.get("AB") or "")
        ac = str(d.get("AC") or "")
        date_iso = _ts_to_iso(d.get("AD"))
        if sport == "tennis":
            cancelled = ab == "3" and ac in ("4", "5", "9")
            completed = ab == "3" and ac == "3"
            sets_h, sets_a = _to_int(d.get("AG")), _to_int(d.get("AH"))
            gh, ga = [], []
            for j in range(5):
                hk = "B" + chr(ord("A") + 2 * j)
                ak = "B" + chr(ord("A") + 2 * j + 1)
                vh, va = _to_int(d.get(hk)), _to_int(d.get(ak))
                if vh is None and va is None:
                    continue
                gh.append(vh)
                ga.append(va)
            has_lines = (
                completed and sets_h is not None and sets_a is not None
                and len(gh) == len(ga) and all(x is not None for x in gh + ga)
                and len(gh) == sets_h + sets_a and sets_h != sets_a
                and max(sets_h, sets_a) in (2, 3))
            score_h = score_a = None
            if completed and sets_h is not None and sets_a is not None and sets_h != sets_a:
                score_h, score_a = (1, 0) if sets_h > sets_a else (0, 1)
            out.append({
                "home": home, "away": away,
                "nhome": scanner.norm_tennis(home), "naway": scanner.norm_tennis(away),
                "fhome": scanner.norm(home), "faway": scanner.norm(away),
                "date": date_iso, "score_home": score_h, "score_away": score_a,
                "games_home": sum(gh) if has_lines else None,
                "games_away": sum(ga) if has_lines else None,
                "sets_home": sets_h, "sets_away": sets_a,
                "has_lines": has_lines, "completed": completed,
                "cancelled": cancelled,
            })
            continue
        final_h, final_a = _to_int(d.get("AG")), _to_int(d.get("AH"))
        at_h, at_a = _to_int(d.get("AT")), _to_int(d.get("AU"))
        cancelled = ab == "3" and ac in ("4", "5")
        if sport == "foot":
            completed = ab == "3" and ac in ("3", "10", "11")
        elif sport == "basket":
            completed = ab == "3" and ac in ("3", "10")
        else:
            completed = ab == "3" and ac in ("3", "10", "11")
        reg_h = reg_a = None
        if sport in ("foot", "hockey"):
            if at_h is not None and at_a is not None:
                reg_h, reg_a = at_h, at_a
            elif ac == "3":
                reg_h, reg_a = final_h, final_a
        out.append({
            "home": home, "away": away,
            "nhome": scanner.norm(home), "naway": scanner.norm(away),
            "score_home": final_h, "score_away": final_a,
            "reg_home": reg_h, "reg_away": reg_a,
            "completed": completed, "cancelled": cancelled,
            "extra_time": ac in ("10", "11"),
            "date": date_iso,
        })
    return out


def _fetch_flashscore_scores(sport, date_str):
    if sport not in FS_SPORTS:
        return []
    try:
        day = datetime.strptime(date_str, "%Y%m%d").date()
    except ValueError:
        return []
    off = (day - datetime.now(timezone.utc).date()).days
    if off < -FS_MAX_DAYS or off > 0:
        return []
    key = (sport, date_str)
    now = time.time()
    if key in _fs_cache and now - _fs_cache_ts.get(key, 0) < CACHE_TTL:
        return _fs_cache[key]
    url = FS_URL.format(sport=FS_SPORTS[sport], off=off)
    try:
        r = requests.get(url, headers=FS_HEADERS, timeout=12)
    except Exception:
        log.debug("flashscore %s %s failed", sport, date_str)
        return []
    if r.status_code != 200:
        return []
    evs = _parse_flashscore_feed(sport, r.text or "")
    _fs_cache[key] = evs
    _fs_cache_ts[key] = now
    return evs


def _best_team_event(events, team_dom, team_ext, nd, ne, start_dt):
    tier_d, tier_e = scanner.squad_tier(team_dom), scanner.squad_tier(team_ext)
    best, best_sc = None, 0
    for g in events:
        if (scanner.squad_tier(g["home"]) != tier_d
                or scanner.squad_tier(g["away"]) != tier_e):
            continue
        g_ts = _iso_ts(g.get("date"))
        if g_ts and abs(g_ts - start_dt.timestamp()) > 36 * 3600:
            continue
        sc = (scanner.similarity(nd, g["nhome"])
              + scanner.similarity(ne, g["naway"])) / 2
        if sc >= 82 and sc > best_sc:
            best, best_sc = g, sc
    return best


def _find_team_source_result(sport, fetch_fn, team_dom, team_ext, start_dt, date_strs):
    nd, ne = scanner.norm(team_dom), scanner.norm(team_ext)
    events = []
    for ds in date_strs:
        events += fetch_fn(sport, ds)
    best = _best_team_event(events, team_dom, team_ext, nd, ne, start_dt)
    if best is None:
        return None
    if best.get("cancelled"):
        return 0, 0, True
    if not best.get("completed"):
        return None
    if sport == "hockey":
        if best.get("reg_home") is None or best.get("reg_away") is None:
            log.info("reglement hockey ignore (pas de score temps reglementaire) : %s vs %s",
                     best["home"], best["away"])
            return None
        return best["reg_home"], best["reg_away"], False
    if sport == "foot" and best.get("extra_time"):
        if best.get("reg_home") is None or best.get("reg_away") is None:
            log.info("reglement foot ignore (pas de score 90 min) : %s vs %s",
                     best["home"], best["away"])
            return None
        return best["reg_home"], best["reg_away"], False
    if best.get("score_home") is None or best.get("score_away") is None:
        return None
    return best["score_home"], best["score_away"], False


def _find_tennis_source_result(fetch_fn, team_dom, team_ext, start_dt, date_strs, tennis_line):
    nd_t, ne_t = scanner.norm_tennis(team_dom), scanner.norm_tennis(team_ext)
    nd, ne = scanner.norm(team_dom), scanner.norm(team_ext)
    events = []
    for ds in date_strs:
        events += fetch_fn("tennis", ds)
    best, best_sc, rev = None, 0, False
    for g in events:
        s_dir = (max(scanner.similarity(nd_t, g["nhome"]), scanner.similarity(nd, g["fhome"]))
                 + max(scanner.similarity(ne_t, g["naway"]), scanner.similarity(ne, g["faway"])))
        s_inv = (max(scanner.similarity(nd_t, g["naway"]), scanner.similarity(nd, g["faway"]))
                 + max(scanner.similarity(ne_t, g["nhome"]), scanner.similarity(ne, g["fhome"])))
        if max(s_dir, s_inv) / 2 < 82:
            continue
        g_ts = _iso_ts(g.get("date"))
        if g_ts and abs(g_ts - start_dt.timestamp()) > 36 * 3600:
            continue
        if max(s_dir, s_inv) > best_sc:
            best, best_sc, rev = g, max(s_dir, s_inv), s_inv > s_dir
    if best is None:
        return None
    if best.get("cancelled"):
        return 0, 0, True
    if not best.get("completed"):
        return None
    if tennis_line is not None:
        if not best.get("has_lines"):
            return None
        if tennis_line >= 15:
            sh, sa = best["games_home"], best["games_away"]
        else:
            sh, sa = best["sets_home"], best["sets_away"]
        return (sa, sh, False) if rev else (sh, sa, False)
    if best.get("score_home") is None or best.get("score_away") is None:
        return None
    if rev:
        return best["score_away"], best["score_home"], False
    return best["score_home"], best["score_away"], False


def _parse_tennis_tournament(data):
    """Scoreboard ESPN tennis : 'events' = TOURNOIS, les matchs sont dans
    groupings[].competitions[]. On retient le vainqueur (competitor.winner) pour
    un pari 1/2, et surtout les JEUX par set (linescores) : sans eux, un total
    de jeux serait regle avec un faux score 1-0 (toujours 'under').
    Un match n'est juge 'chiffrable' (has_lines) que s'il est termine, non
    annule, avec le meme nombre de sets des deux cotes et un vainqueur a 2 sets
    (best of 3) ou 3 sets (best of 5) : un abandon/forfait est ecarte, on
    preferera laisser le pari ouvert plutot que le regler faux.
    Walkover / reporte = annule (meme regle que les books)."""
    out = []
    bad = ("RETIRE", "DEFAULT", "WALKOVER", "ABANDON")
    for tour in data.get("events", []):
        for grp in tour.get("groupings", []):
            for m in grp.get("competitions", []):
                st = (m.get("status") or {}).get("type", {})
                name = st.get("name", "")
                cancelled = name in ("STATUS_POSTPONED", "STATUS_CANCELED", "STATUS_WALKOVER")
                completed = bool(st.get("completed")) or name == "STATUS_FINAL"
                if not (completed or cancelled):
                    continue
                home = away = None
                home_won = away_won = False
                h_ls = a_ls = None
                for c in m.get("competitors", []):
                    disp = (c.get("athlete") or {}).get("displayName") or ""
                    if not disp:
                        continue
                    ls = c.get("linescores") or []
                    if c.get("homeAway") == "away":
                        away, away_won, a_ls = disp, bool(c.get("winner")), ls
                    else:
                        home, home_won, h_ls = disp, bool(c.get("winner")), ls
                if not home or not away:
                    continue
                # jeux et sets par joueur, uniquement sur un match complet et net
                games_h = games_a = sets_h = sets_a = None
                has_lines = False
                if (not cancelled and h_ls and a_ls and len(h_ls) == len(a_ls)
                        and not any(k in name.upper() for k in bad)):
                    try:
                        gv_h = [float(x.get("value")) for x in h_ls]
                        gv_a = [float(x.get("value")) for x in a_ls]
                        sw_h = sum(1 for x in h_ls if x.get("winner"))
                        sw_a = sum(1 for x in a_ls if x.get("winner"))
                    except (TypeError, ValueError):
                        gv_h = gv_a = None
                    if gv_h is not None:
                        n_sets = len(gv_h)
                        win_sets = max(sw_h, sw_a)
                        ok = ((win_sets == 2 and n_sets in (2, 3))
                              or (win_sets == 3 and n_sets in (3, 4, 5)))
                        if ok and sw_h != sw_a:
                            games_h, games_a = int(sum(gv_h)), int(sum(gv_a))
                            sets_h, sets_a = sw_h, sw_a
                            has_lines = True
                if cancelled:
                    score_h = score_a = 0
                elif home_won != away_won:          # un vainqueur clair
                    score_h, score_a = (1, 0) if home_won else (0, 1)
                else:
                    continue
                out.append({
                    "home": home, "away": away,
                    "nhome": scanner.norm_tennis(home), "naway": scanner.norm_tennis(away),
                    "fhome": scanner.norm(home), "faway": scanner.norm(away),
                    "date": m.get("date", ""),
                    "score_home": score_h, "score_away": score_a,
                    "games_home": games_h, "games_away": games_a,
                    "sets_home": sets_h, "sets_away": sets_a,
                    "has_lines": has_lines,
                    "completed": True, "cancelled": cancelled,
                })
    return out


def _fetch_espn_scores(sport, date_str):
    """Recupere la liste des matchs et scores d'une journee depuis l'API ESPN."""
    now = time.time()
    cache_key = (sport, date_str)
    if cache_key in _score_cache and now - _score_cache_ts.get(cache_key, 0) < CACHE_TTL:
        return _score_cache[cache_key]

    endpoints = []
    if sport == "foot":
        endpoints.append(f"https://site.api.espn.com/apis/site/v2/sports/soccer/all/scoreboard?dates={date_str}")
    elif sport == "basket":
        endpoints.append(f"https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard?dates={date_str}")
        endpoints.append(f"https://site.api.espn.com/apis/site/v2/sports/basketball/mens-college-basketball/scoreboard?dates={date_str}")
        endpoints.append(f"https://site.api.espn.com/apis/site/v2/sports/basketball/euroleague/scoreboard?dates={date_str}")
        endpoints.append(f"https://site.api.espn.com/apis/site/v2/sports/basketball/fiba/scoreboard?dates={date_str}")
        endpoints.append(f"https://site.api.espn.com/apis/site/v2/sports/basketball/nbl/scoreboard?dates={date_str}")
        endpoints.append(f"https://site.api.espn.com/apis/site/v2/sports/basketball/wnba/scoreboard?dates={date_str}")
        endpoints.append(f"https://site.api.espn.com/apis/site/v2/sports/basketball/womens-college-basketball/scoreboard?dates={date_str}")
    elif sport == "hockey":
        endpoints.append(f"https://site.api.espn.com/apis/site/v2/sports/hockey/nhl/scoreboard?dates={date_str}")
    elif sport == "foot-us":
        # NFL : endpoint verifie (HTTP 200). NCAA non verifie : a ajouter apres test.
        endpoints.append(f"https://site.api.espn.com/apis/site/v2/sports/football/nfl/scoreboard?dates={date_str}")
    elif sport == "tennis":
        endpoints.append(f"https://site.api.espn.com/apis/site/v2/sports/tennis/atp/scoreboard?dates={date_str}")
        endpoints.append(f"https://site.api.espn.com/apis/site/v2/sports/tennis/wta/scoreboard?dates={date_str}")

    results = []
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/130.0"}
    for url in endpoints:
        try:
            r = requests.get(url, headers=headers, timeout=12)
            if r.status_code != 200:
                continue
            data = r.json()
            if sport == "tennis":
                results += _parse_tennis_tournament(data)
                continue
            for e in data.get("events", []):
                status = e.get("status", {}).get("type", {})
                completed = status.get("completed", False) or status.get("name") in (
                    "STATUS_FINAL", "STATUS_FULL_TIME", "STATUS_POSTPONED", "STATUS_CANCELED")
                is_cancelled = status.get("name") in ("STATUS_POSTPONED", "STATUS_CANCELED")
                extra_time = any(k in (status.get("name") or "").upper()
                                 for k in EXTRA_TIME_MARKERS)
                comp = e.get("competitions", [{}])[0]
                home_team, away_team = None, None
                score_h, score_a = None, None
                ls_h, ls_a = [], []
                for c in comp.get("competitors", []):
                    try:
                        sc = int(c.get("score") or 0)
                    except (ValueError, TypeError):
                        sc = 0
                    if c.get("homeAway") == "home":
                        home_team = c.get("team", {}).get("displayName", "")
                        score_h = sc
                        ls_h = c.get("linescores") or []
                    else:
                        away_team = c.get("team", {}).get("displayName", "")
                        score_a = sc
                        ls_a = c.get("linescores") or []
                # hockey : les marches books/Pinnacle sont sur le temps reglementaire
                # (60 min). Le score ESPN final inclut prolongation / tirs au but :
                # on somme les 3 premiers tiers-temps, sinon on laisse le pari ouvert.
                reg_h = reg_a = None
                if sport == "hockey" and len(ls_h) >= 3 and len(ls_a) >= 3:
                    vh = [p.get("value") for p in ls_h[:3]]
                    va = [p.get("value") for p in ls_a[:3]]
                    if all(v is not None for v in vh) and all(v is not None for v in va):
                        try:
                            reg_h = int(sum(float(v) for v in vh))
                            reg_a = int(sum(float(v) for v in va))
                        except (TypeError, ValueError):
                            reg_h = reg_a = None
                if home_team and away_team:
                    results.append({
                        "home": home_team, "away": away_team,
                        "nhome": scanner.norm(home_team), "naway": scanner.norm(away_team),
                        "score_home": score_h, "score_away": score_a,
                        "reg_home": reg_h, "reg_away": reg_a,
                        "completed": completed,
                        "cancelled": is_cancelled,
                        "extra_time": extra_time,
                        "date": e.get("date", ""),
                    })
        except Exception:
            log.debug("fetch espn %s %s failed", sport, url)

    _score_cache[cache_key] = results
    _score_cache_ts[cache_key] = now
    return results


def find_match_result(sport, team_dom, team_ext, start_iso, tennis_line=None):
    """Retrouve le score final (score_dom, score_ext, is_cancelled) d'un match.
    tennis_line : ligne d'un pari Total tennis. >= 15 -> on renvoie les JEUX
    (somme des linescores), sinon les SETS gagnes. Sans donnees chiffrables
    (abandon, sets incomplets), on renvoie None : le pari reste ouvert."""
    try:
        dt = datetime.fromisoformat(start_iso.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return None

    # Les matchs en soiree peuvent etre enregistres sur le jour suivant en UTC
    date_strs = [
        dt.strftime("%Y%m%d"),
        (dt + timedelta(days=1)).strftime("%Y%m%d"),
        (dt - timedelta(days=1)).strftime("%Y%m%d"),
    ]

    nd = scanner.norm(team_dom)
    ne = scanner.norm(team_ext)

    # sources alternatives (couverture bien plus large, 1 requete par jour) :
    # tennis -> Flashscore puis LiveScore ; foot/basket/hockey -> LiveScore puis
    # Flashscore ; ESPN reste en dernier recours (foot-us, tennis, filet).
    if sport == "tennis":
        res = _find_tennis_source_result(_fetch_flashscore_scores, team_dom, team_ext,
                                         dt, date_strs, tennis_line)
        if res is not None:
            return res
        res = _find_tennis_source_result(_fetch_livescore_scores, team_dom, team_ext,
                                         dt, date_strs, tennis_line)
        if res is not None:
            return res
    elif sport in ("foot", "basket", "hockey"):
        for fetch_fn in (_fetch_livescore_scores, _fetch_flashscore_scores):
            res = _find_team_source_result(sport, fetch_fn, team_dom, team_ext,
                                           dt, date_strs)
            if res is not None:
                return res

    # tennis : nom de famille (norm_tennis) OU nom complet, dans les deux ordres
    # (pas de home/away fiable entre le book et ESPN) + coherence horaire +-36h
    # (le scoreboard renvoie tout le tournoi, pas seulement la journee demandee)
    if sport == "tennis":
        nd_t, ne_t = scanner.norm_tennis(team_dom), scanner.norm_tennis(team_ext)
        for ds in date_strs:
            for g in _fetch_espn_scores(sport, ds):
                s_direct = (max(scanner.similarity(nd_t, g["nhome"]), scanner.similarity(nd, g["fhome"]))
                            + max(scanner.similarity(ne_t, g["naway"]), scanner.similarity(ne, g["faway"])))
                s_inverse = (max(scanner.similarity(nd_t, g["naway"]), scanner.similarity(nd, g["faway"]))
                             + max(scanner.similarity(ne_t, g["nhome"]), scanner.similarity(ne, g["fhome"])))
                if max(s_direct, s_inverse) / 2 < 82:
                    continue
                try:
                    m_ts = datetime.fromisoformat(g["date"].replace("Z", "+00:00")).timestamp()
                except (ValueError, AttributeError):
                    m_ts = None
                if m_ts and abs(m_ts - dt.timestamp()) > 36 * 3600:
                    continue
                if g["cancelled"]:
                    return 0, 0, True
                if tennis_line is not None:
                    # total jeux / total sets : exige des linescores complets
                    if not g.get("has_lines"):
                        continue
                    if tennis_line >= 15:
                        sh, sa = g["games_home"], g["games_away"]
                    else:
                        sh, sa = g["sets_home"], g["sets_away"]
                    return (sa, sh, False) if s_inverse > s_direct else (sh, sa, False)
                if s_inverse > s_direct:
                    return g["score_away"], g["score_home"], False
                return g["score_home"], g["score_away"], False
        return None

    # echelon (senior / jeunes / reserve / feminin) du pari : un homonyme d'un
    # autre echelon n'est JAMAIS le bon match (cf. scanner.match_pinnacle)
    tier_d, tier_e = scanner.squad_tier(team_dom), scanner.squad_tier(team_ext)
    best, best_sc = None, 0
    for ds in date_strs:
        for g in _fetch_espn_scores(sport, ds):
            if (scanner.squad_tier(g["home"]) != tier_d
                    or scanner.squad_tier(g["away"]) != tier_e):
                continue
            # coherence horaire (+-36 h) : meme affiche rejouee / aller-retour
            try:
                g_ts = datetime.fromisoformat(g["date"].replace("Z", "+00:00")).timestamp()
            except (ValueError, AttributeError):
                g_ts = None
            if g_ts and abs(g_ts - dt.timestamp()) > 36 * 3600:
                continue
            sc = (scanner.similarity(nd, g["nhome"]) + scanner.similarity(ne, g["naway"])) / 2
            if sc >= 82 and sc > best_sc:
                best, best_sc = g, sc
    if best is None:
        return None
    if best["cancelled"]:
        return 0, 0, True
    if not best["completed"]:
        return None
    if sport == "hockey":
        if best.get("reg_home") is None or best.get("reg_away") is None:
            log.info("reglement hockey ignore (pas de detail par tiers-temps) : %s vs %s",
                     best["home"], best["away"])
            return None
        return best["reg_home"], best["reg_away"], False
    if sport == "foot" and best.get("extra_time"):
        log.info("reglement foot ignore (prolongations/tirs au but, score non 90 min) : %s vs %s",
                 best["home"], best["away"])
        return None            # pari laisse ouvert : reglement manuel
    return best["score_home"], best["score_away"], False


def settle_open_bets():
    """Verifie tous les paris ouverts dont le coup d'envoi est passe (+2h30).
    Retourne la liste des paris regles : [(bet, outcome, profit, (score_h, score_a))]"""
    now_ts = datetime.now(timezone.utc).timestamp()
    open_bets = db.open_bets()
    settled = []

    for b in open_bets:
        start_iso = b.get("start_iso") or ""
        if not start_iso:
            continue
        try:
            start_ts = datetime.fromisoformat(start_iso.replace("Z", "+00:00")).timestamp()
        except (ValueError, AttributeError):
            continue

        # Attendre que le match soit normalement termine (au moins 2h15 apres le debut)
        if now_ts < start_ts + 8100:
            continue
        # Ne pas traiter les paris vieux de plus de 7 jours (laissés en manuel)
        if now_ts > start_ts + 7 * 86400:
            continue

        dom, _, ext = b["match"].partition(" vs ")
        if not dom or not ext:
            continue

        sport = b.get("sport", "foot")
        if sport not in SETTLE_SPORTS:
            if sport not in _warned_sports:
                _warned_sports.add(sport)
                log.warning("sport %r sans reglement automatique : paris a regler a la main", sport)
            continue
        choice = b["choice"].replace("sb:", "")
        tennis_line = None
        if sport == "tennis" and choice.startswith("ou"):
            m = re.match(r"ou([\d.]+)(over|under)", choice)
            if m:
                tennis_line = float(m.group(1))
        res = find_match_result(sport, dom, ext, start_iso, tennis_line=tennis_line)
        if not res:
            continue

        score_h, score_a, cancelled = res
        if cancelled:
            outcome = "void"
        else:
            outcome = scanner.settle_choice(choice, (score_h, score_a))

        if outcome in ("won", "lost", "void"):
            profit = db.settle_bet(b["id"], outcome)
            if profit is not None:
                log.info("Auto-settle pari #%d: %s (%s vs %s: %d-%d) -> profit %+.2f EUR",
                         b["id"], outcome, dom, ext, score_h, score_a, profit)
                settled.append((b, outcome, profit, (score_h, score_a)))

    return settled
