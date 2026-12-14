# spsheet

Googleスプレッドシートの構造と数式を調べ，必要なセル値を人の確認後に共有し，変更案を確認して適用するためのツールである．人が取得したGoogle Apps Script（GAS）も，認証情報などを確認・隠蔽してから分析に使える．

## 利用を始める

[クイックスタート](docs/user/quickstart.md)に，環境構築からAIでの分析，GASの共有，変更案の適用までをまとめている．Google認証とAI環境の準備から始める場合は[初期設定](docs/user/getting-started.md#setup)を参照する．

利用時は，このリポジトリのルートをCodex，Claude Code，Antigravityなどで開き，同梱の `spsheet` スキルと実行前フックを確認する．詳細は[AI環境での導入と確認](docs/user/agent-installation.md)にある．

## 基本の使い方

AIには対象のURL，調査や変更の目的，案件名を伝える．構造取得は通常セルの入力値を含まない．セル値やGASが必要なときは，画面で対象と共有内容を確認して確定する．変更を事前に確認するには「提案だけ作り，送信しないで」と伝える．継続許可の範囲内では送信すると自動適用される場合がある．

案件は `projects/` に分けて保存し，続きの依頼には案件名を添える．ツールが作成した共有データや提案は，利用者が確認した範囲で扱う．

## 利用者・AI向け資料

- [クイックスタート](docs/user/quickstart.md)
- [利用者向け資料一覧](docs/README.md#利用を始める)
- [AIが使う操作手順](docs/README.md#aiが参照する手順)

## 開発と仕様

- [開発者ガイド](docs/developer/README.md)
- [システム概要](docs/spec/OVERVIEW.md)
- [システム仕様書](docs/spec/SPEC.md)
- [変更履歴と移行案内](CHANGELOG.md)
