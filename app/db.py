"""Persistance SQLite du bot : paris, alertes (dedup), parametres."""
import contextlib
import gc
import logging
import os
import json
import sqlite3
import time

log = logging.getLogger("db")

DB_PATH = os.environ.get("DB_PATH", "/data/bets.db")

DEFAULT_SETTINGS = {
    "min_ev": "2.0",        # seuil de rentabilite optimal (filtre le bruit en gardant les vraies values soft)
    "bankroll": "300",
    "hours": "96",          # 4 jours : capte les ouvertures de cotes ou les softs dorment
    "interval_min": "1.25",
    "sports": "foot,basket,tennis,foot-us,mma,cs",  # sports denses et liquides (+ cs en shadow data)
    "max_odds": "12",
    "max_ev": "0",          # 0 = pas de plafond (les EV 15+ sont la seule tranche a CLV positif, a confirmer)
    "min_liquidity": "0",   # pas de plancher : 4 alertes seulement touchees, sans gain de CLV
    "ou_enabled": "1",      # marches Over/Under (1 = actifs)
    "tier1": "0",           # tier1 n'est plus meilleur que tier0 depuis le 21/11
    "paused": "0",
    "quiet": "",        # ex "23-8" : pas d'alertes entre 23h et 8h (heure locale)
    "policy_mode": "explore",  # off | strict | explore : selection par CLV observe (policy.py)
    "policy_thr": "0.3",       # CLV attendu minimal (%) pour une alerte 'live'
    "policy_lcb_k": "0.5",     # borne basse : post - k * post_se > 0 (en plus de post >= policy_thr)
    "policy_min_n": "30",      # obs minimales d'un segment pour se prononcer
    "probe_mult": "0.25",      # multiplicateur de mise des probes (books jamais evalues)
    "probe_min_stake": "0.5",  # plancher de mise probe (EUR, <= plancher live 1.0)
    "steam_min_move": "0.5",   # mouvement Pinnacle minimal (%) requis quand historique dispo (0 = off)
    "steam_max_move": "25.0",  # plafond de saut Pinnacle (%) : au-dela = marche instable (0 = off)
    "smarkets_veto_ev": "-2.0",  # veto si Smarkets liquide (<4% spread) donne EV < seuil ; -100 = off
    "max_daily_pct": "10",  # exposition max (% bankroll) engagee sur 24 h ; 0 = illimite
    "dd_stop_pct": "25",    # drawdown (% depuis le pic) au-dela duquel plus aucune alerte ; 0 = off
    # [probe-anj] collecte silencieuse : candidats des books ANJ entre probe_min_ev et min_ev,
    # journalises dans probe_log (jamais envoyes) pour mesurer leur CLV. 0 = desactive.
    # Concentre sur Unibet : seul book ANJ dont les probes ont un CLV positif.
    "probe_books": "Winamax,PMU,Betclic,Unibet",
    "probe_min_ev": "0.5",
    # [explore] books dont toutes les alertes sortent en probe (mise reduite)
    # meme sans steam ni CLV positif : vide = seuls les segments positifs/probes normaux.
    "explore_books": "",
    # [multi-book] 1 = une alerte ANJ SEPAREE meme si Mystake a la meilleure cote sur la meme
    # selection (la mise est partagee entre les deux alertes) ; 0 = ancien comportement
    # (un seul book par pari).
    "multi_book": "1",
}


@contextlib.contextmanager
def conn():
    c = sqlite3.connect(DB_PATH, timeout=15.0)   # attend 15 s si locked (threads moteur + asyncio)
    c.row_factory = sqlite3.Row
    try:
        c.execute("PRAGMA busy_timeout = 15000")
        c.execute("PRAGMA synchronous = NORMAL")
        c.execute("PRAGMA journal_mode = TRUNCATE")
        yield c
        c.commit()
    except Exception:
        c.rollback()
        raise
    finally:
        c.close()


def reset_all():
    """Efface completement la base et restaure un schema propre avec reglages par defaut."""
    with conn() as c:
        c.executescript("""
            DROP TABLE IF EXISTS bets;
            DROP TABLE IF EXISTS alerts;
            DROP TABLE IF EXISTS alerted_matches;
            DROP TABLE IF EXISTS settings;
            DROP TABLE IF EXISTS alert_log;
            DROP TABLE IF EXISTS alert_skipped;
            DROP TABLE IF EXISTS fade_log;
            DROP TABLE IF EXISTS probe_log;
            DROP TABLE IF EXISTS pending_alerts;
        """)
    init()


