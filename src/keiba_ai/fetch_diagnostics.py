"""公開ログ向けの取得拒否診断。保存済みの HTTP 履歴だけを読む。"""
import re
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


_SPORTSNAVI = (("/robots.txt", "robots"), ("/keiba/schedule/monthly/", "schedule"), ("/keiba/race/list/", "race_list"),
               ("/keiba/race/denma/", "racecard"), ("/keiba/race/odds/", "odds"))
_TARGET = re.compile(r" -> (none|https?://.+)$")


def sportsnavi_endpoint(url: str) -> str:
    try:
        parts = urlsplit(url)
        if parts.scheme != "https" or parts.netloc != "sports.yahoo.co.jp":
            return "unknown"
        return next((label for prefix, label in _SPORTSNAVI if parts.path.startswith(prefix)), "unknown")
    except ValueError:
        return "unknown"


def redirect_label(url: str, error: str | None) -> str:
    """転送先の種類。Yahoo! JAPAN 以外のホストと、単語に見えないパスの部分は伏せる。"""
    found = _TARGET.search(error or "")
    if not found:
        return "not_recorded"  # この記録を始める前の行
    if found[1] == "none":
        return "no_location"
    try:
        origin, target = urlsplit(url), urlsplit(found[1])
        host = target.hostname or ""
    except ValueError:
        return "no_location"
    if (target.scheme, host, target.path) == (origin.scheme, origin.hostname, origin.path):
        return "same_url"
    if not re.fullmatch(r"(?:[a-z-]{1,20}\.){0,3}yahoo\.co\.jp", host):
        return "other_host"
    path = "/".join(p if re.fullmatch(r"[a-z][a-z_.-]{0,19}|", p) else "*" for p in target.path.split("/")[:8])
    return f"{target.scheme}://{host}{path}"


def sportsnavi_stop_summary(con) -> tuple | None:
    """最後に取得できたあとの失敗: 状態、止まったページ、最初と最後の時刻、件数、転送先の種類。"""
    rows = con.execute(
        "SELECT url, http_status, fetched_at, error FROM fetch_log WHERE source='sportsnavi' AND ok=0 AND id>"
        "(SELECT COALESCE(MAX(id), 0) FROM fetch_log WHERE source='sportsnavi' AND ok=1) ORDER BY id").fetchall()
    if not rows:
        return None
    url, status, last, error = rows[-1]
    moved = (status and 300 <= status < 400) or _TARGET.search(error or "")  # robots.txt は転送をたどった先で止まることもある
    target = redirect_label(url, error) if moved else "-"
    return status or "no_response", sportsnavi_endpoint(url), rows[0][2], last, len(rows), target
