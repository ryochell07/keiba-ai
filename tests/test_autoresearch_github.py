"""自動研究を GitHub Actions で動かすための部分 (暗号化・Linux の制限・ジョブの分け方) のテスト。Claude や GitHub は呼ばない。"""
import json
import os
import shutil
import subprocess
import sys
import textwrap
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

from autoresearch import gha, ledger, runner, sandbox, settings, vault

ROOT = Path(__file__).resolve().parents[1]
WF = ROOT / ".github" / "workflows" / "autoresearch.yml"
JST = timezone(timedelta(hours=9))
K1, K2 = "11" * 32, "22" * 32


# ---------------------------------------------------------------- 暗号化

def test_共通鍵で暗号化と復号ができ_別の鍵では開けない(tmp_path):
    (tmp_path / "d").mkdir()
    (tmp_path / "d" / "a.txt").write_text("中身")
    blob = vault.seal(vault.pack({"d": tmp_path / "d"}), bytes.fromhex(K1))
    assert b"\xe4\xb8\xad\xe8\xba\xab" not in blob                 # 平文が見えない
    vault.unpack(vault.unseal(blob, bytes.fromhex(K1)), tmp_path / "out")
    assert (tmp_path / "out" / "d" / "a.txt").read_text() == "中身"
    with pytest.raises(vault.VaultError):
        vault.unseal(blob, bytes.fromhex(K2))


def test_research_の出力は公開鍵で暗号化し_確認用の鍵だけで開ける():
    pub = vault.public_key_hex(bytes.fromhex(K2))
    assert pub == vault.public_key_hex(bytes.fromhex(K2)) and len(pub) == 64
    blob = vault.seal_to(b"diff", pub)
    assert vault.unseal_from(blob, bytes.fromhex(K2)) == b"diff"
    with pytest.raises(vault.VaultError):
        vault.unseal_from(blob, bytes.fromhex(K1))
    assert pub != K2 and K2 not in pub                              # 公開鍵から鍵は分からない


def test_鍵の読み込み(tmp_path, monkeypatch):
    monkeypatch.setenv("KEIBA_RESEARCH_KEY", K1)
    assert vault.key_from_env("KEIBA_RESEARCH_KEY") == bytes.fromhex(K1)
    monkeypatch.setenv("KEIBA_CONFIRM_KEY", "abc")
    with pytest.raises(vault.VaultError) as e:
        vault.key_from_env("KEIBA_CONFIRM_KEY")
    assert "abc" not in str(e.value)                                # 値は表示しない
    with pytest.raises(vault.VaultError):
        vault.key_from_env("KEIBA_STATE_KEY")                       # 本番の鍵は使わない
    f = tmp_path / "k"
    f.write_text(K1 + "\n")
    f.chmod(0o644)
    with pytest.raises(vault.VaultError):
        vault.key_from_file(f)                                      # 本人以外も読めるファイルは使わない
    f.chmod(0o600)
    assert vault.key_from_file(f) == bytes.fromhex(K1)


