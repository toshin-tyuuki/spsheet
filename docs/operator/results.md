# コマンドの結果と次の行動

`spsheet-read request <種類>` と `spsheet-write plan` には `--result-format=json`（または `--result-format json`）を付ける．位置は種類名または `plan` の後で，オプション終端の `--` より前とする．ヘルプ表示には付けない．無指定なら人向けの表示になる．`show --json` は別の機能である．

## 結果の読み方

開始時に標準エラーへ依頼番号 `R-…` が出て，終了時に標準出力へ1行のJSONが出る．依頼番号は検索用の乱数である．番号を知っていても，承認・再送・履歴閲覧の権限は得られない．結果には共有ファイルの本文，セル値，実行者専用のパスは含まれない．人が確認画面で入力した「AIへのメッセージ」は `feedback` に入る．

```json
{"schema":"spsheet.result/7","command":"read","request_ref":"R-0123456789abcdef0123456789abcdef","status":"artifact_released","phase":"terminal","effect":"published","history":"recorded","retryability":"never_same_attempt","safe_next":"use_public_artifact_ref","selected_count":0,"unselected_count":0,"grant_result":"unchanged","public_artifact_ref":{"project":"案件A","scope":"structure","locator":"data/structure-20261215-123456-123456.json","sha256":"0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"}}
```

`safe_next` に従う前に，今回の依頼に対する結果かどうかを次の条件で確かめる．

- `request_ref` が標準エラーの依頼番号と一致する．
- `schema` が `spsheet.result/7` である．
- `command` は `spsheet-read request` なら `read`，`spsheet-write plan` なら `write` である．
- `status` が下の表にある値である．
- `public_artifact_ref` を使う場合は，`project` と `scope` が依頼の案件と種類に一致する．

条件を一つでも満たさない場合，未知の値がある場合，応答が途絶えた場合は，`safe_next` に従わず，再実行もせず，人に照合を依頼する．

照合できたら，次の行動は `safe_next` で決め，`status`，`reason`，`stage` は人への説明と修正箇所の特定に使う．終了コード0だけで全件の適用や共有と判断しない．

