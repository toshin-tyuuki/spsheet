---
generated_by: system-spec-writer
system_id: spsheet
doc_type: spec
profile: system
mode: analysis
status: draft
created: 2026-12-17
updated: 2026-12-17
settings: ../../spec-settings.yaml
unit: write
---

# spsheet / write — 差分，承認，予約，適用

[本編](SPEC.md)の「モジュール詳細」の分冊．出所の短縮パスは「ファイル・コンポーネント一覧」，BR番号は「業務ルールと権限」を参照する．

## 1. 提案ファイルと実行経路
<!-- section: write-input -->

spsheet の [cli.main](../../packages/spsheet-write/src/spsheet_write/cli.py) は `plan` で提案を検査して保存し，送信を指定した場合だけ `send` に進む．`--send-for-review` を指定すると，自動適用を許可した操作も人が確認する．`review` は提案をオフラインで表示し，`apply` は確認付きで実行する．〔コード: write/cli.py:469,533〕

| 型 | 構成 | 入力検査・保存 |
|---|---|---|
| `ChangePlan` | `spreadsheet_id`，`purpose`，`tabs`，`changes`，任意の `checks` | 生成時に `compile_changes`．ファイルを新規作成し，同名のファイルがあれば停止 |
| `GasPlan` | `gas`，`purpose`，`edits`，`manifest` | 対象ラベル・相対名・置換または追加の形を検査．`with_base` で共有元と関連付ける |

`parse_plan` は2000000バイト以下の入力をUTF-8として読み，先頭のBOMを許容し，重複するキーを拒否する．`plan_from_obj` は `edits` の有無で型を選ぶ．転送された提案もこの関数で復元する．〔コード: write/changes.py:438,505，write/gas.py:77,166，auto/server.py〕

## 2. 承認対象の確定
<!-- section: write-approval -->

spsheet が Sheets に変更を送るとき，変更案の操作数と API リクエスト数は必ずしも一致しない．複数操作の一部を適用した場合も，依頼者には元案での番号を返す．BR-011～BR-016 を参照する．〔コード: write/engine.py:523，write/changes.py:1161〕

1. `engine.process` が受付と試行を確保し，照合元のデータが同じ案件に属することを確認する．`Store.decide` の入力は必要操作の集合と手動確認フラグである．照合条件を持つ案，既存タブの書式・入力規則・条件付き書式・並べ替え等は手動確認フラグを立てる．〔コード: write/engine.py:48,523,612〕
2. `approval_groups` はタブ，指定されたグループ，名前付き範囲のID，ピボットテーブルの参照元，数式の依存関係を基に，一緒に承認する操作をまとめる．既存タブでグループを指定すると，同じタブというだけでは一律にまとめない．同じ変更案の確認中は式ごとに解析結果を保存し，選択を変えるたびに依存関係を照合する．動的参照や解析警告で依存先を特定できない場合は，その式を含む操作をタブや名前付き範囲の定義操作すべてとまとめる．`selected_plan` は元の操作順と識別子を保持する．〔コード: write/changes.py:1161–1243〕
3. `snapshot` はメタデータを読み，操作を変換し，削除の影響を調べる．変更対象と照合専用範囲の現状を取得し，`omit_unchanged` で内容が変わらない部分を除く．`checks` で指定した範囲は照合のみに使う．〔コード: write/changes.py:791,1027,1119〕
4. [approval.issue](../../packages/spsheet-write/src/spsheet_write/approval.py) が `ReviewTicket` を作る．`Approved` は承認元と追加の影響確認を持つ．削除の影響を人が追加確認したときも，同じチケットを使う．〔コード: write/approval.py:17–85〕
5. 変更を選ぶ画面で差分を確認できる．[ReviewSelection](../../packages/spsheet-write/src/spsheet_write/sheet_review.py) は，選択した操作の差分と承認対象に同じ取得結果を使う．選択を変えると直前の差分を取り消し，新しい取得が終わるまで適用を受け付けない．未選択の操作には変更案だけを表示する．〔コード: write/cli.py:323,389，write/sheet_review.py:85,101,107〕
6. `apply_once` は空の送信内容なら終了する．最新の取得結果から作り直したチケットを `validate` に渡し，通過した場合に承認時のバイト列を受け取る．差異は `selection_changed`，`observation_changed`，`payload_mismatch`，`approval_mismatch` に分類する．〔コード: write/sheet_review.py:29，write/approval.py:86〕
7. 送信結果は画面の更新前に一度だけ処理する．送信中に画面の処理が終了しても，送信の完了を待って結果を記録する．〔コード: write/cli.py:418，write/sheet_review.py:131〕

