import pytest

from keiba_ai.fetch_diagnostics import jra_endpoint, jra_refusal_summary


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