def init():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    with conn() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS bets (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at INTEGER NOT NULL,
            rencid INTEGER, choice TEXT,
            sport TEXT, match TEXT, league TEXT, sel TEXT,
            odd REAL, book TEXT, p REAL, ev REAL,
            stake REAL,
            start_iso TEXT,
            status TEXT DEFAULT 'open',    -- open / won / lost / void
            settled_at INTEGER,
            profit REAL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS alerted_matches (
            key TEXT PRIMARY KEY,          -- 'rencid:famille' (main / ou / ah)
            ts INTEGER
        );
        -- alertes DETECTEES mais NON ENVOYEES : repond a "pourquoi je n'ai pas
        -- eu cette alerte ?" sans avoir a lire les logs du conteneur.
        CREATE TABLE IF NOT EXISTS alert_skipped (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at INTEGER NOT NULL,
            ckey TEXT, reason TEXT,
            sport TEXT, match TEXT, sel TEXT, book TEXT,
            odd_scan REAL, odd_book REAL, fair REAL, ev REAL
        );
        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT
        );
        CREATE TABLE IF NOT EXISTS alert_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at INTEGER NOT NULL,
            rencid INTEGER, choice TEXT,
            sport TEXT, match TEXT, league TEXT, sel TEXT,
            odd REAL, book TEXT, p REAL, ev REAL,
            start_iso TEXT,
            closing_fair REAL,             -- cote juste Pinnacle a la cloture
            clv REAL                       -- (odd / closing_fair - 1) * 100
        );
        -- [probe-anj] candidats ANJ sous le seuil d'alerte, mesures (CLV) mais jamais envoyes.
        -- Meme colonnes utiles que alert_log : clv_loop les traite avec le meme code.
        CREATE TABLE IF NOT EXISTS probe_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at INTEGER NOT NULL,
            rencid INTEGER, choice TEXT,
            sport TEXT, match TEXT, league TEXT, sel TEXT,
            odd REAL, book TEXT, p REAL, ev REAL,
            start_iso TEXT,
            closing_fair REAL, clv REAL,
            clv_missed INTEGER DEFAULT 0, odd_close_book REAL, clv_late INTEGER DEFAULT 0,
            pin_odd REAL, pin_id INTEGER, pin_age_s REAL, pin_limit REAL, alt_line INTEGER,
            tier INTEGER, ckey TEXT UNIQUE, others TEXT, pin_move REAL, pin_move_now REAL,
            p_scan REAL
        );
        -- alertes envoyees en attente du clic "J'ai parie" : persistees pour
        -- qu'un redemarrage du bot ne les rende plus "expirees".
        CREATE TABLE IF NOT EXISTS pending_alerts (
            key TEXT PRIMARY KEY,
            payload TEXT NOT NULL,
            created_at INTEGER NOT NULL,
            bet_id INTEGER
        );
        """)
        for k, v in DEFAULT_SETTINGS.items():
            c.execute("INSERT OR IGNORE INTO settings(key, value) VALUES (?, ?)", (k, v))
        # ancrage de la bankroll (migration additive, une seule fois) : la
        # bankroll vivante doit valoir base + somme des profits regles. On
        # l'initialise a l'ecart nul pour ne pas crier au loup sur une base
        # existante dont l'historique manuel est inconnu ; /set bankroll et
        # /recalc le recalent ensuite.
        if not c.execute("SELECT 1 FROM settings WHERE key='bankroll_base'").fetchone():
            br = float(c.execute("SELECT value FROM settings WHERE key='bankroll'").fetchone()["value"])
            tot = c.execute("SELECT COALESCE(SUM(profit), 0) FROM bets "
                            "WHERE status != 'open'").fetchone()[0] or 0.0
            c.execute("INSERT INTO settings(key, value) VALUES ('bankroll_base', ?)",
                      (f"{br - tot:.2f}",))
        # migrations additives (sans risque sur les donnees existantes)
        for table in ("bets",):
            cols = {r["name"] for r in c.execute(f"PRAGMA table_info({table})")}
            if "closing_fair" not in cols:
                c.execute(f"ALTER TABLE {table} ADD COLUMN closing_fair REAL")
            if "clv" not in cols:
                c.execute(f"ALTER TABLE {table} ADD COLUMN clv REAL")
        # migration alerted_matches : ancien schema (rencid PK) -> nouveau (key TEXT)
        cols = {r["name"] for r in c.execute("PRAGMA table_info(alerted_matches)")}
        if cols and "key" not in cols:
            c.execute("ALTER TABLE alerted_matches RENAME TO alerted_matches_old")
            c.execute("CREATE TABLE alerted_matches (key TEXT PRIMARY KEY, ts INTEGER)")
            c.execute("INSERT OR IGNORE INTO alerted_matches(key, ts) "
                      "SELECT rencid || ':main', ts FROM alerted_matches_old")
            c.execute("DROP TABLE alerted_matches_old")
        # migration alert_log : UNIQUE(rencid) -> UNIQUE(rencid, famille) via index
        idx = [r["name"] for r in c.execute("PRAGMA index_list(alert_log)")]
        # l'ancien UNIQUE(rencid) est un index auto 'sqlite_autoindex...' : on reconstruit si besoin
        info = c.execute("SELECT sql FROM sqlite_master WHERE name='alert_log'").fetchone()
        if info and "UNIQUE(rencid)" in (info["sql"] or ""):
            c.execute("ALTER TABLE alert_log RENAME TO alert_log_old")
            c.execute("""CREATE TABLE alert_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at INTEGER NOT NULL,
                rencid INTEGER, choice TEXT,
                sport TEXT, match TEXT, league TEXT, sel TEXT,
                odd REAL, book TEXT, p REAL, ev REAL,
                start_iso TEXT, closing_fair REAL, clv REAL)""")
            c.execute("""INSERT INTO alert_log(created_at, rencid, choice, sport, match,
                         league, sel, odd, book, p, ev, start_iso, closing_fair, clv)
                         SELECT created_at, rencid, choice, sport, match, league, sel,
                         odd, book, p, ev, start_iso, closing_fair, clv FROM alert_log_old""")
            c.execute("DROP TABLE alert_log_old")
        # migration : renonciation CLV (fenetre de capture expiree sans cloture
        # trouvee -> la ligne n'est plus rescannee a chaque passage)
        for table in ("bets", "alert_log"):
            cols = {r["name"] for r in c.execute(f"PRAGMA table_info({table})")}
            if cols and "clv_missed" not in cols:
                c.execute(f"ALTER TABLE {table} ADD COLUMN clv_missed INTEGER DEFAULT 0")
        # migration : cote du book lui-meme relevee a la cloture (data secondaire
        # best effort, pour suivre la derive du book ; le juge reste Pinnacle)
        for table in ("bets", "alert_log"):
            cols = {r["name"] for r in c.execute(f"PRAGMA table_info({table})")}
            if cols and "odd_close_book" not in cols:
                c.execute(f"ALTER TABLE {table} ADD COLUMN odd_close_book REAL")
        # migration : capture tardive du CLV. La cote Pinnacle est lue au moment
        # de l'appel : si la capture tombe APRES le coup d'envoi, ce sont des
        # cotes live, pas la cloture. On les garde (rattrapage) mais marquees,
        # et elles sont exclues des moyennes CLV par defaut.
        for table in ("bets", "alert_log"):
            cols = {r["name"] for r in c.execute(f"PRAGMA table_info({table})")}
            if cols and "shadow" not in cols and table == "alert_log":
                c.execute("ALTER TABLE alert_log ADD COLUMN shadow INTEGER DEFAULT 0")
            if cols and "clv_late" not in cols:
                c.execute(f"ALTER TABLE {table} ADD COLUMN clv_late INTEGER DEFAULT 0")
        # migration : cote Pinnacle BRUTE affichee dans l'alerte. Permet d'auditer
        # a posteriori la reference montree a l'utilisateur (et de la comparer a
        # la cote du site / a la cloture).
        for table in ("bets", "alert_log"):
            cols = {r["name"] for r in c.execute(f"PRAGMA table_info({table})")}
            if cols and "pin_odd" not in cols:
                c.execute(f"ALTER TABLE {table} ADD COLUMN pin_odd REAL")
        # migration : identifiant Pinnacle du match + age reel des donnees lues.
        # pin_id permet de relire la cloture sur LE bon match (sans re-matching
        # par nom, source de mauvais match/date) ; pin_age_s trace la fraicheur
        # de la cote affichee a l'utilisateur.
        for table in ("bets", "alert_log"):
            cols = {r["name"] for r in c.execute(f"PRAGMA table_info({table})")}
            if cols and "pin_id" not in cols:
                c.execute(f"ALTER TABLE {table} ADD COLUMN pin_id INTEGER")
            if cols and "pin_age_s" not in cols:
                c.execute(f"ALTER TABLE {table} ADD COLUMN pin_age_s REAL")
            # 1 = la relecture d'envoi a echoue : la cote affichee n'a pas ete
            # revérifiée (permet de distinguer, plus tard, une cote fraiche
            # d'une cote simplement heritee du scan moteur).
            if cols and "pin_unverified" not in cols:
                c.execute(f"ALTER TABLE {table} ADD COLUMN pin_unverified INTEGER")
        cols = {r["name"] for r in c.execute("PRAGMA table_info(probe_log)")}
        if cols and "pin_age_s" not in cols:
            c.execute("ALTER TABLE probe_log ADD COLUMN pin_age_s REAL")
        # migration ponctuelle : probes concentrees sur Unibet. Ne touche que
        # l'ancien defaut intact (les 4 books ANJ sondes) ; un reglage choisi
        # ensuite par l'utilisateur n'est jamais ecrase.
        if not c.execute("SELECT 1 FROM settings WHERE key='migr_probe_unibet'").fetchone():
            c.execute("INSERT INTO settings(key, value) VALUES ('migr_probe_unibet', '1')")
            c.execute("UPDATE settings SET value='Unibet' WHERE key='probe_books' "
                      "AND value='Winamax,PMU,Betclic,Unibet'")
        # migration : audit de la relecture d'envoi du BOOK.
        # odd_scan = cote du scan moteur AVANT relecture : si elle differe de
        #            odd, la relecture a corrige une cote deja perimee (preuve
        #            chiffree, plus besoin de supposer).
        # book_age_s = age de la cote book affichee au moment de l'envoi
        #            (0 = relue juste avant ; None = non revérifiée).
        for table in ("bets", "alert_log"):
            cols = {r["name"] for r in c.execute(f"PRAGMA table_info({table})")}
            if cols and "odd_scan" not in cols:
                c.execute(f"ALTER TABLE {table} ADD COLUMN odd_scan REAL")
            if cols and "book_age_s" not in cols:
                c.execute(f"ALTER TABLE {table} ADD COLUMN book_age_s REAL")
            # alt_line = la cote portait sur une ligne DIFFERENTE de la ligne
            # principale Pinnacle (handicap/total alternatif). Sans cette trace,
            # impossible de re-auditer plus tard pourquoi le pin_odd affiche ne
            # correspond pas a la ligne principale du site.
            if cols and "alt_line" not in cols:
                c.execute(f"ALTER TABLE {table} ADD COLUMN alt_line INTEGER")
        # migration : limite de mise Pinnacle (maxRiskStake, USD) de la selection
        # au moment de l'alerte. Proxy de liquidite : une cote tres au-dessus du
        # marche sur un marche a faible limite est souvent une ligne morte.
        for table in ("bets", "alert_log"):
            cols = {r["name"] for r in c.execute(f"PRAGMA table_info({table})")}
            if cols and "pin_limit" not in cols:
                c.execute(f"ALTER TABLE {table} ADD COLUMN pin_limit REAL")
            # tier de la ligue Pinnacle (1 = majeure, 0 = autre), fige a l'envoi
            # pour segmenter le CLV par tier dans les analyses.
            if cols and "tier" not in cols:
                c.execute(f"ALTER TABLE {table} ADD COLUMN tier INTEGER")
        # [multi-book] features de detection, journalisees pour mesurer a posteriori leur lien
        # avec le CLV : others = cotes de la MEME selection chez les autres books (JSON),
        # pin_move = variation relative (%) de la proba Pinnacle de la selection depuis ~10-20 min
        # (> 0 : Pinnacle a monte la selection, un book qui n'a pas suivi est « en retard »).
        for table in ("alert_log", "probe_log"):
            cols = {r["name"] for r in c.execute(f"PRAGMA table_info({table})")}
            if cols and "others" not in cols:
                c.execute(f"ALTER TABLE {table} ADD COLUMN others TEXT")
            if cols and "pin_move" not in cols:
                c.execute(f"ALTER TABLE {table} ADD COLUMN pin_move REAL")
            if cols and "pin_move_now" not in cols:
                c.execute(f"ALTER TABLE {table} ADD COLUMN pin_move_now REAL")
            if cols and "p_scan" not in cols:
                c.execute(f"ALTER TABLE {table} ADD COLUMN p_scan REAL")
        cols_al = {r["name"] for r in c.execute("PRAGMA table_info(alert_log)")}
        if cols_al:
            for col, typ in (("margin", "REAL"), ("smarkets_p", "REAL"),
                             ("smarkets_spread", "REAL"), ("smarkets_ev", "REAL"),
                             ("shadow_reason", "TEXT")):
                if col not in cols_al:
                    c.execute(f"ALTER TABLE alert_log ADD COLUMN {col} {typ}")


# ---------- integrite / reconstruction ----------
# Vecu le 13/11 : deux processus ont ecrit la meme base en meme temps. Resultat :
# un index corrompu, un rowid 127 en double dans alert_log, des lignes fantomes
# (toutes colonnes NULL) et `database disk image is malformed` sur /stats.
# REINDEX et VACUUM ne suffisent pas (le rowid double survit) : on relit les
# lignes une par une et on reconstruit un fichier neuf, verifie avant bascule.

TABLES = ("settings", "bets", "alert_log", "alerted_matches",
          "alert_skipped", "alerts")

# colonnes qui identifient une ligne utile : une ligne dont TOUTES ces colonnes
# sont NULL est un fantome de corruption, pas une donnee
IDENTITY_COLS = {
    "alert_log": ("match", "sel"),
    "bets": ("match", "sel"),
    "alert_skipped": ("match", "sel"),
}


def _check(path=None):
    """Erreurs d'integrite de la base ([] si saine). Ne leve jamais.

    Ouverture en lecture/ecriture (pas mode=ro) : si le processus precedent a
    plante en pleine ecriture, un journal chaud doit etre rejoue avant toute
    lecture, sinon SQLite refuse l'acces et on reconstruirait sur du vide."""
    path = path or DB_PATH
    try:
        c = sqlite3.connect(path, timeout=5.0)
        try:
            rows = c.execute("PRAGMA integrity_check").fetchall()
        finally:
            c.close()
    except (sqlite3.DatabaseError, OSError) as e:
        return [f"{e.__class__.__name__}: {e}"]
    msgs = [r[0] for r in rows if r[0] != "ok"]
    return msgs


