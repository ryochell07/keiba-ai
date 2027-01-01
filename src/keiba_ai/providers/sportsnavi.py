"""Permission-scoped public Sportsnavi JRA HTML fallback.

No login/hidden APIs, direct JRA requests or robots overrides. Published tote
odds and their real observation time are separate from the AI forecast.
"""
from __future__ import annotations

import json
import re
import unicodedata
from datetime import datetime, timedelta, timezone

from bs4 import BeautifulSoup

from ..db import JST
from ..ingest import save_race, save_odds
from .base import EntryRec, RaceRec, OddsRec
from .jra_alternatives import COURSES, _record_attempt, _finish

SOURCE = 'sportsnavi'
BASE = 'https://sports.yahoo.co.jp'
COURSE_NAMES = dict(COURSES.values())
MAX_BYTES = 4 * 1024 * 1024
MAX_REQUESTS = 48
DAILY_BUDGET = 180


class SchemaError(ValueError):
    pass


def norm(v):
    return unicodedata.normalize('NFKC', str(v)).strip()


def txt(el):
    return norm(el.get_text(' ', strip=True)) if el else ''


def compact(v):
    return re.sub(r'\s+', '', norm(v))


def soup(raw):
    if len(raw) > MAX_BYTES:
        raise SchemaError('oversize')
    return BeautifulSoup(raw, 'html.parser')


def one(items):
    if len(items) != 1:
        raise SchemaError('ambiguous_structure')
    return items[0]


def _digits(value, lo, hi):
    if not re.fullmatch(r'\d+', value):
        raise SchemaError('invalid_number')
    n = int(value)
    if not lo <= n <= hi:
        raise SchemaError('out_of_range')
    return n


def meetings(raw, day):
    s = soup(raw)
    if not any(f'{day.year}年{day.month}月' in txt(t) for t in s.find_all(['title', 'h1', 'h2'])):
        raise SchemaError('calendar_month')
    cells = s.select('td.hr-tableSchedule__data--date')
    if not cells:
        raise SchemaError('calendar_structure')
    out = set()
    for td in cells:
        if not re.match(fr'^{day.day}日(?:\s|[（(])', txt(td)):
            continue
        for a in td.select('a[href]'):
            m = re.fullmatch(r'/keiba/race/list/(\d{8})', a['href'])
            if not m:
                continue
            mid = m[1]
            course = COURSE_NAMES.get(mid[2:4])
            if mid[:2] != f'{day.year % 100:02d}' or not course or course not in txt(a):
                raise SchemaError('calendar_identity')
            out.add(mid)
    if len(out) > 3:
        raise SchemaError('too_many_meetings')
    return sorted(out)


def race_list(raw, day, meeting):
    s = soup(raw)
    if not any(f'{day.year}年{day.month}月{day.day}日' in txt(h) for h in s.select('h2.hr-title02__title')):
        raise SchemaError('meeting_date')
    races = {}
    for a in s.select('a.hr-tableSchedule__link[href]'):
        m = re.fullmatch(r'/keiba/race/index/(\d{10})', a['href'])
        if not m or not m[1].startswith(meeting):
            continue
        rid = m[1]
        cell = a.find_parent('tr').select_one('td.hr-tableSchedule__data--date')
        tm = re.fullmatch(r'(\d{1,2})R\s*(\d{1,2}):(\d{2})', txt(cell))
        if not tm or int(tm[1]) != int(rid[-2:]):
            raise SchemaError('race_list_identity')
        hh, mm = _digits(tm[2], 0, 23), _digits(tm[3], 0, 59)
        post = datetime(day.year, day.month, day.day, hh, mm, tzinfo=JST)
        if rid in races and races[rid] != post:
            raise SchemaError('race_list_conflict')
        races[rid] = post
    if not races or len(races) > 12:
        raise SchemaError('race_list_empty')
    return races


