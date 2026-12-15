# コマンドの結果と照合

`spsheet-read request <種類>` と `spsheet-write plan` の末尾に `--result-format=json` を付ける．無指定なら従来どおりの表示，受信方式は従来の `[code,message]` である．提案JSONはv1のままである．`show --json` は別のコマンドである．

```json
{"schema":"spsheet.result/1","command":"write","request_ref":"R-0123456789abcdef0123456789abcdef","status":"unknown","phase":"terminal","effect":"unknown","history":"unverified","retryability":"never_same_attempt","safe_next":"ask_human_reconcile","selected_count":0,"unselected_count":0,"grant_result":"unchanged"}
```

標準出力は1行のJSON．送信前に標準エラーに出る `request_ref` と結果の番号を照合する．これは検索用の乱数で，承認・再送・履歴閲覧権限には使えない．本文，実行者専用のパス，選択した操作の番号は含まない．GAS共有または照合の成功時に限り，`release_handle` に世代名（`rel-` と小文字16進数32桁）を返す．ファイル名や非公開パスは返さない．AIは場所を推測して探索せず，人が指定した共有結果に限って使う．

|終了|status|意味と次の行動|
|---|---|---|
|0|proposal_saved / no_change|提案の保存のみ／差分なし．送信済みとは扱わない|
|0|applied / applied_subset|適用済み／選択分だけ適用済み．未選択件数を確認する|
|0|gas_candidate_exported|非公開の候補を出力した．原本と公開版は未変更|
|0|artifact_released / verified|共有結果の確定／照合のみ|
|1|declined / rejected / duplicate / unsupported|見送り，拒否，重複停止，受信側の非対応．重複時は以前の実行結果を人が照合する|
|2|invalid|引数・提案形式を確認する|
|3|unknown / publication_unknown|反映先・履歴，または可視化の有無と現行の公開版を人が照合する|
|3|applied_unrecorded / exported_unrecorded / published_unrecorded|反映，候補出力，公開のいずれかが済み，履歴や索引が未確定．再実行しない|
|4|busy|実行の排他競合．自動で再送しない|

`command` は read または write，`phase` は terminal．`effect` は none，applied，exported，published，unknown，possibly_visible．`history` は recorded，unverified，not_asserted．`selected_count` と `unselected_count` は操作件数で，該当しない場合や決定前は0．`grant_result` は unchanged，saved，conflict，failed で，今後の許可の保存結果を表す．競合や失敗は今回の成功を取り消さない．

同じ試行は再送しない．`safe_next` は none，ask_human_review，ask_human_reconcile，update_receiver のいずれか．不正な形式，未知の状態，番号不一致，通信断では再実行せず人に確認する．受信方式でJSONを指定した場合だけ，業務要求の前に認証済みの別接続で `{"capabilities":true}` に対する対応版を確認する．旧版では未送信で停止する．送信後は従来形式や直接実行へ切り替えない．接続待ちのタイムアウトは他の要求を処理中でも起こり得る．
