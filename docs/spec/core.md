---
generated_by: system-spec-writer
system_id: spsheet
doc_type: spec
profile: system
mode: analysis
status: draft
created: 2026-12-17
updated: 2026-12-22
settings: ../../spec-settings.yaml
unit: core
---

# spsheet / core — 許可，履歴，接続，結果，実行前保護

[本編](SPEC.md)の「モジュール詳細」の分冊．出所の短縮パスは「ファイル・コンポーネント一覧」，BR番号は「業務ルールと権限」を参照する．

## 1. 呼び出しと排他
<!-- section: core-execution -->

[access.run](../../packages/spsheet-core/src/spsheet_core/access.py) は，実行関数を呼び出す前の失敗と，呼び出した後の失敗を区別する．〔コード: core/access.py〕

1. 保護状態を検査して実行側の保存領域を準備する．管理画面以外は `exclusive` で実行ロックを取得する．開始前にロックが競合した場合は `busy` を返す．実行開始後の例外とは区別する．
2. `runtime_database` が指定する履歴DBを `Store` で開く．書き込みでは派生クラスを使う．処理の終了時にDB接続を閉じる．
3. 実行開始後に例外が出た場合，機械可読形式の結果がすでに確定していれば，その結果を保持する．確定できない場合は `unknown` を返す．依頼者に返す理由には例外メッセージの原文を含めない．〔コード: core/access.py，core/outcome.py〕

管理画面は実行ロックを取得しない．依頼の処理中でも許可設定を変更できるため，公開や送信の直前に設定の版を確認する．〔コード: core/access.py，read/execution.py，write/engine.py〕

許可設定は[許可画面](../../packages/spsheet-core/src/spsheet_core/permissions.py)で編集する．

## 2. 設定の読み取りと更新
<!-- section: core-policy -->

ブック別と全体の設定を同じ時点で読み取り，有効な許可を判定する．期限の選択肢は1日・7日・30日（1日＝86,400秒）と無期限（`expires=0`）で，`expires` が0以外かつ現在のUNIX時刻（秒）以下なら確認へ戻す．BR-001～BR-003，BR-009，BR-017 に関係する．〔コード: core/access.py，core/permissions.py〕

| 要素 | 入力から出力への変換 | 変更時に維持する点 |
|---|---|---|
| `snapshot_policy` | ブック → `PolicySnapshot`．版，時刻，実効の自動承認する内容，自動承認の選好，停止，規則，指定行範囲，追記先 | 別時点の規則と版を組み合わせない．選好の明示行を同じ時点で読み，実効値を組み合わせる |
| `compare_update` | 表示時のスナップショット，供給された変更値だけ（`rules`／`headers`／`append_ids`／`auto_disclosure`）→ `PolicyUpdated`，`PolicyConflict`，`PolicyExpired` | 供給されなかった項目は未変更のまま残し，空の `headers`／`append_ids` は全解除として扱う．競合・期限切れ時は現状を返す．編集画面の下書きはこのスナップショット（`base`）と変更値だけを渡す |
| `access_scopes` | ブック情報・タブ情報と範囲指定 → ID，行，列境界 | 表示名と保存されたIDの対応を確認する |
| `projects` | 案件名・パスの各要素・提案ファイルのパス → 検査済みのパス | Linuxで案件を新規作成するときは保存先の `PC_NAME_MAX` と案件名のバイト数を照合する．案件・配置先のリンクを拒否し，配置時に同じディレクトリを指すか再確認する |

〔コード: core/access.py，core/access_scopes.py，core/projects.py，read/publication.py〕

実効の自動承認する内容（`auto`）は選好（`auto_preference`）そのものである．自動承認する内容は，「構造と数式の取得」の行で「許可」を選んだときだけその下に入れ子で表示・編集でき，それ以外では変更として扱わない．登録行を自動で取得するときは専用のタブ名設定を持たず，構造の取得が実効で「許可」かつ `auto` が「シート名や文字も共有する」のときだけ本名を渡し，それ以外では仮名にする．旧形式の記録は `scripts/migrate_history.py` が旧実効値を自動承認の明示値へ固定し，旧「渡せる範囲の上限」の表と登録行専用のタブ名設定を捨てる．〔コード: core/access.py の _auto_disclosure・Store.update・compare_update，core/permissions.py の PermissionEditor._changed_settings〕

