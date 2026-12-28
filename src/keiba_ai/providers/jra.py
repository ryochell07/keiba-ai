"""JRA 公式サイト Provider。サイト内リンクを順にたどるだけで、チェック値の総当たりはしない。"""
from __future__ import annotations

import logging
import re
from datetime import date, datetime, timedelta

from ..db import JST, now_jst
from ..failures import clean_message, is_fatal, public_fields, record_failure
from ..http import FetchBlocked, FetchFailed, FetchStop, PoliteClient, load_raw, save_raw
from ..capture import exotics_due, win_place_due
from ..ingest import IntegrityError, save_odds, save_race
from . import jra_parser as P
from .base import Provider, RaceRec

log = logging.getLogger(__name__)
BASE = "https://www.jra.go.jp/JRADB"
PAST_TOP = "pw01skl00999999/B3"
CARD_TOP = "pw01dli00/F3"
ODDS_TOP = "pw15oli00/6D"
RESULT_TOP = "pw01sli00/AF"
_ID = re.compile(r"(\d{2})(\d{4})(\d{2})(\d{2})(\d{2})(\d{8})(?=Z|/)")


def race_id_from_cname(cname: str) -> str | None:
    m = _ID.search(cname)
    return f"J{m.group(6)}{m.group(1)}{m.group(5)}" if m else None


def race_date_from_cname(cname: str) -> str | None:
    m = _ID.search(cname)
    return f"{m.group(6)[:4]}-{m.group(6)[4:6]}-{m.group(6)[6:]}" if m else None


def race_date_from_srl(cname: str) -> str | None:
    m = re.search(r"(\d{8})/", cname)
    return f"{m.group(1)[:4]}-{m.group(1)[4:6]}-{m.group(1)[6:]}" if m else None


def card_links(page: bytes) -> dict[str, str]:
    """Both normal and archive links can be present for the same race."""
    out = {}
    for prefix in ("pw01dde10", "pw01dde01"):
        for c in P.links(page, prefix):
            rid = race_id_from_cname(c)
            if rid:
                out[rid] = c
    return out


