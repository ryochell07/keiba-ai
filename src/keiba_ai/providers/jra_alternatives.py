"""Independent, credentialed free-tier feeds. Never fetch JRA or manufacture tote odds.

Third-party IDs are not JRA IDs. Keep candidates in the private DB until verified.
The public logs contain aggregate counts and HTTP status codes only.
"""
from __future__ import annotations

import base64
import json
import os
import re
import time
from datetime import date, datetime, timedelta, timezone
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener

from ..db import JST
from ..ingest import save_race
from .base import EntryRec, RaceRec

TRA = "tra"
AHR = "ahr"
COURSES = dict(zip(("sapporo", "hakodate", "fukushima", "niigata", "tokyo", "nakayama", "chukyo", "kyoto", "hanshin", "kokura"),
                   ((f"{i:02d}", n) for i, n in enumerate(("札幌", "函館", "福島", "新潟", "東京", "中山", "中京", "京都", "阪神", "小倉"), 1))))
MAX_BYTES = 8 * 1024 * 1024
MAX_AHR_DETAILS = 36  # up to three JRA meetings, twelve races each
AHR_UTC_BUDGET = 45  # provider free limit is 50; reserve five for other usage


class FeedError(Exception):
    def __init__(self, code, status=None):
        self.code, self.status = code, status
        super().__init__(code)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # credentials must not be forwarded to another host


def fetch(url, headers):
    """Fixed documented endpoint only, no redirects, retries or response-body logging."""
    if not url.startswith(("https://api.theracingapi.com/v1/", "https://api.apihorseracing.com/v1/")):
        raise FeedError("endpoint_rejected")
    try:
        with build_opener(NoRedirect()).open(Request(url, headers={**headers, "Accept": "application/json",
                "User-Agent": "keiba-ai-personal-research/0.1"}), timeout=15) as response:
            body = response.read(MAX_BYTES + 1)
            if response.status != 200 or len(body) > MAX_BYTES:
                raise FeedError("response_rejected", response.status)
            return json.loads(body)
    except HTTPError as exc:
        raise FeedError("http_error", exc.code) from None
    except (URLError, TimeoutError, OSError, ValueError, UnicodeError):
        raise FeedError("transport_or_json_error") from None


def _int(value, lo, hi):
    if isinstance(value, bool) or not re.fullmatch(r"\d+", str(value)):
        return None
    n = int(value)
    return n if lo <= n <= hi else None


def _str(value, limit=200):
    return value.strip() if isinstance(value, str) and 0 < len(value.strip()) <= limit else None


def _id(value):
    return value if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,100}", value) else None


def _date(value):
    try:
        return date.fromisoformat(value).isoformat() if isinstance(value, str) and len(value) == 10 else None
    except ValueError:
        return None


def _time(value):
    return value if isinstance(value, str) and re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", value) else None


def _course(value):
    name = str(value).strip().lower()
    for suffix in (" (jpn)", " (jp)", " (japan)"):
        if name.endswith(suffix):
            name = name[:-len(suffix)]
    return COURSES.get(name) or next((c for c in COURSES.values() if c[1] == name), None)


def _distance(value):
    m = re.fullmatch(r"(\d{3,4})\s*m", str(value), re.I)
    return _int(m.group(1), 800, 4500) if m else None


def _weight(value):
    # Only an explicitly kilogram-labelled field, never a draw/UK pound field.
    try:
        n = float(value)
        return n if 40 <= n <= 75 and n * 2 == round(n * 2) else None
    except (TypeError, ValueError):
        return None


def _ahr_weight(value):
    m = re.fullmatch(r"(\d{2}(?:\.\d+)?)\s*kg", str(value), re.I)
    return _weight(m.group(1)) if m else None


def _seconds(value):
    m = re.fullmatch(r"(\d{1,2})(?::|m\s*)(\d{1,2}(?:\.\d+)?)(?:s)?", str(value))
    if not m or float(m.group(2)) >= 60:
        return None
    n = int(m.group(1)) * 60 + float(m.group(2))
    return n if 30 <= n <= 600 else None


