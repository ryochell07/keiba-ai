"""回復・診断・オフライン経路の架空データによる回帰テスト。"""
from datetime import date, datetime, timedelta

import pytest

from keiba_ai.db import JST
from keiba_ai.ev import coherent_market, latest_odds
from keiba_ai.http import FetchCooldown, FetchRefused, PoliteClient, cooldown_status
from keiba_ai.ingest import save_odds, save_race
from keiba_ai.monitor import odds_quality
from keiba_ai.providers.base import OddsRec
from keiba_ai.http import FetchFailed
from keiba_ai.providers.jra import JraProvider, recovery_since, without_result
from keiba_ai.providers.jra_import import import_html
from conftest import make_race
from test_http import CONF, Session, Resp
from test_jra_parser import RESULT

URL = "https://example.test/path?token=fake-private-value"


class Refusal(Session):
    def __init__(self, status, robots=False, retry_after=None):
        super().__init__()
        self.status, self.refuse_robots, self.retry_after = status, robots, retry_after

    def get(self, url, **kw):
        self.calls.append(url)
        if url.endswith("/robots.txt") and not self.refuse_robots:
            return Resp(200, self.robots)
        r = Resp(self.status)
        r.headers = {"Retry-After": self.retry_after} if self.retry_after else {}
        return r

    post = get


@pytest.mark.parametrize("status,robots", [(403, False), (429, False), (401, True), (429, True)])
def test_refusal_is_persistent_without_additional_requests(con, caplog, status, robots):
    a = Refusal(status, robots, "172800")
    c = PoliteClient("jra", CONF, con, a, sleep=lambda _: None)
    with pytest.raises(FetchRefused) as e:
        c.fetch(URL)
    assert e.value.status == status
    assert datetime.fromisoformat(e.value.until) > datetime.now(JST) + timedelta(hours=47)
    assert len(a.calls) == (1 if robots else 2)
    assert "fake-private-value" not in caplog.text
    b = Session()
    new_process = PoliteClient("jra", CONF, con, b, sleep=lambda _: None)
    with pytest.raises(FetchCooldown):
        new_process.fetch(URL)
    assert b.calls == []
    assert cooldown_status(con, "jra")[0] == status
    # 別主催者は影響されない
    assert PoliteClient("nar_csv", CONF, con, b, sleep=lambda _: None).fetch(URL) == b"ok"
    # 待機が終われば同じ取得方法で再開する
    con.execute("UPDATE fetch_cooldown SET until_at=? WHERE source='jra'",
                ((datetime.now(JST) - timedelta(seconds=1)).isoformat(),))
    assert PoliteClient("jra", CONF, con, b, sleep=lambda _: None).fetch(URL) == b"ok"


def test_old_fetch_log_also_stops_retry(con):
    con.execute("INSERT INTO fetch_log(source,url,fetched_at,http_status,bytes,attempts,ok) VALUES ('jra','masked',?,403,0,1,0)",
                (datetime.now(JST).isoformat(),))
    assert cooldown_status(con, "jra")[0] == 403
    c = Session()
    with pytest.raises(FetchCooldown):
        PoliteClient("jra", CONF, con, c, sleep=lambda _: None).fetch(URL)
    assert c.calls == []


def test_gap_recovers_across_months_and_ignores_future_cards(con):
    save_race(con, make_race("2026-10-25"))
    save_race(con, make_race("2026-12-26", finished=False))
    assert recovery_since(con, date(2026, 12, 26)) == "2026-10-24"
    con.execute("INSERT INTO jra_result_recovery VALUES (1,'2026-10-24')")
    save_race(con, make_race("2026-12-20"))
    assert recovery_since(con, date(2026, 12, 26)) == "2026-10-24"


def test_update_fetches_every_missing_month_and_remembers_interruption(con, monkeypatch):
    save_race(con, make_race("2026-10-25"))
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 26, tzinfo=JST)
    monkeypatch.setattr("keiba_ai.providers.jra.datetime", Clock)
    p = JraProvider(None)
    monkeypatch.setattr(p, "_load_top", lambda: {"test": "table"})
    months = []
    def month(table, ym, **kwargs):
        months.append((ym, kwargs["since"]))
        if ym == (2026, 11):
            raise FetchRefused(403, "2026-12-27T00:00:00+09:00")
        return []
    monkeypatch.setattr(p, "month_race_cnames", month)
    with pytest.raises(FetchRefused):
        p.update_results(con)
    assert months == [((2026, 12), "2026-10-24"), ((2026, 11), "2026-10-24")]
    save_race(con, make_race("2026-12-20"))
    months.clear()
    monkeypatch.setattr(p, "month_race_cnames", lambda t, ym, **kw: months.append((ym, kw["since"])) or [])
    p.update_results(con)
    assert months == [((2026, 12), "2026-10-24"), ((2026, 11), "2026-10-24"), ((2026, 10), "2026-10-24")]
    assert con.execute("SELECT COUNT(*) FROM jra_result_recovery").fetchone()[0] == 0


