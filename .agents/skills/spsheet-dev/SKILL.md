---
name: spsheet-dev
description: Develop, review, test or document the spsheet repository, its CLI, GUI, hooks and agent skills using synthetic data. Use spsheet for actual spreadsheet work.
---

# spsheetの開発

[共通の境界](../../../AGENTS.md)を守り，[開発者ガイド](../../../docs/developer/README.md)で変更対象とテストを確認する．

## 作業前

1. リポジトリのルートで `git status --short` を確認する．既存の変更や未追跡の資料を保つ．
2. 対象の実装とテストを読む．実行AI向けのコマンド例は仕様の確認に使う．実際の調査依頼として実行しない．
3. 本体の開発では実案件の `projects/` や `output/` を探索しない．テスト用の分析プロジェクトは一時フォルダ内で作る．実シートの調査も依頼された場合は，その作業に限り [spsheet](../spsheet/SKILL.md) に切り替える．

## 実装と検証

- 再現には合成データとモックを使う．保存先，受信フォルダ，履歴，ホーム設定はテスト用の一時領域に分ける．テスト用の画面操作は合成データを使う場合に限る．
- 実際の鍵，設定，承認データを使わない．動作確認のために外部サービスに接続したり，実シートに書き込んだりしない．
- 変更した経路のテストを実行する．共通処理や複数パッケージにまたがる変更では全体テストも実行する．
- 利用者向けの案内，実行AIの操作手順，開発資料のうち，変更の影響を受けるものを更新する．CLIの引数，出力形式，権限の境界，文書のリンクを照合する．
- 変更内容と検証結果を報告し，合成データでの結果と実環境での確認を区別する．
