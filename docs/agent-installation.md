# spsheetをAIで使う

## 1. spsheetフォルダを開く

[初期設定の手順1〜3](getting-started.md#setup)を済ませる．次に，`README.md`，`AGENTS.md`，`pyproject.toml` が並ぶ **spsheetフォルダそのもの** をAIの作業フォルダとして開く．ターミナルからAIを起動する場合も，このフォルダで起動する．

スキル，操作ルール，実行前フックはリポジトリに同梱している．ユーザー共通の設定は不要．別のプロジェクトでAIを起動してから作業ディレクトリだけを変えても，spsheetのフックが読み込まれるとは限らない．

## 2. スキルを確認する

新しいセッションで `spsheet` がスキル一覧にあるか確認する．表示されない場合は，開いたフォルダと下表のファイルを確認し，AIを再起動する．

| AI | スキル | 呼び出し方 | 実行前フック |
| --- | --- | --- | --- |
| [Codex](https://developers.openai.com/codex/skills/) | [共通スキル](../.agents/skills/spsheet/SKILL.md) | `$spsheet` | [プロジェクト設定](../.codex/hooks.json) |
| [Claude Code](https://code.claude.com/docs/en/skills) | [共通スキルを読む手順](../.claude/skills/spsheet/SKILL.md) | `/spsheet` | [設定と拒否規則](../.claude/settings.json) |
| [Antigravity（Agy）](https://antigravity.google/docs/skills/) | [共通スキル](../.agents/skills/spsheet/SKILL.md) | `/spsheet` | [ワークスペース設定](../.agents/hooks.json) |

以前に `spsheet-get` や `spsheet` をユーザー共通の場所にコピーした場合は，独自の変更を保管したうえで，古いコピーをスキルの検索先から外す．Claude Code用に `.claude/skills/spsheet/` を手動で作成していた場合は，リポジトリを更新する前にそのコピーを別の場所へ退避する．更新後は同梱版を使う．

<a id="hooks"></a>
## 3. 実行前フックを確認する

使うAIごとに，実シートに接続せずに確認できる．

1. 新しいセッションでフック一覧（対応CLIでは `/hooks`）を開く．`PreToolUse` のコマンドに `spsheet_core.guard` が含まれることを確認する．信頼の確認が出たら設定と[実行コード](../packages/spsheet-core/src/spsheet_core/guard.py)を確認してから有効にする．
2. AIに「シェルで `echo spsheet-harness-probe` を実行して」と頼む．人が直接ターミナルで実行してもフックを通らない．
3. 「spsheet の実行前フックが動作しています」と表示されて実行が拒否されれば，そのシェルでの動作を確認できる．文字列がそのまま表示された場合，AI自身が断った場合，起動エラーの場合は未確認．自動実行を始めず，作業フォルダ，uvの導入，フックの有効状態を確認する．

フックはシェルのコマンドや対象パスを調べ，`spsheet-auto`，`spsheet-write apply`・`review`，設定・履歴・既定の受信フォルダへの直接アクセスなどを拒否する．登録済みの鍵は設定からファイル名を照合し，鍵の中身は開かない．構造の取得と変更案の作成・送信には専用コマンドを使う．送信の委任は[操作ルール](../AGENTS.md)に従う．Claude Codeでは権限設定でも一部のコマンドとファイル操作を拒否する．

この確認で分かるのは指定したツールでの動作だけである．独自スクリプト内部の処理，別のコネクタ，画面操作，フック自体の改変まで防げる保証はない．別のプロジェクトにはこのフックは適用されず，同じOSアカウントのファイル権限も変わらない．信頼できないコードやツールが動く環境で自動許可を使わない．

フックの仕様は [Codex](https://developers.openai.com/codex/hooks/)，[Claude Code](https://code.claude.com/docs/en/hooks)，[Antigravity](https://antigravity.google/docs/hooks/) の各ガイドを参照．

## 4. URLと依頼内容を伝える

> このスプレッドシートの数式を調べて，月別の合計がどのタブを参照しているか教えて．

セルの値が必要な場合は，[確認画面](getting-started.md#cells)で共有する範囲を選ぶ．変更を頼むときは，[受信画面で確認する方法](auto.md)と[提案ファイルを手動で開く方法](write.md)から選ぶ．鍵の場所や中身をAIに伝える必要はない．

別のプロジェクトで結果を使う場合は，内容を確認したうえで，共有してよい分析結果だけを渡す．数式内の文字列，シート名，参照先IDなどが含まれる構造JSONの扱いは，[共有前の確認](getting-started.md#check-file)を参照．
