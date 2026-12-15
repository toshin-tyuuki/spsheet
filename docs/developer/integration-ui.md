# UI統合実装の記録

## 完了した変更

- 変更選択の一括操作名を「削除・消去を除いて選択」に変更した．危険操作を含む場合だけ選択肢の既定値を外し，既存値は次の画面で確認できると明記した．
- レビューの危険色は説明文の部分一致で付けず，操作種別が削除・消去である場合に限定した．値や目的文に「削除」等が含まれるだけでは危険色にならない．
- `Batch.overwrites` を差分で数えた件数として表示する．
- 一件の `review()` では `TaskReviewShell` の一つのTkウィンドウを選択画面と比較画面で使い回す．見送り・戻る・送信開始中の閉じる操作は既存のセッション結果に接続する．送信中は閉じる操作を無効にし，処理完了後は人が結果画面を閉じるのを待たない．結果・履歴・試行状態の確定後に，受信側が保持したTkウィンドウを破棄する．
- 比較行は画面あたり最大100行で表示し，前後移動と180 ms後の文字検索を追加した．絞り込みはページ表示だけに作用し，選択済み操作を変更しない．検索欄の編集は変数変更を監視するため，貼り付けでも再検索する．
- 画面はticketの固定`render_model`，警告種別，確認stampを表示する．権限更新が競合・失敗しても，Sheetsの適用済み結果と今後の許可保存状態を別々に知らせる．

## 検証

Windows，Python 3.14.10の仮想環境で次を実行した．

```text
.venv\Scripts\python.exe -m unittest discover -s tests -p test_changes.py -v
.venv\Scripts\python.exe -m unittest discover -s tests -p test_write.py -v
.venv\Scripts\python.exe -m py_compile packages/spsheet-core/src/spsheet_core/task_shell.py packages/spsheet-write/src/spsheet_write/cli.py
```

合成125セルのネイティブTk画面で，ページ1，ページ2，検索後の一件表示を確認した．画像は[1ページ目](screens/sheets-review-large.png)，[2ページ目](screens/sheets-review-page2.png)，[検索結果](screens/sheets-review-search.png)に保存した．検索「旧値 110」はA110の一行に絞られた．撮影コードは同じテストプロセス内でWin32 `PrintWindow`を呼び，タイトルを`spsheet-test-*`に限定し，HWNDの所有PIDとPython自身のPIDを一致確認している．

Windows，Python 3.14.10の仮想環境で`test_changes.py`，`test_write.py`，`test_auto.py`が成功した．`test_auto.py`はネイティブTk試験を有効にして全件を実行した．`test_review_window_outcomes_match_screen_result_and_history`は見送り・照合失敗・HTTP 400拒否・timeoutを検証し，`test_closed_result_view_after_dispatch_stays_unknown`は送信後に結果画面が閉じた場合の不明状態を検証する．比較ページの境界・検索は205行fixtureでテストした．画面幅640×480の合成画面では選択・比較・危険操作の確認ボタンまで操作できることを撮影で確認した．

結果メッセージも試験した．送信前エラーは「適用直前の照合または送信の準備に失敗しました．変更は送信していません」と表示し，HTTP 400は拒否内容を表示する．timeoutは結果確認が必要な旨を表示し，送信後の状態を「見送り」に分類しない．GUIは送信中に閉じられず，応答後は結果画面の閉じ操作を待たずに終了する．

総合試験ではuvのロック環境でネイティブTk試験も実行した．受信要求ごとに共通の `spsheet_core.task_shell.TaskReviewShell` がSheets変更，セル，構造，GAS共有・候補のTkウィンドウを管理する．権限と履歴は独立した管理画面である．

管理画面では680×440で対象追加・保存・履歴遷移・未解決の詳細を検査した．`tests/_manage_ui_probe.py` はコールバック例外を失敗として報告し，[草稿競合](screens/permissions-conflict-draft.png)と[未解決履歴](screens/permissions-unresolved-history.png)も撮影する．

## 未検証

CUA経由でPythonのTkウィンドウへ検索文字を入力する操作は「Computer Use was not approved to use python」と拒否されたため，再試行せず，同一プロセス内の合成Tkイベントで入力・描画・検索を検証した．Windows上の合成Tk画面で確認しており，Linux，Windowsの高DPI，IME，スクリーンリーダーは未検証である．
