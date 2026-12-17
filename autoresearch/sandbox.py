"""候補のコードを動かすときの制限。通信を止め、書き込み先と読み取り先を絞る。

  macOS: sandbox-exec
  Linux (GitHub Actions): bubblewrap (bwrap)。通信・プロセス・ユーザーの名前空間を分け、/ を読み取り専用で見せる

制限の道具が使えないときは、制限なしで続けずに中止する (SandboxUnavailable)。
エージェントの Claude 自身の Bash は Claude Code の sandbox 設定で同じように制限する (runner.claude_settings)。
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from functools import lru_cache
from pathlib import Path

SANDBOX_EXEC = "/usr/bin/sandbox-exec"
MAC_PATH = "/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin"
LINUX_PATH = "/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"


class SandboxUnavailable(RuntimeError):
    """制限の道具が使えない。制限なしでは動かさない。"""


def secret_paths(home: Path | None = None) -> list[Path]:
    """読ませない場所。鍵・認証情報、本番の作業コピー (.env と事故調査用DBがある)、研究用の元データ。
    GitHub Actions では、実行役の作業ファイル (_temp) と runner 本体の場所も加える。"""
    h = home or Path.home()
    out = [h / ".ssh", h / ".gnupg", h / ".aws", h / ".config" / "gh", h / ".netrc", h / ".git-credentials",
           h / "Library" / "Keychains", h / ".claude", h / ".claude.json", h / "keiba-ai", h / "keiba-research",
           h / ".agent-secret-probe"]
    if sys.platform.startswith("linux"):
        out += [h / "work" / "_temp", h / "runners", h / "actions-runner"]
    return out


def _q(p: Path | str) -> str:
    s = str(Path(p).resolve()) if Path(p).exists() else str(p)
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def profile(write_dirs: list[Path], deny_read: list[Path]) -> str:
    """macOS の sandbox-exec の設定。"""
    writes = " ".join(f"(subpath {_q(d)})" for d in write_dirs)
    reads = " ".join(f"(subpath {_q(d)})" for d in deny_read)
    return f"""(version 1)
(allow default)
(deny network*)
(allow network* (remote unix-socket))
(deny file-write*)
(allow file-write* {writes} (subpath "/private/var/folders") (subpath "/private/tmp") (subpath "/dev"))
(deny file-read* {reads})
"""


def bwrap_args(write_dirs: list[Path], deny_read: list[Path]) -> list[str]:
    """Linux の bubblewrap の引数。/ は読み取り専用、書けるのは write_dirs と空の /tmp だけ。
    通信・プロセスなどの名前空間を全部分けるので、外へは出られず、終わると中のプロセスもすべて止まる。"""
    args = ["bwrap", "--die-with-parent", "--new-session", "--unshare-all", "--ro-bind", "/", "/", "--dev", "/dev",
            "--proc", "/proc", "--tmpfs", "/tmp"]
    for d in deny_read:
        p = Path(d)
        if p.is_dir():
            args += ["--tmpfs", str(p)]
        elif p.exists():
            args += ["--ro-bind", "/dev/null", str(p)]
    for d in write_dirs:
        Path(d).mkdir(parents=True, exist_ok=True)
        args += ["--bind", str(d), str(d)]
    return args


@lru_cache(maxsize=1)
def _bwrap_works() -> str | None:
    """bwrap が使えれば None、使えなければ理由。"""
    if not shutil.which("bwrap"):
        return "bwrap がありません (sudo apt-get install -y bubblewrap)"
    r = subprocess.run(["bwrap", "--unshare-all", "--die-with-parent", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "true"],
                       capture_output=True, text=True, timeout=30)
    if r.returncode:
        return f"bwrap が動きません (ユーザー名前空間が禁止されている可能性): {r.stderr.strip()[:200]}"
    return None


def check() -> None:
    """この機械で制限が使えるかを確かめる。使えなければ SandboxUnavailable。"""
    if sys.platform == "darwin":
        if not Path(SANDBOX_EXEC).exists():
            raise SandboxUnavailable("sandbox-exec がありません")
    elif sys.platform.startswith("linux"):
        why = _bwrap_works()
        if why:
            raise SandboxUnavailable(why)
    else:
        raise SandboxUnavailable(f"この OS ({sys.platform}) では制限を用意していません")


def wrap(cmd: list[str], write_dirs: list[Path], deny_read: list[Path]) -> list[str]:
    check()
    if sys.platform == "darwin":
        return [SANDBOX_EXEC, "-p", profile(write_dirs, deny_read), *cmd]
    return [*bwrap_args(write_dirs, deny_read), "--", *cmd]


def minimal_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """引き継ぐ環境変数を絞る。API キーやトークンは渡さない。"""
    keep = ("HOME", "USER", "LOGNAME", "LANG", "TMPDIR", "SHELL")
    env = {k: os.environ[k] for k in keep if k in os.environ}
    env.setdefault("LANG", "ja_JP.UTF-8")
    env["PATH"] = MAC_PATH if sys.platform == "darwin" else LINUX_PATH
    env.update(extra or {})
    return env


def run(cmd: list[str], *, write_dirs: list[Path], env: dict[str, str], cwd: Path, timeout: int, log: Path,
        deny_read: list[Path] | None = None) -> int:
    """制限した中でコマンドを動かし、出力を log に書く。戻り値は終了コード (時間切れは 124)。
    制限が使えないときは SandboxUnavailable を投げ、コマンドは動かさない。"""
    full = wrap(cmd, write_dirs, secret_paths() if deny_read is None else deny_read)
    log.parent.mkdir(parents=True, exist_ok=True)
    with open(log, "ab") as f:
        f.write(f"$ {' '.join(cmd)}\n".encode())
        f.flush()
        try:
            return subprocess.run(full, cwd=cwd, env=env, stdout=f, stderr=subprocess.STDOUT, timeout=timeout).returncode
        except subprocess.TimeoutExpired:
            f.write(b"\n[timeout]\n")
            return 124
