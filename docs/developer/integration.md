# 統合実装と受入記録

監査基準と着手時HEADはともに `06887962faebe90ed35f39eb98aae63f17b236af`．当初の未追跡 `docs/audits/` はそのまま保全した．以下は製品ツリーと合成試験の対応であり，本番の移行や出荷承認を表さない．

## 依存関係と監査指摘

|単位と設計|指摘|実装と受入条件|合成試験・状態|
|---|---|---|---|
|P0-A → D1/P1|H1 H2 H8 N2|差分の上書き数，追記混在の拒否，選択後の全tabsと元操作番号，手動選択前に未選択範囲を読まない|test_changes，test_auto，test_native_review．実装済み|
|D1/P1 → P5|M7 N4|構成物による削除停止，採番と観測と本文の固定，認証更新・リダイレクト時にも単発送信|test_write，test_changes，test_sparse_budget．[送信処理](integration-sheets.md)．通常書式・他ファイルからの参照は保証外|
|P0-B → D3/P3・U4|H3 H4 N5|原本を変更せず，合成後のバイト列を候補に固定．同名案件の分離と改行検査|test_gas_change，test_candidate_view．[候補](integration-gas.md)|
|P2 → D3/P3|M6 N1|非公開で検証し世代を追加．旧版を非公開にも複製．未確定世代が見え得る場合は次の公開を停止|test_gas，test_candidate_view．別主体の共有は未検証，利用不可|
|P0-C・U-P0|H7 U5 U8|数値だけの進捗，診断の固定分類，危険操作の既定除外，接続不要のhelp|test_progress，test_structure，test_write，test_typed_results．実装済み|
|D2/D4・P2 → U3|H5 H6 M5 N3 U6 U7|v4移行，版比較，失効，履歴確定後の許可，重複停止，草稿・履歴検索|test_access，test_auto，test_manage，test_on_demand．[移行と復旧](integration-db.md)|
|D5/P4|M1 M2 M3|ブック・タブ・範囲・epochの検査，非GRIDを分離，構文と束縛・依存・正規化の分離|test_structure，test_formula，test_sheets_syntax，test_compact，test_redact．[意味解析](integration-formula.md)|
|D6/P5・U2|M4 U3 U4|4,000セル予算，取得済み除外，キーボード矩形，A1草稿と表示範囲の分離|test_review_cells，test_on_demand．[セルと開示](integration-cells.md)|
|P1/P4 → D6/P5|M4|矩形圧縮，UTF-8送信予算，GAS走査の上限|test_sparse_budget，下記比較．合成確認済み|
|U-P0 → U1・U6|U1 U2 U5 U10|選択と比較を同じTkで遷移，終端で閉じる操作を待たず返却，検索と選択の分離|test_native_review，test_auto，test_write．[画面](integration-ui.md)．共通Shellを構造・セル・GASにも適用．環境別評価は一部|
|P2 → U5|M5 U2 U8 U9|副作用前の能力確認，型付き応答，照合番号，旧版維持，数式・設定・エラー等の節別ページング|test_receiver，test_typed_results，test_guard，test_show．[結果仕様](../user/results.md)|
|P6・U6|全件|全試験，文書，依存関係と差分の検査，実機・移行条件|Windows合成試験合格．環境別の出荷判定保留|

## 最終実行記録

2026-12-15，リポジトリ直下で実行．本番データ・本番DB・実シートを使わず，旧版の権限設定と未解決案件は合成fixtureで検証した．

|コマンド|結果|
|---|---|
|`uv sync --locked`|成功，23パッケージ確認|
|`uv run --locked --no-sync python -m unittest discover -s tests -v`|504件，98.113秒，失敗・エラー・skip各0．ログ上のTkコールバック例外も0|
|`uv audit --locked`|19パッケージ，既知の脆弱性・問題のあるプロジェクト状態の報告なし|
|`git diff --check`|終了0．Windowsの改行変換予告あり|
|`.venv/Scripts/python.exe tests/_manage_ui_probe.py`|合成DBの管理画面で草稿，F5，ブック切替，競合，未解決履歴，破棄を確認|

