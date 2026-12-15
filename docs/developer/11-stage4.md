# 11｜統合検証・性能・出荷ゲート

[変更と試験の対応](10-stage4.md)．2026-12-15，ローカル作業ツリー．実データ，実運用DB，実GAS原本は使っていない．

## 再実行

Windows NT 10.0.29716，PowerShell 7.6.11，CPython 3.14，Tk 9.0.4．Linux は Arch Linux on WSL2 6.18.58.1-microsoft-standard-WSL2，UID 65534，一時HOME，CPython 3.14.10，uv 0.13.15，PowerShell 7.4.19，WSLg．監査コミットのgit archiveに今回の製品コード・テスト・開発資料を重ね，Linuxファイルシステム内で実行した．別ユーザー間でのファイル共有は行っていない．

```sh
uv sync --locked
uv run --locked --no-sync python -m unittest discover -s tests -v
uv audit --locked
git diff --check
```

Linuxでは試験プロセスの起動前に各umaskを設定する．製品はumaskを変更しない．発見数はunittestが報告するRanで，skipを含む．個別の行末のokは進捗出力が混じるため集計に使わない．

入力の再確認を実装した段階で，予約所有者の取得，部分選択fixture，ガード引数宣言，受信モックの不一致を検出して修正した．Linuxでは試験が成功しても過去のTk変数の解放が送信スレッドで起きる例外がログに残った．許可取得関数を破棄し，過去の循環参照を送信前にUIスレッドで回収するよう変更した．

## R10 最終結果

|環境|発見|実行（skip除外）|成功|失敗|エラー|skip|時間|
|---|---:|---:|---:|---:|---:|---:|---:|
|Windows|544|543|543|0|0|1|114.407 s|
|Linux 022|544|544|544|0|0|0|73.885 s|
|Linux 077|544|544|544|0|0|0|72.177 s|

Windowsで除外されたのは test_private_candidate_modes_hold_under_umask_022_and_077 だけで，Linuxで実行した．最終ログにTk解放時のTracebackは残っていない．WSLで非特権ユーザーのsystemdセッション開始警告が出たが，試験は完走し，表示環境によるskipもなかった．

uv sync --locked は23パッケージを確認．uv audit --locked は19パッケージで既知の脆弱性・問題のあるプロジェクト状態の報告なし．git diff --check と新規テキストの行末空白検査も合格．R1–R9のローカル実装とオフライン試験を完了し，独立再評価に進める．本番利用の判定は末尾の条件に従う．

## 独立証拠と障害試験

- 監査版のLinux GAS試験52件では022で25件失敗，077で全件成功を再現．入れ子の親を個別作成する修正を経て両モードで検証した．
- 第四次添付の independent-functional.py で20，29，30，190，200列の先頭矩形は順に4,000，3,480，3,600，3,800，4,000セル．600段までの式が返り，別ブックの同値追記は各1送信．ACK後の記録失敗は1送信のまま applied_unrecorded，HISTORY_PENDING，再試行不可．named-range-review.py は変更・解除ともレビュー生成に成功．監査版の再現記録は07・09を参照．旧スクリプトが固定するスキーマv4，失敗時の旧終了値，v1投影は新仕様の合格基準に流用しない．
- test_auto ではACK時に接続をquery_onlyに切り替え，通常記録・障害記録がともに不能でもCLI終了3と適用済み案内を確認．再起動後は DISPATCHING で保守的に停止し，送信は合計1回．拒否時の二重障害，部分選択，許可保存，通信不明も別々に検査．
- test_publication は独立したSQLite接続で取消先行と公開先行を検査．確定証跡の更新をトリガーで失敗させ，公開ファイルと未解決意図の両方が残ることを確認．構造・見出し・セル・GASのv2参照は実ファイルのSHA-256と照合．test_typed_results は旧受信側，能力照合，応答欠落と再送禁止を検査．
- test_access の旧版fixtureとv4からの所有ブック補完，旧予約の保全，途中失敗時のrollbackを対象とした．候補の確定後に記録を故障させる試験は実電源断を模擬しない．
- 開発中に旧コメント応答fixture，旧予約の再確認，公開名形式と合成fixtureの不一致を検出して修正した．途中の件数や個別の画面なし実行は最終集計に合算しない．

## 合成性能

Windowsで外部API待ち時間を除外．各行内で入力を統一した．異なる計測経路や過去のLinux実測値と絶対時間を混ぜない．

|対象|06887962|5ea19a28|修正後|
|---|---:|---:|---:|
|5,000式，200タブ，500名称，7回中央値|27.169 ms|1,191.000 ms|57.649 ms|
|10万行×10列，タイル照会|1,255,000|632,500|9,750|
|20万行×10列，タイル照会|5,010,000|2,515,000|19,500|
|密更新1,000×20，compile・差分・符号化|57.729 ms|52.420 ms|31.517 ms|

- [数式](stage4-formula.md)は束縛を追加したため初期版より重い．同じカタログの反復索引構築を除いた．[取得計画](stage4-cells.md)は250／500矩形を維持し，照会数は2倍の入力に対して2倍．[密更新](stage4-sheets.md)は各版1要求833,169 B．現行の承認処理だけの測定は別掲し，旧版全体の速度とはしない．
- benchmarks/sparse_writes.py の縞状入力は基準10,000要求2,077,844 Bから10要求521,564 B，tracemallocピーク13,360,894→4,012,856 B．小入力は1要求2,545 Bでピーク6,028→12,013 B．市松は上限拒否で成功性能に数えない．削除は2観測合計42 GET．
- benchmarks/gas_chains.py は512件一致．通常2.93→2.85 ms，連結1,658.55→16.96 ms，1,534ノード．再現用の他のスクリプトは benchmarks/formula_catalog.py，cell_read_plan.py，dense_write_stage4.py．

## 画面と出荷条件

Windowsで tests/_manage_ui_probe.py，test_native_review.py，test_candidate_view.py を実行．F5継続，切替保存，競合時の草稿保持，履歴，破棄，差分検索を検査．Tk scaling 1.334で1万セルの構築204.6 ms，初回描画546.0 msの単回測定．並行処理時には845 msの例もあり，応答時間の上限を保証しない．[値・空欄・取得失敗・未取得](screens/cell-states.png)，[1万セル](screens/sheets-10000.png)，[GAS最終差分](screens/gas-final.png)，[期限](screens/policy-expired-permission.png)，[未解決履歴](screens/permissions-unresolved-history.png)，[競合草稿](screens/permissions-conflict-draft.png)．

|ゲート|判定と次の確認条件|
|---|---|
|Google Sheets|未検証．承認された専用合成ブックでコメントあり・なし・権限不足，操作別ACK，別クライアントの途中編集を確認する．最終GETとPOST間の競合は残る．|
|別主体と実機ACL|未検証．別主体への公開は有効化しない．専用アカウントでstageとarchiveの読取不能，公開直後の許可範囲，Windows継承とPOSIX ACL，旧世代の残存を確認する．同一主体試験では隔離を証明できない．|
|移行と復旧|合成DBのみ．[停止・バックアップ手順](integration-db.md)に従い，複製の復元と予約・候補・公開世代の照合後に判断する．実電源断，破損媒体は未検証．|
|GUI|Windows実画面とWSLgのTk試験の範囲に限る．独立Linuxデスクトップ，全倍率，IME変換，支援技術，高コントラストと実際の保護ハーネスでの利用は別途実機確認する．|
|本番・公開リリース|保留．実API・隔離・運用移行の未検証条件が残る．push，PR，リリースなし．|
