# トラブル対応マニュアル

失敗はGitHubからメールで通知されます。Actionsの該当実行のログと、ダッシュボードの「状態」タブを確認してください。

| 症状 | 原因の候補 | 対応 |
|---|---|---|
| ページの更新が止まった | 定期実行の遅延、60日無活動での無効化 | Actionsで `daily` を手動実行。無効化されていれば Enable workflow |
| 「合言葉が違います」 | 合言葉の変更、記憶の残り | 「状態」タブか入力欄から入れ直す。忘れたら `gh secret set KEIBA_SITE_PASSPHRASE` で変更し `daily` を実行 |
| `公開リポジトリ以外では…停止` | リポジトリが非公開 | 公開に戻す。非公開で動かす場合は無料枠の超過に注意し、変数 `ALLOW_PRIVATE_RUN=true` を設定 (Pagesは別途検討が必要) |
| `HTTP 403` / `429` で停止 | 取得元が拒否。ActionsのIPが制限された可能性 | **回避しない。** 待機期限まで要求しない。続く場合は提供元に許諾・取得条件を確認 (下記参照) |
| `race_header が見つかりません` | JRAのページ構造変更 | `providers/jra_parser.py` を修正。`data/raw/` の保存ページで再解析できる |
| `カラムなし […]` | 地方CSVの仕様変更 | [説明書](https://www.keiba.go.jp/pdf/manual/data_pdf_manual.pdf) を確認し `config/nar_columns.yaml` を修正 |
| `レース数が読み込み時の…より減っている` | 復元の失敗 | 上書きを止める安全装置です。ログを確認して `daily` を再実行 |
| `状態ファイルを取得できません` | GitHubの一時障害 | 再実行。上書きはされません |
| `状態ファイルが…上限` | データが1500MB超 | 古い三連単オッズの削除などを検討。**削除は不可逆なので事前にバックアップ** |
| DBが壊れた / 誤った内容で上書きした | 実行中断など | Releaseの `keiba-state-w0〜3.enc` を `keiba-state.enc` として取り込み、`state unpack` |
| 予測が悪化した | 新モデルの問題 | `keiba rollback --org JRA` の後に `daily` |
| 暗号鍵をなくした | | 状態ファイルは復号できません。中央・地方とも `backfill` で再取得してください |
| 地方の取得条件が変わった | 協会の方針変更 | `config/sources.yaml` の `nar_csv` を `automated_fetch: false` と `permission.status: none` に戻す。手動ダウンロードしたZIPは `data/inbox/nar/` に置けば取り込める |

## ローカルでの確認

```bash
.venv/bin/keiba status
```

```bash
.venv/bin/python -m pytest -q
```

## 鍵が漏れた疑いがあるとき

1. `openssl rand -hex 32` で新しい鍵を作り、`gh secret set` で更新
2. `daily` を手動実行して新しい鍵で保存し直す
3. Releaseの古い世代 (`keiba-state-w*.enc`) は古い鍵で読めるので削除を検討 (不可逆)

## 中央競馬のデータ取得が長期間止まった場合

`status` に `fetch_http <source> <status> <時刻>`、`fetch_cooldown <source> <status> <再確認可能時刻>`、
`latest_result_date <org> <日付>` を表示する。URL、パラメータ、レスポンス本文、鍵、馬の情報は公開ログに出さない。

`jra_http_refusal <status> <endpoint> <最初の拒否日時> <最後の拒否日時> <実際の拒否回数>`
は保存済み履歴から最後の HTTP 200 以降の拒否を集計する（追加アクセスなし）。
endpoint は robots / racecard / odds / result / unknown の固定ラベルのみ。
待機中のスキップや解析失敗は含めない。どの種類のページで拒否されたかは判別できるが、
IP 制限、頻度制限など拒否の理由そのものはこの情報だけでは特定できない。

- 401/403 は少なくとも24時間、429は少なくとも1時間待機する。Retry-After が長ければそちらを尊重する。
  運営者の許諾がある取得元 (地方) は、一時的な 403 で丸1日の予測を失わないように1時間にする。
  待機期限は暗号化DBに保存し、別の Actions 実行や CLI プロセスでも同一取得元へ要求しない。
  地方の取得は独立して継続する。robots.txt が拒否または確認不能の場合もデータページへ進まない。
- 2026-12-26 の本番 daily / raceday では JRA の最後のレース日が 2026-12-06、12/26 の予測対象は0だった。
  旧ログの FetchStop だけからは 401/403/429 のどれか、拒否が IP・頻度・サイト方針のどれによるかを断定できない。
  拒否が続く場合は、JRA に自動取得の可否・条件・提供可能なデータ形式を確認する。
  IP変更、プロキシ、偽装、別ホスト等による拒否の回避をしない。
- `jra-update` / `daily` は最新の**確定結果**の日付を基準に、通常10日・最大90日まで欠損を遡る。
  途中の月も対象にし、一度開始した回収期間は中断しても DB に残す。
  開催日の翌日以降に3日続けて結果がなかったレース (中止など) は「結果なし」とみなし、回収の範囲を広げ続けない。
  90日を越える未回収期間は、提供元の許可・復旧後に `jra-backfill --from YYYY-MM --to YYYY-MM` で補完する。
  発走前のオッズは後日取得した最終オッズで埋めない。
- 発走前の単勝市場確率は、全出走馬の正の価格が同一時刻に揃う場合だけ利用する。
  混在・不足時は AI 単独の確率を表示し、オッズのカバー率も全頭が揃った取得だけを計上する。

### 取得元が停止中のオフライン取り込み（ネットワーク要求なし）

利用を許された JRA の保存済み HTML をローカルの非公開領域に置く。ソース利用条件は別途確認すること。
複数ファイルを指定でき、同一内容は二重取り込みしない。

```bash
.venv/bin/keiba jra-import-html --kind result /private/jra/results/*.html
.venv/bin/keiba jra-import-html --kind card /private/jra/cards/*.html
.venv/bin/keiba jra-import-html --kind final-odds /private/jra/odds/*.html
.venv/bin/keiba predict --org JRA
```

最終オッズはページ自体の最終表示・レース識別・確定結果を確認できる場合だけ受け入れる。
発売中の保存 HTML、発走済み出馬表、未確定結果は取り込まない。前日予測や発走前オッズの履歴を捏造しない。
データ・ファイルを公開 GitHub (Issue、PR、Release、Actions ログ等) に貼らない。
JRA公式サイトの通常取得が復旧したことを意味する機能ではない。

