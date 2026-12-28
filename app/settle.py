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
                    return ((sa, sh) if s_inverse > s_direct else (sh, sa)), False
                return ((g["score_away"], g["score_home"]) if s_inverse > s_direct
                        else (g["score_home"], g["score_away"])), False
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
