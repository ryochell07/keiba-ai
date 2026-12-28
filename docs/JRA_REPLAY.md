# 中央競馬の再予測

自動運転では通常版とアーカイブ版の出馬表リンクをレースIDでまとめる。
403・429と取得間隔は既存の制御に従う。アクセス拒否中の本番ジョブは復旧扱いにしない。

個人利用できる公式の出馬表を1つ seed.html に保存し、非公開の作業ディレクトリで次を実行する。
環境にはプロジェクト本体と PyNaCl 1.6.2 をインストールする。
日付と開催場ごとに予定レース数とファイル数を照合する。

1. python scripts/jra_archive.py seed.html 20261226 20261227
2. 所有者が main の JRA replay を packet 空欄で起動し、ReplayPublic を確認する。
3. python scripts/jra_replay.py prepare cards 公開鍵の16進表記
4. replay.enc だけを専用ブランチのルートに置き、そのコミットSHAを packet に指定して再度起動する。reply.key は端末外に出さない。
5. ログ中の SealedReplay= の右辺だけを行順に連結し、python scripts/jra_replay.py open の標準入力に渡す。作成された forecast.json は上書きしない。
6. python scripts/jra_archive.py seed.html 20261226 20261227 --results
7. python scripts/jra_compare.py forecast.json results check.csv

初対象日より前に採用された保存モデルと、それ以前の履歴に限定する。
出馬表は後から取得した版で、騎手変更や取消などが当時の表示と異なる可能性がある。
当日の馬体重、馬場、天候、人気、オッズは使わない。馬番の小さい順で同率を解消する。
単勝払戻は100円換算。取消・除外は返還。実運用の評価台帳には書き込まない。

## 当日の公式出馬表で補完する場合

当日分の HTML だけを別フォルダに用意する。取得が許可された出馬表を使い、拒否された取得元への再試行はしない。
上記の公開鍵で python scripts/jra_replay.py prepare-live cards 公開鍵の16進表記 を実行する。
生成した jra-YYYYMMDD.enc だけを inbox/ に置き、暗号化した本人が内容を確認して PR 経由で main に反映する。
公開鍵は差出人の身元を証明しないため、第三者からの暗号ファイルは取り込まない。
daily と raceday は当日ファイルがあれば発走前の未登録レースだけを取り込む。
作成時刻は取得時刻を証明しない。12時間以上経過したファイルは無視し、既存レースも変更しない。
自動取得失敗時の補完には当日ファイルの提供が必要であり、オッズは補完しない。
