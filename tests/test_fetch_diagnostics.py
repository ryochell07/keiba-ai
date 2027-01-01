import pytest

from keiba_ai.fetch_diagnostics import jra_endpoint, jra_refusal_summary, redirect_label, sportsnavi_endpoint, sportsnavi_stop_summary


@pytest.mark.parametrize("url,expected", [
    ("https://www.jra.go.jp/robots.txt", "robots"),
    ("https://www.jra.go.jp/JRADB/accessD.html?CNAME=secret", "racecard"),
    ("https://www.jra.go.jp/JRADB/accessO.html", "odds"),
    ("https://www.jra.go.jp/JRADB/accessS.html", "result"),
    ("https://other.invalid/robots.txt?token=secret", "unknown"),
    ("https://www.jra.go.jp/secret-path", "unknown"),
    ("https://[malformed", "unknown"),
])
def test_endpoint_labels(url, expected):
    assert jra_endpoint(url) == expected


def test_summary_only_actual_refusals_since_success(con):
    def add(day, status, url, source="jra"):
        con.execute(
            "INSERT INTO fetch_log(source,url,fetched_at,http_status,bytes,attempts,ok) "
            "VALUES (?,?,?,?,0,1,?)",
            (source, url, f"2026-12-{day:02d}T10:00:00+09:00", status, int(status == 200)),
        )

    base = "https://www.jra.go.jp"
    add(8, 403, base + "/robots.txt")
    add(9, 200, base + "/JRADB/accessD.html")
    assert jra_refusal_summary(con) is None
    add(10, 403, base + "/JRADB/accessS.html")
    add(11, None, "parse")
    add(12, 429, base + "/JRADB/accessO.html?token=private")
    add(13, 403, "https://other.invalid", source="nar_csv")
    assert jra_refusal_summary(con) == (
        429, "odds", "2026-12-10T10:00:00+09:00", "2026-12-12T10:00:00+09:00", 2,
    )
    add(14, 200, base + "/JRADB/accessS.html")
    assert jra_refusal_summary(con) is None


SN = "https://sports.yahoo.co.jp"


@pytest.mark.parametrize("url,expected", [
    (SN + "/robots.txt", "robots"),
    (SN + "/keiba/schedule/monthly/", "schedule"),
    (SN + "/keiba/race/list/26060508", "race_list"),
    (SN + "/keiba/race/denma/2606050801", "racecard"),
    (SN + "/keiba/race/odds/tfw/2606050801", "odds"),
    (SN + "/secret-path", "unknown"),
    ("https://other.invalid/robots.txt", "unknown"),
    ("https://[malformed", "unknown"),
])
def test_sportsnavi_labels(url, expected):
    assert sportsnavi_endpoint(url) == expected


@pytest.mark.parametrize("target,expected", [
    (None, "not_recorded"),
    ("none", "no_location"),
    (SN + "/keiba/schedule/monthly/", "same_url"),
    (SN + "/keiba/schedule/", SN + "/keiba/schedule/"),
    ("http://sports.yahoo.co.jp/keiba/schedule/monthly/", "http://sports.yahoo.co.jp/keiba/schedule/monthly/"),
    ("https://login.yahoo.co.jp/config/login", "https://login.yahoo.co.jp/config/login"),
    (SN + "/a/SECRET123/b9f8", SN + "/a/*/*"),
    (SN + "/a/空白 あり", SN + "/a/*"),
    ("https://secret.example.com/path", "other_host"),
    ("https://yahoo.co.jp.example.com/path", "other_host"),
    ("https://[malformed", "no_location"),
])
def test_redirect_labels_hide_unknown_parts(target, expected):
    error = "HTTP 307" + (f" -> {target}" if target else "")
    assert redirect_label(SN + "/keiba/schedule/monthly/", error) == expected


def test_sportsnavi_stop_summary(con):
    def add(day, status, path, error=None, source="sportsnavi"):
        con.execute("INSERT INTO fetch_log(source,url,fetched_at,http_status,bytes,attempts,ok,error) VALUES (?,?,?,?,0,1,?,?)",
                    (source, SN + path, f"2026-12-{day:02d}T10:00:00+09:00", status, int(status == 200), error))

    assert sportsnavi_stop_summary(con) is None
    add(27, 307, "/robots.txt", "robots.txt を確認できない")  # この記録を始める前の行
    add(28, 403, "/robots.txt", source="jra")
    assert sportsnavi_stop_summary(con) == (307, "robots", "2026-12-27T10:00:00+09:00", "2026-12-27T10:00:00+09:00", 1, "not_recorded")
    add(29, 307, "/keiba/schedule/monthly/", f"HTTP 307 -> {SN}/keiba/")
    assert sportsnavi_stop_summary(con) == (307, "schedule", "2026-12-27T10:00:00+09:00", "2026-12-29T10:00:00+09:00", 2, SN + "/keiba/")
    add(30, None, "/keiba/schedule/monthly/", "ConnectTimeout()")
    assert sportsnavi_stop_summary(con)[0] == "no_response" and sportsnavi_stop_summary(con)[-1] == "-"
    add(31, 200, "/keiba/schedule/monthly/")
    assert sportsnavi_stop_summary(con) is None
