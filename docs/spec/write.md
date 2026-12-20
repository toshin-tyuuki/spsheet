---
generated_by: system-spec-writer
system_id: spsheet
doc_type: spec
profile: system
mode: analysis
status: draft
created: 2026-12-17
updated: 2026-12-19
settings: ../../spec-settings.yaml
unit: write
---

# spsheet / write — 差分，承認，予約，適用

[本編](SPEC.md)の「モジュール詳細」の分冊．出所の短縮パスは「ファイル・コンポーネント一覧」，BR番号は「業務ルールと権限」を参照する．

## 1. 提案ファイルと実行経路
<!-- section: write-input -->

[cli.main](../../packages/spsheet-write/src/spsheet_write/cli.py) は `plan` で提案を検査して保存する．送信を指定した場合は続けて `send` を実行する．`--send-for-review` を指定すると，自動適用を許可した操作も人が確認する．`review` は提案をオフラインで表示し，`apply` は確認付きで実行する．`retry` は管理画面から `expected_ref` を伴って呼ばれ，`fingerprint` 一致を検査する．〔コード: write/cli.py:630,771〕

| 型 | 構成 | 入力検査・保存 |
|---|---|---|
| `ChangePlan` | `spreadsheet_id`，`purpose`，`tabs`，`changes`，任意の `checks` | 生成時に `compile_changes`．ファイルを新規作成し，同名のファイルがあれば停止 |
| `GasPlan` | `gas`，`purpose`，`edits`，`manifest` | 対象ラベル・相対名・置換または追加の形を検査．`with_base` で共有元と関連付ける |

`parse_plan` は2000000バイト以下の入力をUTF-8として読み，先頭のBOMを許容し，重複するキーを拒否する．`plan_from_obj` は `edits` の有無で型を選ぶ．転送された提案もこの関数で復元する．〔コード: write/changes.py:438,505，write/gas.py:77,166，auto/server.py〕

## 2. 承認対象の確定
<!-- section: write-approval -->

spsheet が Sheets に変更を送るとき，一つの操作が複数のAPIリクエストになる場合がある．操作の一部だけを適用したときは，元の変更案にある番号で結果を返す．BR-011～BR-014，BR-016 を参照する．〔コード: write/engine.py:523，write/changes.py:1161〕

