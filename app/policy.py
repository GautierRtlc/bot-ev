"""Politique de selection par segment, fondee sur le CLV observe.

Pourquoi : sur 1 010 alertes (17 j), le CLV moyen est de -1.7 % (+- 0.4) : l'EV
nominal calcule contre Pinnacle ne predit pas le CLV. Parier chaque alerte avec
une mise proportionnelle a l'EV nominal est donc perdant. Ici on estime, par
segment (book x sport x marche x ligne alternative), le CLV REEL attendu avec un
shrinkage bayesien empirique, et on ne mise que ou il est positif.

Trois decisions par alerte :
  live   -> alerte envoyee, mise = Kelly 1/4 sur le CLV attendu (plancher = mise mini)
  probe  -> segment sans donnees ET book sans historique : alerte a mise reduite
            (c'est la seule facon d'apprendre sur les books francais)
  shadow -> alerte NON envoyee mais journalisee : le CLV continue d'etre mesure
            (la politique peut donc changer d'avis quand les donnees changent)

Pur Python (pas de pandas) : tourne dans l'image du bot telle quelle.
"""
import math
import statistics
import time

DEFAULTS = {
    "policy_mode": "explore",   # off | strict | explore
    "policy_thr": 0.3,          # CLV attendu minimal (%) pour passer en live
    "policy_min_n": 30,         # en dessous : segment 'sans donnees'
    "probe_mult": 0.25,         # multiplicateur de mise des probes
    "policy_tau": 1.0,          # ecart-type (%) du vrai CLV entre segments
    "prior_min_n": 100,         # obs minimales pour utiliser la moyenne du BOOK comme prior
}
TTL_S = 3600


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


def build_table(rows, tau=None, prior_min_n=None):
    """rows : dicts avec book, sport, choice, alt_line, clv (en %). Retourne
    {'seg': {key: {n, mean, post, post_se, prior}}, 'book': {book: {n, mean}}, 'mu0': ...}."""
    tau = DEFAULTS["policy_tau"] if tau is None else tau
    prior_min_n = DEFAULTS["prior_min_n"] if prior_min_n is None else prior_min_n
    seg, book = {}, {}
    for r in rows:
        clv = r.get("clv")
        if clv is None:
            continue
        seg.setdefault(seg_key(r), []).append(float(clv))
        book.setdefault(r.get("book") or "?", []).append(float(clv))
    allv = [v for xs in seg.values() for v in xs]
    pooled_var = statistics.pvariance(allv) if len(allv) > 2 else 25.0
    pooled_var = max(pooled_var, 1.0)
    book_stat = {b: {"n": len(xs), "mean": sum(xs) / len(xs)} for b, xs in book.items()}
    out = {}
    for k, xs in seg.items():
        n = len(xs)
        m = sum(xs) / n
        # variance du segment, regularisee vers la variance poolee (petits n)
        v = statistics.variance(xs) if n > 2 else pooled_var
        v = (v * (n - 1) + pooled_var * 3) / (n - 1 + 3) if n > 1 else pooled_var
        se2 = v / n
        bs = book_stat[k[0]]
        prior = bs["mean"] if bs["n"] >= prior_min_n else 0.0
        t2 = tau * tau
        w = 1 / se2 + 1 / t2
        out[k] = {"n": n, "mean": m, "post": (m / se2 + prior / t2) / w,
                  "post_se": math.sqrt(1 / w), "prior": prior}
    return {"seg": out, "book": book_stat, "tau": tau, "prior_min_n": prior_min_n}


def decide(table, r, settings=None):
    """Retourne (decision, info). decision in {'live','probe','shadow'}."""
    s = dict(DEFAULTS)
    for k, v in (settings or {}).items():
        if k in s and v not in (None, ""):
            try:
                s[k] = type(DEFAULTS[k])(float(v)) if not isinstance(DEFAULTS[k], str) else str(v)
            except (TypeError, ValueError):
                pass
    mode = s["policy_mode"]
    k = seg_key(r)
    if mode == "off":
        return "live", {"key": k, "mode": mode}
    t = table.get("seg", {}).get(k)
    bs = table.get("book", {}).get(k[0], {"n": 0, "mean": 0.0})
    book_known = bs["n"] >= table.get("prior_min_n", DEFAULTS["prior_min_n"])
    info = {"key": k, "mode": mode, "n": t["n"] if t else 0,
            "mean": t["mean"] if t else None, "post": t["post"] if t else None,
            "post_se": t["post_se"] if t else None, "book_n": bs["n"]}
    if t and t["n"] >= int(s["policy_min_n"]):
        return ("live" if t["post"] >= s["policy_thr"] else "shadow"), info
    # segment sans donnees suffisantes
    if mode == "explore" and not book_known:
        return "probe", info             # book jamais evalue : on apprend, mise reduite
    if t and t["post"] >= s["policy_thr"]:
        return ("probe" if mode == "explore" else "shadow"), info
    return "shadow", info


def stake_for(decision, info, p, odd, bankroll, nominal_ev, compute_stake, min_stake=1.0,
              probe_mult=0.25):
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
        st = max(min_stake, round(st * probe_mult * 2) / 2)
    return round(st, 1)


class Cache:
    """Table recalculee depuis la base au plus toutes les TTL_S secondes."""
    def __init__(self, loader):
        self.loader, self.table, self.ts = loader, None, 0

    def get(self, force=False):
        if force or self.table is None or time.time() - self.ts > TTL_S:
            try:
                self.table = build_table(self.loader())
                self.ts = time.time()
            except Exception:
                if self.table is None:
                    self.table = {"seg": {}, "book": {}, "tau": 1.0, "prior_min_n": 100}
        return self.table
