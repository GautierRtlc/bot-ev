"""
Moteur autonome SANS COTEUR : polling direct des books + comparaison Pinnacle.

Boucle principale (par cycle, ~60-90 s) :
  1. snapshot de chaque book migre (Winamax, PMU) pour chaque sport actif
  2. matching book <-> Pinnacle (nom + horaire), probas Shin en memoire
  3. EV par selection sur les COTES REELLES ; alerte si >= min_ev (dedup match/book)
  4. Pinnacle rafraichi toutes les PIN_REFRESH_S (2 min)

Tout ce qui est alerte ici a ete LU CHEZ LE BOOK dans le cycle courant.
"""

import logging
import random
import threading
import re
import time
from datetime import datetime, timezone

import books
import scanner

log = logging.getLogger("engine")

PIN_REFRESH_S = 120        # probas Pinnacle max 2 min d'age (reactivite)
MATCH_START_MARGIN = 600   # jamais de matchs commencant dans < 10 min (2700 tennis)
ANJ_BOOKS = ("Winamax", "PMU", "Betclic", "Unibet")   # books ANJ (hors offshore Mystake)
PIN_MOVE_MIN_AGE_S = 600   # [multi-book] reference du mouvement Pinnacle : instantane vieux de 10-20 min
PROBE_MAX_PER_DAY = 400    # [probe-anj] garde-fou de volume (lignes probe_log / jour UTC)
BOOKS_ACTIVE = ("Winamax", "PMU", "Betclic", "Unibet", "Mystake")   # 5 books en lecture directe
MAX_PLAUSIBLE_EV = 25.0    # coupe-circuit : EV > 25% est toujours une anomalie (inversion/marche)
BOOK_SILENT_S = 900        # book muet depuis 15 min -> message de sante a l'utilisateur
# Totals JEUX tennis : le flux de ligue ne publie que le total SETS (2.5). Les
# lignes de jeux (19.5 -> 21.5) n'existent que sur /markets/related/straight,
# donc match par match. Cache court + plafond par cycle : on ne martele pas
# Pinnacle pour des lignes qui bougent lentement.
TENNIS_OU_TTL_S = 90
TENNIS_OU_MAX_PER_CYCLE = 30
TENNIS_OU_TTL_FAR_S = 300          # matchs lointains : lignes lentes, cache plus long
TENNIS_OU_FAR_MAX_PER_CYCLE = 6    # et budget reduit par cycle


def _choice_fam(choice):
    """Famille de marche d'une selection : 'main' / 'ou' / 'ah."""
    s = str(choice)
    if s.startswith("ou"):
        return "ou"
    if s.startswith("ah"):
        return "ah"
    return "main"



_CHOICE_RE = re.compile(r"^(ou|ah)(-?\d+(?:\.\d+)?)(over|under|home|away)$")


def pin_flat(pin):
    """{choix: proba sans marge Pinnacle} pour toutes les selections comparables d'un match."""
    out = {c: p for c, p in (pin.get("probs") or {}).items() if p}
    for pts, pl in (pin.get("ou") or {}).items():
        for side in ("over", "under"):
            if pl.get(f"p_{side}"):
                out[f"ou{pts}{side}"] = pl[f"p_{side}"]
    for h, pl in (pin.get("ah") or {}).items():
        for side in ("home", "away"):
            if pl.get(f"p_{side}"):
                out[f"ah{h}{side}"] = pl[f"p_{side}"]
    return out


def pick_alerts(g_cands, multi_book=True):
    """[multi-book] Candidats a alerter pour un groupe de pari : le meilleur book, plus (si
    multi_book) le meilleur book ANJ s'il est different (ex. Mystake meilleur). -> [(cand, suffix)]"""
    best = max(g_cands, key=lambda c: c["ev"])
    picks = [(best, "")]
    if multi_book and best["book"] not in ANJ_BOOKS:
        anj = [c for c in g_cands if c["book"] in ANJ_BOOKS]
        if anj:
            picks.append((max(anj, key=lambda c: c["ev"]), "|anj"))
    return picks


def choice_odd(markets, choice):
    """Cote d'un book (dict e['markets']) pour un choix canonique, ou None."""
    try:
        m = _CHOICE_RE.match(choice)
        if m:
            row = (markets.get(m.group(1)) or {}).get(float(m.group(2)))
            return (row or {}).get(m.group(3))
        return (markets.get("main") or {}).get(choice)
    except Exception:
        return None


