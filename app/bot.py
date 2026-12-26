"""
Bot Telegram de value betting — V1.

- Moteur autonome (lecture directe des books + Pinnacle) -> alertes
- /stats    : bankroll, ROI, bilan
- /pending  : paris ouverts, reglement par boutons (Gagne/Perdu/Annule)
- /set      : parametres (min_ev, max_ev, min_liquidity, bankroll, hours, interval_min,
              sports, max_odds, tier1, ou_enabled)
- /pause /resume /scan /settings /help

Dedup : un pari (rencid:choice:book) n'alerte qu'une fois, sauf si EV +2 pts.
Le bankroll est "vivant" : chaque reglement l'ajuste, le Kelly suit.
"""

import asyncio
import faulthandler
import html
import logging
import logging.handlers
import os
import re
import sqlite3
import time
from datetime import datetime, timedelta, timezone

from telegram import (InlineKeyboardButton, InlineKeyboardMarkup,
                      KeyboardButton, ReplyKeyboardMarkup, Update)
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler,
                          ContextTypes, MessageHandler, filters)

import threading

import books
import db
import engine
import policy
import polymarket
import scanner
import settle
import smarkets

def _log_handlers():
    """Console + fichier `bot.log` dans le dossier de la DB (monte en bind).

    Les logs du conteneur ne sont lisibles que par `docker logs` cote NAS : ce
    fichier les rend consultables depuis la machine de dev, et sert de preuve
    d'heure de demarrage (`bot started | ...`) quand on doute qu'un redemarrage
    ait eu lieu. Rotation simple pour ne pas grossir sans fin.
    """
    handlers = [logging.StreamHandler()]
    try:
        d = os.path.dirname(db.DB_PATH) or "."
        os.makedirs(d, exist_ok=True)
        handlers.append(logging.handlers.RotatingFileHandler(
            os.path.join(d, "bot.log"), maxBytes=2_000_000, backupCount=3,
            encoding="utf-8"))
    except OSError:
        pass
    return handlers


logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                    handlers=_log_handlers())
# Empeche httpx/httpcore de logger les URLs Telegram contenant le token du bot
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
log = logging.getLogger("bot-ev")
_TAKING_KEYS = set()
_BG_TASKS = []


def _alert_start_ts(r):
    ts = r.get("start_ts")
    if ts:
        return ts
    raw = r.get("start") or ""
    return scanner.parse_pin_start(raw) if raw else None

TG_TOKEN = os.environ["TG_TOKEN"]
CHAT_ID = int(os.environ["TG_CHAT_ID"])
# Seul ce chat peut piloter le bot (commandes, boutons, texte). Sans ce filtre,
# n'importe qui connaissant le @nom du bot pouvait lancer /reset_db ou /set.
AUTH = filters.Chat(chat_id=CHAT_ID)
# pause avant de re-tenter une alerte annulee pour value disparue : la
# detection lit le scan de ligue Pinnacle (cache CDN jusqu'a 15 min), donc
# re-tenter tout de suite re-detecte et re-annule la meme fausse value.
ALERT_RETRY_COOLDOWN_S = 600


SETTABLE = {"min_ev", "bankroll", "hours", "interval_min", "sports", "max_odds", "tier1",
            "quiet", "min_surebet", "max_ev", "ou_enabled", "min_liquidity",
            "max_daily_pct", "dd_stop_pct", "policy_mode", "policy_thr", "policy_lcb_k",
            "policy_min_n", "probe_mult", "probe_min_stake", "probe_books", "probe_min_ev",
            "multi_book", "steam_min_move", "steam_max_move", "smarkets_veto_ev", "poly_veto_ev"}


def esc(s):
    return html.escape(str(s))


def fmt_start(iso):
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone()
        jours = ["Lun", "Mar", "Mer", "Jeu", "Ven", "Sam", "Dim"]
        jour = jours[dt.weekday()]
        return f"{jour} {dt.strftime('%d/%m à %H:%M')}"
    except (ValueError, AttributeError):
        return iso or "?"


# ================= alertes =================
SPORT_EMOJI = {"foot": "⚽", "tennis": "🎾", "basket": "🏀", "hockey": "🏒", "baseball": "⚾",
               "foot-us": "🏈", "volley": "🏐", "hand": "🤾", "mma": "🥋", "boxe": "🥊", "rugby": "🏉",
               "cs": "🎮"}

def _sel_line_label(choice):
    """Ligne de la selection O/U ou AH telle qu'elle apparait chez Pinnacle
    ('+13.5', '159.5'), pour que l'utilisateur retrouve la cote sur le site.
    None pour le marche principal (1N2 / moneyline)."""
    c = str(choice or "")
    m = re.match(r"^ou(-?[\d.]+)(over|under)$", c)
    if m:
        return f"{float(m.group(1)):g}"
    m = re.match(r"^ah(-?[\d.]+)(home|away)$", c)
    if m:
        v = float(m.group(1))
        if m.group(2) == "away":
            v = -v
        return f"{v:+g}"
    return None


def _pin_age_note(age, unverified=False):
    """Age REEL des donnees Pinnacle affichees (0 = lu a l'origine).
    On ne pretend jamais que la cote est live : au-dela de quelques secondes
    on l'ecrit, et si la relecture d'envoi a echoue on le dit aussi."""
    if unverified:
        return " · non revérifiée à l'envoi"
    if age is None:
        return ""
    try:
        age = float(age)
    except (TypeError, ValueError):
        return ""
    if age <= 20:
        return " · à jour"
    return f" · données il y a {int(age)}s"


def alert_text(r):
    # defensif (#10) : un pari mal forme ne doit jamais faire planter l'alerte
    suspect = "\n⚠️ <b>Attention : EV très élevée (>20%), vérifier la cote !</b>" if r.get("suspect") else ""
    emoji = SPORT_EMOJI.get(r.get("sport", ""), "🎯")
    pin_age = _pin_age_note(r.get("pin_age_s"), r.get("pin_unverified"))
    # ligne exacte de la selection : le pin affiche est celui de CETTE ligne,
    # pas forcement celui de la ligne principale du site (source de confusion
    # quand l'utilisateur compare avec la fiche Pinnacle).
    pin_odd = f"{r['pin_odd']:.2f}" if r.get("pin_odd") else "—"
    line_lbl = _sel_line_label(r.get("choice"))
    if line_lbl:
        pin_odd += f" (ligne {line_lbl})"
    pin_odd += pin_age
    alt_note = ("\n📏 <i>ligne alternative (pas la ligne principale Pinnacle)</i>"
                if r.get("alt_line") else "")
    stake = r.get("stake") or 0
    stake_txt = f"{stake:.1f} €".replace(".0 €", " €")
    book_name = esc(r.get("book", "?"))
    p = r.get("p") or 0
    fair = r.get("fair") or (1 / p if p else 0)

    tier_badge = " • <b>Tier 1</b>" if r.get("tier") == 1 else ""
    league_str = (f"\n🏆 <i>{esc(r['league'])}</i>{tier_badge}"
                  if r.get("league") else "")
    market_str = esc(r.get("market", ""))
    sel_str = esc(r.get("sel") or r.get("choice") or "?")
    # Un 1N2 affiche sans badge se confond avec un handicap sur la meme equipe
    # (vecu : "CD O'Higgins" @3.87 pris pour le meme pari que "CD O'Higgins +0.5"
    # @1.86). On nomme donc l'issue : victoire (le nul perd) vs match nul.
    choice = r.get("choice")
    if market_str in ("Vainqueur / Nul (1N2)", "Vainqueur (moneyline)"):
        if choice == "0":
            market_badge = " • <i>match nul</i>"
        elif choice in ("1", "2"):
            market_badge = " • <i>victoire</i>"
        else:
            market_badge = ""
    elif market_str and market_str != "Marche principal":
        market_badge = f" • <i>{market_str}</i>"
    else:
        market_badge = ""
    # fraicheur de la cote book : heure de la lecture reelle, ou mention
    # explicite si elle n'a pas pu etre revérifiée avant l'envoi
    book_ts = r.get("book_ts")
    if r.get("book_unverified"):
        book_note = "\n⏱️ <i>cote book non revérifiée à l'envoi</i>"
    elif book_ts:
        book_note = (f"\n⏱️ <i>cote book lue à "
                     f"{datetime.fromtimestamp(book_ts):%H:%M:%S}</i>")
    else:
        book_note = ""
    # liquidite Pinnacle : une limite faible signale une cote peu fiable (ligne
    # morte / marche confidentiel), meme si l'EV affichee est elevee.
    limit = r.get("pin_limit")
    limit_note = (f"\n💧 <i>limite Pinnacle : {limit:.0f} $</i>"
                  if limit else "")

    return (
        f"{emoji} <b>VALUE {r.get('sport', '').upper()}</b> • <b>+{r.get('ev', 0):.1f}% EV</b>{suspect}\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"🆚 <b>{esc(r.get('match', '?'))}</b>{league_str}\n"
        f"🕐 <i>{fmt_start(r.get('start', ''))}</i>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"🎯 <b>Sélection</b> : <b>{sel_str}</b>{market_badge}{alt_note}\n"
        f"🏦 <b>{book_name}</b> : <b>{r.get('odd', 0):.2f}</b>  <i>(fair: {fair:.2f} | pin: {pin_odd})</i>{book_note}{limit_note}\n"
        f"💶 <b>Mise conseillée</b> : <b>{stake_txt}</b>"
    )


def alert_keyboard(key, url=None, book="le book", pin_url=None):
    """Clavier d'une alerte. pin_url : lien vers la fiche Pinnacle du match
    (permet de verifier soi-meme la cote de reference)."""
    rows = []
    row = []
    if url:
        row.append(InlineKeyboardButton(f"🔗 Ouvrir {book}", url=url))
    row.append(InlineKeyboardButton("✅ J'ai parié", callback_data=f"take|{key}"))
    rows.append(row)
    row2 = []
    if pin_url:
        row2.append(InlineKeyboardButton("🔎 Cote Pinnacle", url=pin_url))
    row2.append(InlineKeyboardButton("🔄 Revérifier", callback_data=f"chk|{key}"))
    rows.append(row2)
    return InlineKeyboardMarkup(rows)


def recheck_text(r, book_odd, fair, started=False, pin_age=None, book_state=None,
                 pin_odd=None):
    """Message de reverification : cote du book et cote juste Pinnacle relues
    maintenant. L'EV est recalcule avec la proba Pinnacle ACTUELLE (1/fair) et
    compare a l'EV de l'alerte, pour voir si la value tient toujours.
    pin_odd = cote Pinnacle BRUTE (celle du site, marge incluse). On l'affiche
    a cote du juste pour que le controle soit verifiable : le juste est la
    cote brute repassee au de-margeur, pas un prix qu'on peut parier."""
    p_alert = r.get("p") or 0
    old_odd = r.get("odd") or 0
    lines = [f"🔄 <b>Revérification</b> — {esc(r.get('match', '?'))}",
             f"🎯 {esc(r.get('sel') or r.get('choice') or '?')} chez "
             f"<b>{esc(r.get('book', '?'))}</b>"]
    if book_odd:
        delta = (book_odd / old_odd - 1) * 100 if old_odd else 0
        lines.append(f"🏦 Cote book : <b>{book_odd:.2f}</b> "
                     f"<i>(alerte {old_odd:.2f}, {delta:+.1f}%)</i>")
    else:
        if book_state == "stale":
            reason = "lecture en échec, cache périmé : cote non affichée"
        elif book_state == "unavailable":
            reason = "book injoignable pour l'instant"
        elif book_state == "unknown":
            reason = "match non reconnu chez le book"
        else:
            reason = "retirée ou marché suspendu"
        lines.append(f"🏦 Cote book : <b>indisponible</b> <i>({reason})</i>")
    old_fair = (1 / p_alert) if p_alert else 0
    old_pin = r.get("pin_odd")
    if fair:
        raw = f" (brut {pin_odd:.2f})" if pin_odd else ""
        old = f"alerte {old_fair:.2f}"
        if old_pin:
            old += f" · brut {old_pin:.2f}"
        lines.append(f"📐 Pinnacle : juste <b>{fair:.2f}</b>{raw} "
                     f"<i>({old})</i>{_pin_age_note(pin_age)}")
    else:
        lines.append("📐 Pinnacle : <i>introuvable</i>")
    if book_odd and fair:
        p_now = 1 / fair
        ev_now = (p_now * book_odd - 1) * 100
        verdict = ("✅ toujours value" if ev_now >= 1 else
                   "⚠️ value quasi nulle" if ev_now >= 0 else
                   "❌ value disparue")
        lines.append(f"⚡ EV maintenant : <b>{ev_now:+.1f}%</b> → {verdict} "
                     f"<i>(alerte {r.get('ev', 0):+.1f}%)</i>")
    if started:
        lines.append("<i>⚠️ Match commencé : les cotes lues sont des cotes live, "
                     "non comparables à l'alerte.</i>")
    return "\n".join(lines)