## 3. 送信と重複照合
<!-- section: write-dispatch -->

spsheet は変更案全体，今回選択した操作，追記する行の内容を別々に照合する．BR-017，BR-018 の実装を変更する際は次の単位を維持する．〔コード: write/engine.py:41,276,410〕

| 単位 | 識別に使うもの | 変更の影響 |
|---|---|---|
| 提案・選択 | `fingerprint` は既存タブの指定をIDに統一する．受付時に提案全体を，送信直前に選択した操作を照合する | タブの指定方法を変えても，結果が未確定の依頼を重複して受け付けないこと |
| 選択と試行 | 元の変更案の識別子，選択した操作のID，予約した試行 | 一部適用の `applied_ops` は元案の1始まりの番号 |
| 追記 | ブック，タブID，行順，値の型と内容 | 数値の1と1.0は同じ数値として扱い，真偽値・文字列と区別 |

`Session.before_send` が呼ぶ `Store.start_send` は，短い書き込みトランザクションの中で許可設定を再検査し，予約と `DISPATCHING` を確定する．その後に `send_batch` を呼ぶ．DBロックは外部シートをロックしない．〔コード: write/engine.py:276,510，write/sheet_review.py:15,29〕

| 観測した事象 | 記録・判断 | 出所 |
|---|---|---|
| 一括更新の応答確認 | `sent` が管理タブ情報と適用結果を更新 |〔コード: write/engine.py:353〕|
| 明示拒否 | `rejected` が未適用を記録し，該当する選択・追記予約を解放 |〔コード: write/engine.py:335〕|
| 結果判明後の記録失敗 | `mark_unrecorded` は適用済みと拒否を `effect` で区別 |〔コード: write/engine.py:372〕|
| 送信後のタイムアウト等 | `UNKNOWN`．手動再確認と適用済み追記の再入力はそれぞれ別経路 |〔コード: write/engine.py:523,575，tests/test_auto.py〕|

## 4. GASと回帰テスト
<!-- section: write-gas -->

spsheet の `GasPlan` は1～200件の編集を受け取る．`file, old, new` は置換，`file, new` は追加である．CRLFをLFへ統一し，残った単独CRを拒否する．`gas.process` は最終選択から候補のダイジェストを計算し，候補IDを発行する．配置予定と配置完了は別々に記録する．BR-019 を参照する．〔コード: write/gas.py:77,501,762,801，core/access.py:459〕

| 変更対象 | 回帰テストと照合点 |
|---|---|
| 選択・観測 | [test_observation.py](../../tests/test_observation.py) でタブ名とID指定の対応，部分選択，設定と並べ替えを照合 |
| 削除影響 | [test_changes.py](../../tests/test_changes.py) でピボットの変化と追加承認を確認 |
| 実行経路 | [test_on_demand.py](../../tests/test_on_demand.py) でオフライン保存，確認の必須化，送信回数を確認 |
| 応答喪失 | [test_write.py](../../tests/test_write.py) と [test_auto.py](../../tests/test_auto.py) でタイムアウト後と再確認時の挙動を確認 |
| GAS | [test_gas_change.py](../../tests/test_gas_change.py) で原本の変更，独立型の識別，配置不明を確認 |

〔コード: tests/test_observation.py，tests/test_changes.py，tests/test_on_demand.py，tests/test_write.py，tests/test_auto.py，tests/test_gas_change.py〕
