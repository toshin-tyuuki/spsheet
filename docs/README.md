# spsheetの資料

使い方に迷ったら，AIに「spsheetの資料を確認して，今の操作を案内して」と頼める．画面の名前や表示されたメッセージを伝えるときは，鍵や個人情報を含めない．

## 初めて使う

1. [AIに導入を頼み，Googleに接続する](user/setup.md)
2. [練習用の表で，金額を渡さずに合計漏れを見つける](user/quickstart.md)

## 使い方

[売上管理の例](user/examples.md)では，AIへの頼み方と，回答や変更案を自分で確かめる方法を紹介する．

| したいこと | 操作の詳細 |
| --- | --- |
| 数式や設定を調べる | [AIに渡す情報を選ぶ](user/advanced/reference.md#disclosure) |
| 金額などを渡して検算する | [セルの選択と仮名化](user/cells.md) |
| 新しいタブに分析表を作る | [変更案の確認と取り消し](user/write.md) |
| 自動集計の仕組みを調べる | [Google Apps Scriptの共有と修正候補](user/gas.md) |
| フォルダ全体を調べる | [棚卸しと結果の共有](user/inventory.md) · [相関図](user/advanced/inventory.md#相関図を作る) |

## 必要なときに読む

- [困ったとき](user/troubleshooting.md) · [画面の用語](user/glossary.md) · [許可と履歴の管理](user/auto.md)
- [棚卸しの詳しい使い方](user/advanced/inventory.md) · [取得コマンドと保存先](user/advanced/reference.md) · [変更案のコマンド](user/advanced/cli.md)
- 更新するときは[変更履歴](../CHANGELOG.md)を確認し，AIに「SETUP.mdの更新手順に沿って進めて」と頼む．

## AIと開発者

シートを調べるAIは[実行AI用スキル](../.agents/skills/spsheet/SKILL.md)を読み，`operator/` の手順に従う．連携プログラムは[コマンドの結果](operator/results.md)の仕様に従う．

| 開発資料 | 内容 |
| --- | --- |
| [開発者ガイド](developer/README.md) | 開発環境，テスト，パッケージ構成，変更時の確認事項 |
| [システム仕様](spec/SPEC.md) | 機能ごとの仕様と検証の根拠 |
| [実行方式と許可判定](developer/on-demand.md) | 実行経路，許可，履歴 |
| [実行前フック](developer/hooks.md) | ハーネス別の設定と保護の範囲 |
| [GAS設計](developer/gas.md) | 原本保護，伏せる処理，仮名化，共有，候補出力 |
| [数式解析](developer/formula.md) · [構文](developer/sheets-syntax.md) | 参照の解決と測定方法 |
| [履歴DB](developer/integration-db.md) | 更新・復旧と重複防止 |
