# 自動研究エージェント

Claude Code (Claude Pro のサブスクリプション) を使い、予測精度の改善を自動で繰り返す仕組みです。
成績の弱点を集計し、仮説を立て、実装して、決まった手順で精度を比べます。改善が確認できたときだけ Draft PR を作ります。

追加の固定費はかかりません。Anthropic API の従量課金は使いません (サブスクリプションのトークン以外では起動しません)。

## 動く場所

GitHub Actions のワークフロー `autoresearch` で動きます (2026-12 に Mac から移しました。Mac を持ち出しても研究が続きます)。
Mac 版 (`~/keiba-agent`、launchd) は止めてあり、戻すこともできます (「Mac 版に戻す」)。
毎日の予想・オッズ更新 (daily / raceday / backfill) とは別のワークフローで、本番の状態 (`state` のリリース、`KEIBA_STATE_KEY`) は使いません。

切り替えの記録 (2026-12-17):

- GitHub で権限の確認 (smoke) が合格。過去の実験3件 (中央 improved・中央 confirm_failed・地方 explore_failed) を評価し直し、合否と数値が Mac と一致
- 1サイクルの試運転は最後まで動き、記録が30件から31件に増えた。ただし評価は tests_failed で、原因は候補ではなく、評価役の制限の中でホームに書こうとしたテスト2件 (PR #20 で修正)
- 22:06 に Mac 版を止めた (`uninstall.sh`)。GitHub 版は PR #20 を取り込んでから `AUTORESEARCH_ENABLED=true` にした
- Mac 版の記録 (30件・回数) はリリースに引き継ぎ済み。Mac 版の回数も週4回の上限に数えるので、GitHub 版の最初の研究は Mac 版の回数が7日を過ぎてから

### GitHub 版のジョブ

1サイクルを4つのジョブに分け、**Claude が動く機械には確認期間のデータを置きません** (Mac 版は同じ機械で `sandbox-exec` によって隠していました)。

| ジョブ | 置くデータ | Claude | 次に渡すもの | 権限 |
|---|---|---|---|---|
| prepare | 探索用DB・研究の記録 | なし | 基準の成績・弱点・過去の実験の要約 (確認期間の数値なし)。探索用の鍵で暗号化 | 読み取り |
| research | 探索用DBだけ | あり | 差分・proposal.json・使用量。公開鍵で暗号化 (この機械には鍵を置かない) | 読み取り |
| evaluate | 探索用DB・開発用DB (確認期間を含む)・研究の記録 | なし | 合否と報告。確認用の鍵で暗号化 | 読み取り |
| publish | 研究の記録 | なし | 記録の更新、改善したときだけ Draft PR、Issue へのコメント | 書き込み (ここだけ) |

- evaluate は候補のコードを、鍵もトークンもない手順で、bubblewrap の中 (通信なし・/ は読み取り専用・書けるのは出力先だけ) で動かします。差分は evaluate で当て直し、変更してよいファイルかをもう一度確かめます
- evaluate は、差分と proposal に鍵の値やトークンの形の文字列がないかも調べ、あれば規則違反として評価しません
- 基準と候補は、evaluate の同じ機械で続けて計算します (機械が違うと LightGBM の結果がわずかに変わるため)
- publish は候補のコードを動かしません。差分を当てて commit・push し、Draft PR を作るだけです
- `pull_request` では動きません (定期実行と手動だけ)。外部の PR から鍵を使われないためです
- ログには状態の名前・所要時間・メモリしか出しません。DB の中身・成績の数値・Claude の出力は暗号化したファイルにだけ残ります

### 鍵とデータ

| 名前 (Secrets) | 使い道 | 使うジョブ |
|---|---|---|
| `KEIBA_RESEARCH_KEY` | 探索用DB (`explore-db.enc`) と prepare の資料 | prepare・research・evaluate |
| `KEIBA_CONFIRM_KEY` | 開発用DB (`dev-db.enc`)・研究の記録 (`records-*.enc`)・評価の結果・実行の記録 (`run-*.enc`)。research の出力を開ける公開鍵もここから作る | prepare・evaluate・publish (research には渡さない) |
| `CLAUDE_CODE_OAUTH_TOKEN` | Claude Code (`claude setup-token` で作るサブスクリプションのトークン) | research の Claude の手順だけ |

- 暗号化したファイルは公開リポジトリのリリース `research` に置きます。鍵なしでは読めません。暗号化していないものは置きません
- 研究の記録は新しい名前 (`records-<実行>.enc`) で置いてから古いものを消し、5世代を残します。実行の記録は30回分を残します
- ジョブの間の artifact も暗号化したものだけで、1日で消えます
- Mac には鍵のファイルを `~/keiba-research/keys/` (権限 600、Mac 版の Claude から読めない場所) に置いています。パスワード管理アプリにも写しておいてください。鍵をなくすと、リリースのデータと記録は読めなくなります (DB は研究用スナップショットから作り直せますが、記録は戻せません)
- Claude の Bash には、Claude のトークンを引き継がせません (`CLAUDE_CODE_SUBPROCESS_ENV_SCRUB=1`)。権限の確認で、Bash から見えないことを確かめます

### 回数と時間

- 日本時間の月・水・金・日の 1:13 に始まります (2:43 は定期実行が抜けたときの予備)。週4回・1日1回・前回から20時間以上の上限は、研究の記録の回数で確かめます
- GitHub の定期実行は数時間遅れることがあります。0:00〜4:00 の外に届いたら何もしません
- Claude が動く時間を、6:30〜7:45 (X の投稿) と 8:00〜10:30 (解説動画づくり) に重ねません。手動で動かすときも同じです
- Claude の持ち時間は60分、1回60ターンまでです。利用上限に当たったら6時間止まります
- 1サイクルはおよそ 1.5〜2 時間です (準備 約10分、Claude 最大60分、評価 15〜30分)。所要時間と最大メモリはログに出ます

持ち時間を45分から延ばした理由: Mac 版の29回のうち8回が時間切れでした。6回は地方の簡易評価 (1回13〜16分。Claude への説明は「5分ほど」になっていた) の途中、
2回は Claude が DB 全体を読む分析を自分で何度も回して、簡易評価まで進めませんでした。Claude の作業そのものは10〜25分です。
簡易評価3回分と作業と余裕を足し、Claude への説明も実際の時間に直しました (`config/autoresearch.yaml` の `nar_quick_eval_min`)。
GitHub の機械では地方の評価が1回約5分 (12/17 の再評価で測定) と Mac より速いので、GitHub 版は60分 (Mac 版は90分) です。
時間切れのときも使用量が残るように、Claude の出力は `stream-json` で少しずつ記録し、Claude が始めた評価もまとめて止めます。

### 止め方・動かし方

- 全体を止める: リポジトリの変数 `AUTORESEARCH_ENABLED` を `false` にします (Settings → Secrets and variables → Actions → Variables)。定期実行はすぐ何もしなくなります

```bash
gh variable set AUTORESEARCH_ENABLED --body false -R ryochell07/keiba-ai
```

- 動かす: `true` に戻します
- 手動で1回: Actions → autoresearch → Run workflow。`mode` は cycle (1サイクル)・smoke (権限の確認だけ)・reeval (過去の実験の再評価、Claude なし)。止めている間に試すときは `ignore_switch` を付けます。`force` は回数の上限だけを無視します (時間帯の確認は行います)

```bash
gh workflow run autoresearch.yml -R ryochell07/keiba-ai --ref main -f mode=smoke -f ignore_switch=true
```

- 結果: Draft PR と Issue のコメントは今までと同じです。研究の記録はリリースの `records-*.enc` を確認用の鍵で開けると読めます

### Mac 版に戻す

1. GitHub 版を止める: `AUTORESEARCH_ENABLED` を `false` にし、動いている autoresearch の実行がないことを Actions で確かめる
2. Mac 版を入れ直す (tools は main の版になります。定期実行はまだ登録しない)

```bash
bash ~/keiba-agent/tools/scripts/autoresearch/install.sh --no-schedule
```

3. GitHub 版の最新の研究の記録を Mac に戻す。鍵は `~/keiba-research/keys/` から読みます。今の Mac の記録は `.bak` として残ります

```bash
cd ~/keiba-agent/tools && .venv/bin/python -m autoresearch.gha pull-records
```

4. 定期実行を登録する: `bash ~/keiba-agent/tools/scripts/autoresearch/install.sh`

`~/keiba-agent` は切り替えから1か月 (2027-01 中旬まで) 残します。

## 1サイクルの流れ

1. 回数の上限、電源、空き容量、Claude のログインを確かめる。満たさなければ何もしない
2. main を取得し、基準 (main) を探索期間で採点して弱点を集計する (main のコミットごとに1回)
3. Claude に、弱点の集計・過去の実験 (失敗を含む)・Issue の指示を渡す
4. Claude が仮説を1つ選び、`.agent/proposal.json` に書いてから実装し、探索期間で簡易評価する (1サイクル3回まで)
5. 実行役 (`autoresearch/runner.py`) が評価し直す
   - 変更してよいファイルか
   - テスト
   - 未来情報の検査と、既存の特徴量の値が変わっていないか
   - 探索期間で合格なら確認期間
6. 結果を研究の記録 (GitHub 版はリリースの `records-*.enc`、Mac 版は `~/keiba-agent/ledger.jsonl`) に必ず記録する。両方の期間で改善したときだけ、枝を push して Draft PR を作る
7. Issue の指示による実験なら、その Issue に結果をコメントする

合否は Claude の報告ではなく、実行役が同じ手順でやり直した結果で決めます。

## 期間と判定

| 期間 | 範囲 | 使い方 |
|---|---|---|
| 探索 | 2025-03-01〜2025-08-31 | 仮説の探索と反復。Claude が読めるのはここまで |
| 確認 | 2025-09-01〜2026-02-28 | 探索で合格した案だけを確認する。Claude には合否だけを伝える |
| 封鎖 | 2026-03-01〜 | 使わない (`lab.LOCKED_FROM`)。開発用DBに入っていない |

期間は `lab.py` の調整用・選択用・封鎖の区分と同じです (`tests/test_autoresearch.py` で確認)。

学習は、中央が2024年、地方が2022年からです。乱数は基準と候補で同じにしています。

判定の基準:

- 主指標は Log Loss と Brier です。AI単独の確率が変わる案は AI単独で、変わらない案 (校正・合成) は市場と合成した最終確率で判定します
- 両方の期間で次を満たすと「改善」です
  - Log Loss の差の95%区間の上限が0未満 (開催日単位のブートストラップ)
  - Brier の差が負
  - AI単独で判定する案は、最終確率が有意に悪化しないこと
- 回収率は参考として表示するだけで、判定には使いません

市場の確率は、中央が確定単勝オッズ、地方が確定人気からの代用です。開発期間の地方にはオッズがないためです。
どちらも締切後の情報なので、合成の比較の基準にだけ使い、特徴量には使いません。

## 安全の仕組み

| 守ること | 仕組み |
|---|---|
| 封鎖期間を探索に使わない | 開発用DBを封鎖日より前のレースだけで作り直す。Claude 用のDBは確認期間も含まない。予測台帳・モデル・過去の実験記録は写さない |
| 未来情報を混ぜない | 既存の `tests/test_leakage.py` に加え、実データの一部で「未来のレースを消しても特徴量が変わらない」「そのレースの結果を入れ替えても変わらない」を検査する |
| 固定中の本番モデルを変えない | 既存の特徴量の列の値が変わる案は不合格にする。`freeze_models: true` と `market_only_orgs` は変えられない |
| 本番に書き込まない | エージェント専用の複製 `~/keiba-agent/repo` で作業する。本番のDB・Release・Secrets・ワークフローを扱う命令は実行役のコードにない (テストで確認) |
| main に入れない | 作るのは Draft PR だけ。マージは利用者が行う |
| Claude の権限を絞る | 通信なし、書き込みは作業コピーとキャッシュだけ、`~/keiba-ai` と `~/keiba-research` と鍵の場所は読めない、Web と MCP は使えない。作業フォルダ内の編集と制限付きの Bash 以外は、確認を求めずに拒否する (`acceptEdits` と `--permission-prompts none`) |
| 権限が効いているかの確認 | 評価役の版か Claude Code の版が変わるたびに、本番の前に短い確認を行う。通信・秘密の場所の読み取り (Mac は `~/keiba-ai`、GitHub はおとりのファイル)・Bash からの Claude のトークン・評価役のフォルダへの書き込みが止まることを、できたファイルで確かめる。だめなら中止する |
| 候補のコードを閉じ込める | 実行役も候補のコードは制限の中で動かす (Mac は `sandbox-exec`、GitHub は bubblewrap。通信なし・書き込み先を限定)。制限の道具が使えないときは、制限なしで続けずに中止する。プロセスの間は CSV と JSON だけで受け渡す |
| 変更の範囲 | `features.py`、`gbm.py`、`probs.py` と新しいテスト `tests/test_agent_*.py` だけ。依存パッケージは増やせない |
| 利用枠 | GitHub 版は週4回・1日1回・間隔20時間以上、1回60ターン・60分まで (Mac 版は1日2回・7日で8回・間隔4時間・90分、電源につながっていないときは動かない)。利用上限に当たったら6時間止まる |
| 同じ実験の繰り返し | 変更の指紋が同じなら評価しない。過去の実験の一覧を Claude に渡す |

Claude Code の設定は実行ごとに `runs/<実行>/claude-settings.json` に書き出します。

## Mac 版の導入 (戻すときだけ)

1. 自動研究エージェントを入れます (定期実行はまだ登録しない)。

```bash
bash scripts/autoresearch/install.sh --no-schedule
```

2. Mac のターミナルで Claude Code にログインします。Claude Pro のアカウントを選んでください。

```bash
claude auth login
```

3. 権限の設定が効いているかを確かめます。「問題なし」と出れば大丈夫です。

```bash
cd ~/keiba-agent/tools && .venv/bin/python -m autoresearch.runner smoke
```

4. 定期実行を登録します。1時間ごとに起動し、上限の範囲で動きます。Mac がスリープ中は動きません。

```bash
bash ~/keiba-agent/tools/scripts/autoresearch/install.sh
```

## Mac 版の使い方

状況の確認:

```bash
cd ~/keiba-agent/tools && .venv/bin/python -m autoresearch.runner status
```

1サイクルをすぐ動かす (回数の上限だけ無視):

```bash
cd ~/keiba-agent/tools && .venv/bin/python -m autoresearch.runner cycle --force
```

定期実行を止める:

```bash
bash ~/keiba-agent/tools/scripts/autoresearch/uninstall.sh
```

記録の場所:

- `~/keiba-agent/ledger.jsonl`: すべての実験の仮説・条件・結果 (失敗を含む)
- `~/keiba-agent/runs/<実行>/report.md`: 実験ごとの報告
- `~/keiba-agent/runs/<実行>/change.diff`: 変更の差分
- `~/keiba-agent/logs/runner.log`: 起動の記録

## ChatGPT などからの指示 (GitHub Issues)

1. 「自動研究への指示」のテンプレートで Issue を作ります。ChatGPT の文面をそのまま貼ってかまいません
2. ラベル `agent-task` が付いた、リポジトリの所有者の Issue だけが読まれます。公開リポジトリなので、他人の Issue やコメントは無視します
3. 次のサイクルで、エージェントが指示を優先して仮説を選びます。結果はその Issue にコメントされます
4. 終わったら Issue を閉じてください

指示は研究の方向づけです。評価の手順、変更してよいファイル、権限は変えられません。

## 既存の仕組みとの関係

新しく作ったのは、評価の手順を固定する部分と、自動で回す部分だけです。学習・特徴量・確率は既存のコードをそのまま呼びます。

| 既存 | 使い方 |
|---|---|
| `features.load_frame` / `add_market` / `build_features` | 学習と採点のデータ。候補のコードの版を使う |
| `gbm.train_race_model` / `softmax_by_race` | 学習と確率。本番と同じ手順 (早期終了、検証分も含めた再学習、温度) |
| `probs.fit_blend` / `blend_strength` | 市場との合成の基準。本番と同じ |
| `lab.py` の期間 (`TUNE`、`SELECT`、`LOCKED_FROM`) と `pop_market` の考え方 | 探索・確認・封鎖の区分と、地方の市場の代用 |
| `tests/test_leakage.py` | 未来情報の検査 (候補では変更できない) |
| `freeze_models` / `market_only_orgs` | 変えない。Draft PR をマージしても固定中のモデルの予測は変わらない |

`lab.py` の各ステージは開発用DBに実験記録を書き込み、確認期間も読むため、エージェントには使わせていません。

## 限界

- 1サイクルで評価するのは1つの主催者です。乱数は1つだけなので、特徴量を足したときの差には乱数の揺れも含まれます。確認期間での再現を必須にしているのはそのためです
- 確認期間は合格した案ごとに使うので、使うほど独立性が下がります。使った回数は記録に残ります
- 本当の検証は、発走前に記録した予測による前向き評価です。Draft PR の採用は、再学習と前向き評価で確かめてから判断してください
- 研究用スナップショットは 2026-11-10 時点のもので、自動では更新しません
