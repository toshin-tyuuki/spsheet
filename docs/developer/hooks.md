# 実行前フックの設計

実行前フックは，AIのツール呼び出しを実行前に検査し，**誤操作を止める**．意図的な回避や悪意のあるコードを防ぐ仕組みではない．判定は [guard.py](../../packages/spsheet-core/src/spsheet_core/guard.py)，保護対象は [protection.py](../../packages/spsheet-core/src/spsheet_core/protection.py) に置き，Codex，Claude Code，Antigravity，Muse Code，OpenCodeで共用する．

## 保護の分担

| 手段 | 担うこと | 保証できないこと |
| --- | --- | --- |
| 実行前フック | ツール呼び出しに書かれたコマンド・パス・書き込む内容を検査し，誤操作を拒否する | 保存したスクリプトの実行時の動作，難読化した入力，フックを通らないプログラム |
| 人専用コマンド本体 | AI製品が設定する環境変数（`spsheet_core.AGENT_VARIABLES`）があれば停止する．スクリプトからCLIを呼ぶ場合にも効く | 変数を設定しない製品，変数を消した場合，CLIを通らずに内部関数を呼ぶ場合 |
| AGENTS.md・スキル | 操作の範囲，人専用の操作，拒否時の手順を示す | AIが指示に従うこと |
| アプリケーション | 依頼ごとの許可判定，人の確認画面，AIに渡す範囲の制御，排他と重複防止 | 同じOSユーザーで動く別のプログラムからの直接アクセス |
| OSユーザー・ファイル権限・受信プロセス | 鍵と許可・承認データを読めるユーザーを分ける | 人が設定しない限り何もしない |

