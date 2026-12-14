# 文書案内

## 利用を始める

[クイックスタート](user/quickstart.md)で環境を準備し，AIに調査・共有・変更を依頼するまでを確認する．必要に応じて詳しい資料を参照する．

| 用途 | 資料 |
| --- | --- |
| Googleの認証・共有を設定する | [サービスアカウントの作成，鍵の管理，接続エラー](user/service-account.md) |
| AI環境でspsheetを開く | [AIハーネスの導入と確認](user/agent-installation.md) |
| 案件を分けて分析を続ける | [案件の管理](user/projects.md) |
| 自分で取得・確認する | [構造の取得](user/getting-started.md#get) · [セルの選択](user/getting-started.md#cells) · [共有前の確認](user/getting-started.md#check-file) |
| GASを共有する | [GASソースの共有](user/gas.md) |
| 変更案を確認・適用する | [変更案の確認と適用](user/write.md) |
| 読み取りコマンドと出力を調べる | [読み取りリファレンス](user/reference.md) |
| 許可や履歴を管理する | [許可と実行履歴](user/auto.md) |

## AIが参照する手順

[実行AI用スキル](../.agents/skills/spsheet/SKILL.md)を共通の入口とし，個別操作は以下の手順に従う．

- [構造の調査](operator/read.md)
- [セル値の共有](operator/cells.md)
- [GASソースの共有](operator/gas.md)
- [変更案の作成と送信](operator/write.md)

## 開発・設計

| 資料 | 内容 |
| --- | --- |
| [開発者ガイド](developer/README.md) | 開発環境，テスト，パッケージ構成，変更時の確認事項 |
| [実行方式と許可判定](developer/on-demand.md) | 実行経路，許可・履歴，受信方式 |
| [実行前フック](developer/hooks.md) | ハーネス別の設定と保護の範囲 |
| [GAS取り込み設計](developer/gas.md) | 原本保護，隠蔽，仮名化，共有 |
| [システム概要](spec/OVERVIEW.md) · [仕様書](spec/SPEC.md) | 現行の構成，役割，データの流れ |
| [変更履歴](../CHANGELOG.md) | 利用者に影響する変更と移行方法 |

## 調査・検証の記録

過去の監査記録（`docs/audits/`，配布物には含まれない場合がある）は記載された版を対象とする．技術選定の経緯と測定条件は次の資料を参照する．

[数式処理の測定とライブラリ比較](developer/formula.md) · [性能測定](developer/formula-performance.md) · [構文調査](developer/sheets-syntax.md) · [Lark](developer/lark.md) · [gsformula](developer/gsformula.md) · [環境診断と受信方式の検証](developer/receiver-check.md)
