"""Tests du reglement multi-sources : LiveScore, Flashscore, alias NBA."""
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
os.environ.setdefault("DB_PATH", os.path.join(tempfile.mkdtemp(), "t.db"))

import scanner   # noqa: E402
import settle    # noqa: E402


def _ls_event(sport_home, sport_away, esd, eps, **kw):
    ev = {"Eps": eps, "Esd": esd,
          "T1": [{"Nm": sport_home}], "T2": [{"Nm": sport_away}]}
    ev.update(kw)
    return ev


def _fs_seg(**fields):
    return "\u00ac".join(f"{k}\u00f7{v}" for k, v in fields.items())


def _ts(iso):
    return int(datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp())


class TestLivescoreParser(unittest.TestCase):
    def test_basket_ot_uses_final_score_including_ot(self):
        data = {"Stages": [{"Events": [_ls_event(
            "Ningbo Rockets", "Jiangsu Dragons", "20261227113500", "OT",
            Tr1="104", Tr2="98", Tr1OR="87", Tr2OR="87")]}]}
        evs = settle._parse_livescore_payload("basket", data)
        self.assertEqual(len(evs), 1)
        self.assertEqual(evs[0]["score_home"], 104)
        self.assertEqual(evs[0]["reg_home"], 87)
        self.assertTrue(evs[0]["completed"])
        dt = datetime(2026, 12, 27, 11, 35, tzinfo=timezone.utc)
        res = settle._find_team_source_result(
            "basket", lambda s, d: evs, "Ningbo Rockets", "Jiangsu Dragons", dt, ["x"])
        self.assertEqual(res, (104, 98, False))

    def test_foot_aet_uses_90_min_score(self):
        data = {"Stages": [{"Events": [
            _ls_event("Hapoel Azor", "Maccabi Kiryat Gat", "20261224190000", "AET",
                      Tr1="1", Tr2="2", Tr1OR="1", Tr2OR="1"),
            _ls_event("Sans OR", "Equipe B", "20261224190000", "AET",
                      Tr1="1", Tr2="2"),
            _ls_event("KFA", "Cheminots", "20261227190000", "Postp."),
        ]}]}
        evs = settle._parse_livescore_payload("foot", data)
        dt = datetime(2026, 12, 24, 19, 0, tzinfo=timezone.utc)
        res = settle._find_team_source_result(
            "foot", lambda s, d: evs, "Hapoel Azor", "Maccabi Kiryat Gat", dt, ["x"])
        self.assertEqual(res, (1, 1, False))
        self.assertEqual(scanner.settle_choice("0", (1, 1)), "won")
        # score 90 min inconnu -> None (jamais le score prolongation)
        res = settle._find_team_source_result(
            "foot", lambda s, d: evs, "Sans OR", "Equipe B", dt, ["x"])
        self.assertIsNone(res)
        dt2 = datetime(2026, 12, 27, 19, 0, tzinfo=timezone.utc)
        res = settle._find_team_source_result(
            "foot", lambda s, d: evs, "KFA", "Cheminots", dt2, ["x"])
        self.assertEqual(res, (0, 0, True))

    def test_hockey_ot_and_shootout_use_regulation_score(self):
        data = {"Stages": [{"Events": [
            _ls_event("EHC Black Wings Linz", "Fehervar AV19", "20261227190000", "OT",
                      Tr1="4", Tr2="3", Tr1OR="3", Tr2OR="3"),
            _ls_event("KHL Sisak", "Vipiteno", "20261227190000", "AP",
                      Tr1="2", Tr2="3", Tr1OR="2", Tr2OR="2"),
            _ls_event("Sans OR", "Equipe B", "20261227190000", "OT",
                      Tr1="2", Tr2="3",
                      Tr1Pe1="1", Tr2Pe1="0", Tr1Pe2="0", Tr2Pe2="1",
                      Tr1Pe3="0", Tr2Pe3="1"),
        ]}]}
        evs = settle._parse_livescore_payload("hockey", data)
        dt = datetime(2026, 12, 27, 19, 0, tzinfo=timezone.utc)
        self.assertEqual(settle._find_team_source_result(
            "hockey", lambda s, d: evs, "EHC Black Wings Linz", "Fehervar AV19", dt, ["x"]),
            (3, 3, False))
        self.assertEqual(settle._find_team_source_result(
            "hockey", lambda s, d: evs, "KHL Sisak", "Vipiteno", dt, ["x"]),
            (2, 2, False))
        # repli sur les tiers-temps si TrOR absent
        self.assertEqual(settle._find_team_source_result(
            "hockey", lambda s, d: evs, "Sans OR", "Equipe B", dt, ["x"]),
            (1, 2, False))