def surebet_text(r):
    emoji = SPORT_EMOJI.get(r.get("sport", ""), "🎯")
    league_str = f"\n🏆 <i>{esc(r['league'])}</i>" if r.get("league") else ""
    lines = [
        f"{emoji}💎 <b>SUREBET GARANTI</b> • <b>+{r['profit']:.1f}% Profit</b>",
        "━━━━━━━━━━━━━━━━━━━━",
        f"🆚 <b>{esc(r['match'])}</b>{league_str}",
        f"🕐 <i>{fmt_start(r.get('start', ''))}</i>",
        "━━━━━━━━━━━━━━━━━━━━",
        f"📈 Marché : <b>{esc(r.get('market', 'Principal'))}</b>\n",
    ]
    for i, leg in enumerate(r["legs"], 1):
        frag = " ⚡ <b>(À placer en 1er)</b>" if leg.get("fragile") else ""
        lines.append(
            f"{i}️⃣ <b>{esc(leg['sel'])}</b> @ <b>{leg['odd']:.2f}</b> chez <b>{esc(leg['book'])}</b>{frag}\n"
            f"     ↳ Répartition : <b>{leg['stake_pct']:.1f}%</b> de la mise"
        )
    lines.append("")
    lines.append(f"💰 <b>Gain net garanti</b> : <b>+{r['profit']:.2f} €</b> pour 100 € misés")
    lines.append("💡 <i>Arrondis tes mises chez les books pour rester discret.</i>")
    return "\n".join(lines)


def surebet_keyboard(key, legs=None):
    rows = []
    if legs:
        link_row = []
        for leg in legs:
            url = leg.get("url")
            if url:
                link_row.append(InlineKeyboardButton(f"🔗 {leg['book']}", url=url))
        if link_row:
            rows.append(link_row)
    rows.append([InlineKeyboardButton("✅ J'ai pris le surebet", callback_data=f"sbtake|{key}")])
    return InlineKeyboardMarkup(rows)


# Les resultats du dernier scan, indexes par cle, pour retrouver le pari au clic
PENDING_ALERTS = {}


def remember_alert(key, r):
    """Stocke une alerte cliquable. Purge bornnee : les entrees les plus anciennes
    sont evincees au-dela de 400 (croissance sans limite sinon -> memoire + redemarrages)."""
    PENDING_ALERTS[key] = r
    if len(PENDING_ALERTS) > 400:
        for old in list(PENDING_ALERTS)[:len(PENDING_ALERTS) - 400]:
            PENDING_ALERTS.pop(old, None)

# Clavier permanent (sous la zone de saisie)
BTN_PENDING = "📋 Paris ouverts"
BTN_SETTLE = "🏁 Régler les scores"
BTN_STATS = "📊 Stats"
BTN_SETTINGS = "⚙️ Paramètres"
BTN_ROI = "📐 Signal du bot"
MAIN_KEYBOARD = ReplyKeyboardMarkup(
    [[KeyboardButton(BTN_PENDING), KeyboardButton(BTN_SETTLE)],
     [KeyboardButton(BTN_STATS), KeyboardButton(BTN_SETTINGS)],
     [KeyboardButton(BTN_ROI)]],
    resize_keyboard=True, is_persistent=True)


def _data_path(name):
    """Fichier du dossier de la DB (monte en bind : lisible depuis la machine
    de dev, contrairement aux logs du conteneur)."""
    return os.path.join(os.path.dirname(db.DB_PATH) or ".", name)


def _dump_stacks():
    """Ecrit la pile de tous les threads dans data/stacks.txt : c'est ce qui dit
    OU un cycle s'est fige, sans acces a `docker logs`."""
    try:
        path = _data_path("stacks.txt")
        with open(path, "w", encoding="utf-8") as f:
            f.write(datetime.now().strftime("%d/%m/%Y %H:%M:%S") + "\n")
            faulthandler.dump_traceback(file=f, all_threads=True)
        log.warning("piles des threads ecrites dans %s", path)
    except Exception:
        log.exception("dump stacks")


async def survival_loop(app):
    """2 min apres chaque alerte : re-lit la cote REELLE chez le book (snapshot frais).
    'Vivante' = la cote offre encore un EV >= 1% sur la proba de l'alerte."""
    while True:
        await asyncio.sleep(60)
        try:
            for a in db.alerts_needing_survival():
                try:
                    # les vieilles alertes peuvent avoir choice NULL : sans ce
                    # garde-fou la boucle plantait 6 fois par minute et ne
                    # rendait jamais de verdict (donc les relisait sans fin)
                    choice = a.get("choice") or ""
                    if choice.startswith("sb:") or (
                            choice not in ("1", "0", "2")
                            and not choice.startswith(("ou", "ah"))):
                        continue
                    if a["book"] not in engine.BOOKS_ACTIVE:
                        continue
                    dom, _, ext = a["match"].partition(" vs ")
                    fresh, _url = await asyncio.to_thread(
                        books.confirm_book, a["book"], a.get("sport", "foot"),
                        dom, ext, None, choice)
                    await asyncio.sleep(0.5)
                    if fresh is None:
                        db.set_survival(a["id"], None, False)   # cote retiree = morte
                        continue
                    residual_ev = a["p"] * fresh - 1 if a.get("p") else 0
                    db.set_survival(a["id"], fresh, residual_ev >= 0.01)
                except Exception:
                    log.exception("survival d'une alerte (book muet ?)")
        except Exception:
            log.exception("survival_loop")


async def _capture_clv(table, b, now_ts):
    """Capture CLV + cote book d'une ligne (bets ou alert_log)."""
    try:
        start_ts = datetime.fromisoformat(
            b["start_iso"].replace("Z", "+00:00")).timestamp()
    except (ValueError, AttributeError):
        return
    # fenetre de capture : de 15 min avant le coup d'envoi a 2h apres.
    # La boucle tourne toutes les 10 min, donc un tick tombe TOUJOURS dans les
    # 15 min precedant le coup d'envoi : une capture apres start = bot down ou
    # boucle bloquee, et la cote Pinnacle lue a ce moment est une cote LIVE,
    # pas la cloture -> on la marque clv_late (exclue des moyennes).
    late = 1 if now_ts > start_ts else 0
    if not (start_ts - 900 <= now_ts <= start_ts + 7200):
        # fenetre expiree (bot down au moment critique ?) : une DERNIERE
        # tentative de rattrapage, puis renoncement marque en base (sinon
        # la ligne serait rescannee pour toujours)
        if now_ts > start_ts + 7200:
            closing = await asyncio.to_thread(
                scanner.get_closing_odds, b["sport"],
                *b["match"].split(" vs ", 1), start_ts, b["choice"], b.get("pin_id"))
            await asyncio.sleep(1.0)
            if closing:
                clv = db.set_clv(table, b["id"], closing, b["odd"],
                                 clv_late=1)
                log.info("CLV rattrape %s #%d : cote %.2f vs cloture "
                         "%.2f -> %+.1f%% (tardif)", table, b["id"],
                         b["odd"], closing, clv)
            else:
                db.mark_clv_missed(table, b["id"])
                log.info("CLV renonce %s #%d : fenetre expiree, "
                         "cloture introuvable", table, b["id"])
        return
    closing = await asyncio.to_thread(
        scanner.get_closing_odds, b["sport"],
        *b["match"].split(" vs ", 1), start_ts, b["choice"], b.get("pin_id"))
    await asyncio.sleep(0.3 if table == "probe_log" else 1.0)
    # data secondaire : cote du book lui-meme avant le coup d'envoi
    # (apres, la ligne passe en live ou est suspendue). [probe-anj] : inutile pour probe_log
    # (evite une lecture de book par ligne et protege la fenetre de capture des vraies alertes)
    book_odd = None
    if now_ts <= start_ts and b.get("book") and table != "probe_log":
        # NB : parentheses obligatoires. `await f()[0]` indexe la coroutine
        # AVANT l'await -> TypeError, qui tuait toute la passe CLV.
        book_odd = (await asyncio.to_thread(
            books.confirm_book, b["book"], b["sport"],
            *b["match"].split(" vs ", 1), start_ts,
            b["choice"]))[0]
        await asyncio.sleep(0.5)
    if closing:
        clv = db.set_clv(table, b["id"], closing, b["odd"], book_odd,
                         clv_late=late)
        log.info("CLV %s #%d : cote %.2f vs cloture %.2f -> %+.1f%%%s%s",
                 table, b["id"], b["odd"], closing, clv,
                 f" (book {book_odd:.2f})" if book_odd else "",
                 " (tardif)" if late else "")
    elif book_odd:
        # la cloture Pinnacle n'est pas encore trouvee : on garde deja la
        # cote du book, la ligne sera retentee ensuite
        db.set_odd_close_book(table, b["id"], book_odd)


async def clv_loop(app):
    """Capture la cote de cloture Pinnacle (juste, Shin) au coup d'envoi des paris.
    Cadence adaptative : 20 s lorsqu'un match approche du coup d'envoi (< 10 min)
    — sur le tick rapide, seuls les matchs imminents (bets/alert_log) sont relus
    pour limiter les requetes et verrous SQLite — sinon passe complete toutes les 90 s."""
    sleep_s = 90
    last_full = 0.0
    while True:
        await asyncio.sleep(sleep_s)
        sleep_s = 90
        try:
            now_ts = datetime.now(timezone.utc).timestamp()
            full_pass = (now_ts - last_full) >= 85
            if full_pass:
                last_full = now_ts
            tables = ("bets", "alert_log", "probe_log") if full_pass else ("bets", "alert_log")
            for table in tables:
                rows = db.bets_needing_clv(table)
                rows.sort(key=lambda x: x.get("start_iso") or "")
                for b in rows:
                    near = False
                    try:
                        s_iso = b.get("start_iso") or ""
                        if s_iso:
                            st_ts = datetime.fromisoformat(s_iso.replace("Z", "+00:00")).timestamp()
                            near = (-60 <= st_ts - now_ts <= 600)
                            if near and table in ("bets", "alert_log"):
                                sleep_s = 20
                    except (ValueError, AttributeError):
                        pass
                    if not full_pass and not near:
                        continue
                    # isolation par ligne : un book muet ne doit pas bloquer
                    # la capture des autres paris de la meme passe
                    try:
                        await _capture_clv(table, b, now_ts)
                    except Exception:
                        log.exception("CLV %s #%s", table, b.get("id"))
        except Exception:
            log.exception("clv_loop")


WATCHDOG_ALERTED = set()
# (watchdog Coteur/websocket supprime : le moteur a son propre watchdog dans engine_loop)