1. `engine.process` は依頼を受け付けて試行を作り，照合元データが同じ案件のものか確認する．送信前に `Store.without_vetoed_groups` でスプレッドシート単位の却下記録（`write_vetoes`・`write_veto_members`．`blocked_groups` はメンバー照合を基本とし，メンバー情報を持たない行があり旧Sheets指紋と判定できる場合だけグループ指紋も照合する．読み取り却下のラベルとGAS編集のファイルラベルは旧指紋として扱わない）を照合し，全組が却下済みなら `vetoed` で受付停止，一部却下なら残りの組だけを処理して `denied_ops` に原案番号を返す．見送り済み提案の再送は継続許可があっても確認画面を開く．`Store.decide` は必要な許可の種類と人の確認が必要かを判定する．照合条件を含む提案や，既存タブの書式・入力規則・条件付き書式・並べ替え，`duplicate`・`visibility`・`tabColor` は人の確認が必要になる．`duplicate`・`add` は `position`（`first`/`last`/`before`/`after`）に対応し，`visibility`・`tabColor` は `ID_OPERATIONS` に含まれる．`formatting.compile_format` は `borders.scope` に `"cells"` / `"range"` のみを受け付ける（`null` 不可）．提案ごとに一度だけ準備する `_Prepared`（内容指紋 `_plan_stamp` で検証）には，数式解析・承認グループ・操作ごとの却下キー・グループ指紋・全体指紋をまとめ，受付時の却下除外（`without_vetoed_groups` が `_subset_plan` で検証済みグループから部分提案を作る），確認要否の判定と解析キャッシュの引き継ぎ，`retry`・重複判定，送信直前の再照合で再利用する．準備はDBトランザクションの外で行い，`claim`・`start_send` 等の `BEGIN IMMEDIATE` 内では許可・却下行・予約所有だけをSQLで読み直すため，確認中に増えた却下や許可変更も送信前に止める．`_plan_stamp` はブック・タブ・操作・照合条件から毎回計算するので，同じ提案を書き換えると準備を作り直す．BR-014，BR-022 を参照．〔コード: write/engine.py の _plan_stamp・_Prepared・_prepare・_subset_plan・Store.blocked_groups・without_vetoed_groups・start_send・process，write/changes.py，write/formatting.py:163〕
2. `approval_groups` はタブ，指定グループ，名前付き範囲ID，ピボットテーブルの参照元，数式の依存関係を調べ，まとめて承認する操作を決める．既存タブでグループを指定すると，同じタブというだけでは一律にまとめない．同じ変更案の確認中は式ごとに解析結果を保存し，選択を変えるたびに依存関係を照合する．動的参照や解析警告で依存先を特定できない場合は，その式を含む操作をタブや名前付き範囲の定義操作すべてとまとめる．`selected_plan` は元の操作順と識別子を保つ．〔コード: write/changes.py:1161–1243〕
   同じ変更案で作成するタブへの `write` に含まれる `null` と空文字列は削除権限を必要とせず，消去として警告しない．同じ変更に既存タブの消去などがあれば変更全体を初期選択から外す．`visibility`・`delete` の後に表示中タブが0枚になる変更と，生成した `requests` が2,000件または2,000,000バイトを超える一括送信（旧BR 015 仕様）は拒否する．`_CompileState` は提案の操作順にタブの寸法・名前・表示状態とブック総セル数を更新し，`_compile_request` がその状態で1操作ずつAPIリクエストを生成する．実メタがある経路では初期総セル数を全GRIDタブの行数×列数の合計とし，タブ追加・複製・行列の挿入と削除・タブ削除で増減させてブック全体のセル数上限（1,000万セル）を超えた時点で拒否する．列の挿入は18,278列を超えると拒否する．実メタがない経路ではブック総セル数と既存タブの幅が分からないためその検査は行わないが，新規タブの列数（1～18,278列）と行数×列数の上限はメタなしでも検査する．〔コード: write/changes.py の _CompileState・_compile_request・check_ordered_cell_budget・destructive・default_choices・review_rows・compile_changes・check_batch_budget，write/engine.py の classify〕
3. `snapshot` はメタデータと変更対象・照合範囲の現在値を取得し，操作をAPI形式に変換する．削除の影響も調べ，`omit_unchanged` で変更のない部分を除く．`checks` で指定した範囲は照合し，変更しない．生成したリクエストは `Batch.compiled` に操作番号で保存し，書式・入力規則・条件付き書式の変更前後表示（`observed_rows`）は再生成せずその結果を使う（保存されていない操作はその場で生成する）．バックアップ込みの上限検査に使う `check_ordered_cell_budget` はリクエストを生成せず，セルに影響する操作（タブ追加・複製・行列の挿入と削除・タブ削除）だけを渡された順に `_CompileState` で再生する．〔コード: write/changes.py の snapshot・compile_changes・Batch.compiled・observed_rows・check_ordered_cell_budget〕
4. [approval.issue](../../packages/spsheet-write/src/spsheet_write/approval.py) が `ReviewTicket` を作る．確認画面の「バックアップを追加」オプション（旧BR 025 仕様）を選ぶと，既に同タブの非表示 `_BACKUP_` 複製がある場合と `omit_unchanged` で値が変わらない書き込みだけのタブを除き，変更対象の既存タブごとに非表示の `_BACKUP_YYYYMMDD_HHMMSS_元タブ名` 複製を先頭へ付与して `ticket.backup_stamp`・`ticket.backups` に固定する．候補名は `_BACKUP_YYYYMMDD_HHMMSS_元タブ名` を100文字に切り詰めて末尾の空白を除き，大文字と小文字の違いを含めて衝突する場合は末尾を切り詰めて `_2` などの連番を付ける．衝突候補は実在タブ名，選択した提案のタブと新規タブの割当，元提案の全操作の対象名と改名先タイトル（未選択グループの新規タブ名と改名先を含む），および既に付けた他のバックアップ名である．バックアップ複製を先頭に置いた `copies + plan.changes` の送信順で `check_ordered_cell_budget` を再生し（タブIDの割当は本体と共通にする），ブック全体のセル数上限を確認する．バックアップと本体のリクエストを合わせた一括送信量も `check_batch_budget` で確認する．追加バックアップは常に人の確認を必須とし，`create` が禁止の場合は画面で無効化し送信前にも `forbidden` で拒否する．`Approved` は承認元と追加の影響確認を持つ．削除の影響を人が追加確認したときも，同じチケットを使う．〔コード: write/approval.py:47-119，write/changes.py の omit_unchanged，write/engine.py:488，write/cli.py〕
5. 変更を選ぶ画面で差分と変更ごとの却下・申し送りを確認できる．書式変更はセルごとに変わる項目を変更前後で示す．[ReviewSelection](../../packages/spsheet-write/src/spsheet_write/sheet_review.py) は，選択した操作の差分と承認対象に同じ取得結果を使う．選択を変えると直前の差分を取り消し，新しい差分を取得するまで適用できない．未選択の操作には変更案だけを表示する．申し送り先は詳細と同じ原案の操作番号を使い，選択やタブ名の更新で変えない．プレビューでは申し送りを受け付けない．〔コード: write/cli.py，write/formatting.py，write/sheet_review.py:85,101,107〕
6. `apply_once` は空の送信内容なら終了する．最新の取得結果から作り直したチケットを `validate` に渡し，通過した場合に承認時のバイト列を受け取る．差異は `selection_changed`，`observation_changed`，`payload_mismatch`，`approval_mismatch` に分類する．〔コード: write/sheet_review.py:29，write/approval.py:86〕
7. 送信結果は画面の更新前に一度だけ処理する．送信中に画面の処理が終了しても，送信の完了を待って結果を記録する．〔コード: write/cli.py:418，write/sheet_review.py:131〕

