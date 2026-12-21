# 文書案内

## 利用を始める

初めて使う場合は[AIに導入を依頼する](../SETUP.md)．練習用シートで操作を試す場合は[クイックスタート](user/quickstart.md)を使う．

| 用途 | 資料 |
| --- | --- |
| 導入，実行前フックの確認，Googleへの接続を設定する | [導入と初期設定](user/agent-installation.md) |
| AIに何が見えるかを確認する | [数式とセル値の違い，シート名や文字を伏せる場合とシート名や文字も共有する場合の比較](user/reference.md#disclosure) |
| 自分で取得・確認する | [数式や設定の取得](user/reference.md#structure) · [セルの選択](user/cells.md) · [共有前の確認](user/reference.md#review-output) |
| スプレッドシートや独立型GASを探す | [棚卸し（人専用・`spsheet-auto inventory`）](user/inventory.md) |
| GASを共有・変更する | [GASソースの共有と変更](user/gas.md) |
| 変更案を確認・適用する | [変更案の確認と適用](user/write.md) |
| 案件の保存先や出力を調べる | [読み取りリファレンス](user/reference.md) |
| 許可や履歴を管理し，結果を照合する | [許可と依頼の記録](user/auto.md) |
| 言葉の意味を調べる | [用語集](user/glossary.md) |

## AIが参照する手順

[実行AI用スキル](../.agents/skills/spsheet/SKILL.md)を共通の入口とし，個別操作は以下の手順に従う．

- [タブ，数式，設定の調査](operator/read.md)
- [セル値の共有](operator/cells.md)
- [GASソースの共有と変更案](operator/gas.md)
- [変更案の作成と送信](operator/write.md) · [書式・入力規則・条件付き書式](operator/formatting.md)
- [コマンドの結果と次の行動](operator/results.md)（機械可読の結果．連携プログラムはこの仕様に従う）

## 開発・設計

| 資料 | 内容 |
| --- | --- |
| [システム仕様](spec/SPEC.md) | 機能ごとの仕様と検証の根拠 |
| [開発者ガイド](developer/README.md) | 開発環境，テスト，パッケージ構成，変更時の確認事項 |
| [実行方式と許可判定](developer/on-demand.md) | 実行経路，許可・履歴，受信プロセスを使う場合 |
| [実行前フック](developer/hooks.md) | ハーネス別の設定と保護の範囲 |
| [GAS設計](developer/gas.md) | 原本保護，伏せる処理，仮名化，共有，候補出力 |
| [数式解析](developer/formula.md) · [構文](developer/sheets-syntax.md) | 参照の解決と測定方法 |
| [履歴DB](developer/integration-db.md) | 更新・復旧と重複防止 |
| [変更履歴](../CHANGELOG.md) | 利用者に影響する変更と移行方法 |
