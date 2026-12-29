"""Politique de selection par segment et confirmation de mouvement, fondee sur le CLV observe.

Pourquoi : sur 600+ alertes, l'EV nominal calcule contre Pinnacle seul ne predit pas
le CLV (lambda ~ 0.2) : sans mouvement Pinnacle recent (pin_move <= 0), la proba
Pinnacle derive vers le book (-9.7 % en moyenne -> CLV -5.6 %). En revanche, quand
Pinnacle vient de monter vers notre selection (pin_move >= +0.5 %), le book est
reellement en retard et le CLV devient positif (+3.2 % en foot).

Ici on :
  1. Filtre les alertes sans confirmation steam (pin_move < steam_min_move -> shadow),
  2. Estime le CLV attendu par shrinkage bayesien empirique avec prior par (book, sport)
     (un sport perdant comme le basket n'empoisonne plus le prior du foot),
  3. Evalue les alertes steam sur la table conditionnelle au steam (seg_steam).

Trois decisions par alerte :
  live   -> alerte envoyee, mise = Kelly 1/4 sur le CLV attendu (plancher = mise mini)
  probe  -> segment sans donnees ou book sans historique : alerte a mise reduite
  shadow -> alerte NON envoyee mais journalisee : le CLV continue d'etre mesure
"""
import math
import statistics
import time

DEFAULTS = {
    "policy_mode": "explore",   # off | strict | explore
    "policy_thr": 0.3,          # CLV attendu minimal (%) pour passer en live
    "policy_lcb_k": 0.5,        # borne basse: post - k * post_se > 0, en plus de post >= policy_thr (0 = desactive)
    "policy_min_n": 30,         # obs minimales d'un segment (table globale)
    "probe_mult": 0.25,         # multiplicateur de mise des probes
    "policy_tau": 1.0,          # ecart-type (%) du vrai CLV entre segments
    "prior_min_n": 100,         # obs minimales pour considerer un BOOK comme evalue
    "bs_prior_min_n": 40,       # obs minimales (book, sport) pour servir de prior
    "steam_min_move": 0.5,      # mouvement Pinnacle minimal (%) requis (0 = desactive)
    "steam_max_move": 15.0,     # au-dela : pic d'ouverture instable -> shadow (0 = off)
    "explore_books": "",        # books envoyes en probe/exploration meme sans steam ni CLV positif
    "steam_min_n": 15,          # obs minimales d'un segment en regime steam
    "smarkets_veto_ev": -2.0,   # veto si Smarkets liquide donne EV < seuil (-100 = off)
    "smarkets_max_spread": 0.04, # spread max Smarkets pour juger le carnet liquide
}
TTL_S = 3600
PROBE_BS_MIN_N = 10   # obs minimales (book, sport) pour juger un couple en probe


def market_of(choice):
    c = choice or ""
    return "ou" if c.startswith("ou") else "ah" if c.startswith("ah") else "ml"


def opposite_choice(choice, sport_has_draw):
    """Selection opposee d'un marche a DEUX issues, meme ligne ; None si 3 issues
    (1X2 foot) ou inconnu. '2'<->'1', ouXover<->ouXunder, ahP home<->ahP away."""
    c = choice or ""
    if c in ("1", "2"):
        return None if sport_has_draw else ("2" if c == "1" else "1")
    if c.startswith("ou"):
        if c.endswith("over"):
            return c[:-4] + "under"
        if c.endswith("under"):
            return c[:-5] + "over"
    if c.startswith("ah"):
        if c.endswith("home"):
            return c[:-4] + "away"
        if c.endswith("away"):
            return c[:-4] + "home"
    return None


def seg_key(r):
    """Cle de segment d'une alerte/ligne : (book, sport, marche, ligne alternative)."""
    return (r.get("book") or "?", r.get("sport") or "?", market_of(r.get("choice")),
            1 if r.get("alt_line") else 0)


