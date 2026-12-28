"""Private round trip. Only public keys and sealed answers appear in Actions logs."""
import base64
import json
import os
import sys
from pathlib import Path

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from nacl.public import PrivateKey, PublicKey, SealedBox

from keiba_ai.replay import declarations, inputs, score


def prepare(folder, public):
    cards = declarations(folder)
    inputs(cards)
    reply = PrivateKey.generate()
    message = json.dumps([bytes(reply.public_key).hex(),cards],ensure_ascii=False).encode()
    with open('reply.key','xb',opener=lambda p,f:os.open(p,f,0o600)) as f:
        f.write(bytes(reply))
    sealed = SealedBox(PublicKey(bytes.fromhex(public))).encrypt(message)
    with open('replay.enc','xb') as f:
        f.write(base64.b64encode(sealed))


def prepare_live(folder, public):
    from datetime import datetime
    from keiba_ai.db import JST
    from keiba_ai.providers.jra_parser import parse_racecard
    now = datetime.now(JST)
    cards = declarations(folder)
    inputs(cards)
    labels = {}
    for path in Path(folder).glob('*.html'):
        r = parse_racecard(path.read_bytes())
        if r.race_date != now.date().isoformat():
            raise ValueError('Only today in Japan')
        labels[r.race_id] = {'race':r.name, **{e.horse_id:[e.horse_name,e.jockey_name,e.trainer_name] for e in r.entries}}
    msg = json.dumps(dict(type='JRA-live-v1',created=now.isoformat(),cards=cards,labels=labels),ensure_ascii=False)
    sealed = SealedBox(PublicKey(bytes.fromhex(public))).encrypt(msg.encode())
    with open(now.strftime('jra-%Y%m%d.enc'),'xb') as f:
        f.write(base64.b64encode(sealed))


def run():
    key = PrivateKey(HKDF(algorithm=hashes.SHA256(),length=32,salt=None,
                          info=b'keiba/jra-replay/inbox/v1').derive(bytes.fromhex(os.environ.pop('KEIBA_STATE_KEY'))))
    if sys.argv[1:2] == ['ingest-live']:
        from datetime import datetime
        from keiba_ai import db
        from keiba_ai.live_cards import apply
        encoded = Path(sys.argv[2]).read_bytes()
        if len(encoded)>800000:
            raise ValueError('Oversize')
        envelope = json.loads(SealedBox(key).decrypt(base64.b64decode(encoded,validate=True)))
        with db.connect() as con:
            print('JRA live cards added', apply(con,envelope,datetime.now(db.JST)))
        return
    if not Path('packet').exists():
        print('ReplayPublic='+bytes(key.public_key).hex())
        return
    ciphertext = base64.b64decode(Path('packet').read_bytes(),validate=True)
    reply,cards = json.loads(SealedBox(key).decrypt(ciphertext))
    answer = SealedBox(PublicKey(bytes.fromhex(reply))).encrypt(json.dumps(score(cards)).encode())
    data = base64.b64encode(answer).decode()
    for i in range(0,len(data),2000):
        print('SealedReplay='+data[i:i+2000])


if __name__ == '__main__':
    if sys.argv[1:2] == ['prepare-live']:
        prepare_live(*sys.argv[2:])
    elif sys.argv[1:2] == ['prepare']:
        prepare(*sys.argv[2:])
    elif sys.argv[1:2] == ['open']:
        box = SealedBox(PrivateKey(Path('reply.key').read_bytes()))
        data = box.decrypt(base64.b64decode(sys.stdin.read()))
        with open('forecast.json','xb') as f:
            f.write(data)
    else:
        run()
