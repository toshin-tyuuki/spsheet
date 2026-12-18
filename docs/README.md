# 文書案内

## 利用を始める

初めて使う場合は[AIに導入を依頼する](../SETUP.md)．WindowsではGoogleに接続する前に[サンプル画面](user/sample-ui.md)を試せる．導入済みであれば，[クイックスタート](user/quickstart.md)で月次合計の参照範囲を調べる．

| 用途 | 資料 |
| --- | --- |
| Googleへの接続を設定する | [初回の設定](user/quickstart.md#google) · [共有先の追加，鍵の管理，接続エラー](user/service-account.md) |
| AIの起動や更新後の動作を確認する | [AIの起動，スキルの使い分け，実行前フックの確認](user/agent-installation.md) |
| AIに何が見えるかを確認する | [数式とセル値の違い，限定と詳細の比較](user/reference.md#disclosure) |
| 自分で取得・確認する | [数式や設定の取得](user/reference.md#structure) · [セルの選択](user/cells.md) · [共有前の確認](user/reference.md#review-output) |
| GASを共有・変更する | [GASソースの共有と変更](user/gas.md) |
| 変更案を確認・適用する | [変更案の確認と適用](user/write.md) |
| 案件の保存先や出力を調べる | [読み取りリファレンス](user/reference.md) |
| 許可や履歴を管理し，結果を照合する | [許可と実行履歴](user/auto.md) |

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
| [実行方式と許可判定](developer/on-demand.md) | 実行経路，許可・履歴，受信方式 |
| [実行前フック](developer/hooks.md) | ハーネス別の設定と保護の範囲 |
| [GAS設計](developer/gas.md) | 原本保護，隠蔽，仮名化，共有，候補出力 |
| [数式解析](developer/formula.md) · [構文](developer/sheets-syntax.md) | 参照の解決と測定方法 |
| [履歴DB](developer/integration-db.md) | 更新・復旧と重複防止 |
| [変更履歴](../CHANGELOG.md) | 利用者に影響する変更と移行方法 |
