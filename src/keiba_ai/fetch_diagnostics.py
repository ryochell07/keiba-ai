"""公開ログ向けの取得拒否診断。保存済みの HTTP 履歴だけを読む。"""
from urllib.parse import urlsplit


def jra_endpoint(url: str) -> str:
    """URL そのものではなく、既知の固定ラベルだけを返す。"""
    try:
        parts = urlsplit(url)
        if parts.scheme != "https" or parts.netloc != "www.jra.go.jp":
            return "unknown"
        return {
            "/robots.txt": "robots",
            "/JRADB/accessD.html": "racecard",
            "/JRADB/accessO.html": "odds",
            "/JRADB/accessS.html": "result",
        }.get(parts.path, "unknown")
    except ValueError:
        return "unknown"


def jra_refusal_summary(con) -> tuple | None:
    """最後の HTTP 200 以降の実際の拒否のみ。解析失敗・待機中は数えない。"""
    last_ok = con.execute(
        "SELECT COALESCE(MAX(id), 0) FROM fetch_log "
        "WHERE source='jra' AND http_status=200 AND ok=1"
    ).fetchone()[0]
    rows = con.execute(
        "SELECT url, http_status, fetched_at FROM fetch_log "
        "WHERE source='jra' AND id>? AND http_status IN (401,403,429) AND ok=0 "
        "ORDER BY id", (last_ok,)
    ).fetchall()
    if not rows:
        return None
    url, status, last = rows[-1]
    return int(status), jra_endpoint(url), rows[0][2], last, len(rows)
