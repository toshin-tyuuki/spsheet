---
name: spsheet-access
description: spsheet で許可されたスプレッドシートの構造・見出し・セル値・GASを取得，照合する．変更案の保存と，委任された送信も扱う．
---

# 取得・照合・変更案の送信

[共通手順](../spsheet/SKILL.md)と[操作の境界](../../../AGENTS.md#共通の境界)を先に確認する．

## 操作を選ぶ

ルートで `uv run --locked --no-sync` に続けて実行する．`request` と `plan` には `--project "案件名"` と `--result-format=json`（または `--result-format json`）を `--` より前に付ける．ヘルプは種類別の `--help` で確認する．

| 目的 | コマンドと指定方法 |
| --- | --- |
| 全タブの数式・設定 | [`spsheet-read request structure`](../../../docs/operator/read.md) の直後にURLから抜き出したファイルIDを置く．`--id` は付けない |
| 列の意味を特定 | [`spsheet-read request header`](../../../docs/operator/cells.md) に `--id` と `--suggest "sheet_id:42!A1:D1"`．各範囲は1行 |
| 入力値や計算結果を確認 | [`spsheet-read request cells`](../../../docs/operator/cells.md#依頼のしかた) に `--id` と，`--suggest`（1範囲200セル以内，最大12件）または `--search-suggest`（単一列の範囲と結果列，最大12件）を指定する．目的と必要な理由を示す．検索提案の指定と例は[検索で一致する行の列を依頼する](../../../docs/operator/cells.md#検索で一致する行の列を依頼する)を参照する．人が選んだ値だけを使う |
| GASの共有・照合 | [spsheet-gas](../spsheet-gas/SKILL.md) に従い `spsheet-read request gas` を使う |
| 保存した構造を検査・閲覧 | [`spsheet-read check` と `show`](../../../docs/operator/read.md#出力を読む) |
| 依存関係の一覧を作る | [`spsheet-read dependencies`](../../../docs/operator/read.md#依存関係の一覧をまとめる) に，人が指定したPythonリポジトリ・共有済み構造JSON・照合済みGASのmanifestを明示する．Googleには接続せず，Pythonも実行しない．依存関係の一覧の提案はそのまま実行せず，対象と範囲を見直してから既存の `request` に進む |
| 下書きから提案を作る | [`spsheet-write plan`](../../../docs/operator/write.md)．送信条件は下記 |

案件操作は共通手順に従う．上記と案件操作以外のコマンド，確認画面，許可・履歴の操作は人に任せる．Googleへの直接接続，鍵や承認データの探索，管理画面や受信プロセスの起動・設定は行わない．

## 何を読めるか

- 構造で分かる範囲を先に調べる．今回の結果は `public_artifact_ref` で特定する．再開時は[読んでよい出力](../../../docs/operator/read.md#読んでよい出力)に従い，メモにある構造JSONはSHA-256と既定出力の判定を確かめる．
- セル値は今回の結果，人が指定した共有済みファイル，同一案件・同一目的の続きでメモの `locator` と `sha256` が特定するファイルに限る．後二者は同じ種類の依頼に `--verify ファイル名` を付けて[照合](../../../docs/operator/cells.md#共有済みファイルを再び使う)し，`verified` と参照の一致を確認してから読む．GASの新規共有（`artifact_released`）は返された `public_artifact_ref` をそのまま使える．既存の共有を再利用・再開するときと変更案の作成前は `--verify` で照合する．
- 案件内の構造は `data/`，共有セルは `shared/`，共有GASは `sources/` にある．`shared/` や原本を探さない．個人保存先と `reviewed/` は読まない．`--changes`，`-o`，`--save-as`，`--reviewed-cells`，`header`・`cells` の `--verify` はファイル名だけを渡す．
- 数式の文字列などが伏せられているときは，対象と必要性を伝え，[今回だけシート名や文字も渡すよう依頼](../../../docs/operator/read.md#one-time-detail)する．継続許可の拡大は求めない．人が「シート名や文字を伏せる」を選んだらその範囲で進める．

## 追加で依頼するとき

明細表では，調査に使う列と行を指定する．例えば，A列のIDとF列の受付日を照合するなら，`A2:A101` と `F2:F101` を同じ依頼で提案する．IDの一致だけ分かればよい場合は，ID列に `--mask-group` や条件付きの `--mask-if` を指定して仮名化を提案する．[列の選び方と依頼例](../../../docs/operator/cells.md#離れた列を照合する)を参照する．

値で対象の行を絞れる場合は，列全体を求めず `--search-suggest` で検索条件と結果の行から必要な列を提案する．検索する単一列の範囲と共有候補にする結果列を分けて指定し，座標が分からない検索では `--suggest` を併用しなくてよい．指定と例は[検索で一致する行の列を依頼する](../../../docs/operator/cells.md#検索で一致する行の列を依頼する)を参照する．

前の依頼が終わり，結果を照合してから，まだ判断できない点に合わせて次の対象や範囲を選ぶ．たとえば，見出しから集計日と入力日の列が分かったら，月末の集計漏れを検証するために両列の月末前後の値を依頼する．見送り・却下・禁止された内容を範囲や方法を変えて求め直さない．

## 保存と送信を区別する

`projects/案件名/changes/` に下書きを新規作成し，未使用の出力名を指定する．

```text
uv run --locked --no-sync spsheet-write plan --project "案件名" --changes draft.json -o change.plan.json --result-format=json
```

提案だけなら上の例で止める．人の確認を経た適用，またはGAS候補の出力まで依頼された場合は `--send-for-review` を付ける．Sheetsで自動適用まで明示的に委任された場合だけ `--send` を使う．送信も依頼された場合は保存と送信を同じ `plan` で行う．セルの開示は変更の承認にならない．

変更案は1タブ18,278列以内，タブとブック全体のセル数はそれぞれ1,000万セル以内に収まるよう，大きな変更は操作や範囲を分ける．バックアップを追加する場合は複製と本体を合わせた合計で確認される．

## 結果を確かめる

確認中はバックグラウンドに移っても同じ実行の終了を待つ．終了コード0だけで全件の適用・共有と判断しない．別の依頼を重ねない．[結果仕様](../../../docs/operator/results.md)で標準エラーの依頼番号と `request_ref`，`command`（`read` / `write`），`schema`（`spsheet.result/7`）と既知の `status` を照合する．成果物は `project` と `scope` も照合する．未知の値や不一致があれば再実行せず人に確認する．一致した場合だけ `safe_next` に従う．

- `proposal_saved` は保存のみ．`applied_subset` は `applied_ops` の原案番号だけが適用済み．同時に返った `denied_ops` は却下として報告し，解除まで再提案しない．どちらにもない変更は未選択として報告し，自動で送らない．`mixed` は `denied_ops` が却下，残りは見送りで未適用・未出力．成果物は `public_artifact_ref` の範囲に限る．
- `correct_arguments` は送信前の不備を直して新規依頼にできる．見送りや禁止を迂回しない．失敗時は `reason` と `stage` を確認して伝える．
- 終了コード3・4，打ち切り，応答途絶，番号の不一致では再送しない．自分の処理が実行中なら待ち，結果が不明なら人に履歴と対象の照合を頼む．
- [フックの拒否](../../../AGENTS.md#実行前フックが操作を拒否したとき)は引数エラーと区別する．拒否された操作と依存作業を止め，理由を伝える．規定の構文エラー以外では再試行しない．