def _read_table(c, table):
    """Toutes les lignes d'une table, en tolerant une table illisible en bloc.

    Un index casse peut faire echouer le parcours complet alors que les lignes
    sont encore accessibles une par une (WHERE rowid=?)."""
    try:
        return [dict(r) for r in c.execute(f"SELECT rowid AS _rid, * FROM {table}")]
    except sqlite3.DatabaseError as e:
        log.warning("lecture de %s en bloc impossible (%s) : ligne par ligne", table, e)
    rows = []
    try:
        hi = c.execute(f"SELECT MAX(rowid) FROM {table}").fetchone()[0] or 0
    except sqlite3.DatabaseError:
        hi = 0
    try:
        seq = c.execute(
            "SELECT seq FROM sqlite_sequence WHERE name=?", (table,)).fetchone()
        hi = max(hi, (seq[0] if seq else 0) + 1000)
    except sqlite3.DatabaseError:
        pass
    for rid in range(1, max(hi, 1) + 1):
        try:
            r = c.execute(f"SELECT rowid AS _rid, * FROM {table} WHERE rowid=?",
                          (rid,)).fetchone()
        except sqlite3.DatabaseError:
            continue
        if r is not None:
            rows.append(dict(r))
    return rows


def _clean_rows(table, rows):
    """Retire les fantomes et les doublons d'identifiant d'une table.

    - fantomes : match ET sel NULL (alertes ecrites a moitie lors de la
      corruption) ; ils polluaient aussi le rapport /diag.
    - doublons d'id : la ligne REELLE (match renseigne) doit gagner sur la
      fantome, quel que soit l'ordre de lecture.
    """
    id_cols = IDENTITY_COLS.get(table)
    if id_cols:
        ghosts = [r for r in rows
                  if all(r.get(c) is None for c in id_cols)]
        rows = [r for r in rows if not all(r.get(c) is None for c in id_cols)]
        if ghosts:
            log.info("%s : %d lignes fantomes ecartees", table, len(ghosts))
    key = "id" if any("id" in r for r in rows[:1]) else None
    if table == "alerted_matches":
        key = "key"
    elif table == "settings":
        key = "key"
    if not key:
        return rows
    # tri stable : les lignes les plus completes en dernier (INSERT OR REPLACE
    # garde la derniere), puis dedupe sur la cle
    rows.sort(key=lambda r: sum(v is not None for v in r.values()))
    seen = {}
    for r in rows:
        k = r.get(key)
        if k is None:
            continue        # cle NULL = artefact d'ancienne migration
        seen[k] = r
    out = list(seen.values())
    if len(out) != len(rows):
        log.info("%s : %d doublons/cles NULL ecartes", table, len(rows) - len(out))
    return out


