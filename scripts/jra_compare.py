"""Compare a sealed run locally. No model, DB or network calls."""
import argparse
import csv
import json
import math
from pathlib import Path
from keiba_ai.providers.jra_parser import parse_result


def compare(wins,results):
    if not wins or wins.keys() != results.keys():
        raise ValueError("Race coverage mismatch")
    for rid,probs in sorted(wins.items()):
        r = results[rid]
        field = {str(e.umaban):e for e in r.entries}
        if not probs.keys() <= field.keys() or any(
                k not in probs and e.status not in ('scratched','excluded') for k,e in field.items()):
            raise ValueError('Runner coverage mismatch: '+rid)
        if not math.isclose(sum(probs.values()),1) or not all(0<=p<=1 for p in probs.values()):
            raise ValueError('Invalid probabilities')
        pay = {p.combo:p.amount for p in r.payouts if p.bet_type=='win'}
        if not pay or set(pay) != {k for k,e in field.items() if e.finish_pos==1}:
            raise ValueError('Win settlement missing: '+rid)
        for i,k in enumerate(sorted(probs,key=lambda k:(-probs[k],int(k))),1):
            e = field[k]
            void = e.status in ('scratched','excluded')
            yield dict(id=rid,day=r.race_date,venue=r.course_name,no=r.race_no,
                       name=r.name,rank=i,num=int(k),horse=e.horse_name,p=probs[k],
                       finish=e.finish_pos or e.status,pop=e.popularity_final,
                       win=100 if void else pay.get(k,0),void=void)


if __name__ == '__main__':
    ap = argparse.ArgumentParser()
    ap.add_argument('forecast',type=Path)
    ap.add_argument('results',type=Path)
    ap.add_argument('output',type=Path)
    args = ap.parse_args()
    wins = json.loads(args.forecast.read_text())['wins']
    results = {}
    for f in args.results.glob('*.html'):
        r = parse_result(f.read_bytes())
        if r.race_id in results:
            raise ValueError('Duplicate result')
        results[r.race_id] = r
    rows = list(compare(wins,results))
    with args.output.open('x',encoding='utf-8-sig',newline='') as stream:
        writer = csv.DictWriter(stream,fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
