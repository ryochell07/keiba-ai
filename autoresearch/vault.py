"""公開リポジトリの Release と、ジョブの間の artifact に置くファイルの暗号化 (docs/AUTORESEARCH.md)。

  共通鍵 (AES-GCM、64桁の16進数)
    KEIBA_RESEARCH_KEY  探索用DB (explore.db) と、prepare から research に渡す資料
    KEIBA_CONFIRM_KEY   開発用DB (keiba.db、確認期間を含む)・研究の記録・評価の結果
  公開鍵 (X25519)
    research の出力。research のジョブには、Claude が終わったあとも鍵を置かない。
    prepare が KEIBA_CONFIRM_KEY から作った公開鍵で暗号化し、evaluate だけが開ける。

鍵の値は表示しない。鍵は環境変数か、Mac では権限 600 のファイルから読む。
"""
from __future__ import annotations

import argparse
import io
import os
import stat
import sys
import tarfile
from pathlib import Path

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

MAGIC = b"KAGENT1"
MAGIC_PK = b"KAGENTP1"
KEY_NAMES = ("KEIBA_RESEARCH_KEY", "KEIBA_CONFIRM_KEY")


class VaultError(RuntimeError):
    pass


def _parse_key(text: str, name: str) -> bytes:
    text = text.strip()
    if len(text) != 64:
        raise VaultError(f"{name} は 64 桁の16進数にしてください (openssl rand -hex 32)")
    try:
        return bytes.fromhex(text)
    except ValueError:
        raise VaultError(f"{name} は 64 桁の16進数にしてください (openssl rand -hex 32)") from None


def key_from_env(name: str) -> bytes:
    if name not in KEY_NAMES:
        raise VaultError(f"知らない鍵の名前です: {name}")
    if not os.environ.get(name):
        raise VaultError(f"{name} が渡されていません")
    return _parse_key(os.environ[name], name)


def key_from_file(path: Path, name: str = "鍵") -> bytes:
    p = Path(path).expanduser()
    if not p.exists():
        raise VaultError(f"{name} のファイルがありません: {p}")
    if p.stat().st_mode & (stat.S_IRWXG | stat.S_IRWXO):
        raise VaultError(f"{name} のファイルを本人以外も読めます。chmod 600 {p} を実行してください")
    return _parse_key(p.read_text(), name)


# ---------------------------------------------------------------- まとめる・ほどく

def pack(items: dict[str, Path]) -> bytes:
    """{入れる名前: ファイルかフォルダ} を tar.gz にする。"""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz", compresslevel=6) as t:
        for arc, p in items.items():
            p = Path(p)
            if not p.exists():
                raise VaultError(f"まとめるファイルがありません: {arc}")
            t.add(p, arcname=arc)
    return buf.getvalue()


def unpack(data: bytes, dest: Path) -> list[str]:
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as t:
        names = t.getnames()
        t.extractall(dest, filter="data")
    return names


# ---------------------------------------------------------------- 共通鍵

def seal(data: bytes, key: bytes) -> bytes:
    nonce = os.urandom(12)
    return MAGIC + nonce + AESGCM(key).encrypt(nonce, data, MAGIC)


def unseal(blob: bytes, key: bytes) -> bytes:
    if not blob.startswith(MAGIC):
        raise VaultError("暗号化したファイルの形式が違います")
    n = len(MAGIC)
    try:
        return AESGCM(key).decrypt(blob[n:n + 12], blob[n + 12:], MAGIC)
    except Exception:
        raise VaultError("復号できません (鍵が違うか、ファイルが壊れています)") from None


# ---------------------------------------------------------------- 公開鍵

def _derive(confirm_key: bytes) -> X25519PrivateKey:
    raw = HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=b"keiba-agent research output v1").derive(confirm_key)
    return X25519PrivateKey.from_private_bytes(raw)


def _raw(pub: X25519PublicKey) -> bytes:
    return pub.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)


def public_key_hex(confirm_key: bytes) -> str:
    """research が出力の暗号化に使う公開鍵。公開してよい。"""
    return _raw(_derive(confirm_key).public_key()).hex()


def _sym(shared: bytes, eph: bytes, pub: bytes) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=MAGIC_PK + eph + pub).derive(shared)


def seal_to(data: bytes, pub_hex: str) -> bytes:
    try:
        pub = bytes.fromhex(pub_hex.strip())
        peer = X25519PublicKey.from_public_bytes(pub)
    except ValueError:
        raise VaultError("公開鍵の形式が違います") from None
    eph = X25519PrivateKey.generate()
    eph_raw = _raw(eph.public_key())
    k = _sym(eph.exchange(peer), eph_raw, pub)
    nonce = os.urandom(12)
    return MAGIC_PK + eph_raw + nonce + AESGCM(k).encrypt(nonce, data, MAGIC_PK)


def unseal_from(blob: bytes, confirm_key: bytes) -> bytes:
    if not blob.startswith(MAGIC_PK):
        raise VaultError("暗号化したファイルの形式が違います")
    n = len(MAGIC_PK)
    eph_raw, nonce, body = blob[n:n + 32], blob[n + 32:n + 44], blob[n + 44:]
    priv = _derive(confirm_key)
    k = _sym(priv.exchange(X25519PublicKey.from_public_bytes(eph_raw)), eph_raw, _raw(priv.public_key()))
    try:
        return AESGCM(k).decrypt(nonce, body, MAGIC_PK)
    except Exception:
        raise VaultError("復号できません (鍵が違うか、ファイルが壊れています)") from None


# ---------------------------------------------------------------- 入口 (ワークフローから使う)

def _items(specs: list[str]) -> dict[str, Path]:
    out = {}
    for s in specs:
        arc, _, path = s.partition("=")
        out[arc] = Path(path or arc)
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="autoresearch.vault")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("seal", help="ファイルをまとめて共通鍵で暗号化する。ITEM は 名前=パス")
    p.add_argument("--key-env", required=True, choices=KEY_NAMES)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("items", nargs="+")
    p = sub.add_parser("open", help="共通鍵で復号して dest に展開する")
    p.add_argument("--key-env", required=True, choices=KEY_NAMES)
    p.add_argument("--in", dest="src", type=Path, required=True)
    p.add_argument("--dest", type=Path, required=True)
    p = sub.add_parser("seal-to", help="ファイルをまとめて公開鍵で暗号化する (research の出力)")
    p.add_argument("--pub", required=True)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("items", nargs="+")
    p = sub.add_parser("open-from", help="KEIBA_CONFIRM_KEY で research の出力を復号する")
    p.add_argument("--in", dest="src", type=Path, required=True)
    p.add_argument("--dest", type=Path, required=True)
    sub.add_parser("pubkey", help="KEIBA_CONFIRM_KEY から公開鍵を作って表示する")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "seal":
            a.out.write_bytes(seal(pack(_items(a.items)), key_from_env(a.key_env)))
        elif a.cmd == "open":
            unpack(unseal(a.src.read_bytes(), key_from_env(a.key_env)), a.dest)
        elif a.cmd == "seal-to":
            a.out.write_bytes(seal_to(pack(_items(a.items)), a.pub))
        elif a.cmd == "open-from":
            unpack(unseal_from(a.src.read_bytes(), key_from_env("KEIBA_CONFIRM_KEY")), a.dest)
        else:
            print(public_key_hex(key_from_env("KEIBA_CONFIRM_KEY")))
    except VaultError as e:
        print(f"::error::{e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
