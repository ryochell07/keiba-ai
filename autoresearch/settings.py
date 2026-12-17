"""設定とパス。"""
from __future__ import annotations

import copy
import os
from dataclasses import dataclass
from pathlib import Path

import yaml

TOOLS = Path(__file__).resolve().parents[1]
CONFIG = TOOLS / "config" / "autoresearch.yaml"
PLATFORMS = ("mac", "github")


def platform() -> str:
    """動いている場所。GitHub Actions のワークフローが KEIBA_AGENT_PLATFORM=github を渡す。既定は Mac。"""
    p = os.environ.get("KEIBA_AGENT_PLATFORM") or "mac"
    if p not in PLATFORMS:
        raise SystemExit(f"KEIBA_AGENT_PLATFORM は {PLATFORMS} のどれかにしてください: {p}")
    return p


def _merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in over.items():
        out[k] = _merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else copy.deepcopy(v)
    return out


def load(path: Path | None = None, where: str | None = None) -> dict:
    """設定を読む。platforms の下にある、動いている場所の値で上書きする (期間・判定・変更してよいファイルは上書きできない)。"""
    with open(path or CONFIG, encoding="utf-8") as f:
        cfg = yaml.safe_load(f)
    where = where or platform()
    over = (cfg.pop("platforms", None) or {}).get(where) or {}
    fixed = {"periods", "protocol", "gate", "allowed_changes"} & set(over)
    if fixed:
        raise SystemExit(f"platforms.{where} で判定に関わる設定は変えられません: {sorted(fixed)}")
    cfg = _merge(cfg, over)
    cfg["platform"] = where
    return cfg


@dataclass(frozen=True)
class Paths:
    home: Path

    @property
    def tools(self) -> Path:      # 評価と実行の手順。エージェントは書き換えられない
        return TOOLS

    @property
    def work(self) -> Path:       # エージェントが編集する作業コピー
        return self.home / "work"

    @property
    def base(self) -> Path:       # 基準にする main の作業コピー
        return self.home / "base"

    @property
    def data(self) -> Path:       # 評価の KEIBA_ROOT
        return self.home / "data"

    @property
    def db(self) -> Path:         # 封鎖期間を含まない開発用DB。確認期間を含むので実行役だけが読む
        return self.data / "keiba.db"

    @property
    def explore_db(self) -> Path:  # 確認期間も含まない探索用DB。エージェントが読めるのはこれだけ
        return self.data / "explore.db"

    @property
    def cache(self) -> Path:
        return self.home / "cache"

    @property
    def runs(self) -> Path:
        return self.home / "runs"

    @property
    def ledger(self) -> Path:
        return self.home / "ledger.jsonl"

    @property
    def state(self) -> Path:
        return self.home / "state.json"

    @property
    def logs(self) -> Path:
        return self.home / "logs"

    @property
    def python(self) -> Path:
        return TOOLS / ".venv" / "bin" / "python"


def paths(cfg: dict) -> Paths:
    return Paths(Path(os.environ.get("KEIBA_AGENT_HOME") or cfg["home"]).expanduser())