class TestFlashscoreParser(unittest.TestCase):
    def _feed(self):
        ad = _ts("2026-12-24T19:00:00Z")
        return "~".join([
            "SA\u00f71",
            _fs_seg(AA="e1", AB="3", AC="10", AD=str(ad), AE="Hapoel Azor",
                    AF="Maccabi Kiryat Gat", AG="1", AH="2", AT="1", AU="1"),
            _fs_seg(AA="e2", AB="3", AC="11", AD=str(ad), AE="Kiris",
                    AF="Shmona", AG="1", AH="2", AT="0", AU="0"),
            _fs_seg(AA="e3", AB="3", AC="4", AD=str(ad), AE="Barrow", AF="Fylde"),
            _fs_seg(AA="e4", AB="3", AC="10", AD=str(ad), AE="Virtus",
                    AF="Tortona", AG="109", AH="104", AT="100", AU="100"),
            _fs_seg(AA="e5", AB="3", AC="11", AD=str(ad), AE="Torpedo",
                    AF="Karaganda", AG="5", AH="4", AT="4", AU="4"),
            _fs_seg(AA="e6", AB="3", AC="3", AD=str(ad), AE="Andreeva M.",
                    AF="Swiatek I.", AG="2", AH="0",
                    BA="6", BB="4", BC="6", BD="3"),
            _fs_seg(AA="e7", AB="3", AC="8", AD=str(ad), AE="Nordquist A.",
                    AF="Jones R.", AG="0", AH="1", BA="6", BB="7", BC="0", BD="0"),
            _fs_seg(AA="e8", AB="1", AC="1", AD=str(ad), AE="NS Home", AF="NS Away"),
        ])

    def _team_feed(self):
        ad = str(_ts("2026-12-24T19:00:00Z"))
        return "~".join([
            "SA\u00f71",
            _fs_seg(AA="f1", AB="3", AC="10", AD=ad, AE="Hapoel Azor",
                    AF="Maccabi Kiryat Gat", AG="1", AH="2", AT="1", AU="1"),
            _fs_seg(AA="f2", AB="3", AC="11", AD=ad, AE="Kiris", AF="Shmona",
                    AG="1", AH="2", AT="0", AU="0"),
            _fs_seg(AA="f3", AB="3", AC="4", AD=ad, AE="Barrow", AF="Fylde"),
            _fs_seg(AA="f4", AB="3", AC="10", AD=ad, AE="Virtus", AF="Tortona",
                    AG="109", AH="104", AT="100", AU="100"),
            _fs_seg(AA="f5", AB="3", AC="11", AD=ad, AE="Torpedo", AF="Karaganda",
                    AG="5", AH="4", AT="4", AU="4"),
        ])

    def test_statuses_and_scores(self):
        dt = datetime(2026, 12, 24, 19, 0, tzinfo=timezone.utc)
        ev_foot = settle._parse_flashscore_feed("foot", self._team_feed())
        self.assertEqual(settle._find_team_source_result(
            "foot", lambda s, d: ev_foot, "Hapoel Azor",
            "Maccabi Kiryat Gat", dt, ["x"]), (1, 1, False))
        self.assertEqual(settle._find_team_source_result(
            "foot", lambda s, d: ev_foot, "Kiris", "Shmona", dt, ["x"]),
            (0, 0, False))
        self.assertEqual(settle._find_team_source_result(
            "foot", lambda s, d: ev_foot, "Barrow", "Fylde", dt, ["x"]),
            (0, 0, True))

        ev_basket = settle._parse_flashscore_feed("basket", self._team_feed())
        self.assertEqual(settle._find_team_source_result(
            "basket", lambda s, d: ev_basket, "Virtus", "Tortona",
            dt, ["x"]), (109, 104, False))

        ev_hockey = settle._parse_flashscore_feed("hockey", self._team_feed())
        self.assertEqual(settle._find_team_source_result(
            "hockey", lambda s, d: ev_hockey, "Torpedo", "Karaganda",
            dt, ["x"]), (4, 4, False))

    def test_tennis_sets_games_and_retired(self):
        dt = datetime(2026, 12, 24, 19, 0, tzinfo=timezone.utc)
        evs = settle._parse_flashscore_feed("tennis", self._feed())
        by_home = {e["home"]: e for e in evs}
        self.assertTrue(by_home["Andreeva M."]["has_lines"])
        res = settle._find_tennis_source_result(
            lambda s, d: evs, "Andreeva, Mirra", "Swiatek, Iga", dt, ["x"], None)
        self.assertEqual(res, (1, 0, False))
        self.assertEqual(scanner.settle_choice("1", res[:2]), "won")
        res = settle._find_tennis_source_result(
            lambda s, d: evs, "Andreeva, Mirra", "Swiatek, Iga", dt, ["x"], 21.5)
        self.assertEqual(res, (12, 7, False))
        self.assertEqual(scanner.settle_choice("ou21.5under", res[:2]), "won")
        res = settle._find_tennis_source_result(
            lambda s, d: evs, "Andreeva, Mirra", "Swiatek, Iga", dt, ["x"], 2.5)
        self.assertEqual(res, (2, 0, False))
        self.assertEqual(scanner.settle_choice("ou2.5under", res[:2]), "won")
        # abandon/retirement : pas de reglement auto
        self.assertIsNone(settle._find_tennis_source_result(
            lambda s, d: evs, "Nordquist, A", "Jones, Roan", dt, ["x"], 21.5))
        self.assertIsNone(settle._find_tennis_source_result(
            lambda s, d: evs, "Nordquist, A", "Jones, Roan", dt, ["x"], None))