def _corners(value):
    if not isinstance(value, list) or not 1 <= len(value) <= 6:
        return None
    positions = [_int(v, 1, 18) for v in value]
    return "-".join(map(str, positions)) if all(positions) else None


def _candidate(source, row, expected_dates, *, result=False):
    """Normalize only explicit fields; do not derive race numbers from array order."""
    if not isinstance(row, dict):
        return None
    course, day, ident = _course(row.get("course")), _date(row.get("date")), _id(row.get("race_id"))
    if not course or day not in expected_dates or not ident:
        return None
    region = str(row.get("region") or row.get("country") or "").upper()
    if region not in ("JPN", "JP", "JAPAN"):
        return None
    # TRA off_dt is an ISO timestamp. A local time may be ambiguous; require timezone.
    if source == TRA:
        try:
            dt = datetime.fromisoformat(str(row.get("off_dt")).replace("Z", "+00:00"))
            local = dt.astimezone(JST) if dt.tzinfo else None
        except ValueError:
            local = None
        post = local.strftime("%H:%M") if local and local.date().isoformat() == day else None
    else:
        post = _time(row.get("time")) if row.get("time_zone") == "Asia/Tokyo" else None
    rs = row.get("runners")
    count = _int(row.get("field_size"), 3, 18)
    complete = source != AHR or (row.get("field_complete") is True and
                                count is not None and _int(row.get("runners_held"), 3, 18) == count)
    entries = []
    if isinstance(rs, list) and len(rs) <= 18:
        for r in rs:
            if not isinstance(r, dict):
                return None
            num = _int(r.get("number") if source == TRA else r.get("cloth"), 1, 18)
            hid = _id(r.get("horse_id"))
            name = _str(r.get("horse"))
            if not num or not hid or not name:
                return None
            run_status = r.get("run_status")
            pos = _int(r.get("position"), 1, 18)
            status = ("finished" if pos and run_status == "ran" else
                      "scratched" if not pos and run_status in ("non_runner", "withdrawn") else
                      "disq" if not pos and run_status == "disqualified" else None) if result else None
            entry = dict(num=num, id=hid, name=name, age=_int(r.get("age"), 2, 20),
                         weight=_ahr_weight(r.get("weight")) if source == AHR else _weight(r.get("weight_kg")),
                         sex={"C":"牡", "H":"牡", "M":"牝", "F":"牝", "G":"セ"}.get(str(r.get("sex_code")).upper()),
                         status=status, pos=pos if result else None)
            if source == AHR:
                sections = r.get("sections") if isinstance(r.get("sections"), dict) else {}
                entry.update(jockey_id=_id(r.get("jockey_id")), jockey_name=_str(r.get("jockey")),
                             trainer_id=_id(r.get("trainer_id")), trainer_name=_str(r.get("trainer")),
                             body_weight=_int(sections.get("declared_weight"), 200, 800),
                             time_sec=_seconds(sections.get("finish_time")), corners=_corners(sections.get("positions")),
                             margin=_str(r.get("beaten_distance"), 40))
            entries.append(entry)
    return dict(source=source, id=ident, day=day, course=course[0], course_name=course[1], post=post,
                race_no=_int(row.get("race_number"), 1, 12), name=_str(row.get("race_name") if source == TRA else row.get("name")),
                surface={"turf":"芝", "dirt":"ダート"}.get(str(row.get("surface")).lower()),
                distance=_distance(row.get("distance")), count=count, entries=entries, complete=complete,
                going=_str(row.get("going"), 40), winning_time_sec=_seconds(row.get("winning_time")),
                kind="result" if result else "card", settled=row.get("result_available") is True if result else False)


def _full(c):
    es = c["entries"]
    return (c.get("complete", c["source"] != AHR) and 3 <= len(es) <= 18 and len(es) == c["count"] and
            len({e["num"] for e in es}) == len(es) and len({e["id"] for e in es}) == len(es))