`PermissionEditor` を保存先なし（`store=None`）で開く場合は，読み込み時点の表示モード（期限切れと常時確認を反映した `_loaded_modes`）を `_rule_modes` に固定する．画面を開いている間に許可の期限が来ても基準は変えず，未変更判定と保存時の変更集合にも固定値を使うため，期限切れだけでは未変更の許可を延長しない．保存先がある場合は `snapshot_policy` の版を基準に `compare_update` で競合と期限切れを判定する．固定少数の選択（`auto_disclosure_control`，自動承認できる操作の `rule_{action}`，`duration`，範囲設定の `scope_input_mode`）は共通の `review_style.ensure_segmented_style` / `segmented_choice`（`Seg.TRadiobutton`）で常時表示し，選択中は背景と文字色の反転（無効かつ選択中も高コントラストの `#54736c` 背景＋白文字）で枠線の色だけに頼らず判別できるようにする．自動承認できない操作（`access.ALWAYS_REVIEWED`）の `rule_{action}` は「禁止する」の単一チェックボックス（オフ時は「毎回確認」，オン時は「受け付けない」を行内表示）とし，保存値（`"確認"`／`"禁止"`）と保存経路は変えない．動的なタブ一覧 `scope_tab` のみコンボボックスを維持する．有効期限の行には `duration_short_hint` の短い1行要約だけを表示し，詳細な結果文（`duration_hint_text`）は `review_style.tooltip` へ置く．`edit_scopes_dialog` は行範囲の入力に，既定の「A1形式」（`access_scopes.parse_header_range`）と「数値で指定」（`parse_numeric_header_range`：行・開始列・省略可能な終了列の1始まり半角整数）の両方を持ち，`resolve_header_scope_input` と `header_scope_interpretation` でタブの大きさ検査と解釈結果の即時表示を行う．継続的な開示範囲の誤登録を防ぐため，`scope_add_ready(resolved, confirmed_target)` により当該範囲で「解釈を確認した」（`scope_confirm`）にチェックを入れない限り「行範囲を追加」（`scope_add`）を無効かつ実行不可にし，タブや入力を変えると確認状態を解除する．`edit_scopes_dialog` と `permissions` モーダルダイアログでは `scope_dialog_unsaved_items`（数値入力欄も判定対象） / `permissions_dialog_unsaved_items` と `task_shell.unsaved_items`，`confirm_discard`，`modal_child_open` を使い，`Esc`・×・キャンセルで失われる変更や入力があれば確認を1回だけ出す（既定はキャンセル，キャンセル時は入力と選択を保持，「下書きに反映」や保存確定後は出さない，モーダル子表示中の `Esc` は子に譲る）．全選択・複数選択・取り消し・やり直しはTkの仮想イベントを優先し，足りないキーをウィジェット単位で補う．検索などの独自操作も含め，キー割り当てと表示は `review_style._shortcuts` を共用する．補助説明は `review_style.tooltip` に集約し，タブ名の連動や「下書きに反映」の未反映状態など判断に必要な情報だけ常時短く表示する．〔コード: core/review_style.py の ensure_segmented_style・segmented_choice・tooltip，core/permissions.py の duration_short_hint・duration_hint_text・parse_numeric_header_range・resolve_header_scope_input・header_scope_interpretation・scope_add_ready・_shown_mode・_loaded_modes・scope_dialog_unsaved_items・permissions_dialog_unsaved_items・edit_scopes_dialog・permissions・PermissionEditor〕

