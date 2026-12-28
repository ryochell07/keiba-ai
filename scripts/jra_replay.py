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


def run():
    key = PrivateKey(HKDF(algorithm=hashes.SHA256(),length=32,salt=None,
                          info=b'keiba/jra-replay/inbox/v1').derive(bytes.fromhex(os.environ.pop('KEIBA_STATE_KEY'))))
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
    if sys.argv[1:2] == ['prepare']:
        prepare(*sys.argv[2:])
    elif sys.argv[1:2] == ['open']:
        box = SealedBox(PrivateKey(Path('reply.key').read_bytes()))
        data = box.decrypt(base64.b64decode(sys.stdin.read()))
        with open('forecast.json','xb') as f:
            f.write(data)
    else:
        run()