## 3. 送信と重複照合
<!-- section: write-dispatch -->

spsheet は変更案全体，今回選択した操作，追記する行の内容を別々に照合する．BR-017，BR-018 の実装を変更する際は次の単位を維持する．〔コード: write/engine.py:41,276,410〕

| 単位 | 識別に使うもの | 変更の影響 |
|---|---|---|
| 提案・選択 | `fingerprint` は既存タブの指定をIDに統一する．受付時に提案全体を，送信直前に選択した操作を照合する | タブの指定方法を変えても，結果が不明な依頼を重複して受け付けないこと |
| 選択と試行 | 元の変更案の識別子，選択した操作のID，予約した試行 | 一部適用の `applied_ops` は元案の1始まりの番号 |
| 追記 | ブック，タブID，タブ内の行順，値の型と内容 | タブの指定順は無視する．数値の1と1.0は同じ数値として扱い，真偽値・文字列と区別 |

旧版で複数タブに追記した可能性があるブックでは，複数タブへの追記を人が確認する．旧試行の結果が不明なら送信しない．[履歴の判定条件](../developer/integration-db.md)を参照する．

`Session.before_send` は `Store.start_send` を呼び，書き込みトランザクション内で許可を再検査して予約と `DISPATCHING` を記録する．その後に `send_batch` が変更を送信する．このDBロックはGoogle Sheets側の編集を止めない．〔コード: write/engine.py:276,510，write/sheet_review.py:15,29〕

| 観測した事象 | 記録・判断 | 出所 |
|---|---|---|
| 一括更新の応答確認 | `sent` が管理タブ情報（`addSheet` を追加，`deleteSheet` と `title` 改名時に削除．`duplicateSheet` は既存タブの写しのため非登録）と適用結果を更新 |〔コード: write/engine.py:555-572〕|
| 明示拒否 | `rejected` が未適用を記録し，該当する選択・追記予約を解放 |〔コード: write/engine.py:335〕|
| 結果が判明した後に記録に失敗 | `mark_unrecorded` は適用済みと拒否を `effect` で区別 |〔コード: write/engine.py:574-588〕|
| 人の照合記録 | `resolve_write` が排他・`BEGIN IMMEDIATE` 下で `attempts`・`jobs`・予約（未適用時は部分予約を含む）を原子的に更新．`未適用を確認` は再確認可能 |〔コード: write/engine.py:321,440-473，auto/cli.py:160〕|
| 送信後のタイムアウト等 | `UNKNOWN`．成否が分かるまで再送しない．人による変更案の再確認と，適用済みの追記を再び入力する操作は別の手順を使う |〔コード: write/engine.py:523,575，tests/test_auto.py〕|