class TestSourcesFallback(unittest.TestCase):
    def test_livescore_first_no_fallback(self):
        evs = settle._parse_livescore_payload("foot", {"Stages": [{"Events": [_ls_event(
            "Mickleover Sports", "Belper Town", "20261226150000", "FT",
            Tr1="2", Tr2="1", Tr1OR="2", Tr2OR="1")]}]})
        with mock.patch.object(settle, "_fetch_livescore_scores", return_value=evs), \
             mock.patch.object(settle, "_fetch_flashscore_scores") as mfs, \
             mock.patch.object(settle, "_fetch_espn_scores") as mesp:
            res = settle.find_match_result("foot", "Mickleover FC", "Belper Town",
                                           "2026-12-26T15:00:00Z")
        self.assertEqual(res, (2, 1, False))
        mfs.assert_not_called()
        mesp.assert_not_called()

    def test_flashscore_fallback_when_livescore_misses(self):
        ad = _ts("2026-12-26T18:30:00Z")
        evs = settle._parse_flashscore_feed("basket", _fs_seg(
            AA="b1", AB="3", AC="3", AD=str(ad), AE="Paderborn",
            AF="Gottingen", AG="68", AH="75", AT="68", AU="75"))
        with mock.patch.object(settle, "_fetch_livescore_scores", return_value=[]), \
             mock.patch.object(settle, "_fetch_flashscore_scores", return_value=evs), \
             mock.patch.object(settle, "_fetch_espn_scores") as mesp:
            res = settle.find_match_result("basket", "Paderborn", "BG Göttingen",
                                           "2026-12-26T18:30:00Z")
        self.assertEqual(res, (68, 75, False))
        mesp.assert_not_called()

    def test_tennis_flashscore_first(self):
        ad = _ts("2026-12-26T12:30:00Z")
        evs = settle._parse_flashscore_feed("tennis", _fs_seg(
            AA="t1", AB="3", AC="3", AD=str(ad), AE="Andreeva M.",
            AF="Swiatek I.", AG="2", AH="0", BA="6", BB="4", BC="6", BD="3"))
        with mock.patch.object(settle, "_fetch_flashscore_scores", return_value=evs) as mfs, \
             mock.patch.object(settle, "_fetch_livescore_scores") as mls, \
             mock.patch.object(settle, "_fetch_espn_scores") as mesp:
            res = settle.find_match_result("tennis", "Andreeva, Mirra", "Swiatek, Iga",
                                           "2026-12-26T12:00:00Z", tennis_line=21.5)
        self.assertEqual(res, (12, 7, False))
        mls.assert_not_called()
        mesp.assert_not_called()

    def test_nba_aliases(self):
        self.assertEqual(scanner.norm("tor raptors"), scanner.norm("Toronto Raptors"))
        self.assertEqual(scanner.norm("gs warriors"), scanner.norm("Golden State Warriors"))
        self.assertEqual(scanner.norm("cha hornets"), scanner.norm("Charlotte Hornets"))
        self.assertEqual(scanner.norm("bos celtics"), scanner.norm("Boston Celtics"))
        self.assertEqual(scanner.norm("mem grizzlies"), scanner.norm("Memphis Grizzlies"))
        self.assertEqual(scanner.norm("lal lakers"), scanner.norm("Los Angeles Lakers"))
        self.assertEqual(scanner.norm("por blazers"), scanner.norm("Portland Trail Blazers"))


if __name__ == "__main__":
    unittest.main()
