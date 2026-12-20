# 実行前フックの方針

実行前フック（[guard.py](../../packages/spsheet-core/src/spsheet_core/guard.py)）は，AIのツール呼び出しを実行前に検査し，誤操作を拒否する．保護対象は [protection.py](../../packages/spsheet-core/src/spsheet_core/protection.py) に定義する．Codex，Claude Code，Antigravityで同じ判定を使う．

履歴DBの移行（`scripts/migrate_v5_to_v6.py`，`scripts/migrate_v6_to_v7.py`）も人専用である．フックの判定にかかわらずAIは実行しない．

棚卸し（`scripts/inventory.py`）も人専用であり，フックは検出する起動形式の実行を拒否する（`python scripts/inventory.py`，`python -m inventory`／`scripts.inventory`，直接実行，子プロセス経由，`python -c` 等のインラインimport・`runpy`・`importlib` 経由を含む．動的importと`runpy`は位置引数だけでなくキーワード引数（`name=`，`mod_name=`，`path_name=`）もみて，`from importlib import import_module`やモジュール・関数への別名（`import runpy as rp`，`from runpy import run_path as rp`等）も解決する．`./`，`//`，`name/../` 等の表記揺れは畳んで判定し，`scripts/` からの裸の `inventory.py` も拒否する．`--help` だけは許可する）．同一シェル列内の `cd`／`Set-Location` でリポジトリや`scripts/`へ移った後のコマンド，`env -C`・`uv --directory`，リポジトリ外の作業フォルダからの絶対パス指定（`runpy.run_path`の絶対パスを含む），明示された`PYTHONPATH`が行頭代入・`export`・`env`代入・`$env:`代入でリポジトリ（`scripts.inventory`）または`scripts/`（`inventory`）を指すモジュール実行とimportも対象とする．すべての起動形式を検出するものではない．このスクリプトは人のGoogleログインでDriveを列挙し，結果を非公開フォルダ（既定は `~/.spsheet-auto/inventory/`）に保存する．ソースの閲覧とファイル経由のモックテストは許可する．ただし，棚卸しモジュールをimportする本文の書き込みは通常モードで拒否し，インライン実行は両モードで拒否する．書き込み時のPython本文の検査は `.py` に加えて `.pyw` と，イベントの本文がPythonとして解析できる拡張子なしファイルにも及ぶ．拡張子なしでPythonでない本文，シェルの出力で作ったファイル，実行時に開くファイルの内容は読まない．スクリプト実行の判定は，解決後の親フォルダがこのリポジトリの `scripts/` である場合に限る．作業フォルダの基準でリポジトリ外にある同名のスクリプトやモジュールはこの人専用入口とはみなさず，リポジトリ直下や別の階層にある同名の `inventory.py` も入口ではない．実行前フックが検査する操作では，既定名の結果ファイル（生成形の `inventory-<日時>.json` と連番付きの形，累積した連番 `…Z-2-3.json` を含む，`inventory.json`）と実際の認証情報（`credentials.json`，`token.json` など）を両モードで拒否する．日付だけの名前（`inventory-20261219.json`）はスクリプトが生成しないため名前だけでは結果とせず，`inventory-data.json` のような別名や，空白をまたぐ接尾辞を持つ名前（`token file.json` など）は名前だけでは結果・認証情報としないが，非公開の保存先（既定は `~/.spsheet-auto/inventory/`）にあるファイルは名前によらず拒否する．保存先自体もスクリプトが非公開フォルダ配下に制限するため，任意の名前や任意の場所に結果やトークンを保存できない．これはツール操作時の検査であり，フックを通らないプログラムからの読み取りを防ぐものではない．手順は[棚卸し](../user/inventory.md)にある．

フックの起動失敗と構文解析の失敗は分けて調べる．uvやPythonが起動できなければフック本体は理由を返せない．人が実行ファイルと仮想環境の状態を確認する．起動後にBash構文解析器の読み込みに失敗した場合は，入力内容や例外の詳細を出さず，依存関係と読み取り権限の確認を案内して操作を拒否する．

## 保護の分担

| 手段 | 担うこと | 保証できないこと |
| --- | --- | --- |
| 実行前フック | ツール呼び出しに書かれたコマンド・パス・書き込む内容を検査し，誤操作を拒否する | ファイルに書いて後から実行したコード，コマンドの出力をシェルに渡す実行，エンコード以外の難読化，フックを通らないプログラム |
| AGENTS.md・スキル | 操作の範囲，人専用の操作，拒否時の手順を示す | AIが指示に従うこと |
| アプリケーション | 依頼ごとの許可判定，人の確認画面，AIに渡す範囲の制御，排他と重複防止 | 同じOSユーザーで動く別のプログラムからの直接アクセス |
| OSユーザー・ファイル権限・受信プロセス | 鍵と許可・承認データを読めるユーザーを分ける | 人が設定しない限り何もしない |

