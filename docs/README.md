# 目的別の文書一覧

[構造抽出・数式集約の測定とライブラリ比較](developer/formula.md) · [環境診断と受信方式の検証](developer/receiver-check.md)

初めて使うときは[利用者向け概要](spec/OVERVIEW.md)で，AIに任せられることと人が確認することを把握できる．実装を調べるときは[システム仕様書](spec/SPEC.md)の構成図，画面遷移図，権限表を参照する．

| 読者 | 最初に読むもの | 内容 |
| --- | --- | --- |
| 利用者 | [はじめての使い方](user/getting-started.md) | 初期設定，AIへの依頼，セルの共有，変更の承認 |
| スプレッドシートを扱うAI | [spsheet](../.agents/skills/spsheet/SKILL.md) | 案件の選択，実行できる操作と権限，操作別の手順 |
| 開発者 | [開発者ガイド](developer/README.md) | パッケージ構成，テスト，変更時の確認事項 |
| spsheetを開発するAI | [spsheet-dev](../.agents/skills/spsheet-dev/SKILL.md) | 作業範囲，テストデータの扱い，検証と報告 |

## 依頼から結果を受け取るまで

AIに頼むときは，対象と目的に加えて，変更案の作成までか，適用までかを伝える．

```mermaid
flowchart TD
    A["対象と目的をAIに伝える"] --> B{"依頼内容"}
    B -->|調査| C["構造と数式を依頼"]
    B -->|変更| D["変更案を保存"]
    D -->|提案だけ| E["人が提案を受け取る"]
    D -->|適用も依頼| F["変更案を送信"]
    C --> G{"実行側で許可を判定"}
    F --> G
    G -->|禁止| H["実行せず終了"]
    G -->|確認が必要| I{"人が対象と内容を確認"}
    I -->|見送り| H
    I -->|承認| J["取得・変更を実行"]
    G -->|自動実行の条件を満たす| J
    J --> K["保存先や適用結果を確認"]
    classDef human fill:#fff3d6,stroke:#b86d13,color:#593708
    classDef done fill:#dcf5ef,stroke:#128574,color:#10493f
    class A,I human
    class E,K done
```

通常セルの値が必要な場合は，別途[共有するセルを人が選ぶ](user/getting-started.md#cells)．変更前の照合や差分の表示では，適用を確定する前にGoogleから対象の情報を読み取る．

## 利用者向け

- [AIで開く](user/agent-installation.md) · [案件を分ける](user/projects.md)
- [共有するセルを選ぶ](user/getting-started.md#cells) · [GASソースを見せる](user/gas.md) · [読み取りコマンドを調べる](user/reference.md)
- [許可と履歴を管理する](user/auto.md) · [提案ファイルを手動で適用する](user/write.md) · [ピボットテーブルの例](user/analysis-sheet.md)

## 実行AI向け

[spsheet](../.agents/skills/spsheet/SKILL.md) の共通手順を読んでから，対象の操作を参照する．

- [構造と数式を調べる](operator/read.md)
- [セル値の共有を依頼する](operator/cells.md)
- [GASソースの共有を依頼する](operator/gas.md)
- [変更案を作成・送信する](operator/write.md)


## 保守・更新

[実行方式と許可判定](developer/on-demand.md) · [実行前フックの方針](developer/hooks.md) · [GASソースの取り込み](developer/gas.md) · [変更履歴と移行手順](../CHANGELOG.md)