`projects.direct` は検査対象のシンボリックリンクとジャンクションを拒否する．`projects.component` は非文字列も拒否する．`_private_file` は非メモリの履歴DB，`errors.log`，`execution.lock` について同じリンク検査に加え，既存ハードリンクも拒否する．`exclusive` は拡張エラーコードを含めて `exc.sqlite_errorcode & 0xFF` を `SQLITE_BUSY`・`SQLITE_LOCKED` と照合する．`access.run` は保存領域の作成前後に検査する．`projects.write_new` は同じフォルダの一時ファイルへ書いて `fsync` してから公開し，既存の同名ファイルを上書きしない（Windowsは `rename` の失敗，POSIXは `link` の失敗で止まる）．仮名生成情報の移出はデータを生成してからこの経路で `0o600` を指定して公開する．〔コード: core/projects.py，97-116，core/access.py，auto/dashboard_data.py の save_project_pseudonyms〕

## 3. 永続化と復旧
<!-- section: core-ledger -->

`Store`（`access.Store` を基底とし，書き込み側はその派生クラスを使う）は接続時に `PRAGMA foreign_keys = ON` を有効化（`attempts(attempt_id)` への `REFERENCES` を宣言する `gas_candidate_intents`，`append_attempts`，`new_append_authorizations`，`publication_intents`，`attempt_reasons`，`attempt_stages`，`write_attempt_pre_values`，`attempt_proposals`，`write_attempt_undo_snapshots` の9テーブルに適用）し，空のDBを `BEGIN IMMEDIATE` で初期化して SQLite の `user_version` を8に設定する．補助表（`write_vetoes`・`write_veto_labels`・`write_veto_members`・`retry_attempts`・`write_attempt_pre_values`・`attempt_proposals`・`write_attempt_undo_snapshots`・`write_undo_links`）の定義は `AUXILIARY_DDL` にあり，新規DBではスキーマの一部として作成する．既存のv8 DBを開く場合は `_ensure_auxiliary_tables()` が欠落した補助表だけを追加し，既存の行は保つ．版が8でなく空DBでもない場合は変更せずに拒否し（理由は `history_version`．保存先を開けない・書き込めない場合は `history_access`，その他のSQLiteの失敗は `history_db`），初期化に失敗した場合は接続を閉じて例外を返す．却下の記録・一覧・解除も基底クラスが持つ．`reject_read` は，同じ取得の「許可」があれば同じトランザクションで「確認」に戻し，許可の版を進める（`reject_read`・`read_vetoed`・`list_vetoes`・`veto_labels`・`restore_veto`．`restore_veto` はラベル・メンバー・本体の行を1トランザクションで削除し，削除できたかを返す）．`find_attempt` は同一秒の試行を安定して選ぶため `ORDER BY created DESC, attempt_id DESC` とする．移行は一度限りのスクリプト（`scripts/migrate_history.py`）で行う．v5・v6・v7・v8のどの版からでも現行形式へ一度の実行で移し，排他ロック下で両DB（履歴とGAS登録記録）のバックアップを取ってから変換する．v5は現行スキーマの雛形（`access.Store(":memory:")`）から再構築し，旧実効の開示値は明示値へ固定する．補助表がないv6 DBでは，次に `Store` で開いたときに欠落分が追加される．移行済みを示す標識（`settings` の `compat_migrated_v1`）のない旧形式のv7 DBは，開く前に移行を促して拒否する．移行スクリプトは旧絶対パス鍵のセル共有記録（`releases`・`pending_cells`）も案件IDと案件からの相対位置へ読み替える．送信直前に観測した書き込み対象セルの値は結果不明の照合専用に `write_attempt_pre_values` へ試行ごとに保存する（`record_pre_send_values`／`pre_send_values`／`delete_pre_send_values`）．結果が確定した試行では削除し，未解決の行も90日で期限切れにする．〔コード: core/access.py，scripts/migrate_history.py〕