class JraProvider(Provider):
    name = "jra"

    def __init__(self, client: PoliteClient):
        self.client = client
        self.recent_days: list[str] = []
        self.failed_races: list[str] = []   # この実行で取り込めなかったレース

    def _load_top(self) -> dict[str, str]:
        top = self._post("accessS.html", PAST_TOP)
        self.recent_days = P.links(top, "pw01srl10")
        table = P.parse_month_table(top)
        if not table:
            raise FetchFailed("過去検索の年月テーブルが見つからない (応答/構造変更)")
        return table

    def _post(self, page: str, cname: str) -> bytes:
        return self.client.fetch(f"{BASE}/{page}", data={"cname": cname}, ref=cname)

    def _get_result(self, cname: str, use_cache: bool = True) -> bytes:
        cached = load_raw("jra", cname) if use_cache else None
        if cached:
            return cached
        return self.client.fetch(f"{BASE}/accessS.html?CNAME={cname}", ref=cname)

    # --- 過去データ ----------------------------------------------------------------
    def month_race_cnames(self, table: dict[str, str], ym: tuple[int, int],
                          since: str | None = None, until: str | None = None) -> list[str]:
        y, m = ym
        check = table.get(f"{y % 100:02d}{m:02d}")
        # 当月分は月別ページに載らないことがあるので、検索トップの最新リンクも併用する
        days = {c for c in self.recent_days if (race_date_from_srl(c) or "").startswith(f"{y}-{m:02d}")}
        if check:
            month_page = self._post("accessS.html", f"pw01skl10{y}{m:02d}/{check}")
            days.update(P.links(month_page, "pw01srl10"))
            if not days and (y, m) < (datetime.now(JST).year, datetime.now(JST).month):
                raise FetchFailed("過去月の開催リンクが見つからない (応答/構造変更)")
        elif not days:
            log.warning("%d-%02d は検索対象外です", y, m)
            return []
        cnames: list[str] = []
        today = datetime.now(JST).date().isoformat()
        past, empty = 0, 0
        for day in sorted(days):
            d = race_date_from_srl(day)
            if not d or not d.startswith(f"{y}-{m:02d}") or (since and d < since) or (until and d > until):
                continue
            links = P.links(self._post("accessS.html", day), "pw01sde10")
            if d < today:
                past += 1
                empty += not links
            cnames.extend(links)
        # 当日の朝や、全レースが中止になった日はリンクがない。1日ごとには止めず、過去の日が全滅したときだけ構造変更とみなす
        if empty:
            log.warning("%d-%02d: 結果リンクのない開催日 %d/%d", y, m, empty, past)
        if past and empty == past and (past > 1 or not cnames):
            raise FetchFailed("開催日の結果リンクが見つからない (応答/構造変更)")
        return sorted(set(cnames))

    def backfill(self, con, months: list[tuple[int, int]], all_odds_since: str | None = None, stop_on_empty=False) -> dict:
        """指定月のレース結果と最終オッズを取得。処理済みレースは飛ばすので中断・再開できる。"""
        table = self._load_top()
        stats = {"races": 0, "skipped": 0, "failed": 0, "odds": 0, "warnings": 0}
        this_month = datetime.now(JST).strftime("%Y%m")
        for ym in months:
            marker = f"jra-month-{ym[0]}{ym[1]:02d}"
            # 確定済みの月は完了の記録があれば一覧ページも取りに行かない
            if con.execute("SELECT 1 FROM ingested_file WHERE sha256=?", (marker,)).fetchone():
                continue
            failed_before = stats["failed"]
            cnames = self.month_race_cnames(table, ym)
            for cname in sorted(cnames, reverse=True):
                self._ingest_past_race(con, cname, all_odds_since, stats)
            if cnames and stats["failed"] == failed_before and f"{ym[0]}{ym[1]:02d}" < this_month:
                con.execute("INSERT OR REPLACE INTO ingested_file(sha256,source,filename,imported_at,rows) VALUES (?,?,?,?,?)",
                            (marker, "jra", marker, now_jst(), len(cnames)))
                con.commit()
            log.info("%d-%02d 完了 %s", *ym, stats)
        return stats

    def _ingest_past_race(self, con, cname: str, all_odds_since: str | None, stats: dict, same_day: bool = False) -> None:
        rid = race_id_from_cname(cname)
        rdate = race_date_from_cname(cname)
        want_all = bool(all_odds_since and rdate and rdate >= all_odds_since)
        done_res = con.execute("SELECT 1 FROM result WHERE race_id=? LIMIT 1", (rid,)).fetchone()
        have = {r[0] for r in con.execute(
            "SELECT DISTINCT bet_type FROM odds_snapshot WHERE race_id=? AND is_final=1", (rid,))}
        if done_res and "win" in have and (not want_all or "trifecta" in have):
            stats["skipped"] += 1
            return
        try:
            # 当日は保存済みのページを使わず、単勝の払戻が出ていなければ取り込まずに次の実行で取り直す
            def parse_settled(content):
                race = P.parse_result(content, cname)
                if race.race_id != rid:
                    raise ValueError("レース ID と結果のヘッダが不一致")
                if not any(e.finish_pos == 1 for e in race.entries) or not any(p.bet_type == "win" for p in race.payouts):
                    raise ValueError("着順または払戻が未確定")
                return race

            cached = load_raw("jra", cname) if not same_day else None
            if cached:
                try:
                    race = parse_settled(cached)
                    content = cached
                except ValueError:
                    content = self._get_result(cname, use_cache=False)
                    race = parse_settled(content)
            else:
                content = self._get_result(cname, use_cache=False)
                race = parse_settled(content)
            save_raw("jra", cname, content)  # 未確定/不正ページはキャッシュしない
            stats["warnings"] += len(save_race(con, race))
            con.commit()  # 確定結果はオッズ取得が拒否されても保持
            links = P.links(content, "pw151ou")
            own = [c for c in links if race_id_from_cname(c) == race.race_id]
            if own:
                self._capture_all(con, race.race_id, own[0], want_all, stats, final_only=True)
            con.commit()
            stats["races"] += 1
        except (FetchFailed, ValueError, IntegrityError) as e:
            con.rollback()
            stats["failed"] += 1
            self.failed_races.append(rid)
            log.warning("失敗 %s", public_fields("JRA", "past_race", e, rid))
            # 'parse' はページを読めたが結果がなかった記録。中止のレースを見分けるのに使うので、通信の失敗とは分ける
            con.execute("INSERT INTO fetch_log(source,url,ref,fetched_at,http_status,bytes,attempts,ok,error)"
                        " VALUES ('jra',?,?,?,NULL,0,1,0,?)", ("fetch" if isinstance(e, FetchFailed) else "parse", cname, now_jst(), clean_message(e)))
            con.commit()

    def _capture_all(self, con, race_id: str, win_cname: str, exotics: bool, stats: dict, final_only=False) -> None:
        post = con.execute("SELECT race_date,post_time FROM race WHERE race_id=?", (race_id,)).fetchone()

        def store(page):
            if not page.odds:
                raise ValueError("オッズ表が空 (未発売または構造変更)")
            captured = "final" if page.is_final else now_jst()
            if not page.is_final:
                # 要求開始時ではなく応答受信時刻で判定。発走後の値を発走前に見せない。
                if final_only or not post or not post[1] or captured >= f"{post[0]}T{post[1]}:00+09:00":
                    return
            stats["odds"] += save_odds(con, race_id, page.odds, captured, page.is_final, "jra")
            con.commit()

        page = P.parse_odds(self._post("accessO.html", win_cname))
        store(page)
        if exotics and (not final_only or page.is_final):
            for name, c in page.tabs.items():
                if name != "win_place" and race_id_from_cname(c) == race_id:
                    store(P.parse_odds(self._post("accessO.html", c)))

    # --- 最新データ ----------------------------------------------------------------
    def update_results(self, con, days: int = 10, all_odds_days: int = 0) -> dict:
        """直近の確定結果を取り込む。"""
        today = datetime.now(JST).date()
        since = recovery_since(con, today, days)
        # 中断後、今日の結果だけが先に埋まっても欠損開始日は忘れない。
        con.execute("INSERT OR REPLACE INTO jra_result_recovery(id,since_date) VALUES (1,?)", (since,))
        con.commit()
        months = month_range(since[:7], today.strftime("%Y-%m"))
        odds_since = (today - timedelta(days=all_odds_days)).isoformat() if all_odds_days else None
        table = self._load_top()
        stats = {"races": 0, "skipped": 0, "failed": 0, "odds": 0, "warnings": 0}
        self.failed_races = []
        for ym in months:
            for cname in self.month_race_cnames(table, ym, since=since, until=today.isoformat()):
                d = race_date_from_cname(cname)
                if d and since <= d <= today.isoformat():
                    self._ingest_past_race(con, cname, odds_since, stats)
        # 中止のレースは何日待っても結果が出ない。失敗として数え続けると、回収の範囲が日ごとに広がり要求も増え続ける
        void = without_result(con)
        stats["no_result"] = sum(r in void for r in self.failed_races)
        stats["failed"] -= stats["no_result"]
        if not stats["failed"]:
            con.execute("DELETE FROM jra_result_recovery WHERE id=1")
            con.commit()
        return stats

    def update_today_results(self, con, settle_min: int = 10, now: datetime | None = None) -> dict:
        """当日のレースで、発走から settle_min 分たっても結果がないものを「レース結果」ページからたどって取り込む。
        該当するレースがなければ公式サイトへ要求しない。取り込んだレースは翌朝の update_results で飛ばされる。"""
        stats = {"races": 0, "skipped": 0, "failed": 0, "odds": 0, "warnings": 0, "pending": 0}
        now = now or datetime.now(JST)
        today = now.date().isoformat()
        pending = {r[0] for r in con.execute(
            """SELECT race_id FROM race r WHERE org='JRA' AND source<>'jra_alt_cards' AND race_date=? AND post_time IS NOT NULL AND post_time<=?
               AND NOT EXISTS (SELECT 1 FROM result x WHERE x.race_id=r.race_id AND x.finish_pos=1)""",
            (today, (now - timedelta(minutes=settle_min)).strftime("%H:%M")))}
        stats["pending"] = len(pending)
        if not pending:
            return stats
        top = self._post("accessS.html", RESULT_TOP)
        found = P.links(top, "pw01sde")
        for day in P.links(top, "pw01srl"):
            if race_date_from_srl(day) == today:
                found += P.links(self._post("accessS.html", day), "pw01sde")
        # 同じレースへのリンクが複数あれば1つだけ使う
        cnames = {race_id_from_cname(c): c for c in sorted(found) if race_id_from_cname(c) in pending}
        for cname in cnames.values():
            self._ingest_past_race(con, cname, None, stats, same_day=True)
        return stats

    def fetch_racecards(self, con) -> dict:
        """公開中の出馬表を取り込む。枠順確定前のレースは馬番がないので出走馬は未登録になる。"""
        stats = {"races": 0, "entries": 0, "failed": 0}
        top = self._post("accessD.html", CARD_TOP)
        days = P.links(top, "pw01drl")
        cards = card_links(top)
        for d in days:
            cards.update(card_links(self._post("accessD.html", d)))
        today = datetime.now(JST).date().isoformat()
        for cname in sorted(c for c in cards.values() if (race_date_from_cname(c) or "") >= today):
            try:
                race = P.parse_racecard(self.client.fetch(f"{BASE}/accessD.html?CNAME={cname}", ref=cname), cname)
                if race_id_from_cname(cname) != race.race_id:
                    raise ValueError("レース ID と出馬表ヘッダが不一致")
                if con.execute("SELECT 1 FROM result WHERE race_id=? AND finish_pos=1", (race.race_id,)).fetchone():
                    continue  # 結果確定済みの行を出馬表で上書きしない
                save_race(con, race)
                con.commit()
                stats["races"] += 1
                stats["entries"] += len(race.entries)
            except (FetchStop, FetchBlocked):
                con.rollback()
                raise
            except Exception as e:
                con.rollback()
                if is_fatal(e):
                    raise
                stats["failed"] += 1
                record_failure(con, "JRA", "card_race", e, race_id_from_cname(cname))
        return stats

    def capture_odds(self, con, exotics_within_min: int = 15) -> dict:
        """発売中オッズを取得時刻付きで保存。発走前のレースだけが対象で、確定前の値を上書きしない。"""
        stats = {"races": 0, "odds": 0, "failed": 0}
        now = datetime.now(JST)
        today = now.date().isoformat()
        pending = con.execute("SELECT race_id, post_time FROM race WHERE org='JRA' AND source<>'jra_alt_cards' AND race_date=? AND post_time IS NOT NULL", (today,)).fetchall()
        if not any(win_place_due(con, r[0], (datetime.fromisoformat(f"{today}T{r[1]}:00+09:00") - now).total_seconds() / 60, now) for r in pending):
            return stats  # 取得すべきレースがなければ公式サイトへ要求しない
        top = self._post("accessO.html", ODDS_TOP)
        day_pages = [c for c in P.links(top, "pw15orl") if race_date_from_cname(c) == today]
        wins = {c for c in P.links(top, "pw151ou") if race_date_from_cname(c) == today}
        for d in day_pages:
            wins.update(c for c in P.links(self._post("accessO.html", d), "pw151ou") if race_date_from_cname(c) == today)
        seen: set[str] = set()
        for cname in sorted(wins):
            rid = race_id_from_cname(cname)
            row = con.execute("SELECT post_time FROM race WHERE race_id=?", (rid,)).fetchone()
            if rid in seen or row is None or not row["post_time"]:
                continue
            seen.add(rid)
            post = datetime.fromisoformat(f"{today}T{row['post_time']}:00+09:00")
            mins = (post - now).total_seconds() / 60
            if mins < 0 or not win_place_due(con, rid, mins, now):
                continue
            try:
                self._capture_all(con, rid, cname, exotics_due(con, rid, mins, now, exotics_within_min), stats)
                con.commit()
                stats["races"] += 1
            except (FetchStop, FetchBlocked):
                con.rollback()
                raise
            except Exception as e:
                con.rollback()
                if is_fatal(e):
                    raise
                stats["failed"] += 1
                record_failure(con, "JRA", "odds_race", e, rid)
        return stats

    def run(self, con, **kw) -> dict:
        return self.update_results(con, **kw)