async def daily_summary_loop(app):
    """Resume quotidien a 20h : activite du jour, bankroll, ROI simule."""
    while True:
        now = datetime.now()
        target = now.replace(hour=20, minute=0, second=0, microsecond=0)
        if target <= now:
            target += timedelta(days=1)
        await asyncio.sleep((target - now).total_seconds())
        try:
            dest = db.backup()
            if dest:
                log.info("backup DB -> %s", dest)
                backup_txt = f"💾 Sauvegarde DB : <code>{esc(dest)}</code>"
            else:
                backup_txt = "⚠️ Sauvegarde DB : échec"
            import time as _t
            day_ago = int(_t.time()) - 86400
            with db.conn() as c:
                taken_24h = c.execute(
                    "SELECT COUNT(*) AS n FROM bets WHERE created_at > ?", (day_ago,)).fetchone()["n"]
                settled = c.execute(
                    "SELECT COUNT(*) AS n, COALESCE(SUM(profit),0) AS p FROM bets "
                    "WHERE settled_at > ?", (day_ago,)).fetchone()
            alerts_24h = db.alert_counts(day_ago)
            br = float(db.get_setting("bankroll"))
            clv = db.clv_summary("alert_log")
            clv_txt = (f"CLV des alertes : {clv['avg_clv']:+.1f}% "
                       f"({clv['positive']}/{clv['n']} positifs)") if clv["n"] else "CLV : pas encore de donnees"
            # rappel des paris jamais regles (bankroll Kelly faussee sinon)
            overdue = db.open_bets_overdue(24)
            overdue_txt = ""
            if overdue:
                lines = "\n".join(
                    f"  • #{b['id']} {esc(b['sel'])} @ {b['odd']:.2f} chez "
                    f"{esc(b['book'])} — {esc(b['match'])[:38]}" for b in overdue[:8])
                more = f"\n  … et {len(overdue) - 8} autres" if len(overdue) > 8 else ""
                overdue_txt = (f"\n⚠️ <b>{len(overdue)} pari(s) à régler</b> "
                               f"(match joué depuis &gt; 24 h) :\n{lines}{more}\n"
                               f"→ /pending puis 🟢 / 🔴 / ⚪\n")
            await app.bot.send_message(
                CHAT_ID,
                f"🌙 <b>Resume du jour</b>\n\n"
                f"Alertes envoyees : {alerts_24h['n']} (EV moyen {alerts_24h['avg_ev'] or 0:+.1f}%)\n"
                f"Paris pris : {taken_24h}\n"
                f"Paris regles : {settled['n']} ({settled['p']:+.2f} €)\n"
                f"💰 Bankroll : <b>{br:.2f} €</b>\n"
                f"{backup_txt}\n"
                f"{overdue_txt}\n"
                f"📐 {clv_txt}",
                parse_mode="HTML")
        except Exception:
            log.exception("daily_summary_loop")


async def auto_settle_loop(app):
    """Reglement automatique des paris termines toutes les 10 min via ESPN.
    (Le watchdog du moteur est gere par engine_loop, en un seul endroit.)"""
    while True:
        await asyncio.sleep(600)
        # --- Règlement auto ---
        try:
            settled_list = await asyncio.to_thread(settle.settle_open_bets)
            for bet, outcome, profit, (sh, sa) in settled_list:
                emo = {"won": "🟢 GAGNÉ", "lost": "🔴 PERDU", "void": "⚪ ANNULÉ"}.get(outcome, "⚪")
                br = float(db.get_setting("bankroll"))
                msg = (
                    f"{emo} — <b>Pari #{bet['id']} réglé automatiquement</b>\n\n"
                    f"🆚 <b>{esc(bet['match'])}</b> ({sh} - {sa})\n"
                    f"🎯 {esc(bet['sel'])} @ {bet['odd']:.2f} chez <b>{esc(bet['book'])}</b>\n"
                    f"💶 Mise : {bet['stake']:.1f} €  →  <b>{profit:+.2f} €</b>\n"
                    f"💰 Nouveau bankroll : <b>{br:.2f} €</b>"
                )
                await app.bot.send_message(CHAT_ID, msg, parse_mode="HTML")
        except Exception:
            log.exception("auto_settle_loop")


# ================= moteur temps reel =================
ENGINE = None        # instance Engine (moteur autonome)
MAIN_LOOP = None     # event loop asyncio principal (pour les callbacks du thread WS)


def _quiet_hour(txt):
    """'23' / '23:00' / '23h' -> 23. None si illisible."""
    m = re.match(r"^(\d{1,2})(?::\d{1,2})?h?$", (txt or "").strip().lower())
    return int(m.group(1)) if m and 0 <= int(m.group(1)) <= 23 else None


def in_quiet_hours():
    """True si on est dans la plage de silence configuree.
    Accepte '23-8' et '23:00-07:00'. '0' ou vide = desactive."""
    q = (db.get_setting("quiet") or "").strip()
    if not q or q == "0" or "-" not in q:
        return False
    start_h = _quiet_hour(q.split("-")[0])
    end_h = _quiet_hour(q.split("-")[1])
    if start_h is None or end_h is None:
        return False
    h = datetime.now().hour
    if start_h <= end_h:
        return start_h <= h < end_h
    return h >= start_h or h < end_h   # plage qui traverse minuit (23-8)


def on_live_value(r):
    """Callback du moteur (thread polling) -> planifie l'alerte sur la loop asyncio."""
    if db.get_setting("paused") == "1" or in_quiet_hours():
        return
    asyncio.run_coroutine_threadsafe(send_live_alert(r), MAIN_LOOP)


def on_system_msg(text):
    """Message systeme du moteur (sante des books), depuis le thread polling.
    Meme filtrage que les alertes : rien pendant une pause ou les heures calmes."""
    if db.get_setting("paused") == "1" or in_quiet_hours():
        return
    asyncio.run_coroutine_threadsafe(_send_system(text), MAIN_LOOP)


async def _send_system(text):
    try:
        await APP.bot.send_message(CHAT_ID, text, parse_mode="HTML")
    except Exception:
        log.exception("send system msg")


def _refresh_alert_quote(r):
    """Relit Pinnacle ET le book juste avant l'envoi d'une alerte : la cote
    affichee est celle qui existe MAINTENANT, pas celle du scan moteur (qui
    peut avoir plusieurs minutes).
    Avec pin_id : lecture de l'endpoint PAR MATCH (une seule photo fraiche du
    seul match concerne).
    Met a jour odd / p / fair / pin_odd / ev / pin_age_s / book_ts.
    Retourne False (alerte annulee) si la selection a disparu (marche retire /
    match commence), si la cote du book ne peut pas etre confirmee sur une
    lecture reelle (cache de secours perime), ou si la value est tombee sous le
    seuil min_ev : on n'envoie jamais un pari dont l'avantage n'existe plus.
    Si la lecture est impossible (reseau), on garde les cotes connues et on
    marque l'alerte 'non revérifiée' plutot que de la faire passer pour fraiche.
    """
    sport = r.get("sport")
    if sport not in scanner.SPORTS:
        return True
    m_parts = r.get("match", "").split(" vs ", 1)
    if len(m_parts) != 2:
        return True
    ts = r.get("start_ts") or scanner.parse_pin_start(r.get("start", ""))
    # Relecture de la cote du BOOK juste avant l'envoi : ce qui est affiche est
    # ce qui est reellement disponible maintenant, pas la cote du scan moteur.
    # odd_scan garde la cote du scan : si elle differe de odd, la relecture a
    # corrige une cote deja perimee (audit chiffre, plus besoin de supposer).
    if r.get("odd_scan") is None:
        r["odd_scan"] = r.get("odd")
    book = r.get("book")
    if book:
        try:
            book_odd, _u, book_state = books.confirm_book(
                book, sport, m_parts[0], m_parts[1], ts, r.get("choice"),
                force=True, detail=True)
        except books.BookUnavailable:
            book_odd, book_state = None, "unavailable"
        except Exception:
            log.exception("refresh book alerte")
            book_odd, book_state = None, "unknown"
        if book_state == "stale":
            # la lecture a echoue : la seule cote disponible vient d'un cache
            # de secours, potentiellement vieux de plusieurs minutes. On refuse
            # de la presenter comme la cote du moment.
            info = books.last_serve_stale() or {}
            log.info("alerte annulee, cote book perimee (%ss de cache) : %s %s",
                     int(info.get("age") or 0), r.get("match"),
                     r.get("sel") or r.get("choice"))
            r["_skip"] = "stale"
            return False
        if book_odd and book_odd > 1.01:
            r["odd"] = book_odd
            r["book_ts"] = time.time()
            r["book_unverified"] = False
        elif book_state == "missing":
            # le match est bien la, mais la selection n'existe plus : la cote
            # affichee par le scan moteur n'est plus disponible
            log.info("alerte annulee, selection retiree chez %s : %s %s",
                     book, r.get("match"), r.get("sel") or r.get("choice"))
            r["_skip"] = "missing"
            return False
        else:
            # book illisible / match non reconnu : on REFUSE d'alerter sur des donnees non verifiees
            log.info("alerte annulee, book non confirme (%s) : %s %s",
                     book_state, r.get("match"), r.get("sel") or r.get("choice"))
            r["_skip"] = f"book_{book_state}"
            return False
    pin_id = r.get("pin_id")
    try:
        q = scanner.get_pin_quote(sport, m_parts[0], m_parts[1], ts,
                                  r.get("choice"), pin_id=pin_id)
    except Exception:
        log.exception("refresh quote alerte")
        r["_skip"] = "pin_error"
        return False
    if not q:
        log.info("alerte annulee, selection absente chez Pinnacle : %s %s",
                 r.get("match"), r.get("sel") or r.get("choice"))
        r["_skip"] = "pin_missing"
        return False
    # Verifier la fraicheur de la cote Pinnacle relue (max 30 s)
    pin_age = q.get("age")
    if pin_age is not None and pin_age > 30:
        log.info("alerte annulee, cote Pinnacle trop ancienne (%.0fs > 30s) : %s %s",
                 pin_age, r.get("match"), r.get("sel") or r.get("choice"))
        r["_skip"] = "pin_stale"
        return False
    p_scan = r.get("p_scan") or r.get("p")
    r["p_scan"] = p_scan
    r["pin_odd"] = q["odd"]
    r["p"] = q["p"]
    r["fair"] = 1 / q["p"]
    r["ev"] = (q["p"] * (r.get("odd") or 0) - 1) * 100
    r["pin_ts"] = time.time()
    r["pin_age_s"] = q.get("age")
    if p_scan:
        r["pin_move_now"] = round((q["p"] / p_scan - 1) * 100, 3)
    if r.get("pin_ref_p"):
        r["pin_move"] = round((q["p"] / r["pin_ref_p"] - 1) * 100, 3)
    if q.get("margin") is not None:
        r["margin"] = q["margin"]
    if q.get("limit") is not None:
        r["pin_limit"] = q["limit"]
    r["pin_unverified"] = False
    if q.get("mid"):
        r["pin_id"] = q["mid"]
    if q.get("url"):
        r["pin_url"] = q["url"]
    # seuil de value de l'utilisateur : sous ce seuil, l'alerte n'a plus lieu
    # d'etre (elle a ete produite sur une cote Pinnacle plus ancienne)
    try:
        min_ev = float(db.get_setting("min_ev") or 0)
    except (TypeError, ValueError):
        min_ev = 0.0
    if r["ev"] < min_ev:
        log.info("alerte annulee, value disparue : %s %s (EV %.1f%% < %.1f%%)",
                 r.get("match"), r.get("sel") or r.get("choice"), r["ev"], min_ev)
        r["_skip"] = "value"
        return False
    # Confirmation gratuite Smarkets Exchange (best-effort : ne bloque jamais sur erreur)
    try:
        sq = smarkets.get_quote(sport, m_parts[0], m_parts[1], ts, r.get("choice"))
        if sq and sq.get("p"):
            r["smarkets_p"] = sq["p"]
            r["smarkets_fair"] = sq["fair"]
            r["smarkets_spread"] = sq["spread"]
            r["smarkets_ev"] = round((sq["p"] * (r.get("odd") or 0) - 1) * 100, 2)
    except Exception:
        log.debug("smarkets confirm error", exc_info=True)
    # Confirmation gratuite Polymarket (marches majeurs NBA/NFL/EPL/UCL/UFC)
    try:
        pq = polymarket.get_quote(sport, m_parts[0], m_parts[1], ts, r.get("choice"))
        if pq and pq.get("p"):
            r["poly_p"] = pq["p"]
            r["poly_fair"] = pq["fair"]
            r["poly_ev"] = round((pq["p"] * (r.get("odd") or 0) - 1) * 100, 2)
    except Exception:
        log.debug("polymarket confirm error", exc_info=True)
    return True


def _steam_min_setting():
    v = db.get_setting("steam_min_move")
    return 0.5 if v in (None, "") else float(v)


POLICY = policy.Cache(db.policy_rows, steam_getter=_steam_min_setting)