def _compute_stats(rows, tau, bs_min_n):
    """Calcule les posterieurs bayesiens pour un ensemble de lignes."""
    seg, book, book_sport, sport_mkt = {}, {}, {}, {}
    for r in rows:
        clv = r.get("clv")
        if clv is None:
            continue
        v = float(clv)
        k = seg_key(r)
        seg.setdefault(k, []).append(v)
        book.setdefault(k[0], []).append(v)
        book_sport.setdefault((k[0], k[1]), []).append(v)
        sport_mkt.setdefault((k[1], k[2]), []).append(v)
    allv = [v for xs in seg.values() for v in xs]
    pooled_var = statistics.pvariance(allv) if len(allv) > 2 else 25.0
    pooled_var = max(pooled_var, 1.0)
    book_stat = {b: {"n": len(xs), "mean": sum(xs) / len(xs)} for b, xs in book.items()}
    bs_stat = {k: {"n": len(xs), "mean": sum(xs) / len(xs)} for k, xs in book_sport.items()}
    sm_stat = {k: {"n": len(xs), "mean": sum(xs) / len(xs)} for k, xs in sport_mkt.items()}
    out = {}
    t2 = tau * tau
    for k, xs in seg.items():
        n = len(xs)
        m = sum(xs) / n
        v = statistics.variance(xs) if n > 2 else pooled_var
        v = (v * (n - 1) + pooled_var * 3) / (n - 1 + 3) if n > 1 else pooled_var
        se2 = v / n
        bs = bs_stat.get((k[0], k[1]))
        sm = sm_stat.get((k[1], k[2]))
        if bs and bs["n"] >= bs_min_n:
            prior = bs["mean"]
        elif sm and sm["n"] >= bs_min_n:
            prior = sm["mean"]
        else:
            prior = 0.0
        w = 1 / se2 + 1 / t2
        out[k] = {"n": n, "mean": m, "post": (m / se2 + prior / t2) / w,
                  "post_se": math.sqrt(1 / w), "prior": prior}
    return out, book_stat, bs_stat