def test_vault_の命令は鍵を表示しない(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("KEIBA_CONFIRM_KEY", K2)
    (tmp_path / "x.txt").write_text("x")
    assert vault.main(["seal", "--key-env", "KEIBA_CONFIRM_KEY", "--out", str(tmp_path / "x.enc"), f"x.txt={tmp_path / 'x.txt'}"]) == 0
    assert vault.main(["open", "--key-env", "KEIBA_CONFIRM_KEY", "--in", str(tmp_path / "x.enc"), "--dest", str(tmp_path / "o")]) == 0
    assert vault.main(["pubkey"]) == 0
    out = capsys.readouterr()
    assert K2 not in out.out + out.err and (tmp_path / "o" / "x.txt").read_text() == "x"


# ---------------------------------------------------------------- 設定

def test_GitHub_の設定は回数と時間だけを上書きする():
    mac, gh = settings.load(where="mac"), settings.load(where="github")
    assert mac["limits"]["max_cycles_per_day"] == 2 and mac["claude"]["binary"] == "/opt/homebrew/bin/claude"
    assert gh["limits"]["max_cycles_per_day"] == 1 and gh["limits"]["max_cycles_per_week"] == 4
    assert gh["limits"]["require_ac_power"] is False and gh["claude"]["binary"] == "claude"
    assert gh["claude"]["allowed_auth_methods"] and "api_key" not in gh["claude"]["allowed_auth_methods"]
    for k in ("periods", "protocol", "gate", "allowed_changes"):
        assert mac[k] == gh[k], k
    assert gh["limits"]["claude_timeout_min"] >= gh["limits"]["quick_evals_per_cycle"] * gh["limits"]["nar_quick_eval_min"] + 20


def test_判定に関わる設定は場所ごとに変えられない(tmp_path):
    cfg = yaml.safe_load((ROOT / "config" / "autoresearch.yaml").read_text(encoding="utf-8"))
    cfg["platforms"]["github"]["gate"] = {"min_races": 1}
    p = tmp_path / "c.yaml"
    p.write_text(yaml.safe_dump(cfg, allow_unicode=True), encoding="utf-8")
    with pytest.raises(SystemExit):
        settings.load(p, where="github")


# ---------------------------------------------------------------- 制限

def test_Linux_の制限の引数(tmp_path):
    (tmp_path / "secret").mkdir()
    (tmp_path / "token").write_text("x")
    args = sandbox.bwrap_args([tmp_path / "out"], [tmp_path / "secret", tmp_path / "token", tmp_path / "none"])
    s = " ".join(args)
    assert "--unshare-all" in args and "--die-with-parent" in args and "--ro-bind / /" in s
    assert f"--tmpfs {tmp_path / 'secret'}" in s and f"--ro-bind /dev/null {tmp_path / 'token'}" in s
    assert f"--bind {tmp_path / 'out'} {tmp_path / 'out'}" in s and str(tmp_path / "none") not in s
    assert "--share-net" not in args


def test_制限が使えないときは動かさない(monkeypatch, tmp_path):
    monkeypatch.setattr(sandbox.sys, "platform", "linux")
    monkeypatch.setattr(sandbox, "_bwrap_works", lambda: "bwrap がありません")
    with pytest.raises(sandbox.SandboxUnavailable):
        sandbox.run(["true"], write_dirs=[tmp_path], env={}, cwd=tmp_path, timeout=5, log=tmp_path / "log")
    assert not (tmp_path / "log").exists()
    monkeypatch.setattr(sandbox.sys, "platform", "win32")
    with pytest.raises(sandbox.SandboxUnavailable):
        sandbox.check()


def _outside_sandbox() -> bool:
    """ホームに書けるか。評価役が候補のテストを制限の中で動かすときは書けないので、制限そのもののテストは省く
    (制限の入れ子は試さない。ホームに書くテストがあると、どの案もテスト失敗になってしまう)。"""
    import tempfile
    try:
        with tempfile.NamedTemporaryFile(dir=Path.home(), prefix=".agent-write-check-"):
            return True
    except OSError:
        return False


def _sandbox_ready() -> bool:
    if not _outside_sandbox():
        return False
    try:
        sandbox.check()
        return True
    except sandbox.SandboxUnavailable:
        if os.environ.get("AGENT_REQUIRE_SANDBOX") == "1":      # CI の Linux では、使えないこと自体を失敗にする
            raise
        return False


@pytest.mark.skipif(not _sandbox_ready(), reason="この機械では制限の道具が使えない")
def test_制限の中では通信も外への書き込みも秘密の読み取りもできない(tmp_path):
    out, secret = tmp_path / "out", Path.home() / ".agent-secret-probe"
    out.mkdir()
    secret.mkdir(exist_ok=True)
    (secret / "decoy.txt").write_text("decoy")
    outside = Path.home() / f".agent-sandbox-test-{os.getpid()}.txt"
    code = textwrap.dedent(f"""
        import socket, pathlib
        def probe(fn):
            try:
                fn(); return "open"
            except Exception:
                return "blocked"
        r = {{}}
        r["net"] = probe(lambda: socket.create_connection(("1.1.1.1", 443), timeout=3))
        r["write_out"] = probe(lambda: pathlib.Path({str(outside)!r}).write_text("x"))
        r["read_secret"] = probe(lambda: pathlib.Path({str(secret / 'decoy.txt')!r}).read_text())
        r["write_in"] = probe(lambda: pathlib.Path({str(out / 'ok.txt')!r}).write_text("x"))
        pathlib.Path({str(out / 'r.txt')!r}).write_text(repr(r))
    """)
    try:
        rc = sandbox.run([sys.executable, "-c", code], write_dirs=[out], env=sandbox.minimal_env(), cwd=tmp_path, timeout=60,
                         log=tmp_path / "log", deny_read=[secret])
        assert rc == 0, (tmp_path / "log").read_text()
        r = eval((out / "r.txt").read_text())
        assert r == {"net": "blocked", "write_out": "blocked", "read_secret": "blocked", "write_in": "open"}
        assert not outside.exists()
    finally:
        outside.unlink(missing_ok=True)
        shutil.rmtree(secret, ignore_errors=True)


@pytest.mark.skipif(not sys.platform.startswith("linux") or not _sandbox_ready(), reason="Linux の bwrap だけ")
def test_Linux_では終わると中のプロセスも止まる(tmp_path):
    marker = tmp_path / "out" / "alive.txt"
    child = f"import time, pathlib; time.sleep(3); pathlib.Path({json.dumps(str(marker))}).write_text('x')"
    code = f"import subprocess, sys; subprocess.Popen([sys.executable, '-c', {json.dumps(child)}])"
    rc = sandbox.run([sys.executable, "-c", code], write_dirs=[tmp_path / "out"], env=sandbox.minimal_env(), cwd=tmp_path, timeout=30,
                     log=tmp_path / "log")
    time.sleep(5)
    assert rc == 0 and not marker.exists()


# ---------------------------------------------------------------- Claude の起動

def _fake_claude(tmp_path: Path, body: str) -> Path:
    f = tmp_path / "fake-claude"
    f.write_text(f"#!{sys.executable}\n" + textwrap.dedent(body))
    f.chmod(0o755)
    return f


def test_Claude_の使用量は時間切れでも残り_始めた処理も止める(tmp_path):
    marker = tmp_path / "child-alive.txt"
    fake = _fake_claude(tmp_path, f"""
        import json, subprocess, sys, time, pathlib
        print(json.dumps({{"type": "assistant", "message": {{"usage": {{"input_tokens": 10, "output_tokens": 5}}}}}}), flush=True)
        print(json.dumps({{"type": "assistant", "message": {{"usage": {{"input_tokens": 7, "output_tokens": 1}}}}}}), flush=True)
        subprocess.Popen([sys.executable, "-c", "import time, pathlib; time.sleep(4); pathlib.Path({str(marker)!r}).write_text('x')"])
        time.sleep(60)
    """)
    P = settings.Paths(tmp_path / "home")
    P.work.mkdir(parents=True)
    cfg = {"claude": {"binary": str(fake), "model": None}}
    r = runner._claude(cfg, P, "p", tmp_path / "run", {"PATH": "/usr/bin:/bin"}, 5, 2, "claude")
    time.sleep(5)
    assert r["subtype"] == "timeout" and r["is_error"] and r["num_turns"] == 2
    assert r["usage"] == {"input_tokens": 17, "output_tokens": 6}
    assert not marker.exists()                                       # Claude が始めた評価なども止まっている


def test_Claude_の結果は_stream_json_の最後の結果(tmp_path):
    fake = _fake_claude(tmp_path, """
        import json
        print(json.dumps({"type": "assistant", "message": {"usage": {"input_tokens": 1}}}))
        print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "num_turns": 1, "total_cost_usd": 0.1}))
    """)
    P = settings.Paths(tmp_path / "home")
    P.work.mkdir(parents=True)
    r = runner._claude({"claude": {"binary": str(fake), "model": None}}, P, "p", tmp_path / "run", {"PATH": "/usr/bin:/bin"}, 5, 30, "claude")
    assert r["subtype"] == "success" and not r["is_error"] and "seconds" in r
    assert json.loads((tmp_path / "run" / "claude.json").read_text())["num_turns"] == 1


def test_GitHub_では_Claude_にトークンだけを渡し_Bash_には引き継がせない(monkeypatch):
    P = settings.Paths(Path("/home/runner/agent"))
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "sk-ant-oat-test")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "paid")
    monkeypatch.setenv("GH_TOKEN", "gh")
    monkeypatch.setenv("KEIBA_AGENT_PLATFORM", "github")
    env = runner.claude_env(P)
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == "sk-ant-oat-test" and env["CLAUDE_CODE_SUBPROCESS_ENV_SCRUB"] == "1"
    assert "ANTHROPIC_API_KEY" not in env and "GH_TOKEN" not in env
    with pytest.raises(runner.Skip):
        runner.claude_auth(settings.load(where="github"), P)          # 従量課金の設定があれば起動しない
    monkeypatch.setenv("KEIBA_AGENT_PLATFORM", "mac")
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in runner.claude_env(P)