def race_header(s, ext, post):
    h = one(s.select('.hr-predictRaceInfo__data'))
    dates = h.select('.hr-predictRaceInfo__date .hr-predictRaceInfo__text')
    if len(dates) != 3:
        raise SchemaError('race_header')
    day = post.date()
    course = COURSE_NAMES[ext[2:4]]
    if not (txt(dates[0]).startswith(f'{day.year}年{day.month}月{day.day}日')
            and txt(dates[1]) == f'{int(ext[4:6])}回{course}{int(ext[6:8])}日'
            and txt(dates[2]) in (f'{post:%H:%M}発走', f'{post.hour}:{post.minute:02d}発走')):
        raise SchemaError('race_header_identity')
    # The visible race-navigation link exposes the actual external race number.
    selflinks = [a for a in s.select('a[href]') if re.fullmatch(r'/keiba/race/(?:denma|odds/tfw|index)/'+ext+r'/?', a['href'])]
    if not selflinks:
        raise SchemaError('race_number')
    status = h.select_one('.hr-predictRaceInfo__status .hr-predictRaceInfo__text')
    m = re.fullmatch(r'(ダート|芝|障害)[^\d]*(\d{3,4})m', txt(status))
    if not m:
        raise SchemaError('race_surface')
    name = txt(h.select_one('.hr-predictRaceInfo__title'))
    if not name:
        raise SchemaError('race_name')
    return course, name, m[1], _digits(m[2], 800, 4500)


def _table(s, headers):
    out = []
    for t in s.select('table.hr-table'):
        rows = t.select('tr')
        if rows and [compact(txt(x)) for x in rows[0].find_all(['td','th'], recursive=False)] == headers:
            out.append((t, rows[1:]))
    return one(out)


def _stamp(s, table, now):
    parent = table.parent
    footer = parent.find_next_sibling('footer', class_='hr-tableNote')
    if footer is None:
        footer = table.find_next('footer', class_='hr-tableNote')
    t = footer.select_one('time.hr-tableNote__update[datetime]') if footer else None
    if not t:
        raise SchemaError('missing_timestamp')
    try:
        dt = datetime.fromisoformat(t['datetime'])
        dt = dt.replace(tzinfo=JST) if dt.tzinfo is None else dt.astimezone(JST)
    except ValueError:
        raise SchemaError('invalid_timestamp') from None
    if dt > now or dt < now - timedelta(days=3):
        raise SchemaError('timestamp_out_of_range')
    return dt


def _entity(cell, kind):
    a = one(cell.select('a[href]'))
    m = re.fullmatch(r'/keiba/directory/'+kind+r'/(\d{5,10})/?', a['href'])
    if not m or not txt(a):
        raise SchemaError('invalid_entity')
    return m[1], txt(a)


def parse_card(raw, ext, post, now):
    if now >= post:
        raise SchemaError('started')
    s = soup(raw)
    course, name, surface, distance = race_header(s, ext, post)
    table, rows = _table(s, ['枠番','馬番','馬名性齢/毛色','騎手名斤量','調教師名(所属)','父馬名母馬名(母父馬名)','馬体重','人気(オッズ)'])
    stamp = _stamp(s, table, now)
    entries = []
    for row in rows:
        cells = row.find_all(['td','th'], recursive=False)
        if len(cells) != 8 or any(mark in txt(row) for mark in ('出走取消','競走除外','取消','除外')):
            raise SchemaError('incomplete_or_changed_roster')
        waku = _digits(txt(cells[0]), 1, 8)
        num = _digits(txt(cells[1]), 1, 18)
        hid, horse = _entity(cells[2], 'horse')
        age = re.search(r'(牡|牝|せん|セン|セ)(\d{1,2})/', compact(txt(cells[2])))
        jk, jockey = _entity(cells[3], 'jockey')
        tr, trainer = _entity(cells[4], 'trainer')
        kg = re.search(r'(\d{2}\.\d)$', compact(txt(cells[3])))
        if not (len(hid)==10 and age and kg and 40 <= float(kg[1]) <= 75):
            raise SchemaError('horse_features')
        bw = re.fullmatch(r'(\d{3})\(([+-]?\d+|-)\)', compact(txt(cells[6])))
        entries.append(dict(num=num, waku=waku, id=hid, name=horse, sex={'牡':'牡','牝':'牝'}.get(age[1],'セ'), age=_digits(age[2],2,20),
                            weight=float(kg[1]), jk=jk, jockey=jockey, tr=tr, trainer=trainer,
                            body=int(bw[1]) if bw and 200 <= int(bw[1]) <= 800 else None))
    if not 3 <= len(entries) <= 18 or {e['num'] for e in entries} != set(range(1,len(entries)+1)) or len({e['id'] for e in entries}) != len(entries):
        raise SchemaError('roster_count')
    return dict(id=ext, day=post.date().isoformat(), course=ext[2:4], course_name=course,
                race_no=int(ext[-2:]), name=name, surface=surface, distance=distance, post=post.strftime('%H:%M'),
                entries=entries, published_at=stamp.isoformat(timespec='seconds'))