def _copy_table(src, dst, table):
    try:
        cols = [r["name"] for r in dst.execute(f"PRAGMA table_info({table})")]
    except sqlite3.DatabaseError:
        return 0
    if not cols:
        return 0
    rows = _clean_rows(table, _read_table(src, table))
    n = 0
    for r in rows:
        use = [c for c in cols if c in r]
        if not use:
            continue
        try:
            dst.execute(
                f"INSERT OR REPLACE INTO {table}({', '.join(use)}) "
                f"VALUES ({', '.join('?' * len(use))})",
                [r[c] for c in use])
            n += 1
        except sqlite3.DatabaseError as e:
            log.warning("%s : ligne ignoree (%s)", table, e)
    return n


def repair_if_needed():
    """Reconstruit la base si elle est incoherente. Retourne un resume ou None.

    La reconstruction se fait dans un fichier neuf (verifie AVANT bascule) :
    l'ancien fichier n'est remplace qu'une fois le nouveau declare sain, et il
    est conserve a cote sous bets.db.corrupt-<horodatage>."""
    global DB_PATH
    if not os.path.exists(DB_PATH):
        return None
    errors = _check()
    if not errors:
        return None
    log.error("base incoherente (%s) : reconstruction", " | ".join(errors)[:300])
    rebuild = DB_PATH + ".rebuild"
    for suffix in ("", "-journal", "-wal", "-shm"):
        try:
            os.remove(rebuild + suffix)
        except OSError:
            pass
    saved = DB_PATH
    counts = {}
    try:
        src = sqlite3.connect(saved, timeout=10.0)   # rejoue un journal chaud
        src.row_factory = sqlite3.Row
        # schema propre (init() ecrit dans DB_PATH -> on le pointe sur le neuf)
        DB_PATH = rebuild
        init()
        dst = sqlite3.connect(rebuild, timeout=10.0)
        dst.row_factory = sqlite3.Row
        try:
            for table in TABLES:
                counts[table] = _copy_table(src, dst, table)
            dst.commit()
            left = [r[0] for r in dst.execute("PRAGMA integrity_check")
                    if r[0] != "ok"]
        finally:
            dst.close()
            src.close()
        if left:
            log.error("base reconstruite encore incoherente (%s) : abandon",
                      " | ".join(left)[:300])
            return None
    except Exception:
        log.exception("reconstruction de la base : echec, base d'origine conservee")
        return None
    finally:
        DB_PATH = saved
    keep = saved + ".corrupt-" + time.strftime("%Y%m%d-%H%M%S")
    # bascule avec retour arriere : si le nouveau fichier ne peut pas prendre la
    # place de l'ancien, on remet l'ancien en place (jamais de base manquante)
    try:
        os.replace(saved, keep)
    except OSError:
        log.exception("renommage de la base corrompue")
        return None
    try:
        _replace_file(rebuild, saved)
    except OSError:
        log.exception("installation de la base reconstruite : retour a l'ancienne")
        try:
            _replace_file(keep, saved)
        except OSError:
            log.exception("RESTAURATION IMPOSSIBLE : base dans %s", keep)
        return None
    log.warning("base reconstruite et remplacee | %s | ancienne : %s",
                ", ".join(f"{t}={n}" for t, n in counts.items()),
                os.path.basename(keep))
    return counts


