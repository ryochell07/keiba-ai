"""Optional owner-supplied JRA declarations for races that are still missing."""
from datetime import datetime,timedelta
import re

from .db import JST
from .ingest import save_race
from .providers.base import RaceRec,EntryRec
from .providers.jra_parser import COURSES
from .replay import RACE, ENTRY, inputs


def apply(con, envelope, now):
    if envelope['type'] != 'JRA-live-v1':
        raise ValueError('Wrong packet type')
    stamp = datetime.fromisoformat(envelope['created'])
    if not timedelta() <= now-stamp < timedelta(hours=12):
        return 0
    cards = envelope['cards']
    inputs(cards)
    if len(cards)>36:
        raise ValueError('Too many cards')
    count = 0
    with con:
        for rid,c in cards.items():
            if c['race_date'] != now.astimezone(JST).date().isoformat():
                continue
            post = datetime.fromisoformat(c['race_date']+'T'+c['post_time']+':00+09:00')
            if post <= now or con.execute('SELECT 1 FROM race WHERE race_id=?',(rid,)).fetchone():
                continue
            names = envelope['labels'][rid]
            r = RaceRec(org='JRA',course_name=COURSES[c['course_code']],source='jra_html',
                        name=names['race'],n_runners=len(c['entries']),**{k:c[k] for k in RACE})
            for row in c['entries']:
                h,j,t = names[row['horse_id']]
                if not h or not re.fullmatch(r'J[0-9]{10}',row['horse_id']):
                    raise ValueError('Invalid horse')
                r.entries.append(EntryRec(horse_name=h,jockey_name=j,trainer_name=t,
                                          **{k:row[k] for k in ENTRY}))
            save_race(con,r,observed_at=now.isoformat(timespec='seconds'))
            count += 1
    return count
