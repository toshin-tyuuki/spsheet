# AIエージェント向けインストールガイド

spsheet-getをCodex，Claude Code，Antigravityで使うための手順．スキルはAIへの操作手順であり，読み取りプログラム本体とは別に準備する．

## 1. 本体を準備する

リポジトリを保存し，ターミナルでそのフォルダに移動する．WindowsではPowerShell，macOS・Linuxではシェルを使う．uvが未導入なら，人が[uv公式のインストール手順](https://docs.astral.sh/uv/getting-started/installation/)に従って導入する．インストール用スクリプトのダウンロードや実行をAIに任せない．

```text
cd リポジトリのパス
uv sync --locked
uv run --locked --no-sync spsheet-get structure --help
```

`uv sync --locked` はロックファイルに沿って実行環境を準備し，`--help` はSheetsに接続しない．認証設定とシートの共有方法は[はじめての使い方](getting-started.md)を参照する．

読み取り専用の環境には `uv sync --locked --package spsheet-read` だけでもよい．AIに変更案も作らせる場合は上記の通常のセットアップを使う．書き込み用の鍵はAIの環境に配置しない．[人が変更を確認・適用する手順](write.md)を参照．

## 2. スキルを使うAIに配置する

### リポジトリを作業フォルダとして使う

| AI | スキルの場所 | 準備 |
| --- | --- | --- |
| Codex | `.agents/skills/spsheet-get/` | 同梱済み．リポジトリを作業フォルダとして開く． |
| Antigravity | `.agents/skills/spsheet-get/` | 同梱済み．リポジトリをワークスペースとして開く． |
| Claude Code | `.claude/skills/spsheet-get/` | 同梱スキルを下記の手順でコピーする． |

Claude Code用に，リポジトリのルートでOSに合うコマンドを実行する．コピー先が既にある場合は停止する．既存の内容を確認し，必要ならバックアップしてから扱う．

Windows（PowerShell）：

```powershell
$source = Join-Path (Get-Location) ".agents/skills/spsheet-get"
$destination = Join-Path (Get-Location) ".claude/skills/spsheet-get"
if (Test-Path -LiteralPath $destination) { throw "コピー先が既にあります: $destination" }
New-Item -ItemType Directory -Path (Split-Path $destination -Parent) -Force | Out-Null
Copy-Item -LiteralPath $source -Destination $destination -Recurse
```

macOS・Linux：

```sh
(
  set -e
  mkdir -p .claude/skills
  mkdir .claude/skills/spsheet-get
  cp -R .agents/skills/spsheet-get/. .claude/skills/spsheet-get/
)
```

### 他の作業フォルダでも使う

ユーザー用の配置先にコピーすると，対応するAIの他のプロジェクトでも使える．`~` はホームフォルダを表す．

| AI | ユーザー用の配置先 |
| --- | --- |
| Codex | `~/.agents/skills/spsheet-get/` |
| Claude Code | `~/.claude/skills/spsheet-get/` |
| Antigravity | `~/.gemini/config/skills/spsheet-get/` |

リポジトリのルートで，次のコマンドのうち使うAIとOSに合うものを実行する．コピー先が既にある場合は停止するため，先に既存内容を確認し，必要ならバックアップする．

Windows（PowerShell）：

```powershell
$source = Join-Path (Get-Location) ".agents/skills/spsheet-get"
# 次のうち使うAIの1行だけを有効にする
$parent = Join-Path $env:USERPROFILE ".agents/skills"          # Codex
# $parent = Join-Path $env:USERPROFILE ".claude/skills"       # Claude Code
# $parent = Join-Path $env:USERPROFILE ".gemini/config/skills" # Antigravity
$destination = Join-Path $parent "spsheet-get"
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
mkdir "$skill_parent/spsheet-get"
cp -R .agents/skills/spsheet-get/. "$skill_parent/spsheet-get/"
)
```

コピー先に `spsheet-get/SKILL.md` が作られる．既存のコピーは上書きしない．このコピーは自動更新されないため，スキルを更新した場合は内容を確認してから反映する．

## 3. 認識を確認して使う

- **Codex**：スキル一覧から選ぶか，依頼文で `$spsheet-get` を指定する．表示されない場合はCodexを再起動する．
- **Claude Code**：`/skills` で一覧を確認し，`/spsheet-get` で呼び出す．表示されない場合は `/reload-skills` を実行する．
- **Antigravity**：CustomizationsのSkills一覧またはCLIの `/skills` で確認し，`/spsheet-get` で呼び出す．表示されない場合は新しい会話を開始する．

初回はスプレッドシートIDと本体の保存先を伝える．別の作業フォルダから使う場合，本体の保存先は `uv run --directory` に使われる．サービスアカウント鍵の内容をAIに渡す必要はない．

```text
spsheet-getを使い，このスプレッドシートの数式と構造を調べて．
spsheet-get本体: <本体の保存先>
スプレッドシートID: <ID>
```

既定の構造出力にはセルの入力値や計算結果を含めないが，数式，入力規則・条件付き書式の条件値，シート名，参照先のシート名・スプレッドシートIDは含まれるため，個人情報等がないか確認してから共有する．通常セル値が必要な場合は，AIが範囲と理由を示し，人がCLIまたは確認画面で取得内容を確認してから渡す．確認画面は，AIが提案つきで起動することもある．詳しくは[はじめての使い方](getting-started.md)を参照する．

## 4. 操作ルールを権限設定で補う（任意）

[AGENTS.md](../AGENTS.md) の規則は，同じOSアカウントでの運用ルールであり，技術的なアクセス制御ではない．使うAIツールが権限設定を持つなら，主な禁止事項（`--header`・`--follow-id` と `review-output` の実行，認証鍵の読み取り，実シートの直接取得，承認データの作成・編集）を，次の設定で一部補える．完全な遮断ではない．

Claude Codeでは，このリポジトリの [.claude/settings.json](../.claude/settings.json) に同梱している．内容は次のとおりである．

```json
{
  "permissions": {
    "deny": [
      "Bash(*--header*)",
      "Bash(*--follow-id*)",
      "PowerShell(*--header*)",
      "PowerShell(*--follow-id*)",
      "Bash(*gspread*)",
      "Bash(*googleapis.com*)",
      "PowerShell(*gspread*)",
      "PowerShell(*googleapis.com*)",
      "Bash(*review-output*)",
      "PowerShell(*review-output*)",
      "Read(~/.config/gspread/**)",
      "Read(~/AppData/Roaming/gspread/**)",
      "Read(**/service_account*.json)",
      "Read(**/credentials*.json)",
      "Read(**/authorized_user*.json)",
      "Read(**/token.json)",
      "Read(**/*.pem)",
      "Read(**/*.key)",
      "Edit(/output/reviewed-cells*.json)",
      "Write(/output/reviewed-cells*.json)"
    ]
  }
}
```

- **認証情報**: `Read` の拒否は，同じパスへの書き込みも止める．AIが認証鍵を読むことも，鍵の内容をそのパスに書くこともできない．鍵の内容を別のファイル（文書やコード）に書くことまでは，パスの規則では止められない．
- **`--header`・`--follow-id`**: これらを含むコマンドをBashとPowerShellで拒否する．Claude Codeで，無害な `Write-Output "probe --header"` も拒否されることを確認した．
- **直接取得**: コマンド行に `gspread` または `googleapis.com` を含む実行（`python -c "import gspread…"`，`curl https://sheets.googleapis.com/…` など）をBashとPowerShellで拒否する．
- **`review-output`**: 非既定のJSONの中身を並べるコマンドなので，AIが実行できないようにする．
- **承認データ**: `output/reviewed-cells*.json` をAIのファイルツールが編集・新規作成できないようにする．人が確認画面から保存するのは影響を受けない．
- **限界**: 拒否規則が見るのは，コマンド行の文字列と，組み込みのファイルツールの対象パスである．書き方を変えた実行や，それ以外の経路には効かない場合がある．ユーザーのホーム以外の場所に鍵を置く場合は，その場所をReadの拒否に追加する．
- **他のツール**: Codex・Antigravityなどには，このリポジトリから配布できる同等の設定がない．各ツールの権限機能を確認する．
- **確実に防ぐには**: AIの実行環境と鍵を，別のOSアカウントやコンテナに分ける．この設定は，うっかりの実行を減らす補強である．

構文と最新の仕様は[Claude Codeの権限設定](https://code.claude.com/docs/en/permissions)を参照する．

## 参考

- [Codexのスキル](https://learn.chatgpt.com/docs/build-skills)
- [Claude Codeのスキル](https://code.claude.com/docs/en/skills)
- [Antigravityのスキル](https://antigravity.google/docs/skills)