def _fade_collect(r):
    """Mode OMBRE : pour une alerte Mystake a 2 issues, lit chez les books francais la
    cote de l'AUTRE cote (meme ligne) et la journalise. Aucune alerte, aucune mise.
    Le CLV de ce pari se calcule hors ligne avec la cloture deja capturee."""
    try:
        if r.get("book") != "Mystake":
            return
        draw = scanner.SPORTS[r["sport"]]["draw"]
        opp = policy.opposite_choice(r.get("choice"), draw)
        if not opp or not r.get("p"):
            return
        dom, ext = r["match"].split(" vs ", 1)
        start_ts = r.get("start_ts")
        if not start_ts:
            start_ts = datetime.fromisoformat(r["start"].replace("Z", "+00:00")).timestamp()
        for bk in engine.BOOKS_ACTIVE:
            if bk == "Mystake":
                continue
            odd, _url = books.confirm_book(bk, r["sport"], dom, ext, start_ts, opp)
            if odd:
                db.log_fade({"match": r["match"], "start_iso": r.get("start"),
                             "sport": r["sport"], "src_choice": r["choice"],
                             "src_book": r["book"], "src_odd": r["odd"], "p_src": r["p"],
                             "opp_choice": opp, "fb_book": bk, "fb_odd": odd})
    except Exception:
        log.exception("fade_collect (non bloquant)")


async def send_live_alert(r):
    app = APP
    import hashlib
    if r.get("surebet"):
        try:
            raw_key = r.get("sb_key", "")
            key = "sb_" + hashlib.md5(raw_key.encode("utf-8")).hexdigest()[:16]
            remember_alert(key, r)
            await app.bot.send_message(CHAT_ID, surebet_text(r), parse_mode="HTML",
                                       disable_web_page_preview=True,
                                       reply_markup=surebet_keyboard(key, legs=r.get("legs", [])))
            log.info("surebet: %s +%.1f%%", r.get("match", "?"), r.get("profit", 0))
        except Exception:
            log.exception("send surebet")
        return
    # Cote Pinnacle relue au dernier moment (la lecture du moteur peut avoir
    # jusqu'a ~2 min) : la cote affichee et l'EV sont ainsi a jour. Si la value
    # a disparu, l'alerte n'est pas envoyee.
    if not await asyncio.to_thread(_refresh_alert_quote, r):
        # Alerte DETECTEE mais annulee avant envoi : on libere le verrou
        # anti-doublon (sinon le match restait muet a vie, meme si la value
        # revenait) et on trace la raison en base pour l'audit.
        if ENGINE:
            ENGINE.release(r.get("ckey"),
                           cooldown=(ALERT_RETRY_COOLDOWN_S
                                     if r.get("_skip") in ("value", "missing") else 0))
        db.log_skip(r, r.get("_skip") or "cancelled")
        return
    # --- politique de selection par CLV observe (policy.py) ---
    note = ""
    try:
        st = db.all_settings()
        dec, info = policy.decide(POLICY.get(), r, st)
        if dec != "live" or st.get("policy_mode") != "off":
            bankroll = max(0.0, float(st.get("bankroll", 300) or 300) - db.open_exposure())
            r["stake"] = policy.stake_for(
                dec, info, r["p"], r["odd"], bankroll, r["ev"],
                scanner.compute_stake,
                probe_mult=float(st.get("probe_mult", 0.25) or 0.25),
                probe_min_stake=float(st.get("probe_min_stake", 0.5) or 0.5))
        if dec == "shadow":
            r["shadow_reason"] = info.get("reason")
            db.log_alert(r, shadow=1)       # journalisee : le CLV continue d'etre mesure
            rsn = f" [{info['reason']}]" if info.get("reason") else ""
            log.info("alerte OMBRE%s (segment %s, CLV attendu %s, n=%s, pm=%s) : %s",
                     rsn, info.get("key"), None if info.get("post") is None else f"{info['post']:+.1f}%",
                     info.get("n"), r.get("pin_move"), r.get("match", "?"))
            await asyncio.to_thread(_fade_collect, r)
            return
        if dec == "probe":
            note = ("\n🧪 <i>Probe : segment/book sans historique, mise réduite "
                    f"(n={info.get('n', 0)})</i>")
        elif info.get("post") is not None:
            reg = " [steam]" if info.get("regime") == "steam" else ""
            note = (f"\n📊 <i>Segment {'/'.join(map(str, info['key']))}{reg} : CLV attendu "
                    f"{info['post']:+.1f}% (n={info['n']})</i>")
        if r.get("pin_move") is not None and r["pin_move"] >= 0.5:
            note += f"\n🚀 <i>Steam Pinnacle : {r['pin_move']:+.1f}%</i>"
        if r.get("smarkets_p") and r.get("smarkets_spread") is not None and r["smarkets_spread"] <= 0.05:
            note += (f"\n⚖️ <i>Smarkets fair {r['smarkets_fair']:.2f} "
                     f"(EV {r['smarkets_ev']:+.1f}%, spread {r['smarkets_spread']*100:.1f}%)</i>")
        if r.get("poly_p"):
            note += f"\n🟣 <i>Polymarket fair {r['poly_fair']:.2f} (EV {r['poly_ev']:+.1f}%)</i>"
        if r.get("others"):
            top_o = sorted(r["others"].items(), key=lambda kv: -kv[1])[:3]
            note += "\n📚 <i>Autres : " + ", ".join(f"{esc(b)} {v:.2f}" for b, v in top_o) + "</i>"
    except Exception:
        log.exception("policy (alerte envoyee sans filtre)")
    # [multi-book] meme issue alertee chez 2 books : la mise Kelly est PARTAGEE (sinon l'exposition
    # a une seule issue doublerait pour un edge inchange)
    try:
        if (r.get("split") or 1) > 1 and r.get("stake"):
            r["stake"] = scanner.split_stake(r["stake"], r["split"])
            note += (f"\n🔀 <i>Même sélection alertée chez {r['split']} books : mise partagée.</i>")
    except Exception:
        log.exception("split mise")
    # age reel de la cote book affichee au moment de l'envoi (0 = relue juste
    # avant ; None = non revérifiée, on garde la cote du scan moteur)
    if r.get("book_ts"):
        r["book_age_s"] = round(time.time() - r["book_ts"], 1)
    raw_key = f"{r.get('match', '?')}:{r.get('choice', '?')}:{r.get('book', '?')}"
    key = hashlib.md5(raw_key.encode("utf-8")).hexdigest()[:16]
    remember_alert(key, r)
    try:
        await app.bot.send_message(
            CHAT_ID, alert_text(r) + note, parse_mode="HTML",
            disable_web_page_preview=True,
            reply_markup=alert_keyboard(key, url=r.get("url"),
                                        book=esc(r.get("book", "?")),
                                        pin_url=r.get("pin_url")))
        db.log_alert(r)   # journal pour le suivi CLV (defensif aussi, #10)
        if r.get("book") == "Mystake":
            await asyncio.to_thread(_fade_collect, r)
        log.info("alerte: %s %s EV %.1f%% chez %s",
                 r.get("match", "?"), r.get("sel") or r.get("choice") or "?",
                 r.get("ev", 0), r.get("book", "?"))
    except Exception:
        log.exception("send live alert")
        # l'envoi a echoue (reseau Telegram) : la value existe toujours, on
        # libere le verrou pour retenter au cycle suivant
        if ENGINE:
            ENGINE.release(r.get("ckey"))
        db.log_skip(r, "send_error")


async def engine_loop(app):
    """Boucle du moteur autonome : polling books + Pinnacle, sans Coteur."""
    global ENGINE
    try:
        await app.bot.send_message(
            CHAT_ID, "🤖 Bot EV demarre (lecture DIRECTE des books, sans intermediaire). /help",
            reply_markup=MAIN_KEYBOARD)
    except Exception:
        log.exception("message de demarrage")   # pas de crash du moteur si Telegram rame
    ENGINE = engine.Engine(on_live_value, db.all_settings, on_system=on_system_msg)

    def interval():
        # Reglage dynamique via /set interval_min (en minutes, ex: 1 -> 60s, 0.5 -> 30s)
        try:
            val = float(db.get_setting("interval_min") or 1)
            # Cap max 180s pour garantir la reactivite meme si un ancien reglage '10' persiste
            sec = min(val * 60, 180) if val <= 60 else val
            return max(20, int(sec))
        except (TypeError, ValueError):
            return 45

    def runner():
        ENGINE.run_forever(interval)

    engine_thread = threading.Thread(target=runner, daemon=True)
    engine_thread.start()
    boot = datetime.now(timezone.utc)
    # watchdog : moteur silencieux >15 min, thread mort (crash silencieux)
    # ou aucun cycle depuis le demarrage -> alerte Telegram
    while True:
        await asyncio.sleep(300)
        try:
            if not engine_thread.is_alive():
                await app.bot.send_message(
                    CHAT_ID, "🚨 <b>Moteur plante (thread mort)</b>\nTentative de relance...",
                    parse_mode="HTML")
                engine_thread = threading.Thread(target=runner, daemon=True)
                engine_thread.start()
                continue
            if ENGINE.last_cycle is None:
                # thread vivant mais aucun cycle depuis le demarrage (bloque ?)
                if ((datetime.now(timezone.utc) - boot).total_seconds() > 900
                        and "engine_boot" not in WATCHDOG_ALERTED):
                    WATCHDOG_ALERTED.add("engine_boot")
                    await app.bot.send_message(
                        CHAT_ID, "⚠️ Le moteur n'a boucle aucune fois depuis le demarrage.")
                continue
            silent = (datetime.now(timezone.utc) - ENGINE.last_cycle).total_seconds()
            if silent > 900 and "engine" not in WATCHDOG_ALERTED:
                WATCHDOG_ALERTED.add("engine")
                stuck = ENGINE.cycle_age()
                if stuck and stuck > 900:
                    # cycle fige : sans ca le verrou restait pris a vie et le
                    # bot repondait a Telegram sans plus jamais scanner
                    _dump_stacks()
                    freed = ENGINE.force_unlock()
                    await app.bot.send_message(
                        CHAT_ID,
                        f"⚠️ <b>Cycle bloqué depuis {int(stuck // 60)} min</b>\n"
                        f"Verrou {'libéré' if freed else 'déjà libre'} : le moteur "
                        "repart. Piles des threads dans <code>data/stacks.txt</code>.",
                        parse_mode="HTML")
                else:
                    await app.bot.send_message(
                        CHAT_ID, "⚠️ Moteur silencieux depuis 15 min, verifier les logs.")
            elif silent < 900 and "engine" in WATCHDOG_ALERTED:
                WATCHDOG_ALERTED.discard("engine")
                await app.bot.send_message(CHAT_ID, "✅ Moteur de nouveau actif.")
            if silent < 900:
                WATCHDOG_ALERTED.discard("engine_boot")   # moteur demarre : flag obsolete
        except Exception:
            log.exception("engine watchdog")


