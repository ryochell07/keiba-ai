"""Follow published links from a saved JRA card. No checksum guessing or POST required."""
from pathlib import Path
import argparse
from keiba_ai import config, db
from keiba_ai.http import PoliteClient
from keiba_ai.providers.jra import BASE, card_links, race_id_from_cname
from keiba_ai.providers import jra_parser as parser


def collect(client, seed, days, dest, results=False):
    dest.mkdir(parents=True,exist_ok=True)
    queue = {}
    def extend(raw):
        for rid,cname in card_links(raw).items():
            if rid[1:9] in days:
                queue.setdefault(rid,cname)
    extend(seed.read_bytes())
    seen = set()
    while queue.keys()-seen:
        rid = min(queue.keys()-seen)
        card = dest.parent/'cards'/(rid+'.html')
        if not results:
            card = dest/(rid+'.html')
        if not card.exists() and not results:
            raw = client.fetch(f'{BASE}/accessD.html?CNAME={queue[rid]}',ref=queue[rid])
            if parser.parse_racecard(raw).race_id != rid:
                raise ValueError("Wrong race")
            card.write_bytes(raw)
        raw = card.read_bytes()
        extend(raw)
        seen.add(rid)
        if results and not (dest/card.name).exists():
            ref = next(x for x in parser.links(raw,'pw01sde') if race_id_from_cname(x)==rid)
            result = client.fetch(f'{BASE}/accessS.html?CNAME={ref}',ref=ref)
            r = parser.parse_result(result)
            if r.race_id != rid or not any(e.finish_pos==1 for e in r.entries):
                raise ValueError("Result not final")
            (dest/card.name).write_bytes(result)
    if {rid[1:9] for rid in seen} != days:
        raise ValueError("Missing race day")
    return len(seen)


if __name__ == '__main__':
    ap = argparse.ArgumentParser()
    ap.add_argument('seed',type=Path)
    ap.add_argument('days',nargs='+')
    ap.add_argument('--results',action='store_true')
    args = ap.parse_args()
    if args.results and not Path('forecast.json').is_file():
        ap.error('Save predictions before requesting results')
    with db.connect() as con:
        client = PoliteClient('jra',config.load_sources()['sources']['jra'],con)
        print(collect(client,args.seed,set(args.days),Path('results' if args.results else 'cards'),args.results))