def _canonical(con, table, key, external, name):
    # Match exact known registered ID AND name. Unseen ID stays in a distinct
    # source namespace (cold start), which cannot contaminate official history.
    official = 'J'+external
    r = con.execute(f'SELECT name FROM {table} WHERE {key}=?',(official,)).fetchone()
    if r:
        if compact(r[0]) != compact(name):
            raise SchemaError('identity_conflict')
        return official, r[0]
    external_key = 'S'+external
    r = con.execute(f'SELECT name FROM {table} WHERE {key}=?',(external_key,)).fetchone()
    if r and compact(r[0]) != compact(name):
        raise SchemaError('identity_conflict')
    return external_key, r[0] if r else name


def record_card(con, c, now):
    rid = 'J'+c['day'].replace('-','')+c['course']+f"{c['race_no']:02d}"
    existing = con.execute('SELECT source,source_ref,post_time,surface,distance FROM race WHERE race_id=?',(rid,)).fetchone()
    entries = []
    for e in c['entries']:
        hid, hn = _canonical(con,'horse','horse_id',e['id'],e['name'])
        jk, jn = _canonical(con,'jockey','jockey_id',e['jk'],e['jockey'])
        tr, tn = _canonical(con,'trainer','trainer_id',e['tr'],e['trainer'])
        entries.append(EntryRec(e['num'],hid,hn,waku=e['waku'],sex=e['sex'],age=e['age'],carried_weight=e['weight'],
                                jockey_id=jk,jockey_name=jn,trainer_id=tr,trainer_name=tn,body_weight=e['body']))
    if existing and existing[0] != 'jra_alt_cards':
        # Canonical cards are never overwritten. Only odds after full independent runner identity comparison.
        official = {r[0]: r[1] for r in con.execute('SELECT umaban,horse_id FROM entry WHERE race_id=?',(rid,))}
        if official != {e.umaban:e.horse_id for e in entries} or tuple(existing[2:]) != (c['post'],c['surface'],c['distance']):
            raise SchemaError('official_card_conflict')
        state = 'already_has_card'
    elif existing:
        if existing[1] != c['id'] or tuple(existing[2:]) != (c['post'],c['surface'],c['distance']):
            raise SchemaError('alternate_card_conflict')
        official = {r[0]:tuple(r[1:]) for r in con.execute('SELECT umaban,horse_id,waku,age,sex,carried_weight,jockey_id,trainer_id FROM entry WHERE race_id=?',(rid,))}
        new = {e.umaban:(e.horse_id,e.waku,e.age,e.sex,e.carried_weight,e.jockey_id,e.trainer_id) for e in entries}
        if official != new:
            raise SchemaError('changed_roster')
        # Same roster only: fill newly published body weights with observation provenance.
        save_race(con,RaceRec('JRA',c['course'],c['course_name'],c['day'],c['race_no'],'jra_alt_cards',source_ref=c['id'],
                              post_time=c['post'],name=c['name'],surface=c['surface'],distance=c['distance'],entries=entries),
                  observed_at=now.isoformat(timespec='seconds'))
        state = 'card_verified'
    else:
        save_race(con,RaceRec('JRA',c['course'],c['course_name'],c['day'],c['race_no'],'jra_alt_cards',source_ref=c['id'],
                               post_time=c['post'],name=c['name'],surface=c['surface'],distance=c['distance'],entries=entries),
                  observed_at=now.isoformat(timespec='seconds'))
        state = 'card_imported'
    con.execute('''INSERT INTO jra_alt_stage(source,external_id,kind,race_date,course_code,observed_at,state,race_id,payload)
        VALUES (?,?,'card',?,?,?,?,?,?) ON CONFLICT(source,external_id,kind) DO UPDATE SET
        observed_at=excluded.observed_at,state=excluded.state,race_id=excluded.race_id,payload=excluded.payload''',
        (SOURCE,c['id'],c['day'],c['course'],now.isoformat(timespec='seconds'),state,rid,json.dumps(c,ensure_ascii=False)))
    return state, rid


