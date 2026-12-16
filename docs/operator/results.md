# コマンドの結果と照合

`spsheet-read request <種類>` と `spsheet-write plan` に `--result-format=json`（または `--result-format json`）を付ける．`request <種類>` または `plan` の後，オプション終端の `--` より前に置く．ヘルプ表示には付けない．無指定なら人向けの表示になる．`show --json` は別の機能である．

```json
{"schema":"spsheet.result/6","command":"write","request_ref":"R-0123456789abcdef0123456789abcdef","status":"unknown","phase":"terminal","effect":"unknown","history":"unverified","retryability":"never_same_attempt","safe_next":"ask_human_reconcile","selected_count":0,"unselected_count":0,"grant_result":"unchanged"}
```

公開済み成果物を含む結果の例を示す．

```json
{"schema":"spsheet.result/6","command":"read","request_ref":"R-0123456789abcdef0123456789abcdef","status":"artifact_released","phase":"terminal","effect":"published","history":"recorded","retryability":"never_same_attempt","safe_next":"use_public_artifact_ref","selected_count":0,"unselected_count":0,"grant_result":"unchanged","public_artifact_ref":{"project":"案件A","scope":"structure","locator":"data/structure-20261215-123456-123456.json","sha256":"0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"}}
```

標準出力は1行のJSON．送信前に標準エラーに出る `request_ref` と結果の番号を照合する．これは検索用の乱数で，承認・再送・履歴閲覧権限には使えない．本文と実行者専用のパスは含まない．部分適用の確定時は原案の操作番号だけを返し，操作内容は返さない．

形式は `spsheet.result/6` だけである．受信方式では送信側と受信側が同じ版である必要がある．異なる版の受信側には，表示形式にかかわらず業務依頼を送らず，`unsupported` を返す．受信側も版のない依頼を実行しない．

確定した公開成果物がある場合は `public_artifact_ref` に案件名，範囲，案件内の場所（locator），SHA-256を含める．`release_handle` はGAS世代IDの照合用で，これだけからファイルの場所を推測しない．

`applied_subset` は原案 `changes` の1始まりの番号を昇順で `applied_ops` に返す．例として3件中 `[2]` なら1件目と3件目は未選択．選択した操作内で既に一致したセルは送信を省略する．選択件数，原案件数，番号が矛盾する応答は結果不明とする．結果が不明な場合に選択件数から適用を推定しない．

### 段階と理由

失敗した段階が分かる場合の `stage` と，対象数を定義できる場合の `proposed_count` は任意項目である．`phase=terminal` は処理結果の終端を示し，`stage` とは別である．段階は受付・履歴準備・取得準備・確認・直前照合・送信・公開・結果照合のいずれかで，無い場合は推測しない．`reason` は固定コードであり，APIの例外文や内部値は含まない．

書き込みで「未承認」の場合は選択・未選択を数えない．セル共有では `selected_count` は実際の公開数，`unselected_count` は提案のうち公開されなかった座標数．明示的に共有された空欄も公開数に含む．未共有セルの値や空欄・未取得の内訳は返さない．人が提案の外を指定すれば，公開数は元の提案数を超えることがある．

人が明示して通知した却下だけを `denied_cells` で返す．各要素は [1始まりの提案番号，セル番地] で，例えば `[[2,"B3"]]` は2件目の `--suggest` のタブのB3を表す．重なる場合は最初の提案番号を使う．却下は `unselected_count` の内数で，共有と同時なら `artifact_released`，却下だけなら `declined` になる．通知がない座標を却下と推定しない．通知は今回限りで，今後の許可設定は変わらない．

再確認の条件を判定した `retry_available` のときは `history=not_asserted`，`safe_next=ask_human_review`．既知の履歴を解決すべき重複や，結果不明の場合は `ask_human_reconcile`．どちらも同じ試行をAIが再送できない．

失敗時に理由が分かる場合は `reason` が付く．試行が記録された場合は管理画面でも理由を確認できる．送信前の引数検証では試行は記録されない．理由がないことは再送の許可を意味しない．

