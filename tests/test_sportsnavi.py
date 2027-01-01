"""Synthetic HTML modeled on verified public page structure, not copied live content."""
from datetime import datetime, timedelta
import pytest
from keiba_ai.db import JST
from keiba_ai.providers import sportsnavi as sn

NOW = datetime(2026,12,27,9,30,tzinfo=JST)
POST = NOW+timedelta(minutes=30)
EXT='2606050801'
RID='J202612270601'
CONF={'enabled':True,'automated_fetch':True}


def calendar():
    return b'<title>2026\xe5\xb9\xb412\xe6\x9c\x88</title>' + ('<table><tr><td class="hr-tableSchedule__data--date">27日（日）<p><a href="/keiba/race/list/26060508">5回中山8日</a></p></td></tr></table>').encode()


def meeting():
    return '''<h2 class="hr-title02__title">2026年12月27日（日）</h2><table><tr><td class="hr-tableSchedule__data--date">1R<p>10:00</p></td><td><a class="hr-tableSchedule__link" href="/keiba/race/index/2606050801">テスト</a></td></tr></table>'''.encode()


def header():
    return '''<div class="hr-predictRaceInfo__data"><div class="hr-predictRaceInfo__date"><div class="hr-predictRaceInfo__text">2026年12月27日（日）</div><div class="hr-predictRaceInfo__text">5回中山8日</div><div class="hr-predictRaceInfo__text">10:00発走</div></div><h2 class="hr-predictRaceInfo__title">テスト競走</h2><div class="hr-predictRaceInfo__status"><span class="hr-predictRaceInfo__text">芝・右 1600m</span></div></div><a href="/keiba/race/denma/2606050801">出馬表</a>'''


def table(headers,rows,stamp):
    return '<div><table class="hr-table"><tr>'+''.join(f'<th>{x}</th>' for x in headers)+'</tr>'+''.join('<tr>'+''.join(f'<td>{x}</td>' for x in row)+'</tr>' for row in rows)+'</table></div><footer class="hr-tableNote"><time class="hr-tableNote__update" datetime="'+stamp+'">更新</time></footer>'


def card():
    headers=['枠番','馬番','馬名性齢/毛色','騎手名斤量','調教師名(所属)','父馬名母馬名(母父馬名)','馬体重','人気(オッズ)']
    rows=[[i,i,f'<a href="/keiba/directory/horse/202400000{i}/">架空馬{i}</a>牡2/鹿毛',f'<a href="/keiba/directory/jockey/0000{i}/">架空騎手{i}</a>56.0',f'<a href="/keiba/directory/trainer/0100{i}/">架空調教師{i}</a>(美浦)','-', '480(+2)','-'] for i in (1,2,3)]
    return (header()+table(headers,rows,'2026-12-27T09:25:00')).encode()


def odds(label='中間オッズ',stamp='2026-12-27T09:29:00'):
    headers=['枠番','馬番','馬名','単勝','複勝']
    rows=[[i,i,f'<a href="/keiba/directory/horse/202400000{i}/">架空馬{i}</a>',f'{i+1}.5','1.2 - 2.3'] for i in (1,2,3)]
    return (header()+f'<p>{label}</p>'+table(headers,rows,stamp)).encode()


def test_calendar_and_race_list():
    assert sn.meetings(calendar(),NOW.date())==['26060508']
    assert sn.race_list(meeting(),NOW.date(),'26060508')=={EXT:POST}
    assert sn.meetings(calendar(),NOW.date()-timedelta(days=1))==[]


def test_card_ingest_and_refresh(con):
    c=sn.parse_card(card(),EXT,POST,NOW)
    state,rid=sn.record_card(con,c,NOW)
    assert state=='card_imported' and rid==RID
    assert con.execute('SELECT COUNT(*) FROM entry').fetchone()[0]==3
    assert con.execute('SELECT horse_id FROM entry ORDER BY umaban LIMIT 1').fetchone()[0]=='S2024000001'
    assert sn.record_card(con,c,NOW+timedelta(minutes=5))[0]=='card_verified'
    c['entries'][0]['weight']=57
    with pytest.raises(sn.SchemaError): sn.record_card(con,c,NOW)


def test_id_conflict(con):
    con.execute("INSERT INTO horse(horse_id,name) VALUES ('J2024000001','別馬')")
    with pytest.raises(sn.SchemaError): sn.record_card(con,sn.parse_card(card(),EXT,POST,NOW),NOW)
    assert not con.execute('SELECT 1 FROM race').fetchone()


def test_odds_live_only():
    c=sn.parse_card(card(),EXT,POST,NOW)
    vals,stamp=sn.parse_odds(odds(),c,POST,NOW)
    assert len(vals)==6 and stamp.minute==29
    for raw in (odds('確定オッズ'),odds(stamp='2026-12-27T10:01:00'),odds(stamp='2026-12-27T08:00:00'),odds().replace(b'2024000001',b'2024000009')):
        with pytest.raises(sn.SchemaError): sn.parse_odds(raw,c,POST,NOW)
    with pytest.raises(sn.SchemaError): sn.parse_odds(odds(),c,POST,POST)


class Fake:
    def __init__(self): self.urls=[]
    def fetch(self,url):
        self.urls.append(url)
        return {'/keiba/schedule/monthly/':calendar(),'/keiba/race/list/26060508':meeting(),'/keiba/race/denma/'+EXT:card(),'/keiba/race/odds/tfw/'+EXT:odds()}[url.removeprefix(sn.BASE)]