def _replace_file(src, dst, tries=5):
    """os.replace avec quelques essais : sous Windows un handle SQLite peut
    n'etre relache qu'apres le passage du ramasse-miettes."""
    for i in range(tries):
        try:
            os.replace(src, dst)
            return
        except OSError:
            if i == tries - 1:
                raise
            gc.collect()
            time.sleep(0.2)


# ---------- settings ----------
def get_setting(key):
    with conn() as c:
        row = c.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row["value"] if row else DEFAULT_SETTINGS.get(key)

def set_setting(key, value):
    with conn() as c:
        c.execute("INSERT OR REPLACE INTO settings(key, value) VALUES (?, ?)", (key, str(value)))

def all_settings():
    with conn() as c:
        return {r["key"]: r["value"] for r in c.execute("SELECT key, value FROM settings")}


def bankroll_check():
    """(bankroll, attendu, ecart).

    Invariant : bankroll vivante = ancrage (bankroll_base) + somme des profits
    regles. Un ecart signale un reglement dont l'ecriture bankroll a echoue
    (transaction partielle, base reconstruite) : /recalc recale."""
    with conn() as c:
        row = c.execute("SELECT value FROM settings WHERE key='bankroll'").fetchone()
        br = float(row["value"]) if row else float(DEFAULT_SETTINGS["bankroll"])
        base_row = c.execute("SELECT value FROM settings WHERE key='bankroll_base'").fetchone()
        tot = c.execute("SELECT COALESCE(SUM(profit), 0) FROM bets "
                        "WHERE status != 'open'").fetchone()[0] or 0.0
    base = float(base_row["value"]) if base_row else br - tot
    exp = round(base + tot, 2)
    return br, exp, br - exp


def set_bankroll(value):
    """Fixer la bankroll a la main : recale l'ancrage dans le meme mouvement
    (base = valeur - profits deja regles) pour que le controle de coherence
    reparte de zero."""
    br = float(str(value).replace(",", "."))
    with conn() as c:
        tot = c.execute("SELECT COALESCE(SUM(profit), 0) FROM bets "
                        "WHERE status != 'open'").fetchone()[0] or 0.0
        c.execute("INSERT OR REPLACE INTO settings(key, value) VALUES ('bankroll', ?)",
                  (f"{br:.2f}",))
        c.execute("INSERT OR REPLACE INTO settings(key, value) VALUES ('bankroll_base', ?)",
                  (f"{br - tot:.2f}",))
    return br


def recalc_bankroll():
    """Recale la bankroll sur ancrage + profits regles. Retourne (avant, apres)."""
    br, exp, drift = bankroll_check()
    if abs(drift) >= 0.005:
        with conn() as c:
            c.execute("INSERT OR REPLACE INTO settings(key, value) "
                      "VALUES ('bankroll', ?)", (f"{exp:.2f}",))
    return br, exp


# (fonctions dedup supprimees : aucun appelant. Le dedup vit dans engine.alerted,
#  persiste directement dans la table alerted_matches via engine.py)


def open_exposure():
    """Somme des mises des paris encore ouverts (capital deja engage)."""
    with conn() as c:
        return float(c.execute("SELECT COALESCE(SUM(stake), 0) FROM bets "
                               "WHERE status='open'").fetchone()[0] or 0.0)


def exposure_since(ts):
    """Somme des mises engagees depuis ts (tous statuts)."""
    with conn() as c:
        return float(c.execute("SELECT COALESCE(SUM(stake), 0) FROM bets "
                               "WHERE created_at >= ?", (int(ts),)).fetchone()[0] or 0.0)


def drawdown_pct():
    """Drawdown courant en % du pic de bankroll (regle), 0 si pas d'historique."""
    pts = bankroll_history()
    if not pts:
        return 0.0
    peak = max(b for _t, b in pts)
    cur = pts[-1][1]
    return max(0.0, (1 - cur / peak) * 100) if peak > 0 else 0.0


def bankroll_history():
    """[(ts, bankroll)] reconstruit : bankroll actuel - cumul inverse des profits regles."""
    br = float(get_setting("bankroll"))
    with conn() as c:
        rows = [dict(r) for r in c.execute(
            "SELECT settled_at AS ts, profit FROM bets "
            "WHERE status != 'open' AND settled_at IS NOT NULL ORDER BY settled_at")]
    if not rows:
        return []
    # bankroll de depart = bankroll actuel - cumul des profits regles
    total_profit = sum(r["profit"] for r in rows)
    start_br = br - total_profit
    pts = [(rows[0]["ts"] - 1, start_br)]
    running = start_br
    for row in rows:
        running += row["profit"]
        pts.append((row["ts"], running))
    return pts


# ---------- backup ----------
def backup(keep_days=7):
    """Copie horodatee de la DB (SQLite backup API, sure meme en cours d'ecriture).
    Rotation : supprime les backups plus vieux que keep_days."""
    import glob
    import os as _os
    from datetime import datetime as _dt
    dest = DB_PATH + ".bak-" + _dt.now().strftime("%Y%m%d")
    try:
        src = sqlite3.connect(DB_PATH)
        dst = sqlite3.connect(dest)
        with dst:
            src.backup(dst)
        dst.close()
        src.close()
    except Exception:
        return None
    # rotation
    cutoff = time.time() - keep_days * 86400
    for f in glob.glob(DB_PATH + ".bak-*"):
        try:
            if _os.path.getmtime(f) < cutoff:
                _os.remove(f)
        except OSError:
            pass
    return dest


# (dedup legacy table 'alerts' supprime : plus personne ne re-alerte sur EV,
#  engine.alerted est definitif. DROP conserve dans reset_all pour les vieilles bases)