|reason|意味|
|---|---|
|forbidden|許可設定で禁止|
|google_bad_request / google_auth / google_permission / google_not_found / google_rate_limit|Google APIの HTTP 400 / 401 / 403 / 404 / 429|
|google_server / google_other|Google側の 5xx／その他の応答|
|connection|Googleとの通信失敗|
|review_ui|確認画面を開けない|
|history_db|履歴DBの読み書き失敗|
|write_arguments_invalid|変更案の保存・送信前の入力検査で停止．安全な修正条件は下記を参照|
|read_arguments_invalid|読み取り依頼の送信前に引数検証で停止．下記の `correct_arguments` の条件を確認する|
|request_invalid|依頼・変更案の形式や指定値が不正．案を修正する|
|target_changed|対象のタブ・範囲が見つからないか，現在の構造と一致しない．構造を取り直して案を確認する|
|manual_review_required|計算結果や構成物など，変更の影響を確認できない．人がシート上で確認する|
|policy_changed|確認中に許可・開示設定が変わったか期限切れ．人が許可を確認する|
|gas_patch_mismatch|GASの変更前の文字列が共有版にない・一意でない，または対象ファイルが合わない．最新の共有から案を作り直す|
|retry_available|同じ案に適用・候補出力のない履歴があり，`safe_next=ask_human_review` なら，人が `spsheet-write retry` で新たに確認できる．`ask_human_reconcile` なら先に照合する．以前の停止位置や，今回が再送されたことは意味しない|
|already_submitted|同じ変更案を受付済み．以前の試行を人が照合する|
|cells_release_mismatch|共有セル・見出しの照合失敗．再公開せず人に記録の確認を依頼する|
|gas_release_missing / gas_release_acl / gas_receipt_missing / gas_history_unconfirmed / gas_release_mismatch|GAS照合の失敗．有効世代なし／アクセス制限を確認できない／共有記録なし／履歴未確定／内容不一致|
|protection / interrupted / local_io|保護状態を確認できず受付停止／中断／ローカル入出力失敗|
|selection_changed / observation_changed / payload_mismatch / approval_mismatch|選択／観測前提／送信内容／承認表示・注意事項の不一致．再レビューが必要|
|gas_plan_stale / gas_source_changed / gas_redaction_changed / gas_candidate_acl / gas_publish_volume|旧世代の計画／原本の変化・照合不能／伏せ方の不一致／候補のアクセス制限／配置先が別ボリューム|
|internal|内部エラー．実行者が `errors.log` に記録があるか確認する|

`locator` は案件フォルダからの相対パスである．成功結果に含まれる場合だけ，同じ案件内の共有済み成果物を特定する．`header`・`cells` は[共有記録との照合](cells.md#保存されたセルの取り込み)を経て利用し，`gas` は[照合済みの世代](gas.md#共有済みの内容を使う前に)だけを読む．`scope` ごとに `structure` は `data/structure-YYYYMMDD-HHMMSS-ffffff.json`，`header` は `shared/header-YYYYMMDD-HHMMSS-ffffff-<10桁小文字16進数>.json`，`cells` は安全な1ファイル名の `shared/<name>.json`，`gas` は `sources/<label>/releases/rel-<32桁小文字16進数>` に限る．全パス要素と案件名も検証する．`scope` と `sha256` を合わせて対象を確認し，人が明示した案件の中でのみ利用する．公開証跡が未確定，履歴が未確定，拒否の場合はlocatorを返さない．

|終了|status|意味と次の行動|
|---|---|---|
|0|proposal_saved / no_change|提案の保存のみ／差分なし．送信済みとは扱わない|
|0|applied / applied_subset|適用済み／選択分だけ適用済み．applied_ops と原案を照合する|
|0|gas_candidate_exported|非公開の候補を出力した．原本と公開版は未変更|
|0|artifact_released / verified|共有結果の確定／照合のみ|
|1|not_sent / connection_unconfirmed|設定上の未送信／接続状態を確認できず業務要求を未送信．処理中と断定しない|
|1|declined / rejected / duplicate / unsupported|見送り，拒否，重複停止，受信側の版の不一致．重複時は以前の実行結果を人が照合する|
|2|invalid|引数・提案形式を確認する|
|3|unknown / publication_unknown|反映先・履歴，または可視化の有無と現行の公開版を人が照合する|
|3|applied_unrecorded / exported_unrecorded / published_unrecorded|反映，候補出力，公開のいずれかが済み，履歴や索引が未確定．再実行しない|
|4|busy|実行の排他競合．自動で再送しない|

`command` は read または write，`phase` は terminal．`effect` は none，applied，exported，published，unknown，possibly_visible．`history` は recorded，unverified，not_asserted．`selected_count` と `unselected_count` は対象件数．操作種別ごとの意味は上記を参照．`grant_result` は unchanged，saved，conflict，failed で，今後の許可の保存結果を表す．競合や失敗は今回の成功を取り消さない．

照合番号が一致し，読み取りの `command=read` と `reason=read_arguments_invalid` または提案作成の `command=write` と `reason=write_arguments_invalid` の組に加え，`status=invalid`，`stage=prepare`，`safe_next=correct_arguments` がそろった場合に限り，送信前の引数不備として扱う．任意の `hint`，標準エラーと種類別の `--help` で原因を確認し，委任範囲内で修正した新しい依頼を出せる．フックの拒否は対象外である．

同じ試行は再送しない．`safe_next` は correct_arguments，none，ask_human_review，ask_human_reconcile，update_receiver，use_public_artifact_ref のいずれか．不正な形式，未知の状態，番号不一致，通信断では再実行せず人に確認する．受信方式で接続や結果を確認できない場合も，別の形式や直接実行に切り替えない．接続待ちのタイムアウトは，受信側が他の依頼を処理しているときにも起こる．受信側との対応確認の手順は[受信方式の設計](../developer/on-demand.md#任意の受信方式)にある．
