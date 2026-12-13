# 目的別の文書一覧

| 読者 | 最初に読むもの | 内容 |
| --- | --- | --- |
| 利用者 | [はじめての使い方](user/getting-started.md) | 初期設定，AIへの依頼，セルの共有，変更の承認 |
| スプレッドシートを扱うAI | [spsheet](../.agents/skills/spsheet/SKILL.md) | 案件の選択，実行できる操作と権限，操作別の手順 |
| 開発者 | [開発者ガイド](developer/README.md) | パッケージ構成，テスト，変更時の確認事項 |
| spsheetを開発するAI | [spsheet-dev](../.agents/skills/spsheet-dev/SKILL.md) | 作業範囲，テストデータの扱い，検証と報告 |

## 利用者向け

- [AIで開く](user/agent-installation.md) · [案件を分ける](user/projects.md)
- [共有するセルを選ぶ](user/getting-started.md#cells) · [読み取りコマンドを調べる](user/reference.md)
- [受信画面で確認・自動適用する](user/auto.md) · [提案ファイルを手動で適用する](user/write.md) · [ピボットテーブルの例](user/analysis-sheet.md)

## 実行AI向け

[spsheet](../.agents/skills/spsheet/SKILL.md) の共通手順を読んでから，対象の操作を参照する．

- [構造と数式を調べる](operator/read.md)
- [セル値の共有を依頼する](operator/cells.md)
- [変更案を作成・送信する](operator/write.md)
