"""Offline JRA replay. The scoring step accepts declarations, never results or odds."""
from datetime import date, timedelta
from pathlib import Path
import re
import sqlite3

from . import config
from .providers import jra_parser as parser

RACE = ('race_date','race_no','course_code','post_time','surface','distance','direction',
        'grade','category','class_name','weight_rule','race_kind')
ENTRY = ('umaban','waku','horse_id','sex','age','carried_weight','jockey_id','trainer_id','sire')


def declarations(directory):
    cards = {}
    for path in sorted(Path(directory).glob('*.html')):
        raw = path.read_bytes()
        if len(raw) > 10_000_000 or parser.soup(raw).find(id='race_result'):
            raise ValueError('Expected a racecard')
        r = parser.parse_racecard(raw)
        if r.race_id in cards or not r.post_time or not r.distance:
            raise ValueError('Invalid or duplicate card')
        numbers = parser.soup(raw).select("td.num")
        declared = [x for x in numbers if x.find_parent('tr').find('td',class_='horse')]
        if not 2 <= len(declared) <= 18:
            raise ValueError("Incomplete card")
        void = [i for i,x in enumerate(declared,1) if x.get_text(strip=True) in ('取消','除外')]
        if len(r.entries)+len(void) != len(declared):
            raise ValueError('Partial runner data')
        rows = [{k: getattr(e,k) for k in ENTRY} for e in r.entries]
        cards[r.race_id] = {**{k:getattr(r,k) for k in RACE}, 'entries':rows, 'void':void}
    return cards


def inputs(cards):
    if not 1 <= len(cards) <= 72:
        raise ValueError('Invalid race count')
    out = []
    for rid, card in sorted(cards.items()):
        if set(card) != set(RACE) | {'entries','void'} or not re.fullmatch(r'J[0-9]{12}',rid):
            raise ValueError('Unexpected fields')
        day = date.fromisoformat(card['race_date'])
        expected = f"J{day:%Y%m%d}{card['course_code']}{card['race_no']:02d}"
        entries = card['entries']
        if rid != expected or not 2 <= len(entries) <= 18:
            raise ValueError('Invalid identity or field size')
        if len({e['horse_id'] for e in entries}) != len(entries):
            raise ValueError('Duplicate horse')
        numbers = [e['umaban'] for e in entries] + card['void']
        if len(numbers)>18 or sorted(numbers) != list(range(1,len(numbers)+1)):
            raise ValueError('Incomplete declaration')
        for e in sorted(entries,key=lambda x:x['umaban']):
            if set(e) != set(ENTRY) or not re.fullmatch(r'J[0-9]+',e['horse_id']):
                raise ValueError('Invalid runner')
            out.append(dict(org='JRA',race_id=rid,n_runners=len(entries),
                            **{k:card[k] for k in RACE}, **e))
    return out


def score(cards):
    import numpy as np
    import pandas as pd
    from .features import load_frame, build_features, MARKET
    from .gbm import RaceModel
    from .probs import joint_top3

    rows = inputs(cards)
    first = min(r['race_date'] for r in rows)
    until = (date.fromisoformat(first)-timedelta(days=1)).isoformat()
    with sqlite3.connect(config.DB_PATH.as_uri()+'?mode=ro',uri=True) as db:
        version = db.execute("""SELECT model_version_id,path,train_end FROM model_version
            WHERE org='JRA' AND adopted_at IS NOT NULL AND substr(adopted_at,1,10) < ?
            ORDER BY adopted_at DESC LIMIT 1""",(first,)).fetchone()
        if not version or not version[2] or version[2] >= first:
            raise ValueError('No eligible model')
        history = load_frame(db,'JRA',until=until)
    history = history.loc[history.status.notna()].reset_index(drop=True)
    if history.empty or history.race_date.max() >= first:
        raise ValueError('Invalid history')
    model = RaceModel.load(config.ROOT / version[1])
    if model.org != 'JRA' or not model.train_end or str(model.train_end) >= first:
        raise ValueError('Invalid model date')
    # Never join the target races to live result/odds tables.
    target = pd.DataFrame(rows).reindex(columns=history.columns)
    frame = pd.concat([history,target],ignore_index=True)
    frame[MARKET] = np.nan
    feats = build_features(frame).iloc[len(history):].reset_index(drop=True)
    strength = model.scores(feats)
    wins = {}
    for rid,g in target.groupby('race_id'):
        p = joint_top3(strength[g.index.to_numpy()],model.taus)[0]
        if not np.isfinite(p).all() or not np.isclose(p.sum(),1):
            raise ValueError('Invalid probabilities')
        wins[rid] = dict(zip(map(str,g.umaban),map(float,p)))
    return dict(model=version[0],train_end=version[2],history_end=history.race_date.max(),wins=wins)
