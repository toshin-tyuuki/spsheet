# 停止の理由と対処

[結果](results.md)に `reason` があるとき，または入力不備で止まったときに，該当する項目を読む．

## 入力不備の修正

[今回の依頼の結果と確認できた](results.md#結果の読み方) `safe_next=correct_arguments` の結果は，送信前に止まった入力不備である（`status=invalid`，`stage=prepare`，`reason` は `read_arguments_invalid` または `write_arguments_invalid`）．依頼は記録されず，Googleにも接続していない．任意の `hint`，標準エラー，種類別の `--help` で不備を確かめ，依頼の範囲内で修正した新しい依頼を出せる．同じ入力の再送や，終了コード2だけでの判断はしない．実行前フックの拒否はこの手順の対象外である．

## 変更案の作り直し

`ask_human_review` のうち，次の理由は変更案自体の修正で解決する．AIは構造の取得や共有済みGASの照合で現状を確かめ，新しいファイル名で修正した提案を `plan` で保存できる．保存した提案を送るのは，人が送信を改めて求めた場合に限る．元の提案を同じ内容で送り直したり，出力名だけを変えたりしない．

- `request_invalid`：形式や指定値を直す
- `target_changed`：構造を取得し直し，タブ・範囲を確認する
- `gas_patch_mismatch`・`gas_plan_stale`：最新の共有を `--verify` で照合し，その内容から作り直す

`retry_available` は同じ提案の再確認が可能な状態で，人が `spsheet-write retry` で開始する．`selection_changed`，`observation_changed`，`payload_mismatch`，`approval_mismatch` も同じ提案のまま人の再確認で進められる．AIは再確認を開始しない．

## 理由

`reason` は固定コードで，APIの例外文や内部値は含まない．依頼が記録された場合は管理画面でも理由を確認できる．理由がないことは再送の許可を意味しない．

|reason|意味|
|---|---|
|forbidden|許可設定で禁止|
|vetoed|却下された／却下済みの操作・取得が含まれている|
|google_bad_request / google_auth / google_permission / google_not_found / google_rate_limit|Google APIの HTTP 400 / 401 / 403 / 404 / 429|
|google_server / google_other|Google側の 5xx／その他の応答|
|connection|Googleとの通信失敗|
|review_ui|確認画面を開けない|
|history_access|履歴DBの保存先を開けないか，書き込めない．AIのサンドボックスを疑う．[対処](#履歴dbで止まったとき)|
|history_version|履歴DBの形式が，このspsheetの版と合わない．[対処](#履歴dbで止まったとき)|
|history_db|履歴DBのその他の読み書き失敗|
|read_arguments_invalid / write_arguments_invalid|読み取り依頼・変更案の送信前の入力不備．[入力不備の修正](#入力不備の修正)|
|request_invalid|依頼・変更案の形式や指定値が不正|
|target_changed|対象のタブ・範囲が見つからないか，現在の構造と一致しない|
|manual_review_required|計算結果や構成物など，変更の影響を確認できない．人がシート上で確認する|
|policy_changed|確認中に許可やAIに渡す範囲の設定が変わったか期限切れ．人が許可を確認する|
|gas_patch_mismatch|GASの変更前の文字列が共有版にない・一意でない，または対象ファイルが合わない|
|retry_available|同じ案に適用・候補出力のない履歴がある．以前の停止位置や，今回が再送されたことは意味しない|
|already_submitted|同じ変更案を受付済み．以前の依頼を人が照合する．適用済みで，重ねると二重に反映される操作を含む場合もある|
|unresolved_write|同じスプレッドシートに，送信中か結果不明の変更が残っている．今回の変更案は送信も記録もしていない．人が管理画面で以前の依頼を照合し，結果を記録した後なら，同じ変更案を送れる|
|cells_release_mismatch|共有セル・行範囲の値の照合失敗．再共有せず人に記録の確認を依頼する|
|gas_release_missing / gas_release_acl / gas_receipt_missing / gas_history_unconfirmed / gas_release_mismatch|GAS照合の失敗．共有した版なし／アクセス制限を確認できない／共有記録なし／履歴未確定／内容不一致・共有元を特定できない|
|gas_source_mismatch|GASの配置フォルダが，登録したものと異なる．[人が配置フォルダを直す](gas.md#配置フォルダと登録が一致しないとき)．登録と履歴は変わっていない|
|protection / interrupted / local_io|保護状態を確認できず受付停止／中断／ローカル入出力の失敗|
|selection_changed / observation_changed / payload_mismatch / approval_mismatch|選択／観測前提／送信内容／承認表示・注意事項の不一致．人の再確認が必要|
|gas_plan_stale / gas_source_changed / gas_redaction_changed / gas_candidate_acl / gas_publish_volume|以前に共有した版に対する案／原本の変化・照合不能／伏せ方の不一致／候補のアクセス制限／配置先が別ボリューム|
|internal|内部エラー．実行者が `errors.log` を確認する|

### ファイルを読む権限がないとき

読み取りが `google_permission` か `google_not_found` で止まったら，対象のIDを確かめたうえで，人に次のどちらかを選んでもらう．AIは再試行しない．

- 対象のファイルを[サービスアカウントに共有する](../user/setup.md#share)
- [自分のGoogleログインで読む](../user/inventory.md#login)．フォルダの棚卸しで保存したログインがあれば，次の依頼で，人へ承認を求める画面が開く

`google_auth` は，サービスアカウントの認証の失敗か，棚卸しで保存したログインの期限切れを示す．後者なら，人が[同意し直す](../user/inventory.md#login)．

### 履歴DBで止まったとき

`stage=history` で `rejected` なら，処理は始まっておらず，シートの変更も共有もない．AIは再試行せず，次の内容を人に伝える．

- `history_access`：AIのコマンドを制限するサンドボックスが，ホームの `.spsheet-auto` への書き込みを止めている可能性がある．人の端末で `spsheet-auto manage` が普通に開くなら，その可能性が高い．人に[サンドボックスの対処](../user/agent-installation.md#sandbox)を頼む．履歴DBの移行や削除を勧めない．AIは保存先やサンドボックスの設定を変えない．
- `history_version`：人に `spsheet-auto check` の実行を頼む．移行が必要と表示された場合だけ，[移行手順](../developer/integration-db.md#更新時の手順)を案内する．
