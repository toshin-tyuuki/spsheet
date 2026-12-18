# spsheet

Google スプレッドシートをAIに調べてもらうとき，明細の値をすぐに渡さず，まず数式や設定を確認できる．必要になったセルだけ人が選んで共有し，値を仮名に置き換えられる．変更案も適用前に確認できる．

## 使い始める

Codex，Claude Code，Antigravityで，次のURLを開いて「これを使えるようにして」と依頼する．導入を担当するAIが現在の実行環境からOSとAI製品を判断し，導入を案内する．この判断のためにspsheet本体へ自動判別機能を追加する必要はない．

> https://github.com/toshin-tyuuki/spsheet

**[AI向けの導入・更新手順](SETUP.md)** · [初めて使う人向けクイックスタート](docs/user/quickstart.md)

## できること

- 数式，参照範囲，入力規則などを調べる．セルの値は別途選択して共有する．
- 共有するセルを確認し，必要なら仮名に置き換える．
- スプレッドシートやGASの変更案を確認し，適用する内容を選ぶ．

AIが調査を進め，何を共有するか，何を変更するかは人が確認する．サービスアカウントの設定や鍵の管理も人が行う．

![数式と設定の確認画面](docs/user/images/structure-review.png)

![セル共有の確認画面](docs/user/images/cells-review.png)

![GAS共有の確認画面](docs/user/images/gas-share-review.png)

![変更案の確認画面](docs/user/images/write-review.png)

![管理画面](docs/user/images/manage-review.png)

## 利用資料

[文書一覧](docs/README.md) · [利用者向け資料](docs/user/) · [開発者向け資料](docs/developer/README.md) · [変更履歴](CHANGELOG.md)