def test_offline_result_is_idempotent_and_no_unsettled_result(con, tmp_path):
    path = tmp_path / "result.html"
    path.write_bytes(RESULT.encode("cp932"))
    assert import_html(con, path, "result")["imported"] == 1
    assert import_html(con, path, "result")["skipped"] == 1
    assert con.execute("SELECT source FROM race").fetchone()[0] == "jra_html"
    path.write_bytes(RESULT.split('<div class="refund_area">')[0].encode("cp932"))
    with pytest.raises(ValueError):
        import_html(con, path, "result")
    assert con.execute("SELECT COUNT(*) FROM race").fetchone()[0] == 1


def test_mixed_market_and_bad_final_flag_do_not_become_complete(con):
    r = make_race("2030-01-01", n=3, finished=False)
    save_race(con, r)
    a, b = "2030-01-01T14:00:00+09:00", "2030-01-01T14:10:00+09:00"
    save_odds(con, r.race_id, [OddsRec("win", str(u), 3.0) for u in [1, 2, 3]], a, False, "t")
    save_odds(con, r.race_id, [OddsRec("win", "1", 2.5)], b, False, "t")
    assert not coherent_market(latest_odds(con, r.race_id, b, False), [1, 2, 3])
    save_odds(con, r.race_id, [OddsRec("win", "1", 1.5)], "2030-01-01T14:11:00+09:00", True, "t")
    assert latest_odds(con, r.race_id, "2030-01-01T14:12:00+09:00", False)[("win", "1")]["odds"] == 2.5
    save_odds(con, r.race_id, [OddsRec("win", str(u), 2.0 + u) for u in [2, 3]], b, False, "t")
    assert coherent_market(latest_odds(con, r.race_id, b, False), [1, 2, 3])
    save_odds(con, r.race_id, [OddsRec("win", "4", 2.0)], b, False, "t")
    assert not coherent_market(latest_odds(con, r.race_id, b, False), [1, 2, 3])


def test_odds_quality_is_not_full_coverage_when_only_some_runners_are_seen(con):
    r = make_race("2030-01-01", n=3)
    save_race(con, r)
    save_odds(con, r.race_id, [OddsRec("win", "1", 2.0), OddsRec("win", "2", 3.0)],
              "2030-01-01T14:49:00+09:00", False, "t")
    out = odds_quality(con, r.race_date, "JRA", now=datetime(2030, 1, 1, 16, tzinfo=JST))
    assert out["any_rate"] == 0 and out["t10_rate"] == 0
    assert out["missing_rate"] == pytest.approx(1/3)


def test_offline_final_odds_never_treats_saved_live_page_as_prestart(con, tmp_path):
    from test_jra_parser import HEADER
    path = tmp_path / "result.html"
    path.write_bytes(RESULT.encode("utf-8"))
    import_html(con, path, "result")
    odds = f"""<div id="contentsBody">{HEADER}<table class="tanpuku"><tr>
        <td class="num">3</td><td class="odds_tan">3.2</td></tr></table></div>"""
    path.write_bytes(odds.encode("utf-8"))
    with pytest.raises(ValueError):
        import_html(con, path, "final-odds")
    path.write_bytes(odds.replace("race_header\">", "race_header\">最終オッズ").encode("utf-8"))
    assert import_html(con, path, "final-odds")["odds"] == 1
    assert con.execute("SELECT is_final,captured_at FROM odds_snapshot").fetchone()[:] == (1, "final")


def test_許諾のある取得元の一時的な403は1時間で再開する(con):
    granted = {**CONF, "permission": {"status": "granted"}}
    with pytest.raises(FetchRefused) as e:
        PoliteClient("nar_csv", granted, con, Refusal(403), sleep=lambda _: None).fetch(URL)
    wait = datetime.fromisoformat(e.value.until) - datetime.now(JST)
    assert timedelta(minutes=58) < wait < timedelta(minutes=62)
    with pytest.raises(FetchRefused) as e:
        PoliteClient("jra", CONF, con, Refusal(403), sleep=lambda _: None).fetch(URL)
    assert datetime.fromisoformat(e.value.until) - datetime.now(JST) > timedelta(hours=23)


