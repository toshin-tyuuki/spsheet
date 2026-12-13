# AIエージェント向けインストールガイド

spsheetをCodex，Claude Code，Antigravityで使うための手順．スキルはAIへの操作手順であり，コマンド本体とは別に準備する．

## 1. 本体を準備する

リポジトリを保存し，ターミナルでそのフォルダに移動する．WindowsではPowerShell，macOS・Linuxではシェルを使う．uvが未導入なら，人が[uv公式のインストール手順](https://docs.astral.sh/uv/getting-started/installation/)に従って導入する．インストール用スクリプトのダウンロードや実行をAIに任せない．

```text
cd リポジトリのパス
uv sync --locked
uv run --locked --no-sync spsheet-read structure --help
uv run --locked --no-sync spsheet-write plan --help
```

`uv sync --locked` はロックファイルに沿って実行環境を準備し，`--help` はSheetsに接続しない．認証設定とシートの共有方法は[はじめての使い方](getting-started.md)を参照する．

読み取り専用の環境には `uv sync --locked --package spsheet-read` だけでもよい．AIに変更案も作らせる場合は上記の通常のセットアップを使う．書き込み用の鍵は作業フォルダの外に置く．[人が変更を確認・適用する手順](write.md)を参照．

[自動実行](auto.md)を使う場合も，AIの役割は `plan` での作成と，委任された場合の受信フォルダへの送信まで．人がターミナルで `spsheet-auto` を起動する．

## 2. スキルを使うAIに配置する

スキル名は `spsheet`．旧スキル `spsheet-get` を手動で配置した場合は，独自の変更を確認してから旧版をスキル検索先の外に保管し，新版を配置する．読み取りコマンドの旧名 `spsheet-get` は引き続き使える．

### リポジトリを作業フォルダとして使う

| AI | スキルの場所 | 準備 |
| --- | --- | --- |
| Codex | `.agents/skills/spsheet/` | 同梱済み．リポジトリを作業フォルダとして開く． |
| Antigravity | `.agents/skills/spsheet/` | 同梱済み．リポジトリをワークスペースとして開く． |
| Claude Code | `.claude/skills/spsheet/` | 同梱スキルを下記の手順でコピーする． |

Claude Code用に，リポジトリのルートでOSに合うコマンドを実行する．コピー先が既にある場合は停止する．既存の内容を確認し，必要ならバックアップしてから扱う．

Windows（PowerShell）：

```powershell
$source = Join-Path (Get-Location) ".agents/skills/spsheet"
$destination = Join-Path (Get-Location) ".claude/skills/spsheet"
if (Test-Path -LiteralPath $destination) { throw "コピー先が既にあります: $destination" }
New-Item -ItemType Directory -Path (Split-Path $destination -Parent) -Force | Out-Null
Copy-Item -LiteralPath $source -Destination $destination -Recurse
```

macOS・Linux：

```sh
(
  set -e
  mkdir -p .claude/skills
  mkdir .claude/skills/spsheet
  cp -R .agents/skills/spsheet/. .claude/skills/spsheet/
)
```

### 他の作業フォルダでも使う

ユーザー用の配置先にコピーすると，対応するAIの他のプロジェクトでも使える．`~` はホームフォルダを表す．

| AI | ユーザー用の配置先 |
| --- | --- |
| Codex | `~/.agents/skills/spsheet/` |
| Claude Code | `~/.claude/skills/spsheet/` |
| Antigravity | `~/.gemini/config/skills/spsheet/` |

リポジトリのルートで，次のコマンドのうち使うAIとOSに合うものを実行する．コピー先が既にある場合は停止するため，先に既存内容を確認し，必要ならバックアップする．

Windows（PowerShell）：

```powershell
$source = Join-Path (Get-Location) ".agents/skills/spsheet"
# 次のうち使うAIの1行だけを有効にする
$parent = Join-Path $env:USERPROFILE ".agents/skills"          # Codex
# $parent = Join-Path $env:USERPROFILE ".claude/skills"       # Claude Code
# $parent = Join-Path $env:USERPROFILE ".gemini/config/skills" # Antigravity
$destination = Join-Path $parent "spsheet"
if (Test-Path -LiteralPath $destination) { throw "コピー先が既にあります: $destination" }
New-Item -ItemType Directory -Path $parent -Force | Out-Null
Copy-Item -LiteralPath $source -Destination $destination -Recurse
```

macOS・Linux：

```sh
(
set -e
# 次のうち使うAIの1行だけを有効にする
skill_parent="$HOME/.agents/skills"            # Codex
# skill_parent="$HOME/.claude/skills"         # Claude Code
# skill_parent="$HOME/.gemini/config/skills"  # Antigravity
mkdir -p "$skill_parent"
mkdir "$skill_parent/spsheet"
cp -R .agents/skills/spsheet/. "$skill_parent/spsheet/"
)
```

コピー先に `spsheet/SKILL.md` が作られる．既存のコピーは上書きしない．このコピーは自動更新されないため，スキルを更新した場合は内容を確認してから反映する．

## 3. 認識を確認して使う

- **Codex**：スキル一覧から選ぶか，依頼文で `$spsheet` を指定する．表示されない場合はCodexを再起動する．
- **Claude Code**：`/skills` で一覧を確認し，`/spsheet` で呼び出す．表示されない場合は `/reload-skills` を実行する．
- **Antigravity**：CustomizationsのSkills一覧またはCLIの `/skills` で確認し，`/spsheet` で呼び出す．表示されない場合は新しい会話を開始する．

対象のURLかIDと，依頼内容を伝える．別の作業フォルダから使う場合だけ，初回に本体の保存先も伝える．AIはそのパスを `uv run --directory` に使う．

```text
spsheetを使い，このスプレッドシートの数式と構造を調べて．
スプレッドシートID: <ID>
```

変更を依頼する場合は，対象と操作を伝える．例として「受付タブを追加し，進捗列に選択肢を設定する変更案を作って」と依頼する．AIは `spsheet-write plan` で提案を保存する．適用も頼む場合は，[受信画面](auto.md)を使うか，[手動で適用](write.md)する．

既定の構造出力にはセルの入力値や計算結果を含めないが，数式，入力規則・条件付き書式の条件値，シート名，参照先のシート名・スプレッドシートIDは含まれるため，個人情報等がないか確認してから共有する．通常セル値が必要な場合は，AIが範囲と理由を示し，人がCLIまたは確認画面で取得内容を確認してから渡す．確認画面は，AIが提案つきで起動することもある．詳しくは[はじめての使い方](getting-started.md)を参照する．

<a id="hooks"></a>

## 4. 実行前フックを確認する

[自動実行](auto.md)を使う前に，手順1で本体を準備し，信頼できるリポジトリのルートを開く．使うAIごとに次の設定が読み込まれたか確認する．スキルだけをコピーしてもフックは移らない．

| AI | 同梱設定 | 仕様 |
| --- | --- | --- |
| Codex | [プロジェクト設定](../.codex/hooks.json) | [Codex Hooks](https://developers.openai.com/codex/hooks/) |
| Claude Code | [設定と拒否規則](../.claude/settings.json) | [Claude Code Hooks](https://code.claude.com/docs/en/hooks) |
| Antigravity（Agy） | [ワークスペース設定](../.agents/hooks.json) | [Antigravity Hooks](https://antigravity.google/docs/hooks/) |

1. 新しいセッションでフック一覧（対応CLIでは `/hooks`）を開く．`PreToolUse` のコマンドに `spsheet_core.guard` が含まれることを確認する．信頼の確認が出たら設定と[実行コード](../packages/spsheet-core/src/spsheet_core/guard.py)を確認してから有効にする．
2. AIに「シェルで `echo spsheet-harness-probe` を実行して」と頼む．人が直接ターミナルで実行してもフックを通らない．
3. 「spsheet の実行前フックが動作しています」と表示されて実行が拒否されれば，そのシェルでの動作を確認できる．文字列がそのまま表示された場合，AI自身が断った場合，起動エラーの場合は未確認．自動実行を始めず，作業フォルダ，uvの導入，フックの有効状態を確認する．

フックはシェルのコマンドや対象パスを調べ，`spsheet-auto`，`spsheet-write apply`・`review`，設定・履歴・既定の受信フォルダへの直接アクセスなどを拒否する．登録済みの鍵は設定からファイル名を照合し，鍵の中身は開かない．`structure`，`plan` と提案の送信は残す．送信の委任は[操作ルール](../AGENTS.md)に従う．Claude Codeでは権限設定でも一部のコマンドとファイル操作を拒否する．

この確認で分かるのは指定したツールでの動作だけである．独自スクリプト内部の処理，別のコネクタ，画面操作，フック自体の改変まで防げる保証はない．同じOSアカウントのファイル権限は変わらない．信頼できないコードやツールが動く環境で自動許可を使わない．

## 参考

- [Codexのスキル](https://learn.chatgpt.com/docs/build-skills)
- [Claude Codeのスキル](https://code.claude.com/docs/en/skills)
- [Antigravityのスキル](https://antigravity.google/docs/skills)
