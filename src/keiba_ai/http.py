"""礼儀正しい HTTP クライアント。robots 遵守・レート制限・再試行・取得履歴を一元管理する。"""
from __future__ import annotations

import gzip
import hashlib
import logging
import sqlite3
import time
from pathlib import Path
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from urllib.parse import urljoin, urlparse
from urllib.robotparser import RobotFileParser

import requests

from . import config
from .db import JST, now_jst
from .redact import mask_text, mask_url

log = logging.getLogger(__name__)


class FetchBlocked(RuntimeError):
    """robots/規約/設定により取得してはいけない。回避せず呼び出し側で停止・代替する。"""


class FetchStop(RuntimeError):
    """403/429 等、サイト側が拒否している、または要求数上限に達したので実行全体を止める。"""


class FetchRefused(FetchStop):
    """HTTP 拒否。公開ログには固定の HTTP ステータスと待機期限だけを出せる。"""

    def __init__(self, status: int, until: str):
        self.status, self.until = status, until
        super().__init__(f"HTTP {status}; 再確認は {until} 以降")


class FetchCooldown(FetchRefused):
    """前回の拒否による待機中 (HTTP 要求は送っていない)。"""


def _retry_until(status: int, now: datetime, retry_after: str | None = None, granted: bool = False) -> datetime:
    # 長時間続く拒否に対する頻繁な再要求を防ぐ。Retry-After が長ければ必ず尊重。
    # 運営者の許諾がある取得元は、一時的な 403 で丸1日の予測を失わないように1時間にする (以前は待機なしで約30分ごとに再要求)
    until = now + timedelta(hours=1 if status == 429 or granted else 24)
    if retry_after:
        try:
            if retry_after.strip().isdigit():
                parsed = now + timedelta(seconds=int(retry_after))
            else:
                parsed = parsedate_to_datetime(retry_after)
            if parsed.tzinfo is not None:
                until = max(until, parsed.astimezone(JST))
        except (ValueError, TypeError, OverflowError):
            pass
    return until


def cooldown_status(con, source: str, now: datetime | None = None, granted: bool = False) -> tuple[int, str] | None:
    """最新の実際の拒否を確認。旧 DB の取得履歴からも復旧できる。"""
    now = now or datetime.now(JST)
    row = con.execute("SELECT http_status, until_at FROM fetch_cooldown WHERE source=?", (source,)).fetchone()
    if row:
        if datetime.fromisoformat(row[1]) > now:
            return int(row[0]), row[1]
        return None
    # 既存版の FetchStop にも実際の HTTP 状態は fetch_log に記録されている。
    row = con.execute("""SELECT http_status, fetched_at FROM fetch_log
                         WHERE source=? AND http_status IS NOT NULL
                         ORDER BY id DESC LIMIT 1""", (source,)).fetchone()
    if row and row[0] in (401, 403, 429):
        until = _retry_until(row[0], datetime.fromisoformat(row[1]), granted=granted)
        if until > now:
            return int(row[0]), until.isoformat(timespec="seconds")
    return None


class FetchLimit(FetchStop):
    """1回の実行の要求数上限に到達。異常ではなく、次回の実行で続きを取得する。"""


class FetchFailed(RuntimeError):
    """再試行しても取得できなかった。"""


def _redirect_note(r, url: str) -> str:
    """転送 (3xx) の行き先を取得記録に残す。たどらず、クエリと認証情報は捨てる。"""
    if not 300 <= r.status_code < 400:
        return ""
    location = getattr(r, "headers", {}).get("Location")
    try:
        target = urlparse(urljoin(url, location)) if location else None
        if target and target.hostname:
            return f" -> {target.scheme}://{target.hostname}{target.path}"
    except ValueError:
        pass
    return " -> none"


ROBOTS_MAX_REDIRECTS = 5  # RFC 9309 2.3.1.2


def _same_site_target(r, url: str) -> str | None:
    """同じサイト (同じ scheme とホスト) への転送先。ほかのホスト・ログイン用の別サイトなどは None。"""
    location = getattr(r, "headers", {}).get("Location")
    if not location:
        return None
    try:
        here, target = urlparse(url), urlparse(urljoin(url, location))
    except ValueError:
        return None
    if (target.scheme, target.netloc) != (here.scheme, here.netloc):
        return None
    return target._replace(fragment="").geturl()