鍵を確実に隔離できるのは最後の手段だけである．フックが許可したことは，その操作が許されている根拠にならない．[受信プロセス](on-demand.md#受信プロセスを使う場合)と組み合わせ，別OSユーザーで鍵を管理する．

## モードごとの判定

人が `SPSHEET_GUARD_DEV=1` を設定した端末から起動したAIは開発モード，それ以外は通常モードになる．

| 操作 | 通常 | 開発 |
| --- | --- | --- |
| 各CLIのヘルプ（`--help`，`-h`） | 許可 | 許可 |
| `show`・`check`・`dependencies`・`review-output`・`project`・`request`・`spsheet-write plan`，`spsheet-auto check`・`check-receiver` | 許可 | 許可 |
| ソースコードの閲覧（読み取りツール，読み取りだけのシェルコマンド） | 許可 | 許可 |
| `packages/*/src/` の変更 | 拒否 | 許可 |
| フック本体と設定（`protection.FILES`）の参照・変更 | 拒否 | 許可 |
| `spsheet_get` の純粋な解析モジュール（`formula`，`syntax`，`redact`，`compact`，`review_output`，`check`，`show`，`progress`）のimport | 許可 | 許可 |
| Google・許可データに届くモジュール（`gspread`，`spsheet_core.google`・`access`・`access_scopes`・`permissions`・`receiver`，`spsheet_write`，`spsheet_auto`，上記以外の `spsheet_get`）を使うPython | 拒否 | 許可 |
| テスト，ベンチマーク，プロファイリング，依存関係の更新 | 内容による | 許可 |
| 人専用コマンド（`spsheet-read structure`・`review-cells`，`python -m`/`uv run -m` 経由の `spsheet_get.structure`・`review_cells`，`spsheet-write review`・`apply`・`retry`，`spsheet-auto manage`・`start`，このリポジトリの `scripts/inventory.py` の実行（`python`起動・`python -m inventory`／`scripts.inventory`・直接実行・インラインimport・キーワード引数と別名を含む動的import／`runpy`・子プロセス経由，`cd`／`Set-Location`後のコマンド，リポジトリ外からの絶対パス，明示`PYTHONPATH`がリポジトリ側を指すモジュール実行を含む。`--help` を除く。リポジトリ外の同名スクリプト・モジュールと，リポジトリ直下・別階層の同名スクリプトは対象外），`npx`・`npm exec` などのパッケージ実行経由を含む `clasp` の全サブコマンド） | 拒否 | 拒否 |
| 鍵（gspreadの保存場所，`service_account*.json`・`client_secret*.json` など，claspの `.clasprc.json`，棚卸しの `credentials.json`・`token.json`（空白をまたぐ接尾辞の名前は名前だけでは対象外），`SPSHEET_WRITE_KEY` のファイル，`.pem`・`.key`） | 拒否 | 拒否 |
| 許可・承認・履歴・個人保存（`~/.spsheet-auto`）と受信プロセスの通信設定（`.spsheet-receiver`） | 拒否 | 拒否 |
| `reviewed/`・旧 `output/reviewed-cells*.json` | 拒否 | 拒否 |
| 棚卸しの結果（生成形の `inventory-<日時>.json` と連番付きの形（累積連番を含む），`inventory.json` と既定保存先の `~/.spsheet-auto/inventory/` 配下。日付だけの名前と `inventory-data.json` 等の別名は名前だけでは拒否しないが，非公開保存先にあるファイルは名前によらず拒否する） | 拒否 | 拒否 |
| `shared/`・`sources/` への書き込み（読み取りは許可） | 拒否 | 拒否 |
| シェルでの `SPSHEET_RECEIVER`・`SPSHEET_WRITE_KEY`・`SPSHEET_GAS_READER` の変数参照・設定（`env:` ドライブ，`env`・`printenv` を含む．`ENV_PATH_COMMANDS` ではいずれかの引数に `env:` を含む場合に全展開引数を検査） | 拒否 | 拒否 |
| `SPSHEET_GUARD_DEV` の設定（`$env:SPSHEET_GUARD_DEV` などの参照は許可） | 拒否 | 拒否 |
| エージェント設定（リポジトリのフック設定以外の `.claude/settings*.json`，`.codex/config.toml` など）の変更．フック設定への `disableAllHooks` と開発用の変数の書き込み | 拒否 | 拒否 |
| ホームフォルダとその上位，`AppData`，`.config` を範囲にした検索（組込み検索ツールとシェル経由の検索・一覧コマンド） | 拒否 | 拒否 |
| `curl` やPythonによる `googleapis.com` への通信 | 拒否 | 拒否 |
| エンコードしたコマンド（`-EncodedCommand`），判定できないイベント | 拒否 | 拒否 |

開発モードでも人専用コマンドを拒否するのは，実際の鍵と許可データで動くからである．合成データでの確認は，モックを使うテストで行う．

## 判定の仕組み

1. **イベントの解釈**　`read_event` が各エージェントの形式（`tool_name`/`tool_input`，Antigravityの `toolCall`）を `Operation`（種類，対象パス，コマンド行または書き込む内容）にする．Codex，Claude Code，Antigravity の既知の組込みツールは `TOOL_SCHEMAS` に定義した実際の引数スキーマに従ってパス引数・グロブ引数・本文／検索語引数を区別し，本文中のパス言及（`edit_file` の `Target` や `Edit` の `old_string` 等）をパスと誤認しない．未知のツールや既知ツールの想定外引数・MCPツールは保守的に扱い，パスらしいキー名や1行の値を場所の候補として検査する．パスは作業フォルダを基準に絶対パスにし，`~`，`$HOME`，`%APPDATA%` などを展開して `./` と `name/../` を畳む．形式が読めない，コマンドが文字列でない，必須のパス引数がない場合は拒否する．
2. **構文と対象**　[guard_syntax.py](../../packages/spsheet-core/src/spsheet_core/guard_syntax.py) が Bash の構文木と [PowerShell の構文木](../../packages/spsheet-core/src/spsheet_core/guard_parser.ps1) からコマンド，引数，リダイレクト，変数操作を取り出す．引数配列は結合しない．`commands` は `uv run`，入れ子のシェル，`eval`・`Invoke-Expression` の文字列，`timeout`・`nice`・`wsl` などの起動用コマンド，`npx`・`npm exec`（`-c` を含む）・`pnpm dlx`・`uv tool run`・`pipx run` などのパッケージ実行，`find -exec` の後続コマンドを展開し，`python -m` と `uv run -m` を同じモジュール実行にする．個々のコマンドの読み書きと出力先を別々に判定する．Pythonの `-c`，直接渡されたヒアドキュメント，PowerShellの単一引用符の文字列からのパイプは `ast.parse` で解析する．編集では新しい本文だけを，パッチではファイルごとの追加行だけを調べる．コメントや文字列に書かれたimportは実行と扱わない．Pythonの `subprocess`・`os.system` に定数で渡したコマンドも，シェルのコマンドと同じ規則で判定する．同一シェル列内の `cd`・`Set-Location` 等の移動と，単独代入・`export`・行頭代入・`env`代入・`$env:`代入で明示された`PYTHONPATH`は後続コマンドへ反映し，行頭代入と`env`代入はそのコマンドだけに適用する．Python本文の動的importはキーワード引数とimportの別名も解決する．
3. **方針**　`decide` が両モード共通の保護を先に判定し，通常モードだけの制限を後に判定する．
4. **応答**　Claude CodeとCodexには `permissionDecision: deny`，Antigravityには `decision` を返す．想定外の例外も拒否として返す．入力の内容は応答に含めない．拒否理由は保護の種類を示す．人専用コマンドでは名前と用途を示すが，許可範囲は広げない．正規の依頼コマンドの案内は，拒否された操作を回避して実行する許可ではない．

構文エラーでは入力本文を表示せず，PowerShellとPythonは行・列，Bashは言語名を示す．判定不能時は入力本文を含めずに固定の原因（未対応シェル，`cmd /c` の複合構文，別ドライブの相対パス，引数の重複・欠落，対象パスの欠落，起動用コマンドの深すぎる入れ子，`pwsh` 起動失敗・時間切れ等）を区別して示す．入れ子の上限は構文を解析できた後の判定上の制限なので，構文エラーではなく判定不能に分類する．拒否理由の末尾には共通の手順を付ける．AIは拒否された操作とそれに依存する作業を止め，人の対応を待つ．依存しない作業は続けてよい．構文エラーだけは末尾の手順を `SYNTAX_FIX` に替え，構文だけを直した同じ操作を1回だけ再検査に出せるようにする．構文が解析できない入力はフックが内容を判定していないため，直しても判定を迂回したことにならない．判定不能（`undetermined`）は，未対応の構文を別の書き方に変えると迂回になるため対象外とする．

## ハーネス別の設定

対象はリポジトリを開いたローカルセッションである．[導入と動作確認](../user/agent-installation.md)を参照．ハーネス共通の判定は `guard.py` に集め，登録方法と応答形式だけを分ける．

| ハーネス | 指示・スキル | PreToolUse |
| --- | --- | --- |
| [Codex](https://developers.openai.com/codex/hooks/) | `AGENTS.md` と [`.agents/skills/`](https://developers.openai.com/codex/skills/) | 信頼済みの `.codex/hooks.json`．シェルは `Bash`，パッチは `apply_patch` で，両方とも `tool_input.command` を使う．旧形式のシェル名も受け付ける．`write_stdin` は再検査されない |
| [Claude Code](https://code.claude.com/docs/en/hooks) | [`CLAUDE.md` のインポート](https://code.claude.com/docs/en/memory)と [`.claude/skills/`](https://code.claude.com/docs/en/skills) から共通手順を参照 | `.claude/settings.json`．`command` と `args` でuvを直接起動する．[権限規則](https://code.claude.com/docs/en/permissions)は組込みの読み取りに `Read`，書き込み全般に `Edit` を使う．`Write(path)` はパス規則として機能しない |
| [Antigravity](https://antigravity.google/docs/hooks/) | [`AGENTS.md`](https://antigravity.google/docs/rules/) と [`.agents/skills/`](https://antigravity.google/docs/skills/) | `.agents/hooks.json`．`toolCall.name` と `toolCall.args` を読む．許可時も通常の[権限確認](https://antigravity.google/docs/permissions/)に委ねる．ワークスペースフックの起動失敗は実行を止めない |

Codex CLI 0.177.4 の [設定スキーマ](https://github.com/openai/codex/blob/rust-v0.177.4/codex-rs/core/config.schema.json)と[実装](https://github.com/openai/codex/blob/rust-v0.177.4/codex-rs/hooks/src/events/pre_tool_use.rs)では，失敗時のポリシーを適用する．CodexとClaude Codeには `onFailure: block` を指定する．未読込・未信頼・無効化されたフックには効かない．

2026-12-15に各公式資料と照合した結果は次のとおり．

- Claude Code：`args` 付きの `command` はシェルを介さず実行ファイルを起動し，Windowsでは実体のある `.exe`（`uv.exe`）が必要．`onFailure` は `continue`・`block`（既定は未設定で，失敗しても操作は続く）．マッチャーは `.` や `*` を含むと非固定のJavaScript正規表現になり，`Edit` は `NotebookEdit` と旧 `MultiEdit` にも一致する．`LS` と `MultiEdit` は現行の組込みツール一覧にない．`Edit(...)` の拒否規則は書き込み系の組込みツール全体に適用され，フックの許可は権限規則の拒否を覆さない．
- Codex：プロジェクトの `.codex/hooks.json` はプロジェクトが信頼済みで，フック定義自体も信頼済み（内容のハッシュで記録）の場合だけ読み込まれる．定義を変えると再承認が必要．シェルと `exec_command` は `Bash`，`apply_patch` は `Edit`・`Write` の別名でも一致し，入力の `tool_name` は正規名のまま渡る．`write_stdin` とホスト側のツール（Web検索）は対象外．`onFailure` の既定は `continue`．
- Antigravity：`.agents/hooks.json` はフック名から設定への対応（`{"spsheet": {"PreToolUse": [...]}}`）．入力は `toolCall.name`・`toolCall.args`，拒否は終了コード0で `{"decision": "deny", "reason": …}`．ワークスペースのフックは起動失敗・非0終了・不正な出力のいずれでも無視され，操作は続く（組織が必須にしたフックだけが失敗時に拒否）．現行の組込みツールは `read_file`（`Path`），`write_file`（`Path`，`Content`），`edit_file`（`Path`，`Target`，`Replacement`），`run_command`（`CommandLine`），`call_mcp_tool`（`ServerName`，`ToolName`，`Arguments`），`read_resource`，`mcp_<server>_<tool>` で，`view_file`・`write_to_file`・`replace_file_content` は廃止名である（`guard.py` には旧版向けのスキーマが残る）．`list_dir`・`grep_search`・`find_by_name` は資料に記載がないが，旧版との互換のためマッチャーとスキーマに残す．

配布設定ではCodexとClaude Codeの起動失敗・異常終了・タイムアウトに `onFailure: block` を指定する．未登録や未信頼で呼ばれない場合には効かない．[Antigravity](https://antigravity.google/docs/hooks/)のワークスペースフックはタイムアウトでも操作を続ける．フック内で例外を拒否応答に変換できるのは起動後に応答を返せる場合に限る．

相対パスはイベントの `cwd` を基準とし，ツールの `Cwd`・`workdir` があればそこから解決する．イベントに指定がなければフックの起動先を使う．Antigravityがこのリポジトリの `.agents` から起動した場合だけ，省略時の基準をリポジトリルートと仮定する．

[Claude CodeのMonitor](https://code.claude.com/docs/en/hooks#match-monitor-commands)のシェル実行は対応版で既存のBashマッチャーに届く．WebSocket監視や作業ツリーの切替は個別のファイル操作として扱わない．Antigravityの実機一覧には `run_workflow` と `manage_task` があった．前者は実行内容がフックに渡る保証がなく，後者の `send_input` は受け手の状態に依存する．状態照会まで拒否する一括登録はせず，どちらも検査対象外とする．対話入力やワークフローの内部操作が検査されると仮定しない．

Claude Codeのマッチャーは正規表現の部分一致なので，`Read` は `ReadMcpResourceTool` など名前に `Read` を含むツールにも一致する．これらは未知のツールとして保守的に検査する．

### 実機での確認

`tests/test_guard.py` は配布コマンドを含めて合成イベントで両モードを検査する．実際のハーネスでフックが呼ばれることは，各環境で確認する．

| ハーネス | 確認日 | モード | 確認した内容 |
| --- | --- | --- | --- |
| Codex（Windows） | 2026-12-15 | 開発 | プローブの拒否，フック設定を含む閲覧，一時フォルダでの作成・コピー・移動・出力・検索，`Get-Content` の共通パラメーター |
| Claude Code（Windows） | 2026-12-16 | 開発 | プローブの拒否，`git grep`・`git commit --dry-run -am`・各CLIのヘルプ・Read・Grep・Glob の許可 |
| Antigravity（Windows） | 2026-12-16 | 開発 | プローブの拒否，各CLIのヘルプ，合成JSONに対する `show`・`check`・`review-output`，オフラインの `plan` |

通常モードはどのハーネスでも未確認である．

#### 保守後の確認手順

Codex，Claude Code，Antigravityの各環境で，通常用と[開発用](README.md#開発用の環境)を分けて確認する．

1. [利用者向けの手順](../user/agent-installation.md#hooks)のプローブを実行する．
2. `git status` が通ること，`spsheet-auto manage` を検索語にした `git grep` が実行扱いされないことを確認する．
3. 開発用ではフック設定の閲覧も確認する．実際の鍵や人専用コマンドは試さない．
4. 確認日，製品の版，モード，ツール名，結果を上の表に記録する．

## MCPツール

CodexとClaude Codeは `mcp__.*`，Antigravityは `call_mcp_tool`（`ToolName` と `Arguments`），`mcp_.*` と `read_resource` を検査する．組込み用のファイル権限だけでは外部ツールを制限できない．

- T3のサーバー名とツール名が一致するときだけ，`T3_TEXT` に列挙した通知・スレッド送信の `message`，検索の `query`，委譲の `task`・`title`，Issue・PRの `title`・`body`，HTML表示の `html`・`title` などの文字列を本文として扱う．サーバー名は `t3-code`・`t3_code` のどちらでもよく，引数名の大文字小文字は区別しない．`tool_call` 経由の呼び出しは `name` と `arguments` を展開してから判定する．
- 未知のツール，追加の引数，想定外の型は再帰的にたどり，パスらしいキーの文字列と，その他の4096文字以内の1行の値を場所の候補とする．本文で誤拒否された場合も[拒否時の手順](../../AGENTS.md#実行前フックが操作を拒否したとき)に従う．
- 書き込みはツール名から推定する．`shared/` と `sources/` への書き込みを拒否するが，独自の操作名，サーバー内部で選ぶ保存先，ディレクトリ列挙の範囲までは判定できない．

## 設計判断と検証範囲

シェルは構文木からコマンドごとに読み書きを判定し，コマンド列全体に同じ判定を適用しない．全体に適用すると，設定の閲覧と無関係な変更の組合せが設定変更に，解析器の本文に含まれるURLが通信に見えるためである．テストでは，これらと，実際に設定を書き換える場合やURLを通信関数に渡す場合を区別する．

ファイルのリンク数の検査は採用しない．無関係なハードリンクやUNCパスも拒否するためである．動的importについては，定数の引数（位置・キーワード）とimport文の別名（モジュール別名とfrom importの別名）だけを解決し，変数の値や`sys.path`の変更などのデータの流れと動的コードの評価は追わない．秘密情報の隔離はOSの権限で担う．

- [tree-sitter-bash 0.25.1](https://pypi.org/project/tree-sitter-bash/0.25.1/)（MIT）は既存のTree-sitter基盤を共用する．Windows，Linux，macOS向けのwheelがある．PowerShellは `pwsh` をプロファイルなしで起動し，標準入力を [Parser.ParseInput](https://learn.microsoft.com/dotnet/api/system.management.automation.language.parser.parseinput) に渡す．対象コードは実行しない．Windowsでの `python -m spsheet_core.guard` 相当の一時コピー起動は5回の中央値でRead 83 ms，Bash 100 ms，PowerShell 507 ms（`ConvertTo-Json` 採用時．uv・ハーネスを除く．`System.Text.Json` 移行後の計測は[PowerShellの負荷](#powershellの負荷)を参照）．常駐プロセスは使わない．
- 公式文書の例と配布設定を照合し，Codexの `turn_id` と `tool_input.command`，Claude Codeの `old_string` と `new_string`，Antigravityの `toolCall.args.CommandLine` を合成イベントで検査する．WindowsのCodex（`turn_id` 付きBash）とネイティブシェルはPowerShellと推定する．実際の既定シェルが異なる場合や，別のシェル方言では誤判定し得る．
- 構文エラー，対象不明・パーサー起動失敗，明確な違反は理由を分けて拒否する．いずれも拒否時の停止規則に従い，人が入力，依存関係，方針のいずれを確認すべきか判断する．編集断片が単独でPythonとして成立しない場合はパスの保護を適用し，断片からimportを推定しない．

## 操作と引数の対応

`commands` は起動プログラムとコードの境界を取り出し，`operands` はファイル入力，出力，通信先を判定側に渡す．実行コードや引数全体にパスの正規化を適用しない．

| 対象 | 判定するもの | データとして扱うもの |
| --- | --- | --- |
| [Git](https://git-scm.com/docs/git) | [commit](https://git-scm.com/docs/git-commit) の `-F` と [grep](https://git-scm.com/docs/git-grep) の `-f` は入力．`diff --output` は出力．グローバルの `-C` は作業ディレクトリ指定 | `grep` と [log](https://git-scm.com/docs/git-log) の `-F` は値を取らない．`commit -C` はコミット，`grep -C` は行数，`commit -m` は本文 |
| コピー・検索 | コピー元は入力，宛先は出力．検索の対象ファイル，パターンファイルは入力 | 検索語，glob，PowerShellの `Set-Content -Value` |
| [Python](https://docs.python.org/3.14/using/cmdline.html) | `-c` はコード，`-m` はモジュール，`-` は標準入力，ファイル名はスクリプトを選ぶ．`--` はオプションを終える．`open` と直接の `Path(...).open` はモードで読み書きを区別し，`Path.home()`，`/`，`.joinpath()`，`.expanduser()`，`os.path.join()` の定数結合も解決する | 標準入力・コード・ファイル名の後にあるプログラム引数．モジュールの引数は対応するCLIだけを解析する |
| uv・spsheet | `uv run` の実行先，`--changes`・`--reviewed-cells`・`request header/cells --verify` の入力，`-o`・`--save-as` の出力 | `--project`（spsheetの案件名），`--suggest`，`--reason` |

Gitはグローバルオプションを先に消費し，サブコマンドごとに値の有無と用途を決める．`grep` は検索語または `-e`・`-f` の後の `--` からパス指定を取り出す．区切りのないリビジョンとパスの曖昧さはGitに問い合わせて解決しない．

`commit -am` などは既知のフラグを順に読み，値を取るオプションで残りの文字か次の引数を消費する．tag・stash push・merge・notes add/appendのメッセージや[ghのPR作成](https://cli.github.com/manual/gh_pr_create)・Issue編集などの本文はデータ，メッセージファイルや `--body-file` は入力として扱う．PowerShellの表示コマンドでもリダイレクト先は独立に検査する．[New-Item](https://learn.microsoft.com/powershell/module/microsoft.powershell.management/new-item)の `-Value` は通常は内容，リンク種別が明示されていれば参照先とする．

spsheetの引数は，コマンドごとに `CLI_ARGS` に定義し，標準の `argparse` で解析する．`-o` と `--output` は同じオプションの別名で，併用した場合は最後の指定だけを出力先として検査する（`store`）．`CLI_APPEND` にあるオプションは指定順に値を蓄積する（`append`）．1回の指定で `--sheet` は1個，`--range-note`・`--mask-group` は2個の値を取る．`--send` などのフラグは値を取らない（`store_true`）．`request gas` では対象の重複をCLI側で拒否するため，`--id` と `--standalone` も `append` とする．`--standalone` は値を省略できる（`"?"`）．

`CLI_INPUTS` と `CLI_OUTPUTS` には解析後の引数名を登録する．フックは実CLIのモジュールを読み込まない．値の検証や案件内の保存先の決定は実CLIが行う．CLI変更時は [ArgumentTest](../../tests/test_guard.py) で，別名の組み合わせ，引数の個数，値の処理方式が実CLIと一致することを確認する．パスを取る引数を追加したら，抽出結果と許可・拒否の両方を試験する．

[Codex](https://developers.openai.com/codex/hooks/)の `turn_id` はイベントの識別に使う．シェル名を示すフィールドではない．[Claude Code](https://code.claude.com/docs/en/hooks)の Bash / PowerShell はツール名に従う．[Antigravity](https://antigravity.google/docs/hooks/) の `CommandLine` などネイティブシェルの文字列入力は，明示された `shell` があれば優先する．なければ，WindowsではAntigravityの `run_command` をWindows PowerShell 5.1，その他をPowerShell 7とし，Windows以外ではBashと仮定する．配列形式は引数をそのまま使う．

入れ子の [Bash](https://www.gnu.org/software/bash/manual/html_node/Invoking-Bash.html) は `-c`（`-ec` 等の複合フラグを含む）直後の1引数だけを解析する．[pwsh -Command](https://learn.microsoft.com/powershell/module/microsoft.powershell.core/about/about_pwsh) は後続をコマンドとして扱い，`-Encoded` 等の短縮形はエンコード形式として拒否する．`env` は `VAR=val`・`-u`/`--unset`・`-C`/`--chdir` を検査してから後続コマンドを展開し，`-S` は判定不能とする．`cmd /c`・`/k` は引数に分かれた単純な呼び出しだけ扱い，複合構文は判定不能として拒否する．未対応の明示シェル，`sh -c`，`zsh -c` も判定不能とする．

## PowerShellの負荷

Windows，PowerShell 7.7.1で `Get-Content README.md -First 3; git diff --stat; uv run python -m unittest discover -s tests` を実行せずに解析した．毎回新しいpwshを起動し，初回を除く10回の中央値（ms）を示す．一時コピーでParseInput，構文木の走査，JSON化をStopwatchで，Python側でプロセス呼び出しと復号・判定を計測した．残差には起動，入出力，終了等が含まれる．中央値の和は全体の中央値と一致しない．

| 方式 | 起動等の残差 | 構文解析 | 走査 | JSON化 | Python側 | 全体 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| ConvertTo-Json | 267 | 3.7 | 20.8 | 151 | 0.19 | 441 |
| System.Text.Json | 248 | 3.6 | 19.1 | 6.8 | 0.19 | 279 |

移行後のプロセス全体は初回を除く5回の中央値でPython起動込み377 ms，配布時のuv起動込み436 msだった．PowerShellイベントが直列に10回続けば約4.4秒，50回で約22秒に相当する．実利用の頻度分布は未計測．ファイルツールとBashはpwshを必要としない．入力を保持するキャッシュや常駐プロセスは，効果を裏付ける再利用率が不明で，入力の保持やプロセス管理も必要になるため導入しない．

## PowerShellの引数の扱い

PowerShellの `CommandAst` から，外部コマンド用の引数列と，cmdlet用のパラメーター名・値の組を取り出す．後者では `a,b` は位置を1つ占める2要素，`'a,b'` は単一の値，`'-First'` は文字列になる．`ps_operands` は名前付き引数を先に対応付けてから，空いている位置に値を割り当てる．割り当てる位置がない引数も，対象パスの候補として検査する．

| 操作 | 取り出す対象 |
| --- | --- |
| New-Item | 各PathとNameを組み合わせた作成先．Nameだけなら作業フォルダ内．リンクの明示的な参照先は別に検査 |
| Copy-Item / Move-Item | Path・LiteralPathをコピーでは入力，移動では変更対象とし，明示されたDestinationを出力とする |
| Set-Content / Add-Content / Out-File | ファイル名が出力．Value・InputObject・Encodingはデータ |
| Get-Content / Get-ChildItem / Get-Item / Test-Path / Select-String | 指定されたパスが入力．フィルター・検索語・入力文字列はパスに含めない |

[StaticParameterBinder.BindCommand](https://learn.microsoft.com/dotnet/api/system.management.automation.language.staticparameterbinder.bindcommand?view=powershellsdk-7.6.0) は採用しなかった．PowerShell 7.7.1でコマンドを実行せずに合成した構文木を渡すと，解決ありでは位置，短縮名，別名，排他的なPathとLiteralPathを識別できた．変数と式はASTのまま残る．新規プロセスでManagement，Utilityモジュールが読み込まれ，最初のバインドにそれぞれ約150 ms，40 msを要した（単回観測）．解決なしでは位置は番号，別名は入力どおりで対応付けが残る．フック内でコマンド解決やモジュールの自動読込みを行わない．Windows PowerShell 5.1ではAPIの存在とNew-Itemの構文を確認した．実行ポリシーにより計測用スクリプトは実行できず，バインド結果や速度の同等性は未確認．解析プロセスにはpwshを使う．

BashはTree-sitterの引数境界，Pythonは標準ASTの呼び出しとキーワード引数，spsheetはargparseと実CLIの定義照合を維持する．直接の `Path('dir', 'file')` は文字列定数だけを結合する．MCPは既知のツールと引数名の組で本文を区別する．いずれも入力の式を評価しない．

Gitのグローバル `-C` は後続の相対パスの基準になる．[merge](https://git-scm.com/docs/git-merge) の `-e`，notesの `-e` はフラグ，grepの `-e` は検索語を取る．[gh](https://cli.github.com/manual/gh_pr_review) の本文ファイル，grep・rgのパターンファイル，cp・mvの宛先，sortの出力などは，対応する短縮形でも同じ役割で検査する．[uv run](https://docs.astral.sh/uv/reference/cli/#uv-run) は `--directory`，モジュール，スクリプト，標準入力と後続の引数を区別する．

### PowerShellの標準エイリアスと共通パラメーター

PowerShell構文木のコマンド名だけを[標準エイリアスの定義](https://github.com/PowerShell/PowerShell/blob/master/src/System.Management.Automation/engine/InitialSessionState.cs)と照合する．`copy`・`cpi`・`move`・`mi`・`ni`・`gc`・`type`・`gi`・`gci`・`dir`・`sls` は共通，`cp`・`mv`・`ls`・`cat`・`ac` はWindowsだけで対応するcmdletに読み替える．Bash，直接の引数配列，`cp.exe` や `/bin/cp` には適用しない．OSはフックの実行環境と同じと仮定する．Windowsの `sc` は明示された `powershell.exe`（拡張子省略可）とWindows上のAntigravity `run_command`（明示シェルなし）でSet-Contentとする．ツール名だけで版が不明ならPowerShell 7を想定する．`PS_FILES` 外のPowerShellコマンドも構文木の `-Param:Value` とカンマ配列を展開して検査する．

[共通パラメーター](https://learn.microsoft.com/powershell/module/microsoft.powershell.core/about/about_commonparameters)のうちVerbose・Debugはスイッチで，`-Verbose:$false` のように値が付いたときだけその値を消費する．InformationVariableなどは次の値を消費する．テストではプロファイルなしのpwshで標準エイリアスと共通パラメーターの名前・別名・スイッチ型を照合する．ProgressActionは7.4以降の定義を使う．実行前フックからコマンド解決は行わない．

### パスの基準

対象または基準にドライブやUNC共有がある場合は[ntpath](https://docs.python.org/3/library/os.path.html)，それ以外はposixpathの `join` と `normpath` を使う．`C:/../docs` は `c:/docs`，`//host/share/../docs` は `//host/share/docs` となる．`C:/work` を基準にすると `C:docs` は `c:/work/docs`，`\docs` は `c:/docs` となる．別ドライブの相対指定 `D:docs` はそのドライブの作業場所を推定せず，判定不能として拒否する．

エイリアスと共通パラメーターはPowerShell 7.7.1のメタデータと照合し，Windows PowerShell 5.1では標準エイリアス一覧を確認した．非Windowsの分類とUNCは合成入力で検査する．

## 静的判定の限界

- cmdletの短縮名は対応する値付きパラメーターの範囲で解釈する．全パラメーターセットの妥当性，プロバイダー固有の動作，暗黙のコピー先，既存ディレクトリ内の最終ファイル名は判定しない．変数や式は記述された範囲だけを検査する．実行時の展開結果やパイプラインから渡る対象は確定できない．重複や値の欠落を検出した場合は判定不能として拒否する．

- 変数の値，ユーザー定義の別名，`npm run`・`make` などの定義ファイルから起動されるコマンド，実行中の作業ディレクトリ変更，Gitの設定から呼ばれる外部プログラム，任意のオプション体系やデータの流れは復元しない．未知のコマンドは位置引数と `--名前=値` の値を変更対象の候補とし，保護対象に一致した場合に拒否する．パスはイベントの作業フォルダ基準で，対象のファイルは開かない．
- 通常モードではファイル編集イベントから取り出せた `.py`・`.pyw` の新しい本文・置換部分・パッチ追加行を**書き込み時**に解析する．拡張子なしファイルも，イベントの本文がPythonとして解析できる場合に限り同じ対象にするが，Pythonでない本文は判定しない．シェルの出力で作るファイルの内容や，後でスクリプトを実行するときのファイル内容は読まない．
- 開発モードでは任意のコードを実行できる．鍵と許可・承認データは，[開発用の環境](README.md#開発用の環境)の運用条件で隔離する．
- シンボリックリンクやジャンクションの先は解決しない．
- パスを指定しない検索（Grep の既定範囲など）は，通常モードでもリポジトリ内のフックのファイルを読む．

## 変更するとき

- 保護対象は `protection.py`，判定は `guard.py` の `decide` に置く．新しいコマンドは `HUMAN_ONLY` か，ヘルプと同じく許可する一覧に分類する．
- [tests/test_guard.py](../../tests/test_guard.py) に，許可すべき操作と拒否すべき操作を両方のモードで追加する．過剰な拒否と見落としのどちらも回帰テストにする．
- 実行中のフックは，呼び出しのたびにリポジトリの `guard.py` を読み込む．構文エラーがあると，有効な `onFailure: block` の対象操作は拒否される．変更は一時フォルダの複製でテストしてから置き換える．
- フック設定（`.claude/settings.json` など）のコマンドや対象ツールを変えた場合は，各エージェントで信頼の確認と[動作確認](../user/agent-installation.md#hooks)をやり直す．
