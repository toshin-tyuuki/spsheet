# spsheet

GoogleスプレッドシートのURLと依頼内容をAIに伝えて，数式の調査やシートの編集を頼める．Codex，Claude Code，Antigravityに対応する．

## はじめに

[読み取りの準備](docs/user/getting-started.md#setup)を済ませ，**spsheetフォルダをAIで開く**．[同梱のスキルと実行前フックを確認](docs/user/agent-installation.md)したら，URLと依頼内容を伝える．

編集も頼む場合は，次のどちらかを選ぶ．

| 使い方 | 初回の準備 | 変更するとき |
| --- | --- | --- |
| 画面で変更案を受け取る | [受信画面を設定する](docs/user/auto.md) | 受信画面を開いて依頼する．初期設定では毎回確認し，繰り返す操作は自動化できる |
| 提案ファイルを自分で開く | [手動適用を設定する](docs/user/write.md#初回の準備) | 人が `spsheet-write apply` で提案を選び，確認して適用する |

## 分析を案件ごとに分ける

> 「売上集計」を新しく作って，このスプシと前月分の集計方法を比較して．

AIは[分析プロジェクト](docs/user/projects.md)を作り，調査結果やメモを `projects/売上集計/` にまとめる．次回は「売上集計の続き」と伝える．別の会話で別案件を進める場合も，AIで開くフォルダはspsheetのままでよい．

## AIに調査を頼む

> このスプレッドシートで，月別の売上をどのように集計しているか調べて．

AIは許可されたファイルの構造と数式を自動で取得する．セルの値も必要なときは，[確認画面](docs/user/getting-started.md#cells)で共有するセルを選び，保存したファイルの場所をAIに伝える．

## AIに変更を頼む

> 「受付」タブを作って，受付日と担当者を入力できるようにして．進捗は未着手・対応中・完了から選べるようにしたい．書く前に見せて．

受信画面を使う場合は，変更内容を確認して適用するか，今回は見送るかを選ぶ．「変更案だけ作って」と伝えれば，提案の保存までで止まる．[ピボットテーブルを作る例](docs/user/analysis-sheet.md)も参照．

## 自分で構造を取得する場合

```text
uv sync --locked
uv run --locked --no-sync spsheet-read structure スプレッドシートID -o output/structure.json
```

全シートの数式，エラー種別，入力規則，条件付き書式，名前付き範囲，シート間の依存関係が，`output/structure.json` に入る．コマンドはWindows（PowerShell）とmacOS・Linuxで共通である．初めて使う場合は，[はじめての使い方](docs/user/getting-started.md)から読む．

読み取りコマンドの旧名 `spsheet-get` も使える．オプションと出力形式は[読み取りリファレンス](docs/user/reference.md)を参照．

## 出力に入るもの

- 数式は，相対参照をそろえて同じ形をまとめる．エラーは種別と範囲だけで，メッセージは取得しない．
- 通常セルの入力値と計算結果は取得しない．見出しなどの値が必要なときは，人が `--header` で範囲を指定するか，`review-cells` で選ぶ．
- 数式内の文字列・URL，入力規則・条件付き書式の条件値，スプレッドシート名，シート名，名前付き範囲名，数式が参照するシート名，`IMPORTRANGE` の参照先IDは，そのまま出力する．人名などが含まれ得るので，共有する前に確認する．

自動実行を使う前に，[実行前フックの動作と制限](docs/user/agent-installation.md#hooks)を確認する．

[目的別の文書一覧](docs/README.md) · [開発者ガイド](docs/developer/README.md)
