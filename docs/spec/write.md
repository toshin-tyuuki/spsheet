---
generated_by: system-spec-writer
system_id: spsheet
doc_type: spec
profile: system
mode: analysis
status: draft
created: 2026-12-17
updated: 2026-12-23
settings: ../../spec-settings.yaml
unit: write
---

# spsheet / write — 差分，承認，予約，適用

[本編](SPEC.md)の「モジュール詳細」の分冊．出所の短縮パスは「ファイル・コンポーネント一覧」，BR番号は「業務ルールと権限」を参照する．

## 1. 提案ファイルと実行経路
<!-- section: write-input -->

spsheet の `plan --request-undo` は，適用済みの変更の依頼番号を指定する[取り消し専用の経路](#適用した変更の取り消し)である．下書きや出力先を指定せず，通常の提案ファイルの作成・送信とは併用できない．〔コード: write/cli.py の main・send_undo〕

[cli.main](../../packages/spsheet-write/src/spsheet_write/cli.py) は，下書きを指定した `plan` で提案を検査して保存する．送信を指定した場合は続けて `send` を実行する．`--send-for-review` を指定すると，自動適用を許可した操作も人が確認する．`review` は提案をオフラインで表示し，`apply` は確認付きで実行する．`retry` は管理画面から `expected_ref` を伴って呼ばれ，`fingerprint` 一致を検査する．一部却下で部分計画だけを試行した場合は，予約に残る元の提案の指紋を解決して提案ファイルの特定と `expected_ref` に使い，再確認・重複判定では元の指紋で結ばれた部分と全体の試行を同一視する（部分だけ適用済み・結果不明の間は，`retry` では全体も開けない）．〔コード: write/cli.py，write/engine.py の `_linked_digests`，auto/dashboard_data.py の `file_proposal_ref`〕

| 型 | 構成 | 入力検査・保存 |
|---|---|---|
| `ChangePlan` | `spreadsheet_id`，`purpose`，`tabs`，`changes`，任意の `checks` | 生成時に `compile_changes`．ファイルを新規作成し，同名のファイルがあれば停止 |
| `GasPlan` | `gas`，`purpose`，`edits`，`manifest` | 対象ラベル・相対名・置換または追加の形を検査．`with_base` で共有元と関連付ける |

`parse_plan` は2000000バイト以下の入力をUTF-8として読み，先頭のBOMを許容し，重複するキーを拒否する．`plan_from_obj` は `edits` の有無で型を選ぶ．転送された提案もこの関数で復元する．〔コード: write/changes.py，write/gas.py，auto/server.py〕

## 2. 承認対象の確定
<!-- section: write-approval -->

spsheet が Sheets に変更を送るとき，一つの操作が複数のAPIリクエストになる場合がある．操作の一部だけを適用したときは，元の変更案にある番号で結果を返す．BR-011～BR-014，BR-016 を参照する．〔コード: write/engine.py，write/changes.py〕

1. `engine.process` は依頼を受け付けて試行を作り，照合元データが同じ案件のものか確認する．送信前に `Store.without_vetoed_groups` でスプレッドシート単位の却下記録（`write_vetoes`・`write_veto_members`．`blocked_groups` は操作ごとのメンバーだけを照合する．メンバーを持たない旧形式のSheets却下は移行で削除され，残っていても送信を止めない．却下キーは，既定値の明記（`duplicate` の `hidden: false`，`add`・`duplicate` の `position: "last"`，`conditional` の `action: "add"`）と1セルの範囲表記をそろえて作り，1.2.0以前の記録のために書かれたままのキーとも照合する）を照合し，全組が却下済みなら `vetoed` で受付停止，一部却下なら残りの組だけを処理して `denied_ops` に原案番号を返す．同じブックに `DISPATCHING` か `UNKNOWN` のSheets変更が残っていれば，取り消しも含め，試行を作らずに `unresolved_write` で止める（その変更案自体の再送は `duplicate`）．`start_send` でも送信直前に調べ直す．適用済みと分かっている `HISTORY_PENDING` とGASの変更案は対象にしない．見送り済み提案の再送は継続許可があっても確認画面を開く．適用済みの内容と同じ依頼は，重ねて適用しても結果が変わらない操作（`REPEATABLE_OPS`）だけからなり，結果不明の試行も却下もなければ，`claim_reapply` が新しい試行として受け付け，必ず確認画面を開く．それ以外は `duplicate` で止める．`Store.decide` は必要な許可の種類と人の確認が必要かを判定する．照合条件を含む提案や，既存タブの書式・入力規則・条件付き書式・並べ替え，`duplicate`・`visibility`・`tabColor` は人の確認が必要になる．`duplicate`・`add` は `position`（`first`/`last`/`before`/`after`）に対応し，`visibility`・`tabColor` は `ID_OPERATIONS` に含まれる．`formatting.compile_format` は `borders.scope` に `"cells"` / `"range"` のみを受け付ける（`null` 不可）．提案ごとに一度だけ準備する `_Prepared`（内容指紋 `_plan_stamp` で検証）には，数式解析・承認グループ・操作ごとの却下キー・グループ指紋・全体指紋をまとめ，受付時の却下除外（`without_vetoed_groups` が `_subset_plan` で検証済みグループから部分提案を作る），確認要否の判定と解析キャッシュの引き継ぎ，`retry`・重複判定，送信直前の再照合で再利用する．準備はDBトランザクションの外で行い，`claim`・`start_send` 等の `BEGIN IMMEDIATE` 内では許可・却下行・予約所有だけをSQLで読み直すため，確認中に増えた却下や許可変更も送信前に止める．`_plan_stamp` はブック・タブ・操作・照合条件から毎回計算するので，同じ提案を書き換えると準備を作り直す．BR-014，BR-022 を参照．〔コード: write/engine.py の _plan_stamp・_Prepared・_prepare・_subset_plan・Store.blocked_groups・without_vetoed_groups・start_send・process，write/changes.py，write/formatting.py〕
2. `approval_groups` はタブ，指定グループ，名前付き範囲ID，ピボットテーブルの参照元，数式の依存関係を調べ，まとめて承認する操作を決める．既存タブでグループを指定すると，同じタブというだけでは一律にまとめない．同じ変更案の確認中は式ごとに解析結果を保存し，選択を変えるたびに依存関係を照合する．動的参照や解析警告で依存先を特定できない場合は，その式を含む操作をタブや名前付き範囲の定義操作すべてとまとめる．`selected_plan` は元の操作順と識別子を保つ．〔コード: write/changes.py〕
   同じ変更案で作成するタブへの `write` に含まれる `null` と空文字列は削除権限を必要とせず，消去として警告しない．同じ変更に既存タブの消去などがあれば変更全体を初期選択から外す．`visibility`・`delete` の後に表示中タブが0枚になる変更と，生成した `requests` が2,000件または2,000,000バイトを超える一括送信（旧BR 015 仕様）は拒否する．`_CompileState` は提案の操作順にタブの寸法・名前・表示状態とブック総セル数を更新し，`_compile_request` がその状態で1操作ずつAPIリクエストを生成する．実メタがある経路では初期総セル数を全GRIDタブの行数×列数の合計とし，タブ追加・複製・行列の挿入と削除・タブ削除で増減させてブック全体のセル数上限（1,000万セル）を超えた時点で拒否する．列の挿入は18,278列を超えると拒否する．実メタがない経路ではブック総セル数と既存タブの幅が分からないためその検査は行わないが，新規タブの列数（1～18,278列）と行数×列数の上限はメタなしでも検査する．〔コード: write/changes.py の _CompileState・_compile_request・check_ordered_cell_budget・destructive・default_choices・review_rows・compile_changes・check_batch_budget，write/engine.py の classify〕
3. `snapshot` はメタデータと変更対象・照合範囲の現在値を取得し，操作をAPI形式に変換する．削除の影響も調べ，`omit_unchanged` で変更のない部分を除く．`checks` で指定した範囲は照合し，変更しない．生成したリクエストは `Batch.compiled` に操作番号で保存し，書式・入力規則・条件付き書式の変更前後表示（`observed_rows`）は再生成せずその結果を使う（保存されていない操作はその場で生成する）．バックアップ込みの上限検査に使う `check_ordered_cell_budget` はリクエストを生成せず，セルに影響する操作（タブ追加・複製・行列の挿入と削除・タブ削除）だけを渡された順に `_CompileState` で再生する．
   大きな範囲でも保持量を抑えるため，`Reviewed.previous` には範囲の用途に必要な項目だけを残す．書き込み範囲は入力値，入力値と異なる場合の計算値，部分書式・スマートチップ・ピボット・データソース表の有無（存在の印だけ）を，書式・入力規則の範囲はそれぞれ `userEnteredFormat`・`dataValidation` を，削除範囲の表示セルは値とメモを残す．並べ替えの照合範囲（合計5,000セル以内）は全項目を残す．取得した生の値は投影する前に1セルずつSHA-256へ流し込み，タブ名・メタデータ・削除要約と合わせた32バイトの `observed_digest` にする．保持しない項目（メモ，書式ランの中身など）だけが変わっても，ダイジェストが変わるため検出できる．数式のセルの計算結果（`effectiveValue`）は，照合専用・並べ替え・結合の範囲（`_RESULT_KINDS`）でだけダイジェストに含める．ほかの範囲では，`NOW` や他のセルの編集による再計算で送信を止めず，数式の変化と，数式のないセルに現れる計算結果の変化で止める．〔コード: write/changes.py の snapshot・_kept_cell・_store_cell・compile_changes・Batch.compiled・observed_rows・check_ordered_cell_budget〕
4. [approval.issue](../../packages/spsheet-write/src/spsheet_write/approval.py) が `ReviewTicket` を作る．確認画面の「バックアップを追加」オプション（旧BR 025 仕様）を選ぶと，既に同タブの非表示 `_BACKUP_` 複製がある場合と `omit_unchanged` で値が変わらない書き込みだけのタブを除き，変更対象の既存タブごとに非表示の `_BACKUP_YYYYMMDD_HHMMSS_元タブ名` 複製を先頭へ付与して `ticket.backup_stamp`・`ticket.backups` に固定する．候補名は `_BACKUP_YYYYMMDD_HHMMSS_元タブ名` を100文字に切り詰めて末尾の空白を除き，大文字と小文字の違いを含めて衝突する場合は末尾を切り詰めて `_2` などの連番を付ける．衝突候補は実在タブ名，選択した提案のタブと新規タブの割当，元提案の全操作の対象名と改名先タイトル（未選択グループの新規タブ名と改名先を含む），および既に付けた他のバックアップ名である．バックアップ複製を先頭に置いた `copies + plan.changes` の送信順で `check_ordered_cell_budget` を再生し（タブIDの割当は本体と共通にする．末尾に置く `duplicate` の挿入位置は，追加した複製の枚数だけ後ろにずらす），ブック全体のセル数上限を確認する．バックアップと本体のリクエストを合わせた一括送信量も `check_batch_budget` で確認する．追加バックアップは常に人の確認を必須とし，`create` が禁止の場合は画面で無効化し送信前にも `forbidden` で拒否する．`Approved` は承認元と追加の影響確認を持つ．削除の影響を人が追加確認したときも，同じチケットを使う．〔コード: write/approval.py，write/changes.py の omit_unchanged，write/engine.py，write/cli.py〕
5. 変更を選ぶ画面で差分と変更ごとの却下・AIへのメッセージを確認できる．書式変更はセルごとに変わる項目を変更前後で示す．[ReviewSelection](../../packages/spsheet-write/src/spsheet_write/sheet_review.py) は，選択した操作の差分と承認対象に同じ取得結果を使う．選択を変えると直前の差分を取り消し，新しい差分を取得するまで適用できない．未選択の操作には変更案だけを表示する．AIへのメッセージの宛先は詳細と同じ原案の操作番号を使い，選択やタブ名の更新で変えない．プレビューではAIへのメッセージを受け付けない．複数操作をまとめた組（`（一緒に適用）`）では，`group_reason` が組になった理由をツールチップ（ホバー・キーボードフォーカス）で示す．常時表示のボタン・ラベル・状態文は短縮し（`注意`，`バックアップを追加`，`N 件を適用`／`バックアップ ○ 枚と N 件を適用`，`選択を却下（N 件）`，行ボタン `却下`，削除影響確認の `戻る`／`影響を承認して適用`），操作の補足はツールチップへ移すが，対象ID，削除影響，共有相手にも見えること，安全上の警告は常時表示を維持する．差分の検索・ページ切替・「注意だけ表示」は表示だけを変え，選択中の変更は適用対象のままにする．件数は一緒に適用する組の数ではなく，組に含まれる変更の数を示す．絞り込み中は適用対象の選択件数を表示し，差分がなければその旨を示す．Sheetsの却下は下部ボタンでは現在選択中の変更だけ，行ボタンではその変更だけを対象とし，どちらも「変更案を却下」の確認で対象と解除方法を示してから一緒に承認する単位で記録する．確認をやめた場合は却下もAIへのメッセージも記録せず，選択と状態は変えない．却下済みは「却下済み」になって選択から外れるが残りは確認・適用でき，すべてを却下すると画面を閉じる．`denied_ops` には記録した単位に含まれる全操作の原案番号を含める．画面を閉じるときは，共通の判定（`task_shell.unsaved_items` / `confirm_discard`）で，失われる入力・選択（却下済みを除く選択の変更，バックアップの選択，未保存の次回以降の設定，および `Esc`・× 時の未送信の「AIへのメッセージ」）をまとめて1回だけ破棄確認する．既定ボタンはキャンセルとし，キャンセル時は入力と選択をすべて維持する．確認後に `Esc`・× で閉じるときは `feedback.clear()` を使い，確認を二重に出さない．見送りボタンでは「AIへのメッセージ」を送るため対象外とし，失われる入力・選択がなければ確認なしで閉じる．適用確定後は `shell.mark_committed()` で破棄確認を省略する．残り全組の却下で閉じる場合も見送りボタンと同じ判定とし，記録前に失われる選択や設定（バックアップの選択を含む）の破棄を確認する（「AIへのメッセージ」は記録される）．いずれかの確認をやめれば却下も記録しない．確認文言の呼称は画面ボタンと同じ「AIへのメッセージ」に統一する．検索欄の `Esc` は絞り込みだけを解除し，モーダルな子画面が開いている間の `Esc` は子画面を優先して親画面の破棄確認を重ねない．〔コード: write/cli.py の group_reason・reject_targets・reject_closes_screen・reject_confirmation_text・denied_op_numbers・page_label_text・close_unsaved_items・merge_loss_groups，write/formatting.py，write/sheet_review.py，core/task_shell.py の unsaved_items・discard_message・confirm_discard・mark_committed・_modal_child_open・_request_escape，core/feedback.py の pending_texts・clear〕
6. `apply_once` は空の送信内容なら終了する．最新の取得結果のうち，変わっていない数式のセルに確認画面で見せた計算結果を写し（`keep_seen_results`），作り直したチケットを `validate` に渡し，通過した場合に承認時のバイト列を受け取る．対象の観測は `approval.observation` が返す `observed_digest` で比べ，全セルの直列化は持たない．差異は `selection_changed`，`observation_changed`，`payload_mismatch`，`approval_mismatch` に分類する．〔コード: write/sheet_review.py の apply_once，write/approval.py〕
7. 送信結果は画面の更新前に一度だけ処理する．送信中に画面の処理が終了しても，送信の完了を待って結果を記録する．〔コード: write/cli.py，write/sheet_review.py〕

### グラフ，部分書式，ファイル全体の設定

- `chartPosition` は同じタブ内の埋め込みグラフの配置先と寸法を変更する．[Sheets APIの定義](https://github.com/googleapis/google-api-python-client/blob/main/googleapiclient/discovery_cache/documents/sheets.v4.json)に従い，`newPosition.overlayPosition` のうち指定した項目だけを送る．`fields` は `anchorCell`，`widthPixels`，`heightPixels` の該当分を列挙する．新しいタブを作る `newPosition.sheetId` は指定しない．応答には変更後の位置が含まれる．
- `chartUpdate` は作成時と同じ8種類を扱い，既存の種類が不明な場合や種類が変わる場合は拒否する．`updateChartSpec` には仕様全体を渡す．別タブの参照や非連続の範囲など，単一の範囲で表せない参照は更新しない．副題，背景，見出し行数を保持し，系列の種類や設定は同じ順番の系列に引き継ぐ．系列が減る場合は失われる設定を確認画面で知らせる．同じグラフの仕様変更の重複，削除と変更の併用，同じ位置項目やファイル設定の重複は拒否する．
- `pivotUpdate` は元タブの構造変更と併用できない．既存の列分類やフィルタは参照列を新しい範囲に対応付けて保持する．集計項目の順番を変えた場合は，並べ替えの基準となる集計項目の位置も更新する．対応が一意に決まらない場合は更新を止める．
- `textFormatRuns` は既存の文字列に対する部分書式を置き換える．開始位置をUTF-16のコード単位で検査し，サロゲートペアの途中は拒否する．一覧が空の場合と，どの区間にも有効な書式が残らない場合は，消去として削除権限を確認する．同じセルへの値の書き込みやセル書式の変更との併用は拒否する．
- `spreadsheetProperties` は指定した `locale`・`timeZone` だけを変更する．既存タブを指定するが，設定の効力はファイル全体に及ぶ．確認画面に影響を示し，送信直前の照合にファイルの設定を含める．

〔コード: write/changes.py の _compile_request・snapshot・observed_rows，write/formatting.py の compile_text_runs〕

## 3. 送信と重複照合
<!-- section: write-dispatch -->

spsheet は変更案全体，今回選択した操作，追記する行の内容を別々に照合する．BR-017，BR-018 の実装を変更する際は次の単位を維持する．〔コード: write/engine.py〕

| 単位 | 識別に使うもの | 変更の影響 |
|---|---|---|
| 提案・選択 | `fingerprint` は既存タブの指定をIDに統一する．受付時に提案全体を，送信直前に選択した操作を照合する | タブの指定方法を変えても，結果が不明な依頼を重複して受け付けないこと |
| 選択と試行 | 元の変更案の識別子，選択した操作のID，予約した試行 | 一部適用の `applied_ops` は元案の1始まりの番号 |
| 追記 | ブック，タブID，タブ内の行順，値の型と内容 | タブの指定順は無視する．数値の1と1.0は同じ数値として扱い，真偽値・文字列と区別 |

旧版で複数タブに追記した可能性があるブックでは，複数タブへの追記を人が確認する．旧試行の結果が不明なら送信しない．[履歴の判定条件](../developer/integration-db.md)を参照する．

過去に適用した追記と同じ内容の追記は自動適用せず，確認画面を開く．画面では該当する変更に「前回（日付）と同じ内容の追記です」を常時表示し，照合の詳細をツールチップで示す．既定で印の付いていない「同じ内容をもう一度追記する」を付けたときだけ，その追記を適用対象に含められる．印がなければ追記の変更は選択できず適用対象から外れるが，他の未送信の変更は適用できる．追記の再入力を許可しても，同じ提案で適用済みまたは結果不明の追記以外の操作は再送しない．許可は送信時に `new_append_authorizations` へ，前回の試行・消費する試行・ブック・意味キーの組で記録し，承認（`Approved.append_permission`）にも含める．自動承認はこの許可を持てず，`start_send` が記録と現在の追記内容・履歴を再照合する．同じ追記に結果不明の試行がある場合は許可できず，先に結果の確定を求める．同じブックに結果が確定していない追記がある間は，内容の違う追記も自動適用せず，確認画面を開く（`_append_unresolved`）．行を組み替えると別の内容として扱われ，届いていた行を重ねて送るおそれがあるためである．Googleに拒否された追記と，未適用と確定した追記は，同じ内容を別の提案でも送れるが，自動適用せず確認画面を開く．結果が確定した追記との照合は追記全体の内容で行い，一部の行の重なりは検出しない．許可は1回の送信だけに効く．許可を使った試行が未適用で終わった場合は，次に許可を発行するときに古い記録を消す．〔コード: write/engine.py の append_history_detail・claim_duplicate_review・authorize_duplicate_append・Session.authorize_pending_append，write/approval.py，write/cli.py の duplicate_append_text・duplicate_append_tooltip・gated_picks〕

`Session.before_send` は `Store.start_send` を呼び，書き込みトランザクション内で許可を再検査して予約と `DISPATCHING` を記録する．その後に `send_batch` が変更を送信する．このDBロックはGoogle Sheets側の編集を止めない．`apply_once` が送信直前に再取得した `fresh.previous` から，`_pre_send_payload` が既存タブへの値・数式の書き込み（合計5,000セル以内）だけを対象に送信前の `userEnteredValue` を抽出し，`start_send` が `DISPATCHING` への更新と同じトランザクションで試行へ結び付けて保存する．抽出できない場合（追記・書式・タブ操作などの書き込み以外の操作を含む選択，上限超過，形を確認できない観測値）は保存せず，送信は止めない．保存に失敗しても送信は止めない．〔コード: write/engine.py，write/sheet_review.py の send_batch・apply_once〕

| 観測した事象 | 記録・判断 | 出所 |
|---|---|---|
| 一括更新の応答確認 | `sent` が管理タブ情報（`addSheet` を追加，`deleteSheet` と `title` 改名時に削除．`duplicateSheet` は既存タブの写しのため非登録）と適用結果を更新 |〔コード: write/engine.py〕|
| 明示拒否 | `rejected` が未適用を記録し，該当する選択・追記予約を解放し，送信前の値を削除 |〔コード: write/engine.py〕|
| 結果が判明した後に記録に失敗 | `mark_unrecorded` は適用済みと拒否を `effect` で区別 |〔コード: write/engine.py〕|
| 人の照合記録 | `resolve_write` が排他・`BEGIN IMMEDIATE` 下で `attempts`・`jobs`・予約（未適用時は部分予約を含む）を原子的に更新し，送信前の値を削除する．`未適用を確認` は再確認可能 |〔コード: write/engine.py，auto/cli.py〕|
| 強い証拠の自動記録 | 結果不明の読み直しで，選択した全操作が値・数式の書き込みであり，すべてのセルが「送信前の値と異なり提案値と一致」（反映）にそろう場合だけ，人の確定と同じ `record_resolution` → `resolve_write` の排他・原子的な経路で反映として自動記録する．すべて「送信前の値のまま」（未反映）でも自動記録しない．Google側でまだ処理中の要求を未反映と誤認して予約を解放すると，再確認で二重に適用され得るためである．この場合と，混在・第三者の値・情報のないセル・送信前の値がない場合は人が確定し，「いいえ」の確認では送信からの経過時間を確かめるよう求める |〔コード: auto/dashboard_data.py の compare_prepared_write・resolution_verdict，auto/cli.py〕|
| 送信後のタイムアウト等 | `UNKNOWN`．成否が分かるまで再送せず，同じブックへのほかのSheets変更も受け付けない．送信前の値は保持する．人による変更案の再確認を使う．適用済みと同じ内容の追記の再入力は確認画面の許可だけによる |〔コード: write/engine.py，tests/test_auto.py〕|

### 適用した変更の取り消し

権限と承認の条件は[業務ルールと権限](SPEC.md#11-業務ルールと権限)のBR-029に従う．〔コード: write/engine.py の process〕

既存タブの `write` と `note` だけを適用した試行を対象とする．ほかの操作を含む試行は取り消せず，次の上限の表示も行わない．部分書式やスマートチップなど，上書きで失う情報を元に戻せない場合は対象外とする．送信直前の観測から，変更する項目の元の内容，位置，適用後に期待する状態の照合用要約を[履歴DBの補助表](core.md)に保存する．結果不明の照合用の表とは保存期限も削除条件も異なる．

取り消しには，適用済みで期限内の試行だけを使う．対象が5,000セルか記録1 MiBを超える場合と，元に戻せないセルを含む場合は，適用前の確認画面で取り消せないことを示す（`undo.undo_notice`）．継続許可で自動適用する変更には確認画面がなく，この表示もない．復元案は実行側のメモリ内で作り，案件の提案ファイルに書き出さない．AIから確認を依頼した場合も人の確認を必須とし，変更前の値や差分はAIに返さない．現在の状態を適用後の要約と照合し，一部でも一致しなければ全体を止める．確認後も送信直前に再照合する．必要な操作が禁止されていて，対象に管理対象のタブがなければ，シートを読まずに止める．

値の変更だけを戻す場合，メモは照合用要約に含めず，書き換えない．メモだけを戻す場合も同様に値を維持する．変更前の空欄は空のオブジェクト，メモなしは `note` の空文字で表す．元の値が空欄で値とメモがともに変わる場合は，保存形式上メモだけの変更と区別できないため試行全体を対象外とする．

`write_undo_links` は元の試行と取り消しの試行をIDで関連付ける．取り消しを見送った場合や，取り消しが未適用と確定した場合は元の復元データを残す．元の試行が異なれば，復元内容が同じでも別の取り消しとして扱う．復元内容が，以前に通常の変更として適用した内容と同じでも妨げない．見送りや適用前停止，未適用の確定後は再び人に確認を依頼できる．送信中や結果不明の間は再送しない．取り消しが送信中か結果不明の間は，照合に必要な元の復元データを，保存期限と総量の上限による削除から除く．結果が確定すると通常の期限に戻る．人は警告を確認したうえで個別に削除でき，その後は照合せず，人が確かめた結果だけを記録する．適用が確定したら元の復元データを削除する．取り消し自体には新しい復元データを作らない．予約の所有者記録だけが欠けた孤立した予約は，通常の再確認と同じく取り消しでも引き継がない．

〔コード: write/undo.py の build_undo_payload・build_undo_plan・check_undo_conflicts，write/undo_flow.py の resolve_undo_target・process_undo，write/engine.py の record_undo_link，core/access.py の record_undo_snapshot・undo_snapshot・delete_undo_snapshot〕

## 4. GASと回帰テスト
<!-- section: write-gas -->

`GasPlan` は1～200件の編集を受け付け，保存時にも2,000,000バイト上限（`LIMIT`）を検査する．`file, old, new` は置換，`file, new` は追加である．CRLFをLFへ統一し，残った単独CRを拒否する．差分は字句単位で取り，作業量が予算（`MAX_DIFF_WORK`）を超えたら行単位，行内の順に比べる．それでも超える範囲は，伏せた字句を含まなければまとめて置き換え，含むなら拒否する．差分の端が伏せた字句の途中にかかる場合は，その字句全体の置き換えに広げる（`_whole`．タブと名前付き範囲の仮名を残した変更では仮名を元の名前に戻し，ほかの目印を残した部分変更は拒否する）．共有時に原文どおり見えていた部分だけをコメントなどにして伏せ方が変わる変更は受け付ける（`_keeps_hidden`）．編集単位の却下（`write_vetoes`：バインド型はスプレッドシートID，独立型は `gas-standalone:<source-id>`．`on_reject` のDB例外時は確認画面を閉じない．確認文言には管理画面での解除方法を含める）を画面表示時と候補意図のトランザクション内で再照合し，`denied_ops` に原案番号を返す．`gas.process` は最終選択から候補のダイジェストを計算し，候補IDを発行する．配置予定（`create_gas_candidate_intent`）と確定rename（`export_candidate` 内で `gas_edit == "禁止"` と，確認開始時に詳細表示した参照先の設定版が変わっていないことを再検査し `on_placed` を呼ぶ）は2つの `BEGIN IMMEDIATE` に分かれ，出力後は1ファイルならラベル表示，2ファイル以上ならコンボボックスで選んで「コードをコピー」でコピーできる．確認画面では文字コード・改行形式・末尾改行の有無を常時表示（差分見出し・状態欄）から除き，状態欄と「候補を出力」ボタンのツールチップに移す（`encoding_label` 関数自体は維持）．「合成差分（同じファイルの複数変更）」見出しや伏せ字削除・仮名復元・却下済みの行にも補足ツールチップを付けるが，対象，非公開フォルダへの出力，伏せ字削除・仮名復元・適用不可・却下済みの警告は常時表示を維持する．却下後に未出力で閉じた試行は，全却下なら `"却下"`，一部却下（応答 `mixed`）なら `"一部却下"`・`DECLINED`（`reason="vetoed"`）で記録し，`exported`/`unknown` 時は `close_attempt` の戻り値を確認する．`gas.process` は受理前に仮名を `create=False` で読み，共有元フォルダを `existing_folder` で，共有元IDを `gas_source_id(..., register=False)` で読み取り専用に解決してから試行を予約する．未共有の共有元は `gas_release_mismatch` で，配置フォルダが登録と異なる場合は `gas_source_mismatch` で拒否し，登録領域も候補も作らない．この拒否は試行を記録する前なので，応答は `history: not_asserted`，`safe_next: ask_human_review` とし，履歴の照合を求めない．追加するファイルの名前が，共有していない原本と重なる場合（大文字・小文字の違い，ファイルとフォルダの重なりを含む）は，AIには返さず，確認画面のその変更に理由を示して選べなくする（`Edit.problem`）．未共有のファイル名をAIが推測できないようにするためである．`Change` も共有元が渡されない場合は同じ解決を行い，解決済みの識別子を候補出力まで保持する．候補の生成と出力では `gas_project_id(..., create=False)` と `private_root(..., create=False)` を使い，登録を作らない（候補フォルダ自体は `0o700` で作成する）．候補フォルダの場所と候補 `manifest.json` の案件識別子は案件IDで決まるため，案件フォルダを移動しても同じ場所・同じ識別子になる．移行前の候補は不可変の成果物として書き換えないため，その `manifest.json` には旧案件鍵が残る（照合には使わない）．候補確認画面でも，子画面が開いている間の `Esc` は子画面を優先して親画面の破棄確認を重ねず，`Esc`・×・見送りでは共通の `task_shell.unsaved_items` / `confirm_discard` で破棄確認を統一する（既定はキャンセル，1回のみ確認）．判定対象は初期選択からの差分（却下済みの変更は除く）と，`Esc`・× では未送信のAIへのメッセージ（見送りでは送信されるため対象外）である．キャンセル時は選択もAIへのメッセージも残し，候補出力などの確定後は `shell.mark_committed()` により確認を出さない．

候補の再現集合は共有時に決まる．`Change` は確認開始時に共有時の詳細表示集合で原本を伏せ直して再現し，そのときに実際に詳細表示した参照先の設定版を保持する．現行形式の共有では，共有manifestの `revealed_books_format` と実行側の非公開記録（原本ダイジェストと詳細表示ブック集合を1つの記録で持つ）が一致する場合だけ，記録された集合をそのまま使い，現在の設定では広げも狭めもせず，確認開始後に新たに解決された参照先も足さない．共有manifestに生の `revealed_books` 項目がある場合，形式識別子がない・異なる場合，記録が欠落・旧形式・`null`・非リスト・重複・空文字列を含む場合，`disclosure` が伏せる側なのに記録が空でない場合は，開示範囲を推測せず `gas_redaction_changed` で止めて再共有を求める．その集合と現在の仮名索引で原本を伏せ直し，ファイル集合と各ダイジェストが共有一覧と一致しなければ `gas_redaction_changed` で止める（原本自体の不一致は `gas_source_changed` と分ける）．候補出力前のstage作成後には再現・原本・共有記録・原本の登録・詳細表示した参照先の設定版を再確認し，確定rename直前の排他内では `gas_edit` の禁止と参照先の設定版だけを再確認し，変わっていれば候補を出力しない．対象ブックは `gas_edit` の禁止を別に確認し，選ばなかった参照先や共有に含めなかったファイルだけの参照先の設定変更では止めない．候補の合成と伏せ直しも同じ再現集合を使う．BR-019，BR-022 を参照する．〔コード: write/gas.py の GasPlan・_reproduction_books・Change.recheck_reproduction・export_candidate・reject_selected・process，write/engine.py の Store.gas_vetoes・_retry_history，core/access.py の create_gas_candidate_intent〕

| 変更対象 | 回帰テストと照合点 |
|---|---|
| 選択・観測・書式 | [test_observation.py](../../tests/test_observation.py) と [test_formatting_and_diagnostics.py](../../tests/test_formatting_and_diagnostics.py) でタブ名とID指定の対応，部分選択，書式の変更前後表示，設定と並べ替えを照合 |
| 削除影響 | [test_changes.py](../../tests/test_changes.py) でピボットの変化と追加承認を確認 |
| 実行経路 | [test_on_demand.py](../../tests/test_on_demand.py) でオフライン保存，確認の必須化，送信回数を確認 |
| 応答喪失・却下 | [test_write.py](../../tests/test_write.py) と [test_auto.py](../../tests/test_auto.py) でタイムアウト後，却下の維持・解除，再確認時の挙動を確認．あわせてSheetsの却下対象（下部は選択中だけ，行ボタンはその変更だけ），確認をやめれば却下もAIへのメッセージも記録しないこと，最後の却下で閉じるときの選択や設定（バックアップの選択を含む）の破棄確認（やめれば却下を記録しないこと），一緒に承認する単位で記録され `denied_ops` に単位内の全操作番号が入ることを確認する |
| コンパイルと上限，バックアップ名 | [test_sheets_write_audit.py](../../tests/test_sheets_write_audit.py) で列18,278列とブック総セル1,000万セルの操作順検査，バックアップ込みの連結検査，名前の100文字切り詰めと連番，`Batch.compiled` の再利用と要約のコンパイル回数を確認 |
| GAS | [test_gas_change.py](../../tests/test_gas_change.py) と [test_candidate_view.py](../../tests/test_candidate_view.py) で原本の変更，独立型の識別，編集却下，候補コピー，配置不明を確認し，未登録の共有元では登録を作らずに拒否することも確認する．読み取り専用参照そのものは [test_gas.py](../../tests/test_gas.py) で確認する．あわせて，共有時に記録した詳細表示集合で再現し現在の設定で範囲が変わらないこと，記録不一致・欠落・不正や旧形式の共有では開示範囲を推測せず止めて再共有を求めること，確認中の参照先設定の変化で候補を止め，選ばなかった参照先では止めないことを確認する |

〔コード: tests/test_observation.py，tests/test_formatting_and_diagnostics.py，tests/test_changes.py，tests/test_on_demand.py，tests/test_write.py，tests/test_auto.py，tests/test_sheets_write_audit.py，tests/test_gas_change.py，tests/test_candidate_view.py，tests/test_gas.py〕

[取り消しの試験](../../tests/test_undo_flow.py)では，合成したシートと一時DBで，書き込みから値・数式・メモ・空欄の復元までを確認する．部分承認，確認後の外部編集，結果不明のままの再依頼では送信しないこと，応答に変更前の内容や内部IDが含まれないことを検査する．〔コード: tests/test_undo_flow.py，tests/test_undo.py〕

## 5. 未対応の操作
<!-- section: write-unsupported -->

変更案で扱える操作は `changes.OPERATIONS` のとおりで，タブの追加・複製・改名・表示・色・削除，値・数式の入力と追記，行・列の挿入・削除・移動と並べ替え，書式，条件付き書式（条件の種類とグラデーション），入力規則（条件の種類），ピボットとグラフの作成・変更・削除，名前付き範囲，行・列の固定，結合（`MERGE_ALL` は2セル以上）と解除，幅・高さ・非表示・自動調整，メモ，交互の背景色，行・列のグループ化，保護の追加と解除である．既存のタブ，グラフ，ピボットへの変更は人の確認を必須とする．ただし，spsheetが作成したタブへの値だけの入力と，グラフ・ピボットの追加は，種別 `managed` が許可されていれば確認を省ける（`engine.classify`，`gui.py`）．結合で失われる値，計算結果，メモ，入力規則（行ごとの結合では各行の左端，列ごとでは各列の上端，全体では左上を除く），メモの消去，グラフ・ピボット・交互の背景色・グループの削除と保護の解除は `destructive` に数え，初期選択から外す．既存の結合範囲では，左上以外のセルへの入力・メモ・部分書式と，範囲に重なる並べ替えを拒否する．ピボットの出力に重なる入力，同じ案で後から作るタブへの参照，同じ案で追加したグループの解除・更新も拒否する．数式は改行とタブを含められるが，ほかの制御文字は拒否する（`plan.formula_text`）．条件の値は受付時に検査し，`_` を含む数値と，`=` だけの日付条件を拒否する．グラフの起点以降の行・列を削除する場合は，グラフの位置や大きさが変わる可能性を影響先に示す．送信直前の照合では，固定数と結合範囲をシート情報，幅・高さ・非表示を寸法の範囲取得，グラフ・交互の背景色・グループ・解除する保護をシート情報の `charts`・`bandedRanges`・`rowGroups`・`columnGroups`・`protectedRanges`，ピボットとメモをセル範囲の取得で読み，`observed_digest` に束ねる．保護の追加（`protect`）は，許可設定にかかわらず人の確認を必須とし，編集できる人を確認画面に示す．編集者を制限する追加では，Sheets APIが `editors` 省略時の扱いを定めていないため，空でも必ず `editors` を送る．変更の行には，対象が今回作るタブか今あるタブかを【新規タブ】【既存タブ】で示す（タブの追加・複製を除く）．構造の取得はグラフ（`charts`）と交互の背景色（`banded_ranges`）を返し，シート名や文字を伏せる場合はグラフの題名・副題・軸名を伏せ，参照範囲を仮名のタブ名に置き換える．メモはセルの内容として構造に含めない．〔コード: write/changes.py の OPERATIONS・_compile_request・observed_rows・destructive・observe・default_choices・merge_loss_indices，write/formatting.py の condition・gradient，read/structure.py，read/compact.py，read/redact.py〕

Sheets APIで行えるが，変更案では当面扱わない操作を次に示す．どの操作も変更案の書式に置けず，`plan` が拒否する．削除の影響確認では，フィルタ，フィルタ表示，保護範囲，スライサーも引き続き影響先として調べる．

| 区分 | 操作 | 扱わない理由 |
|---|---|---|
| 共同編集と権限に影響する | 基本フィルタ，フィルタ表示，スライサー，既存の保護の変更（範囲，説明，編集者，保護しない範囲） | 他の人の表示や編集権限が変わる．確認画面で影響を示す方法と，承認の単位が決まっていない |
| 変わるセルが事前に確定しない | 範囲のコピー・貼り付け，切り取り・移動（`copyPaste`・`cutPaste`），検索と置換（`findReplace`），重複の削除，空白の除去，区切り位置 | 送信前に結果を予測して変更の前後を示す必要がある．置換は人がスプレッドシートで行う．検索は，セル共有の確認画面の検索提案（AIが条件を提案し，人が一致を確かめて共有する）で行う |
| APIで行えない | セルの上に置く画像，図形描画，スクリプトを割り当てたボタン，セルに結び付いたコメント，セルごとの編集履歴 | Sheets APIに手段がない．画像は `=IMAGE()` の数式として入力できる |
