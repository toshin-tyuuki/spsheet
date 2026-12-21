# spsheet

Google スプレッドシートをAIに調べてもらうとき，具体的なセルの値を渡さず，まず数式や設定を確認できる．必要になったセルだけ人が選んで共有し，値を仮名に置き換えられる．変更案も適用前に確認できる．
関連するGASも，トークンやパスワードなどの機密を伏せたまま共有や修正案の作成ができる．

## できること

- 数式，参照範囲，入力規則などを調べる．セルの値は別途選択して共有する．
- 共有するセルを確認し，必要なら仮名に置き換える．
- 変更案を確認し，スプレッドシートへ適用する内容やGASの修正候補を選ぶ．
- Pythonや構造，GASに散らばった参照を依存関係の一覧にまとめ，次に調べる範囲を選べる．

## 導入

使うには次の3つが必要．

- ローカルのファイルを操作できるAIエージェント（Codex，Claude Code，Antigravity）．ブラウザで使うだけのAIでは動かない．
- 画面を表示できるWindowsまたはmacOSのパソコン．
- Googleのサービスアカウント．利用者がAIの案内に沿って設定する．

手順が分からなければ，次を普段使っているAIに渡すと導入を案内してもらえる．

> https://github.com/toshin-tyuuki/spsheet のSETUP.mdに沿って，spsheetを使えるようにして．

**[AI向けの導入・更新手順](SETUP.md)** · [導入と初期設定](docs/user/agent-installation.md) · [サンプル画面](docs/user/agent-installation.md#sample) · [練習用シートで試す](docs/user/quickstart.md)

## 普段の使い方

spsheetのフォルダをAIエージェントで開き，普段の言葉で頼む．

> このシート，合計がおかしいんだけど調べて．

> 先月と今月で集計方法が変わっていないか確認して．

> この表を来年度用に作り直したい．

許可設定や履歴は管理画面で確かめる．Windowsでは `spsheet管理画面.cmd` をダブルクリックすると開く．

## 情報開示と安全

- 通常のセル値とGASは，人が確認画面で共有する内容を選ぶ．確認画面にはAIの依頼理由が表示され，選んだ内容は今回の共有だけに効く．氏名やIDは仮名にできる．
- 確認なしで取得させる操作と，そのときに渡す内容（自動承認する内容）は管理画面で決める．あらかじめ取得を許可した範囲の値は，確認なしでAIに渡ることがある．
- 自動適用を許可した範囲を除き，人が確認画面で選んだ変更だけを適用する．
- サービスアカウントの鍵とGoogle側の設定は人が扱う．AIは鍵を探したり開いたりしない．
- 実行前フックがAIの操作を検査し，鍵の読み取りや人専用コマンドの実行などを拒否する．
- 棚卸し（`spsheet-auto inventory`）の結果と認証情報は非公開フォルダで人が確認する．実行前フックが検査する範囲では，既定名の結果ファイルと認証情報の読み取りを拒否する．

## 利用例と画面

![数式と設定の確認画面](docs/user/images/structure-review.png)

![セル共有の確認画面](docs/user/images/cells-review.png)

![GAS共有の確認画面](docs/user/images/gas-share-review.png)

![変更案の確認画面](docs/user/images/write-review.png)

![管理画面](docs/user/images/manage-review.png)

## 資料

[文書一覧](docs/README.md) · [利用者向け資料](docs/user/) · [用語集](docs/user/glossary.md) · [開発者向け資料](docs/developer/README.md) · [変更履歴](CHANGELOG.md)