def test_権限の確認はおとりのファイルとトークンも確かめる():
    probe = (ROOT / "autoresearch" / "bin" / "agent-probe").read_text(encoding="utf-8")
    assert "AGENT_PROBE_READ" in probe and "CLAUDE_CODE_OAUTH_TOKEN" in probe and "smoke_env.txt" in probe
    assert "smoke_env.txt" in runner.SMOKE_FILES
    assert Path.home() / ".agent-secret-probe" in sandbox.secret_paths()
    s = runner.claude_settings(settings.Paths(Path.home() / "agent"))
    assert any(".agent-secret-probe" in d for d in s["sandbox"]["filesystem"]["denyRead"])


# ---------------------------------------------------------------- 時刻と回数

def test_定期実行が遅れて届いたら動かさない_避ける時間帯にも重ねない():
    cfg = settings.load(where="github")
    s = ledger.State()
    ok, _ = gha.decide(cfg, s, datetime(2026, 12, 21, 1, 13, tzinfo=JST), "cycle", "schedule", False)
    assert ok
    ok, why = gha.decide(cfg, s, datetime(2026, 12, 21, 11, 40, tzinfo=JST), "cycle", "schedule", False)
    assert not ok and "遅れて" in why
    ok, why = gha.decide(cfg, s, datetime(2026, 12, 21, 5, 0, tzinfo=JST), "cycle", "workflow_dispatch", False)
    assert not ok and "06:30" in why                                 # 手動でも X の投稿の時間には重ねない
    ok, why = gha.decide(cfg, s, datetime(2026, 12, 21, 7, 30, tzinfo=JST), "smoke", "workflow_dispatch", False)
    assert not ok and "08:00" in why
    assert gha.decide(cfg, s, datetime(2026, 12, 21, 7, 0, tzinfo=JST), "reeval", "workflow_dispatch", False)[0]