def _settled_field(c, now):
    if not (c["kind"] == "result" and c["settled"] and c["post"] and _full(c)
            and c["day"] < now.date().isoformat()):
        return False
    if any(e["status"] not in ("finished", "scratched", "disq") or
           (e["status"] == "finished") != (e["pos"] is not None) for e in c["entries"]):
        return False
    positions = sorted(e["pos"] for e in c["entries"] if e["pos"] is not None)
    return bool(positions and positions[0] == 1 and
                all(p == i + 1 or (i > 0 and p == positions[i-1]) for i, p in enumerate(positions)))


def _archive(con, c, now):
    """Private first-seen settled snapshot, not canonical JRA identities or training labels."""
    if c["source"] != AHR or not _settled_field(c, now):
        return 0
    cur = con.execute("""INSERT OR IGNORE INTO jra_alt_result_archive
        (source,external_id,race_date,course_code,post_time,name,surface,distance,going,winning_time_sec,field_size,observed_at)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
        (c["source"], c["id"], c["day"], c["course"], c["post"], c["name"], c["surface"], c["distance"],
         c.get("going"), c.get("winning_time_sec"), c["count"], now.isoformat(timespec="seconds")))
    if cur.rowcount != 1:
        return 0
    con.executemany("""INSERT INTO jra_alt_result_runner
        (source,external_id,umaban,external_horse_id,horse_name,age,carried_weight,jockey_id,jockey_name,
         trainer_id,trainer_name,body_weight,finish_pos,status,time_sec,corners,margin)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        [(c["source"], c["id"], e["num"], e["id"], e["name"], e["age"], e["weight"], e.get("jockey_id"),
          e.get("jockey_name"), e.get("trainer_id"), e.get("trainer_name"), e.get("body_weight"), e["pos"],
          e["status"], e.get("time_sec"), e.get("corners"), e.get("margin")) for e in c["entries"]])
    return len(c["entries"])


def _map(raw):
    if not raw:
        return {"races": {}, "horses": {}}
    try:
        val = json.loads(raw)
        if not isinstance(val, dict) or any(not isinstance(val.get(k, {}), dict) for k in ("races", "horses")):
            raise ValueError
        return {k: val.get(k, {}) for k in ("races", "horses")}
    except (ValueError, TypeError):
        raise FeedError("invalid_identity_map") from None


def _horse(con, c, e, maps, allowed=None):
    mapped = maps["horses"].get(c["source"] + ":" + e["id"])
    if mapped is not None:
        if not isinstance(mapped, str) or not re.fullmatch(r"J\d{10}", mapped):
            return None
        rows = con.execute("SELECT horse_id,name FROM horse WHERE horse_id=?", (mapped,)).fetchall()
    else:
        # Do not transliterate or fuzzy-match. Exact official name plus unique JRA ID only.
        rows = con.execute("SELECT horse_id,name FROM horse WHERE name=? AND horse_id GLOB 'J[0-9]*'", (e["name"],)).fetchall()
        rows = [r for r in rows if re.fullmatch(r"J\d{10}", r[0])]
    if len(rows) != 1 or (allowed is not None and rows[0][0] not in allowed):
        return None
    return rows[0]


