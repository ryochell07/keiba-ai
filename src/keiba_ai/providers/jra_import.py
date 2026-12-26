"""利用者が取得・保存を許された中央競馬 HTML のオフライン取り込み。
HTTP 要求は一切送らない。公開リポジトリへ HTML やデータを入れないこと。
"""
from __future__ import annotations

import hashlib
from pathlib import Path
from datetime import datetime

from ..db import JST, now_jst
from ..ingest import save_odds, save_race
from . import jra_parser as P

MAX_BYTES = 10 * 1024 * 1024


def import_html(con, path: Path, kind: str) -> dict:
    """1 ファイル単位で検証・確定する。未確定結果、確定済み出馬表の上書きを拒否。"""
    if path.stat().st_size > MAX_BYTES:
        raise ValueError("HTML が大きすぎます")
    raw = path.read_bytes()
    sha = "jra-html-" + kind + "-" + hashlib.sha256(raw).hexdigest()
    if con.execute("SELECT 1 FROM ingested_file WHERE sha256=?", (sha,)).fetchone():
        return {"imported": 0, "skipped": 1}
    if kind == "final-odds":
        # 発売中の保存 HTML には検証可能な取得時刻がないため、絶対に live オッズとしない。
        rid = P.odds_race_id(raw)
        odds = P.parse_odds(raw)
        if not odds.is_final or not odds.odds:
            raise ValueError("最終オッズとして確認できない")
        if not con.execute("SELECT 1 FROM result WHERE race_id=? AND finish_pos=1", (rid,)).fetchone():
            raise ValueError("確定結果を先に取り込んでください")
        try:
            n = save_odds(con, rid, odds.odds, "final", True, "jra_html")
            con.execute("INSERT INTO ingested_file(sha256,source,filename,imported_at,rows) VALUES (?,?,?,?,?)",
                        (sha, "jra_html", "offline.html", now_jst(), n))
            con.commit()
        except BaseException:
            con.rollback()
            raise
        return {"imported": 1, "skipped": 0, "odds": n}
    if kind == "result":
        race = P.parse_result(raw)
        if race.race_date > datetime.now(JST).date().isoformat():
            raise ValueError("未来日の結果を取り込まない")
        if not any(e.finish_pos == 1 for e in race.entries) or not any(p.bet_type == "win" for p in race.payouts):
            raise ValueError("確定結果ではありません")
    elif kind == "card":
        race = P.parse_racecard(raw)
        if not race.entries or not race.post_time:
            raise ValueError("枠順または発走時刻が未確定")
        post = datetime.fromisoformat(f"{race.race_date}T{race.post_time}:00+09:00")
        if post <= datetime.now(JST):
            raise ValueError("発走済みの出馬表は取り込まない")
        if con.execute("SELECT 1 FROM result WHERE race_id=? AND finish_pos=1", (race.race_id,)).fetchone():
            raise ValueError("確定結果を出馬表で上書きしない")
    else:
        raise ValueError("kind は result, card または final-odds")
    race.source = "jra_html"
    # HTTP 取得時刻を偽装しない。現時点に取り込んだ観測として記録する。
    try:
        save_race(con, race)
        con.execute("INSERT INTO ingested_file(sha256,source,filename,imported_at,rows) VALUES (?,?,?,?,?)",
                    (sha, "jra_html", "offline.html", now_jst(), len(race.entries)))
        con.commit()
    except BaseException:
        con.rollback()
        raise
    return {"imported": 1, "skipped": 0, "entries": len(race.entries)}