# ================= boutons =================
async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not q.message or q.message.chat_id != CHAT_ID:
        await q.answer()          # silence : on ne revele rien a un tiers
        log.warning("callback refuse (chat %s)", getattr(q.message, "chat_id", None))
        return
    await q.answer()
    parts = q.data.split("|")
    action = parts[0]

    if action == "chk":
        key = parts[1]
        r = PENDING_ALERTS.get(key)
        if not r:
            await q.message.reply_text(
                "⚠️ <i>Alerte expirée (bot redémarré), repasser par /scan.</i>",
                parse_mode="HTML")
            return
        m_parts = r.get("match", "").split(" vs ", 1)
        if len(m_parts) != 2:
            await q.message.reply_text("⚠️ <i>Match illisible.</i>", parse_mode="HTML")
            return
        dom, ext = m_parts[0], m_parts[1]
        start_ts = r.get("start_ts") or scanner.parse_pin_start(r.get("start", ""))
        started = bool(start_ts and time.time() > start_ts)

        def _recheck():
            try:
                odd, _url, b_state = books.confirm_book(
                    r["book"], r["sport"], dom, ext, start_ts, r.get("choice"),
                    force=True, detail=True)
            except books.BookUnavailable:
                odd, b_state = None, "unavailable"
            except Exception:
                log.exception("recheck book")
                odd, b_state = None, "unknown"
            try:
                q = scanner.get_pin_quote(r["sport"], dom, ext, start_ts,
                                          r.get("choice"), pin_id=r.get("pin_id"))
            except Exception:
                log.exception("recheck pinnacle")
                q = None
            if q:
                return odd, 1 / q["p"], q.get("age"), b_state, q.get("odd")
            return odd, None, None, b_state, None

        book_odd, fair, pin_age, b_state, pin_odd = await asyncio.to_thread(_recheck)
        await q.message.reply_text(
            recheck_text(r, book_odd, fair, started=started, pin_age=pin_age,
                         book_state=b_state, pin_odd=pin_odd),
            parse_mode="HTML", disable_web_page_preview=True)
        return

    if action == "take":
        key = parts[1]
        if key in _TAKING_KEYS:
            return
        r = PENDING_ALERTS.get(key)
        if not r:
            await q.edit_message_text(q.message.text_html + "\n\n⚠️ <i>Expire (bot redemarre), repasser par /scan.</i>",
                                      parse_mode="HTML")
            return
        start_ts = _alert_start_ts(r)
        if start_ts and time.time() >= start_ts:
            await q.edit_message_text(
                q.message.text_html + "\n\n⚠️ <i>Match déjà commencé : pari non enregistré.</i>",
                parse_mode="HTML", disable_web_page_preview=True,
                reply_markup=InlineKeyboardMarkup([]))
            return
        if not r.get("stake") or r["stake"] <= 0:
            await q.edit_message_text(
                q.message.text_html + "\n\n⚠️ <i>Mise nulle : rien n'a ete loge.</i>",
                parse_mode="HTML", disable_web_page_preview=True)
            return
        _TAKING_KEYS.add(key)
        try:
            m_parts = r.get("match", "").split(" vs ", 1)
            if len(m_parts) == 2:
                dom, ext = m_parts[0], m_parts[1]
                # Selection deja pariee sur ce match : plus de refus — on propose la
                # meilleure selection ENCORE DISPONIBLE du meme type de pari (autre
                # issue du 1N2/ML, autre ligne Over/Under, autre book). Les paris sur
                # un meme match restent autorises tant que la selection differe ;
                # seul le doublon exact d'une selection deja pariee est evite.
                existing = db.has_bet_for_match(
                    dom, ext, choice=r.get("choice"), start_iso=r.get("start"),
                    book=(r.get("book") if db.get_setting("multi_book") == "1" else None))
                if existing:
                    note = (f"\n\nℹ️ <i>Sélection déjà pariée : #{existing['id']} "
                            f"({esc(existing['sel'])} @ {existing['odd']:.2f} chez "
                            f"{esc(existing['book'])}).</i>")
                    alt = None
                    if ENGINE is not None:
                        alt = await asyncio.to_thread(
                            ENGINE.best_alternative, r.get("sport", "foot"),
                            dom, ext, r.get("start_ts"), r.get("choice"))
                    if alt:
                        import hashlib
                        alt_key = hashlib.md5(
                            f"{alt['match']}:{alt['choice']}:{alt['book']}"
                            .encode("utf-8")).hexdigest()[:16]
                        remember_alert(alt_key, alt)
                        await q.edit_message_text(
                            q.message.text_html + note +
                            "\n➡️ <b>Meilleure sélection encore disponible sur ce match :</b>",
                            parse_mode="HTML", disable_web_page_preview=True)
                        await context.bot.send_message(
                            CHAT_ID, alert_text(alt), parse_mode="HTML",
                            disable_web_page_preview=True,
                            reply_markup=alert_keyboard(alt_key, url=alt.get("url"),
                                                        book=esc(alt.get("book", "?")),
                                                        pin_url=alt.get("pin_url")))
                    else:
                        await q.edit_message_text(
                            q.message.text_html + note +
                            "\n<i>Aucune autre sélection EV+ disponible sur ce match "
                            "pour l'instant.</i>",
                            parse_mode="HTML", disable_web_page_preview=True)
                    return
            bet_id = db.add_bet(r, r["stake"])
            PENDING_ALERTS.pop(key, None)
            stake_txt = f"{r['stake']:.1f} €".replace(".0 €", " €")
            # pas de boutons de reglement ici : le match n'est pas joue a la prise
            # du pari, ils ne serviraient jamais. Le reglement se fait via /pending,
            # /settle (auto ESPN) ou le rappel du resume quotidien. Clavier vide =
            # retire aussi les boutons d'alerte (deja pris, le lien book est obsolete).
            await q.edit_message_text(
                q.message.text_html + f"\n\n✅ <b>Pari #{bet_id} enregistré ({stake_txt})</b>",
                parse_mode="HTML", disable_web_page_preview=True,
                reply_markup=InlineKeyboardMarkup([]))
        finally:
            _TAKING_KEYS.discard(key)

    elif action == "sbtake":
        key = parts[1]
        if key in _TAKING_KEYS:
            return
        r = PENDING_ALERTS.get(key)
        if not r:
            await q.edit_message_text(q.message.text_html + "\n\n⚠️ <i>Expire (bot redemarre).</i>",
                                      parse_mode="HTML", disable_web_page_preview=True)
            return
        start_ts = _alert_start_ts(r)
        if start_ts and time.time() >= start_ts:
            await q.edit_message_text(
                q.message.text_html + "\n\n⚠️ <i>Match déjà commencé : surebet non enregistré.</i>",
                parse_mode="HTML", disable_web_page_preview=True,
                reply_markup=InlineKeyboardMarkup([]))
            return
        _TAKING_KEYS.add(key)
        try:
            import math
            bankroll = float(db.get_setting("bankroll"))
            total = round(min(0.02 * bankroll, 100), 0)   # 2% du bankroll, cap 100 EUR
            stakes = [float(math.floor(total * leg["stake_pct"] / 100)) for leg in r["legs"]]
            if any(s < 1 for s in stakes):
                await q.edit_message_text(
                    q.message.text_html +
                    f"\n\n⚠️ <i>Bankroll trop faible : une mise tomberait a 0 €. "
                    f"Rien n'a ete loge — place-le manuellement via /bet si tu y tiens.</i>",
                    parse_mode="HTML", disable_web_page_preview=True)
                return
            lines = []
            for leg, stake in zip(r["legs"], stakes):
                bet = {"rencid": r["rencid"], "choice": f"sb:{leg['choice']}",
                       "sport": r["sport"], "match": r["match"], "league": r["league"],
                       "sel": f"[SB] {leg['sel']}", "odd": leg["odd"], "book": leg["book"],
                       "p": 0, "ev": r["profit"], "start": r.get("start", "")}
                bid = db.add_bet(bet, stake)
                lines.append(f"  #{bid} {esc(leg['sel'])} @ {leg['odd']:.2f} ({leg['book']}) — {stake:.0f} €")
            PENDING_ALERTS.pop(key, None)
            await q.edit_message_text(
                q.message.text_html +
                f"\n\n✅ <b>Surebet pris</b> (total {sum(stakes):.0f} €) :\n" + "\n".join(lines) +
                f"\n<i>Reglement via /pending (une jambe gagne, l'autre perd).</i>",
                parse_mode="HTML", disable_web_page_preview=True,
                reply_markup=InlineKeyboardMarkup([]))
        finally:
            _TAKING_KEYS.discard(key)

    elif action == "settle":
        bet_id, status = int(parts[1]), parts[2]
        bet = db.get_bet(bet_id)
        if not bet or bet["status"] != "open":
            await q.edit_message_text("Pari deja regle ou introuvable.")
            return
        profit = db.settle_bet(bet_id, status)
        if profit is None:
            await q.edit_message_text("Pari deja regle ou introuvable.")
            return
        emo = {"won": "🟢 Gagne", "lost": "🔴 Perdu", "void": "⚪ Annule"}[status]
        br = float(db.get_setting("bankroll"))
        await q.edit_message_text(
            f"{emo} — {esc(bet['match'])}\n{esc(bet['sel'])} @ {bet['odd']:.2f}, "
            f"mise {bet['stake']:.1f} € → <b>{profit:+.2f} €</b>\n"
            f"💰 Bankroll : <b>{br:.2f} €</b>",
            parse_mode="HTML")

    elif action == "run_settle":
        await q.edit_message_text("🔄 Recherche des scores ESPN des matchs terminés...")
        settled_list = await asyncio.to_thread(settle.settle_open_bets)
        if not settled_list:
            await q.edit_message_text("Aucun pari ouvert réglable pour le moment (matchs en cours ou scores indisponibles).")
            return
        lines = []
        for bet, outcome, profit, (sh, sa) in settled_list:
            emo = {"won": "🟢 GAGNÉ", "lost": "🔴 PERDU", "void": "⚪ ANNULÉ"}.get(outcome, "⚪")
            lines.append(f"{emo} #{bet['id']} {esc(bet['match'])} ({sh}-{sa}) : {profit:+.2f} €")
        br = float(db.get_setting("bankroll"))
        await q.edit_message_text(
            f"✅ <b>{len(settled_list)} pari(s) réglé(s) automatiquement :</b>\n" +
            "\n".join(lines) + f"\n\n💰 Nouveau bankroll : <b>{br:.2f} €</b>",
            parse_mode="HTML")


# ================= commandes =================
async def cmd_help(update: Update, context):
    await update.message.reply_text(
        "🤖 <b>Bot Value Betting & Surebets</b>\n\n"
        "<b>Commandes principales :</b>\n"
        "📋 /pending — Paris ouverts & règlement manuel\n"
        "🏁 /settle — Règlement automatique des scores (ESPN)\n"
        "📊 /stats — Bilan, profit, ROI et CLV de mes paris\n"
        "📐 /roi — Qualité du signal du bot (CLV des alertes)\n"
        "⚙️ /settings — Voir les paramètres actuels\n"
        "🔍 /scan — Forcer un cycle de scan immédiat\n"
        "🩺 /diag — État réel de la base (alertes, verrous, annulations, CLV)\n"
        "💰 /recalc — Recaler la bankroll (ancrage + profits réglés)\n\n"
        "<b>Gestion :</b>\n"
        "/set <clé> <valeur> — Modifier un réglage (ex: /set min_ev 2.5)\n"
        "/bet <cote> <mise> <desc> — Enregistrer un pari pris hors alerte\n"
        "/freebet [book] [montant] — Convertir un freebet en cash garanti\n"
        "/pause — Suspendre les alertes\n"
        "/resume — Réactiver les alertes\n"
        "/restart — Redémarrer le bot proprement\n"
        "/reset_db — Réinitialiser la base de données (remise à zéro)",
        parse_mode="HTML", reply_markup=MAIN_KEYBOARD)


async def cmd_settle(update: Update, context):
    """Verifie et regle immediatement les paris ouverts avec les scores ESPN."""
    await update.message.reply_text("🔄 Recherche des résultats des matchs terminés via ESPN...")
    settled_list = await asyncio.to_thread(settle.settle_open_bets)
    if not settled_list:
        await update.message.reply_text("Aucun pari ouvert réglable pour le moment (matchs en cours ou scores non disponibles).", reply_markup=MAIN_KEYBOARD)
        return
    lines = []
    for bet, outcome, profit, (sh, sa) in settled_list:
        emo = {"won": "🟢 GAGNÉ", "lost": "🔴 PERDU", "void": "⚪ ANNULÉ"}.get(outcome, "⚪")
        lines.append(f"{emo} #{bet['id']} <b>{esc(bet['match'])}</b> ({sh}-{sa}) : {profit:+.2f} €")
    br = float(db.get_setting("bankroll"))
    await update.message.reply_text(
        f"✅ <b>{len(settled_list)} pari(s) réglé(s) automatiquement :</b>\n" +
        "\n".join(lines) + f"\n\n💰 Nouveau bankroll : <b>{br:.2f} €</b>",
        parse_mode="HTML", reply_markup=MAIN_KEYBOARD)


async def cmd_recalc(update: Update, context):
    """Recale la bankroll sur ancrage + profits regles (reparation).

    La bankroll vivante est ajustee a chaque reglement ; si une de ces
    ecritures a echoue (base corrompue, disque plein), l'ecart est invisible
    dans /stats. Ici on le mesure et on le corrige."""
    before, after = await asyncio.to_thread(db.recalc_bankroll)
    if abs(before - after) < 0.005:
        await update.message.reply_text(
            f"💰 Bankroll coherente : <b>{after:.2f} €</b>\n"
            f"<i>Ancrage + somme des profits regles.</i>",
            parse_mode="HTML", reply_markup=MAIN_KEYBOARD)
        return
    await update.message.reply_text(
        f"💰 <b>Bankroll recalee</b> : {before:.2f} € → <b>{after:.2f} €</b>\n"
        f"<i>Ancrage + somme des profits regles.</i>",
        parse_mode="HTML", reply_markup=MAIN_KEYBOARD)


