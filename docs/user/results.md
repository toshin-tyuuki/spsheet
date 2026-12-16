# コマンドの結果と照合

`spsheet-read request <種類>` と `spsheet-write plan` に `--result-format=json`（または `--result-format json`）を付ける．位置は `--` より前ならどこでもよい．無指定なら人向けの表示になる．`show --json` は別の機能である．

```json
{"schema":"spsheet.result/1","command":"write","request_ref":"R-0123456789abcdef0123456789abcdef","status":"unknown","phase":"terminal","effect":"unknown","history":"unverified","retryability":"never_same_attempt","safe_next":"ask_human_reconcile","selected_count":0,"unselected_count":0,"grant_result":"unchanged"}
```

公開済み成果物を含むv2結果の例を示す．

```json
{"schema":"spsheet.result/2","command":"read","request_ref":"R-0123456789abcdef0123456789abcdef","status":"artifact_released","phase":"terminal","effect":"published","history":"recorded","retryability":"never_same_attempt","safe_next":"use_public_artifact_ref","selected_count":0,"unselected_count":0,"grant_result":"unchanged","public_artifact_ref":{"project":"案件A","scope":"structure","locator":"data/structure-20261215-123456-123456.json","sha256":"0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"}}
```

標準出力は1行のJSON．送信前に標準エラーに出る `request_ref` と結果の番号を照合する．これは検索用の乱数で，承認・再送・履歴閲覧権限には使えない．本文，実行者専用のパス，選択した操作の番号は含まない．

確定した公開成果物がある場合は `spsheet.result/2` を返し，`public_artifact_ref` に案件名，範囲，案件内の場所（locator），SHA-256を含める．旧版の受信側を使う場合はv1になり，`public_artifact_ref` は含まれない．v1の項目と意味は変わらない．`release_handle` はGAS世代IDの照合用で，これだけからファイルの場所を推測しない．

`rejected` と `duplicate` には，v2で理由コード `reason` が付く場合がある．固定の語彙で，例外の文面や値は含まない．同じ理由は管理画面の試行の詳細と，人向け表示の「理由:」にも出る．

|reason|意味|
|---|---|
|forbidden|許可設定で禁止|
|google_bad_request / google_auth / google_permission / google_not_found / google_rate_limit|Google APIの HTTP 400 / 401 / 403 / 404 / 429|
|google_server / google_other|Google側の 5xx／その他の応答|
|connection|Googleとの通信失敗|
|review_ui|確認画面を開けない|
|history_db|履歴DBの読み書き失敗|
|precheck|送信前の照合で対象・許可・内容の不一致|
|retry_available|同じ変更案が送信前に停止済み．人が `spsheet-write retry` で再確認できる|
|already_submitted|同じ変更案を受付済み．以前の試行を人が照合する|
|gas_release_missing / gas_release_acl / gas_receipt_missing / gas_history_unconfirmed / gas_release_mismatch|GAS照合の失敗．有効世代なし／アクセス制限を確認できない／共有記録なし／履歴未確定／内容不一致|
|internal|内部エラー．実行者が `errors.log` を確認する|

`locator` は案件フォルダからの相対パスである．成功結果に含まれる場合だけ，同じ案件内の共有済み成果物を開く．`scope` ごとに `structure` は `data/structure-YYYYMMDD-HHMMSS-ffffff.json`，`header` は `shared/header-YYYYMMDD-HHMMSS-ffffff-<10桁小文字16進数>.json`，`cells` は安全な1ファイル名の `shared/<name>.json`，`gas` は `sources/<label>/releases/rel-<32桁小文字16進数>` に限る．全パス要素と案件名も検証する．`scope` と `sha256` を合わせて対象を確認し，人が明示した案件の中でのみ利用する．公開証跡が未確定，履歴が未確定，拒否の場合はlocatorを返さない．

|終了|status|意味と次の行動|
|---|---|---|
|0|proposal_saved / no_change|提案の保存のみ／差分なし．送信済みとは扱わない|
|0|applied / applied_subset|適用済み／選択分だけ適用済み．未選択件数を確認する|
|0|gas_candidate_exported|非公開の候補を出力した．原本と公開版は未変更|
|0|artifact_released / verified|共有結果の確定／照合のみ|
|1|not_sent / connection_unconfirmed|v2．設定上の未送信／接続状態を確認できず業務要求を未送信．処理中と断定しない|
|1|declined / rejected / duplicate / unsupported|見送り，拒否，重複停止，受信側の非対応．重複時は以前の実行結果を人が照合する|
|2|invalid|引数・提案形式を確認する|
|3|unknown / publication_unknown|反映先・履歴，または可視化の有無と現行の公開版を人が照合する|
|3|applied_unrecorded / exported_unrecorded / published_unrecorded|反映，候補出力，公開のいずれかが済み，履歴や索引が未確定．再実行しない|
|4|busy|実行の排他競合．自動で再送しない|

`command` は read または write，`phase` は terminal．`effect` は none，applied，exported，published，unknown，possibly_visible．`history` は recorded，unverified，not_asserted．`selected_count` と `unselected_count` は操作件数で，該当しない場合や決定前は0．`grant_result` は unchanged，saved，conflict，failed で，今後の許可の保存結果を表す．競合や失敗は今回の成功を取り消さない．

同じ試行は再送しない．`safe_next` は none，ask_human_review，ask_human_reconcile，update_receiver，use_public_artifact_ref のいずれか．不正な形式，未知の状態，番号不一致，通信断では再実行せず人に確認する．受信方式で接続や結果を確認できない場合も，別の形式や直接実行に切り替えない．接続待ちのタイムアウトは，受信側が他の依頼を処理しているときにも起こる．受信側との対応確認の手順は[受信方式の設計](../developer/on-demand.md#任意の受信方式)にある．