def promote(con, c, maps, now):
    """Only complete and verified cards/results. Never mutate a pre-existing official card.

    AHR result has no guaranteed official race number: match the existing date/course/time
    AND every runner number and identity. No payout/odds are inferred.
    """
    if not c["post"] or not _full(c):
        return "incomplete", None
    explicit = maps["races"].get(c["source"] + ":" + c["id"])
    prefix = "J" + c["day"].replace("-", "") + c["course"]
    if explicit is not None and (not isinstance(explicit, str) or not re.fullmatch(re.escape(prefix) + r"(?:0[1-9]|1[0-2])", explicit)):
        return "identity_conflict", None
    rid = prefix + f"{c['race_no']:02d}" if c["race_no"] else explicit
    if explicit and rid != explicit:
        return "identity_conflict", None
    rs = con.execute("SELECT race_id,source,post_time FROM race WHERE org='JRA' AND course_code=? AND race_date=? AND post_time=?",
                     (c["course"], c["day"], c["post"])).fetchall()
    if len(rs) > 1 or (rs and rid and rs[0][0] != rid):
        return "identity_conflict", None
    if rs:
        rid = rs[0][0]
    existing = con.execute("SELECT source,post_time FROM race WHERE race_id=?", (rid,)).fetchone() if rid else None
    if existing and existing[1] != c["post"]:
        return "identity_conflict", None
    if c["kind"] == "result":
        if not rid or not existing or not c["settled"] or c["day"] >= now.date().isoformat():
            return "unmatched_result", None
        if con.execute("SELECT 1 FROM result WHERE race_id=?", (rid,)).fetchone():
            return "already_has_result", rid
        official = dict(con.execute("SELECT umaban,horse_id FROM entry WHERE race_id=?", (rid,)))
        if set(official) != {e["num"] for e in c["entries"]}:
            return "identity_conflict", None
        for e in c["entries"]:
            matched = _horse(con, c, e, maps, {official[e["num"]]})
            if matched is None or e["status"] is None:
                return "identity_conflict", None
        if not _settled_field(c, now):
            return "incomplete_result", None
        con.executemany("INSERT INTO result(race_id,umaban,finish_pos,status,time_sec) VALUES (?,?,?,?,?)",
                        [(rid, e["num"], e["pos"], e["status"], e.get("time_sec")) for e in c["entries"]])
        return "result_imported", rid
    if existing:
        if existing[0] != "jra_alt_cards":
            return "already_has_card", rid  # never overwrite an official card
        ref = con.execute("SELECT source_ref FROM race WHERE race_id=?", (rid,)).fetchone()[0]
        if ref != c["id"] or explicit != rid:
            return "card_conflict", rid
        official = {r[0]: (r[1], r[2], r[3], r[4]) for r in con.execute(
            "SELECT umaban,horse_id,age,sex,carried_weight FROM entry WHERE race_id=?", (rid,))}
        fields = con.execute("SELECT surface,distance FROM race WHERE race_id=?", (rid,)).fetchone()
        if set(official) != {e["num"] for e in c["entries"]} or tuple(fields) != (c["surface"], c["distance"]):
            return "card_conflict", rid
        for e in c["entries"]:
            h = _horse(con, c, e, maps, {official[e["num"]][0]})
            if h is None or official[e["num"]] != (h[0], e["age"], e["sex"], e["weight"]):
                return "card_conflict", rid
        return "card_verified", rid  # refresh verification only, never change stored roster
    # A new card requires explicit, verified source-ID mapping. Incomplete third-party
    # listings have no safe race number, and order is not a valid substitute.
    if not explicit or not rid or not c["name"] or not c["surface"] or not c["distance"]:
        return "unmapped_card", None
    post = datetime.fromisoformat(c["day"] + "T" + c["post"] + ":00+09:00")
    if post <= now or c["day"] != now.date().isoformat():
        return "not_current_prestart", None
    entries = []
    for e in c["entries"]:
        # New cards require explicit horse-ID crosswalk, not guessed names or anonymous IDs.
        if c["source"] + ":" + e["id"] not in maps["horses"]:
            return "unmapped_horse", None
        h = _horse(con, c, e, maps)
        if h is None or not e["age"] or e["weight"] is None or not e["sex"]:
            return "incomplete_identity_or_features", None
        entries.append(EntryRec(e["num"], h[0], h[1], sex=e["sex"], age=e["age"], carried_weight=e["weight"]))
    if len({e.horse_id for e in entries}) != len(entries):
        return "identity_conflict", None
    race = RaceRec("JRA", c["course"], c["course_name"], c["day"], int(rid[-2:]), "jra_alt_cards",
                   source_ref=c["id"], post_time=c["post"], name=c["name"], surface=c["surface"], distance=c["distance"], entries=entries)
    save_race(con, race, observed_at=now.isoformat(timespec="seconds"))
    return "card_imported", rid