| 記録 | 対応関係 | 確認する記録 |
|---|---|---|
| `jobs`，`attempts` | 受付済みの変更と個々の試行．依頼，変更案，試行の識別子 | 再確認のたびに新しい試行を作る |
| `reservation_owners`，`append_reservations` | 選択した操作や追記内容を，予約した試行に紐づける | 一部だけ適用した場合は元の変更案と選択した操作の両方を確認する |
| `write_vetoes`，`write_veto_members`，`write_veto_labels` | 却下したSheetsの変更と各変更に含まれる操作，GASの編集，読み取り却下（`read:structure`，`read:gas`），管理画面に出す却下内容の要約（補助表のDDLは版付きスキーマに含まれ，`access.Store._ensure_auxiliary_tables()` が接続時に欠落分を作成） | 管理画面から解除するまで再依頼を止める．要約は人の画面だけに表示．v6→v7移行でも保持 |
| `retry_attempts` | 再試行の試行と元の提案指紋の対応 | v6→v7移行スクリプトでは作らず，次に `Store` で開いたときに欠落分として追加する |
| `write_attempt_pre_values` | 試行ごとの送信前 `userEnteredValue`（結果不明の照合専用） | 確定時に削除し，未解決行は90日で期限切れにする．期限切れの行は，履歴DBを開いたときと読み取ったときに削除する．v7→v8移行では空で追加する |
| `write_undo_links` | 元の試行ID，取り消しの試行ID，記録時刻 | 復元用のセル値は含まない．結果が未確定の取り消しが使う復元用データを，自動の削除から除くためにも参照する．〔コード: core/access.py の UNRESOLVED_UNDO_PRIORS，write/engine.py の record_undo_link〕 |
| `write_attempt_undo_snapshots` | 変更前の入力値・数式・メモ，セル位置と適用後の照合用要約（平文） | 試行IDとブックを照合し，適用済みの試行だけを参照できる．1試行5,000セル・1 MiB，全体20 MiBまで．超過時は古い順に削除する．7日で失効し，接続時と記録時に削除する．参照は読み取りだけで行い，期限切れの行を返さない．未適用確定，取り消し成功，個別削除でも消去する．結果が未確定の取り消しが使う間は，期限と上限では消去しない（個別削除はできる） |
| `attempt_proposals` | 変更の試行と，送った提案ファイルの案件名・`changes/` 内のファイル名（案件の `changes/` にある提案を送ったときだけ．受信プロセス経由でも送信側から受け取る） | 管理画面の再確認と照合はこのファイルだけを読み，提案指紋が一致する場合に使う．記録がない・ファイルが動いた・書き換えられた場合は探索せず人がファイルを選ぶ．履歴DBの版は変えず，`Store` で開いたときに欠落分として追加する |
| `publication_intents` | 案件識別子，種別，相対位置，ダイジェスト，判断根拠と状態 | 配置予定の記録と配置完了の記録を区別する |
| `gas_candidate_intents` | 試行，候補識別子，候補ダイジェスト，元にした共有した版 | 配置処理が中断した場合の照合材料 |
| `attempt_reasons`，`attempt_stages` | 試行と理由・処理段階 | 画面の説明と機械可読形式の結果を結ぶ |

〔コード: core/access.py，write/engine.py，read/publication.py〕

管理画面の一覧表示は `management_reads` の読取モデルで一括取得する．`overview` はブック一覧（`books`・`jobs`・`rules`・`headers`・`appends`・`managed`・`attempts` の和集合とタイトル），全規則，自動選好，一時停止の4クエリでブックごとの表示用要約（`PolicySnapshot`）を作る．要約の実効自動値は選好そのものである．この要約は表示専用で版は0であり，`compare_update` の期待版として使わない．編集画面の基準は要約ではなく `snapshot_policy` の実スナップショットを使う．`vetoed_attempt_ids` は理由が `vetoed` の試行IDを1クエリで集め，履歴の表示で行ごとに引かない．履歴の部分一致検索は，却下を `attempt_reasons` への `EXISTS` で判定し，タイトルは `books` との結合でSQL側で絞り込む．〔コード: core/management_reads.py，auto/dashboard_data.py の search_history，auto/cli.py の refresh_lists_only・refresh〕

### 3.1 依頼者に返す情報

