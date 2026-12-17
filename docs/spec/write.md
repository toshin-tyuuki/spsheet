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

spsheet の [cli.main](../../packages/spsheet-write/src/spsheet_write/cli.py) は `plan` で提案を検査して保存し，送信指定がある場合だけ `send` に進む．`--send-for-review` は確認を強制する．`review` は提案をオフラインで表示し，`apply` は確認付きで実行する．〔コード: write/cli.py:609,673〕

| 型 | 構成 | 入力検査・保存 |
|---|---|---|
| `ChangePlan` | `spreadsheet_id`，`purpose`，`tabs`，`changes`，任意の `checks` | 生成時に `compile_changes`．既存ファイルに上書きしない排他的作成 |
| `GasPlan` | `gas`，`purpose`，`edits`，`manifest` | 対象ラベル・相対名・置換または追加の形を検査．`with_base` で共有元と関連付ける |

`parse_plan` は2000000バイト以下の入力をUTF-8として読み，先頭のBOMを許容し，重複キーを拒否する．`plan_from_obj` は `edits` の有無で型を選ぶ．転送された提案もこの関数で復元する．〔コード: write/changes.py:438,505，write/gas.py:77,166，auto/server.py〕

## 2. 承認対象の確定
<!-- section: write-approval -->

spsheet の Sheets 経路では，提案上の操作と API のリクエストは別の単位である．複数操作の一部を適用した場合も，依頼者には元案での番号を返す．BR-011～BR-016 を参照する．〔コード: write/engine.py:632，write/changes.py:1161〕

1. `engine.process` が受付と試行を確保し，照合元の案件を検査する．`Store.decide` の入力は必要操作の集合と手動確認フラグである．照合条件を持つ案，既存タブの書式・入力規則・条件付き書式・並べ替え等は手動確認フラグを立てる．〔コード: write/engine.py:84,632,714〕
2. `approval_groups` はタブ，明示グループ，名前付き範囲ID，ピボット元，式の依存を結合する．既存タブに明示グループがある場合は同じタブだけで一律に結合しない．動的参照や解析警告で依存が不確かな式は定義操作全体と結合する．`selected_plan` は元の操作順と識別子を保持する．〔コード: write/changes.py:1161–1240〕
3. `snapshot` はメタデータを読み，操作を変換し，削除影響を検査する．変更対象と照合専用範囲を観測し，`omit_unchanged` で不変部分を除く．`checks` は観測のための入力である．〔コード: write/changes.py:791,1027,1119〕
4. [approval.issue](../../packages/spsheet-write/src/spsheet_write/approval.py) が `ReviewTicket` を作る．`Approved` は承認元と追加の影響確認を持つ．削除影響の追加確認は同じチケットへの人の判断に結び付く．〔コード: write/approval.py:17–85〕
5. `apply_once` は空の送信内容なら終了する．再観測から再構築したチケットを `validate` に渡し，通過した場合に承認時のバイト列を受け取る．差異は `selection_changed`，`observation_changed`，`payload_mismatch`，`approval_mismatch` に分類する．〔コード: write/cli.py:38，write/approval.py:86〕

## 3. 送信と重複照合
<!-- section: write-dispatch -->

spsheet は提案全体，今回の選択，追記の効果を別々に照合する．BR-017，BR-018 の実装を変更する際は次の単位を維持する．〔コード: write/engine.py:42,377,519〕

| 単位 | 識別に使うもの | 変更の影響 |
|---|---|---|
| 提案・選択 | `fingerprint` は既存タブ表記をIDに寄せる．旧キーは現在のタブ名とID別名から復元 | 表記変更で未確定の受付が消えたように見えないこと |
| 選択と試行 | 元案の参照，選択した操作ID，予約所有者 | 一部適用の `applied_ops` は元案の1始まりの番号 |
| 追記 | ブック，タブID，行順，値の型と内容 | 数値の1と1.0は同じ数値表現に寄せ，真偽値・文字列と区別 |

`Session.before_send` → `Store.start_send` が短い書込トランザクションで方針を再検査し，予約と `DISPATCHING` を確定する．その後に `send_batch` を呼ぶ．DBロックは外部シートをロックしない．〔コード: write/engine.py:377,619，write/cli.py:24,38〕

| 観測した事象 | 記録・判断 | 出所 |
|---|---|---|
| 一括更新の応答確認 | `sent` が管理タブ情報と適用結果を更新 |〔コード: write/engine.py:462〕|
| 明示拒否 | `rejected` が未適用を記録し，該当する選択・追記予約を解放 |〔コード: write/engine.py:443〕|
| 結果判明後の記録失敗 | `mark_unrecorded` は適用済みと拒否を `effect` で区別 |〔コード: write/engine.py:482〕|
| 送信後のタイムアウト等 | `UNKNOWN`．手動再確認と適用済み追記の再入力はそれぞれ別経路 |〔コード: write/engine.py:632,684，tests/test_auto.py〕|

## 4. GASと回帰テスト
<!-- section: write-gas -->

spsheet の `GasPlan` は1～200件の編集を受け取る．`file, old, new` は置換，`file, new` は追加である．CRLFをLFへ統一し，残った単独CRを拒否する．`gas.process` は最終選択から候補IDとダイジェストを作り，配置意図と配置完了を分ける．BR-019 を参照する．〔コード: write/gas.py:77,501,762,801，core/access.py:504〕

| 変更対象 | 回帰テストと照合点 |
|---|---|
| 選択・観測 | [test_observation.py](../../tests/test_observation.py) で対象別名，部分選択，設定と並べ替えを照合 |
| 削除影響 | [test_changes.py](../../tests/test_changes.py) でピボットの変化と追加承認を確認 |
| 実行経路 | [test_on_demand.py](../../tests/test_on_demand.py) でオフライン保存，確認強制，送信回数を確認 |
| 応答喪失 | [test_write.py](../../tests/test_write.py) と [test_auto.py](../../tests/test_auto.py) でタイムアウト後と再確認時の挙動を確認 |
| GAS | [test_gas_change.py](../../tests/test_gas_change.py) で原本の変更，独立型の識別，配置不明を確認 |

〔コード: tests/test_observation.py，tests/test_changes.py，tests/test_on_demand.py，tests/test_write.py，tests/test_auto.py，tests/test_gas_change.py〕