def stage(con, c, maps, now, *, stats=None):
    # Single transaction for normalized candidate, promoted records and provenance.
    with con:
        archived = _archive(con, c, now)
        state, rid = promote(con, c, maps, now)
        if c["kind"] == "card":
            prior = con.execute("SELECT race_id FROM jra_alt_stage WHERE source=? AND external_id=? AND kind='card'",
                                (c["source"], c["id"])).fetchone()
            if prior and prior[0] and state not in ("card_verified", "already_has_card", "card_imported"):
                local = con.execute("SELECT source FROM race WHERE race_id=?", (prior[0],)).fetchone()
                if local and local[0] == "jra_alt_cards":
                    state, rid = "card_conflict", prior[0]
            if state == "card_conflict" and rid:
                con.execute("DELETE FROM prediction_display WHERE race_id=?", (rid,))
        con.execute("""INSERT INTO jra_alt_stage(source,external_id,kind,race_date,course_code,observed_at,state,race_id,payload)
          VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(source,external_id,kind) DO UPDATE SET
          observed_at=excluded.observed_at,state=excluded.state,race_id=COALESCE(jra_alt_stage.race_id,excluded.race_id),payload=excluded.payload
          WHERE NOT (jra_alt_stage.kind='result' AND jra_alt_stage.state='result_imported')""",
          (c["source"], c["id"], c["kind"], c["day"], c["course"], now.isoformat(timespec="seconds"), state, rid,
           json.dumps(c, ensure_ascii=False, separators=(",", ":"))))
    if stats is not None and archived:
        stats["archived"] += 1
        stats["archive_runners"] += archived
    return state


def _reserve_ahr(con, now):
    day = now.astimezone(timezone.utc).date().isoformat()
    with con:
        con.execute("INSERT OR IGNORE INTO jra_alt_quota(source,utc_day,requests) VALUES(?,?,0)", (AHR, day))
        cur = con.execute("UPDATE jra_alt_quota SET requests=requests+1 WHERE source=? AND utc_day=? AND requests<?",
                          (AHR, day, AHR_UTC_BUDGET))
        return cur.rowcount == 1


def archive_summary(con):
    """Aggregate-only observability for public logs, including explicit zero counts."""
    row = con.execute("""SELECT COUNT(*),COALESCE(SUM(field_size),0),MAX(race_date)
                         FROM jra_alt_result_archive WHERE source=?""", (AHR,)).fetchone()
    return (AHR, row[0], row[1], row[2] or "-")


def _record_attempt(con, source, day, slot, now):
    # Persist BEFORE any request. A refused feed or failed job is not retried that day.
    if con.execute("SELECT 1 FROM jra_alt_attempt WHERE source=? AND ((day=? AND state IN ('started','failed')) OR (http_status IN (401,403,429) AND datetime(started_at)>datetime(?)))", (source, day, (now-timedelta(hours=24)).isoformat())).fetchone():
        return False
    cur = con.execute("INSERT OR IGNORE INTO jra_alt_attempt(source,day,slot,started_at,state) VALUES(?,?,?,?,'started')",
                      (source, day, slot, now.isoformat(timespec="seconds")))
    con.commit()
    return cur.rowcount == 1


def _finish(con, source, day, slot, status, http):
    con.execute("UPDATE jra_alt_attempt SET state=?,http_status=? WHERE source=? AND day=? AND slot=?", (status, http, source, day, slot))
    con.commit()


def _list(data, key):
    if not isinstance(data, dict) or not isinstance(data.get(key), list):
        raise FeedError("unexpected_schema", 200)
    return data[key]


