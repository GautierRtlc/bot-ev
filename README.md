# Bot-Ev

Detection de paris +EV (books FR vs Pinnacle de-vigue Shin), alertes Telegram, suivi CLV.

## Lancer
    cp .env.example .env   # renseigner TG_TOKEN et TG_CHAT_ID
    docker compose up -d --build

## Tests
    python -m unittest discover -s tests -v

## Valider les hypotheses sur VOTRE machine (reseau + vraie base)
    python tools/validate_theses.py --db data/bets.db > rapport.md

## Gestion du risque (reglages /set)
- `max_ev` (0 = off) : plafond d EV d une alerte ; la mise est calculee sur un EV plafonne a 2 %
  (`scanner.STAKE_EV_CAP`) tant que la calibration CLV n'est pas faite.
- `max_daily_pct` (10) : exposition max sur 24 h glissantes, en % de bankroll.
- `dd_stop_pct` (25) : stop des alertes si drawdown >= seuil depuis le pic (0 = off).
- La bankroll utilisee pour Kelly = bankroll - mises ouvertes.
- `/reset_db CONFIRM` (sauvegarde automatique avant effacement).

## Politique de selection par CLV (policy.py)
Mesure sur 1 010 alertes : CLV moyen -1,7 % (+-0,4) ; l'EV nominal vs Pinnacle ne predit pas le CLV.
Chaque alerte est donc classee selon le CLV OBSERVE de son segment (book x sport x marche x ligne alt) :
- 🟢 `live` : CLV attendu (shrinkage bayesien) >= `policy_thr` -> alerte, mise = Kelly 1/4 sur ce CLV.
- 🧪 `probe` : segment/book sans historique -> alerte a mise reduite (`probe_mult`) pour apprendre.
- ⚪ `shadow` : non envoyee mais journalisee (`alert_log.shadow=1`) : le CLV continue d'etre mesure.
Reglages : `/set policy_mode off|strict|explore`, `policy_thr`, `policy_min_n`, `probe_mult`. `/policy` affiche l'etat.
Collecte 'autre cote' (`fade_log`) : pour les alertes Mystake a 2 issues, la cote de l'autre cote chez
les books francais est journalisee ; `python tools/policy_report.py --fade` en donne le CLV reel.
Suivi hebdo : `python tools/policy_report.py --db data/bets.db --fade`.

## [probe-anj] Collecte silencieuse des books ANJ

Les books ANJ (Winamax, PMU, Betclic, Unibet) ne produisent presque aucune alerte >= `min_ev`.
Pour savoir s'ils ont un edge avant d'investir dans quoi que ce soit, le moteur journalise
(sans rien envoyer) leurs candidats dont l'EV est >= `probe_min_ev` (0.5 %) -- y compris au niveau alerte, car le flux d'alertes ne garde que le meilleur book par pari (Mystake) --
dans la table `probe_log`. Leur CLV est capture par la boucle CLV habituelle.

- Reglages : `/set probe_min_ev 0.5` (0 = desactive), `/set probe_books Winamax,PMU,Betclic,Unibet`.
- Plafond : 400 lignes / jour UTC. Aucun effet sur les alertes, la politique ou les mises.
- Lecture : `docker compose exec bot-ev python /tools/probe_report.py --db /data/bets.db` (n >= 300 avant de conclure ; en local : `python3 tools/probe_report.py --db data/bets.db`).
- Pour annuler : `git log --grep '\[probe-anj\]'` puis `git revert` de ces commits.

## [multi-book] Une alerte ANJ separee + mesure du « book en retard »

- `multi_book=1` (defaut) : si Mystake a la meilleure cote d'une selection, le meilleur book ANJ
  (>= `min_ev`) alerte AUSSI. La mise Kelly est PARTAGEE entre les alertes d'une meme issue.
  `/set multi_book 0` restaure l'ancien comportement (un seul book par pari). Le bouton « pari pris »
  ne refuse plus que le doublon chez le MEME book.
- Chaque alerte / ligne probe enregistre `others` (cotes de la meme selection chez les autres
  books) et `pin_move` (variation % de la proba Pinnacle depuis 10-20 min). `tools/probe_report.py`
  affiche le CLV selon ces deux variables : c'est le test de l'hypothese « le book est en retard
  sur un mouvement Pinnacle ». Aucune decision automatique n'en depend tant que ce n'est pas valide.
- Annulation : `git log --grep '\[multi-book\]'` puis `git revert`.
- Docker : le dossier `tools/` est monte sur `/tools` (lecture seule). Apres un `git pull`, un simple
  `/restart` ne suffit PAS pour ce montage : lancer `docker compose up -d` une fois pour recreer le conteneur.
