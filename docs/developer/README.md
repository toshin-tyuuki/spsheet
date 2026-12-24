# 開発者ガイド

spsheetは，Google スプレッドシートの調査と変更を扱うPythonのuvワークスペースである．開発では合成データとモックを使い，認証情報や実案件にアクセスしない．

AIに実装やテストを依頼するときは [spsheet-dev](../../.agents/skills/spsheet-dev/SKILL.md) を使う．実シートを扱う場合は，[通常利用の環境でAIを開き，依頼に合うスキルを選ぶ](../user/setup.md)．

## 開発と検証

ロックファイルに記録された依存関係を用意し，全テストと依存関係の監査を実行する．全テストは[開発用の環境](#開発用の環境)に限って実行する．フックの試験（`tests/test_guard.py`）がリポジトリのフック設定を読むためである．通常の環境では，フックの設定を読まないテストファイルだけを個別に実行する．

```text
uv sync --locked
uv run --locked --no-sync python scripts/run_tests.py
uv audit --locked
uvx ruff@0.17.8 check --fix .
uvx ruff@0.17.8 format .
git diff --check
```

Pythonのコードは，コミット前にRuffで整形する．規則と版は `pyproject.toml` に固定する．検査するのは構文エラー，未使用の名前，importの順だけである．`check --fix` は未使用のimportを消すため，別のファイルがそこからimportしている名前まで消えることがある．名前は定義元からimportし，修正後に全テストを実行する．Ruffの版を上げるときは，全体の整形とこの手順の版の更新を同時に行う．

全体の整形だけのコミットは `.git-blame-ignore-revs` に記す．`git blame --ignore-revs-file .git-blame-ignore-revs <ファイル>` で，整形を除いた変更元を調べられる．

`scripts/run_tests.py` は `python -m unittest discover -s tests` と同じテストを複数のプロセスで並列に実行し，失敗の内容と，時間のかかったテストを表示する．並列数は `-j`，対象のファイルは `-p` で変えられる．

PATHに `pwsh` がない場合，フックの試験ではPowerShell 7の起動が必要なテストとサブテストだけをスキップする．PowerShellの構文解析や別名の扱いを変更したときは，`pwsh` が使える環境でも試験する．

テストファイルを個別に実行するときは `discover` を使い，`-p` でファイルを指定する．テストは `tk_support` などの補助を `tests/` 直下から読み込むため，`python -m unittest tests.test_write` の形では読み込みに失敗する．

```text
uv run --locked --no-sync python -m unittest discover -s tests -p test_write.py
```

テストは，何を読み・承認し・送信し・公開し・記録するかという契約，安全性，健全性に限る．画面の配置や大きさ，ボタンの文言，クリック手順，内部の呼び出し順に密に結合したテストは置かない．GUIテストが操作する部品は文言でなくウィジェットの `name` で，一覧の行は表示文言でなく履歴IDなどで特定する．画面の見切れは，下の手順で撮影した画像で確かめる．画面に関わる安全上の判断（既定の選択など）は関数に切り出して試験する．検出力が変わらない範囲であれば，既存テストの書き換えや，準備処理の共通化などのリファクタリングを認める．

通常のテストは画面を開かず，GUIテストはスキップされる．Tkとデスクトップ環境でGUIテストを実行するときは，`SPSHEET_RUN_GUI_TESTS=1` を設定して同じコマンドで実行する．GUIテストではウィンドウが前面に出ることがある．窓どうしがフォーカスを奪い合うため，並列数の既定値は2に下がる．

Windowsで合成画面を撮影する場合は，`SPSHEET_CAPTURE_TK=1` を設定して次を実行する．撮影先は `docs/_build/screenshots/` で，対象窓の識別条件は[撮影ヘルパー](../../tests/tk_screenshot.py)にある．

| 撮影されるファイル | 実行するもの |
| --- | --- |
| `cells-review.png` | `-p test_review_cells.py` |
| `structure-review.png` | `-p test_on_demand.py -k test_structure_dialog_separates_this_read_and_future_grant` |
| `write-review.png` | `-p test_auto.py -k test_review_window_outcomes_match_screen_result_and_history` |
| `gas-share-review.png` | `-p test_gas.py -k test_window_shares_only_after_confirmation` |
| `gas-review.png` | `-p test_gas_change.py -k test_gas_change_review_discard_and_post_export` |
| `manage-review.png` と `synthetic-permissions-*.png` | `uv run --locked --no-sync python tests/_manage_ui_probe.py` |

`-p` で始まる行は `uv run --locked --no-sync python -m unittest discover -s tests` に続けて指定する．

利用者向けの画面画像（`docs/user/images/`）は，画面を変えたときに作り直す．上の撮影結果を確認してから同名で置き換えるか，`scripts/sample_ui.py <画面名>` で合成データの画面を開いて撮影する．画面名は `cells`，`structure`，`gas`，`write`，`manage` である．タイトルの「【サンプル】」は撮影前に確認し，実データが写っていないことを確かめる．

性能測定は[数式解析と合成ベンチマーク](formula.md)，構文の根拠は[Google Sheets数式の公開資料](sheets-syntax.md)を参照する．

## 開発用の環境

通常環境では `packages/*/src/` と実行前フック本体・設定を変更できない．本体やフックを修正する場合は，人が専用端末で `SPSHEET_GUARD_DEV=1` を設定して起動した開発用AIを使う．AI自身で環境を切り替えない．この変数はユーザー共通の設定に保存しない．開発時は鍵や許可データを読めないOSユーザーを使う．作業後は専用端末を閉じる．コミットは人が依頼した場合に限り，AIはこの手順を理由にコミットしない．変更がコミットされた後，人が通常環境で[フックを再確認する](../user/setup.md#hooks)．

開発環境は任意コードを実行できる．実案件のオンライン依頼や管理画面は起動せず，鍵・許可・承認データにも触れない．詳しい判定と保護範囲は[実行前フックの設計](hooks.md)にある．

コマンドの入口（`spsheet-read` など）は作業ディレクトリを `sys.path` に加えずに起動する．作業ディレクトリ内の `gspread.py` などで依存モジュールを差し替えられないようにするためである．`python -m spsheet_get.structure` のようにモジュールとして実行する場合は `python -P` を付ける．

## 依存関係の保守

Python 3.14以降を使う．直接使うライブラリは該当パッケージで宣言する．棚卸しコマンド（`spsheet-auto inventory`，結果確認の `inventory-results`，共有の `inventory-share`）のOAuth依存 `google-auth-oauthlib` は `spsheet-auto` の任意依存 `inventory` で管理する．棚卸しを使う環境では `uv sync --locked --package spsheet-auto --extra inventory` で同期する（現行の gspread が推移的に要求するため，通常の同期でもインストールされる）．更新時は `uv lock --upgrade-package パッケージ名` で対象を絞り，`uv sync --locked`，全テスト，必要な性能測定を行う．`uv.lock` を更新し，利用者に影響する変更と更新手順を[変更履歴](../../CHANGELOG.md)に記す．

## パッケージ

| パッケージ | 主な役割 |
| --- | --- |
| [spsheet-core](../../packages/spsheet-core/src/spsheet_core/) | 共通保存先，Google接続，許可・履歴，画面，実行前フック |
| [spsheet-read](../../packages/spsheet-read/src/spsheet_get/) | 構造・数式の取得，依存関係の一覧，セル確認，GASの機密情報のマスキングと共有 |
| [spsheet-write](../../packages/spsheet-write/src/spsheet_write/) | Sheets・GASの変更案の検査，確認，適用 |
| [spsheet-auto](../../packages/spsheet-auto/src/spsheet_auto/) | 人が起動する受信プロセスと管理画面 |

## 変更時に確認する

- 確認画面には [review_style.py](../../packages/spsheet-core/src/spsheet_core/review_style.py) の名前付きフォント，ボタンの種類，`listbox`，`text_box`，`tooltip`，`segmented_choice` を使う．画面ごとに色やフォントを直書きしない．窓の大きさ，折り返し幅，表示を切り替えるしきい値は96dpiで決め，`fit_window` か `px` を通して文字の大きさに合わせる．最初の窓は `tk.Tk()` ではなく `new_root` で開く．`winfo_width` などで測った値は拡大しない．判断に必要な情報と安全上の注意は常に表示し，補足はツールチップに置く．
- 読み取り出力を変える場合は，抽出，シート名や文字を伏せる処理，検査，表示，未対応形式の拒否を追う．
- 変更・適用経路は入力検査，許可判定，人の確認，送信直前の再照合を確認する．
- 保存先や実行ロックは一時ディレクトリに分離し，失敗時の既存データを保つ回帰試験を追加する．
- 保存形式（履歴DB，共有記録，仮名の索引など）の互換を切るのは，互換を維持するコストが大きく，移行スクリプトを用意することで保守性を向上できる場合に限る．旧形式の処理は本体に残さず [`scripts/migrate_history.py`](../../scripts/migrate_history.py) に移し，どの旧版からも一度で移せること，失敗時に元のデータを変えないこと，再実行しても安全なことを合成DBで試験する．本体は旧形式を検出したら移行を促して止める．手順は[DBの更新と復旧](integration-db.md)と[変更履歴](../../CHANGELOG.md)に記す．
- ハーネスの設定を変える場合は公式資料と照合し，合成イベント試験と実際のハーネスでの確認を区別する．
- 利用者向け，実行AI向け，設計資料のうち影響するものを更新し，リンクと操作例を実装に照合する．

## 保証と運用上の制約

実行前フックはAIツールからの操作を制限する．同じOSユーザーで動く任意のプログラムから認証情報を隔離する機能ではない．別OSユーザー間でファイルを共有する場合は，親ディレクトリを含む実際のアクセス権が意図どおりか確認する．

Google Sheets側には，読み取った状態と更新時点のあいだの外部編集を原子的に防ぐ仕組みがない．送信直前に対象と差分を再照合するが，競合を完全には排除できない．送信後の結果が不明なときは再送せず，試行IDと外部状態を照合する．

履歴DBを更新するときは，同じDBを開くwriter，receiver，管理画面を停止し，DBとWAL等の副ファイル，配置の記録・候補を保全してから起動する．手順は[DBの更新と復旧](integration-db.md)を参照する．DBと配置したファイルは一つの原子的操作では更新できないため，送信後のバックアップをそのまま戻してはならない．

別OSユーザー間のACL，実際のGoogle API応答，ハーネス固有のフック起動は，合成試験だけでは確認できない環境固有の事項である．必要な場合に対象環境で個別に確認する．

## 文書の配置

利用者向けの操作手順は `docs/user/`，AIエージェント向けの手順は `docs/operator/`，実装と保守の資料は `docs/developer/` に置く．現行の操作方法と実装契約については，各領域の文書を正本とする．改修時の影響範囲は[システム仕様書](../spec/SPEC.md)の「ファイル相関表」で確認できる．

[実行方式と許可判定](on-demand.md) · [ハーネスのフック設計](hooks.md) · [GAS設計](gas.md)

[履歴DB v8の更新と復旧](integration-db.md)