class Engine:
    def __init__(self, on_value, get_settings, on_system=None):
        self.on_value = on_value
        self.get_settings = get_settings
        # messages systeme (sante des books) ; optionnel : signature f(str) -> None
        self.on_system = on_system
        self.pin_games = []          # probas Shin tous sports actifs
        self.pin_loaded_at = 0
        self.alerted = set()         # 'book:matchkey' -> 1 alerte par match et par book
        # ckey -> ts de fin : alertes annulees a l'envoi (value disparue) qu'on
        # ne veut pas re-tenter tout de suite (voir release())
        self._cooldown = {}
        # persistance du dedup (survit aux redemarrages via la table alerted_matches)
        try:
            import db as _db
            with _db.conn() as c:
                for row in c.execute("SELECT key FROM alerted_matches"):
                    self.alerted.add(row["key"])
        except Exception:
            pass
        self.running = False
        self.last_cycle = None       # watchdog
        self._pin_empty_since = None  # 1ere fois ou Pinnacle n'a renvoye aucun match
        self._pin_alerted = False     # message systeme "Pinnacle muet" deja envoye
        # sante des lecteurs : echec de lecture prolonge par book (BookUnavailable)
        self._fail_since = {}        # book -> ts du premier echec de la serie en cours
        self._health_alerted = set() # books signales muets (jusqu'a retablissement)
        # verrou : /scan (thread asyncio) ne doit pas courir en parallele de la
        # boucle moteur (courses sur alerted/pin_games, alertes en double)
        self._cycle_lock = threading.Lock()
        self._cycle_started = None   # ts du debut du cycle en cours (detection de blocage)
        # Pool de fetch reutilise a chaque cycle (au lieu d'en recree un :
        # creation de threads couteuse, et bornage des workers en un seul endroit)
        from concurrent.futures import ThreadPoolExecutor
        self._pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="bookfetch")
        # totals JEUX tennis : mid -> (ts lecture, {pts: ligne})
        self._tennis_ou = {}
        self._tennis_ou_fetched = 0
        self._tennis_ou_far_fetched = 0
        self._dd_alerted = False
        self._budget = float("inf")   # budget d'exposition restant (24 h glissantes)
        self._last_snaps = {}         # slug -> {book: snap} du dernier cycle (pour /freebet)
        self._last_snaps_ts = {}      # slug -> ts de mise a jour de _last_snaps
        self._snaps_gen = 0           # incremente a chaque sport mis a jour (invalide le cache freebet)
        self._fb_cache = {"gen": -1, "data": {}}

    # ---------- pinnacle ----------
    def _refresh_pinnacle(self, slugs, tier1=False):
        sport_ids = [(sid, scanner.SPORTS[s]["draw"],
                      scanner.SPORTS[s].get("period", 0)) for s in slugs
                     for sid in scanner.pin_ids(s)]
        try:
            games = scanner.load_pinnacle(sport_ids)
            if tier1:
                games = [g for g in games if scanner.TIER1_RE.search(g.get("league", ""))]
            self.pin_loaded_at = time.time()
            if games:
                if self._pin_empty_since:
                    log.info("pinnacle de retour : %d matchs apres %.0f s sans donnee",
                             len(games), time.time() - self._pin_empty_since)
                    self._pin_empty_since = None
                    self._pin_alerted = False
                    if self.on_system:
                        try:
                            self.on_system(f"✅ Pinnacle de retour ({len(games)} matchs).")
                        except Exception:
                            pass
                self.pin_games = games
                self._pin_hist_update(games)
                scanner.LAST_COUNTS["pin"] = len(games)
            else:
                # Ne PAS ecraser le dernier jeu valide : un refresh vide (cle
                # guest rate-limitee / CDN en echec) laissait pin_games vide,
                # et _run_cycle retournait sans heartbeat : le watchdog annoncait
                # alors "moteur silencieux" alors que le thread tournait.
                if self._pin_empty_since is None:
                    self._pin_empty_since = time.time()
                    log.warning("pinnacle: 0 match renvoye : on conserve le dernier jeu "
                                "(%d matchs)", len(self.pin_games))
                if (self.on_system and time.time() - self._pin_empty_since > BOOK_SILENT_S
                        and not getattr(self, "_pin_alerted", False)):
                    self._pin_alerted = True
                    try:
                        self.on_system("⚠️ <b>Pinnacle muet</b> : aucune cote chargee depuis "
                                       "15 min. Dernier jeu conserve ; aucune nouvelle "
                                       "alerte tant que la source ne revient pas.")
                    except Exception:
                        pass
        except Exception:
            log.exception("refresh pinnacle")

    def _pin_hist_update(self, games):
        """[multi-book] Garde deux instantanes des probas Pinnacle (~10 min d'ecart au moins) pour
        calculer le mouvement recent d'une selection. Memoire : une proba par selection."""
        try:
            now = time.time()
            cur = getattr(self, "_pin_hist_cur", None)
            if cur is None or now - cur[0] >= PIN_MOVE_MIN_AGE_S:
                self._pin_hist_old = cur
                self._pin_hist_cur = (now, {g["id"]: pin_flat(g) for g in games if g.get("id") is not None})
        except Exception:
            log.exception("pin hist")

    def _pin_ref_prob(self, pin, choice):
        """Proba Pinnacle de reference (~10-20 min avant) pour calculer le mouvement
        sur la cote fraiche apres relecture (None si indisponible)."""
        try:
            ref = getattr(self, "_pin_hist_old", None) or getattr(self, "_pin_hist_cur", None)
            if not ref or ref[0] >= time.time() - 60:
                return None
            return ref[1].get(pin.get("id"), {}).get(choice) or None
        except Exception:
            return None

    def _pin_move(self, pin, choice, p_now):
        """Variation relative (%) de la proba Pinnacle de la selection depuis l'instantane de
        reference (None si inconnu). > 0 : Pinnacle a releve la selection."""
        try:
            p0 = self._pin_ref_prob(pin, choice)
            return None if not p0 else round((p_now / p0 - 1) * 100, 3)
        except Exception:
            return None

    def _others(self, odds_by_match, mkey, book, choice):
        """Cotes de la MEME selection chez les autres books lus ce cycle."""
        out = {}
        for b, mk in (odds_by_match.get(mkey) or {}).items():
            if b == book:
                continue
            o = choice_odd(mk, choice)
            if o:
                out[b] = o
        return out

    def _heartbeat(self, reason):
        """Battement de coeur sur un cycle volontairement courtcircuite.
        Sans ca le watchdog croit le moteur mort alors qu'il tourne (paused,
        stop drawdown, ou Pinnacle vide)."""
        self.last_cycle = datetime.now(timezone.utc)
        log.info("cycle saute | %s | pinnacle=%d matchs", reason, len(self.pin_games))

    # ---------- cycle ----------
    def cycle(self):
        """Un cycle a la fois (verrou non bloquant) : un /scan manuel pendant que
        la boucle moteur tourne est ignore plutot que de courir en parallele."""
        if not self._cycle_lock.acquire(blocking=False):
            log.info("cycle demande alors qu'un cycle tourne deja : ignore")
            return False
        self._cycle_started = time.time()
        try:
            self._run_cycle()
            return True
        finally:
            self._cycle_started = None
            try:
                self._cycle_lock.release()
            except RuntimeError:
                # verrou libere de force par le watchdog : ce cycle a ete
                # abandonne, la boucle doit continuer quand meme
                log.warning("verrou de cycle deja libere (cycle abandonne)")

    def cycle_age(self):
        """Age du cycle en cours en secondes, None si aucun cycle ne tourne."""
        started = self._cycle_started
        return None if started is None else time.time() - started

    def force_unlock(self):
        """Debloque un cycle fige. Vecu le 13/11 : un cycle bloque (appel sans
        reponse) gardait le verrou, le bot repondait encore a Telegram mais ne
        scannait plus jamais. On libere le verrou pour que la boucle reparte ;
        le cycle abandonne finira par mourir tout seul."""
        age = self.cycle_age()
        if age is None:
            return None
        try:
            self._cycle_lock.release()
        except RuntimeError:
            return None
        log.error("cycle fige depuis %.0f s : verrou libere de force", age)
        return age

    def _update_health(self, failed_books):
        """Sante des lecteurs : un book en echec de lecture prolonge (cache
        perime, voir books.STALE_CACHE_MAX) est signale une fois via on_system,
        puis son retour est annonce."""
        now = time.time()
        for b in BOOKS_ACTIVE:
            if b in failed_books:
                self._fail_since.setdefault(b, now)
                if (now - self._fail_since[b] >= BOOK_SILENT_S
                        and b not in self._health_alerted):
                    self._health_alerted.add(b)
                    log.warning("book %s muet depuis %d s : alertes suspendues",
                                b, int(now - self._fail_since[b]))
                    if self.on_system:
                        try:
                            self.on_system(
                                f"⚠️ <b>{b}</b> muet depuis plus de "
                                f"{int(BOOK_SILENT_S / 60)} min : lecture impossible, "
                                f"les alertes de ce book sont suspendues.")
                        except Exception:
                            pass
            else:
                self._fail_since.pop(b, None)
                if b in self._health_alerted:
                    self._health_alerted.discard(b)
                    log.info("book %s de retour", b)
                    if self.on_system:
                        try:
                            self.on_system(f"✅ <b>{b}</b> de retour.")
                        except Exception:
                            pass

    def _run_cycle(self):
        t0 = time.time()
        self._cycle_alerts = 0
        if self._cooldown:
            now_cd = time.time()
            for k in [k for k, until in self._cooldown.items() if until <= now_cd]:
                self._cooldown.pop(k, None)
        s = self.get_settings()
        if s.get("paused") == "1":
            self._heartbeat("pause")
            return
        slugs = [x.strip() for x in s.get("sports", "foot").split(",")
                 if x.strip() in scanner.SPORTS]
        min_ev = float(s.get("min_ev", 1.0))
        # Kelly sur le capital REELLEMENT disponible : les mises ouvertes sont
        # deja engagees (sinon les jours charges surmisent).
        import db as _db0
        bankroll = max(0.0, float(s.get("bankroll", 1000)) - _db0.open_exposure())
        max_odds = float(s.get("max_odds", 12))
        max_ev = float(s.get("max_ev", 5.0))
        min_liq = float(s.get("min_liquidity", 0))
        ou_enabled = s.get("ou_enabled", "0") == "1"
        tier1 = s.get("tier1") == "1"
        horizon = time.time() + float(s.get("hours", 48)) * 3600

        # --- gestion du risque : stop drawdown + budget d'exposition journalier ---
        dd_stop = float(s.get("dd_stop_pct", 25) or 0)
        if dd_stop > 0:
            dd = _db0.drawdown_pct()
            if dd >= dd_stop:
                if not self._dd_alerted and self.on_system:
                    self._dd_alerted = True
                    try:
                        self.on_system(f"🛑 <b>Stop drawdown</b> : -{dd:.0f}% depuis le pic "
                                       f"(seuil {dd_stop:.0f}%). Alertes suspendues ; "
                                       f"<code>/set dd_stop_pct 0</code> pour lever.")
                    except Exception:
                        pass
                self._heartbeat("stop drawdown")
                return
            self._dd_alerted = False
        daily_pct = float(s.get("max_daily_pct", 10) or 0)
        self._budget = (max(0.0, float(s.get("bankroll", 1000)) * daily_pct / 100
                            - _db0.exposure_since(time.time() - 86400))
                        if daily_pct > 0 else float("inf"))

        if time.time() - self.pin_loaded_at > PIN_REFRESH_S:
            self._refresh_pinnacle(slugs, tier1=tier1)
        if not self.pin_games:
            self._heartbeat("pinnacle vide")
            return

        now = time.time()
        self._tennis_ou_fetched = 0
        self._tennis_ou_far_fetched = 0
        self._probe_refresh_budget = 3
        # Lecture en parallele de tous les (book, slug) pour une reactivite maximale

        def _fetch_one(b, sl):
            try:
                return b, sl, books.read_book(b, sl), None
            except Exception:
                log.exception("lecture %s %s", b, sl)
                return b, sl, {}, "fail"

        snaps_by_slug = {sl: {} for sl in slugs}
        failed_books = set()

        def _process_slug(slug):
            margin = 2700 if slug == "tennis" else MATCH_START_MARGIN
            snaps = snaps_by_slug.get(slug, {})

            # Regroupement par match canonique : 1 SEULE alerte par match,
            # retention du MEILLEUR book uniquement (pas de doublon de bookmaker)
            import db as _db
            candidates_by_match = {}
            odds_by_match = {}      # [multi-book] mkey -> {book: markets} (cotes de tous les books)
            probe_items = []

            for book, snap in snaps.items():
                league_re = scanner.SPORTS[slug].get("league_re")
                for e_key, e in snap.items():
                    ts = e.get("start_ts")
                    if ts and not (now + margin <= ts <= horizon):
                        continue
                    pool_pin = ([g for g in self.pin_games if league_re.search(g.get("league", ""))]
                                if league_re else self.pin_games)
                    pin, score = scanner.match_pinnacle(
                        pool_pin, scanner.SPORTS[slug]["pin_id"],
                        e["home"], e["away"], ts,
                        unique=ts is None)   # ts None -> matching nom seul, candidat unique exige
                    if not pin:
                        continue
                    if tier1:
                        if not scanner.TIER1_RE.search(pin.get("league", "")):
                            continue
                    # books sans horaire (Betclic/Unibet) : filtre via l'horaire Pinnacle
                    if not ts:
                        pin_ts = scanner.parse_pin_start(pin.get("start"))
                        if not pin_ts or not (now + margin <= pin_ts <= horizon):
                            continue
                        e["start_ts"] = pin_ts   # propage dans le snap (freebet converter)

                    # Totals JEUX tennis : lignes invisibles dans le flux de
                    # ligue -> lecture par match du seul match concerne.
                    if slug == "tennis":
                        self._enrich_tennis_totals(pin, e["markets"].get("ou") or {})

                    # Cle canonique du match (Pinnacle) : identique pour tous les books
                    mkey = f"{pin['nhome']}|{pin['naway']}|{pin.get('start', '')[:16]}"
                    e["_mkey"] = mkey
                    cands = self._find_candidates(slug, book, e, pin, min_ev, bankroll,
                                                  max_odds, mkey,
                                                  max_ev=max_ev, ou_enabled=ou_enabled,
                                                  min_liq=min_liq)
                    if cands:
                        candidates_by_match.setdefault(mkey, []).extend(cands)
                    odds_by_match.setdefault(mkey, {})[book] = e["markets"]
                    probe_items.append((slug, book, e, pin, mkey))

            # [probe-anj] journalisation silencieuse, apres lecture de TOUS les books du sport
            # (pour joindre les cotes des autres books a chaque ligne)
            self._odds_by_match = odds_by_match
            for (sl_, bk_, e_, pin_, mk_) in probe_items:
                self._probe_anj(sl_, bk_, e_, pin_, mk_, s, min_ev, max_odds, ou_enabled)

            # Traitement des candidats par match :
            # - Regle : "On ne fait pas le meme pari chez deux books differents"
            #   Pour chaque choix / selection (ex: 1, 0, 2, ou2.5over), on retient UNIQUEMENT
            #   le meilleur bookmaker (aucun doublon de pari across books).
            # - Des choix differents sur le meme match (ex: 1N2 et Over/Under) peuvent etre
            #   emis meme s'ils sont chez le meme bookmaker.
            for mkey, cands in candidates_by_match.items():
                # Regroupement anti-bruit : les lignes O/U adjacentes d'un meme
                # cote (166.5, 167.5, 168.5) sont quasi le meme pari -> UNE alerte
                # (meilleure ligne EV) au lieu de 3 alertes quasi identiques.
                # Le dedup suit le groupe (mkey|c:ouover), le pari garde sa ligne exacte.
                by_group = {}
                for cand in cands:
                    by_group.setdefault(scanner.choice_group(cand["choice"]), []).append(cand)

                for gkey, g_cands in by_group.items():
                    ckey = f"{mkey}|c:{gkey}"
                    picks = pick_alerts(g_cands, s.get("multi_book", "1") == "1")
                    ready = []
                    for cand, suffix in picks:
                        ck = ckey + suffix
                        if ck in self.alerted or self._cooldown.get(ck, 0) > time.time():
                            continue
                        if _db.has_bet_for_match(cand["pin"]["home"], cand["pin"]["away"],
                                                 choice=cand["choice"],
                                                 start_iso=cand["pin"].get("start"),
                                                 book=(cand["book"] if suffix else None)):
                            continue
                        ready.append((cand, suffix))
                    split = len(ready)          # la mise Kelly est PARTAGEE entre les alertes d'une meme issue
                    for cand, suffix in ready:
                        # la mise PLEINE part dans le payload (le bot la divise UNE seule fois,
                        # qu'il recalcule la mise via la politique ou non) ; le budget d'exposition
                        # ne compte que la PART reellement engagee
                        share = scanner.split_stake(cand["stake"], split)
                        if share > self._budget:
                            continue      # budget d'exposition 24 h epuise
                        self._budget -= share
                        extra = {"others": self._others(odds_by_match, mkey, cand["book"], cand["choice"]),
                                 "pin_move": self._pin_move(cand["pin"], cand["choice"], cand["p"]),
                                 "pin_ref_p": self._pin_ref_prob(cand["pin"], cand["choice"]),
                                 "p_scan": cand["p"],
                                 "split": split}
                        self._emit(cand["slug"], cand["book"], cand["e"], cand["pin"],
                                   mkey, cand["market_label"], cand["sel"], cand["choice"],
                                   cand["odd"], cand["p"], cand["ev"], cand["stake"],
                                   pin_odd=cand["pin_odd"], gkey=gkey,
                                   alt_line=cand.get("alt_line"),
                                   pin_limit=cand.get("pin_limit"),
                                   suffix=suffix, extra=extra)

            # snapshots conserves pour le convertisseur freebet (/freebet)
            # et pour la cote book a la cloture (relecture sans reseau)
            self._last_snaps[slug] = snaps
            self._last_snaps_ts[slug] = time.time()
            self._snaps_gen = getattr(self, "_snaps_gen", 0) + 1

        # Traitement par sport des que ses lectures sont toutes terminees :
        # une alerte n'attend plus les books/sports les plus lents du cycle.
        from concurrent.futures import FIRST_COMPLETED, wait
        futs = {self._pool.submit(_fetch_one, b, sl): (sl, b)
                for sl in slugs for b in BOOKS_ACTIVE}
        remaining = {sl: len(BOOKS_ACTIVE) for sl in slugs}
        pending = set(futs)
        while pending:
            done, pending = wait(pending, return_when=FIRST_COMPLETED)
            for f in done:
                sl, b = futs[f]
                try:
                    _, _, snap, fail = f.result()
                except Exception:
                    log.exception("lecture %s %s", b, sl)
                    snap, fail = {}, "fail"
                snaps_by_slug[sl][b] = snap
                if fail:
                    failed_books.add(b)
                remaining[sl] -= 1
                if remaining[sl] == 0:
                    try:
                        _process_slug(sl)
                    except Exception:
                        log.exception("traitement %s", sl)
        self._update_health(failed_books)
        self.last_cycle = datetime.now(timezone.utc)
        # battement de coeur : prouve depuis bot.log que la boucle avance, avec
        # la duree du cycle (une duree qui explose annonce un blocage) et le
        # nombre d'alertes emises (les annulations sont dans alert_skipped)
        log.info("cycle ok | %.0fs | pinnacle=%d matchs | candidats=%d",
                 time.time() - t0, len(self.pin_games), self._cycle_alerts)

    def _probe_anj(self, slug, book, e, pin, mkey, s, min_ev, max_odds, ou_enabled):
        """[probe-anj] Journalise (sans envoyer) les candidats des books ANJ dont l'EV est
        entre probe_min_ev et min_ev : permet de mesurer leur CLV et de savoir si ces books
        ont un edge, sans toucher aux alertes. Meilleure ligne par groupe de pari, une fois."""
        try:
            probe_min = float(s.get("probe_min_ev", 0) or 0)
            books_ = {x.strip() for x in str(s.get("probe_books", "")).split(",") if x.strip()}
            if probe_min <= 0 or book not in books_:
                return
            cands = self._find_candidates(slug, book, e, pin, probe_min, 1000.0, max_odds, mkey,
                                          max_ev=0.0, ou_enabled=ou_enabled, min_liq=0.0)
            groups = {}
            for c in cands:
                # NB : on garde AUSSI les candidats >= min_ev. Le flux d'alertes ne retient que le
                # MEILLEUR book par pari (Mystake gagne presque toujours) : un candidat ANJ a
                # 2.5 % est donc ecarte si Mystake affiche 4 %. Sans les journaliser ici, on ne
                # saurait jamais combien d'alertes ANJ sont ainsi masquees.
                g = scanner.choice_group(c["choice"])
                if g not in groups or c["ev"] > groups[g]["ev"]:
                    groups[g] = c
            import db as _db
            day = time.strftime("%Y%m%d", time.gmtime())
            if getattr(self, "_probe_day", (None, 0))[0] != day:
                self._probe_day = (day, 0)
            for g, c in groups.items():
                if self._probe_day[1] >= PROBE_MAX_PER_DAY:
                    return
                ckey = f"{mkey}|c:{g}|{book}"
                seen = getattr(self, "_probe_seen", None)
                if seen is None:
                    seen = self._probe_seen = set()
                if ckey in seen:
                    continue
                seen.add(ckey)
                p_val, ev_val, pin_odd_val = c["p"], c["ev"], c["pin_odd"]
                snap_ts = pin.get("pin_snap_ts")
                if snap_ts:
                    pin_age_s = round(max(0.0, time.time() - snap_ts), 1)
                elif getattr(self, "pin_loaded_at", 0):
                    pin_age_s = round(max(0.0, time.time() - self.pin_loaded_at), 1)
                else:
                    pin_age_s = None
                if (ev_val >= 1.5 and getattr(self, "_probe_refresh_budget", 0) > 0
                        and pin.get("id")):
                    self._probe_refresh_budget -= 1
                    try:
                        q = scanner.get_pin_quote(slug, e.get("home", ""), e.get("away", ""),
                                                  e.get("start_ts"), c["choice"], pin_id=pin["id"])
                        if not q:
                            continue
                        q_age = q.get("age")
                        # On ne remplace la photo du scan que par une photo PLUS
                        # FRAICHE : une relecture par match plus vieille que le
                        # scan ne peut pas invalider la value detectee.
                        if q_age is not None and (pin_age_s is None or q_age < pin_age_s):
                            ev_new = (q["p"] * c["odd"] - 1) * 100
                            if ev_new < probe_min:
                                continue
                            p_val, ev_val, pin_odd_val = q["p"], ev_new, q["odd"]
                            pin_age_s = round(float(q_age), 1)
                    except Exception:
                        pass
                r = self._payload(slug, book, e, pin, c["market_label"], c["sel"], c["choice"],
                                  c["odd"], p_val, ev_val, 0.0, pin_odd_val,
                                  c.get("alt_line"), c.get("pin_limit"))
                r["pin_age_s"] = pin_age_s
                r["others"] = self._others(getattr(self, "_odds_by_match", {}), mkey, book, c["choice"])
                r["pin_move"] = self._pin_move(pin, c["choice"], p_val)
                if _db.log_probe(r, ckey):
                    self._probe_day = (day, self._probe_day[1] + 1)
            if len(getattr(self, "_probe_seen", ())) > 20000:
                self._probe_seen.clear()          # borne memoire ; UNIQUE(ckey) en base protege
        except Exception:
            log.exception("probe-anj")

    def _emit(self, slug, book, e, pin, mkey, market_label, sel, choice, odd, p, ev, stake,
              pin_odd=None, gkey=None, alt_line=None, pin_limit=None, suffix="", extra=None):
        # dedup par GROUPE de pari (cote over/under entier), pas par ligne exacte :
        # la meilleure ligne peut bouger entre deux cycles sans re-alerte
        ckey = f"{mkey}|c:{gkey or scanner.choice_group(choice)}{suffix}"
        self.alerted.add(ckey)
        self._cycle_alerts = getattr(self, "_cycle_alerts", 0) + 1
        try:
            import db as _db
            with _db.conn() as c:
                c.execute("INSERT OR IGNORE INTO alerted_matches(key, ts) VALUES (?, ?)",
                          (ckey, int(time.time())))
        except Exception:
            pass
        payload = self._payload(slug, book, e, pin, market_label, sel, choice,
                                odd, p, ev, stake, pin_odd, alt_line, pin_limit)
        # la cle de dedup voyage avec l'alerte : si l'envoi est annule (value
        # disparue a la relecture, cote book perimee), le callback la libere.
        # Sans ca le match reste muet a vie, meme si la value revient.
        payload["ckey"] = ckey
        if extra:
            payload.update(extra)
        self.on_value(payload)

    def release(self, ckey, cooldown=0):
        """Libere une cle de dedup dont l'alerte n'a PAS ete envoyee.

        Appele par le callback quand la relecture d'envoi annule l'alerte : la
        value pourra re-alerter au cycle suivant si elle revient. `cooldown`
        impose une pause (s) avant de re-tenter : la detection lit le scan de
        ligue Pinnacle (cache CDN jusqu'a 15 min) alors que l'annulation vient
        d'une lecture fraiche par match. Sans pause, la meme fausse value etait
        re-detectee et re-annulee a chaque cycle (vecu le 13/11 : Coquimbo
        Unido annule a 17:15 puis 17:17 avec exactement le meme EV)."""
        if not ckey:
            return
        self.alerted.discard(ckey)
        if cooldown:
            self._cooldown[ckey] = time.time() + cooldown
        try:
            import db as _db
            with _db.conn() as c:
                c.execute("DELETE FROM alerted_matches WHERE key=?", (ckey,))
        except Exception:
            log.exception("release dedup")

    def _payload(self, slug, book, e, pin, market_label, sel, choice, odd, p, ev, stake,
                 pin_odd=None, alt_line=None, pin_limit=None):
        """Dict d'alerte complet (format commun au moteur et aux propositions)."""
        return {
            "rencid": 0, "choice": choice, "sport": slug,
            "match": f"{e['home']} vs {e['away']}", "league": pin["league"],
            "market": market_label, "sel": sel,
            "odd": odd, "book": book, "p": p, "fair": 1 / p, "ev": ev,
            "stake": stake, "pin_odd": pin_odd,
            # limite de mise Pinnacle (USD) au moment de l'alerte : proxy de
            # liquidite, affiche pour reperer les cotes peu fiables.
            "pin_limit": pin_limit,
            # ligne O/U / AH differente de la ligne principale Pinnacle : la
            # selection reste valable mais l'utilisateur doit la chercher dans
            # les lignes alternatives du site (le pin affiche est celui de CETTE
            # ligne, pas celui de la ligne principale).
            "alt_line": bool(alt_line),
            "fuzzy": 100, "start": pin["start"], "margin": pin["margin"],
            # tier de la ligue Pinnacle (1 = majeure, 0 = autre) : permet de
            # segmenter le CLV par tier sans re-parser le nom de la ligue.
            "tier": 1 if scanner.TIER1_RE.search(pin.get("league") or "") else 0,
            "suspect": ev > scanner.EV_SUSPECT, "url": e.get("url", ""),
            "pin_url": pin.get("url", ""),
            "pin_id": pin.get("id"),
            "pin_age_s": pin.get("pin_age"),
            "pin_snap_ts": pin.get("pin_snap_ts"),
            "pin_ts": getattr(self, "pin_loaded_at", 0),
            "live_ws": True, "odd_age": 0.0, "latency_s": 0.0,
            "origin": "direct", "confirmed": True,
            "start_ts": e.get("start_ts"),
        }

    def _enrich_tennis_totals(self, pin, book_ou):
        """Complete pin['ou'] avec les totals JEUX, absents du flux de ligue.
        Pinnacle ne publie que le total SETS (2.5) dans /sports/33/markets ;
        les lignes de jeux (19.5 -> 21.5) ne sont visibles que sur
        /matchups/{mid}/markets/related/straight. On lit ce payload UNIQUEMENT
        pour les matchs ou le book affiche une ligne de jeux (>= 15), avec un
        cache court et un plafond par cycle. La ligne comparee reste EXACTE
        (aucune interpolation) ; 'main' vient de isAlternate Pinnacle."""
        if not book_ou:
            return
        wanted = {k for k in book_ou
                  if isinstance(k, (int, float)) and k >= 15}
        if not wanted:
            return
        have = set((pin.get("ou") or {}).keys())
        if wanted <= have:
            return
        mid = pin.get("id")
        if not mid:
            return
        now = time.time()
        far = books._enrich_is_far(scanner.parse_pin_start(pin.get("start")), now)
        hit = self._tennis_ou.get(mid)
        if hit and now - hit[0] < (TENNIS_OU_TTL_FAR_S if far else TENNIS_OU_TTL_S):
            lines = hit[1]
        else:
            if far:
                if self._tennis_ou_far_fetched >= TENNIS_OU_FAR_MAX_PER_CYCLE:
                    return
                self._tennis_ou_far_fetched += 1
            else:
                if self._tennis_ou_fetched >= TENNIS_OU_MAX_PER_CYCLE:
                    return
                self._tennis_ou_fetched += 1
            try:
                markets, _age = scanner.pin_match_related(mid)
            except Exception:
                log.exception("totals jeux tennis %s", mid)
                self._tennis_ou[mid] = (now, {})
                return
            lines = {}
            for m in markets:
                if m.get("type") != "total" or m.get("period") != 0:
                    continue
                pr = {p.get("designation"): p for p in m.get("prices") or []
                      if p.get("designation") in ("over", "under")
                      and p.get("price") is not None}
                if "over" not in pr or "under" not in pr:
                    continue
                pts = pr["over"].get("points")
                if pts is None or (pts * 2) % 2 != 1:   # demi-lignes seulement
                    continue
                try:
                    o = scanner.american_to_decimal(pr["over"]["price"])
                    u = scanner.american_to_decimal(pr["under"]["price"])
                except (TypeError, ValueError):
                    continue
                sh = scanner.devig_shin([1 / o, 1 / u])
                lines[pts] = {"p_over": sh[0], "p_under": sh[1],
                              "odd_over": o, "odd_under": u,
                              "main": not m.get("isAlternate"),
                              "limit": scanner._max_risk_stake(m)}
            self._tennis_ou[mid] = (now, lines)
        if not lines:
            return
        pin.setdefault("ou", {})
        for pts, ln in lines.items():
            pin["ou"].setdefault(pts, ln)
        # Alimente l'historique courant avec les lignes de jeux tennis nouvellement chargees
        # (sans ecraser les valeurs deja memorisees) pour mesurer pin_move aux cycles suivants.
        cur = getattr(self, "_pin_hist_cur", None)
        if cur and mid is not None:
            hist_m = cur[1].setdefault(mid, {})
            for pts, ln in lines.items():
                for side in ("over", "under"):
                    if ln.get(f"p_{side}"):
                        hist_m.setdefault(f"ou{pts}{side}", ln[f"p_{side}"])

    def _find_candidates(self, slug, book, e, pin, min_ev, bankroll, max_odds, mkey,
                         max_ev=0.0, ou_enabled=True, min_liq=0.0):
        candidates = []

        def _liq_ok(limit):
            # plancher de liquidite : on n'ecarte que les limites CONNUES et
            # trop faibles ; une limite absente (API) ne prouve rien.
            return not (min_liq > 0 and limit is not None and limit < min_liq)
        # ---- marche principal ----
        sel_names = {"1": e["home"], "0": "Nul", "2": e["away"]}
        # Une comparaison n'a de sens que si les deux cotes portent sur le MEME
        # nombre d'issues. Pinnacle sert une moneyline a 2 issues pour le rugby
        # et le hand (verifie : c'est un Draw No Bet, nul rembourse) alors que
        # les books publient un 1X2 : comparer les deux fabrique une fausse
        # value. On s'abstient dans ce cas plutot que d'alerter a tort.
        book_main = e["markets"].get("main") or {}
        if ("0" in pin["probs"]) != ("0" in book_main):
            book_main = {}
        market_label = ("Vainqueur / Nul (1N2)" if "0" in book_main
                        else "Vainqueur (moneyline)")
        if "0" in book_main:
            market_label = scanner.SPORTS[slug].get("main_label", market_label)
        for choice, odd in book_main.items():
            if odd > max_odds:
                continue
            p = pin["probs"].get(choice)
            if p is None:
                continue
            ev = (p * odd - 1) * 100
            # Coupe-circuit de securite : EV > 25% est toujours une anomalie de
            # lecture. On loggue UNE fois par fenetre de 10 min (pas a chaque
            # cycle : vecu le 13/11, Balma re-detecte toutes les ~2 min pendant
            # 6 h) et on pose un cooldown pour ne pas re-alerter en boucle la
            # meme anomalie.
            if ev > MAX_PLAUSIBLE_EV:
                ckey = f"{mkey}|c:{scanner.choice_group(choice)}"
                if ckey not in self._cooldown:
                    log.warning("EV %.1f%% suspecte (> %.0f%%) rejetee: %s vs %s (choix %s chez %s)",
                                ev, MAX_PLAUSIBLE_EV, e['home'], e['away'], choice, book)
                self._cooldown[ckey] = time.time() + 600
                continue
            # Plafond d'EV : au-dela de max_ev, l'EV annonce est le plus souvent
            # un artefact (marche mal apparie, cote bougee, ligne differente).
            # Mesure sur 108 alertes : CLV median -8.6% sur la tranche 5-8%.
            # 0 = pas de plafond.
            if max_ev > 0 and ev > max_ev:
                continue
            if ev >= min_ev:
                lim = pin.get("pin_limit")
                if not _liq_ok(lim):
                    continue
                stake = scanner.compute_stake(p, odd, bankroll)
                if stake > 0:
                    candidates.append({
                        "slug": slug, "book": book, "e": e, "pin": pin,
                        "market_label": market_label, "sel": sel_names[choice],
                        "choice": choice, "odd": odd, "p": p, "ev": ev,
                        "stake": stake, "pin_odd": pin["pin_odds"].get(choice),
                        "pin_limit": lim,
                    })

        # ---- over/under (lignes communes book x pinnacle) ----
        book_ou = e["markets"].get("ou") or {}
        pin_ou = pin.get("ou") or {}
        if ou_enabled and book_ou and pin_ou:
            for pts, sides in book_ou.items():
                pl = pin_ou.get(pts)
                if not pl:
                    continue
                for side in ("over", "under"):
                    odd = sides.get(side)
                    if not odd or odd > max_odds:
                        continue
                    p = pl.get(f"p_{side}")
                    if not p:
                        continue
                    ev = (p * odd - 1) * 100
                    if ev > MAX_PLAUSIBLE_EV or ev < min_ev:
                        continue
                    if max_ev > 0 and ev > max_ev:
                        continue
                    lim = pin_ou[pts].get("limit")
                    if not _liq_ok(lim):
                        continue
                    stake = scanner.compute_stake(p, odd, bankroll)
                    if stake > 0:
                        choice = f"ou{pts}{side}"
                        label = (f"Plus de {pts}" if side == "over" else f"Moins de {pts}")
                        candidates.append({
                            "slug": slug, "book": book, "e": e, "pin": pin,
                            "market_label": f"Over/Under {pts}", "sel": label,
                            "choice": choice, "odd": odd, "p": p, "ev": ev,
                            "stake": stake, "pin_odd": pin_ou[pts].get(f"odd_{side}"),
                            "pin_limit": lim,
                            "alt_line": ((not pl["main"]) if "main" in pl else
                                         (pin.get("main_total") is not None
                                          and pts != pin.get("main_total"))),
                        })

        # ---- handicaps asiatiques (demi-lignes, ligne EXACTE chez Pinnacle) ----
        # Winamax + Mystake (AH disponibles sur les pages match Winamax depuis l'enrichissement).
        # Respecte SPORTS[slug]["ah"] (False en tennis : Pinnacle melange sets/jeux vs books).
        book_ah = e["markets"].get("ah") or {}
        pin_ah = pin.get("ah") or {}
        if scanner.SPORTS.get(slug, {}).get("ah", True) and book_ah and pin_ah:
            for hcap, sides in book_ah.items():
                pl = pin_ah.get(hcap)
                if not pl:
                    continue
                for side in ("home", "away"):
                    odd = sides.get(side)
                    if not odd or odd > max_odds:
                        continue
                    p = pl.get(f"p_{side}")
                    if not p:
                        continue
                    ev = (p * odd - 1) * 100
                    if ev > MAX_PLAUSIBLE_EV or ev < min_ev:
                        continue
                    if max_ev > 0 and ev > max_ev:
                        continue
                    lim = pl.get("limit")
                    if not _liq_ok(lim):
                        continue
                    stake = scanner.compute_stake(p, odd, bankroll)
                    if stake > 0:
                        choice = f"ah{hcap}{side}"
                        team = e["home"] if side == "home" else e["away"]
                        sel_h = hcap if side == "home" else -hcap
                        candidates.append({
                            "slug": slug, "book": book, "e": e, "pin": pin,
                            "market_label": f"Handicap asiatique {sel_h:+g}",
                            "sel": f"{team} {sel_h:+g}",
                            "choice": choice, "odd": odd, "p": p, "ev": ev,
                            "stake": stake, "pin_odd": pl.get(f"odd_{side}"),
                            "pin_limit": lim,
                            "alt_line": ((not pl["main"]) if "main" in pl else
                                         (pin.get("main_spread") is not None
                                          and hcap != pin.get("main_spread"))),
                        })
        return candidates

    def best_alternative(self, slug, home, away, start_ts, exclude_choice):
        """Meilleure selection EV+ ENCORE DISPONIBLE sur ce match, pour proposer
        une alternative quand la selection cliquee a deja ete pariee :
          - priorite au meme type de pari (marche principal, Over/Under ou
            handicap asiatique), sinon les autres marches du meme match ;
          - la selection deja pariee (au sens GROUPE : une ligne O/U ou AH
            adjacente du meme cote compte comme le meme pari), les autres paris
            deja pris sur ce match et la selection cliquee sont exclus ; les
            selections reellement differentes restent proposables (plusieurs
            paris sur un meme match autorises) ;
          - meilleur book par EV, comme pour les alertes normales.
        Retourne un payload d'alerte (meme forme que _emit) ou None."""
        import db as _db
        try:
            pin_id = scanner.SPORTS[slug]["pin_id"]
        except KeyError:
            return None
        pin, _score = scanner.match_pinnacle(self.pin_games, pin_id, home, away, start_ts)
        if not pin:
            return None
        s = self.get_settings()
        try:
            min_ev = float(s.get("min_ev", 1.0))
            bankroll = max(0.0, float(s.get("bankroll", 300)) - _db.open_exposure())
            max_odds = float(s.get("max_odds", 12))
            max_ev = float(s.get("max_ev", 5.0))
            min_liq = float(s.get("min_liquidity", 0))
            ou_enabled = s.get("ou_enabled", "0") == "1"
            horizon = time.time() + float(s.get("hours", 48)) * 3600
        except (TypeError, ValueError):
            return None
        now = time.time()
        margin = 2700 if slug == "tennis" else MATCH_START_MARGIN
        mkey = f"{pin['nhome']}|{pin['naway']}|{pin.get('start', '')[:16]}"
        fam = _choice_fam(exclude_choice)
        same, other = [], []
        for book in BOOKS_ACTIVE:
            try:
                snap = books.read_book(book, slug)
            except Exception:
                continue
            for e in snap.values():
                ts = e.get("start_ts")
                if ts and not (now + margin <= ts <= horizon):
                    continue
                pin2, _sc2 = scanner.match_pinnacle(
                    self.pin_games, pin_id, e["home"], e["away"], ts)
                if not pin2:
                    continue
                mkey2 = f"{pin2['nhome']}|{pin2['naway']}|{pin2.get('start', '')[:16]}"
                if mkey2 != mkey:
                    continue
                if not ts:
                    pin_ts = scanner.parse_pin_start(pin2.get("start"))
                    if not pin_ts or not (now + margin <= pin_ts <= horizon):
                        continue
                for cand in self._find_candidates(slug, book, e, pin2, min_ev,
                                                   bankroll, max_odds, mkey,
                                                   max_ev=max_ev, ou_enabled=ou_enabled,
                                                   min_liq=min_liq):
                    # exclusion par GROUPE : apres un pari sur ou166.5over, une
                    # ligne adjacente du meme cote (ou167.5over) n'est pas une
                    # vraie alternative (quasi le meme pari)
                    if scanner.choice_group(cand["choice"]) == scanner.choice_group(exclude_choice):
                        continue
                    if _db.has_bet_for_match(pin["home"], pin["away"],
                                             choice=cand["choice"],
                                             start_iso=pin.get("start")):
                        continue
                    cand_fam = _choice_fam(cand["choice"])
                    (same if cand_fam == fam else other).append(cand)
        pool = same or other
        if not pool:
            return None
        best = max(pool, key=lambda c: c["ev"])
        return self._payload(best["slug"], best["book"], best["e"], best["pin"],
                             best["market_label"], best["sel"], best["choice"],
                             best["odd"], best["p"], best["ev"], best["stake"],
                             pin_odd=best["pin_odd"], alt_line=best.get("alt_line"),
                             pin_limit=best.get("pin_limit"))

    def _group_matches(self, snaps, now, margin, horizon):
        """Regroupe les matchs identiques entre books (cle Pinnacle ou nom+tier+horaire)."""
        groups = {}
        for book, snap in snaps.items():
            for e in snap.values():
                ts = e.get("start_ts")
                if not ts or not (now + margin <= ts <= horizon):
                    continue
                nh = e.get("nhome") or scanner.norm(e.get("home", ""))
                na = e.get("naway") or scanner.norm(e.get("away", ""))
                gk = e.get("_mkey") or (
                    f"{nh}|{na}|"
                    f"{scanner.squad_tier(e.get('home', ''))}|{scanner.squad_tier(e.get('away', ''))}|"
                    f"{round(ts / 600)}"
                )
                groups.setdefault(gk, {})[book] = e
        return groups

    def _iter_match_markets(self, slug, by_book):
        """Genere (suf, fam, market_label, keys, choices_by_key) sur main, O/U et AH.
        choices_by_key : {key: [(odd, book, e, sel_label), ...]}."""
        ref = next(iter(by_book.values()))
        draw = scanner.SPORTS[slug]["draw"]
        main_keys = ("1", "0", "2") if draw else ("1", "2")
        main_labels = {"1": ref["home"], "0": "Nul", "2": ref["away"]}
        main_c = {k: [] for k in main_keys}
        ou_pts, ah_pts = set(), set()
        for book, e in by_book.items():
            mk = e.get("markets") or {}
            for k in main_keys:
                odd = (mk.get("main") or {}).get(k)
                if odd:
                    main_c[k].append((odd, book, e, main_labels[k]))
            ou_pts.update((mk.get("ou") or {}).keys())
            if slug != "tennis":   # eviter collision sets vs jeux en tennis
                ah_pts.update((mk.get("ah") or {}).keys())
        if all(main_c[k] for k in main_keys):
            yield "", "main", "Marche principal", main_keys, main_c
        for pts in sorted(ou_pts):
            k_o, k_u = f"ou{pts}over", f"ou{pts}under"
            c_ou = {k_o: [], k_u: []}
            for book, e in by_book.items():
                line = ((e.get("markets") or {}).get("ou") or {}).get(pts) or {}
                if line.get("over"):
                    c_ou[k_o].append((line["over"], book, e, f"Plus de {pts}"))
                if line.get("under"):
                    c_ou[k_u].append((line["under"], book, e, f"Moins de {pts}"))
            if c_ou[k_o] and c_ou[k_u]:
                yield f"ou|{pts}", "ou", f"Over/Under {pts}", (k_o, k_u), c_ou
        for hcap in sorted(ah_pts):
            k_h, k_a = f"ah{hcap}home", f"ah{hcap}away"
            c_ah = {k_h: [], k_a: []}
            for book, e in by_book.items():
                line = ((e.get("markets") or {}).get("ah") or {}).get(hcap) or {}
                if line.get("home"):
                    c_ah[k_h].append((line["home"], book, e, f"{ref['home']} {hcap:+g}"))
                if line.get("away"):
                    c_ah[k_a].append((line["away"], book, e, f"{ref['away']} {-hcap:+g}"))
            if c_ah[k_h] and c_ah[k_a]:
                yield f"ah|{hcap}", "ah", f"Handicap asiatique {hcap:+g}", (k_h, k_a), c_ah

    def last_book_odd(self, book, sport, home, away, start_ts, choice, max_age_s=600):
        """Cote d'une selection dans le dernier snapshot moteur (aucune lecture
        reseau). Sert de stat secondaire a la cloture ; None si absent ou trop vieux."""
        snap_ts = (getattr(self, "_last_snaps_ts", None) or {}).get(sport)
        if not snap_ts or time.time() - snap_ts > max_age_s:
            return None
        snap = ((self._last_snaps or {}).get(sport) or {}).get(book) or {}
        if not snap or not home or not away:
            return None
        nd, ne = scanner.norm(home), scanner.norm(away)
        best, best_score, second_score = None, 0.0, 0.0
        for e in snap.values():
            ts = e.get("start_ts")
            if start_ts and ts and abs(ts - start_ts) > scanner.TIME_TOLERANCE:
                continue
            nh = e.get("nhome") or scanner.norm(e.get("home", ""))
            na = e.get("naway") or scanner.norm(e.get("away", ""))
            score = (scanner.similarity(nd, nh) + scanner.similarity(ne, na)) / 2
            if score > best_score:
                best, best_score, second_score = e, score, best_score
            elif score > second_score:
                second_score = score
        if best is None or best_score < scanner.MATCH_THRESHOLD:
            return None
        if (not start_ts or not best.get("start_ts")) and second_score >= best_score - 5:
            return None
        mk = best.get("markets") or {}
        odd = None
        if choice in ("1", "0", "2"):
            odd = (mk.get("main") or {}).get(choice)
        elif choice.startswith("ou"):
            m = re.match(r"^ou([\d.]+)(over|under)$", choice)
            if m:
                odd = ((mk.get("ou") or {}).get(float(m.group(1)))) or {}
                odd = odd.get(m.group(2))
        elif choice.startswith("ah"):
            m = re.match(r"^ah(-?[\d.]+)(home|away)$", choice)
            if m:
                odd = ((mk.get("ah") or {}).get(float(m.group(1)))) or {}
                odd = odd.get(m.group(2))
        return float(odd) if odd else None

    def find_freebets(self, target_book=None, stake=10.0, min_rate=55.0, limit=5):
        """Convertisseur Freebet SNR (2 issues : ML 2-voies, O/U, AH) sur le dernier snapshot.
        Taux (%) = (O_fb - 1) * (1 - 1 / O_hedge) * 100. Retourne les meilleures opportunites.
        Freebet ET couverture restent sur les books ANJ : Mystake jamais utilise.
        Une seule opportunite par match (la meilleure) ; resultat mis en cache par cycle."""
        now = time.time()
        if target_book:
            if target_book not in ANJ_BOOKS:
                return []
            fb_books = (target_book,)
        else:
            fb_books = ANJ_BOOKS
        try:
            stake_f = float(stake)
            limit_i = int(limit)
            min_rate_f = float(min_rate)
        except (TypeError, ValueError):
            return []
        if stake_f <= 0 or limit_i <= 0:
            return []
        # Cache : les snapshots ne changent qu'a chaque cycle moteur (_snaps_gen).
        gen = getattr(self, "_snaps_gen", 0)
        cache = getattr(self, "_fb_cache", None)
        if not isinstance(cache, dict) or cache.get("gen") != gen:
            cache = self._fb_cache = {"gen": gen, "data": {}}
        ck = (target_book, round(stake_f, 4), min_rate_f, limit_i)
        cached = cache["data"].get(ck)
        if cached is not None:
            return [dict(x) for x in cached]
        horizon = now + 72 * 3600
        anj = ANJ_BOOKS
        best_by_match = {}
        for slug, snaps in (self._last_snaps or {}).items():
            if len(snaps) < 2:
                continue
            margin = 2700 if slug == "tennis" else MATCH_START_MARGIN
            for gk, by_book in self._group_matches(snaps, now, margin, horizon).items():
                # couverture : au moins deux books ANJ sur le match
                if sum(1 for b in by_book if b in anj) < 2:
                    continue
                ref = next(iter(by_book.values()))
                for _suf, _fam, mlabel, keys, choices in self._iter_match_markets(slug, by_book):
                    if len(keys) != 2:
                        continue
                    k1, k2 = keys
                    for fb_k, hd_k in ((k1, k2), (k2, k1)):
                        # top 2 cotes de couverture ANJ de l'autre camp : la 1re
                        # hors book du freebet, sinon la 2e (pas de liste par candidat)
                        hd_top = sorted(
                            (x for x in choices[hd_k] if x[1] in anj),
                            key=lambda x: -x[0])[:2]
                        if not hd_top:
                            continue
                        for odd_fb, bk_fb, e_fb, sel_fb in choices[fb_k]:
                            if bk_fb not in fb_books or odd_fb < 2.0:
                                continue
                            hd = next((x for x in hd_top if x[1] != bk_fb), None)
                            if hd is None:
                                continue
                            odd_hd, bk_hd, e_hd, sel_hd = hd
                            rate = (odd_fb - 1.0) * (1.0 - 1.0 / odd_hd) * 100.0
                            if not (min_rate_f <= rate <= 98.0):
                                continue
                            mkey = (slug, gk)
                            prev = best_by_match.get(mkey)
                            if prev is not None and prev["rate"] >= rate:
                                continue
                            best_by_match[mkey] = {
                                "sport": slug,
                                "match": f"{ref['home']} vs {ref['away']}",
                                "market": mlabel,
                                "rate": rate,
                                "profit": round(stake_f * rate / 100.0, 2),
                                "hedge_stake": round(stake_f * (odd_fb - 1.0) / odd_hd, 2),
                                "fb_book": bk_fb, "fb_odd": odd_fb, "fb_sel": sel_fb,
                                "fb_url": e_fb.get("url", ""),
                                "hd_book": bk_hd, "hd_odd": odd_hd, "hd_sel": sel_hd,
                                "hd_url": e_hd.get("url", ""),
                            }
        out = sorted(best_by_match.values(), key=lambda x: -x["rate"])[:limit_i]
        if len(cache["data"]) > 128:
            cache["data"].clear()
        cache["data"][ck] = [dict(x) for x in out]
        return out

    # ---------- boucle ----------
    def run_forever(self, interval_getter):
        self.running = True
        while self.running:
            t0 = time.time()
            try:
                self.cycle()
            except Exception:
                log.exception("cycle")
            elapsed = time.time() - t0
            try:
                interval = max(20, int(float(interval_getter())))
            except (TypeError, ValueError):
                interval = 30
            time.sleep(max(5, interval - elapsed) + random.uniform(0, 4))