ピボット衝突試験ではモックの既存の `side_effect` が `return_value` に優先し，衝突対象のID 1が返らなかった．既存の副作用を外し，乱数呼出が2回，承認時と送信時のIDがともに2であることを検査した．管理画面ではTkの読取専用の分割方向を変更せず，同一の編集欄を幅に応じて再配置する．試行詳細は選択したIDで台帳を読み直し，その時点の状態別に復旧手順を示す．

## 測定条件

Windows NT 10.0.29716，PowerShell 7.6.11，uv 0.13.15，CPython 3.14.10，Tk 9.0.4．基準コミットの実装をGitから読み，同じ合成入力を与えた．所要時間はこの環境の標本であり，実APIの待機は含めない．

|比較|基準|変更後|
|---|---:|---:|
|小規模更新，符号化込み中央値|0.167 ms，2,545 B|0.152 ms，2,545 B|
|同上，Python割当ピーク|6,028 B|11,981 B|
|1,000行×20列の縞|10,000矩形，2,077,844 B|10矩形，521,564 B|
|同上，中央値・割当ピーク|64.038 ms，13,360,894 B|41.679 ms，4,012,800 B|
|同サイズ市松|10,000矩形，2,078,344 B|予算超過で送信前停止|
|GAS通常入力，中央値|4.442 ms|4.355 ms|
|GAS 256項連結，中央値|2,011.94 ms|20.19 ms，1,534走査|

`benchmarks/sparse_writes.py` と `benchmarks/gas_chains.py` を仮想環境のPythonで実行する．旧版比で小入力の割当が増加する一方，縞のピークは約70%減少した．400万セル削除の2回の観測はメタデータ込み42 GET．連結式は固定seedの512例で隠蔽結果を含めて一致した．書込は最大2,000要求かつ2,000,000 B，1区間50,000セル，1 GET 200,000セルまで．上限を超えた変更を複数POSTには分割しない．

`python tests/test_native_review.py` は合成1万セルの[実画面](screens/sheets-10000.png)を生成する．Tk scaling 1.334，1024×700で観測・コンパイル207 ms，そこから最初の描画完了まで427 ms（各1回）．A10000を検索した後も選択と送信予定の1万行は変わらず，送信0件．`python tests/test_candidate_view.py` は[候補差分](screens/gas-final.png)の改行・BOM表示，ページ移動，検索を検査する．通常のdiscoverでは画像を上書きしない．

## 設計上の注意と出荷ゲート

- Googleの[Sheetフィールド定義](https://developers.google.com/workspace/sheets/api/reference/rest/v4/spreadsheets/sheets)と[名前付き範囲の制約](https://support.google.com/docs/answer/63175?hl=ja)を参照した．ブック全体のサービス上限と新規タブのローカル予算を混同しない．実際の受理，更新競合，HTTP応答は専用の合成ブックで別途確認する．照合後からPOSTまでの同時編集は排除できない．
- 旧プロセスを停止してから移行する．隔離fixtureで移行と復元を確認しても，運用DBへは適用しない．送信後の不明案件を再試行や過去DBへの復元で解決しない．
- GASは確認済み世代の同じバイト列を検証・利用する．公開物の失効が過去の複製まで取り消すことはない．別OS主体での読取・変更・削除・親ディレクトリの差替え，READY中の不可視性，第三者拒否を実際に確認するまで，別主体への静的公開を有効にしない．
- Windows標準倍率の合成Tkとブラウザ試作の検証は別扱い．Linux，125/150/200%表示，実IME，NVDA・Orca，高コントラスト，旧実装の全画面同条件比較は未検証．640×480でも固定警告と操作を失わず，意図しない確定や選択の消失がないことを各環境で確認する．