def invalidate(con, ext):
    r = con.execute("SELECT race_id FROM jra_alt_stage WHERE source=? AND external_id=? AND kind='card'",(SOURCE,ext)).fetchone()
    if r and r[0]:
        con.execute("UPDATE jra_alt_stage SET state='card_conflict' WHERE source=? AND external_id=? AND kind='card'",(SOURCE,ext))
        local = con.execute('SELECT source,source_ref FROM race WHERE race_id=?',(r[0],)).fetchone()
        if local and tuple(local)==('jra_alt_cards',ext):
            con.execute('DELETE FROM prediction_display WHERE race_id=?',(r[0],))


def parse_odds(raw, c, post, now):
    if now >= post:
        raise SchemaError('started')
    s = soup(raw)
    race_header(s,c['id'],post)
    table, rows = _table(s,['枠番','馬番','馬名','単勝','複勝'])
    # The actual published page labels intermediate odds separately from final odds.
    before = table.find_previous(string=re.compile(r'^\s*(?:中間オッズ|確定オッズ)\s*$'))
    if before is None or compact(before) != '中間オッズ':
        raise SchemaError('not_intermediate_odds')
    stamp = _stamp(s,table,now)
    if stamp.date()!=post.date() or stamp >= post or now-stamp > timedelta(minutes=60):
        raise SchemaError('stale_or_poststart_odds')
    identities = {e['num']:(e['id'],compact(e['name']),e['waku']) for e in c['entries']}
    result, seen = [], set()
    for row in rows:
        cells = row.find_all(['td','th'],recursive=False)
        if len(cells)!=5:
            raise SchemaError('odds_row')
        n = _digits(txt(cells[1]),1,18)
        hid,name = _entity(cells[2],'horse')
        if n in seen or identities.get(n)!=(hid,compact(name),_digits(txt(cells[0]),1,8)):
            raise SchemaError('odds_identity')
        seen.add(n)
        win,place=compact(txt(cells[3])),compact(txt(cells[4]))
        # Never treat zero, cancellation, display cap, or incomplete odds as a market snapshot.
        m = re.fullmatch(r'(\d+(?:\.\d+)?)\s*[-–〜~]\s*(\d+(?:\.\d+)?)',place)
        if not re.fullmatch(r'\d+(?:\.\d+)?',win) or not m:
            raise SchemaError('odds_unavailable')
        w,l,h=float(win),float(m[1]),float(m[2])
        if not (1<=w<999.9 and 1<=l<=h<999.9):
            raise SchemaError('odds_out_of_range')
        result.extend((OddsRec('win',str(n),w),OddsRec('place',str(n),l,h)))
    if seen!=set(identities):
        raise SchemaError('odds_incomplete')
    return result,stamp