class PoliteClient:
    def __init__(self, source: str, conf: dict, con: sqlite3.Connection | None = None,
                 session: requests.Session | None = None, max_requests: int = 6000, retries: int = 3,
                 sleep=time.sleep):
        self.source, self.conf, self.con = source, conf, con
        self.session = session or requests.Session()
        self.session.headers["User-Agent"] = config.USER_AGENT
        self.min_interval = float(conf.get("min_interval_sec", 3.0))
        self.max_requests, self.retries, self.sleep = max_requests, retries, sleep
        self.granted = conf.get("permission", {}).get("status") == "granted"
        self.requests_made = 0
        self._last = 0.0
        self._robots: dict[str, RobotFileParser] = {}
        self._cooldown: tuple[int, str] | None = None
        self._cooldown_checked = False

    def _check_cooldown(self) -> None:
        wait = self._cooldown
        if not self._cooldown_checked and self.con is not None:
            self._cooldown = wait = cooldown_status(self.con, self.source, granted=self.granted)
            self._cooldown_checked = True
        if wait and datetime.fromisoformat(wait[1]) > datetime.now(JST):
            raise FetchCooldown(*wait)

    def _refused(self, r, url, ref, attempt):
        until = _retry_until(r.status_code, datetime.now(JST), getattr(r, "headers", {}).get("Retry-After"), self.granted)
        self._cooldown = (r.status_code, until.isoformat(timespec="seconds"))
        self._cooldown_checked = True
        if self.con is not None:
            self.con.execute("INSERT OR REPLACE INTO fetch_cooldown(source,http_status,until_at) VALUES (?,?,?)",
                             (self.source, *self._cooldown))
        self._log(url, ref, r.status_code, 0, attempt, False, "拒否されたため停止")
        log.warning("HTTP refused: source=%s status=%d retry_not_before=%s", self.source, *self._cooldown)
        raise FetchRefused(*self._cooldown)

    # --- 許可判定 -----------------------------------------------------------------
    def _robots_response(self, url: str):
        """robots.txt の最終的な応答と、最後の転送の記録。

        存在しない robots.txt を 404 のページへ転送するサイトがある。RFC 9309 に従い5回まで転送をたどって
        404 かどうかを確かめる。たどるのは同じサイトの中だけで、1回ごとに通常の間隔を空ける。"""
        moved = ""
        for _ in range(ROBOTS_MAX_REDIRECTS + 1):
            self._throttle()
            try:
                r = self.session.get(url, timeout=30, allow_redirects=False)
            except requests.RequestException:
                raise FetchFailed("robots.txt の取得に失敗") from None
            if not 300 <= r.status_code < 400:
                break
            moved = _redirect_note(r, url)
            target = _same_site_target(r, url)
            if target is None or target == url:
                break
            url = target
        return r, moved

    def _robots_for(self, url: str) -> RobotFileParser:
        p = urlparse(url)
        base = f"{p.scheme}://{p.netloc}"
        if base not in self._robots:
            rp = RobotFileParser()
            r, moved = self._robots_response(base + "/robots.txt")
            if r.status_code in (401, 403, 429):
                self._refused(r, base + "/robots.txt", None, 1)
            # 転送先が普通のページ (ログインやお知らせの HTML) なら、ルールを読めたことにしない
            page = bool(moved) and r.status_code == 200 and not getattr(r, "headers", {}).get(
                "Content-Type", "").lower().startswith("text/plain")
            if page or r.status_code not in (200, 404, 410):
                self._log(base + "/robots.txt", None, r.status_code, 0, 1, False,
                          "robots.txt を確認できない" + moved)
                raise FetchFailed(f"robots.txt HTTP {r.status_code}")  # 不明なら取得しない
            rp.parse(r.text.splitlines() if r.status_code == 200 else [])
            delay = rp.crawl_delay(config.USER_AGENT)
            if delay:
                self.min_interval = max(self.min_interval, float(delay))
            self._robots[base] = rp
        return self._robots[base]

    def check_allowed(self, url: str) -> None:
        if not self.conf.get("enabled"):
            raise FetchBlocked(f"{self.source}: 無効化されています")
        if not (self.conf.get("automated_fetch") or self.granted):
            raise FetchBlocked(f"{self.source}: 自動取得は無効です (config/sources.yaml)")
        self._check_cooldown()
        if not self.granted and not self._robots_for(url).can_fetch(config.USER_AGENT, url):
            raise FetchBlocked(f"{self.source}: robots.txt で禁止: {url}")

    # --- 取得 ---------------------------------------------------------------------
    def _throttle(self) -> None:
        wait = self.min_interval - (time.monotonic() - self._last)
        if wait > 0:
            self.sleep(wait)
        self._last = time.monotonic()

    def _log(self, url, ref, status, size, attempts, ok, error=None) -> None:
        if self.con is None:
            return
        self.con.execute(
            "INSERT INTO fetch_log(source,url,ref,fetched_at,http_status,bytes,attempts,ok,error)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (self.source, mask_url(url), ref, now_jst(), status, size, attempts, int(ok), mask_text(error) if error else error))
        self.con.commit()

    def fetch(self, url: str, data: dict | None = None, ref: str | None = None) -> bytes:
        self.check_allowed(url)
        last_err, status = None, None
        for attempt in range(1, self.retries + 1):
            if self.requests_made >= self.max_requests:
                raise FetchLimit(f"1回の実行の要求数上限 {self.max_requests} に達しました")
            self._throttle()
            self.requests_made += 1
            try:
                r = (self.session.post(url, data=data, timeout=60, allow_redirects=False) if data
                     else self.session.get(url, timeout=60, allow_redirects=False))
                status = r.status_code
                if status == 200:
                    self._log(url, ref, status, len(r.content), attempt, True)
                    return r.content
                if status in (401, 403, 429):
                    self._refused(r, url, ref, attempt)
                last_err = f"HTTP {status}" + _redirect_note(r, url)
                if status < 500:
                    break  # 3xx/4xx は再試行しても変わらない
            except requests.RequestException as e:
                last_err = repr(e)
            self.sleep(min(60.0, 5.0 * 2 ** (attempt - 1)))
        self._log(url, ref, status, 0, attempt, False, last_err)
        raise FetchFailed(f"{url}: {last_err}")


def raw_path(source: str, key: str) -> Path:
    h = hashlib.sha1(key.encode()).hexdigest()
    return config.RAW / source / h[:2] / f"{key.replace('/', '_')}.gz"


def save_raw(source: str, key: str, content: bytes) -> None:
    p = raw_path(source, key)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(gzip.compress(content, 6))


def load_raw(source: str, key: str) -> bytes | None:
    p = raw_path(source, key)
    return gzip.decompress(p.read_bytes()) if p.exists() else None
