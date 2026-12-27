"""Synthetic records only: no live network and no keys in CI."""
from datetime import datetime, timedelta
import json
import unittest

from keiba_ai.db import JST, connect
from keiba_ai.ingest import save_race
from keiba_ai.providers.base import EntryRec, RaceRec
from keiba_ai.providers import jra_alternatives as alt


NOW = datetime(2026, 12, 27, 9, tzinfo=JST)
DAY = NOW.date().isoformat()
YESTERDAY = (NOW.date() - timedelta(days=1)).isoformat()
ENV = {"KEIBA_ALT_FREE_ENABLED": "1", "KEIBA_TRA_USER": "fake", "KEIBA_TRA_PASSWORD": "fake",
       "KEIBA_AHR_KEY": "fake"}


def horses():
    return [EntryRec(i, f"J{2020000000+i}", f"架空馬{i}", sex="牡", age=4, carried_weight=56.0)
            for i in range(1, 4)]


def card():
    return {"race_id": "race_1", "course": "Tokyo", "date": DAY, "region": "JPN",
            "off_dt": DAY+"T04:00:00Z", "race_number": 2, "race_name": "架空競走",
            "surface": "Turf", "distance": "1600m", "field_size": 3,
            "runners": [{"number": str(i), "horse_id": f"h{i}", "horse": f"Test Horse {i}",
                         "age": "4", "sex_code": "H", "weight_kg": 56} for i in range(1, 4)]}


def detail():
    return {"race_id": "rc_1", "course": "Tokyo", "date": YESTERDAY, "region": "JPN", "time": "13:00",
            "result_available": True, "runners": [{"cloth": i, "horse_id": f"hs_{i}", "horse": f"架空馬{i}",
                                                  "position": i, "run_status": "ran"} for i in range(1, 4)]}