`Outcome.project` は内部の試行記録から依頼者に返す項目（`spsheet.result/7`）を選ぶ．`json_requested` は `--` より前の `--result-format=json` または連続する `--result-format json` のみに反応する．応答には依頼照合番号 `request_ref` を含める．内部の試行IDは返さない．`phase=terminal` は応答の終了を表す．変更や公開の結果は `effect`，履歴の確定状況は `history`，次の対応は `safe_next` で確認する．読み取りで共有しなかったセルの位置は `denied_cells` と `skipped_cells`，書き込みで却下した操作は，一緒に承認する単位に含まれる操作の原案番号をすべて `denied_ops` として返す．確認画面の任意の「AIへのメッセージ」（旧BR 023 仕様，コード・JSONの `feedback`）は [feedback.py](../../packages/spsheet-core/src/spsheet_core/feedback.py) で検証する（1件につき1行で500文字以内，合計4,000文字以内，`target` は全体 `0` または1始まりの個別番号．Sheets変更では組にかかわらず操作単位）．宛先選択は2件のとき `review_style.segmented_choice` の切替ボタンで表示し，3件以上はコンボボックスを維持する．`outcome.run_json` でも `notes.validate` を通し，共有・承認・見送り・却下を明示した同一 `request_ref` の `feedback` だけで返して履歴DBには保存しない（`Esc`/×は破棄確認のみ）．処理は確定した `Outcome` を直接返し，整数の終了コードへの変換はCLIの出口（`run_json`，各 `main`，受信側の応答組立て）だけで行う．確定後の表示失敗は実行経路の内部で記録して確定結果を保持する（書き込みの結果表示，読み取りの共有結果表示）．確定前に例外・`KeyboardInterrupt` が出た場合は `stage="execute"` で記録して `unknown` を返し，確定前の `SystemExit` は終了コードから結果を決める．AIへのメッセージが不正で `validate` に失敗した場合も結果と終了コードは変えず，`feedback` だけを除いて記録する．投影は1回だけ作り，`invalid` 時のヒント表示とJSON出力で同じ内容を使う．受信プロセスに依頼を送る側（`receiver.submit`）も，受け取った `feedback` が不正か操作数を超える対象を指す場合は `stage="reconcile"` で記録して除き，結果自体は保持する．〔コード: core/outcome.py の Outcome.project・json_requested・run_json，core/feedback.py，core/receiver.py の submit〕

| 状況 | 応答の例 | 解釈 |
|---|---|---|
| 適用後の記録失敗 | `applied_unrecorded`，`applied`，`unverified` | 更新済み．履歴の照合が残る |
| 配置の結果不明 | `publication_unknown`，`possibly_visible`，`unverified` | 配置済みの可能性を考慮する |
| 選択前に終了した変更提案 | `selected_count=0`，`unselected_count=0` | 全操作を人が除外したという意味にはならない |

〔コード: core/outcome.py の RESULTS，Outcome.project〕

## 4. 接続と回帰テスト
<!-- section: core-tests -->

[Google接続](../../packages/spsheet-core/src/spsheet_core/google.py)では，`reader()` と `writer()` は常にサービスアカウントを使う．`signed_in_reader()` は，人が棚卸しで保存したログイン（`inventory_sign_in()`．`spreadsheets.readonly` がなければ使わない）を読み取り権限だけで使い，[read](read.md) の依頼処理が人の承認後にだけ呼ぶ．HTTPの応答がない認証の失敗は，通信の失敗（`google.auth` の `TransportError`）なら `connection`，それ以外の `GoogleAuthError`（ログインの期限切れなど）なら `google_auth` に分類する（`outcome.reason_for`）．読み取り用の `RetryingReader` は，`exc.response.status_code`（取得できない場合のみ `exc.code`）で429・500・502のAPIエラーを判定し，初回の後に最大5回再試行する．待機は指数増加に乱数を加え，上限64秒．`_matches_batch_reply` は `duplicateSheet` のID・名前一致も検証し，条件付き書式の更新では `body.get("index")` を使う．書き込み側で未適用と断定する `APIError` は HTTP 400・401・403・404・429 のみとする．グリッドの分割は [read](read.md) 側で別に行う．書き込み側は予約前に認証更新を済ませ，自動更新による再送とリダイレクトを抑止する．BR-018 を参照．gspread は読み込みに時間がかかるため，接続するときだけ `google_client.py` から読み込む．〔コード: core/google.py，core/google_client.py，core/outcome.py〕