def _diag_text():
    """Resume de la base, LU PAR LE PROCESSUS QUI L'ECRIT.

    Le fichier SQLite est ouvert en ecriture par le conteneur : une lecture
    directe depuis Windows (partage SMB) peut renvoyer une version perimee du
    fichier. Ce resume est donc la source fiable pour auditer alertes, verrous,
    annulations et CLV.
    """
    now = int(time.time())

    def fmt(ts):
        if not ts:
            return "-"
        return datetime.fromtimestamp(ts, timezone.utc).astimezone().strftime("%d/%m %H:%M")

    def ago(ts):
        if not ts:
            return "jamais"
        d = max(0, now - int(ts))
        if d < 90:
            return f"il y a {d}s"
        if d < 5400:
            return f"il y a {d // 60} min"
        return f"il y a {d // 3600} h"

    lines = []
    try:
        size = os.path.getsize(db.DB_PATH)
        mtime = os.path.getmtime(db.DB_PATH)
    except OSError:
        size, mtime = 0, None
    lines.append(f"DB {db.DB_PATH} | {size} octets | ecrite {fmt(mtime)}")
    errs = db._check()
    lines.append("integrite : " + ("ok" if not errs else
                                   f"{len(errs)} anomalie(s) — reconstruction au prochain demarrage"))
    try:
        br, exp, drift = db.bankroll_check()
        tag = "ok" if abs(drift) < 0.005 else f"ECART {drift:+.2f} EUR (voir /recalc)"
        lines.append(f"bankroll : {br:.2f} EUR | attendu {exp:.2f} | {tag}")
    except Exception as e:
        lines.append(f"bankroll : illisible ({e.__class__.__name__})")
    with db.conn() as c:
        try:
            n, last = c.execute(
                "SELECT COUNT(*), MAX(created_at) FROM alert_log").fetchone()
            lines.append(f"alertes : {n} | derniere {ago(last)}")
        except Exception as e:
            lines.append(f"alertes : illisible ({e.__class__.__name__})")
        try:
            n24 = c.execute("SELECT COUNT(*) FROM alert_log WHERE created_at > ?",
                            (now - 86400,)).fetchone()[0]
            nv = c.execute("SELECT COUNT(*) FROM alerted_matches").fetchone()[0]
            lines.append(f"24 h : {n24} alertes | verrous anti-doublon : {nv}")
        except Exception:
            pass
        try:
            rows = c.execute(
                "SELECT reason, COUNT(*) n FROM alert_skipped "
                "WHERE created_at > ? GROUP BY reason ORDER BY n DESC",
                (now - 86400,)).fetchall()
            if rows:
                lines.append("annulations 24 h : " +
                             ", ".join(f"{r['reason']} {r['n']}" for r in rows))
            else:
                lines.append("annulations 24 h : aucune")
        except Exception:
            lines.append("annulations : table absente")
        try:
            op = c.execute("SELECT COUNT(*) FROM bets WHERE status='open'").fetchone()[0]
            nclv, nmiss = c.execute(
                "SELECT COUNT(clv), SUM(COALESCE(clv_missed, 0)) FROM alert_log").fetchone()
            lines.append(f"paris ouverts : {op} | CLV alertes : {nclv} captures, "
                         f"{nmiss or 0} manques")
        except Exception:
            pass
        try:
            lims = [r[0] for r in c.execute(
                "SELECT pin_limit FROM alert_log WHERE created_at > ? "
                "AND pin_limit IS NOT NULL", (now - 86400,))]
            if lims:
                lims.sort()
                med = lims[len(lims) // 2]
                low = sum(1 for x in lims if x < 100)
                lines.append(f"limite Pinnacle 24 h : mediane {med:.0f} $ | "
                             f"< 100 $ : {low}/{len(lims)}")
        except Exception:
            pass
        try:
            rows = c.execute(
                "SELECT tier, COUNT(*) n, COUNT(clv) nc, AVG(clv) a FROM alert_log "
                "WHERE created_at > ? AND tier IS NOT NULL GROUP BY tier",
                (now - 86400,)).fetchall()
            if rows:
                parts = []
                for x in rows:
                    lab = "Tier1" if x["tier"] == 1 else "hors T1"
                    clv = (f", CLV {x['a']:+.1f}% (n={x['nc']})"
                           if x["a"] is not None else "")
                    parts.append(f"{lab} {x['n']}{clv}")
                lines.append("tier 24 h : " + " | ".join(parts))
        except Exception:
            pass
        try:
            rows = c.execute(
                "SELECT id, created_at, sport, match, sel, odd, ev, book, "
                "pin_age_s, alt_line FROM alert_log ORDER BY id DESC LIMIT 8").fetchall()
            if rows:
                lines.append("dernieres alertes :")
                for r in rows:
                    if r["match"] is None and r["sel"] is None:
                        lines.append(f"  #{r['id']} ligne fantome (toutes colonnes NULL)")
                        continue
                    age = f"{r['pin_age_s']:.0f}s" if r["pin_age_s"] is not None else "?"
                    alt = " alt" if r["alt_line"] else ""
                    ev = f"{r['ev']:+.1f}%" if r["ev"] is not None else "?"
                    lines.append(
                        f"  #{r['id']} {fmt(r['created_at'])} [{r['sport'] or '?'}] "
                        f"{str(r['match'])[:34]} | {str(r['sel'])[:22]} @{r['odd']} "
                        f"EV{ev} {r['book']} pin={age}{alt}")
        except Exception:
            pass
    return "\n".join(lines)


def _write_snapshot():
    """Copie transactionnellement coherente de la base (API backup de SQLite).

    Pour l'audit depuis la machine de dev : lire bets.db par le partage SMB peut
    renvoyer une version perimee (cache client), et une copie brute pendant une
    ecriture est incoherente. Le snapshot, lui, est toujours propre."""
    path = _data_path("snapshot.db")
    try:
        os.remove(path)
    except OSError:
        pass
    with db.conn() as src:
        dst = sqlite3.connect(path)
        try:
            src.backup(dst)
        finally:
            dst.close()
    return path


async def cmd_diag(update: Update, context):
    """Etat reel de la base (audit alertes / verrous / annulations / CLV)."""
    try:
        txt = await asyncio.to_thread(_diag_text)
    except Exception:
        log.exception("diag")
        await update.message.reply_text("Diagnostic impossible (voir les logs).")
        return
    log.info("diag :\n%s", txt)
    try:
        snap = await asyncio.to_thread(_write_snapshot)
        log.info("diag snapshot : %s (%d octets)", snap, os.path.getsize(snap))
    except Exception:
        log.exception("diag snapshot")
    for i in range(0, len(txt), 3500):
        await update.message.reply_text(
            f"<pre>{html.escape(txt[i:i + 3500])}</pre>", parse_mode="HTML")


async def cmd_scan(update: Update, context):
    """Cycle immediat du moteur (lecture directe books + Pinnacle)."""
    if ENGINE is None:
        await update.message.reply_text("Moteur pas encore demarre.")
        return
    await update.message.reply_text("🔍 Cycle immediat (lecture directe des books)...")
    ran = await asyncio.to_thread(ENGINE.cycle)
    if ran:
        await update.message.reply_text("✅ Cycle termine.", reply_markup=MAIN_KEYBOARD)
    else:
        await update.message.reply_text(
            "Un cycle tournait deja : rien a faire, il se termine tout seul.",
            reply_markup=MAIN_KEYBOARD)


async def on_text_button(update: Update, context):
    """Boutons du clavier permanent (messages texte)."""
    txt = (update.message.text or "").strip()
    if txt == BTN_PENDING:
        await cmd_pending(update, context)
    elif txt == BTN_SETTLE:
        await cmd_settle(update, context)
    elif txt == BTN_STATS:
        await cmd_stats(update, context)
    elif txt == BTN_ROI:
        await cmd_roi(update, context)
    elif txt == BTN_SETTINGS:
        await cmd_settings(update, context)


async def cmd_pending(update: Update, context):
    bets = db.open_bets()
    if not bets:
        await update.message.reply_text("Aucun pari ouvert.", reply_markup=MAIN_KEYBOARD)
        return
    kb_auto = InlineKeyboardMarkup([[
        InlineKeyboardButton("⚡ Lancer le règlement automatique ESPN", callback_data="run_settle"),
    ]])
    await update.message.reply_text(
        f"📋 <b>{len(bets)} pari(s) ouvert(s) :</b>\n"
        f"<i>Règle-les manuellement ci-dessous ou clique sur le bouton auto :</i>",
        parse_mode="HTML", reply_markup=kb_auto)
    for b in bets:
        kb = InlineKeyboardMarkup([[
            InlineKeyboardButton("🟢 Gagné", callback_data=f"settle|{b['id']}|won"),
            InlineKeyboardButton("🔴 Perdu", callback_data=f"settle|{b['id']}|lost"),
            InlineKeyboardButton("⚪ Annulé", callback_data=f"settle|{b['id']}|void"),
        ]])
        await update.message.reply_text(
            f"#{b['id']} — <b>{esc(b['match'])}</b>\n"
            f"{esc(b['sel'])} @ {b['odd']:.2f} chez {esc(b['book'])}, mise {b['stake']:.1f} €\n"
            f"🕐 {fmt_start(b['start_iso'])}",
            parse_mode="HTML", reply_markup=kb)


async def cmd_stats(update: Update, context):
    import time as _t
    st = db.stats()
    br = float(db.get_setting("bankroll"))
    settled = (st["won"] or 0) + (st["lost"] or 0) + (st["void"] or 0)
    staked = st["staked"] or 0
    profit = st["profit"] or 0
    roi = (profit / staked * 100) if staked else 0
    win_rate = ((st["won"] or 0) / settled * 100) if settled else 0
    # Alertes envoyées (toutes + 7 derniers jours)
    alerts_total = db.alert_counts(0)
    alerts_week  = db.alert_counts(int(_t.time()) - 7 * 86400)
    taken_total  = (st["won"] or 0) + (st["lost"] or 0) + (st["void"] or 0) + (st["open_n"] or 0)
    take_rate    = (taken_total / alerts_total["n"] * 100) if alerts_total["n"] else 0
    clv = db.clv_summary("bets")
    clv_txt = (f"📐 <b>CLV de mes paris</b> : <b>{clv['avg_clv']:+.1f}%</b> "
               f"({clv['positive']}/{clv['n']} battent Pinnacle clôture)") if clv["n"] else \
        "📐 <b>CLV de mes paris</b> : <i>en attente de matchs terminés</i>"
    if clv.get("missed"):
        clv_txt += f"\n⚠️ {clv['missed']} fenêtre(s) de capture manquée(s) (bot down ?)"
    if clv.get("n_book"):
        clv_txt += (f"\n🏦 CLV book (dérive du book) : "
                    f"{clv['avg_clv_book']:+.1f}% ({clv['n_book']} relevés)")
    if clv.get("n_late"):
        clv_txt += (f"\n🕒 {clv['n_late']} capture(s) tardive(s) exclue(s) "
                    f"(cote live, pas clôture)")
    await update.message.reply_text(
        f"📊 <b>Bilan & Statistiques</b>\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"💰 <b>Bankroll actuelle</b> : <b>{br:.2f} €</b>\n\n"
        f"📡 <b>Alertes envoyées</b> : <b>{alerts_total['n']}</b> total"
        f" • <b>{alerts_week['n']}</b> cette semaine"
        f" <i>(+{alerts_total.get('shadow_n', 0)} en ombre)</i>\n"
        f"     EV moyen alertes : +{alerts_total['avg_ev'] or 0:.1f}%\n"
        f"✅ <b>Paris pris</b> : <b>{taken_total}</b> ({take_rate:.0f}% des alertes)\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"📈 <b>Profit net</b> : <b>{profit:+.2f} €</b>\n"
        f"🎯 <b>ROI</b> : <b>{roi:+.1f}%</b> (mises totales : {staked:.1f} €)\n"
        f"🏆 <b>Taux de réussite</b> : {win_rate:.0f}% ({st['won'] or 0}G / {st['lost'] or 0}P / {st['void'] or 0}A)\n"
        f"📋 <b>Paris en cours</b> : {st['open_n'] or 0} ({st['open_stake'] or 0:.1f} € engagés)\n"
        f"⚡ <b>EV moyen joué</b> : +{st['avg_ev'] or 0:.1f}%\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"{clv_txt}",
        parse_mode="HTML", reply_markup=MAIN_KEYBOARD)
    # graphique d'evolution du bankroll (si assez de donnees)
    history = db.bankroll_history()
    if len(history) >= 3:
        try:
            import io
            import matplotlib
            matplotlib.use("Agg")
            import matplotlib.pyplot as plt
            from datetime import datetime as _dt
            xs = [_dt.fromtimestamp(ts) for ts, _ in history]
            ys = [v for _, v in history]
            fig, ax = plt.subplots(figsize=(8, 4))
            ax.plot(xs, ys, color="#2E86AB", linewidth=2)
            ax.fill_between(xs, ys, min(ys), alpha=0.1, color="#2E86AB")
            ax.set_title("Evolution du bankroll")
            ax.grid(alpha=0.3)
            fig.autofmt_xdate()
            buf = io.BytesIO()
            fig.savefig(buf, format="png", dpi=100, bbox_inches="tight")
            plt.close(fig)
            buf.seek(0)
            await update.message.reply_photo(buf)
        except Exception:
            log.exception("bankroll chart")


def _clv_seg_lines(dimension, title):
    rows = db.clv_summary_by(dimension)
    if not rows:
        return ""
    lines = [f"\n<b>{title}</b>"]
    for r in rows:
        pos = f" ({r['positive']}/{r['n']} pos)" if r["n"] else ""
        book_txt = (f", book {r['avg_clv_book']:+.1f}%"
                    if r.get("n_book") else "")
        lines.append(f"  {r['seg']} : {r['n']} alertes, "
                     f"CLV {r['avg_clv']:+.1f}%{pos}, "
                     f"EV moy {r['avg_ev']:+.1f}%{book_txt}")
    return "\n".join(lines)


async def cmd_roi(update: Update, context):
    """Qualite du signal du bot : CLV des alertes (la mesure fiable de l'edge)."""
    import time as _t
    clv = db.clv_summary("alert_log")
    week = db.alert_counts(int(_t.time()) - 7 * 86400)
    total = db.alert_counts(0)
    if clv["n"]:
        verdict = ("✅ le bot bat la cloture : l'edge est reel" if clv["avg_clv"] > 1
                   else "⚠️ CLV proche de zero : edge incertain" if clv["avg_clv"] > -1
                   else "🔴 CLV negatif : les alertes arrivent apres le marche")
        clv_txt = (f"📐 <b>CLV moyen : {clv['avg_clv']:+.1f}%</b>\n"
                   f"{clv['positive']}/{clv['n']} alertes battent la cloture\n{verdict}")
        if clv.get("n_book"):
            clv_txt += (f"\n🏦 Cote du book vs sa clôture : "
                        f"{clv['avg_clv_book']:+.1f}% sur {clv['n_book']} relevés")
    else:
        clv_txt = "📐 CLV : pas encore de donnees (il faut des matchs commences)"
    if clv.get("n_late"):
        clv_txt += (f"\n🕒 {clv['n_late']} capture(s) tardive(s) exclue(s) "
                    f"des moyennes (cote live, pas clôture)")
    # fenetres prenables : taux de survie a 2 min par segment
    surv_lines = ""
    rows = db.survival_summary_by("market")
    if any(r["n"] for r in rows):
        surv_lines = "\n<b>⏱ Fenetres prenables (survie 2 min)</b>"
        for dim, title in (("market", "marche"), ("sport", "sport"), ("book", "book")):
            for r in db.survival_summary_by(dim):
                if not r["n"]:
                    continue
                pct = (r["alive"] or 0) / r["n"] * 100
                surv_lines += f"\n  [{title}] {r['seg']} : {pct:.0f}% vivantes ({r['alive'] or 0}/{r['n']})"
    msg = (
        f"🤖 <b>Qualite du signal du bot</b>\n"
        f"<i>CLV = ta cote a l'alerte vs cote juste Pinnacle a la cloture.\n"
        f"Positif sur 50+ alertes = edge prouve, independamment des resultats.</i>\n\n"
        f"Alertes 7 jours : {week['n']} envoyées (EV moyen {week['avg_ev'] or 0:+.1f}%, +{week.get('shadow_n', 0)} ombre)\n"
        f"Alertes total : {total['n']} envoyées (+{total.get('shadow_n', 0)} ombre)\n\n"
        f"{clv_txt}\n"
        + _clv_seg_lines("sport", "Par sport")
        + _clv_seg_lines("market", "Par marche")
        + _clv_seg_lines("ev_bucket", "Par tranche d'EV")
        + _clv_seg_lines("book", "Par bookmaker")
        + surv_lines
    )
    await update.message.reply_text(msg, parse_mode="HTML")


async def cmd_settings(update: Update, context):
    s = db.all_settings()
    tier1_txt = "✅ Actif (Ligues majeures)" if s.get("tier1") == "1" else "❌ Inactif (Tous championnats)"
    quiet_val = (s.get("quiet") or "").strip()
    quiet_txt = "Désactivé" if not quiet_val or quiet_val == "0" else quiet_val
    paused_txt = "⏸ En pause" if s.get("paused") == "1" else "▶️ En cours"
    msg = (
        f"⚙️ <b>Paramètres actuels</b>\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"💰 <b>Bankroll</b> : {float(s.get('bankroll', 300)):.2f} €\n"
        f"   <code>/set bankroll 500</code>\n\n"
        f"📈 <b>EV minimum</b> : +{float(s.get('min_ev', 1.0)):.1f}%\n"
        f"   <code>/set min_ev 2.0</code>  <i>(ex: 1.5 pour signaux larges, 3.0 pour signaux stricts)</i>\n\n"
        f"🎯 <b>Cote maximale</b> : {float(s.get('max_odds', 12)):.2f}\n"
        f"   <code>/set max_odds 5.0</code>  <i>(ex: 3.0 pour éviter les outsiders, 10.0 pour tout garder)</i>\n\n"
        f"🧱 <b>EV maximale</b> : {float(s.get('max_ev', 5.0)):.1f}%"
        f"{' (plafond désactivé)' if float(s.get('max_ev', 5.0)) <= 0 else ''}\n"
        f"   <code>/set max_ev 5</code>  <i>(au-delà, l'EV annoncé est le plus souvent un artefact ; 0 = pas de plafond)</i>\n\n"
        f"💧 <b>Liquidité minimale</b> : {float(s.get('min_liquidity', 0)):.0f} $"
        f"{' (désactivée)' if float(s.get('min_liquidity', 0)) <= 0 else ''}\n"
        f"   <code>/set min_liquidity 100</code>  <i>(limite de mise Pinnacle minimale ; 0 = pas de plancher)</i>\n\n"
        f"📊 <b>Marchés Over/Under</b> : {'✅ Actifs' if s.get('ou_enabled') == '1' else '❌ Coupés'}\n"
        f"   <code>/set ou_enabled 1</code>  <i>(1 = réactiver, 0 = couper ; pire segment mesuré en CLV)</i>\n\n"
        f"🏆 <b>Filtre Tier 1</b> : {tier1_txt}\n"
        f"   <code>/set tier1 1</code>  <i>(1 = ligues majeures seulement, 0 = tous championnats)</i>\n\n"
        f"🎯 <b>Sports actifs</b> : {s.get('sports', 'foot,tennis,basket,hockey,rugby')}\n"
        f"   <code>/set sports foot,tennis</code>  <i>(combinaison parmi : foot, tennis, basket, hockey, rugby, baseball, mma)</i>\n\n"
        f"🕐 <b>Horizon temps</b> : {s.get('hours', '48')}h\n"
        f"   <code>/set hours 24</code>  <i>(ex: 6 pour matchs très proches, 72 pour anticiper)</i>\n\n"
        f"⏱ <b>Intervalle de scan</b> : {s.get('interval_min', '1')} min\n"
        f"   <code>/set interval_min 2</code>  <i>(1 min recommandé, 3 min si surcharge)</i>\n\n"
        f"💎 <b>Surebet minimum</b> : +{float(s.get('min_surebet', 1.5)):.1f}%\n"
        f"   <code>/set min_surebet 2.0</code>  <i>(ex: 1.0 pour plus de surebets, 3.0 pour seulement les belles opérations)</i>\n\n"
        f"🚀 <b>Steam Pinnacle min</b> : +{float(s.get('steam_min_move', 0.5)):.1f}%\n"
        f"   <code>/set steam_min_move 0.5</code>  <i>(mouvement Pinnacle min requis ; 0 = désactivé)</i>\n\n"
        f"⚖️ <b>Veto Smarkets</b> : {float(s.get('smarkets_veto_ev', -2.0)):+.1f}%\n"
        f"   <code>/set smarkets_veto_ev -2.0</code>  <i>(coupe si Smarkets liquide donne EV &lt; seuil ; -100 = off)</i>\n\n"
        f"📐 <b>LCB Policy (k)</b> : {float(s.get('policy_lcb_k', 0.5)):.2f}\n"
        f"   <code>/set policy_lcb_k 0.5</code>  <i>(exige post - k*SE ≥ seuil ; 0 = off)</i>\n\n"
        f"🧪 <b>Plancher probe</b> : {float(s.get('probe_min_stake', 0.5)):.2f} €\n"
        f"   <code>/set probe_min_stake 0.5</code>  <i>(mise min des probes, ≤ 1.0 €)</i>\n\n"
        f"🌙 <b>Mode nuit (quiet)</b> : {quiet_txt}\n"
        f"   <code>/set quiet 23:00-07:00</code>  <i>(plage horaire sans alertes, ex: 23-8 ou 23:00-07:00)</i>\n"
        f"   <code>/set quiet 0</code>  <i>(désactiver le mode nuit)</i>\n\n"
        f"⚡ <b>Statut</b> : {paused_txt}\n"
        f"   <code>/pause</code>  /  <code>/resume</code>\n"
        f"━━━━━━━━━━━━━━━━━━"
    )
    await update.message.reply_text(msg, parse_mode="HTML", reply_markup=MAIN_KEYBOARD)


async def cmd_policy(update: Update, context):
    """Etat de la politique de selection : CLV observe et decision par segment."""
    st = db.all_settings()
    steam_thr = float(st.get("steam_min_move", 0.5) or 0)
    tb = policy.build_table(db.policy_rows(), steam_min_move=steam_thr)
    POLICY.table, POLICY.ts = tb, time.time()
    rows = []
    for k, t in sorted(tb["seg"].items(), key=lambda kv: -kv[1]["post"]):
        if t["n"] < 10:
            continue
        dec, _ = policy.decide(tb, {"book": k[0], "sport": k[1],
                                    "choice": {"ml": "1", "ou": "ou0over", "ah": "ah0home"}[k[2]],
                                    "alt_line": k[3]}, st)
        st_t = tb.get("seg_steam", {}).get(k)
        st_txt = (f" | 🚀 {st_t['post']:+.1f}% (n={st_t['n']})"
                  if st_t and st_t["n"] >= 5 else "")
        rows.append(f"{'🟢' if dec == 'live' else '🧪' if dec == 'probe' else '⚪'} "
                    f"{k[0]}/{k[1]}/{k[2]}{'/alt' if k[3] else ''} n={t['n']} "
                    f"CLV {t['mean']:+.1f}% → {t['post']:+.1f}%±{t['post_se']:.1f}{st_txt}")
    with db.conn() as c:
        n_live, n_sh = c.execute("SELECT SUM(COALESCE(shadow,0)=0), SUM(COALESCE(shadow,0)=1) "
                                 "FROM alert_log WHERE created_at > ?",
                                 (int(time.time()) - 86400,)).fetchone()
        n_fade = c.execute("SELECT COUNT(*) FROM fade_log").fetchone()[0]
    msg = (f"<b>Politique</b> : mode <code>{esc(str(st.get('policy_mode')))}</code>, "
           f"seuil {st.get('policy_thr')}%, n min {st.get('policy_min_n')}, "
           f"steam ≥ {steam_thr:.1f}%\n"
           f"24 h : {n_live or 0} alertes envoyées, {n_sh or 0} en ombre ; "
           f"{n_fade} lignes de collecte 'autre côté'.\n\n"
           + ("\n".join(rows[:30]) or "Pas encore de segment avec n ≥ 10.")
           + "\n\n🟢 live · 🧪 probe · ⚪ ombre · 🚀 régime steam")
    await update.message.reply_text(msg[:4000], parse_mode="HTML")


async def cmd_reset_db(update: Update, context):
    """Remise a zero propre de la base de donnees (confirmation explicite requise)."""
    if (context.args or [""])[0] != "CONFIRM":
        await update.message.reply_text(
            "⚠️ Cette commande efface TOUT l'historique (paris, alertes, CLV).\n"
            "Pour confirmer : <code>/reset_db CONFIRM</code>", parse_mode="HTML")
        return
    if not db.backup():    # db.backup() retourne None en cas d'echec
        log.error("backup avant reset_db echoue : reset annule")
        await update.message.reply_text(
            "❌ <b>Backup impossible : réinitialisation annulée.</b>",
            parse_mode="HTML")
        return
    db.reset_all()
    if ENGINE:
        ENGINE.alerted.clear()
    d = db.DEFAULT_SETTINGS
    tier_txt = "Tier 1 actif" if d.get("tier1") == "1" else "Tier 1 inactif"
    await update.message.reply_text(
        "🧹 <b>Base de donnees reinitialisee !</b>\n\n"
        "• Historique des anciens paris et alertes supprime.\n"
        f"• Parametres par defaut appliques (Bankroll: {d.get('bankroll')} €, "
        f"EV min: +{d.get('min_ev')}%, {tier_txt}).\n"
        "• Le bot repart de zero sur des signaux propres.",
        parse_mode="HTML", reply_markup=MAIN_KEYBOARD)


async def cmd_set(update: Update, context):
    args = context.args
    if len(args) != 2 or args[0] not in SETTABLE:
        await update.message.reply_text(
            f"Usage : /set <cle> <valeur>\nCles : {', '.join(sorted(SETTABLE))}")
        return
    key, value = args
    if key in {"min_ev", "bankroll", "hours", "interval_min", "max_odds", "max_ev",
               "min_liquidity", "max_daily_pct", "dd_stop_pct", "policy_thr", "policy_lcb_k",
               "policy_min_n", "probe_mult", "probe_min_stake", "probe_min_ev",
               "steam_min_move", "steam_max_move", "smarkets_veto_ev", "poly_veto_ev"}:
        try:
            fval = float(value)
        except ValueError:
            await update.message.reply_text("Valeur numerique attendue.")
            return
        if key == "policy_lcb_k" and fval < 0:
            await update.message.reply_text("policy_lcb_k doit etre >= 0.")
            return
        if key == "probe_min_stake" and not (0.1 <= fval <= 1.0):
            await update.message.reply_text("probe_min_stake doit etre compris entre 0.1 et 1.0 €.")
            return
    if key == "policy_mode" and value not in {"off", "strict", "explore"}:
        await update.message.reply_text("policy_mode : off | strict | explore")
        return
    if key == "multi_book" and value not in {"0", "1"}:
        await update.message.reply_text("multi_book : 0 ou 1")
        return
    if key == "tier1" and value not in {"0", "1"}:
        await update.message.reply_text("tier1 : 0 ou 1")
        return
    if key == "ou_enabled" and value not in {"0", "1"}:
        await update.message.reply_text("ou_enabled : 0 ou 1")
        return
    old = db.get_setting(key)
    if key == "bankroll":
        value = f"{db.set_bankroll(value):.2f}"   # recale aussi l'ancrage de coherence
    else:
        db.set_setting(key, value)
    if key in {"policy_thr", "policy_min_n", "steam_min_move"}:
        POLICY.ts = 0
    old_txt = str(old) if old not in (None, "") else "(non defini)"
    await update.message.reply_text(f"✅ {key} : {old_txt} → {value}")


async def cmd_bet(update: Update, context):
    """Logger un pari pris hors alerte : /bet <cote> <mise> <description...>
    Ex : /bet 2.10 15 PSG vs Lyon - PSG gagne (Winamax)"""
    args = context.args
    if len(args) < 3:
        await update.message.reply_text(
            "Usage : /bet <cote> <mise> <description>\n"
            "Ex : /bet 2.10 15 PSG vs Lyon - PSG gagne (Winamax)")
        return
    try:
        odd = float(args[0].replace(",", "."))
        stake = float(args[1].replace(",", "."))
        assert odd > 1 and stake > 0
    except (ValueError, AssertionError):
        await update.message.reply_text("Cote ou mise invalide. Ex : /bet 2.10 15 description")
        return
    desc = " ".join(args[2:])
    r = {"rencid": 0, "choice": "manual", "sport": "manuel", "match": desc,
         "league": "", "sel": desc, "odd": odd, "book": "manuel",
         "p": 0, "ev": 0, "start": ""}
    bet_id = db.add_bet(r, stake)
    await update.message.reply_text(
        f"✅ Pari manuel #{bet_id} enregistre : {esc(desc)} @ {odd:.2f}, mise {stake:.1f} €\n"
        f"(reglement via /pending)", parse_mode="HTML")


async def cmd_freebet(update: Update, context):
    """Convertisseur Freebet SNR : /freebet [book] [montant] (ex: /freebet Winamax 20)."""
    if ENGINE is None:
        await update.message.reply_text("Moteur pas encore demarre.")
        return
    book, stake = None, 10.0
    for arg in (context.args or []):
        try:
            stake = float(arg.replace(",", "."))
            continue
        except ValueError:
            pass
        match_b = next((b for b in engine.ANJ_BOOKS if b.lower() == arg.lower()), None)
        if match_b:
            book = match_b
        else:
            anj_list = "|".join(sorted(engine.ANJ_BOOKS))
            await update.message.reply_text(
                f"Book ANJ inconnu ou non autorisé pour les freebets : {esc(arg)}\n"
                f"Usage : <code>/freebet [{anj_list}] [montant]</code>",
                parse_mode="HTML")
            return
    if stake <= 0:
        await update.message.reply_text("Montant invalide (> 0 attendu).")
        return
    opps = await asyncio.to_thread(ENGINE.find_freebets, target_book=book, stake=stake)
    if not opps:
        await update.message.reply_text(
            "Aucune conversion freebet >= 55% trouvée sur le dernier cycle.\n"
            "<i>(Laisse tourner un cycle ou vérifie après enrichissement O/U + AH.)</i>",
            parse_mode="HTML")
        return
    lines = [f"🎟 <b>Top conversions Freebet {stake:.0f} €</b>"
             + (f" ({esc(book)})" if book else " (tous books ANJ)") + "\n"]
    for i, o in enumerate(opps, 1):
        lines.append(
            f"{i}️⃣ <b>{o['rate']:.1f}%</b> → <b>+{o['profit']:.2f} € net</b> ({esc(o['sport'])})\n"
            f"   🆚 {esc(o['match'])} · <i>{esc(o['market'])}</i>\n"
            f"   🎟 FB {stake:.0f}€ : <b>{esc(o['fb_sel'])}</b> @ <b>{o['fb_odd']:.2f}</b> chez <b>{esc(o['fb_book'])}</b>\n"
            f"   🛡 Couv. <b>{o['hedge_stake']:.2f} €</b> : <b>{esc(o['hd_sel'])}</b> @ <b>{o['hd_odd']:.2f}</b> chez <b>{esc(o['hd_book'])}</b>"
        )
    await update.message.reply_text("\n\n".join(lines), parse_mode="HTML",
                                    disable_web_page_preview=True)


async def cmd_pause(update: Update, context):
    db.set_setting("paused", "1")
    await update.message.reply_text("⏸ Alertes suspendues. /resume pour reprendre.")


async def cmd_resume(update: Update, context):
    db.set_setting("paused", "0")
    await update.message.reply_text("▶️ Alertes reactivees.")


async def cmd_restart(update: Update, context):
    """Redémarre le bot proprement pour recharger le code et les modules."""
    await update.message.reply_text(
        "🔄 <b>Redémarrage du bot en cours...</b>\n<i>Le bot sera de retour dans quelques secondes.</i>",
        parse_mode="HTML", reply_markup=MAIN_KEYBOARD)
    log.info("redemarrage demande via /restart")
    if ENGINE is not None:
        ENGINE.running = False
    await asyncio.sleep(0.5)
    for h in logging.getLogger().handlers:
        try:
            h.flush()
        except Exception:
            pass
    context.application.stop_running()


# ================= main =================
APP = None

async def post_init(app):
    global APP, MAIN_LOOP
    APP = app
    MAIN_LOOP = asyncio.get_running_loop()
    _BG_TASKS.clear()
    _BG_TASKS.extend([
        asyncio.create_task(engine_loop(app)),
        asyncio.create_task(survival_loop(app)),
        asyncio.create_task(clv_loop(app)),
        asyncio.create_task(daily_summary_loop(app)),
        asyncio.create_task(auto_settle_loop(app)),
    ])


async def post_shutdown(app):
    if ENGINE is not None:
        ENGINE.running = False
    for t in list(_BG_TASKS):
        if not t.done():
            t.cancel()
    if _BG_TASKS:
        await asyncio.gather(*_BG_TASKS, return_exceptions=True)
    _BG_TASKS.clear()
    for h in logging.getLogger().handlers:
        try:
            h.flush()
        except Exception:
            pass


def _build_info():
    """Repere de version pour les logs : mtime des modules charges. Le code est
    monte en bind : si un redemarrage n'a pas eu lieu (ou si le conteneur monte
    un autre dossier), ces dates ne correspondent pas a celles du disque. C'est
    le seul moyen de verifier depuis `docker logs` quel code tourne vraiment."""
    out = []
    for mod in (db, scanner, books, engine, settle, smarkets, polymarket):
        f = getattr(mod, "__file__", "") or "?"
        try:
            out.append(f"{os.path.basename(f)}={int(os.path.getmtime(f))}")
        except OSError:
            out.append(f"{os.path.basename(f)}=?")
    return " ".join(out)


def main():
    # une base incoherente casse /stats et peut faire rater des alertes : on la
    # reconstruit AVANT toute autre operation (l'ancienne est gardee a cote)
    try:
        db.repair_if_needed()
    except Exception:
        log.exception("verification d'integrite de la base")
    db.init()
    try:
        with db.conn() as c:
            has_skip = bool(c.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' "
                "AND name='alert_skipped'").fetchone())
    except Exception:
        has_skip = None
    log.info("bot started | db=%s | alert_skipped=%s | %s",
             db.DB_PATH, has_skip, _build_info())
    app = Application.builder().token(TG_TOKEN).post_init(post_init).post_shutdown(post_shutdown).build()
    app.add_handler(CommandHandler("help", cmd_help, filters=AUTH))
    app.add_handler(CommandHandler("start", cmd_help, filters=AUTH))
    app.add_handler(CommandHandler("scan", cmd_scan, filters=AUTH))
    app.add_handler(CommandHandler("diag", cmd_diag, filters=AUTH))
    app.add_handler(CommandHandler("recalc", cmd_recalc, filters=AUTH))
    app.add_handler(CommandHandler("pending", cmd_pending, filters=AUTH))
    app.add_handler(CommandHandler("settle", cmd_settle, filters=AUTH))
    app.add_handler(CommandHandler("stats", cmd_stats, filters=AUTH))
    app.add_handler(CommandHandler("roi", cmd_roi, filters=AUTH))
    app.add_handler(CommandHandler("settings", cmd_settings, filters=AUTH))
    app.add_handler(CommandHandler("set", cmd_set, filters=AUTH))
    app.add_handler(CommandHandler("policy", cmd_policy, filters=AUTH))
    app.add_handler(CommandHandler("bet", cmd_bet, filters=AUTH))
    app.add_handler(CommandHandler("freebet", cmd_freebet, filters=AUTH))
    app.add_handler(CommandHandler("pause", cmd_pause, filters=AUTH))
    app.add_handler(CommandHandler("resume", cmd_resume, filters=AUTH))
    app.add_handler(CommandHandler("restart", cmd_restart, filters=AUTH))
    app.add_handler(CommandHandler("reset_db", cmd_reset_db, filters=AUTH))
    app.add_handler(CallbackQueryHandler(on_button))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND & AUTH, on_text_button))
    log.info("bot started")
    app.run_polling(allowed_updates=["message", "callback_query"])


if __name__ == "__main__":
    main()
