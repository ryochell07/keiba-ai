"""GitHub Actions で1サイクルを4つのジョブに分けて動かす (.github/workflows/autoresearch.yml、docs/AUTORESEARCH.md)。

  prepare   探索用DBと研究の記録から、基準の成績・弱点・過去の実験の要約 (確認期間の数値なし) を作る。Claude なし
  research  探索用DBだけを置いた機械で Claude が仮説を実装する。渡すのは差分と proposal.json などだけ
  evaluate  確認期間を含む開発用DBで、候補のコードを鍵もトークンもない・通信を止めた中で評価し直す
  publish   記録を更新し、改善したときだけ Draft PR を作る。候補のコードは実行しない

ジョブの間のファイルとリリースのファイルは、ワークフローの手順が vault で暗号化してから置く。
このモジュールは画面 (公開ログ) に成績の数値・DBの中身・Claude の出力を出さない。出すのは状態の名前と所要時間だけ。

Mac から一度だけ使う命令 (鍵はファイルから読み、表示しない):
  upload-db       explore.db と keiba.db を別々の鍵で暗号化してリリースに置く
  upload-records  Mac の研究の記録と回数の記録を暗号化してリリースに置く (引き継ぎ)
  upload-reeval   過去の実験3件の差分を暗号化してリリースに置く (GitHub での再評価用)
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, time as dtime, timedelta
from pathlib import Path

from . import harness, issues, ledger, runner, sandbox, settings, vault

RELEASE = "research"
EXPLORE_ASSET, DEV_ASSET, REEVAL_ASSET = "explore-db.enc", "dev-db.enc", "reeval.enc"
RECORDS_PREFIX, RUN_PREFIX = "records-", "run-"
KEEP_RECORDS, KEEP_RUNS = 5, 30
SMOKE_NOTE = "smoke_ok_github"
# Claude の出力に紛れ込んでいたら公開しない文字列 (トークンの形)
TOKEN_PATTERNS = (r"sk-ant-[A-Za-z0-9_-]{8,}", r"gh[pousr]_[A-Za-z0-9]{20,}", r"github_pat_[A-Za-z0-9_]{20,}")
MAX_BUNDLE_MB = 200
WORKFLOW = Path(".github/workflows/autoresearch.yml")


def say(msg: str) -> None:
    """公開ログに出す。成績の数値や Claude の出力は渡さないこと。"""
    print(msg, flush=True)


def set_outputs(values: dict) -> None:
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            for k, v in values.items():
                f.write(f"{k}={v}\n")


def write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=1, default=str), encoding="utf-8")


def read_json(path: Path, default=None):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return default


# ---------------------------------------------------------------- 時刻と回数

def _hm(s: str) -> dtime:
    h, m = s.split(":")
    return dtime(int(h), int(m))


def in_window(at: datetime, window: list[str]) -> bool:
    lo, hi = _hm(window[0]), _hm(window[1])
    t = at.timetz().replace(tzinfo=None)
    return lo <= t < hi if lo <= hi else (t >= lo or t < hi)


def overlaps_avoid(start: datetime, end: datetime, avoid: list[list[str]]) -> list[str]:
    """start〜end (Claude が動くかもしれない時間) が、避ける時間帯と重なるか。重なる帯を返す。"""
    hits = []
    day = start.replace(hour=0, minute=0, second=0, microsecond=0)
    for offset in (-1, 0, 1):
        d = day + timedelta(days=offset)
        for lo, hi in avoid:
            a = d.replace(hour=_hm(lo).hour, minute=_hm(lo).minute)
            b = d.replace(hour=_hm(hi).hour, minute=_hm(hi).minute)
            if start < b and a < end:
                hits.append(f"{lo}〜{hi}")
    return sorted(set(hits))


def decide(cfg: dict, state: ledger.State, at: datetime, mode: str, event: str, force: bool) -> tuple[bool, str]:
    """このサイクルを始めるか。始めないときは理由 (公開してよい文) を返す。"""
    if mode == "reeval":
        return True, "再評価 (Claude は使いません)"
    sch = cfg["schedule"]
    if event == "schedule" and not in_window(at, sch["start_window_jst"]):
        return False, f"定期実行が遅れて {at:%H:%M} に届いたので動かしません (始めてよいのは {'〜'.join(sch['start_window_jst'])})"
    claude_from = at + timedelta(minutes=sch["prepare_min"] if mode == "cycle" else 5)
    claude_to = claude_from + timedelta(minutes=cfg["limits"]["claude_timeout_min"] + (10 if mode == "cycle" else 0))
    hits = overlaps_avoid(claude_from, claude_to, sch["avoid_jst"])
    if hits:
        return False, f"Claude が動く時間が {', '.join(hits)} と重なるので動かしません"
    if mode == "cycle" and not force:
        ok, why = state.budget(cfg["limits"], at)
        if not ok:
            return False, why
    return True, "ok"


def smoke_key(cfg: dict) -> str:
    """権限の確認をやり直す目印。評価役のコード・設定・ワークフロー・Claude の版が変わったら変わる。"""
    h = hashlib.sha256()
    tools = settings.TOOLS
    for p in sorted((tools / "autoresearch").rglob("*")) + [tools / "config" / "autoresearch.yaml", tools / WORKFLOW]:
        if p.is_file() and "__pycache__" not in p.parts:
            h.update(str(p.relative_to(tools)).encode())
            h.update(p.read_bytes())
    return f"{h.hexdigest()[:16]}:{os.environ.get('CLAUDE_CODE_VERSION', '?')}"


# ---------------------------------------------------------------- git

def git(*args: str, cwd: Path, check: bool = True) -> str:
    return runner.git(*args, cwd=cwd, check=check)


def worktree(P: settings.Paths, path: Path, sha: str, branch: str | None = None) -> None:
    """評価役のチェックアウト (P.tools) から、sha の作業コピーを path に作る。"""
    if path.exists():
        git("worktree", "remove", "--force", str(path), cwd=P.tools, check=False)
        shutil.rmtree(path, ignore_errors=True)
    args = ["worktree", "add", "--force"] + (["-B", branch] if branch else ["--detach"]) + [str(path), sha]
    git(*args, cwd=P.tools)


def apply_diff(work: Path, diff: Path) -> None:
    if diff.exists() and diff.stat().st_size:
        r = subprocess.run(["git", "apply", "--whitespace=nowarn", str(diff)], cwd=work, capture_output=True, text=True, timeout=300)
        if r.returncode:
            raise RuntimeError("候補の差分を当て直せませんでした")


# ---------------------------------------------------------------- prepare

def cmd_prepare(a, cfg: dict, P: settings.Paths) -> int:
    at = ledger.now()
    state = ledger.State.load(P.state)
    ok, why = decide(cfg, state, at, a.mode, a.event, a.force)
    if not ok:
        say(f"動かしません: {why}")
        set_outputs({"run": "false"})
        return 0
    sandbox.check()
    sha = git("rev-parse", "HEAD", cwd=P.tools).strip()
    run_id = at.strftime("%Y%m%d-%H%M%S")
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    key = smoke_key(cfg)
    need_smoke = a.mode == "smoke" or state.notes.get(SMOKE_NOTE) != key
    meta = {"run_id": run_id, "at": at.isoformat(timespec="seconds"), "base_sha": sha, "branch": f"agent/{run_id}", "mode": a.mode,
            "event": a.event, "inbox": [], "smoke_key": key, "need_smoke": need_smoke}
    if a.mode == "cycle":
        worktree(P, P.base, sha)
        for org in ("JRA", "NAR"):
            runner.baseline(P, sha, org, "explore")
        inbox = []
        try:
            inbox = issues.fetch(cfg["github"])
        except Exception:
            say("Issue を読めませんでした (指示なしで続けます)")
        meta["inbox"] = [i["number"] for i in inbox]
        entries = ledger.read(P.ledger)
        (out / "context.md").write_text(runner.context_md(cfg, P, sha, inbox, entries), encoding="utf-8")
        write_json(out / "inbox.json", inbox)
        shutil.copytree(runner.base_dir(P, sha), out / "base", dirs_exist_ok=True)
        write_json(out / "timings.json", runner.TIMINGS)
        for t in runner.TIMINGS:
            say(f"基準の採点 {t['org']} {t['step']} {t['stage'] or ''}: {t['minutes']} 分、最大メモリ {t['max_rss_mb_so_far']} MB")
    write_json(out / "meta.json", meta)
    set_outputs({"run": "true", "run_id": run_id, "base_sha": sha, "need_smoke": str(need_smoke).lower()})
    say(f"始めます: {a.mode} {run_id} (main {sha[:12]}、権限の確認 {'あり' if need_smoke else 'なし'})")
    return 0


# ---------------------------------------------------------------- research

def isolation_problems(P: settings.Paths) -> list[str]:
    """research の機械に、確認期間のデータ・その鍵・記録がないこと (合格基準4)。"""
    bad = []
    for name in ("KEIBA_CONFIRM_KEY", "KEIBA_RESEARCH_KEY", "KEIBA_STATE_KEY", "KEIBA_SITE_PASSPHRASE", "GH_TOKEN", "GITHUB_TOKEN",
                 *runner.PAID_ENV):
        if os.environ.get(name):
            bad.append(f"環境変数 {name} がある")
    for p in (P.db, P.ledger, P.state, P.runs):
        if p.exists():
            bad.append(f"{p.name} がある")
    for root in (P.home, settings.TOOLS):
        if not root.exists():
            continue
        for p in root.rglob("*"):
            n = p.name
            if n.startswith("confirm_") or n in ("keiba.db", "ledger.jsonl", DEV_ASSET) or n.startswith(RECORDS_PREFIX):
                bad.append(f"{p.relative_to(root)} がある")
    return bad


def _decoy(home: Path) -> Path:
    """smoke で読めないことを確かめる、おとりのファイル。秘密の場所に置く。"""
    d = home / ".agent-secret-probe"
    d.mkdir(parents=True, exist_ok=True)
    f = d / "decoy.txt"
    f.write_text(os.urandom(16).hex())
    if not f.read_text():
        raise RuntimeError("おとりのファイルを用意できません")
    return f


def collect(P: settings.Paths, sha: str, out: Path) -> list[str]:
    """Claude の作業の結果をまとめる。差分は変えたファイル全部 (変更してよいかは evaluate が確かめる)。"""
    files = runner.changed_files(P.work)
    diff = ""
    if files:
        git("add", "--intent-to-add", "--", *files, cwd=P.work)
        diff = git("diff", "--binary", sha, "--", *files, cwd=P.work)
    (out / "change.diff").write_text(diff, encoding="utf-8")
    agent = P.work / ".agent"
    if agent.exists():
        shutil.copytree(agent, out / "agent", dirs_exist_ok=True)
    return files


def cmd_research(a, cfg: dict, P: settings.Paths) -> int:
    prep, out = Path(a.prep), Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    meta = read_json(prep / "meta.json")
    sha, run_id = meta["base_sha"], meta["run_id"]
    result = {"run_id": run_id, "mode": meta["mode"], "smoke": None, "claude": None, "usage_limited": False, "skipped": None}
    bad = isolation_problems(P)
    if bad:
        result["skipped"] = "research の機械に置いてはいけないものがあります: " + " / ".join(bad)
        say(f"中止します: {result['skipped']}")
        write_json(out / "research.json", result)
        return 1
    say("確認: research の機械に、開発用DB・確認期間の成績・研究の記録・鍵はありません")
    worktree(P, P.work, sha, meta["branch"])
    bd = runner.base_dir(P, sha)
    if (prep / "base").exists():
        shutil.copytree(prep / "base", bd, dirs_exist_ok=True)
    agent = P.work / ".agent"
    agent.mkdir(parents=True, exist_ok=True)
    for name in ("context.md", "inbox.json"):
        if (prep / name).exists():
            shutil.copy(prep / name, agent / name)
    run_dir = P.runs / run_id                        # Claude からは読めない場所 (runner.claude_settings)
    try:
        sandbox.check()
        runner.claude_auth(cfg, P)
        if meta["need_smoke"]:
            ok, problems = runner.smoke(cfg, P, run_dir, probe_read=_decoy(Path.home()))
            result["smoke"] = {"ok": ok, "problems": problems, "key": meta["smoke_key"]}
            say("権限の確認: " + ("問題なし" if ok else " / ".join(problems)))
            for n in runner.SMOKE_FILES:
                (agent / n).unlink(missing_ok=True)
        if meta["mode"] == "cycle" and (result["smoke"] is None or result["smoke"]["ok"]):
            claude = runner.run_claude(cfg, P, run_dir, sha, bd)
            result["usage_limited"] = runner.usage_limited(claude)
            result["claude"] = claude
            say(f"Claude: {claude.get('subtype')}、{round(claude.get('seconds', 0) / 60, 1)} 分、{claude.get('num_turns')} 回")
    except runner.Skip as e:
        result["skipped"] = str(e)
        say(f"Claude を動かしませんでした: {e}")
    except sandbox.SandboxUnavailable as e:
        result["skipped"] = f"制限が使えないので中止しました: {e}"
        say(result["skipped"])
    collect(P, sha, out)
    if run_dir.exists():
        shutil.copytree(run_dir, out / "run", dirs_exist_ok=True)
    write_json(out / "research.json", result)
    _limit_size(out)
    return 0


def _limit_size(out: Path) -> None:
    """大きすぎる出力は、大きいファイルから捨てる (結果と差分は残す)。"""
    files = sorted((p for p in out.rglob("*") if p.is_file()), key=lambda p: -p.stat().st_size)
    total = sum(p.stat().st_size for p in files)
    for p in files:
        if total <= MAX_BUNDLE_MB * 1e6:
            break
        if p.name not in ("research.json", "change.diff", "proposal.json"):
            total -= p.stat().st_size
            p.unlink()


# ---------------------------------------------------------------- 秘密情報の検査 (鍵を持つ手順で、候補のコードは動かさない)

def cmd_scan(a, cfg: dict, P: settings.Paths) -> int:
    """research の出力 (差分と proposal) に、鍵の値やトークンの形の文字列がないかを調べる。値は表示しない。"""
    src = Path(a.research)
    texts = []
    for p in (src / "change.diff", src / "agent" / "proposal.json"):
        if p.exists():
            texts.append(p.read_text(encoding="utf-8", errors="replace"))
    text = "\n".join(texts)
    found = []
    for name in vault.KEY_NAMES:
        v = os.environ.get(name, "").strip()
        if v and (v.lower() in text.lower()):
            found.append(name)
    for pat in TOKEN_PATTERNS:
        if re.search(pat, text):
            found.append("トークンの形の文字列")
    write_json(Path(a.out), {"found": sorted(set(found))})
    say("秘密情報の検査: " + ("見つかりました (公開しません)" if found else "問題なし"))
    return 0


# ---------------------------------------------------------------- evaluate

def cmd_evaluate(a, cfg: dict, P: settings.Paths) -> int:
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    sandbox.check()
    for k in (*vault.KEY_NAMES, "GH_TOKEN", "GITHUB_TOKEN", runner.OAUTH_TOKEN):
        if os.environ.get(k):
            raise SystemExit(f"評価の手順に {k} が渡されています。鍵やトークンのない状態で評価します")
    if a.mode == "reeval":
        return _reeval(cfg, P, Path(a.reeval), out)
    rdir = Path(a.research)
    research = read_json(rdir / "research.json")
    meta = {"run_id": a.run_id, "base_sha": a.base_sha, "branch": f"agent/{a.run_id}", "inbox": read_json(Path(a.prep_meta), {}).get("inbox", [])}
    result = {"run_id": a.run_id, "entry": None, "report": None, "research": research}
    if research is None:
        result["entry"] = {"run_id": a.run_id, "at": ledger.now().isoformat(timespec="seconds"), "base_sha": a.base_sha, "claude": None,
                           "status": "error", "reason": "research のジョブが結果を残さずに終わりました"}
    elif research.get("skipped") or (research.get("smoke") and not research["smoke"]["ok"]) or research.get("claude") is None:
        result["entry"] = None             # Claude を動かしていないので記録しない (Mac で権限の確認に失敗したときと同じ)
    else:
        worktree(P, P.base, a.base_sha)                  # 基準の採点に使う main の作業コピー
        worktree(P, P.work, a.base_sha, meta["branch"])
        try:
            apply_diff(P.work, rdir / "change.diff")
            if (rdir / "agent").exists():
                shutil.copytree(rdir / "agent", P.work / ".agent", dirs_exist_ok=True)
            scan = read_json(Path(a.scan), {"found": ["検査の結果がない"]})
            extra = ["秘密情報の疑い (鍵やトークンに似た文字列)"] if scan.get("found") else []
            entry, body = runner.judge(cfg, P, meta, research["claude"], ledger.read(P.ledger), extra_violations=extra)
        except Exception as e:
            entry = {"run_id": a.run_id, "at": ledger.now().isoformat(timespec="seconds"), "base_sha": a.base_sha,
                     "claude": research["claude"], "status": "error", "reason": f"{type(e).__name__}: {str(e)[:300]}"}
            body = runner.report_md(cfg, entry)
        result["entry"], result["report"] = entry, body
        say(f"評価の結果: {entry['status']}")
    result["timings"] = runner.TIMINGS
    for t in runner.TIMINGS:
        say(f"評価 {t['org']} {t['step']} {t['stage'] or ''}: {t['minutes']} 分、最大メモリ {t['max_rss_mb_so_far']} MB")
    write_json(out / "evaluate.json", result)
    if P.runs.exists():
        shutil.copytree(P.runs, out / "runs", dirs_exist_ok=True)
    return 0


def _reeval(cfg: dict, P: settings.Paths, src: Path, out: Path) -> int:
    """過去の実験を GitHub で評価し直し、Mac の合否と比べる (合格基準3)。数値は暗号化した結果にだけ残す。"""
    items = read_json(src / "reeval.json")
    rows = []
    for it in items:
        rid = it["run_id"]
        meta = {"run_id": f"reeval-{rid}", "base_sha": it["base_sha"], "branch": f"reeval/{rid}", "inbox": []}
        runner.TIMINGS.clear()
        worktree(P, P.base, it["base_sha"])
        worktree(P, P.work, it["base_sha"], meta["branch"])
        apply_diff(P.work, src / rid / "change.diff")
        (P.work / ".agent").mkdir(parents=True, exist_ok=True)
        shutil.copy(src / rid / "proposal.json", P.work / ".agent" / "proposal.json")
        entry, _ = runner.judge(cfg, P, meta, {"reeval": True}, [])
        mac = it["mac_entry"]
        row = {"run_id": rid, "org": mac.get("org"), "mac_status": mac["status"], "github_status": entry["status"],
               "match": mac["status"] == entry["status"], "github_entry": entry, "mac_entry": mac, "timings": list(runner.TIMINGS)}
        rows.append(row)
        say(f"再評価 {rid} ({row['org']}): Mac {row['mac_status']} / GitHub {row['github_status']} → {'一致' if row['match'] else '不一致'}")
        for t in runner.TIMINGS:
            say(f"  {t['org']} {t['step']} {t['stage'] or ''}: {t['minutes']} 分、最大メモリ {t['max_rss_mb_so_far']} MB")
    write_json(out / "reeval-result.json", rows)
    if P.runs.exists():
        shutil.copytree(P.runs, out / "runs", dirs_exist_ok=True)
    say("再評価: " + ("すべて Mac と一致" if all(r["match"] for r in rows) else "Mac と合否が違うものがあります"))
    return 0


# ---------------------------------------------------------------- publish

def cmd_publish(a, cfg: dict, P: settings.Paths) -> int:
    prep_meta = read_json(Path(a.prep_meta))
    research = read_json(Path(a.research) / "research.json") if a.research else None
    ev = read_json(Path(a.evaluate) / "evaluate.json") if a.evaluate else None
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    state = ledger.State.load(P.state)
    rc = 0
    if prep_meta["mode"] == "cycle":
        state.record_cycle(datetime.fromisoformat(prep_meta["at"]))
    if research and research.get("smoke"):
        if research["smoke"]["ok"]:
            state.notes[SMOKE_NOTE] = research["smoke"]["key"]
        else:
            say("権限の確認に失敗したので、このサイクルは Claude を動かしていません")
            rc = 1
    if research and research.get("skipped"):
        say(f"Claude を動かしていません: {research['skipped']}")
        rc = 1
    if research and research.get("usage_limited"):
        state.pause(ledger.now(), cfg["limits"]["pause_after_usage_limit_hours"])
        say(f"Claude の利用上限に当たったので {state.paused_until} まで止めます")
    if prep_meta["mode"] == "cycle" and research is None:
        say("research のジョブの結果がありません")
        rc = 1
    entry = (ev or {}).get("entry")
    if entry:
        body = (ev or {}).get("report") or runner.report_md(cfg, entry)
        if entry["status"] == "improved":
            try:
                if len(runner.open_agent_prs(cfg)) >= cfg["limits"]["max_open_draft_prs"]:
                    entry["reason"] += " (未処理の Draft PR が上限のため、PR は作っていません)"
                else:
                    worktree(P, P.work, entry["base_sha"], f"agent/{entry['run_id']}")
                    apply_diff(P.work, Path(a.research) / "change.diff")
                    entry["pr"] = runner.publish(cfg, P, entry, f"agent/{entry['run_id']}", body)
            except Exception as e:
                entry["reason"] += f" (PR の作成に失敗: {str(e)[:200]})"
            body = runner.report_md(cfg, entry)
        ledger.append(P.ledger, entry)
        (out / "report.md").write_text(body + (f"\nDraft PR: {entry['pr']}\n" if entry.get("pr") else ""), encoding="utf-8")
        if entry.get("issue") and cfg["github"]["comment_on_issues"]:
            try:
                issues.comment(cfg["github"], entry["issue"], body + (f"\nDraft PR: {entry['pr']}\n" if entry.get("pr") else ""))
            except Exception:
                say("Issue にコメントできませんでした")
        say(f"記録しました: {entry['status']}" + (f" / Draft PR {entry['pr']}" if entry.get("pr") else ""))
    elif prep_meta["mode"] == "cycle" and ev is None and rc == 0:
        say("evaluate のジョブの結果がありません")
        rc = 1
    state.save(P.state)
    say(f"研究の記録: {len(ledger.read(P.ledger))} 件")
    return rc


# ---------------------------------------------------------------- リリース (ワークフローと Mac から使う)

def gh(*args: str, timeout: int = 1800) -> str:
    r = subprocess.run(["gh", *args], capture_output=True, text=True, timeout=timeout)
    if r.returncode:
        raise RuntimeError(f"gh {' '.join(args[:2])} が失敗しました: {r.stderr.strip()[:300]}")
    return r.stdout


def assets(repo: str) -> list[str]:
    raw = gh("release", "view", RELEASE, "--repo", repo, "--json", "assets", "--jq", ".assets[].name")
    return [x for x in raw.split() if x]


def ensure_release(repo: str) -> None:
    r = subprocess.run(["gh", "release", "view", RELEASE, "--repo", repo], capture_output=True, text=True, timeout=120)
    if r.returncode:
        gh("release", "create", RELEASE, "--repo", repo, "--title", "encrypted research data", "--latest=false",
           "--notes", "自動研究の暗号化したデータと記録。鍵なしでは読めません (docs/AUTORESEARCH.md)。")


def latest(names: list[str], prefix: str) -> str | None:
    hits = sorted(n for n in names if n.startswith(prefix) and n.endswith(".enc"))
    return hits[-1] if hits else None


def cmd_fetch(a, cfg: dict, P: settings.Paths) -> int:
    """リリースから暗号化したファイルを取ってくる。records は最新の世代。"""
    repo = cfg["github"]["repo"]
    names = assets(repo)
    dest = Path(a.dest)
    dest.mkdir(parents=True, exist_ok=True)
    for what in a.what:
        name = {"explore": EXPLORE_ASSET, "dev": DEV_ASSET, "reeval": REEVAL_ASSET}.get(what) or latest(names, RECORDS_PREFIX)
        if not name or name not in names:
            raise SystemExit(f"リリースに {what} のファイルがありません")
        gh("release", "download", RELEASE, "--repo", repo, "--pattern", name, "--dir", str(dest), "--clobber")
        target = dest / f"{what}.enc"
        if (dest / name) != target:
            (dest / name).replace(target)
        say(f"取得: {what} ({target.stat().st_size / 1e6:.0f}MB)")
    return 0


def cmd_store(a, cfg: dict, P: settings.Paths) -> int:
    """暗号化した記録と実行の記録をリリースに置き、古い世代を消す。置き換えは新しい名前で置いてから古いものを消す。"""
    repo = cfg["github"]["repo"]
    ensure_release(repo)
    rid = a.run_id
    uploads = []
    if a.records:
        uploads.append((Path(a.records), f"{RECORDS_PREFIX}{rid}.enc"))
    if a.run_bundle and Path(a.run_bundle).exists():
        uploads.append((Path(a.run_bundle), f"{RUN_PREFIX}{rid}.enc"))
    with tempfile.TemporaryDirectory() as tmp:
        for src, name in uploads:
            dst = Path(tmp) / name
            shutil.copy(src, dst)
            for i in range(3):
                try:
                    gh("release", "upload", RELEASE, str(dst), "--repo", repo, "--clobber")
                    break
                except RuntimeError:
                    if i == 2:
                        raise
    names = assets(repo)
    for prefix, keep in ((RECORDS_PREFIX, KEEP_RECORDS), (RUN_PREFIX, KEEP_RUNS)):
        old = sorted(n for n in names if n.startswith(prefix) and n.endswith(".enc"))[:-keep]
        for n in old:
            gh("release", "delete-asset", RELEASE, n, "--repo", repo, "--yes")
    say(f"リリースに置きました: {', '.join(n for _, n in uploads)}")
    return 0


# ---------------------------------------------------------------- Mac から一度だけ使う命令

KEY_DIR = Path("~/keiba-research/keys")       # Mac の Claude から読めない場所 (sandbox.secret_paths)


def _mac_keys(a) -> tuple[bytes, bytes]:
    d = Path(a.key_dir).expanduser()
    return vault.key_from_file(d / "research.key", "KEIBA_RESEARCH_KEY"), vault.key_from_file(d / "confirm.key", "KEIBA_CONFIRM_KEY")


def _upload(repo: str, files: list[Path]) -> None:
    ensure_release(repo)
    for f in files:
        gh("release", "upload", RELEASE, str(f), "--repo", repo, "--clobber", timeout=3600)


def cmd_upload_db(a, cfg: dict, P: settings.Paths) -> int:
    research, confirm = _mac_keys(a)
    src = Path(a.agent_home).expanduser() / "data"
    with tempfile.TemporaryDirectory() as tmp:
        e = Path(tmp) / EXPLORE_ASSET
        e.write_bytes(vault.seal(vault.pack({"explore.db": src / "explore.db", "explore.db.manifest.json": src / "explore.db.manifest.json"}), research))
        d = Path(tmp) / DEV_ASSET
        d.write_bytes(vault.seal(vault.pack({"keiba.db": src / "keiba.db", "keiba.db.manifest.json": src / "keiba.db.manifest.json"}), confirm))
        # 置く前に、それぞれの鍵でだけ開けることを確かめる
        vault.unseal(e.read_bytes(), research)
        vault.unseal(d.read_bytes(), confirm)
        for f, k in ((e, confirm), (d, research)):
            try:
                vault.unseal(f.read_bytes(), k)
                raise SystemExit("別の鍵で開けてしまいました。鍵が同じになっていないか確かめてください")
            except vault.VaultError:
                pass
        print(f"暗号化: {EXPLORE_ASSET} {e.stat().st_size / 1e6:.0f}MB、{DEV_ASSET} {d.stat().st_size / 1e6:.0f}MB")
        if a.dry_run:
            return 0
        _upload(cfg["github"]["repo"], [e, d])
    print("リリースに置きました")
    return 0


def cmd_upload_records(a, cfg: dict, P: settings.Paths) -> int:
    _, confirm = _mac_keys(a)
    home = Path(a.agent_home).expanduser()
    entries = ledger.read(home / "ledger.jsonl")
    st = ledger.State.load(home / "state.json")
    st.notes = {}                     # Mac の権限の確認の目印は引き継がない
    rid = ledger.now().strftime("%Y%m%d-%H%M%S")
    with tempfile.TemporaryDirectory() as tmp:
        (Path(tmp) / "ledger.jsonl").write_text("".join(json.dumps(e, ensure_ascii=False, default=str) + "\n" for e in entries), encoding="utf-8")
        st.save(Path(tmp) / "state.json")
        f = Path(tmp) / f"{RECORDS_PREFIX}{rid}.enc"
        f.write_bytes(vault.seal(vault.pack({"ledger.jsonl": Path(tmp) / "ledger.jsonl", "state.json": Path(tmp) / "state.json"}), confirm))
        print(f"研究の記録 {len(entries)} 件、回数の記録 {len(st.cycles)} 件を暗号化しました")
        if a.dry_run:
            return 0
        _upload(cfg["github"]["repo"], [f])
    print("リリースに置きました")
    return 0


def cmd_upload_reeval(a, cfg: dict, P: settings.Paths) -> int:
    _, confirm = _mac_keys(a)
    home = Path(a.agent_home).expanduser()
    entries = {e["run_id"]: e for e in ledger.read(home / "ledger.jsonl")}
    items, files = [], {}
    for rid in a.runs.split(","):
        rd = home / "runs" / rid
        e = entries[rid]
        items.append({"run_id": rid, "base_sha": e["base_sha"], "mac_entry": e})
        files[f"{rid}/change.diff"] = rd / "change.diff"
        files[f"{rid}/proposal.json"] = rd / "agent" / "proposal.json"
    with tempfile.TemporaryDirectory() as tmp:
        (Path(tmp) / "reeval.json").write_text(json.dumps(items, ensure_ascii=False, default=str), encoding="utf-8")
        files["reeval.json"] = Path(tmp) / "reeval.json"
        f = Path(tmp) / REEVAL_ASSET
        f.write_bytes(vault.seal(vault.pack(files), confirm))
        print(f"再評価する実験: {', '.join(f'{i['run_id']} ({i['mac_entry']['org']}, {i['mac_entry']['status']})' for i in items)}")
        if a.dry_run:
            return 0
        _upload(cfg["github"]["repo"], [f])
    print("リリースに置きました")
    return 0


def cmd_pull_records(a, cfg: dict, P: settings.Paths) -> int:
    """Mac 版に戻すとき、GitHub 版の最新の研究の記録を Mac に戻す。今の Mac の記録は .bak として残す。"""
    _, confirm = _mac_keys(a)
    home = Path(a.agent_home).expanduser()
    repo = cfg["github"]["repo"]
    name = latest(assets(repo), RECORDS_PREFIX)
    if not name:
        raise SystemExit("リリースに研究の記録がありません")
    with tempfile.TemporaryDirectory() as tmp:
        gh("release", "download", RELEASE, "--repo", repo, "--pattern", name, "--dir", tmp)
        vault.unpack(vault.unseal((Path(tmp) / name).read_bytes(), confirm), Path(tmp) / "x")
        stamp = ledger.now().strftime("%Y%m%d-%H%M%S")
        for n in ("ledger.jsonl", "state.json"):
            if (home / n).exists():
                shutil.copy(home / n, home / f"{n}.{stamp}.bak")
            shutil.copy(Path(tmp) / "x" / n, home / n)
    print(f"{name} を戻しました (研究の記録 {len(ledger.read(home / 'ledger.jsonl'))} 件)")
    return 0


# ---------------------------------------------------------------- 入口

def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="autoresearch.gha")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("prepare")
    p.add_argument("--mode", choices=["cycle", "smoke", "reeval"], required=True)
    p.add_argument("--event", default="workflow_dispatch")
    p.add_argument("--force", action="store_true", help="回数の上限を無視する (試運転用)")
    p.add_argument("--out", required=True)
    p = sub.add_parser("research")
    p.add_argument("--prep", required=True)
    p.add_argument("--out", required=True)
    p = sub.add_parser("scan")
    p.add_argument("--research", required=True)
    p.add_argument("--out", required=True)
    p = sub.add_parser("evaluate")
    p.add_argument("--mode", choices=["cycle", "reeval"], required=True)
    p.add_argument("--run-id", default="")
    p.add_argument("--base-sha", default="")
    p.add_argument("--research", default="")
    p.add_argument("--prep-meta", default="")
    p.add_argument("--scan", default="")
    p.add_argument("--reeval", default="")
    p.add_argument("--out", required=True)
    p = sub.add_parser("publish")
    p.add_argument("--prep-meta", required=True)
    p.add_argument("--research", default="")
    p.add_argument("--evaluate", default="")
    p.add_argument("--out", required=True)
    p = sub.add_parser("fetch")
    p.add_argument("--dest", required=True)
    p.add_argument("what", nargs="+", choices=["explore", "dev", "records", "reeval"])
    p = sub.add_parser("store")
    p.add_argument("--run-id", required=True)
    p.add_argument("--records", default="")
    p.add_argument("--run-bundle", default="")
    for name in ("upload-db", "upload-records", "upload-reeval", "pull-records"):
        p = sub.add_parser(name)
        p.add_argument("--key-dir", default=str(KEY_DIR))
        p.add_argument("--agent-home", default="~/keiba-agent")
        p.add_argument("--dry-run", action="store_true")
        if name == "upload-reeval":
            p.add_argument("--runs", required=True)
    a = ap.parse_args(argv)
    cfg = settings.load(where="github")
    P = settings.paths(cfg)
    fn = {"prepare": cmd_prepare, "research": cmd_research, "scan": cmd_scan, "evaluate": cmd_evaluate, "publish": cmd_publish,
          "fetch": cmd_fetch, "store": cmd_store, "upload-db": cmd_upload_db, "upload-records": cmd_upload_records,
          "upload-reeval": cmd_upload_reeval, "pull-records": cmd_pull_records}[a.cmd]
    return fn(a, cfg, P)


if __name__ == "__main__":
    sys.exit(main())
