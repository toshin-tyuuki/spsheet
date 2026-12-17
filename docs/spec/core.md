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
unit: core
---

# spsheet / core — 許可，履歴，接続，結果

[本編](SPEC.md)の「モジュール詳細」の分冊．出所の短縮パスは「ファイル・コンポーネント一覧」，BR番号は「業務ルールと権限」を参照する．

## 1. 呼び出しと排他
<!-- section: core-execution -->

spsheet の [access.run](../../packages/spsheet-core/src/spsheet_core/access.py) は，依頼の開始前に起きた失敗と，実行関数に制御を渡した後の失敗を区別する．〔コード: core/access.py:787〕

1. 保護状態を検査し，実行側の保存領域を準備する．管理画面以外は `exclusive` で排他を取る．開始前の競合は `busy` であり，処理に入ってからの例外とは区別する．
2. `runtime_database` が選ぶ履歴DBを `Store` で開く．書き込みでは派生クラスを注入する．コールバック終了時に接続を閉じる．
3. 実行開始後に例外が出た場合，確定済みの機械向け結果があれば保持する．確定できない場合は `unknown` を返す．例外の生の内容を公開理由に変換しない．〔コード: core/access.py:709,723,787，core/outcome.py〕

管理画面が排他外にあるため，処理開始時に取得した設定が処理終了まで有効とは限らない．[許可画面](../../packages/spsheet-core/src/spsheet_core/permissions.py)の編集と公開・送信を結ぶのが次の版管理である．〔コード: core/access.py:406,426，read/execution.py:555，write/engine.py:377〕

## 2. 設定の読み取りと更新
<!-- section: core-policy -->

spsheet はブック単位の版と全体の版を区別し，観測時刻と同じ組で評価する．BR-001～BR-003，BR-009，BR-017 に関係する．〔コード: core/access.py:61,406〕

| 要素 | 入力から出力への変換 | 変更時に維持する点 |
|---|---|---|
| `snapshot_policy` | ブック → `PolicySnapshot`．版，時刻，開示上限，自動開示，停止，規則，見出し範囲，追記先 | 別時点の規則と版を組み合わせない |
| `compare_update` | 表示時のスナップショット，変更フィールド，編集内容 → `PolicyUpdated`，`PolicyConflict`，`PolicyExpired` | 未編集項目を除外し，競合・期限切れ時は現状を返す |
| `access_scopes` | ブック情報・タブ情報と範囲指定 → ID，行，列境界 | 表示名と保存されたIDの対応を確認する |
| `projects` | 案件名・構成要素・提案パス → 検査済みのパス | 保存先の検査と公開時の実体再検査を区別する |

〔コード: core/access.py:406–461，core/access_scopes.py，core/projects.py，read/publication.py〕

## 3. 永続化と復旧
<!-- section: core-ledger -->

spsheet の `Store` は SQLite の `user_version` 0～5を受け付ける．開始時に `BEGIN IMMEDIATE` で移行を開始し，既存の版5にも予約・公開関連テーブルを補う．失敗時は接続を閉じて例外を返す．〔コード: core/access.py:118–151〕

| 記録 | 対応関係 | 復旧で区別する情報 |
|---|---|---|
| `jobs`，`attempts` | 受付済みの変更と個別試行．依頼参照・提案参照・試行IDは別 | 同一提案の再確認で新たな試行が生じる |
| `reservation_owners`，`append_reservations` | 選択内容や追記効果を所有試行に関連付ける | 一部適用時は元提案全体と選択部分の両方を追う |
| `publication_intents` | 案件識別子，種別，相対位置，ダイジェスト，判断根拠と状態 | 公開前の意図と公開確定を区別する |
| `gas_candidate_intents` | 試行，候補識別子，候補ダイジェスト，元世代 | 配置処理が中断した場合の照合材料 |
| `attempt_reasons`，`attempt_stages` | 試行と理由・処理段階 | 人向けの説明と機械向け結果を結ぶ |

〔コード: core/access.py:140,225,465,504,607，write/engine.py:106，read/publication.py〕

### 3.1 依頼者に返す情報

`Outcome.project` は内部の試行から公開用の項目を選ぶ．`request_ref` が依頼との対応を表し，内部の試行IDはこの投影に含めない．`phase=terminal` は応答が終了したことを表す．効果と記録の確定は `effect` と `history`，次の行動は `safe_next` で判断する．〔コード: core/outcome.py の Outcome.project〕

| 状況 | 投影の例 | 解釈 |
|---|---|---|
| 適用後の記録失敗 | `applied_unrecorded`，`applied`，`unverified` | 更新済み．履歴の照合が残る |
| 公開状態不明 | `publication_unknown`，`possibly_visible`，`unverified` | 公開済みの可能性を考慮する |
| 選択前に終了した変更提案 | `selected_count=0`，`unselected_count=0` | 全操作を人が除外したという意味にはならない |

〔コード: core/outcome.py の RESULTS，Outcome.project〕

## 4. 接続と回帰テスト
<!-- section: core-tests -->

spsheet の [Google接続](../../packages/spsheet-core/src/spsheet_core/google.py)では，読み取り用の `RetryingReader` が 429・500・502 の API エラーを初回後最大5回再試行する．待機は指数増加に乱数を加え，上限64秒．グリッドの分割は [read](read.md) 側で別に行う．書込側は予約前に認証更新を済ませ，自動更新による再送とリダイレクトを抑止する．BR-018 を参照．〔コード: core/google.py:17,83,112,179,197〕

| テスト | 変更後に確認する事象 |
|---|---|
| [test_access.py](../../tests/test_access.py) | 移行失敗のロールバック，処理開始後の例外分類 |
| [test_policy_snapshot.py](../../tests/test_policy_snapshot.py) | 版と設定の同時取得，未編集の期限切れ設定の保持 |
| [test_sheets_contract.py](../../tests/test_sheets_contract.py) | 応答不一致時の非成功，送信回数 |
| [test_typed_results.py](../../tests/test_typed_results.py) | 公開結果と機械応答の整合 |

〔コード: tests/test_access.py，tests/test_policy_snapshot.py，tests/test_sheets_contract.py，tests/test_typed_results.py〕