# ---------- paris ----------
def add_bet(r, stake):
    """Enregistre un pari pris. Defensif (#10) : un alerte mal formee ne doit
    pas faire perdre le pari clique ('J'ai parie')."""
    sel = r.get("sel") or r.get("choice") or ""
    with conn() as c:
        cur = c.execute(
            """INSERT INTO bets(created_at, rencid, choice, sport, match, league, sel,
                                odd, book, p, ev, stake, start_iso, pin_odd,
                                pin_id, pin_age_s, pin_unverified, odd_scan, book_age_s,
                                alt_line, pin_limit, tier)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (int(time.time()), r.get("rencid", 0), r.get("choice", ""),
             r.get("sport", ""), r.get("match", "?"), r.get("league", ""),
             sel, r.get("odd", 0), r.get("book", "?"), r.get("p", 0),
             r.get("ev", 0), stake, r.get("start", ""), r.get("pin_odd"),
             r.get("pin_id"), r.get("pin_age_s"),
             None if r.get("pin_unverified") is None else int(bool(r["pin_unverified"])),
             r.get("odd_scan"), r.get("book_age_s"),
             None if r.get("alt_line") is None else int(bool(r["alt_line"])),
             r.get("pin_limit"), r.get("tier")))
        return cur.lastrowid

def open_bets():
    with conn() as c:
        return [dict(r) for r in c.execute(
            "SELECT * FROM bets WHERE status='open' ORDER BY start_iso")]

def open_bets_overdue(min_hours=24):
    """Paris toujours 'open' dont le match a commence depuis longtemps (ou pari
    sans horaire tres ancien) : a rappeler dans le resume quotidien. Un
    reglement oublie fausse la bankroll vivante (et donc les mises Kelly)."""
    now = int(time.time())
    with conn() as c:
        rows = [dict(r) for r in c.execute(
            "SELECT id, created_at, book, match, sel, odd, stake, start_iso, status "
            "FROM bets WHERE status='open' ORDER BY id")]
    out = []
    for r in rows:
        ts = _parse_iso_ts(r.get("start_iso"))
        if ts is not None:
            if now - ts > min_hours * 3600:
                out.append(r)
        elif now - (r["created_at"] or 0) > (min_hours + 24) * 3600:
            out.append(r)   # sans horaire (pari manuel) : rappel sur l'age
    return out

def get_bet(bet_id):
    with conn() as c:
        row = c.execute("SELECT * FROM bets WHERE id=?", (bet_id,)).fetchone()
        return dict(row) if row else None

def _parse_iso_ts(iso):
    """ISO '2026-11-11T19:00:00Z' -> timestamp UTC. None si absent/illisible."""
    from datetime import datetime as _dt
    try:
        return _dt.fromisoformat((iso or "").replace("Z", "+00:00")).timestamp()
    except (ValueError, AttributeError, TypeError):
        return None


def has_bet_for_match(home, away, choice=None, start_iso=None, book=None):
    """Verifie si ce choix / selection a deja ete pris sur ce match (ouvert ou < 3 jours).
    Le rapprochement du match utilise les noms (fuzzy) ET l'horaire quand les deux
    le connaissent : deux matchs aux noms proches mais a des heures differentes
    (ex: 'France' senior et 'France W') ne sont plus confondus, plusieurs paris
    sur un meme match (selections differentes) restent autorises."""
    import scanner as _sc
    nh = _sc.norm(home)
    na = _sc.norm(away)
    ref_ts = _parse_iso_ts(start_iso)
    clean_choice = (choice or "").replace("sb:", "").strip() if choice else None
    cutoff = int(time.time()) - 3 * 86400
    with conn() as c:
        rows = c.execute(
            "SELECT id, match, book, choice, sel, odd, start_iso FROM bets "
            "WHERE status='open' OR created_at > ?",
            (cutoff,)).fetchall()
        for r in rows:
            m = r["match"]
            if " vs " not in m:
                continue
            if book and r["book"] != book:
                continue          # [multi-book] on ne compare qu'aux paris pris chez CE book
            h, _, a = m.partition(" vs ")
            sh = _sc.similarity(nh, _sc.norm(h))
            sa = _sc.similarity(na, _sc.norm(a))
            if (sh + sa) / 2 < 75:
                continue
            bet_ts = _parse_iso_ts(r["start_iso"])
            if ref_ts is not None and bet_ts is not None and abs(ref_ts - bet_ts) > 2700:
                continue          # noms proches mais horaires distincts : matchs differents
            if clean_choice:
                # comparaison par GROUPE : pari sur ou166.5over puis clic sur
                # ou167.5over = quasi le meme pari (lignes adjacentes du meme cote)
                if _sc.choice_group(r["choice"]) == _sc.choice_group(clean_choice):
                    return dict(r)
            else:
                return dict(r)
    return None

def settle_bet(bet_id, status):
    """status: won / lost / void. Met a jour profit ET bankroll dans la MEME
    transaction.

    Deux ecritures separees laissaient un pari regle sans bankroll ajustee
    quand la seconde echouait (base corrompue, disque plein, coupure SMB) :
    l'ecart etait ensuite invisible. Ici, un echec annule tout et le pari reste
    ouvert, donc reglable au cycle suivant."""
    with conn() as c:
        bet = c.execute("SELECT stake, odd, status FROM bets WHERE id=?",
                        (bet_id,)).fetchone()
        if not bet or bet["status"] != "open":
            return None
        if status == "won":
            profit = round(bet["stake"] * (bet["odd"] - 1), 2)
        elif status == "lost":
            profit = round(-bet["stake"], 2)
        else:  # void
            profit = 0.0
        # garde-fou anti double reglement : la ligne doit encore etre ouverte
        cur = c.execute("UPDATE bets SET status=?, settled_at=?, profit=? "
                        "WHERE id=? AND status='open'",
                        (status, int(time.time()), profit, bet_id))
        if cur.rowcount != 1:
            return None
        row = c.execute("SELECT value FROM settings WHERE key='bankroll'").fetchone()
        br = float(row["value"] if row else DEFAULT_SETTINGS["bankroll"]) + profit
        c.execute("INSERT OR REPLACE INTO settings(key, value) VALUES ('bankroll', ?)",
                  (f"{br:.2f}",))
    return profit

# ---------- CLV ----------
def bets_needing_clv(table="alert_log", max_age_days=14):
    """Entrees sans CLV (alertes ou paris reels), start_iso renseigne, pas
    encore renoncees (clv_missed) et recentes (file bornee : les fenetres de
    capture de plus de 14 jours ne seront jamais rattrapees de toute facon)."""
    cutoff = int(time.time()) - max_age_days * 86400
    with conn() as c:
        return [dict(r) for r in c.execute(
            f"SELECT * FROM {table} WHERE clv IS NULL AND start_iso != '' "
            f"AND COALESCE(clv_missed, 0) = 0 AND created_at > ?", (cutoff,))]

def mark_clv_missed(table, bet_id):
    """Fenetre de capture CLV expiree sans cloture trouvee (bot down au moment
    critique, marche retire) : on renonce, la ligne n'est plus rescannee."""
    with conn() as c:
        c.execute(f"UPDATE {table} SET clv_missed=1 WHERE id=?", (bet_id,))

def set_clv(table, bet_id, closing_fair, odd, odd_close_book=None, clv_late=0):
    """clv = (cote prise / cote juste Pinnacle a la cloture - 1) * 100.
    odd_close_book (optionnel) : cote du book lui-meme relevee a la cloture,
    data secondaire pour suivre la derive du book (le juge reste Pinnacle).
    clv_late : 1 si la cote Pinnacle a ete lue apres le coup d'envoi (cote
    live, pas cloture) -> exclue des moyennes CLV par defaut."""
    clv = (odd / closing_fair - 1) * 100 if closing_fair else None
    with conn() as c:
        c.execute(f"UPDATE {table} SET closing_fair=?, clv=?, "
                  f"odd_close_book=COALESCE(?, odd_close_book), clv_late=? "
                  f"WHERE id=?",
                  (closing_fair, clv, odd_close_book, 1 if clv_late else 0, bet_id))
    return clv

def set_odd_close_book(table, bet_id, odd_close_book):
    """Releve best effort de la cote du book avant le coup d'envoi, meme si la
    cote Pinnacle de cloture n'est pas encore trouvee."""
    if not odd_close_book:
        return
    with conn() as c:
        c.execute(f"UPDATE {table} SET odd_close_book=? WHERE id=?",
                  (odd_close_book, bet_id))

def clv_summary(table="alert_log"):
    """Moyennes CLV. Les captures tardives (clv_late=1, cotes live lues apres
    le coup d'envoi) sont exclues des moyennes et exposees a part."""
    with conn() as c:
        row = c.execute(f"""
            SELECT COUNT(clv) AS n, AVG(clv) AS avg_clv,
                   SUM(CASE WHEN clv > 0 THEN 1 ELSE 0 END) AS positive,
                   SUM(COALESCE(clv_missed, 0)) AS missed,
                   COUNT(odd_close_book) AS n_book,
                   AVG((odd / odd_close_book - 1) * 100) AS avg_clv_book
            FROM {table} WHERE (clv IS NOT NULL OR COALESCE(clv_missed, 0) > 0)
              AND COALESCE(clv_late, 0) = 0""").fetchone()
        late = c.execute(f"""
            SELECT COUNT(clv) AS n, AVG(clv) AS avg_clv
            FROM {table} WHERE COALESCE(clv_late, 0) = 1""").fetchone()
        d = dict(row)
        d["n_late"] = late["n"] or 0
        d["avg_clv_late"] = late["avg_clv"]
        return d

def clv_summary_by(dimension, table="alert_log"):
    exprs = {"sport": "sport", "book": "book",
             "market": ("CASE WHEN choice LIKE 'ou%' THEN 'Over/Under' "
                        "WHEN choice LIKE 'ah%' THEN 'Handicap' ELSE '1N2/ML' END"),
             "ev_bucket": ("CASE WHEN ev < 3 THEN '2-3%' WHEN ev < 5 THEN '3-5%' "
                           "WHEN ev < 8 THEN '5-8%' ELSE '8%+' END")}
    expr = exprs.get(dimension, "sport")
    with conn() as c:
        return [dict(r) for r in c.execute(f"""
            SELECT {expr} AS seg, COUNT(clv) AS n, AVG(clv) AS avg_clv,
                   SUM(CASE WHEN clv > 0 THEN 1 ELSE 0 END) AS positive,
                   AVG(ev) AS avg_ev,
                   COUNT(odd_close_book) AS n_book,
                   AVG((odd / odd_close_book - 1) * 100) AS avg_clv_book
            FROM {table} WHERE clv IS NOT NULL AND COALESCE(clv_late, 0) = 0
            GROUP BY seg ORDER BY n DESC""")]


# ---------- journal des alertes ----------
def log_alert(r, shadow=0):
    """Journalise une alerte pour le suivi CLV. Defensif (#10) : un pari mal
    forme (cles absentes) ne doit pas faire crasher la boucle d'alertes."""
    sel = r.get("sel") or r.get("choice") or ""
    with conn() as c:
        c.execute(
            """INSERT OR IGNORE INTO alert_log(created_at, rencid, choice, sport, match,
                                               league, sel, odd, book, p, ev, start_iso,
                                               pin_odd, pin_id, pin_age_s, pin_unverified,
                                               odd_scan, book_age_s, alt_line, pin_limit, tier, shadow,
                                               others, pin_move, pin_move_now, p_scan, margin,
                                               smarkets_p, smarkets_spread, smarkets_ev,
                                               shadow_reason)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (int(time.time()), r.get("rencid", 0), r.get("choice", ""),
             r.get("sport", ""), r.get("match", "?"), r.get("league", ""),
             sel, r.get("odd", 0), r.get("book", "?"), r.get("p", 0),
             r.get("ev", 0), r.get("start", ""), r.get("pin_odd"),
             r.get("pin_id"), r.get("pin_age_s"),
             None if r.get("pin_unverified") is None else int(bool(r["pin_unverified"])),
             r.get("odd_scan"), r.get("book_age_s"),
             None if r.get("alt_line") is None else int(bool(r["alt_line"])),
             r.get("pin_limit"), r.get("tier"), int(bool(shadow)),
             json.dumps(r["others"]) if r.get("others") else None,
             r.get("pin_move"), r.get("pin_move_now"), r.get("p_scan"), r.get("margin"),
             r.get("smarkets_p"), r.get("smarkets_spread"), r.get("smarkets_ev"),
             r.get("shadow_reason")))


def save_pending_alert(key, r):
    """Persiste une alerte cliquable (survit au redemarrage du bot)."""
    try:
        payload = json.dumps(r, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return
    with conn() as c:
        c.execute(
            "INSERT OR REPLACE INTO pending_alerts(key, payload, created_at, bet_id) "
            "VALUES (?,?,?,NULL)", (key, payload, int(time.time())))
        c.execute(
            "DELETE FROM pending_alerts WHERE key NOT IN ("
            " SELECT key FROM pending_alerts ORDER BY created_at DESC LIMIT 400)")


def get_pending_alert(key):
    """Retourne (payload, bet_id) pour une cle d'alerte, ou (None, None)."""
    with conn() as c:
        row = c.execute(
            "SELECT payload, bet_id FROM pending_alerts WHERE key=?",
            (key,)).fetchone()
    if not row:
        return None, None
    try:
        r = json.loads(row["payload"])
    except (TypeError, ValueError):
        r = None
    return r, row["bet_id"]


def mark_pending_taken(key, bet_id):
    """Marque l'alerte comme deja convertie en pari (clic idempotent)."""
    with conn() as c:
        c.execute("UPDATE pending_alerts SET bet_id=? WHERE key=?",
                  (bet_id, key))


def policy_rows():
    """Lignes servant a estimer le CLV par segment (alertes live ET shadow).

    Inclut aussi les candidats ANJ de probe_log au niveau alerte (ev >= min_ev) :
    le flux multi-book n'en retient qu'un par selection, donc sans eux les books
    ANJ n'accumuleraient jamais assez d'observations pour etre evalues. Les
    probes sous min_ev sont ecartees (population differente, CLV biaise)."""
    with conn() as c:
        row = c.execute("SELECT value FROM settings WHERE key='min_ev'").fetchone()
        try:
            min_ev = float(row["value"]) if row and row["value"] not in (None, "") else 2.0
        except (TypeError, ValueError):
            min_ev = 2.0
        return [dict(r) for r in c.execute(
            """SELECT book, sport, choice, alt_line, clv, pin_move, pin_move_now, ev
               FROM alert_log WHERE clv IS NOT NULL AND COALESCE(clv_late, 0) = 0
               UNION ALL
               SELECT p.book, p.sport, p.choice, p.alt_line, p.clv, p.pin_move,
                      p.pin_move_now, p.ev
               FROM probe_log p
               WHERE p.clv IS NOT NULL AND COALESCE(p.clv_late, 0) = 0
                 AND p.ev >= ?
                 AND NOT EXISTS (
                     SELECT 1 FROM alert_log a
                     WHERE a.book = p.book AND a.match = p.match
                       AND a.choice = p.choice
                       AND COALESCE(a.start_iso, '') = COALESCE(p.start_iso, '')
                       AND a.clv IS NOT NULL AND COALESCE(a.clv_late, 0) = 0
                 )""", (min_ev,))]


def log_probe(r, ckey):
    """[probe-anj] Journalise un candidat ANJ sous le seuil. UNIQUE(ckey) : une ligne par
    (match, groupe de pari, book), meme apres un redemarrage. Retourne True si ecrit."""
    with conn() as c:
        cur = c.execute(
            """INSERT OR IGNORE INTO probe_log(created_at, rencid, choice, sport, match, league,
                   sel, odd, book, p, ev, start_iso, pin_odd, pin_id, pin_age_s, pin_limit,
                   alt_line, tier, ckey, others, pin_move)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (int(time.time()), 0, r.get("choice", ""), r.get("sport", ""), r.get("match", "?"),
             r.get("league", ""), r.get("sel") or r.get("choice") or "", r.get("odd", 0),
             r.get("book", "?"), r.get("p", 0), r.get("ev", 0), r.get("start", ""),
             r.get("pin_odd"), r.get("pin_id"), r.get("pin_age_s"), r.get("pin_limit"),
             None if r.get("alt_line") is None else int(bool(r["alt_line"])),
             r.get("tier"), ckey,
             json.dumps(r["others"]) if r.get("others") else None, r.get("pin_move")))
        return cur.rowcount > 0


# une alerte annulee n'est ecrite qu'une fois par (cle, raison) et par fenetre :
# une value qui oscille autour du seuil ne doit pas ecrire une ligne par cycle
# sur une base partagee en SMB.
_SKIP_TS = {}
SKIP_LOG_EVERY_S = 600


def log_skip(r, reason):
    """Trace une alerte DETECTEE mais NON ENVOYEE (audit). reason :
    'value' (EV retombee sous min_ev), 'stale' (cote book issue d'un cache de
    secours), 'missing' (selection retiree chez le book), 'send_error'."""
    ckey = r.get("ckey") or f"{r.get('match', '?')}|{r.get('choice', '?')}"
    k = (ckey, reason)
    now = time.time()
    last = _SKIP_TS.get(k)
    if last is not None and now - last < SKIP_LOG_EVERY_S:
        return
    if len(_SKIP_TS) > 5000:
        cutoff = now - SKIP_LOG_EVERY_S
        for kk in [x for x, t in _SKIP_TS.items() if t < cutoff]:
            _SKIP_TS.pop(kk, None)
    _SKIP_TS[k] = now
    try:
        with conn() as c:
            c.execute(
                """INSERT INTO alert_skipped(created_at, ckey, reason, sport, match,
                                             sel, book, odd_scan, odd_book, fair, ev)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (int(now), ckey, reason, r.get("sport", ""), r.get("match", "?"),
                 r.get("sel") or r.get("choice") or "", r.get("book", "?"),
                 r.get("odd_scan"), r.get("odd"), r.get("fair"), r.get("ev")))
    except Exception:
        pass


def alert_counts(since_ts=0):
    with conn() as c:
        row = c.execute(
            "SELECT COUNT(*) AS n, AVG(ev) AS avg_ev FROM alert_log "
            "WHERE created_at > ? AND COALESCE(shadow, 0) = 0",
            (since_ts,)).fetchone()
        sh = c.execute(
            "SELECT COUNT(*) AS n FROM alert_log "
            "WHERE created_at > ? AND COALESCE(shadow, 0) = 1",
            (since_ts,)).fetchone()
        out = dict(row)
        out["shadow_n"] = sh["n"] if sh else 0
        return out


def stats():
    with conn() as c:
        row = c.execute("""
            SELECT COUNT(*) AS n,
                   SUM(CASE WHEN status='won' THEN 1 ELSE 0 END) AS won,
                   SUM(CASE WHEN status='lost' THEN 1 ELSE 0 END) AS lost,
                   SUM(CASE WHEN status='void' THEN 1 ELSE 0 END) AS void,
                   SUM(CASE WHEN status!='open' THEN stake ELSE 0 END) AS staked,
                   SUM(CASE WHEN status!='open' THEN profit ELSE 0 END) AS profit,
                   SUM(CASE WHEN status='open' THEN 1 ELSE 0 END) AS open_n,
                   SUM(CASE WHEN status='open' THEN stake ELSE 0 END) AS open_stake,
                   AVG(CASE WHEN status!='open' THEN ev END) AS avg_ev
            FROM bets""").fetchone()
        return dict(row)