def _cname(day, no=1):
    return f"pw01sde1006{day[:4]}0501{no:02d}{day.replace('-', '')}Z/00"


def _srl(day):
    return f"pw01srl1006{day[:4]}0501{day.replace('-', '')}/00"


@pytest.fixture
def calendar(monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 26, 7, tzinfo=JST)
    monkeypatch.setattr("keiba_ai.providers.jra.datetime", Clock)

    def build(links):
        p = JraProvider(None)
        p.recent_days = [_srl(d) for d in links]
        monkeypatch.setattr(p, "_post", lambda page, c: next((d for d in links if _srl(d) == c), "month"))
        monkeypatch.setattr("keiba_ai.providers.jra.P.links", lambda page, prefix: links.get(page, []) if prefix == "pw01sde10" else [])
        return p
    return build


def test_結果がまだない当日と全レース中止の日があっても他の日は取り込む(calendar):
    p = calendar({"2026-12-19": [_cname("2026-12-19")], "2026-12-20": [], "2026-12-26": []})
    assert p.month_race_cnames({}, (2026, 12)) == [_cname("2026-12-19")]


def test_過去の開催日がすべて空なら構造変更として止める(calendar):
    p = calendar({"2026-12-19": [], "2026-12-20": [], "2026-12-26": [_cname("2026-12-26")]})
    with pytest.raises(FetchFailed):
        p.month_race_cnames({}, (2026, 12))


def _parse_failures(con, day, dates, url="parse"):
    for d in dates:
        con.execute("INSERT INTO fetch_log(source,url,ref,fetched_at,attempts,ok) VALUES ('jra',?,?,?,1,0)", (url, _cname(day), f"{d}T07:10:00+09:00"))


def test_中止のレースで回収の範囲が広がり続けない(con, calendar, monkeypatch):
    void = make_race("2026-11-15", course="06", finished=False)
    save_race(con, void)
    save_race(con, make_race("2026-12-20", course="06"))
    today = date(2026, 12, 26)
    # 当日の失敗と通信の失敗は、中止の判断に数えない
    _parse_failures(con, "2026-11-15", ["2026-11-15"] * 3 + ["2026-11-16", "2026-11-17"])
    _parse_failures(con, "2026-11-15", ["2026-11-18", "2026-11-19"], url="fetch")
    assert without_result(con) == set()
    assert recovery_since(con, today) == "2026-11-15"
    _parse_failures(con, "2026-11-15", ["2026-11-20"])
    assert without_result(con) == {void.race_id}
    assert recovery_since(con, today) == "2026-12-16"

    # 残った失敗が中止のレースだけなら、回収は終わったとみなす
    p = calendar({})
    monkeypatch.setattr(p, "_load_top", lambda: {})
    monkeypatch.setattr(p, "month_race_cnames", lambda t, ym, **kw: [_cname("2026-12-20")] if ym == (2026, 12) else [])

    def fail(rid):
        def ingest(con, cname, since, stats, same_day=False):
            stats["failed"] += 1
            p.failed_races.append(rid)
        return ingest
    monkeypatch.setattr(p, "_ingest_past_race", fail(void.race_id))
    out = p.update_results(con)
    assert (out["failed"], out["no_result"]) == (0, 1)
    assert con.execute("SELECT COUNT(*) FROM jra_result_recovery").fetchone()[0] == 0
    monkeypatch.setattr(p, "_ingest_past_race", fail("J202612200601"))
    assert p.update_results(con)["failed"] == 1
    assert con.execute("SELECT COUNT(*) FROM jra_result_recovery").fetchone()[0] == 1


def test_あとで取り消した馬がいても取れた回として数える(con):
    r = make_race("2030-01-01", n=4)
    r.entries[3].status, r.entries[3].finish_pos = "scratched", None
    if not any(e.finish_pos == 1 for e in r.entries):
        r.entries[0].finish_pos = 1
    save_race(con, r)
    save_odds(con, r.race_id, [OddsRec("win", str(u), 2.0 + u) for u in (1, 2, 3, 4)], "2030-01-01T14:25:00+09:00", False, "t")
    save_odds(con, r.race_id, [OddsRec("win", str(u), 2.0 + u) for u in (1, 2, 3)], "2030-01-01T14:48:00+09:00", False, "t")
    out = odds_quality(con, r.race_date, "JRA", now=datetime(2030, 1, 1, 16, tzinfo=JST))
    assert (out["t30_rate"], out["t10_rate"], out["missing_rate"], out["n_snapshots"]) == (1.0, 1.0, 0.0, 2)