def test_run_and_persistence(con):
    client=Fake()
    stats=sn.run(con,CONF,clock=lambda:NOW,client=client)
    assert (stats['status'],stats['cards'],stats['odds_rows'],stats['requests'])==('ok',1,6,4)
    assert len(client.urls)==4
    assert sn.run(con,CONF,clock=lambda:NOW,client=client)['status']=='already_attempted_or_stopped'
    assert con.execute('SELECT COUNT(*) FROM odds_snapshot WHERE is_final=0 AND source=?',(sn.SOURCE,)).fetchone()[0]==6
    assert all(r[0]==NOW.isoformat(timespec='seconds') for r in con.execute('SELECT captured_at FROM odds_snapshot'))


def test_refusal_stops_and_persists(con):
    from keiba_ai.http import FetchRefused
    class Refused:
        def fetch(self,url): raise FetchRefused(403,(NOW+timedelta(days=1)).isoformat())
    stats=sn.run(con,CONF,clock=lambda:NOW,client=Refused())
    assert (stats['status'],stats['http_status'],stats['requests'])==('http_refused',403,1)
    assert sn.run(con,CONF,clock=lambda:NOW+timedelta(hours=1),client=Fake())['status']=='already_attempted_or_stopped'


@pytest.mark.parametrize('moved,label',[('/robots.txt','robots'),('/keiba/schedule/monthly/','schedule')])
def test_redirect_is_recorded_but_not_followed(con,capsys,moved,label):
    """どのページで、どこへ転送されたかを残す。転送先へは要求を送らず、クエリは保存もしない。"""
    from keiba_ai.cli import _print_sportsnavi_stop
    from keiba_ai.http import PoliteClient
    class Resp:
        def __init__(self,status,headers): self.status_code,self.headers,self.text,self.content=status,headers,'',b''
    class Session:
        headers={}; calls=[]
        def get(self,url,**kw):
            assert kw['allow_redirects'] is False
            self.calls.append(url)
            return Resp(307,{'Location':'https://user:pw@login.yahoo.co.jp/config/login?token=SECRET#x'}) if url.endswith(moved) else Resp(200,{})
    session=Session(); session.calls=[]
    client=PoliteClient(sn.SOURCE,{**CONF,'min_interval_sec':0},con,session=session,retries=1,sleep=lambda s:None)
    stats=sn.run(con,CONF,clock=lambda:NOW,client=client)
    assert (stats['status'],stats['error_type'])==('not_completed','FetchFailed')
    assert session.calls[-1]==sn.BASE+moved and len(session.calls)==(1 if label=='robots' else 2)
    stored=con.execute('SELECT error FROM fetch_log ORDER BY id DESC LIMIT 1').fetchone()[0]
    assert stored.endswith(' -> https://login.yahoo.co.jp/config/login') and 'SECRET' not in stored and 'pw' not in stored
    _print_sportsnavi_stop(con)
    out=capsys.readouterr().out.split()
    assert out[:3]==['jra_sportsnavi_stop','307',label] and out[-2:]==['1','https://login.yahoo.co.jp/config/login']


@pytest.mark.parametrize('status,done',[(404,True),(200,False)])
def test_missing_robots_behind_redirect(con,capsys,status,done):
    """本番で記録した形: robots.txt が /error/notfound へ 307。そこが 404 のときだけ日程へ進む。"""
    from keiba_ai.cli import _print_sportsnavi_stop
    from keiba_ai.http import PoliteClient
    class Resp:
        def __init__(self,status,headers={},text=''): self.status_code,self.headers,self.text,self.content=status,headers,text,text.encode()
    class Session:
        def __init__(self): self.headers,self.calls=({},[])
        def get(self,url,**kw):
            self.calls.append(url)
            if url.endswith('/robots.txt'): return Resp(307,{'Location':'/error/notfound'})
            if url.endswith('/error/notfound'): return Resp(status,{'Content-Type':'text/html'},'<html>')
            return Resp(503)
    session=Session()
    client=PoliteClient(sn.SOURCE,{**CONF,'min_interval_sec':0},con,session=session,retries=1,sleep=lambda s:None)
    assert sn.run(con,CONF,clock=lambda:NOW,client=client)['status']=='not_completed'
    assert session.calls[:2]==[sn.BASE+'/robots.txt',sn.BASE+'/error/notfound']
    assert session.calls[2:]==([sn.BASE+'/keiba/schedule/monthly/'] if done else [])
    _print_sportsnavi_stop(con)
    out=capsys.readouterr().out.split()
    assert out[1:3]==(['503','schedule'] if done else ['200','robots'])
    assert out[-1]==('-' if done else 'https://sports.yahoo.co.jp/error/notfound')


def test_unexpected_page_shape_does_not_escape(con):
    """想定外の形で例外を外へ出すと、同じジョブの地方の予測まで止まる。"""
    class Moved(Fake):
        def fetch(self,url):
            if '/race/list/' in url:
                self.urls.append(url)
                return '<h2 class="hr-title02__title">2026年12月27日（日）</h2><a class="hr-tableSchedule__link" href="/keiba/race/index/2606050801">SECRET</a>'.encode()
            return super().fetch(url)
    stats=sn.run(con,CONF,clock=lambda:NOW,client=Moved())
    assert (stats['status'],stats['error_type'],stats['cards'])==('unexpected_error','AttributeError',0)
    assert 'SECRET' not in str(stats)
    assert con.execute('SELECT state FROM jra_alt_attempt').fetchone()[0]=='failed'
    # 同じ日は再要求しない
    again=Fake()
    assert sn.run(con,CONF,clock=lambda:NOW+timedelta(hours=1),client=again)['status']=='already_attempted_or_stopped' and not again.urls