def run(con, kind, *, now=None, env=None, get=fetch, pause=time.sleep):
    """Return only counts and fixed status labels. No network without explicit free credentials."""
    fixed_now = now is not None
    now = (now or datetime.now(JST)).astimezone(JST)
    env = os.environ if env is None else env
    day = now.date().isoformat()
    source = TRA if kind == "cards" else AHR
    stats = dict(source=source, kind=kind, status="missing_credentials", requests=0, rows_received=0, candidates=0, cards=0, results=0, staged=0,
                 archived=0, archive_runners=0, eligible_details=0, details_fetched=0, unrequested_details=0, http_status=None)
    if source == TRA:
        user, password = env.get("KEIBA_TRA_USER"), env.get("KEIBA_TRA_PASSWORD")
        if not user or not password:
            return stats
        headers = {"Authorization": "Basic " + base64.b64encode((user + ":" + password).encode()).decode()}
    else:
        key = env.get("KEIBA_AHR_KEY")
        if not key:
            return stats
        headers = {"X-API-Key": key}
    if env.get("KEIBA_ALT_FREE_ENABLED") != "1":
        stats["status"] = "disabled"
        return stats
    try:
        maps = _map(env.get("KEIBA_ALT_IDENTITIES"))
    except FeedError as exc:
        stats["status"] = exc.code
        return stats
    slot = str(now.hour // 6) if source == TRA else "daily"
    if not _record_attempt(con, source, day, slot, now):
        stats["status"] = "already_attempted_or_stopped"
        return stats

    def call(url):
        if stats["requests"]:
            pause(7 if source == AHR else 2)
        if source == AHR and not _reserve_ahr(con, now if fixed_now else datetime.now(JST)):
            raise FeedError("quota_budget", stats["http_status"])
        stats["requests"] += 1
        body = get(url, headers)
        stats["http_status"] = 200
        return body

    def process(c):
        if c is None:
            return
        stats["candidates"] += 1
        observed = now if fixed_now else datetime.now(JST)
        state = stage(con, c, maps, observed, stats=stats)
        if state == "card_imported":
            stats["cards"] += 1
        elif state == "result_imported":
            stats["results"] += 1
        else:
            stats["staged"] += 1

    try:
        if source == TRA:
            # Both days needed across the UK/JST date boundary. Reject non-JST-today cards for promotion.
            expected = {day, (now.date() + timedelta(days=1)).isoformat()}
            for selector in ("today", "tomorrow"):
                data = call("https://api.theracingapi.com/v1/racecards/free?day=" + selector)
                rows = _list(data, "racecards")
                stats["rows_received"] += len(rows)
                for row in rows:
                    process(_candidate(source, row, expected))
        else:
            yesterday = (now.date() - timedelta(days=1)).isoformat()
            base = "https://api.apihorseracing.com/v1"
            data = call(base + "/results/" + yesterday + "?region=JPN")
            seen = set()
            eligible = []
            for meeting in _list(data, "data"):
                if not isinstance(meeting, dict) or str(meeting.get("region")).upper() != "JPN" or not _course(meeting.get("course")) or meeting.get("date") != yesterday:
                    continue
                rows = _list(meeting, "races")
                stats["rows_received"] += len(rows)
                for race in rows:
                    ident = _id(race.get("race_id")) if isinstance(race, dict) else None
                    if not ident or ident in seen or race.get("result_available") is not True:
                        continue
                    seen.add(ident)
                    eligible.append((ident, _course(meeting.get("course"))))
            stats["eligible_details"] = stats["unrequested_details"] = len(eligible)
            for ident, course in eligible[:MAX_AHR_DETAILS]:
                detail = call(base + "/races/" + ident)
                stats["details_fetched"] += 1
                stats["unrequested_details"] -= 1
                row = detail.get("data") if isinstance(detail, dict) else None
                if not isinstance(row, dict) or row.get("race_id") != ident or _course(row.get("course")) != course:
                    raise FeedError("unexpected_schema", 200)
                process(_candidate(source, row, {yesterday}, result=True))
        stats["status"] = "ok"
        _finish(con, source, day, slot, "ok", stats["http_status"])
    except FeedError as exc:
        stats["status"], stats["http_status"] = exc.code, exc.status
        _finish(con, source, day, slot, "failed", exc.status)
    except (ValueError, TypeError, KeyError, OverflowError, RecursionError):
        # An undocumented change in the remote JSON must not stop NAR.
        con.rollback()
        stats["status"] = "unexpected_schema"
        _finish(con, source, day, slot, "failed", stats["http_status"])
    except Exception as exc:
        # 上で想定していない例外でも、同じジョブの地方の処理は止めない。公開ログには型名だけを出す
        con.rollback()
        stats["status"], stats["error_type"] = "unexpected_error", type(exc).__name__
        _finish(con, source, day, slot, "failed", stats["http_status"])
    return stats