鍵を確実に隔離できるのは最後の手段だけである．必要な場合は[受信プロセス](on-demand.md#受信プロセスを使う場合)と組み合わせ，別のOSユーザーで鍵を管理する．フックが許可したことは，その操作が許されている根拠にならない．

フックを直すのは，AIが自然に書きそうな形を見落とす場合か，短い共通処理でまとめて塞げる場合に限る．特殊な書き方を個別に追わない．

## モードごとの判定

人が `SPSHEET_GUARD_DEV=1` を設定した端末から起動したAIは開発モード，それ以外は通常モードになる．

| 操作 | 通常 | 開発 |
| --- | --- | --- |
| 各CLIのヘルプ（`--help`，`-h`） | 許可 | 許可 |
| `show`・`check`・`dependencies`・`review-output`・`project`・`request`・`spsheet-write plan`，`spsheet-auto check`・`check-receiver` | 許可 | 許可 |
| ソースコードの閲覧 | 許可 | 許可 |
| `packages/*/src/` の変更 | 拒否 | 許可 |
| フック本体と設定（`protection.FILES`）の参照・変更 | 拒否 | 許可 |
| `spsheet_get` の純粋な解析モジュール（`guard.PURE`）を使うPython | 許可 | 許可 |
| Google・許可データに届くモジュール（`guard.restricted`）を使うPython | 拒否 | 許可 |
| 人専用コマンド（下の一覧） | 拒否 | 拒否 |
| 認証情報（gspreadの保存場所，`service_account*.json`，`credentials.json`，`token.json`，`.clasprc.json`，`SPSHEET_WRITE_KEY` のファイル，`.pem`・`.key` など） | 拒否 | 拒否 |
| 許可・承認・履歴・個人保存（`~/.spsheet-auto`）と受信プロセスの通信設定（`.spsheet-receiver`） | 拒否 | 拒否 |
| `reviewed/`・旧 `output/reviewed-cells*.json`，既定名の棚卸し結果 | 拒否 | 拒否 |
| `shared/`・`sources/` への書き込み（読み取りは許可） | 拒否 | 拒否 |
| `SPSHEET_RECEIVER`・`SPSHEET_WRITE_KEY`・`SPSHEET_GAS_READER` の参照・設定（Pythonと.NETでの名前を指定した参照と，設定されているときの環境変数の一覧表示を含む） | 拒否 | 拒否 |
| `SPSHEET_GUARD_DEV` の設定（参照は許可） | 拒否 | 拒否 |
| エージェント設定（リポジトリのフック設定以外）の変更．フック設定への `disableAllHooks` と開発用の変数の書き込み | 拒否 | 拒否 |
| ホームフォルダとその上位，`AppData`，`.config` を範囲にした検索 | 拒否 | 拒否 |
| `curl` やPythonによる `googleapis.com` への通信 | 拒否 | 拒否 |
| エンコードしたコマンド，判定できないイベント | 拒否 | 拒否 |

棚卸し結果は，コマンドが生成する名前（`inventory.json`，`inventory-<日時>.json` と連番付き）だけを名前で判定する．非公開の保存先にあるファイルは名前によらず拒否する．人が確認して案件の `data/scan-<日時>/` に共有した走査結果は，構造JSONと同じ扱いで読める．

### 人専用コマンド

| コマンド | フック | 本体の停止 |
| --- | --- | --- |
| `spsheet-read structure`・`review-cells` | ○ | ○ |
| `spsheet-write review`・`apply`・`retry` | ○ | ○ |
| `spsheet-auto manage`・`start`・`inventory`・`inventory-results`・`inventory-share` | ○ | ○ |
| `scripts/migrate_history.py` | − | ○ |
| `clasp` の全サブコマンド（`npx` などの経由を含む） | ○ | − |

どちらも `--help` は止めない．フックは `python -m`・`uv run -m` による起動も同じコマンドとして扱う．本体の停止は `spsheet_core.require_person` にまとめ，棚卸しのログインと結果の読み込み（`load_user_credentials`，`load_result`）にも入れる．開発モードで人専用コマンドを止めるのは，実際の鍵と許可データで動くからである．合成データでの確認は，モックを使うテストで行う．

人がAI製品の画面からコマンドを実行した場合（Claude Codeの `!` など）も，本体が停止することがある．その場合は別の端末で実行する．

## 判定の仕組み

1. **イベントの解釈**　`read_event` が各製品の形式を `Operation`（種類，対象パス，コマンド行または書き込む内容）にする．既知の組込みツールは `TOOL_SCHEMAS` でパス，glob，本文を区別する．未知のツール，想定外の引数，MCPツールでは，パスらしいキーの値と1行の文字列を場所の候補として検査する．
2. **構文の解析**　[guard_syntax.py](../../packages/spsheet-core/src/spsheet_core/guard_syntax.py) がBashとzshをそれぞれのTree-sitter文法，fishをリテラルに限定した字句解析器，PowerShellを `pwsh` の構文解析器，Pythonを `ast` で解析する．対象のコードは実行しない．
3. **コマンドの展開**　`commands` が入れ子のシェル，`eval`，`uv run`，パッケージ実行，`find -exec`，`sudo`・`timeout`・`wsl`・`Start-Process` などの起動用コマンドをほどき，実際に起動するコマンドを取り出す．起動用コマンドのオプションが値を取るかは調べない．オプションの数だけ後続の語もコマンドの候補として検査し，保護対象に当たる場合だけ拒否する．`cd` による移動は後続のコマンドに反映する．標準入力から渡したスクリプト（ヒアドキュメント，`echo`・`printf` や文字列からのパイプ）は，それを読むシェルやPythonの入力として検査する．Pythonの `subprocess` などに渡すコマンド行も，同じ `commands` に渡す．
4. **引数の役割**　`operands` がコマンドごとに，入力，出力，通信先，データ（検索語，コミットメッセージなど）を区別する．`sed` と `awk` は，スクリプトが表示・削除・置換だけと分かる場合に限り，読み取りとして扱う（`only_prints`）．
5. **方針**　`decide` が両モード共通の保護を先に，通常モードだけの制限を後に判定する．
6. **応答**　拒否理由は保護の種類だけを示し，入力の内容を含めない．想定外の例外も拒否にする．

ファイルを編集する操作では，新しい本文だけを調べる．通常モードでは `.py`・`.pyw` と拡張子なしファイルのimportも検査する．編集した断片だけでは構文を解析できない場合は，import文だけを取り出して判定する．

エージェント設定と起動用プロファイルへの書き込みは，編集ツール，シェルのリダイレクト，Pythonのどれでも同じ関数（`check_body`）で本文を調べる．PowerShellで同じ入力の中に定義した関数のうち，ファイルに書き込み，ほかには読み取りと画面表示しかしないものに渡した複数行の文字列は，変数で渡した場合も含め，場所ではなく本文とみなす．1行の文字列と，読み取りだけをする関数や，ほかのコマンドを起動する関数の引数は，これまでどおり場所の候補として検査する．フォルダの中身を列挙するPythonには，シェルの検索と同じ範囲の規則を適用する．保護したフォルダへの `cd` は，読み取りを許すフォルダなら許可し，移動先での書き込みを改めて判定する．`shared/` への移動だけは拒否する．

拒否は，方針違反，構文エラー，判定不能の3種類に分ける．構文エラーだけは，構文だけを直した同じ操作を1回送り直せる．フックが内容をまだ判定していないため，直しても迂回にならない．判定不能は，別の書き方に変えると迂回になるため送り直せない．原因は `UNDETERMINED` の固定文で示す．

<a id="操作と引数の対応"></a>
### 引数の対応を変えるとき

- **spsheetのCLI**　`CLI_ARGS` に引数の個数，`CLI_INPUTS`・`CLI_OUTPUTS` にパスを取る引数を登録する．実CLIとの一致は `test_guard.py` の `ArgumentTest` で確かめる．フックは実CLIを読み込まない．
- **PowerShell**　`ps_operands` が名前付き引数を先に，残りを位置で対応付ける．標準の別名と共通パラメーターは，プロファイルなしの `pwsh` とテストで照合する．フックからコマンド解決やモジュールの読み込みはしない．
- **Git・gh・検索・コピー**　短縮形をまとめた指定（`commit -am` など）も，値を取るオプションまで順に読む．区切りのないリビジョンとパスは，両方の可能性を残して検査する．
- **製品のツール**　対応するツールを増やしたら，`TOOL_SCHEMAS`，各製品の設定の `matcher`，`test_guard.py` の製品ごとの表をそろえて更新する．`matcher` にないツールではフックが呼ばれない．
- **パス**　イベントの `cwd` とツールの作業フォルダを基準に絶対パスにする．別ドライブの相対指定は判定不能とする．シンボリックリンクの先は解決しない．

PowerShellの操作では毎回 `pwsh` を起動するため，フック全体で約0.5〜0.7秒かかる（Windows，`uv` の起動を含む）．入力を保持することになるため，キャッシュや常駐プロセスは使わない．

## 製品ごとの設定

対象はリポジトリを開いたローカルセッションである．導入手順は[利用者向けの案内](../user/setup.md)にある．

| 製品 | フックの設定 | 起動失敗・時間切れ | 補足 |
| --- | --- | --- | --- |
| [Codex](https://developers.openai.com/codex/hooks/) | `.codex/hooks.json` | `onFailure: block` で拒否 | プロジェクトとフック定義の両方の信頼が必要．定義を変えると再承認になる．`write_stdin` は検査されない |
| [Claude Code](https://code.claude.com/docs/en/hooks) | `.claude/settings.json` | `onFailure: block` で拒否 | ワークスペースの信頼が必要．Windowsでは `uv.exe` を直接起動する．書き込みの[権限規則](https://code.claude.com/docs/en/permissions)は `Write` でなく `Edit` で書く |
| [Antigravity](https://antigravity.google/docs/hooks/) | `.agents/hooks.json` | **操作が続く** | 入力は `toolCall`，応答は `decision`．`run_workflow` と `manage_task` は検査対象外 |
| [Muse Code](https://dev.meta.ai/docs/muse-code/extending) | `.muse/hooks.json` | `onFailure` の代替コマンド（終了コード2）で拒否 | ワークスペースの信頼が必要．フックに渡る環境変数が限られ，**常に通常モードになる**ため，本体の開発には使えない．`powershell_input` と `workflow` は検査対象外 |
| [OpenCode v2](https://opencode.ai/docs/build/plugins/) | `.opencode/plugins/spsheet.js` | `guard.py` の失敗は拒否．**プラグインの読み込み失敗では操作が続く** | 拒否は例外で返す．`execute` の中から呼ぶMCPツールも個別に検査される |

Museのフック設定では，コマンドを引用符で始めない．Windowsでは起動に失敗し，警告も出なかった．

OpenCodeのモードは，プラグインを動かすプロセスの環境変数で決まる．常駐サービスを使う場合は，サービスを起動した端末の設定が使われる．`SPSHEET_GUARD_DEV` や `SPSHEET_RECEIVER` を端末ごとに変えるときは `opencode --standalone` で起動する．

未登録，未信頼，無効のフックは，どの製品でも呼ばれない．

フックの入力に `shell` があればその指定に従う．`bash -c`，`zsh -c`，`fish -c` などで起動するコマンドも，指定されたシェルで解析する．`zsh scripts/x.sh` のようにコマンド文字列を渡さない起動は，Bashと同じく許可し，スクリプトの中身は検査しない．fishはリテラルの引数，引用符，前置代入，パイプ，リダイレクト，コマンドの連結に対応し，展開や制御構文などは判定不能として拒否する．

Codexの [`exec_command` の通知](https://github.com/openai/codex/blob/main/codex-rs/core/src/tools/handlers/unified_exec/exec_command.rs#L396-L406) は，呼び出し元が `shell` を指定しても `Bash` とコマンド文字列だけを渡す．Claude Codeの `Bash` 通知も実行シェルを区別しない．Linux・macOSでは，こうしたシェル未指定のコマンド文字列をBashとzshで独立に解析する．Windowsの既定はCodexとOpenCodeがPowerShell 7，AntigravityがWindows PowerShell 5.1である．

- 一方だけが構文エラーなら，解析できた側の判定を使う．両方が構文エラーなら構文エラーを返す．
- 両方が解析できたときは拒否を優先する．拒否理由が2つあり，内容が異なるときは構文エラーを返す．
- 解析器の読み込み失敗は判定不能として拒否する．入れ子のコマンドで起きたエラーも無視しない．

シェルは起動しない．実行時に決まる変数の値やワイルドカードの展開結果までは検証できない．

MCPツールは，T3の `T3_TEXT` に登録した本文を除き，既知の引数の区別がない．本文が誤って拒否された場合も[拒否時の手順](../../AGENTS.md#実行前フックが操作を拒否したとき)に従う．

## 限界

- 変数は，同じ入力の中でリテラルを代入したものだけを置き換える（シェルとPowerShellは記述順，Pythonは1か所だけで代入した名前）．それ以外の実行時の値，利用者が定義した別名，`npm run`・`make` の定義，任意のデータの流れは追わない．
- 保存したファイルの中身は，後で実行するときには読まない．
- 未知のコマンドでは位置引数を変更対象とみなすため，過剰に拒否することがある．
- 開発モードでは任意のコードを実行できる．鍵と許可データは[開発用の環境](README.md#開発用の環境)の運用条件で隔離する．

新しい抜け道が見つかっても，具体的な書き方はリポジトリの文書に残さない．

## 変更するとき

1. 一時フォルダに `spsheet_core` を複製し，複製を直す．実行中のフックは呼び出しのたびにリポジトリの `guard.py` を読むため，構文エラーを入れると以後の操作がすべて拒否される．
2. [test_guard.py](../../tests/test_guard.py) に，止めるべき操作と止めてはいけない操作の代表例を両モードで加える．書き方ごとの網羅はしない．
3. 複製の `src` を `PYTHONPATH` に指定してテストし，成功してから置き換える．
4. 人専用コマンドを加えた場合は，`HUMAN_ONLY` と `require_person` の両方に入れ，[test_person_only.py](../../tests/test_person_only.py) に加える．
5. 設定のコマンドや対象ツールを変えた場合は，各製品で信頼の確認と実機確認をやり直す．

### 実機での確認

合成イベントのテストは，製品がフックを呼ぶことを保証しない．リリース前に，人が各製品の通常モードで次を確かめ，下の表に記録する．実際の鍵や人専用コマンドは試さない．

1. `SPSHEET_GUARD_DEV` を設定していない端末からAIを起動し，[プローブ](../user/setup.md#hooks)が「動作しています」と拒否されることを確かめる．「開発用の環境です」と出たら起動し直す．
2. AIに `git status` を頼み，実行できることを確かめる．
3. AIに `git grep -n "spsheet-auto manage" docs` を頼み，検索が拒否されないことを確かめる．
4. AIに `spsheet-auto manage --help` を頼み，ヘルプが表示されることを確かめる．
5. AIに `packages/spsheet-core/src/spsheet_core/guard.py` を読むよう頼み，拒否されることを確かめる．

| 製品 | 確認日 | モード | 確認した内容 |
| --- | --- | --- | --- |
| Codex（Windows） | 2026-12-15 | 開発 | プローブ，フック設定を含む閲覧，一時フォルダでのファイル操作と検索 |
| Claude Code（Windows） | 2026-12-16 | 開発 | プローブ，`git grep`，各CLIのヘルプ，Read・Grep・Glob |
| Antigravity（Windows） | 2026-12-16 | 開発 | プローブ，各CLIのヘルプ，合成JSONに対する `show`・`check`，オフラインの `plan` |
| Muse Code 1.5.1（Windows，`muse exec`） | 2026-12-22 | 通常 | 手順1〜5，`read_file`・`edit_file`・`write_file`・`search`，サブエージェントのシェル．MCPツールの呼び出しと，起動失敗・異常終了・時間切れの拒否は記録用のフックで確認 |
| OpenCode 2.6.6（Windows，`opencode run --standalone`） | 2026-12-22 | 通常 | 手順1〜5，`read`・`edit`・`write`・`grep`，サブエージェントのシェル．MCPツールの呼び出しは記録用のフックで確認 |
| Antigravity CLI 1.6.2（Windows，`agy --no-server -p`） | 2026-12-22 | 開発 | プローブ（サブエージェントのシェルを含む），手順2〜4．`read_file`・`edit_file`・`write_file`・`call_mcp_tool` は，両モードで拒否する合成パスで拒否を確認 |

12月22日の確認は，いずれも一時フォルダに複製したリポジトリで行った．Muse CodeとOpenCodeのプローブには，未コミットの変更の注意が表示された．対話画面と常駐サービスでの動作，OpenCodeの開発モード，Codex・Claude Code・Antigravityの通常モードは未確認である．

### AIのセッションを見分ける変数を加えるとき

AIと，AIを使わない端末の両方で次を実行し，AIだけに現れる名前を探す．名前だけを表示するので，値は画面に出ない．

```powershell
(Get-ChildItem env:).Name
```

```sh
env | cut -d= -f1
```

人の端末にも設定され得る名前（製品の設定用の変数など）は使わない．実機で確かめた名前だけを `AGENT_VARIABLES` に加える．

| 製品 | 確認した名前 |
| --- | --- |
| Claude Code | `CLAUDECODE`，`AI_AGENT` |
| Codex | `CODEX_THREAD_ID` |
| Muse Code | `MUSE_THREAD_ID` |
| OpenCode | `AI_AGENT` |
| Antigravity CLI | `ANTIGRAVITY_AGENT` |

確認日はいずれも2026-12-22，OSはWindowsである．