| テスト | 変更後に確認する事象 |
|---|---|
| [test_access.py](../../tests/test_access.py) | 旧DBの保全と初期化失敗時のロールバック，補助表が欠落した既存v7 DBへの追加と行の保持，`restore_veto` による却下解除，処理開始後の例外分類，保存先のリンク・ハードリンク拒否，旧形式DBの拒否（旧上限表と登録行タブ名行を含む），明示していない自動値が保存で変わらないこと |
| [test_guard.py](../../tests/test_guard.py) | 合成イベントの構文解析，通常・開発モードの保護判定，拒否時に入力本文を出さないこと |
| [test_inventory.py](../../tests/test_inventory.py) | Drive列挙がメタデータに限ること，親IDと実行状況の照合，内容を取得しないこと，並列取得の結果が順次取得と一致すること，更新された対象だけの再取得，中断時の保存と再開，既存ファイルへの保存拒否 |
| [test_inventory_folder.py](../../tests/test_inventory_folder.py) | フォルダの階層を記録し配下だけを読むこと，親を確認できないGASを読まないこと，本文がある場合だけ再利用すること，共有時に認証情報を伏せ，禁止されたファイルを除くこと，承認がない場合と確認中に許可が変わった場合に共有しないこと，フォルダIDの検査 |
| [test_inventory_results.py](../../tests/test_inventory_results.py) | 結果の一覧・要約・検索が対象範囲だけを表示すること，非公開フォルダ外と旧形式の結果を拒否すること，名前に含まれる制御文字の置き換え |
| [test_inventory_headings.py](../../tests/test_inventory_headings.py) | 見出しと判断できないタブの値を保存しないこと，見出しの行からデータらしい値を除くこと |
| [test_inventory_diagram.py](../../tests/test_inventory_diagram.py) | 相関図の矢印がデータの流れに従うこと，未解決の関係を残すこと，名前で図や文書の構造を変えられないこと，追跡した範囲だけを描くこと，指定に応じて名前とIDを残さず伏せること，既存ファイルを上書きしないこと |
| [test_migrate_history.py](../../tests/test_migrate_history.py) | v5・v6・移行前のv7からの移行での設定・履歴・却下記録の保持とバックアップ，補助表がないv6 DBの移行後に `Store` で開いて欠落表を追加すること，旧実効値の固定と再実行の安全性 |
| [test_policy_snapshot.py](../../tests/test_policy_snapshot.py) | 版と設定の同時取得，未編集の期限切れ設定の保持，明示的な自動「シート名や文字も共有する」がスナップショットと一覧要約で有効なこと，競合・期限切れでも次の実効値が保たれること，禁止では自動値があっても取得しないこと |
| [test_sheets_contract.py](../../tests/test_sheets_contract.py) | 応答不一致時の非成功，送信回数 |
| [test_typed_results.py](../../tests/test_typed_results.py) | 公開結果・見送り/却下位置・AIへのメッセージと機械応答の整合，確定後の例外・`SystemExit`・不正なAIへのメッセージで結果を保持すること |
| [test_policy_ui.py](../../tests/test_policy_ui.py) | 保存先なしの表示で期限切れを「確認」とし，開いている間に期限が来ても基準を固定して未変更の許可を延長しないこと，自動承認する内容は構造取得が「許可」のときだけ編集できること，登録行のタブ名は専用設定を持たず構造の自動承認に従うこと（範囲画面は現在の実効値を1行で示す），範囲の数値入力・A1入力の解釈と境界検査，確認前の追加抑止と条件変更時の確認解除，`scope_dialog` と `permissions_dialog` の未保存判定（数値入力欄を含む）および `Esc`・子画面・下書き反映・保存後の破棄確認抑止 |
| [test_manage.py](../../tests/test_manage.py) | `management_reads.overview` の4クエリの一括取得と表示要約の一致，履歴検索での却下理由の一括取得 |