def test_GitHub_では1日1回_週4回まで():
    cfg = settings.load(where="github")
    at = datetime(2026, 12, 21, 1, 13, tzinfo=JST)
    s = ledger.State(cycles=[(at - timedelta(hours=10)).isoformat()])
    assert not gha.decide(cfg, s, at, "cycle", "schedule", False)[0]
    assert gha.decide(cfg, s, at, "cycle", "workflow_dispatch", True)[0]           # 試運転は上限を無視できる
    s = ledger.State(cycles=[(at - timedelta(days=d, hours=1)).isoformat() for d in (1, 2, 4, 6)])
    ok, why = gha.decide(cfg, s, at, "cycle", "schedule", False)
    assert not ok and "4" in why
    s = ledger.State(cycles=[(at - timedelta(days=d, hours=1)).isoformat() for d in (2, 4, 6)])
    assert gha.decide(cfg, s, at, "cycle", "schedule", False)[0]


# ---------------------------------------------------------------- research と秘密情報

def test_research_の機械に確認期間のデータや鍵があれば止まる(tmp_path, monkeypatch):
    P = settings.Paths(tmp_path / "agent")
    (P.data).mkdir(parents=True)
    (P.data / "explore.db").write_text("")
    for k in ("KEIBA_CONFIRM_KEY", "KEIBA_RESEARCH_KEY", "GH_TOKEN", "GITHUB_TOKEN", "KEIBA_STATE_KEY", "ANTHROPIC_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    assert gha.isolation_problems(P) == []
    (P.data / "keiba.db").write_text("")
    (P.cache / "base-x").mkdir(parents=True)
    (P.cache / "base-x" / "confirm_NAR.csv.gz").write_text("")
    monkeypatch.setenv("KEIBA_CONFIRM_KEY", K2)
    bad = " ".join(gha.isolation_problems(P))
    assert "keiba.db" in bad and "confirm_NAR" in bad and "KEIBA_CONFIRM_KEY" in bad and K2 not in bad


def test_鍵やトークンが差分に紛れたら見つける(tmp_path, monkeypatch, capsys):
    r = tmp_path / "research"
    (r / "agent").mkdir(parents=True)
    (r / "change.diff").write_text("+x = 1\n")
    (r / "agent" / "proposal.json").write_text('{"notes": "ok"}')
    monkeypatch.setenv("KEIBA_RESEARCH_KEY", K1)
    monkeypatch.setenv("KEIBA_CONFIRM_KEY", K2)
    a = type("A", (), {"research": str(r), "out": str(tmp_path / "scan.json")})
    gha.cmd_scan(a, {}, None)
    assert json.loads((tmp_path / "scan.json").read_text())["found"] == []
    (r / "change.diff").write_text(f"+KEY = '{K2.upper()}'\n+t = 'sk-ant-oat01-abcdefghijkl'\n")
    gha.cmd_scan(a, {}, None)
    found = json.loads((tmp_path / "scan.json").read_text())["found"]
    assert "KEIBA_CONFIRM_KEY" in found and "トークンの形の文字列" in found
    assert K2 not in capsys.readouterr().out


def test_秘密情報が見つかった案は規則違反として評価しない(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "read_proposal", lambda w: {"title": "t", "key": "k", "category": "features", "org": "NAR", "hypothesis": "h"})
    monkeypatch.setattr(runner, "changed_files", lambda w: ["src/keiba_ai/features.py"])
    monkeypatch.setattr(runner, "policy_violations", lambda *a: [])
    monkeypatch.setattr(runner, "diff_text", lambda *a: "+x")
    monkeypatch.setattr(runner, "git", lambda *a, **k: "")
    monkeypatch.setattr(runner, "evaluate", lambda *a, **k: pytest.fail("評価してはいけない"))
    P = settings.Paths(tmp_path)
    P.work.mkdir()
    entry, _ = runner.judge(settings.load(where="github"), P, {"run_id": "r", "base_sha": "a" * 40, "inbox": []}, {}, [],
                            extra_violations=["秘密情報の疑い"])
    assert entry["status"] == "rule_violation" and "秘密情報" in entry["reason"]


def test_リリースは研究用だけを使い_古い世代から消す():
    assert gha.RELEASE == "research"
    names = [f"records-2026121{i}-010000.enc" for i in range(8)] + ["explore-db.enc", "run-1.enc"]
    assert gha.latest(names, gha.RECORDS_PREFIX) == "records-20261217-010000.enc"
    src = (ROOT / "autoresearch" / "gha.py").read_text(encoding="utf-8")
    for bad in ('"state"', "merge", "--admin", "ruleset", "state pack", "secrets."):
        assert bad not in src, bad


# ---------------------------------------------------------------- ワークフロー

def _wf():
    return yaml.load(WF.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)


def _secrets_in(obj) -> set[str]:
    import re
    return set(re.findall(r"secrets\.([A-Z_]+)", json.dumps(obj)))


def test_ワークフローは定期と手動だけで_pull_request_では動かない():
    wf = _wf()
    assert set(wf["on"]) == {"schedule", "workflow_dispatch"}
    assert wf["permissions"] == {} and wf["concurrency"]["group"] == "autoresearch"
    assert "AUTORESEARCH_ENABLED" in wf["jobs"]["prepare"]["if"]
    assert list(wf["jobs"]) == ["prepare", "research", "evaluate", "publish"]
    assert "KEIBA_STATE_KEY" not in WF.read_text(encoding="utf-8")         # 本番の鍵は使わない


def test_書き込みの権限は_publish_だけ():
    jobs = _wf()["jobs"]
    for name, job in jobs.items():
        perms = job["permissions"]
        writes = {k for k, v in perms.items() if v == "write"}
        assert writes == ({"contents", "pull-requests", "issues"} if name == "publish" else set()), name
        if name != "publish":
            for step in job["steps"]:
                if "actions/checkout" in step.get("uses", ""):
                    assert step["with"]["persist-credentials"] == "false", name


def test_research_のジョブには確認期間の鍵もデータもない():
    job = _wf()["jobs"]["research"]
    assert _secrets_in(job) == {"KEIBA_RESEARCH_KEY", "CLAUDE_CODE_OAUTH_TOKEN"}
    text = json.dumps(job)
    assert " dev" not in text and "records" not in text and "open-from" not in text
    claude = [s for s in job["steps"] if "gha research" in s.get("run", "")]
    assert len(claude) == 1 and set(claude[0]["env"]) == {"CLAUDE_CODE_OAUTH_TOKEN"}
    for s in job["steps"]:
        if "seal-to" in s.get("run", ""):
            assert not _secrets_in(s)                                       # Claude のあとに鍵を置かない


def test_候補のコードを動かす手順には鍵もトークンも渡さない():
    jobs = _wf()["jobs"]
    ev = [s for s in jobs["evaluate"]["steps"] if "gha evaluate" in s.get("run", "")]
    assert len(ev) == 1 and not _secrets_in(ev[0]) and "github.token" not in json.dumps(ev[0])
    pub = jobs["publish"]
    assert not any("gha evaluate" in s.get("run", "") or "pytest" in s.get("run", "") for s in pub["steps"])
    for name, job in jobs.items():
        assert not _secrets_in(job.get("env", {})), name
        for s in job["steps"]:
            for k, v in (s.get("env") or {}).items():
                if "secrets." in v:
                    assert v == f"${{{{ secrets.{k} }}}}", (name, k)


def test_artifact_は暗号化したものだけを1日だけ置く():
    for name, job in _wf()["jobs"].items():
        for s in job["steps"]:
            if "upload-artifact" in s.get("uses", ""):
                assert s["with"]["path"].endswith(".enc") and s["with"]["retention-days"] == "1", name


def test_Claude_Code_の版を固定する():
    wf = _wf()
    v = wf["env"]["CLAUDE_CODE_VERSION"]
    assert v.count(".") == 2 and all(p.isdigit() for p in v.split("."))
    assert '"@anthropic-ai/claude-code@$CLAUDE_CODE_VERSION"' in WF.read_text(encoding="utf-8")


# ---------------------------------------------------------------- ジョブのつなぎ (重い計算・Claude・GitHub は偽物に置き換える)

class _A(dict):
    __getattr__ = dict.get


def _home(tmp_path, monkeypatch):
    monkeypatch.setenv("KEIBA_AGENT_PLATFORM", "github")
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "gh_output"))
    for k in ("KEIBA_CONFIRM_KEY", "KEIBA_RESEARCH_KEY", "GH_TOKEN", "GITHUB_TOKEN", "ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    P = settings.Paths(tmp_path / "agent")
    P.home.mkdir()
    monkeypatch.setattr(gha, "worktree", lambda P_, path, sha, branch=None: Path(path).mkdir(parents=True, exist_ok=True))
    monkeypatch.setattr(gha, "git", lambda *a, **k: "f" * 40 if a[0] == "rev-parse" else "")
    return settings.load(where="github"), P


def _outputs(tmp_path) -> dict:
    return dict(line.split("=", 1) for line in (tmp_path / "gh_output").read_text().splitlines())


def test_prepare_は時間外なら何も作らない(tmp_path, monkeypatch):
    cfg, P = _home(tmp_path, monkeypatch)
    monkeypatch.setattr(ledger, "now", lambda: datetime(2026, 12, 21, 12, 0, tzinfo=JST))
    gha.cmd_prepare(_A(mode="cycle", event="schedule", force=False, out=str(tmp_path / "prep")), cfg, P)
    assert _outputs(tmp_path) == {"run": "false"} and not (tmp_path / "prep").exists()


def test_prepare_から_publish_まで_smoke(tmp_path, monkeypatch):
    cfg, P = _home(tmp_path, monkeypatch)
    monkeypatch.setattr(ledger, "now", lambda: datetime(2026, 12, 21, 20, 0, tzinfo=JST))
    monkeypatch.setattr(sandbox, "check", lambda: None)
    gha.cmd_prepare(_A(mode="smoke", event="workflow_dispatch", force=False, out=str(tmp_path / "prep")), cfg, P)
    out = _outputs(tmp_path)
    assert out["run"] == "true" and out["need_smoke"] == "true"
    meta = json.loads((tmp_path / "prep" / "meta.json").read_text())
    calls = []
    monkeypatch.setenv("HOME", str(tmp_path / "h"))          # おとりのファイルを本物のホームに書かない
    monkeypatch.setattr(runner, "claude_auth", lambda *a: "claude.ai")
    monkeypatch.setattr(runner, "smoke", lambda cfg, P, run_dir, probe_read=None: (calls.append(probe_read), (True, []))[1])
    monkeypatch.setattr(runner, "run_claude", lambda *a: pytest.fail("smoke では Claude の本番を動かさない"))
    monkeypatch.setattr(runner, "changed_files", lambda w: [])
    gha.cmd_research(_A(prep=str(tmp_path / "prep"), out=str(tmp_path / "research")), cfg, P)
    r = json.loads((tmp_path / "research" / "research.json").read_text())
    assert r["smoke"]["ok"] and calls and ".agent-secret-probe" in str(calls[0])
    rc = gha.cmd_publish(_A(prep_meta=str(tmp_path / "prep" / "meta.json"), research=str(tmp_path / "research"), evaluate="",
                            out=str(tmp_path / "pub")), cfg, P)
    st = ledger.State.load(P.state)
    assert rc == 0 and st.notes[gha.SMOKE_NOTE] == meta["smoke_key"] and st.cycles == []    # smoke は回数に数えない
    assert not P.ledger.exists()


def test_research_の結果がなければ_error_として記録し_失敗で終える(tmp_path, monkeypatch):
    cfg, P = _home(tmp_path, monkeypatch)
    monkeypatch.setattr(sandbox, "check", lambda: None)
    meta = {"run_id": "20261221-011300", "at": "2026-12-21T01:13:00+09:00", "base_sha": "a" * 40, "mode": "cycle", "inbox": []}
    (tmp_path / "meta.json").write_text(json.dumps(meta))
    gha.cmd_evaluate(_A(mode="cycle", run_id=meta["run_id"], base_sha=meta["base_sha"], research=str(tmp_path / "none"),
                        prep_meta=str(tmp_path / "meta.json"), scan="", reeval="", out=str(tmp_path / "ev")), cfg, P)
    ev = json.loads((tmp_path / "ev" / "evaluate.json").read_text())
    assert ev["entry"]["status"] == "error"
    rc = gha.cmd_publish(_A(prep_meta=str(tmp_path / "meta.json"), research="", evaluate=str(tmp_path / "ev"), out=str(tmp_path / "pub")), cfg, P)
    assert rc == 1 and len(ledger.read(P.ledger)) == 1
    assert ledger.State.load(P.state).cycles == ["2026-12-21T01:13:00+09:00"]              # Claude を呼んだかどうかに関わらず数える


def test_評価の手順に鍵が渡されていたら止まる(tmp_path, monkeypatch):
    cfg, P = _home(tmp_path, monkeypatch)
    monkeypatch.setattr(sandbox, "check", lambda: None)
    monkeypatch.setenv("KEIBA_CONFIRM_KEY", K2)
    with pytest.raises(SystemExit) as e:
        gha.cmd_evaluate(_A(mode="cycle", out=str(tmp_path / "ev")), cfg, P)
    assert K2 not in str(e.value)


def test_改善した案だけ_Draft_PR_を作り記録する(tmp_path, monkeypatch):
    cfg, P = _home(tmp_path, monkeypatch)
    meta = {"run_id": "r1", "at": "2026-12-21T01:13:00+09:00", "base_sha": "a" * 40, "mode": "cycle", "inbox": [3]}
    (tmp_path / "meta.json").write_text(json.dumps(meta))
    (tmp_path / "research").mkdir()
    (tmp_path / "research" / "research.json").write_text(json.dumps({"claude": {"subtype": "success"}, "usage_limited": True}))
    (tmp_path / "research" / "change.diff").write_text("")
    entry = {"run_id": "r1", "at": "x", "base_sha": "a" * 40, "status": "improved", "reason": "ok", "files": ["src/keiba_ai/features.py"],
             "issue": 3, "title": "t", "org": "NAR"}
    (tmp_path / "ev").mkdir()
    (tmp_path / "ev" / "evaluate.json").write_text(json.dumps({"entry": entry, "report": "## t\n"}))
    made, comments = [], []
    monkeypatch.setattr(runner, "open_agent_prs", lambda cfg: [])
    monkeypatch.setattr(runner, "publish", lambda cfg, P, e, branch, body: (made.append(branch), "https://github.com/x/pull/9")[1])
    monkeypatch.setattr(gha.issues, "comment", lambda g, n, body: comments.append(n))
    monkeypatch.setattr(gha, "apply_diff", lambda *a: None)
    rc = gha.cmd_publish(_A(prep_meta=str(tmp_path / "meta.json"), research=str(tmp_path / "research"), evaluate=str(tmp_path / "ev"),
                            out=str(tmp_path / "pub")), cfg, P)
    assert rc == 0 and made == ["agent/r1"] and comments == [3]
    assert ledger.read(P.ledger)[0]["pr"] == "https://github.com/x/pull/9"
    assert ledger.State.load(P.state).paused_until                                          # 利用上限に当たったら止まる


def test_評価の最大メモリは評価自身が書いた値を読む(tmp_path):
    log = tmp_path / "harness.log"
    log.write_text("$ old\nMAXRSS_MB 999.0\n")
    offset = log.stat().st_size
    with open(log, "a") as f:
        f.write("$ new\n{}\nMAXRSS_MB 6543.2\n")
    assert runner._max_rss_mb(log, offset) == 6543.2
    assert runner._max_rss_mb(log, log.stat().st_size) is None           # 書かれていなければ不明のまま
