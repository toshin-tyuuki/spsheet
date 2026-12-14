# 実行前フックの方針

実行前フック（[guard.py](../../packages/spsheet-core/src/spsheet_core/guard.py)）は，AIのツール呼び出しを実行前に検査し，誤操作を拒否する．保護対象は [protection.py](../../packages/spsheet-core/src/spsheet_core/protection.py) に定義する．Codex，Claude Code，Antigravityで同じ判定を使う．

## 保護の分担

| 手段 | 担うこと | 保証できないこと |
| --- | --- | --- |
| 実行前フック | ツール呼び出しに書かれたコマンド・パス・書き込む内容を検査し，誤操作を拒否する | ファイルに書いて後から実行したコード，コマンドの出力をシェルに渡す実行，エンコード以外の難読化，フックを通らないプログラム |
| AGENTS.md・スキル | 操作の範囲，人専用の操作，拒否時の手順を示す | AIが指示に従うこと |
| アプリケーション | 依頼ごとの許可判定，人の確認画面，開示範囲の制御，排他と重複防止 | 同じOSユーザーで動く別のプログラムからの直接アクセス |
| OSユーザー・ファイル権限・受信プロセス | 鍵と許可・承認データを読めるユーザーを分ける | 人が設定しない限り何もしない |

鍵を確実に隔離できるのは最後の手段だけである．フックが許可したことは，その操作が許されている根拠にならない．[受信方式](on-demand.md#任意の受信方式)と鍵の分離は，この変更でも変えていない．

## モードごとの判定

人が `SPSHEET_GUARD_DEV=1` を設定した端末から起動したAIは開発モード，それ以外は通常モードになる．

| 操作 | 通常 | 開発 |
| --- | --- | --- |
| 各CLIのヘルプ（`--help`，`-h`） | 許可 | 許可 |
| `show`・`check`・`review-output`・`project`・`request`・`spsheet-write plan`，`spsheet-auto check`・`check-receiver` | 許可 | 許可 |
| ソースコードの閲覧（読み取りツール，読み取りだけのシェルコマンド） | 許可 | 許可 |
| `packages/*/src/` の変更 | 拒否 | 許可 |
| フック本体と設定（`protection.FILES`）の参照・変更 | 拒否 | 許可 |
| `spsheet_get` の純粋な解析モジュール（`formula`，`syntax`，`redact`，`compact`，`review_output`，`check`，`show`，`progress`）のimport | 許可 | 許可 |
| Google・許可データに届くモジュール（`gspread`，`spsheet_core.google`・`access`・`permissions`・`receiver`，`spsheet_write`，`spsheet_auto`，上記以外の `spsheet_get`）を使うPython | 拒否 | 許可 |
| テスト，ベンチマーク，プロファイリング，依存関係の更新 | 内容による | 許可 |
| 人専用コマンド（`spsheet-read structure`・`review-cells`，`spsheet-write review`・`apply`・`retry`，`spsheet-auto manage`・`start`） | 拒否 | 拒否 |
| 鍵（gspreadの保存場所，`service_account*.json` など，`SPSHEET_WRITE_KEY` のファイル，`.pem`・`.key`） | 拒否 | 拒否 |
| 許可・承認・履歴・個人保存（`~/.spsheet-auto`）と受信方式の通信設定（`.spsheet-receiver`） | 拒否 | 拒否 |
| 旧 `reviewed/`・`output/reviewed-cells*.json` | 拒否 | 拒否 |
| `shared/`・`sources/` への書き込み（読み取りは許可） | 拒否 | 拒否 |
| `SPSHEET_RECEIVER`・`SPSHEET_WRITE_KEY` を含むシェル操作 | 拒否 | 拒否 |
| `SPSHEET_GUARD_DEV` の設定（参照 `$env:SPSHEET_GUARD_DEV` は許可） | 拒否 | 拒否 |
| エージェント設定（リポジトリのフック設定以外の `.claude/settings*.json`，`.codex/config.toml` など）の変更．フック設定への `disableAllHooks` と開発用の変数の書き込み | 拒否 | 拒否 |
| ホームフォルダとその上位，`AppData`，`.config` を範囲にした検索 | 拒否 | 拒否 |
| `curl` やPythonによる `googleapis.com` への通信 | 拒否 | 拒否 |
| エンコードしたコマンド（`-EncodedCommand`），判定できないイベント | 拒否 | 拒否 |

開発モードでも人専用コマンドを拒否するのは，実際の鍵と許可データで動くからである．合成データでの確認は，モックを使うテストで行う．

## 判定の仕組み

1. **イベントの解釈**　`read_event` が各エージェントの形式（`tool_name`/`tool_input`，Antigravityの `toolCall`）を `Operation`（種類，対象パス，コマンド行または書き込む内容）にする．ツール名から，シェル・読み取り・書き込み・検索を区別する．引数名に `path`・`file`・`dir` などを含む値をパスとし，作業フォルダを基準に絶対パスにする．`~`，`$HOME`，`%APPDATA%` などを展開し，`./` と `name/../` を畳む．形式が読めない，コマンドが文字列でない，書き込み先がない場合は拒否する．
2. **シェルの解析**　`commands` がコマンド行を `;`，`&&`，`|`，括弧で区切り，各コマンドの実行プログラムを取り出す．`uv run`，`&`，`Start-Process`，`cmd /c`，`bash -c "…"`，`pwsh -Command`，`python -m` の内側も見る．`git grep 'spsheet-auto manage'` のような引数中の文字列は実行とみなさない．読み取りだけのコマンド（`cat`，`rg`，`Get-Content`，`git diff` など）で，ファイルへのリダイレクトがなければ読み取りとして扱う．
3. **方針**　`decide` が両モード共通の保護を先に判定し，通常モードだけの制限を後に判定する．
4. **応答**　Claude CodeとCodexには `permissionDecision: deny`，Antigravityには `decision` を返す．想定外の例外も拒否として返す．入力の内容は応答に含めない．拒否理由は保護の種類を示し，人専用コマンドではコマンド名を示す．

拒否理由の末尾には共通の手順を付ける．AIは拒否された操作とそれに依存する作業を止め，人の対応を待つ．依存しない作業は続けてよい．

## MCPツール

MCPサーバーのツールはローカルファイルを読んだり外部に公開したりできるので，Claude CodeとCodexの設定では `mcp__.*` もフックの対象にする．`permissions.deny` の `Read(...)` などのファイル規則がMCPツールに適用されることは前提にせず，フックで判定する．

- 引数の名前と入れ子はサーバーごとに異なるので，`path` などの名前の値に加え，入れ子を含む1行の文字列値をすべて場所の候補として判定する．複数行の値は文書の本文とみなして判定しない．
- 鍵，許可・承認データ，旧 `reviewed/`，`shared/` への書き込み，エージェント設定の変更は，組込みツールと同じく拒否する．ツール名に `write`・`edit`・`create` などを含むものを書き込みとみなす．
- 1行の文字列に保護対象の名前（`service_account*.json` など）が含まれるだけでも拒否する．誤って拒否された場合は，その名前を含めずに依頼し直す．
- パスの値からフォルダ全体を列挙するツールの検索範囲は判定しない．Antigravityはツール名の形式を確認できていないため，配布設定にMCPを加えていない．

## 文字列での判定の限界

- 鍵の名前，`.spsheet-auto`，`SPSHEET_RECEIVER` などの保護対象の名前は，シェルのコマンド行に現れるだけで拒否する．文書やコードの中でこれらを探すときは，シェルではなく検索用のツール（Grep など）を使う．検索用のツールの検索語は判定に使わない．
- 書き込んだスクリプトを後から実行する場合，通常モードでは `.py` ファイルの内容にある直接importを検査するが，それ以外の手段は検査できない．
- 開発モードでは任意のコードを実行できる．鍵と許可・承認データは，[開発用の環境](README.md#開発用の環境)の運用条件で隔離する．
- シンボリックリンクやジャンクションの先は解決しない．
- パスを指定しない検索（Grep の既定範囲など）は，通常モードでもリポジトリ内のフックのファイルを読む．

## 変更するとき

- 保護対象は `protection.py`，判定は `guard.py` の `decide` に置く．新しいコマンドは `HUMAN_ONLY` か，ヘルプと同じく許可する一覧に分類する．
- [tests/test_guard.py](../../tests/test_guard.py) に，許可すべき操作と拒否すべき操作を両方のモードで追加する．過剰な拒否と見落としのどちらも回帰テストにする．
- 実行中のフックは，呼び出しのたびにリポジトリの `guard.py` を読み込む．構文エラーがあると，Claude CodeとCodexではすべての操作が拒否される．変更は一時フォルダの複製でテストしてから置き換える．
- フック設定（`.claude/settings.json` など）のコマンドや対象ツールを変えた場合は，各エージェントで信頼の確認と[動作確認](../user/agent-installation.md#hooks)をやり直す．