class Alternatives(unittest.TestCase):
    def setUp(self):
        self.con = connect(":memory:")
        save_race(self.con, RaceRec("JRA", "05", "東京", YESTERDAY, 1, "jra", post_time="13:00", entries=horses()))
        self.con.commit()

    def tearDown(self):
        self.con.close()

    def count(self, table):
        return self.con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]

    def test_missing_and_disabled_make_no_network_requests(self):
        def no(*args): self.fail("unexpected request")
        self.assertEqual(alt.run(self.con, "cards", env={}, get=no, now=NOW)["status"], "missing_credentials")
        self.assertEqual(alt.run(self.con, "results", env={"KEIBA_AHR_KEY": "fake"}, get=no, now=NOW)["status"], "disabled")

    def test_unmapped_card_is_staged_without_creating_horses_or_races(self):
        out = alt.run(self.con, "cards", env=ENV, now=NOW,
                      get=lambda url, h: {"racecards": [card()] if "today" in url else []}, pause=lambda _: None)
        self.assertEqual((out["candidates"], out["cards"], out["staged"]), (1, 0, 1))
        self.assertEqual(self.count("race"), 1)
        self.assertEqual(self.count("horse"), 3)
        self.assertEqual(self.count("jra_alt_stage"), 1)
        self.assertEqual(self.count("odds_snapshot"), 0)

    def test_verified_card_reuses_official_ids_without_fake_odds(self):
        maps = {"races": {"tra:race_1": "J"+DAY.replace("-", "")+"0502"},
                "horses": {f"tra:h{i}": f"J{2020000000+i}" for i in range(1, 4)}}
        out = alt.run(self.con, "cards", env={**ENV, "KEIBA_ALT_IDENTITIES": json.dumps(maps)}, now=NOW,
                      get=lambda url, h: {"racecards": [card()] if "today" in url else []}, pause=lambda _: None)
        self.assertEqual(out["cards"], 1)
        self.assertEqual(self.count("race"), 2)
        self.assertEqual(self.count("horse"), 3)
        self.assertEqual(self.count("entry"), 6)
        self.assertEqual(self.count("odds_snapshot"), 0)
        self.assertEqual(self.count("payout"), 0)
        row = self.con.execute("SELECT source FROM race WHERE race_date=?", (DAY,)).fetchone()
        self.assertEqual(row[0], "jra_alt_cards")

    def test_later_roster_conflict_invalidates_alternative_card(self):
        maps = {"races": {"tra:race_1": "J"+DAY.replace("-", "")+"0502"},
                "horses": {f"tra:h{i}": f"J{2020000000+i}" for i in range(1, 4)}}
        c = alt._candidate(alt.TRA, card(), {DAY})
        self.assertEqual(alt.stage(self.con, c, maps, NOW), "card_imported")
        self.assertEqual(alt.stage(self.con, c, maps, NOW+timedelta(minutes=20)), "card_verified")
        c["entries"][0]["weight"] = 57
        self.assertEqual(alt.stage(self.con, c, maps, NOW+timedelta(minutes=30)), "card_conflict")
        self.assertEqual(self.con.execute("SELECT state FROM jra_alt_stage").fetchone()[0], "card_conflict")
        self.assertEqual(self.count("race"), 2)
        self.assertEqual(self.count("entry"), 6)

    def test_explicit_race_number_conflict_and_partial_fields_rejected(self):
        c = alt._candidate(alt.TRA, card(), {DAY})
        m = {"races": {"tra:race_1": "J"+DAY.replace("-", "")+"0503"}, "horses": {}}
        self.assertEqual(alt.stage(self.con, c, m, NOW), "identity_conflict")
        c["entries"].pop()
        self.assertEqual(alt.stage(self.con, c, m, NOW), "incomplete")
        self.assertEqual(self.count("race"), 1)

    def test_results_match_every_runner_and_keep_source_unchanged(self):
        def get(url, headers):
            self.assertIn("X-API-Key", headers)
            if "/results/" in url:
                return {"data": [{"region": "JPN", "course": "Tokyo", "date": YESTERDAY,
                                  "races": [{"race_id": "rc_1", "result_available": True}]}]}
            return {"data": detail()}
        out = alt.run(self.con, "results", env=ENV, now=NOW, get=get, pause=lambda _: None)
        self.assertEqual((out["requests"], out["results"]), (2, 1))
        self.assertEqual(self.count("result"), 3)
        self.assertEqual(self.count("payout"), 0)
        self.assertEqual(self.count("odds_snapshot"), 0)
        self.assertEqual(self.con.execute("SELECT source FROM race").fetchone()[0], "jra")
        self.assertEqual(alt.run(self.con, "results", env=ENV, now=NOW, get=get)["requests"], 0)

    def test_no_guessing_when_horse_or_post_time_differs(self):
        d = detail()
        d["runners"][0]["horse"] = "Wrong identity"
        c = alt._candidate(alt.AHR, d, {YESTERDAY}, result=True)
        self.assertEqual(alt.stage(self.con, c, alt._map(None), NOW), "identity_conflict")
        self.assertEqual(self.count("result"), 0)
        d = detail()
        d["time"] = "13:01"
        c = alt._candidate(alt.AHR, d, {YESTERDAY}, result=True)
        self.assertEqual(alt.stage(self.con, c, alt._map(None), NOW), "unmatched_result")
        self.assertEqual(self.count("result"), 0)

    def test_refusal_latches_only_one_source_and_no_retry(self):
        def denied(*args): raise alt.FeedError("http_error", 403)
        out = alt.run(self.con, "cards", env=ENV, now=NOW, get=denied)
        self.assertEqual((out["requests"], out["http_status"]), (1, 403))
        self.assertEqual(alt.run(self.con, "cards", env=ENV, now=NOW+timedelta(hours=7), get=denied)["requests"], 0)
        self.assertEqual(alt.run(self.con, "results", env=ENV, now=NOW, get=lambda *a: {"data":[]})["status"], "ok")

    def test_past_card_and_non_jra_ignored(self):
        row = card()
        row["off_dt"] = DAY+"T00:00:00Z"
        c = alt._candidate(alt.TRA, row, {DAY})
        m = {"races": {"tra:race_1": "J"+DAY.replace("-", "")+"0502"}, "horses": {}}
        self.assertEqual(alt.stage(self.con, c, m, NOW), "not_current_prestart")
        row["region"] = "GB"
        self.assertIsNone(alt._candidate(alt.TRA, row, {DAY}))

    def test_invalid_response_is_not_a_success_or_promoted(self):
        out = alt.run(self.con, "cards", env=ENV, now=NOW, get=lambda *a: {"error": "SECRET"})
        self.assertEqual((out["status"], out["requests"], out["cards"]), ("unexpected_schema", 1, 0))
        self.assertNotIn("SECRET", str(out))


if __name__ == "__main__":
    unittest.main()