def run(con, conf, *, clock=lambda:datetime.now(JST), client=None):
    from ..http import PoliteClient, FetchBlocked, FetchRefused, FetchStop, FetchFailed
    now=clock(); day=now.date(); iso=day.isoformat(); slot=f'{now.hour:02d}:{now.minute//30}'
    stats=dict(source=SOURCE,status='disabled',http_status=None,requests=0,meetings=0,races=0,cards=0,verified=0,quarantined=0,odds_races=0,odds_rows=0)
    if not conf.get('enabled') or not conf.get('automated_fetch'):
        return stats
    if con.execute("SELECT 1 FROM jra_alt_attempt WHERE source=? AND day=? AND state='no_meetings' AND datetime(started_at)>datetime(?)",(SOURCE,iso,(now-timedelta(hours=6)).isoformat())).fetchone():
        stats['status']='no_meetings';return stats
    if not _record_attempt(con,SOURCE,iso,slot,now):
        stats['status']='already_attempted_or_stopped';return stats
    # Always evaluate robots, even if user has reported permission. No override.
    client=client or PoliteClient(SOURCE,{**conf,'permission':{'status':'none'}},con,max_requests=MAX_REQUESTS,retries=1)
    def get(path):
        # Persistent day budget across ordinary scheduled jobs. Reserve before access.
        utc_day=clock().astimezone(timezone.utc).date().isoformat()
        with con:
            con.execute('INSERT OR IGNORE INTO jra_alt_quota(source,utc_day,requests) VALUES(?,?,0)',(SOURCE,utc_day))
            cur=con.execute('UPDATE jra_alt_quota SET requests=requests+1 WHERE source=? AND utc_day=? AND requests<?',(SOURCE,utc_day,DAILY_BUDGET))
        if cur.rowcount != 1 or stats['requests']>=MAX_REQUESTS:
            raise FetchStop('request_budget')
        stats['requests']+=1
        raw=client.fetch(BASE+path)
        stats['http_status']=200
        return raw
    try:
        mids=meetings(get('/keiba/schedule/monthly/'),day)
        stats['meetings']=len(mids)
        races={}
        for mid in mids:
            races.update(race_list(get('/keiba/race/list/'+mid),day,mid))
        stats['races']=len(races)
        for ext,post in sorted(races.items(),key=lambda x:x[1]):
            t=clock()
            if t>=post:
                continue
            old=con.execute("SELECT observed_at,state,payload,race_id FROM jra_alt_stage WHERE source=? AND external_id=? AND kind='card'",(SOURCE,ext)).fetchone()
            near=post-t<=timedelta(minutes=75)
            if old and old[1] in ('card_imported','card_verified','already_has_card') and not near and t-datetime.fromisoformat(old[0])<timedelta(hours=4):
                continue
            try:
                raw=get('/keiba/race/denma/'+ext); t=clock(); c=parse_card(raw,ext,post,t)
                with con:
                    state,rid=record_card(con,c,t)
                stats['cards' if state=='card_imported' else 'verified']+=1
            except SchemaError:
                with con: invalidate(con,ext)
                stats['quarantined']+=1; continue
            if near and clock()<post:
                try:
                    raw=get('/keiba/race/odds/tfw/'+ext); t=clock(); odds,stamp=parse_odds(raw,c,post,t)
                    with con:
                        # Do not make an unchanged publisher update artificially newer.
                        previous=con.execute("SELECT payload FROM jra_alt_stage WHERE source=? AND external_id=? AND kind='odds'",(SOURCE,ext)).fetchone()
                        stamp_text=stamp.isoformat(timespec='seconds')
                        if previous and json.loads(previous[0]).get('published_at','')>=stamp_text:
                            continue
                        # Retrieval is the earliest known observation; never backdate.
                        seen=t.isoformat(timespec='seconds')
                        n=save_odds(con,rid,odds,seen,False,SOURCE)
                        con.execute("""INSERT INTO jra_alt_stage(source,external_id,kind,race_date,course_code,observed_at,state,race_id,payload)
                        VALUES (?,?,'odds',?,?,?,'odds_imported',?,?) ON CONFLICT(source,external_id,kind) DO UPDATE SET
                        observed_at=excluded.observed_at,state=excluded.state,race_id=excluded.race_id,payload=excluded.payload""",
                        (SOURCE,ext,iso,c['course'],seen,rid,json.dumps({'published_at':stamp_text})))
                    stats['odds_rows']+=n; stats['odds_races']+=1
                except SchemaError:
                    stats['quarantined']+=1
        stats['status']='ok' if mids else 'no_meetings'
        _finish(con,SOURCE,iso,slot,stats['status'],stats['http_status'])
    except FetchRefused as exc:
        with con:
            for row in con.execute("SELECT external_id FROM jra_alt_stage WHERE source=? AND kind='card' AND race_date=?",(SOURCE,iso)).fetchall():
                invalidate(con,row[0])
        stats['status']='http_refused';stats['http_status']=exc.status
        _finish(con,SOURCE,iso,slot,'failed',exc.status)
    except FetchBlocked:
        stats['status']='robots_or_permission_blocked';_finish(con,SOURCE,iso,slot,'failed',stats['http_status'])
    except (FetchStop,FetchFailed,SchemaError) as exc:
        # 取得の失敗・上限到達・ページの形の違いを公開ログで区別できるよう、型名だけ残す
        stats['status']='not_completed';stats['error_type']=type(exc).__name__;_finish(con,SOURCE,iso,slot,'failed',stats['http_status'])
    except Exception as exc:
        # 想定外の形のページで落ちると、同じジョブの後ろにある地方の取得と予測まで動かない。型名だけ残して続ける
        con.rollback()
        stats['status']='unexpected_error';stats['error_type']=type(exc).__name__
        _finish(con,SOURCE,iso,slot,'failed',stats['http_status'])
    return stats
