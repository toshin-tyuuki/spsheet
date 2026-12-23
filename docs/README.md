# 文書案内

## 初めて使う

1. [導入と初期設定](user/agent-installation.md)　通常はAIに導入を頼み，画面の操作とGoogleの設定だけを人が行う．
2. [練習用の表で試す](user/quickstart.md)か，[手元のファイルで調査を始める](../README.md#普段の使い方)．どちらも，セルの値を渡さずに合計式を確認できる．

## 目的から選ぶ

| したいこと | 資料 |
| --- | --- |
| 数式や設定だけを調べる | [AIへの頼み方と確認画面での選び方](user/quickstart.md#project) |
| セルの値を選んでAIに渡す | [セルの選択と共有](user/cells.md) |
| AIの変更案を確かめてシートに反映する，取り消す | [変更案の確認と適用](user/write.md) |
| GASを調べてもらう，直してもらう | [GASソースの共有と変更](user/gas.md) |
| フォルダを丸ごと調べてAIに分析させる | [フォルダを調べてAIに渡す](user/inventory.md) |
| ファイルどうしの関係を図で見る | [相関図を作る](user/inventory-advanced.md#相関図を作る) |
| 確認の回数を減らす，AIの操作を禁止する | [許可を管理する](user/auto.md#許可を管理する) |
| AIに何が渡るかを知る | [AIに渡る情報](user/reference.md#disclosure) |
| 画面や文書の言葉を調べる | [用語集](user/glossary.md) |

## 困ったとき

| 状況 | 資料 |
| --- | --- |
| 変更が反映されたか分からない（**再送しない**） | [結果が分からないとき](user/auto.md#書き込みと結果確認) |
| 変更を適用する前に止まった | [適用前に止まったとき](user/write.md#適用前に止まったとき) |
| Googleに接続できない | [接続を確かめる](user/agent-installation.md#check) |
| 棚卸しの後，共有していないファイルも調べたい | [自分のログインで調べる](user/agent-installation.md#login) |
| AIの操作が拒否された | [操作が拒否されたとき](user/agent-installation.md#操作が拒否されたとき) |
| AIからの依頼だけが「履歴DBの保存先を開けない」（`history_access`）で止まる | [AIのサンドボックスを確かめる](user/agent-installation.md#sandbox) |
| 新しい版に更新する | AIに[更新手順](../SETUP.md#更新)を頼む |

## 管理者・詳しい利用者

- [鍵と実行環境を分ける](user/separation.md)
- [コマンドで取得・確認する，保存先](user/reference.md#人が取得して確かめる)
- [棚卸しの詳しい使い方](user/inventory-advanced.md)

## AIと開発者

AIは[実行AI用スキル](../.agents/skills/spsheet/SKILL.md)を入口とし，`operator/` の手順に従う．連携プログラムは[コマンドの結果](operator/results.md)の仕様に従う．

| 開発資料 | 内容 |
| --- | --- |
| [開発者ガイド](developer/README.md) | 開発環境，テスト，パッケージ構成，変更時の確認事項 |
| [システム仕様](spec/SPEC.md) | 機能ごとの仕様と検証の根拠 |
| [実行方式と許可判定](developer/on-demand.md) | 実行経路，許可・履歴，受信プロセス |
| [実行前フック](developer/hooks.md) | ハーネス別の設定と保護の範囲 |
| [GAS設計](developer/gas.md) | 原本保護，伏せる処理，仮名化，共有，候補出力 |
| [数式解析](developer/formula.md) · [構文](developer/sheets-syntax.md) | 参照の解決と測定方法 |
| [履歴DB](developer/integration-db.md) | 更新・復旧と重複防止 |
| [変更履歴](../CHANGELOG.md) | 利用者に影響する変更と移行方法 |