def without_result(con, min_days: int = 3) -> set[str]:
    """開催日の翌日以降に、別々の日に min_days 回以上ページを読めたのに結果がなかったレース (中止など)。"""
    seen: dict[str, set[str]] = {}
    for ref, day in con.execute("SELECT DISTINCT ref, substr(fetched_at,1,10) FROM fetch_log WHERE source='jra' AND url='parse' AND ok=0 AND ref IS NOT NULL"):
        rid, d = race_id_from_cname(ref), race_date_from_cname(ref)
        if rid and d and day > d:
            seen.setdefault(rid, set()).add(day)
    return {rid for rid, days in seen.items() if len(days) >= min_days}


def recovery_since(con, today: date, days: int = 10, max_auto_days: int = 90) -> str:
    """結果（出馬表ではない）の最終日が古い場合は自動的に遡る。長期欠損は backfill で対応。"""
    if days < 0:
        raise ValueError("days は 0 以上")
    since = today - timedelta(days=days)
    floor = min(since, today - timedelta(days=max_auto_days))
    latest = con.execute("""SELECT MAX(race_date) FROM race r WHERE org='JRA' AND race_date<=?
                         AND EXISTS (SELECT 1 FROM result x WHERE x.race_id=r.race_id AND x.finish_pos=1)
                         AND (NOT EXISTS (SELECT 1 FROM jra_alt_stage a WHERE a.race_id=r.race_id AND a.state='result_imported')
                              OR EXISTS (SELECT 1 FROM payout p WHERE p.race_id=r.race_id AND p.bet_type='win'))""",
                         (today.isoformat(),)).fetchone()[0]
    if latest:
        since = min(since, max(floor, date.fromisoformat(latest) - timedelta(days=1)))
    # 一部の結果だけを回収して最終日が進んでも、出馬表がある未確定の過去レースは再確認。
    unsettled = con.execute("""SELECT race_id,race_date FROM race r WHERE org='JRA' AND race_date BETWEEN ? AND ?
                            AND NOT EXISTS (SELECT 1 FROM result x WHERE x.race_id=r.race_id AND x.finish_pos=1) ORDER BY race_date""",
                            (floor.isoformat(), (today - timedelta(days=1)).isoformat())).fetchall()
    void = without_result(con) if unsettled else set()
    earliest = next((d for rid, d in unsettled if rid not in void), None)
    if earliest:
        since = min(since, date.fromisoformat(earliest))
    checkpoint = con.execute("SELECT since_date FROM jra_result_recovery WHERE id=1").fetchone()
    if checkpoint:
        # 既に開始した回収は自動上限を越えても忘れない。要求数上限は従来どおり。
        since = min(since, date.fromisoformat(checkpoint[0]))
    return since.isoformat()


def month_range(start: str, end: str) -> list[tuple[int, int]]:
    """YYYY-MM の範囲を新しい順に返す。"""
    y, m = map(int, end.split("-"))
    sy, sm = map(int, start.split("-"))
    out = []
    while (y, m) >= (sy, sm):
        out.append((y, m))
        y, m = (y - 1, 12) if m == 1 else (y, m - 1)
    return out
