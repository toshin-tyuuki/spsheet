# 10｜第四次受入監査の修正実施記録

対象は 5ea19a280f7eaa87b08006c2ef4ebabf20340518．比較基準は 06887962faebe90ed35f39eb98aae63f17b236af．監査時点の設計を引き継ぎ，変更をローカル作業ツリーに適用した．下表の判定範囲は製品経路と合成回帰である．実環境の制約と最終件数は[11](11-stage4.md)を優先する．

|指摘・工程|原因と実装|回帰試験・詳細|
|---|---|---|
|A01 R1 H6 U7|core/access.py と permissions.py で PolicySnapshot の読取を一つのトランザクションにまとめ，表示した版で比較更新する．自然失効した未編集行を再付与しない．|test_policy_snapshot，test_policy_ui，test_manage，[権限](stage4-policy.md)|
|A02 R2 H5 H6 N1|read/publication.py の Publication が案件，保存先，内容のハッシュ，権限の基準と試行を関連付ける．execution.py で最終確認し，管理更新を排他したまま cell_exports.py でリンク，gas.py でrenameする．|test_publication，test_on_demand，test_typed_results|
|A03 R3 M5|write/engine.py で外部応答と履歴書込を分離．成功や確定拒否を二次障害で上書きしない．選択件数と今後の許可保存を独立に扱う．|test_auto，test_access，[台帳](stage4-ledger.md)|
|A04 R3 H3 H4|write/gas.py と core/access.py の gas_candidate_intents が出力より先にID・基準世代・全体ハッシュを固定．候補を原本へ自動反映しない．|test_gas_change，[候補](stage4-gas-candidate.md)|
|A05 R4 N3|Store.claim，claim_retry，reserve_owned が旧jobs，予約単独，両方の存在と所有試行を区別．v5移行時に所有者不明を解除しない．|test_access，test_auto，[移行](integration-db.md)|
|A06 R4 H2|append_semantic_key のv2にブックIDを含める．旧キーの未解決案件を照合し，帰属不明は停止する．同一内容の新規入力は人専用の claim_new_append で直前の適用済み試行を一度だけ指定する．|test_auto，test_guard，独立合成2ブック，[再入力](stage4-ledger.md)|
|A07 R5 M6|read/gas.py と write/gas.py で入れ子の各階層を私有モードで作成し，ファイルも個別検査．プロセスのumaskを変更しない．|test_gas，test_gas_change，Linux 022・077|
|A08 R6 H8 U5|write/changes.py の ReviewRow に元操作ID・役割・危険表示を保持．approval.py で表示情報を承認に結び付ける．|test_write，test_changes，[Sheets](stage4-sheets.md)|
|A09 R7 M1 M4 U3 U4|SelectionStore.plan で拡張後の面積を検査し，未処理位置を保持．cell_grid.py でホバーとフォーカスを分離．自動見出しにもブック・タブ・種別とepochの検査を適用．|test_review_cells，test_on_demand，[取得計画](stage4-cells.md)|
|A10 R6 M7|snapshot のメタデータと範囲読取にコメントを含むモードを要求．応答から確認できなければ停止．|test_changes，test_write|
|A11 R8 M3|read/syntax.py と formula.py で構文木の反復走査，カタログ索引，BoundFormula に統一．不明な参照を確定しない．|test_formula，test_sheets_syntax，test_structure，[数式](stage4-formula.md)|
|A12 R9 U2 U8 U9|core/outcome.py と receiver.py，auto/server.py，読書込CLIで事前交渉．v2の確定公開参照を案件とscopeごとに検証．接続未確認，未送信，受付競合，送信後不明を区別．|test_typed_results，test_publication，test_show，[結果仕様](../user/results.md)|
|A13 R9 U1 U6 U10|auto/cli.py と core/access.py で試行状態を優先し旧語彙の完全一致に限定．管理画面で照合番号をコピーし，候補，公開意図，確定証跡を区別．終了直後に操作不能になる導線を撤去．|test_manage，test_access，test_native_review|
|A14 R5 R2 N1|gas.py の公開manifestは非共有名・理由を出さず件数で示す．独立の私有複製と公開世代を分離．旧版の有効指定解除は既存コピーの回収を意味しない．|test_gas，test_publication|
|A15 R6 H8 N4|compile_changes はタブ削除・改名と数式入力の混在を両順序で拒否．core/google.py の batch_update_bytes は要求別の応答型と採番を検査．|test_changes，test_write，test_auto|

## 判断と保証範囲

- タブ名の変更による式の書換えをローカルで予測しない．間接参照もあるため，同一提案内に数式がある場合は独立に見える場合も含めて分割する．変更後のカタログで次の提案を作る．
- 公開意図を先にコミットし，最終ゲートの間だけ SQLite の書込ロックを保持する．配置成功を観測したプロセスは後続障害を published_unrecorded として返す．再起動時に未確定の意図だけが残る場合は可視性を推定せず照合する．未確定の所在は人の管理画面だけに表示し，AIへ渡さない．
- H1，H2，H4，H5，H7，M2，N2，N4，N5の既存保護は維持する．上書き，追記混在，原本不変，限定開示，非GRID，送信再試行禁止，案件・改行の試験を全体回帰に含める．OS隔離，複数GETの同時点性，Google側の条件付き更新，コメントの完全保全は保証しない．
