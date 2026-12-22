# 文書案内

## 利用を始める

次の順に読む．導入はAIに頼む（[導入手順](../SETUP.md)）か，自分で行う（[導入と初期設定](user/agent-installation.md)）かのどちらか一方でよい．

| 順 | すること | 資料 |
| --- | --- | --- |
| 1 | 導入する（実行前フックの確認，Googleへの接続） | [導入と初期設定](user/agent-installation.md) |
| 2 | 練習用シートで一通り試す | [クイックスタート](user/quickstart.md) |
| 3 | セルの値を共有する | [セルの選択と共有](user/cells.md) |
| 3 | 変更案を確認して適用する | [変更案の確認と適用](user/write.md) |
| 3 | GASを共有・変更する | [GASソースの共有と変更](user/gas.md) |
| 4 | 許可を設定する | [許可と依頼の記録](user/auto.md) |
| 5 | 困ったとき（結果が分からない，適用前に止まった） | [依頼の記録で結果を確かめる](user/auto.md#書き込みと結果確認) · [適用前に止まったとき](user/write.md) |
| 随時 | AIに何が渡るかを確かめる | [AIに渡る範囲の比較](user/reference.md#disclosure) |
| 随時 | 自分で取得して確かめる | [数式や設定の取得](user/reference.md#structure) · [共有前の確認](user/reference.md#review-output) · [保存先](user/reference.md#保存先) |
| 随時 | スプレッドシートや独立型GASを探す．フォルダを丸ごと調べてAIに渡す（人専用） | [棚卸し](user/inventory.md) |
| 随時 | 言葉の意味を調べる（確認画面の共通の決まりも） | [用語集](user/glossary.md) |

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
