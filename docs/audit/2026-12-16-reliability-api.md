# Sheets API 接続の検証（2026-12-16）

基準 `d1a5af830418a39304de1cb7a930f6216cbec223`．[総括](2026-12-16-reliability.md)の外部契約部分である．実ブック・認証情報・私的ログは使わず，公開仕様，ロック版の実装，合成リクエストと応答を照合した．

## 書き込み前の HTTP 400

**当日の原因は特定できない．削除用の4項目がAPIに存在しないという説明は誤りである．** 基準の親 `dfe8c23` では通常変更の最初の GET も削除用の大きなマスクを使い，コメントの取得を明示するクエリは削除時だけ付けた．基準では通常変更を分離した．この違いだけでは特定の項目・権限・組合せが 400 を発生させた証明にならない．取得の失敗と，更新リクエストに対する拒否は別である．

- [Discovery v4](https://sheets.googleapis.com/$discovery/rest?version=v4)（revision `20261209`）・[Sheet](https://developers.google.com/workspace/sheets/api/reference/rest/v4/spreadsheets/sheets)には `Sheet.drawings`，`embeddedImages`（いずれも読み取り専用），`commentAnchors` がある．画像はグリッド上に重ねたものを指す．あらゆる画像・書式の一覧ではない．
- [spreadsheets.get](https://developers.google.com/workspace/sheets/api/reference/rest/v4/spreadsheets/get) の `commentsViewMode` はクエリ，`Spreadsheet.commentsViewMode` は適用結果である．[コメントの仕様](https://developers.google.com/workspace/sheets/api/guides/comments)では既定は省略．`COMMENTS_VIEW_MODE_INCLUDED` を指定し，閲覧権限がなければ 403．[リリースノート](https://developers.google.com/workspace/sheets/release-notes)では REST の一般提供は 2026-09-30．MCP のプレビューとは別である．
- 旧マスクで 400 になったとの報告はあるが，元のサーバーの判定理由と実データは検証していない．[400 の説明](https://developers.google.com/workspace/sheets/api/troubleshoot-api-errors)だけでは誤ったパラメータを特定できない．旧マスクや権限を本番で総当たりしない．

## 接続経路と維持した境界

| 呼出元 | Google への要求 | 判定 |
|---|---|---|
| `access_scopes.fetch_tabs / fetch_book_info` | 管理画面用のタブ，サイズ，必要な場合だけブック名 | セルを要求しない |
| `structure.inspect_one / grid_payloads` | 構造，数式・エラー種別・入力規則，必要な見出し | GRID 以外はグリッド取得と区別．[フィールドマスク](https://developers.google.com/workspace/sheets/api/guides/field-masks)指定時は `includeGridData` に優先する |
| `review_cells.fetch_sheets / fetch_book_sheets / fetch_candidates`，`execution._sheet_ids` | タブ一覧，承認前の表示候補，見出しの取得元 | 範囲・ID・公開範囲は別々に判定．A1 のタブ名は引用し，名前中の単引用符を重ねる |
| `cli.target → changes.observe / snapshot` | 新規ピボット・通常操作は通常マスク．選択した行・列・タブ削除のみ構成物を追加．範囲別 GET も削除対象を含むときだけコメント位置を追加 | 各応答のファイル ID と一意なタブの ID・名前を照合．対象は明示的な GRID のみ．ゼロ起点や末尾空セルの省略を許し，別ブック・不足ブロック・対象外の取得は拒否する |
| `cli.apply_once → send_batch → google.batch_update_bytes` | 承認済みの UTF-8 JSON を1回の [batchUpdate](https://developers.google.com/workspace/sheets/api/reference/rest/v4/spreadsheets/batchUpdate) で送る | 送信直前にも同じ観測を行い，対象・内容・採番を再照合する．応答のブック ID・replies の個数・順序・種類と発行 ID を確認できない場合は不明．再送しない |

通常・人の確認・自動適用・ローカル受信側は同じ接続先実装を用いる．GAS はファイルの処理であり Sheets 更新ではない．

- [gspread 6.2.1 の実装](https://github.com/burnash/gspread/blob/v6.2.1/gspread/http_client.py)では `fetch_sheet_metadata` は `params` 未指定時だけ `includeGridData=false` を補い，指定されたパラメータはそのまま GET に渡す．`batch_update` は辞書を再シリアライズするため，本物の書き込みでは使わない．
- `google.reader` は spreadsheets.readonly，`writer` は spreadsheets のみを要求する．読み取りクライアントで 429/500/502 に最大5回の追加待機付き再試行．構造取得の自動分割は別で，大範囲の 503/504・タイムアウト時が対象．書き込み前 GET は writer 側であり，これらの再試行を共有しない．接続10秒・読み取り200秒は通信上のタイムアウトで，処理全体の締切ではない．
- `uv.lock` の google-auth 2.63.6（`google/auth/transport/requests.py` の `AuthorizedSession.request`），requests 2.34.2，urllib3 2.8.1 を照合．認証更新用の通信と更新本体を区別する．送信側は `max_refresh_attempts=0`，`allow_redirects=False`，既定アダプタのリトライ0．401・307・タイムアウトで更新を再送しない．
- [Request](https://developers.google.com/workspace/sheets/api/reference/rest/v4/spreadsheets/request)・[Response](https://developers.google.com/workspace/sheets/api/reference/rest/v4/spreadsheets/response) と照合．`appendCells` は適用時の最終データ行の後ろ，`updateCells.range` は未指定部分を消去し得るため差分の穴を覆わない．このツールが送る更新群は順序つきで一括適用されるが，共同編集との比較更新ではない．コメント更新は送らない．[利用上限](https://developers.google.com/workspace/sheets/api/limits)の 2 MB は推奨，2,000,000 B・2,000 操作の停止は本実装の送信方針である．

## 再現結果と修正

1. 基準の `cli.target`・`changes.snapshot` は取得したブックの ID を求めず，削除の範囲別 GET はモードを照合しても位置を取得しなかった．`Sheet.developerMetadata` と行・列別の `DimensionProperties.developerMetadata` も別物だった．再照合の最後の応答だけブックを変える，コメント位置を増やす，削除行にメタデータを置く，の各条件で合成送信点に到達した．修正後はどれも送信予約前に停止する．コメント本文や行・列のメタデータ値は不要で，位置とメタデータ ID だけを求める．
2. `validate_destructive_structure` は [DimensionRange](https://developers.google.com/workspace/sheets/api/reference/rest/v4/spreadsheets/other#DimensionRange) を GridRange として解釈し，離れた行・他軸まで拒否した．同じ軸の半開区間で比較し，グループ [2,4) の場合は3・4行目だけを止める．[グラフ](https://developers.google.com/workspace/sheets/api/reference/rest/v4/spreadsheets/charts) とスライサーは配置位置だけでは不十分である．配置先が範囲外でも，別タブからの `sourceRange.sources` や `spec.dataRange` が削除対象にかかれば停止する．
3. 日本語を含む100文字のタブ名，30個の範囲で，30件・200,000セルの制限だけでは GET URL が合成ホストで 27,776 B になった．[Google の HTTP ガイド](https://docs.cloud.google.com/apis/docs/http)の実用上の目安 16 KB を考慮し，反復 `ranges` をエンコード後 12,000 B で区切った．同じ条件で 12,215 / 12,224 / 3,971 B．更新は同じ30操作・6,166 B の1回分のままである．当日のメタデータ GET は範囲を伴わず，これを当日の原因とはみなさない．

## 再検証と限界

- `uv run --locked --no-sync python -m unittest discover -s tests -p 'test_sheets_contract.py'` と同じ形式で `test_changes.py`，`test_write.py`，`test_sparse_budget.py` を実行する．[契約試験](../../tests/test_sheets_contract.py)は通信直前に止めたロック版の GET と，公開 Discovery の[投影](../../tests/fixtures/sheets-get-20261209.json)を用いる．通常の試験はネットワーク不要．投影更新時は公開仕様の版と差を確認し，GET の query パラメータとグローバルな fields，各対象 schema の全 properties から配列なら items，それ以外なら自身の `$ref` または `type` を採る．基準は前記 revision，取得時原文の SHA-256 は `905d677826decf662bc05b0b387efa6e56c1debb10cfbbc7f2b6e460848d9c04`．
- 追加の一時検証で，変更案の生成する17種のリクエスト（末尾への挿入を含む）と成功応答例について56スキーマの項目・型・列挙値，更新マスク7経路を照合した．`addSheet`，`addChart`，`addNamedRange` 以外の14種では空の返信オブジェクトを用いた．これは全値域や実サービスでの受理を証明しない．
- コメント位置は範囲内のアンカーに限る．空の繰り返し項目は返らない場合があり，サービスが項目を黙って省略した事実を検出する一般的な手段はない．[他のプロジェクトだけに見えるメタデータ](https://developers.google.com/workspace/sheets/api/guides/metadata)，別セルや外部ファイルの数式，すべてのピボットの入力元，通常書式，最終照合後の変更までを保証しない．この確認を完全なバックアップとみなさない．
- 実機での受入は[人による専用試験ブックの手順](2026-12-16-reliability.md#実環境での受入試験)に従う．同じ合成入力で通常変更，構造削除なしの対照，削除範囲にアンカー等があるもの，権限不足を分ける．取得失敗なら応答の段階・HTTP 状態・非機密の種別だけを記録し，更新を送らない．