〔コード: tests/test_access.py，tests/test_guard.py，tests/test_inventory.py，tests/test_inventory_diagram.py，tests/test_inventory_folder.py，tests/test_inventory_headings.py，tests/test_inventory_results.py，tests/test_migrate_history.py，tests/test_policy_snapshot.py，tests/test_policy_ui.py，tests/test_sheets_contract.py，tests/test_typed_results.py，tests/test_manage.py〕

BR-029の復元用データは，記録時刻から7日を経過した時点で失効する（結果が未確定の取り消しが使うものを除く）．参照時は失効した行を無視するだけで，削除しない．履歴を表示する画面が，ほかの書き込みの終了を待たずに済む．合成DBで期限の直前・期限ちょうど・直後，UTF-8での容量上限，呼び出し側のロールバックを検証する．〔コード: core/access.py の undo_snapshot，tests/test_access.py〕

## 5. AI操作の実行前保護
<!-- section: core-guard -->

`guard.main` は標準入力のツールイベントを `read_event` で共通操作へ変換し，`decide` が保護方針を判定する．Codex・Claude Code形式（Muse CodeとOpenCodeのプラグインも使う）とAntigravity形式を扱い，Bash・zshはTree-sitter（Unix系でシェル未指定なら[両方の判定を統合](../developer/hooks.md)），fishは `guard_syntax.fish`（展開のない構文に限定），PowerShellは `pwsh` の構文解析器でコマンド列を取り出す．拒否時は各ハーネス形式の応答を返し，Antigravity形式では許可も明示する．対象コマンドを実行したり，指定ファイルの内容を開いたりはしない．〔コード: core/guard.py，core/guard_syntax.py〕

認証情報，許可・履歴・個人保存領域，受け取った共有値の書き込み，Google APIへの直接通信，人が行う管理・適用操作を拒否する．`restricted()` は `spsheet_core.access_scopes` も制限対象とし，`ENV_PATH_COMMANDS`（`copy-item`・`move-item`・`new-item`・`add-content`・`out-file`・`rename-item`・`rni`・`test-path`・`select-string`・`sls` 等を含む）はいずれかの引数に `env:` を含む場合に全展開引数を検査する．通常モードではソース・フック本体の変更も拒否する．`SPSHEET_GUARD_DEV=1` の開発モードでは一部の開発操作を許可するが，人専用操作や認証情報の保護は残る．モードの切替は人が行う．人専用コマンドには棚卸し（`spsheet-auto inventory`），結果の確認（`spsheet-auto inventory-results`），走査結果の共有（`spsheet-auto inventory-share`）も含む．棚卸し結果は既定名のファイルを両モードで拒否し，非公開領域にあるファイルは名前によらず拒否する．通常モードの書き込み時には，`.py`・`.pyw` と，Pythonとして解析できる拡張子なしファイルのimportも検査する．判定の一覧は[実行前フックの設計](../developer/hooks.md#モードごとの判定)にある．〔コード: core/guard.py，core/protection.py〕

人専用コマンドの本体も，AI製品が設定する環境変数（`AGENT_VARIABLES`）があれば `require_person` で停止する．`--help` は止めない．棚卸しのログインと保存結果の読み込みにも同じ停止を入れる．対象は，直接取得，手動のセル共有，変更案の確認・適用・再確認，管理画面，受信プロセス，棚卸しと走査結果の共有，履歴の移行である．変数を設定しない製品では働かない．〔コード: core/__init__.py の require_person，tests/test_person_only.py〕

イベント形式や構文を解釈できない場合と解析器が利用できない場合は拒否する．このフックは届いた操作イベントを検査する誤操作防止策であり，サンドボックスではない．設定が無効・未登録の環境や，ファイルへ保存後に実行する任意コードまでは検査できない．実ハーネスでの有効性は導入環境ごとに確認する．〔コード: core/guard.py，core/guard_syntax.py〕〔資料: docs/developer/hooks.md，判定の仕組み〕

合成イベントでの拒否条件と通常・開発モードの差は [test_guard.py](../../tests/test_guard.py) で確認する．この試験は実際の鍵・許可データを使わず，フック設定が導入環境で有効かどうかは代替しない．〔コード: tests/test_guard.py〕