def build_table(rows, tau=None, prior_min_n=None, bs_prior_min_n=None, steam_min_move=None):
    """rows : dicts avec book, sport, choice, alt_line, clv (en %) et optionnellement pin_move.
    Retourne les tables globale et steam (pin_move >= steam_min_move)."""
    tau = DEFAULTS["policy_tau"] if tau is None else tau
    prior_min_n = DEFAULTS["prior_min_n"] if prior_min_n is None else prior_min_n
    bs_min_n = DEFAULTS["bs_prior_min_n"] if bs_prior_min_n is None else bs_prior_min_n
    steam_thr = DEFAULTS["steam_min_move"] if steam_min_move is None else steam_min_move

    seg, book_stat, bs_stat = _compute_stats(rows, tau, bs_min_n)
    steam_rows = [r for r in rows if r.get("pin_move") is not None and float(r["pin_move"]) >= steam_thr]
    seg_steam, _, bs_steam = _compute_stats(steam_rows, tau, max(15, bs_min_n // 2))
    return {
        "seg": seg,
        "book": book_stat,
        "book_sport": bs_stat,
        "seg_steam": seg_steam,
        "book_sport_steam": bs_steam,
        "tau": tau,
        "prior_min_n": prior_min_n,
        "bs_prior_min_n": bs_min_n,
        "steam_min_move": steam_thr,
    }


def _parse_settings(settings):
    s = dict(DEFAULTS)
    for k, v in (settings or {}).items():
        if k in s and v not in (None, ""):
            try:
                s[k] = type(DEFAULTS[k])(float(v)) if not isinstance(DEFAULTS[k], str) else str(v)
            except (TypeError, ValueError):
                pass
    return s


def decide(table, r, settings=None):
    """Retourne (decision, info). decision in {'live','probe','shadow'}."""
    s = _parse_settings(settings)
    mode = s["policy_mode"]
    k = seg_key(r)
    if mode == "off":
        return "live", {"key": k, "mode": mode}

    steam_min = float(s["steam_min_move"])
    pm = r.get("pin_move")
    pm_now = r.get("pin_move_now")
    bs = table.get("book", {}).get(k[0], {"n": 0, "mean": 0.0})
    book_known = bs["n"] >= table.get("prior_min_n", DEFAULTS["prior_min_n"])
    # Garde-fou des probes : ne pas explorer un couple (book, sport) deja
    # clairement perdant (au moins 10 observations, CLV moyen <= 0).
    bs_sport = table.get("book_sport", {}).get((k[0], k[1]))
    bs_n = (bs_sport or {}).get("n", 0)
    bs_mean = (bs_sport or {}).get("mean", 0.0)
    bs_bad = bs_n >= PROBE_BS_MIN_N and bs_mean <= 0.0
    bs_good = bs_n >= PROBE_BS_MIN_N and bs_mean > 0.0
    book_positive = (bs.get("mean") or 0.0) > 0.0
    # Books explicitement autorises en exploration (ex. Mystake, demande
    # utilisateur du 29/12 pour collecter de la data) : toutes leurs alertes
    # sortent en probe a mise reduite, meme sans steam ou sur segment negatif.
    explored = {x.strip() for x in str(s.get("explore_books") or "").split(",") if x.strip()}
    force_explore_book = mode == "explore" and k[0] in explored
    # En explore, un book inconnu OU un couple book/sport positif (sur un book
    # globalement positif) peut partir en probe a mise reduite, meme sans steam.
    probe_eligible = (mode == "explore" and
                      (force_explore_book or
                       (not bs_bad and (not book_known or (bs_good and book_positive)))))

    t_glob = table.get("seg", {}).get(k)

    lcb_k = float(s.get("policy_lcb_k", 0.0) or 0.0)

    def _passes_thr(seg):
        post = seg["post"]
        if post < s["policy_thr"]:
            return False
        # Le LCB verifie que le CLV attendu reste positif malgre l'incertitude ;
        # l'exiger au-dessus du seuil (seuil + k*SE) masquait tous les segments
        # a petit edge (ex: basket Mystake post 0.31%, SE 0.42 -> plus aucune alerte).
        if lcb_k > 0 and (post - lcb_k * (seg.get("post_se") or 0.0)) <= 0:
            return False
        return True

    def _shadow(reason, **extra):
        d = {
            "key": k, "mode": mode, "n": t_glob["n"] if t_glob else 0,
            "mean": t_glob["mean"] if t_glob else None,
            "post": t_glob["post"] if t_glob else None,
            "post_se": t_glob["post_se"] if t_glob else None,
            "book_n": bs["n"], "reason": reason,
        }
        d.update(extra)
        return "shadow", d

    # Veto Smarkets : si le carnet Smarkets est liquide (spread <= smarkets_max_spread)
    # et contredit franchement Pinnacle (EV Smarkets < smarkets_veto_ev), ou meme avec
    # un spread jusqu'a 8% si le desaccord est massif (EV < -5%), Pinnacle est
    # probablement un outlier -> shadow (on continue de mesurer le CLV).
    veto_thr = float(s["smarkets_veto_ev"])
    smk_p = r.get("smarkets_p")
    smk_sp = r.get("smarkets_spread")
    if veto_thr > -50 and smk_p is not None and smk_sp is not None:
        sp_f = float(smk_sp)
        smk_ev = r.get("smarkets_ev")
        if smk_ev is None and r.get("odd"):
            smk_ev = (float(smk_p) * float(r["odd"]) - 1) * 100
        if smk_ev is not None:
            ev_f = float(smk_ev)
            if ((sp_f <= float(s["smarkets_max_spread"]) and ev_f < veto_thr)
                    or (sp_f <= 0.08 and ev_f < -5.0)):
                return _shadow("smarkets_veto", smarkets_ev=ev_f)

    # Filtre steam : si l'historique Pinnacle montre l'absence de mouvement vers
    # notre selection (pin_move < steam_min), ou une chute immediate au refresh,
    # on passe en shadow pour eviter le Winner's Curse sur cote Pinnacle isolee.
    # Exception : en explore, un probe (book/segment sans historique, couple
    # book/sport non negatif) part quand meme a mise reduite SANS steam : sans
    # ca le filtre steam tuait tous les probes ANJ (Pinnacle souvent immobile
    # sur 10-20 min, ex. hockey) et la policy n'apprenait jamais leurs CLV.
    force_probe = False
    if steam_min > 0:
        if pm is not None and float(pm) < steam_min:
            if probe_eligible:
                force_probe = True
            else:
                return _shadow("no_steam", pin_move=float(pm))
        steam_max = float(s["steam_max_move"])
        if steam_max > 0 and pm is not None and float(pm) > steam_max:
            return _shadow("steam_spike", pin_move=float(pm))
        if pm is None and pm_now is not None and float(pm_now) < -0.5:
            return _shadow("drop_now", pin_move_now=float(pm_now))
        # Consensus cross-books : sans historique Pinnacle (pm is None), si >= 2 autres
        # books affichent deja une cote >= a la notre, Pinnacle est probablement isole.
        others = r.get("others")
        if pm is None and isinstance(others, dict) and len(others) >= 2 and r.get("odd"):
            med_other = statistics.median(float(v) for v in others.values())
            if float(r["odd"]) <= med_other:
                return _shadow("consensus_against", others_med=med_other)

    is_steam = pm is not None and steam_min > 0 and float(pm) >= steam_min
    t_st = table.get("seg_steam", {}).get(k) if is_steam else None
    steam_min_n = int(s["steam_min_n"])
    # En regime steam : priorite aux stats steam si n >= steam_min_n ; sinon
    # repli sur la table globale si le segment y est deja etabli et positif.
    if is_steam and t_st and t_st["n"] >= steam_min_n:
        t = t_st
        min_n = steam_min_n
        regime = "steam"
    elif is_steam and t_st and (not t_glob or t_glob["n"] < int(s["policy_min_n"])):
        t = t_st
        min_n = steam_min_n
        regime = "steam"
    else:
        t = t_glob
        min_n = int(s["policy_min_n"])
        regime = "all"

    info = {
        "key": k, "mode": mode, "regime": regime,
        "n": t["n"] if t else 0,
        "mean": t["mean"] if t else None,
        "post": t["post"] if t else None,
        "post_se": t["post_se"] if t else None,
        "book_n": bs["n"],
        "pin_move": float(pm) if pm is not None else None,
    }
    if t and t["n"] >= min_n:
        if _passes_thr(t):
            if force_probe:
                return "probe", info
            return "live", info
        if force_explore_book:
            return "probe", info
        info["reason"] = "clv_neg"
        return "shadow", info
    if mode == "explore" and probe_eligible:
        return "probe", info
    if t and _passes_thr(t):
        if mode == "explore":
            return "probe", info
        info["reason"] = "policy_strict"
        return "shadow", info
    info["reason"] = "clv_neg"
    return "shadow", info


def stake_for(decision, info, p, odd, bankroll, nominal_ev, compute_stake, min_stake=1.0,
              probe_mult=0.25, probe_min_stake=None):
    """Mise selon la decision. Kelly 1/4 sur le CLV ATTENDU (pas l'EV nominal),
    borne par l'EV nominal ; plancher = mise minimale. 0 si shadow."""
    if decision == "shadow":
        return 0.0
    post = info.get("post")
    edge = (max(post, 0.0) / 100.0) if post is not None else 0.0
    edge = min(edge, max(nominal_ev, 0.0) / 100.0)      # nominal_ev en %
    base = compute_stake(p, odd, bankroll, ev_cap=edge) if edge > 0 else 0.0
    st = max(base, min_stake)
    if decision == "probe":
        p_floor = min_stake if probe_min_stake is None else min(float(probe_min_stake), float(min_stake))
        st = max(p_floor, round(st * probe_mult * 2) / 2)
        st = min(st, float(min_stake))
    return round(st, 1)


class Cache:
    """Table recalculee depuis la base au plus toutes les TTL_S secondes."""
    def __init__(self, loader, steam_getter=None):
        self.loader, self.steam_getter = loader, steam_getter
        self.table, self.ts = None, 0

    def get(self, force=False):
        if force or self.table is None or time.time() - self.ts > TTL_S:
            try:
                sm = self.steam_getter() if self.steam_getter else None
                self.table = build_table(self.loader(), steam_min_move=sm)
                self.ts = time.time()
            except Exception:
                if self.table is None:
                    self.table = {"seg": {}, "book": {}, "book_sport": {},
                                  "seg_steam": {}, "book_sport_steam": {},
                                  "tau": 1.0, "prior_min_n": 100,
                                  "bs_prior_min_n": 40, "steam_min_move": 0.5}
        return self.table