| safe_next | AIが次に行うこと |
| --- | --- |
| `use_public_artifact_ref` | `public_artifact_ref` が示す成果物を[利用する](#共有成果物の利用) |
| `none` | 結果を報告する．送信や取得の追加は依頼に応じて判断する |
| `correct_arguments` | 送信前の引数・下書きの不備．[入力不備の修正](#入力不備の修正)に従い，修正した新しい依頼を出せる |
| `ask_human_review` | 処理は止まり，変更・共有はない．理由を人に伝え，人の判断を待つ．変更案の作り直しで解決する理由なら[作り直してよい](#変更案の作り直し) |
| `ask_human_reconcile` | 反映・共有・履歴のいずれかの結果が不明．再実行せず，人に管理画面の履歴と対象の照合を依頼する |
| `update_receiver` | 受信側の版が異なり，依頼は送られていない．人に送受信両側の更新と受信プロセスの再起動を依頼する |

どの値でも，同じ依頼をAIが再送することはない（`retryability=never_same_attempt`）．

## 状態と終了コード

|終了|status|意味|
|---|---|---|
|0|proposal_saved / no_change|提案の保存のみ／差分なし．送信済みとは扱わない|
|0|applied / applied_subset|適用済み／人が選んだ操作だけ適用済み|
|0|gas_candidate_exported|非公開のGAS候補を出力した．原本と共有した版は未変更|
|0|artifact_released / verified|共有結果の確定／共有記録との照合に成功|
|1|not_sent / connection_unconfirmed|受信プロセスへの接続設定の不備または送信データの上限（4,000,000バイト）超過で未送信／受信側の状態を確認できず未送信（受信側が別の依頼を処理中のこともある）|
|1|declined / rejected|人の見送り／禁止・検査・照合による停止|
|1|mixed|一部の変更を人が却下し，残りは適用・候補出力せずに閉じた（`denied_ops` が却下分）|
|1|duplicate|同じ変更案の受付済み記録があり停止．却下が理由なら `reason` は `vetoed`|
|1|unsupported|受信側の版の不一致．依頼は送られていない|
|2|invalid|引数または変更案の形式が不正，GASの共有元を特定できない|
|3|unknown / publication_unknown|反映・可視化の有無が不明|
|3|applied_unrecorded / exported_unrecorded / published_unrecorded|反映・候補出力・共有は済んだが，履歴未確定か索引を保存できなかった|
|4|busy|別の依頼が実行中で，この依頼は実行されていない|

終了コード3・4，打ち切り，応答途絶，送信後の番号の不一致では同じ依頼を出し直さない．`busy` で，実行中の依頼が自分のものなら，その完了を待つ．それ以外は人に状況の確認を頼む．`not_sent`・`connection_unconfirmed` では，人に受信プロセスの起動・状態の確認を頼む．送信データの上限超過（4,000,000バイト）による `not_sent` では，同じ内容を再送せず提案や対象範囲を分割する．人が対処を伝えた後は，同じ内容を新しい依頼として1回だけ実行できる．

その他の項目は次のとおり．

- `effect` は none，applied，exported，published，unknown，possibly_visible．`history` は recorded，unverified，not_asserted．`phase` は常に terminal．
- `grant_result` は今後の許可の保存結果（unchanged，saved，conflict，failed）で，競合や失敗は今回の成功を取り消さない．
- `stage` は止まった段階で，分かる場合だけ付く．admission（受付），history（履歴の準備），execute（実行），prepare（対象の取得・準備），review（確認画面），revalidate（適用直前の再照合），dispatch（Googleへの送信），publish（ファイルの配置），reconcile（結果と履歴の照合）．無い場合は推測しない．
- `proposed_count` は対象数を定義できる場合だけ付く．

### 件数と部分適用

書き込みの `applied_subset` では，人が選んだ操作の番号を，原案 `changes` の1始まりで昇順に `applied_ops` に返す．例えば3件中 `applied_ops: [2]`，`denied_ops: [3]` なら，1件目は未選択，2件目は適用済み，3件目は却下である．未選択の変更は自動で送信しない．選択した変更のうち既に一致していたセルは送信を省く．結果が不明な場合は選択件数から適用を推定しない．

承認前に止まった書き込みでは選択・未選択を数えない．セル共有では `selected_count` が実際に共有したセル数（明示的に共有した空欄を含む），`unselected_count` が提案のうち共有しなかった座標数である．人が提案の外も選べば，共有数は提案数を超え得る．

人が明示して通知した却下だけを `denied_cells` で返す．各要素は [1始まりの提案番号，セル番地] で，`[[2,"B3"]]` は2件目の `--suggest` のタブのB3を表す．重なる提案では最初の番号を使う．却下は `unselected_count` の内数で，共有と同時なら `artifact_released`，却下だけなら `declined` になる．通知のない座標を却下や空欄とみなさず，未共有の値も推測しない．通知は今回限りで，今後の許可は変わらない．

## 共有成果物の利用

`status` が `artifact_released` または `verified` の結果に含まれる `public_artifact_ref` だけを使う．`project`（案件名），`scope`，`locator`（案件フォルダからの相対パス），`sha256` を指定された案件内で照合し，場所を補ったり周辺のファイルを探したりしない．`release_handle` は共有したGASの版を照合するために使う．このIDだけでファイルを特定しない．共有の証跡が残らなかった場合や履歴未確定の場合，および拒否の場合は `public_artifact_ref` は付かない．

| scope | locator | 使い方 |
| --- | --- | --- |
| `structure` | `data/structure-YYYYMMDD-HHMMSS-ffffff.json` | [構造出力](read.md#出力を読む)として読む |
| `header` | `shared/header-YYYYMMDD-HHMMSS-ffffff-<10桁の16進数>.json` | [共有セル](cells.md#結果)として読む |
| `cells` | `shared/<ファイル名>.json` | 同上 |
| `gas` | `sources/<仮名>/releases/rel-<32桁の16進数>` | [共有記録と照合した版](gas.md#共有済みの内容を使う前に)として読む |

## 入力不備の修正

[今回の依頼の結果と確認できた](#結果の読み方) `safe_next=correct_arguments` の結果は，送信前に止まった入力不備である（`status=invalid`，`stage=prepare`，`reason` は `read_arguments_invalid` または `write_arguments_invalid`）．依頼は記録されず，Googleにも接続していない．任意の `hint`，標準エラー，種類別の `--help` で不備を確かめ，依頼の範囲内で修正した新しい依頼を出せる．同じ入力の再送や，終了コード2だけでの判断はしない．実行前フックの拒否はこの手順の対象外である．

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

## 見送り・却下・AIへのメッセージ

- `skipped_cells` は共有を見送った提案セルの位置を示す．形式は `denied_cells` と同じである．見送りの理由や未共有の値を推測しない．
- `denied_ops` は却下された変更を原案の1始まりの操作番号で示す．一緒に承認する単位の変更はまとめて却下され，含まれる操作番号がすべて入る．該当操作を再提案しない．`mixed` では `denied_ops` 以外の操作は見送りで，未送信である．
- `feedback` は同じ `request_ref` の確認画面から返る，任意の「AIへのメッセージ」である．各要素の `target` は依頼全体なら0，個別なら原案の提案範囲・操作番号（1始まり）で，`text` が本文である．新たな開示・変更の承認には使わない．`feedback` がなければ，メッセージはなかったものとして扱う．

## 受信プロセスを使う場合との関係

形式は `spsheet.result/7` だけである．受信プロセスを使う場合は送信側と受信側が同じ版である必要があり，異なる版の受信側には業務依頼を送らず `unsupported` を返す．受信プロセスで接続や結果を確認できない場合も，別の形式に変えたり，受信プロセスを通さずに実行したりしない．接続待ちのタイムアウトは受信側が他の依頼を処理しているときにも起こる．受信側との対応は[受信プロセスの設計](../developer/on-demand.md#受信プロセスを使う場合)にある．