## 4. GASと回帰テスト
<!-- section: write-gas -->

`GasPlan` は1～200件の編集を受け付け，保存時にも2,000,000バイト上限（`LIMIT`）を検査する．`file, old, new` は置換，`file, new` は追加である．CRLFをLFへ統一し，残った単独CRを拒否する．編集単位の却下（`write_vetoes`：バインド型はスプレッドシートID，独立型は `gas-standalone:<source-id>`．`on_reject` のDB例外時は確認画面を閉じない）を画面表示時と候補意図のトランザクション内で再照合し，`denied_ops` に原案番号を返す．`gas.process` は最終選択から候補のダイジェストを計算し，候補IDを発行する．配置予定（`create_gas_candidate_intent`）と確定rename（`export_candidate` 内で `gas_edit == "禁止"` を再検査し `on_placed` を呼ぶ）は2つの `BEGIN IMMEDIATE` に分かれ，出力後は確認画面からファイルごとに候補コードをコピーできる．却下後に未出力で閉じた試行は，全却下なら `"却下"`，一部却下（応答 `mixed`）なら `"一部却下"`・`DECLINED`（`reason="vetoed"`）で記録し，`exported`/`unknown` 時は `close_attempt` の戻り値を確認する．`gas.process` は受理前に仮名を `create=False` で読み，共有元フォルダを `existing_folder` で，共有元IDを `gas_source_id(..., register=False)` で読み取り専用に解決してから試行を予約する．未共有の共有元は `gas_release_mismatch` で拒否し，登録領域も候補も作らない．`Change` も共有元が渡されない場合は同じ解決を行い，解決済みの識別子を候補出力まで保持する．候補の生成と出力では `gas_project_id(..., create=False)` と `private_root(..., create=False)` を使い，登録を作らない（候補フォルダ自体は `0o700` で作成する）．BR-019，BR-022 を参照する．〔コード: write/gas.py の GasPlan・export_candidate・reject_selected・process，write/engine.py の Store.gas_vetoes・_retry_history，core/access.py の create_gas_candidate_intent〕

| 変更対象 | 回帰テストと照合点 |
|---|---|
| 選択・観測・書式 | [test_observation.py](../../tests/test_observation.py) と [test_formatting_and_diagnostics.py](../../tests/test_formatting_and_diagnostics.py) でタブ名とID指定の対応，部分選択，書式の変更前後表示，設定と並べ替えを照合 |
| 削除影響 | [test_changes.py](../../tests/test_changes.py) でピボットの変化と追加承認を確認 |
| 実行経路 | [test_on_demand.py](../../tests/test_on_demand.py) でオフライン保存，確認の必須化，送信回数を確認 |
| 応答喪失・却下 | [test_write.py](../../tests/test_write.py) と [test_auto.py](../../tests/test_auto.py) でタイムアウト後，却下の維持・解除，再確認時の挙動を確認 |
| コンパイルと上限，バックアップ名 | [test_sheets_write_audit.py](../../tests/test_sheets_write_audit.py) で列18,278列とブック総セル1,000万セルの操作順検査，バックアップ込みの連結検査，名前の100文字切り詰めと連番，`Batch.compiled` の再利用と要約のコンパイル回数を確認 |
| GAS | [test_gas_change.py](../../tests/test_gas_change.py) と [test_candidate_view.py](../../tests/test_candidate_view.py) で原本の変更，独立型の識別，編集却下，候補コピー，配置不明を確認し，未登録の共有元では登録を作らずに拒否することも確認する．読み取り専用参照そのものは [test_gas.py](../../tests/test_gas.py) で確認する |

〔コード: tests/test_observation.py，tests/test_formatting_and_diagnostics.py，tests/test_changes.py，tests/test_on_demand.py，tests/test_write.py，tests/test_auto.py，tests/test_sheets_write_audit.py，tests/test_gas_change.py，tests/test_candidate_view.py，tests/test_gas.py〕
