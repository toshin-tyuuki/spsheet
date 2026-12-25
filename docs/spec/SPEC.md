---
generated_by: system-spec-writer
system_name: spsheet システム仕様書
system_id: spsheet
doc_type: spec
profile: system
mode: analysis
status: draft
created: 2026-12-17
updated: 2026-12-25
settings: ../../spec-settings.yaml
requirements: []
scope:
  - repository: spsheet
    include: [packages, tests, benchmarks, pyproject.toml, uv.lock, .python-version]
    exclude: [docs/spec]
    sub_scopes: []
units:
  - {name: core, role: 共通基盤・権限・履歴・保護機構, include: [packages/spsheet-core]}
  - {name: read, role: 読み取り・解析・情報開示, include: [packages/spsheet-read]}
  - {name: write, role: 変更案の検査・承認・適用, include: [packages/spsheet-write]}
  - {name: auto, role: 受信処理・管理画面, include: [packages/spsheet-auto]}
relations_search:
  - {repository: spsheet, path: docs}
  - {repository: spsheet, path: scripts}
  - {repository: spsheet, path: .agents}
---

# spsheet システム仕様書

> v1.3.0 の開発・リファクタリング用．改修時は「ファイル相関表」で関連箇所を確認し，該当する分冊で業務ルールと回帰テストを調べる．〔ヒアリング〕〔コード: pyproject.toml〕

## 1. 要約
<!-- section: summary -->

spsheet は，人と実行AIが Google Sheets の調査や変更を行うローカルツールである．〔ヒアリング〕
読み取り時は開示する情報を絞って案件内に保存する．書き込み時は承認内容と送信内容を照合し，結果を記録する．〔コード: read/execution.py，write/cli.py〕
設定された実行前フックはAIのツール操作を解析し，保護対象へのアクセスと人専用操作を拒否する．〔コード: core/guard.py，core/guard_syntax.py〕
Google Apps Script（GAS）では，人が配置したソースを読み込み，変更後のファイルを非公開の候補として人に渡す．〔コード: read/gas.py，write/gas.py〕
シートの更新やファイルの配置に成功しても，履歴の保存や依頼者への応答が失敗することがある．〔コード: core/outcome.py，read/publication.py，write/engine.py〕

## 2. 目的・用途
<!-- section: purpose -->

個人開発者は，実行AIに業務データの調査や変更案の作成を依頼する．データに機密情報が含まれる場合があるため，人がAIに渡す範囲と変更の可否を決める．結果が不明なときは，人が履歴と対象の状態を照合する．〔ヒアリング〕

操作例は[利用者向け資料](../user/quickstart.md)，依頼の制約は[実行AI向け資料](../operator/read.md)，DBの更新は[開発者向け資料](../developer/integration-db.md)を参照する．〔資料: docs/README.md，docs/developer/README.md，2026-12-17〕

## 3. 動作概要
<!-- section: overview-5w1h -->

spsheet は依頼をコマンド内で直接実行するか，人が起動した受信プロセスに転送する．〔コード: auto/server.py，read/request.py，write/cli.py〕

| 操作と担当 | コマンド | 実行場所・処理 | 得られるもの | 出所 |
|---|---|---|---|---|
| 調査（実行AI・人） | `spsheet-read request` | 直接または受信側で構造・指定行の値・セル・GASを処理 | 配置結果または照合結果 |〔コード: read/execution.py〕|
| 依存関係の一覧（実行AI・人） | `spsheet-read dependencies` | 明示したPythonリポジトリ・構造JSON・GAS manifestだけを統合し，依存関係の一覧と次の調査提案を生成 | 依存関係の一覧JSON |〔コード: read/dependencies.py，read/python_refs.py〕|
| 変更案の作成（実行AI・人） | `spsheet-write plan` | 変更案を検査して保存し，送信の指定があれば実行する | 提案ファイルと処理結果 |〔コード: write/cli.py〕|
| 確認・適用（人） | `review`，`apply`，`retry` | 変更案をオフラインで確認する，適用する，または再確認する | 差分・適用結果または候補 |〔コード: write/cli.py〕|
| 許可・履歴の管理（人） | `spsheet-auto manage` | 実行側で許可を設定し，試行ごとの履歴を調べる | 設定変更・履歴照合 |〔コード: auto/cli.py〕|
| 棚卸し（人） | `spsheet-auto inventory`，`inventory-results`，`inventory-share` | 人のGoogleアカウントで一覧を取得し，指定したファイルの依存関係を追跡する．人が選んだ範囲を匿名化して表示し，関係を相関図（Mermaid）として保存できる．フォルダを指定した場合は，配下の構造・見出し・設問・GASのソースを人が一括で確認して案件に共有できる | 個人保存先の棚卸し結果，案件の `data/scan-<日時>/` |〔コード: auto/inventory.py，auto/inventory_results.py，auto/inventory_diagram.py，auto/inventory_share.py〕|

## 4. 構成と処理の図解
<!-- section: architecture -->

spsheet のパッケージ間の矢印は依存する側から利用先へ向く．受信時の通信方向は「サブシステム間インターフェース」に示す．〔コード: packages/*/pyproject.toml，core/google.py，core/access.py〕

```mermaid
flowchart LR
    A["auto 受信・管理"] --> W["write 変更"]
    A --> R["read 取得・共有"]
    A --> C["core 共通基盤"]
    W --> R
    W --> C
    R --> C
    C --> S["Google Sheets"]
    C --> D[("許可・試行履歴")]
    R --> F[/"公開ファイル"/]
    W --> G[/"GAS変更候補"/]
```

実行側が操作ごとに許可を判定し，必要に応じて人に確認を求める．〔コード: read/execution.py，write/engine.py，auto/server.py〕

```mermaid
flowchart TD
    subgraph U["依頼者"]
        I["依頼を作成"] --> P["引数・提案を検査"]
        O["処理結果と反映状況を確認"]
    end
    subgraph E["実行側"]
        V{"許可判定"} -->|禁止| X["停止"]
        V -->|確認| H
        V -->|自動処理可| B["対象と条件を再検査"]
        B -->|不一致| X
        B -->|一致| T["公開・送信・候補配置"]
    end
    subgraph M["人の確認画面"]
        H{"内容を確認"} -->|見送り| X
        H -->|承認| B
    end
    subgraph D["保存先・外部"]
        L[("試行履歴")]
        F["共有先・Sheets・候補先"]
    end
    P -->|直接または転送| V
    T -->|実行予定を記録| L
    T -->|処理| F
    F -->|結果| L
    L --> O
    X --> O
```

Sheets の変更では，送信直前に対象を再取得する．再取得から更新までの間に別の利用者が編集すると，変更が競合することがある．〔コード: write/sheet_review.py の apply_once，write/engine.py，core/google.py の batch_update_bytes〕〔資料: docs/developer/README.md，保証と運用上の制約，2026-12-17〕

```mermaid
sequenceDiagram
    participant W as 変更処理
    participant H as 人または許可判定
    participant D as 履歴DB
    participant S as Google Sheets
    W->>S: 実行側で認証し変更対象を取得
    S-->>W: メタデータと現状
    W->>H: 選択対象と差分
    H-->>W: 承認
    W->>S: 同じタブIDを使って再取得
    S-->>W: 最新の状態
    alt 承認内容と一致し予約に成功
        W->>D: 選択を予約し送信開始を記録
        W->>S: batchUpdate
        alt 応答を照合できた
            S-->>W: 対象IDと各操作の応答
            W->>D: 適用結果を記録
        else 明示的な拒否
            S-->>W: 拒否応答
            W->>D: 未適用を記録
        else 応答不明
            W->>D: 結果不明として照合へ
        end
    else 不一致または予約失敗
        W-->>H: 送信前に停止
    end
```

## 5. ファイル・コンポーネント一覧
<!-- section: files -->

spsheet のコードを参照する際は，次の表の単位名を実装ディレクトリの略称として使う．例えば `read/cli.py` は `spsheet_get/cli.py` を指す．テストのパスは [tests/](../../tests/) からの相対パスで示す．〔コード: packages/*/pyproject.toml〕

| 単位 | 実装ディレクトリ | 主な責務 |
|---|---|---|
| core | [spsheet_core](../../packages/spsheet-core/src/spsheet_core/) | Googleへの接続，案件管理，保存先のリンク保護，実行前の操作判定，排他制御，許可判定，履歴と結果・AIへのメッセージの記録，管理画面の読取モデル，依頼の転送 |
| read | [spsheet_get](../../packages/spsheet-read/src/spsheet_get/) | 取得，構文解析，開示，配置，セル取得・検索・確認画面，構造開示画面，依存関係の一覧 |
| write | [spsheet_write](../../packages/spsheet-write/src/spsheet_write/) | 変更案の検査，現状の取得，承認，重複防止，変更の適用，GAS候補の作成 |
| auto | [spsheet_auto](../../packages/spsheet-auto/src/spsheet_auto/) | 待受け，管理画面，診断，棚卸しと走査結果の共有 |
| 共通 | [benchmarks](../../benchmarks/)，[tests](../../tests/) | 合成データで数式解析・構造抽出・セル検索を測定し，オフライン数式コーパス比較とモック契約検査を行う |

主なファイルと役割は次のとおり．`core/management_reads.py` は管理画面の一覧・許可・却下理由を一括取得する読取モデル，`core/task_shell.py` は確認画面の終了操作（破棄確認とモーダル子画面の判定）の共通部品，`auto/dashboard_data.py` は管理画面のTk非依存の検索・整形・照合準備，`auto/inventory.py`，`auto/inventory_results.py`，`auto/inventory_share.py` は人専用の棚卸しコマンド，`auto/inventory_graph.py` は棚卸し結果の関係の読み取りと追跡，`auto/inventory_diagram.py` は相関図の生成，`read/gas_records.py` はGASの案件・原本・共有記録，`read/review_cells_logic.py` はセル確認画面のTk非依存の判定と整形，`read/cell_fetch.py` はセル確認のTk非依存の取得処理，`read/structure_disclosure.py` は構造取得の開示確認画面，`read/sign_in_review.py` は人のGoogleログインでの読み取りを承認する画面，`read/cell_search.py` と `read/cell_search_panel.py` は検索提案の分割取得・照合と画面状態，`scripts/migrate_history.py` は履歴DBとGAS登録記録の一発移行スクリプトである．回帰テストは `tests/test_cell_review_headless.py` と `tests/test_sheets_write_audit.py` を参照する．〔コード: core/management_reads.py，read/cell_fetch.py，read/structure_disclosure.py，read/cell_search.py，read/cell_search_panel.py，scripts/migrate_history.py，tests/test_cell_review_headless.py，tests/test_sheets_write_audit.py〕

## 6. サブシステム間インターフェース
<!-- section: interfaces -->

spsheet は直接実行と受信プロセス経由の実行で同じ関数を使う．読み取りは `execute`，書き込みは `execute_local` が処理する．〔コード: auto/server.py，read/execution.py，write/cli.py〕

| 連携元 → 先 | 受け渡し | 変更時の照合先・出所 |
|---|---|---|
| read / write → auto | ループバック通信．`schema`，`request_ref`，`payload`，任意の `text` |〔コード: core/receiver.py，auto/server.py〕|
| auto → read | `read` と `args` を再解析し `access.run` 内で `execute` |〔コード: auto/server.py，read/execution.py〕|
| auto → write | 通常の変更案は `write` を提案に復元し `review` と `project` を `execute_local` に渡す．取り消しは元の依頼番号 `undo_ref` を `execute_undo_local` に渡し，実行側で復元案を作る |〔コード: auto/server.py，write/changes.py，write/undo_flow.py〕|
| write → read | 数式の名前解決，共有セルの証跡，GASの共有した版・仮名の照合 |〔コード: write/changes.py，write/gas.py〕|
| 棚卸し（auto）→ read | 構造の抽出（`structure.inspect_one`），数式とGASの参照解析，認証情報を伏せる処理（`gas_redact`，`secret_text`），案件の仮名．受信プロセスは経由しない |〔コード: auto/inventory_fetch.py，auto/inventory_share.py〕|
| 各実行側 → core | `PolicySnapshot`，試行ID，`Outcome`．書き込み用 `Store` が共通 `Store` を拡張 |〔コード: core/access.py，core/outcome.py，write/engine.py〕|
| AIエージェント → core | `tool_name`/`tool_input` または `toolCall` のイベントJSONを受け，拒否を対応形式で返す（Antigravity形式では許可も明示） |〔コード: core/guard.py の main〕|

機械可読形式 `spsheet.result/7` では，終了コードに加えて `status` と `effect` を確認する．例えば `no_change` と `applied` はともに 0，`unknown` と `applied_unrecorded` はともに 3 である．1 は拒否・見送り等，2 は入力不正，4 は別の依頼を処理中で今回の依頼を開始できなかったことを示す．見送り・却下の位置（`skipped_cells`，`denied_cells`，`denied_ops`）と任意のAIへのメッセージ（`feedback`，本文は履歴DBに保存しない）もこの形式で返す．Sheets変更で却下した場合は，一緒に承認する単位に含まれる操作の原案番号をすべて `denied_ops` に返す．〔コード: core/outcome.py，core/feedback.py，write/cli.py の denied_op_numbers〕

処理は確定した `Outcome` を直接返し，整数への変換はCLIの出口だけで行う．確定後に表示が失敗したり，AIへのメッセージ（`feedback`）が不正だったりしても，ローカルCLI（`outcome.run_json`）と受信側（`auto/server.py` の `dispatch`）は確定済みの結果と再送案内（`safe_next`）を保持し，未予期の例外は `errors.log` に記録する．確定前に例外が起きた場合は `unknown` とする．`SystemExit`・`KeyboardInterrupt` は，受信側では確定結果がなければそのまま伝播し，ローカルCLIでは `SystemExit` を終了コードに対応する結果に，`KeyboardInterrupt` を `unknown` にする．受信結果を受け取る送信側（`core/receiver.py` の `submit`）も，不正な `feedback` だけを落として記録し，結果本体の整合性を確認できない場合とは区別する．〔コード: core/outcome.py の run_json，auto/server.py の dispatch，core/receiver.py の submit〕

## 7. 外部との参照関係
<!-- section: relations -->

spsheet の利用元は，同じリポジトリでGitが管理する文書とコードから，コマンド名と利用手順を手掛かりに調べた．下位スコープはない．実案件，フックの設定，別リポジトリ，稼働中の呼び出し元は調査範囲外である．〔資料: Git管理ファイル一覧，AGENTS.md，docs，scripts，.agents，2026-12-22〕

矢印は，人，実行AI，外部サービスの間で依頼やデータが流れる方向を示す．〔コード: core/google.py，read/gas.py，write/gas.py〕〔ヒアリング〕

```mermaid
flowchart LR
    A["実行AI"] -->|依頼・提案| P["spsheet"]
    H["人"] -->|確認・運用| P
    P <-->|読取・変更| S["Google Sheets"]
    G["Google Apps Script"] -->|人が取得したファイル| P
    P -->|棚卸し（指定範囲の読み取り）| V["Drive・Apps Script・Sheets・Forms API"]
    P -->|非公開候補| H
    P -->|共有結果| A
```

| 方向・相手 | 接点と用途 | 出所 |
|---|---|---|
| 参照・Sheets | メタデータ・グリッドの取得，一括更新．サービスアカウントで接続する．読み取りの依頼だけは，人の承認後に，棚卸しで保存した人のOAuthログイン（`spreadsheets.readonly`）を使える（BR-002） |〔コード: core/google.py，read/structure.py，write/changes.py〕|
| 参照・GAS | 共有と変更候補はファイル連携で行い，Apps Script APIでソースの取得・反映・実行はしない．棚卸しコマンドだけが，人のOAuthログインでプロジェクトのメタデータと実行記録のほか，対象かフォルダを指定した場合に限りソースを読み取る（`script.projects.readonly`，`script.metrics`，`script.processes`）．フォルダを指定した場合は本文を非公開フォルダに保存し，人が確認した内容を案件に共有する |〔資料: [GAS設計](../developer/gas.md)，冒頭，2026-12-17〕〔コード: auto/inventory.py の SCOPES，auto/inventory_share.py〕|
| 参照・Google Drive | 棚卸しコマンドが，人のOAuthログインでファイルとフォルダのメタデータだけを一覧にする（`drive.metadata.readonly`） |〔コード: auto/inventory.py の DRIVE_BASE・BASE_SCOPES〕|
| 参照・Google Forms | 棚卸しコマンドが，対象かフォルダを指定した場合に設問と回答先を読み取る（`forms.body.readonly`）．回答は取得しない |〔コード: auto/inventory_fetch.py の _form_links〕|
| 被参照・実行AI | 設定された実行前フックでの操作判定，取得依頼，変更案，取り消しの確認依頼，機械向け結果 |〔コード: core/guard.py，write/cli.py〕〔資料: [依頼結果](../operator/results.md)，AGENTS.md，2026-12-17〕|
| 被参照・人 | 確認画面，管理，照合，再確認，取り消しと記録の削除 |〔資料: [運用](../user/auto.md)，[変更](../user/write.md)，2026-12-22〕|
| 被参照・保守スクリプト | 履歴DBの移行はDBの場所，排他制御，現行スキーマの雛形を利用する．画面見本の生成は各パッケージの画面や処理を直接呼び出す |〔コード: scripts/migrate_history.py，scripts/sample_ui.py〕|

## 8. ファイル相関表
<!-- section: file-correlation -->

spsheet の機能を変更するときは，次の経路に沿って呼び出し元と出力の利用先を確認する．

| 変更箇所 | 影響を追う経路 | 確認する契約 |
|---|---|---|
| 結果の項目 |〔コード: core/outcome.py，core/feedback.py → auto/server.py → core/receiver.py〕| 配置用の項目，AIへのメッセージ，終了コード，照合番号が送受信側で一致するか．確定後の例外・中断・不正な補足で確定結果と再送案内を保つか |
| AIに渡す範囲 |〔コード: core/permissions.py → core/access.py → read/execution.py，read/structure_disclosure.py → read/publication.py〕| 画面を開いた後に許可を取り消すと配置が止まるか．許可画面は読み込み時点の表示モードを基準にし，開いている間の期限切れで未操作の許可を延長しないか．構造の自動承認する内容は，明示選択で有効になるか．登録行のタブ名は，構造の自動承認に従って決まるか．手動セルとGASの詳細表示は今回の共有だけに効くか |
| 数式の解釈 |〔コード: read/syntax.py → read/formula.py → read/structure.py，write/changes.py〕| 集約結果と変更グループの依存判定．ブック単位の索引共有と式の解析キャッシュで結果が変わらないか |
| 依存関係の一覧 |〔コード: read/dependencies.py，read/python_refs.py → read/compact.py，read/review_output.py，read/gas.py → read/request.py〕| 提案は実行せず取得は既存の依頼で行うか，仮名・未解決・曖昧な参照を同一視しないか，GAS manifestの内部整合（ファイル数・大きさ・重複・親フォルダのリンク・ダイジェスト）を確認し，実行側の記録照合は先に `request gas --verify` で済ませるか．GridRangeのタブ全体・行列全体・片側開放・空範囲を単一セルにせず，表せない範囲は元のGridRangeを残すか．`-o` は親フォルダを作らず，既存の出力先やリンク切れを走査前に拒否するか |
| 人のログインでの読み取り |〔コード: auto/inventory.py → core/google.py → read/execution.py，read/sign_in_review.py → read/publication.py〕| 棚卸しが保存する `token.json` の場所と項目（`scopes`，更新用の情報）が `google.inventory_sign_in` の検査と一致するか．承認前にそのログインを使わないか．承認後は，依頼の終わりまで同じ接続を使い，途中でサービスアカウントに戻らないか．GAS，`--verify`，変更案の適用に使わないか（`tests/test_on_demand.py`） |
| 共有形式・仮名 |〔コード: read/redact.py → read/cell_selection.py → read/cell_exports.py → write/changes.py，auto/cli.py〕| 形式の版，決定的仮名と移出入（読み取り専用解決・非上書き），ブック，ハッシュ，照合用範囲 |
| 案件・ローカル保存先 |〔コード: core/projects.py → core/access.py，read/publication.py，read/cell_exports.py，read/gas.py〕| 案件内のリンク拒否，履歴・ロック・ログのハードリンク拒否，配置先とGAS取込先のパス検査 |
| AI操作の実行前判定 |〔コード: core/guard.py → core/guard_syntax.py，core/protection.py〕| イベント解釈，構文解析，保護パス・人専用操作の拒否，判定不能時の拒否，モード別の境界，起動用コマンドの後に続く人専用操作の拒否，既定名の棚卸し結果と認証情報の拒否．依頼引数（`--reason`，`--request-detail`）の表が実装と一致するか |
| 適用後の取り消し |〔コード: core/access.py → write/undo.py → write/undo_flow.py → write/engine.py，auto/cli.py〕| BR-029．保存期限・容量，競合時の停止，AIに返す情報，元の記録を削除する時点 |
| 変更案の操作・却下 |〔コード: write/changes.py → write/engine.py → write/sheet_review.py → write/approval.py → core/google.py，auto/cli.py〕| 権限分類，承認単位（グループと照合キーはロック外で準備し，送信直前はDBを再照合），却下記録，送信内容，応答検査．Sheetsの却下は，確認後に下部ボタンでは選択中の変更だけ・行ボタンではその変更だけを対象に記録し，確認をやめれば却下もAIへのメッセージも記録しないか．列18,278・ブック総セル1,000万をバックアップ複製込みの送信順に検査し，バックアップ名が既存タブ・提案の新規タブと衝突しないか，確認表示まで同じコンパイル結果を使うか．既存値は用途に必要な項目だけを保持し，送信直前の照合は生の取得値から作る固定長のダイジェストで行い，保持しない項目の変化も検出するか（`tests/test_sheets_write_audit.py`） |
| 棚卸しとフォルダの共有 |〔コード: auto/inventory.py → auto/inventory_fetch.py → read/structure.py，auto/inventory_links.py → read/gas_scope.py，auto/inventory_share.py → read/gas_redact.py・read/secret_text.py，core/access.py〕| 本文の形式か関係の抽出規則を変えたら `RELATION_VERSION` を上げるか．禁止・却下したブックと，それに結び付いたGASを除くか．承認前と途中の状態を案件に置かないか．共有した構造を `spsheet-read show` で読めるか（見出しは別ファイルに分ける）．人専用コマンドを増やしたら `core/guard.py` の表と `tests/test_person_only.py` にも加えるか |
| GAS共有時のファイル形式 |〔コード: read/gas.py → read/gas_redact.py → read/gas_scope.py，read/gas_records.py → write/gas.py〕| 名前と値の解決を `gas_scope` だけで行い，棚卸しと同じ結果になるか．部分共有，共有した版と原本の対応，却下記録，候補の配置結果．変更案の受理時に共有元と仮名生成情報を読み取り専用で照合し，未共有なら登録を作らず拒否するか．共有時に詳細表示したブックの集合は実行側の非公開記録にだけ保存し，共有manifestには形式識別子だけを置くか．形式識別子と記録が一致しない場合や旧形式の共有は，開示範囲を推測せず止めて再共有を求めるか．確認開始から候補確定まで，詳細表示した参照先の設定版の変化で止まるか．候補の実体と記録用ハッシュを同じ生成結果から作り，配置の失敗・結果不明時は既存の配置と復旧用の複製を残すか．静的テンプレートも通常の文字列と同じ開示判定を使うか |
| セル確認・構造開示 |〔コード: read/cell_fetch.py，read/cell_search.py，read/cell_search_panel.py，read/cell_selection.py，read/review_cells_logic.py → read/review_cells.py，read/execution.py，read/structure_disclosure.py〕| 可視範囲を覆うタイルを検索・先読みより先に読むか，検索提案は共有候補を変えず一致行の指定列だけを通常の選択経路で追加するか，一括追加中の値更新でも提案座標の仮名化を保つか，取得と開示画面がTk非依存でimportできるか（`tests/test_cell_review_headless.py`） |
| 確認画面の終了操作 |〔コード: core/task_shell.py，core/feedback.py → read/structure_disclosure.py，read/review_cells.py，read/gas.py，write/cli.py，write/gas.py，core/permissions.py〕| Esc・×・見送りで失われる入力や選択があれば1回だけ確認し（既定はキャンセル），確定後は確認しないか．モーダルな子画面の表示中は Esc を子画面に任せ，補助ウィンドウ（`mark_modeless`）は対象外か．見送りでは「AIへのメッセージ」を送信するため破棄対象に数えないか |
| 管理画面の読取 |〔コード: core/management_reads.py，auto/dashboard_data.py → auto/dashboard_history.py，auto/cli.py，core/access.py，core/permissions.py〕| 別ワーカーの検索では画面側の接続を使わず，行の選択では履歴DBに書き込まないか（`tests/test_dashboard.py`）．一覧・許可・却下理由を一括取得し，履歴検索で行ごとに理由を問い合わせないか．タイトル更新で選択とページを保つか．履歴の一覧は件数を載せず，詳細では種類ごとに件数を示すか（承認前の予約は「提案 N件・承認記録なし」と読む）．「結果不明」の絞り込みは結果不明だけを示し，見送り・禁止・停止と分けるか．完全な生成IDだけを完全一致で検索し，部分一致の検索と提案ファイルの探索は別ワーカーで行って古い結果を捨てるか．照合は反映を確かめた場合だけ自動記録するか．照合を別ワーカーで実行し，実行中は状態を表示して再実行を止めるか |
| 履歴DBの移行 |〔コード: scripts/migrate_history.py → core/access.py，write/engine.py〕| v5・v6・移行前のv7から現行形式へ一発で移し，補助表と既存行を保ち，変換できない記録があれば元のDBを変えずに止めるか，再実行しても安全か |

## 9. モジュール詳細
<!-- section: module-detail -->

spsheet の各分冊では，入力から出力までの処理，異常時の挙動，回帰テストを確認できる．〔コード: packages/*/pyproject.toml〕

- [core — 許可，履歴，接続，結果，実行前保護](core.md)
- [read — 数式解析，開示，公開証跡](read.md)
- [write — 差分，承認，予約，適用](write.md)
- [auto — 受信プロトコル，管理，診断](auto.md)

## 10. 画面仕様
<!-- section: screens -->

spsheet が人に確認を求める画面は，依頼の種類と許可設定によって変わる．〔コード: read/execution.py，write/cli.py，write/gas.py，auto/cli.py〕

棚卸しと走査結果の共有は画面を使わず，端末で確認する．既定の回答は「共有しない」である．[前回の結果から引き継いだ見出し](auto.md)は，共有時に再判定しない．〔コード: auto/inventory.py の _ask_yes_no，auto/inventory_share.py の build_bundle・_confirm_and_share〕

各確認画面は，対象ファイルの直下にAIの依頼理由を独立して示す（理由がなければ欄を出さない）．長い理由は折り返して数行で畳み，全文を開ける．選択肢が少ない設定は常に見える切替ボタンで示し，選択中を淡い塗りと枠で区別する（「禁止」は危険操作の色にする）．濃い塗りは確定ボタンだけに使う．警告色を付けた行は，選択中も分かるように先頭に記号を付ける．Esc・×・見送りで失われる入力や選択があれば確認を1回だけ出す（既定はキャンセル，確定後は出さない）．見た目は共通部品にそろえる．文字は4段階（補足9pt，本文10pt，小見出し12pt，見出し16pt）の名前付きフォント，子画面の背景は本体と同じ色，一覧と複数行の欄は共通の `listbox`・`text_box` を使う．窓の大きさ，折り返し幅，表の列幅は96dpiで決め，実際に描かれる文字の幅から求めた倍率（1未満にはしない）で拡大する．表や差分を見る確認画面と管理画面は，画面の7割に収まる範囲で最大1.25倍に広げて開く．Windowsでは，最初の窓を開く前に高DPI対応を宣言し，主画面の拡大率で描く．拡大率の違う画面へ移した窓は，Windowsが画像として拡大・縮小する．チェックボックスは，どの背景でも四辺が見えるように画像で描く．ボタンは1画面に確定ボタン1つだけを主ボタンとし，補助の強調と危険操作は別の色で示す．操作の補足はツールチップ（`Esc` を妨げない）に置き，安全上の注意は常時表示する．〔コード: core/review_frame.py の reason_block，core/review_style.py の new_root・segmented_choice・named_font・listbox・text_box・tooltip，core/task_shell.py の unsaved_items・confirm_discard〕

```mermaid
flowchart LR
    R -->|サービスアカウントで読めない| O["自分のログインで読むかの承認"]
    O --> S
    O --> C
    R["取得依頼"] --> S["数式や設定の今回共有する内容の選択"]
    R --> C["取得範囲と共有するセルの確認"]
    R --> G["共有するGASファイルの確認"]
    W["変更依頼"] --> P["変更の選択と差分の確認"]
    P -->|影響あり| I["削除影響の確認"]
    W --> E["GAS変更の選択・最終確認"]
    M["管理画面"] --> A["許可・対象範囲の編集"]
    M --> L["試行履歴・詳細"]
```

| 人が操作する画面 | 表示契機と入力・出力 | 関連ルール | 出所 |
|---|---|---|---|
| 自分のGoogleログインの使用 | 構造・指定行・セルの依頼で，サービスアカウントで読めず，使えるログインが保存されているときに，ほかの確認画面より先に開く．案件，対象ID，取得するもの，依頼の理由を示す．ファイル名は記録済みのものだけを示し，なければ承認するまで取得しないと表示する．「ブラウザで開いて確かめる」で対象を開ける．「自分のログインで読み取る」で今回の依頼だけを承認し，「今回は見送る」・Esc・×で見送る．却下と，今後の自動承認の選択はない | BR-002 |〔コード: read/sign_in_review.py，read/execution.py の _perform〕|
| 構造 | 対象 → AIからの依頼（理由） → 今回共有する内容（「シート名や文字を伏せる」「シート名や文字も共有する」．AIの希望を明示し固定例を表示） → 次回からの自動承認（折り畳み） → 決定 の順．画面は保存済み設定を表示・変更せず，今回の選択で保存済み設定は変えない．今後の自動許可と自動承認する内容は別に選び，取得と履歴の記録が済んでから保存する（`--request-detail` では今後の設定を変えない）．設定開閉と「AIへのメッセージ」ボタンは1行に並ぶ | BR-004，BR-009 |〔コード: read/structure_disclosure.py，core/feedback.py〕|
| セル | 初期の共有対象は空．初回表示は可視範囲を覆う20行×10列のタイルを優先して読み込み，検索や背景の先読みより先に表示する．ホバーの枠はセル全体を再描画せず更新する．範囲を分割して読み込み，検索結果を一括操作できる．検索提案では対象の単一列・照合条件・追加列を画面で確認・修正してから検索を開始し，検索用の取得を小分けにして到着順に照合する．検索提案は表と別の窓で表示し，窓を閉じても検索は続き，編集内容と結果は再表示時に保持される．提案元のブックとは別のブックに切り替えると検索提案は無効化され，旧提案で検索・追加はできない．検索中も可視範囲の読み込みを優先し，途中結果・中止・失敗・完了（一致なしを含む）を区別する．一致行の一覧から行を選ぶと該当セルに移動し，選んだ行または全一致行の指定列だけを通常の選択経路で追加できる．検索の表示や検索用の取得だけでは共有対象を変えない．AI提案の範囲を追加すると選択と仮名化を同時に適用するが，仮名化の無視を切り替えて選択を保てる．手動の仮名化と選択は別操作で，条件を指定して案件内で同じ仮名を使える．手動仮名化は範囲全体（未追加を含む）と追加済みだけを選べ，「追加済みだけ」では未追加・未読を変更せず，追加済みがなければ全体へ切り替えない．手動確認では既定でタブ名を伏せ，今回だけ実タブ名を含める選択は今回の共有だけに効き，個人保存には引き継がない．登録行を自動で取得するときのタブ名は，手動確認の選択ではなく構造の自動承認に従う（BR-005）．手動共有では，実タブ名を含める選択にかかわらず，仮名設定を読み込めなければ共有を中止する．却下・見送りの位置とAIへのメッセージを返す | BR-005，BR-007 |〔コード: read/review_cells.py，read/cell_selection.py，read/cell_fetch.py，read/cell_search.py，read/cell_search_panel.py〕|
| GAS | 貼り付け・ファイル・フォルダからの取り込み，ファイル単位の部分共有，構文色分け・行番号・検索付きプレビュー，変更候補の却下とコピー，AIへのメッセージを扱う．シート名や文字も共有するかは今回の共有だけに選び，別のスプレッドシートへの参照は仮名で示す参照先ごとに対象・詳細表示を選べる．選択は保存されず，選ばなかった参照先は仮名のまま残る．プレビューの検索は強調を1,000件までに抑えつつ，Enterで1,001件目以降にも進み，末尾から先頭へ戻ると通知する．最小の760×500でもファイル一覧とコードを表示し，配置先・取込操作と凡例は畳む | BR-008，BR-019，BR-022 |〔コード: read/gas.py，write/gas.py〕|
| Sheets変更 | 一緒に適用する変更は「変更 1・3（一緒に適用）」のように1行にまとめる．選択件数は行単位で数え，番号は変更案の操作番号を保つ．セル単位の書式変更前後，警告，必要に応じた非表示バックアップの追加，削除影響とAIへのメッセージを確認．差分の検索・ページ切替・「注意だけ表示」は表示だけを変え，選択中の変更は適用対象のままにする．下部の却下は選択中の変更だけ，行ごとの却下はその変更だけを対象とし，どちらも確認してから記録する（確認をやめれば却下もAIへのメッセージも記録しない）．設定開閉と「AIへのメッセージ」ボタンは1行に並ぶ | BR-014，BR-016，BR-022 |〔コード: write/cli.py，write/sheet_review.py，write/approval.py，core/feedback.py〕|
| 管理 | 許可と対象範囲を設定し（競合時は「競合の内容」を表示，期限切れは強調），自動実行を一時停止できる．許可画面は読み込み時点の表示モードを基準にし，開いている間に期限が切れても未操作の許可を変更扱い・延長しない．ブック一覧は，構造の取得が禁止・確認・自動（伏せる／含める）のどれかで示し，自動承認する内容は「構造と数式の取得」で「許可」を選んだときだけその下に入れ子で表示・編集できる．自動承認できない操作（任意のセルの値，GASソースの共有，既存タブの入力・上書き，削除，GASソースの変更）は「禁止する」のチェックボックスで示し，オフのときは毎回確認と表示する．範囲設定には登録行のタブ名の選択はなく，構造の自動承認に従うことと現在の値を示す．一覧・許可・却下理由は読取モデルで一括取得する．「依頼の記録」の結果の絞り込みは常に見える切替で選ぶ．「依頼の記録」での詳細表示（要対応行を強調．件数は詳細で種類ごとに示し，一覧には載せない），仮名生成情報の移出入（上限16MB，データ生成後に非上書き・非公開で作成），結果不明の書き込みの照合（別ワーカーで実行し，実行中は状態を表示してボタンを無効化し，照合結果の記録は排他・原子的に行う），対象確認・排他付きの却下解除，動作環境の確認，診断情報のコピーに対応する．履歴一覧のタイトル更新では選択とページを保つ | BR-001，BR-003，BR-022 |〔コード: auto/cli.py，auto/dashboard_data.py，core/permissions.py，core/management_reads.py〕|

## 11. 業務ルールと権限
<!-- section: business-rules -->

spsheet が依頼を受け付けてから結果を返すまでの判定条件を示す．「判定と定義」には，判定する箇所と条件の設定元を記す．〔ヒアリング〕

### 11.1 重要ルール一覧（不変条件）

ここには，破ると情報漏洩・無断破壊・二重送信・承認すり替え・隔離崩壊など回復困難な事故につながる21件の不変条件だけを集約する．数値上限・引数形式・DB内部名・画面表示などの仕様は各分冊へ分離している．

| ID | 対象 | 原則 | 条件外・失敗時 | 判定層 | 出所 |
|---|---|---|---|---|---|
| BR-001 | 禁止の優先 | 禁止の指定を他の条件・許可より優先する | 処理を拒否 | 実行側・許可DB |〔コード: core/access.py，write/engine.py〕|
| BR-002 | 常時確認 | 任意セル，GAS共有，既存編集，削除，GAS変更は自動で許可しない．確認画面のAIへのメッセージは承認の根拠にしない．人のGoogleログインでの読み取りは，サービスアカウントで読めず（403・404・鍵なし），棚卸しで保存したログインに `spreadsheets.readonly` があるときだけ，許可の設定にかかわらず依頼ごとに人が承認する．それ以外の失敗では再試行せずに停止する．承認は依頼の記録に残す．承認前はそのログインを使わない．フォルダの走査結果に含むGASソースと見出しは，人が一括で確認できる | 禁止以外は人に確認．走査結果の共有では，禁止・却下されたブックとフォームを除く | 実行側・コード |〔コード: core/access.py，core/feedback.py，core/google.py の inventory_sign_in，read/execution.py の _sign_in_to_offer・_perform，read/sign_in_review.py，auto/inventory_share.py〕|
| BR-003 | 許可の有効期間 | 一時停止中・未設定・期限到達時は自動実行せず人に確認へ戻す．許可画面は読み込み時点の表示モードを基準にし，開いている間に期限が切れても未操作の許可を変更扱い・延長しない | 確認へ戻す．期限切れの許可を延長するには画面で「許可」を選び直す | 実行側・許可DB・許可画面 |〔コード: core/access.py，core/permissions.py〕|
| BR-004 | 構造をシート名や文字も共有する依頼 | AIがシート名や文字も共有するよう求めても，自動許可であっても必ず人が今回のAIに渡す範囲を判断し，今回限りの「シート名や文字も共有する」の選択を継続設定へ持ち越さない．フォルダの走査結果は，人がそのまま渡すと承認した場合だけ共有し，自動承認する内容は変えない | 入力不正は拒否，見送り時は取得しない | 引数検査・画面・実行側 |〔コード: read/execution.py，auto/inventory_share.py〕|
| BR-005 | 登録した範囲を確認なしで取得 | 登録した範囲を確認なしで取得するのは，人が登録したタブID・行・列区間に収まり，仮名化提案を含まない場合に限る．取得直前にも再確認する．実タブ名を含めるかは構造の自動承認で決める（構造が実効で「許可」かつ自動承認が「渡す」のときだけ含める） | 範囲外が1つでもあれば全体を確認へ戻し，途中の失効は停止 | 実行側・許可DB |〔コード: read/execution.py，core/access.py〕|
| BR-007 | セルの開示 | 人が選んだセルだけを共有する．AI提案の仮名化無視ではAI設定分だけを解除し，同名の手動設定と選択を保つ．手動仮名化は範囲全体（未追加を含む）と追加済みだけを選べ，追加済みだけでは未追加・未読を変更せず，追加済みがなければ全体へ切り替えない．手動確認で実タブ名を今回だけ含める選択は今回の共有だけに効き，個人保存には引き継がない | 未選択の値は含めない．照合失敗時は追加ごと取り消し，見送り時は共有しない | 画面・出力処理 |〔コード: read/review_cells.py，read/cell_selection.py〕|
| BR-008 | GASの対象と選択共有 | バインド型と独立型を混同せず，人が選んだファイルのみ共有し除外分の名前・内容は共有しない．シート名や文字も共有するかと，参照先ごとに詳細表示するかは，バインド型・独立型とも今回の共有限りの選択とし，保存済み設定や次回へ引き継がない．共有に含めるファイルで実際に詳細表示したブックの集合を実行側の非公開記録に保存し，変更案の再現はその集合だけを使う（記録を持たない旧形式の共有は開示範囲を推測せず，再共有を求める）．既存共有の再利用・変更案作成前は記録照合を必須とする．変更案の受理時は共有元と仮名生成情報を読み取り専用で照合し，共有済みの原本・登録と一致する場合だけ受理する．フォルダの走査結果のGASは分析用で，この共有の記録には登録せず，変更案の元にしない（一括確認の条件は BR-002） | 指定不正・不一致・未共有で停止．未共有ならフォルダや登録行を作らずに拒否．0件時は共有不可 | 引数検査・画面・実行側・登録DB |〔コード: read/execution.py，read/gas.py，read/cell_exports.py，read/publication.py，write/gas.py〕|
| BR-009 | 配置時の権限 | 配置直前にブック別・全体の設定の版と現在の許可を再確認する．GASでは，共有に含めるファイルで実際に詳細表示した参照先の設定版だけを対象ブックを除いて再確認し，選ばなかった参照先や共有に含めなかったファイルだけの参照先は対象にしない | 配置を中止 | 実行側・許可DB |〔コード: read/execution.py，read/publication.py〕|
| BR-010 | 配置先の保全 | 別案件への混入・上書き・リンク経由の逸脱を防ぐ | リンクや既存同名項目があれば配置前に停止 | 公開処理・コード |〔コード: core/projects.py，read/publication.py〕|
| BR-011 | 管理タブの境界 | この仕組みで新規作成したタブの管理権限を別タブや既存タブの複製（バックアップを含む）へ流用しない | 通常の編集・複製先は既存タブ編集として扱う | 実行側・履歴DB |〔コード: write/engine.py〕|
| BR-012 | 追記範囲 | 既存タブへの自動追記は人が登録済みのタブIDに限る | 1つでも未登録なら手動確認へ回す | 実行側・許可DB |〔コード: write/engine.py〕|
| BR-013 | 自動適用 | 手動確認を要する変更（既存タブ書式等，複製・表示切替・タブ色，数式，上書き，追加バックアップ等）は自動で送らない | 禁止は停止，差分なしは送信省略，その他は確認 | 実行側・許可DB |〔コード: write/engine.py，write/approval.py〕|
| BR-014 | 削除の選択 | 既存タブの削除・消去を含む変更は初期未選択とし，人が明示選択したものだけを送る | 未選択の変更は送信対象外．空選択は拒否 | 選択処理・コード |〔コード: write/changes.py〕|
| BR-016 | 承認の一致 | 同じタブIDで現状を再取得し，承認したチケット（変更案・選択と順序・観測状態・表示・警告・削除影響・送信内容）と一致するものだけを送る | 差異の種類を返し未送信で停止 | 実行側・コード |〔コード: write/approval.py，write/sheet_review.py〕|
| BR-017 | 重複防止 | 同じ変更・追記の二重送信を防ぎ，拒否後・未適用確認後の再確認では履歴・元提案との一致を照合する．適用済みの内容は，重ねても結果が変わらない操作だけなら，人が確認画面で再び適用できる．適用済みと同じ内容の追記は，確認画面で人が今回だけ許可したときだけ再入力できる．送信中か結果不明のSheets変更が残るスプレッドシートには，結果を記録するまで，取り消しを含むほかのSheets変更を受け付けない．結果が確定していない追記がある間は，ほかの追記も自動適用しない．拒否・未適用と確定した追記と同じ内容は，別の提案でも確認画面を開いて送れる | 既存の予約がある場合・結果不明（追記の許可は出せない）・不一致の場合は停止 | 実行側・履歴DB |〔コード: write/engine.py，write/cli.py，auto/cli.py〕|
| BR-018 | 送信結果の断定と保持 | 明示的な拒否と確認できた応答のみ未適用と断定し，対象・件数・操作応答がすべて一致した場合のみ適用済みとする．結果が確定した後は，例外・中断・不正な補足（`feedback`）が起きても確定結果と再送案内（`safe_next`）を変えない | 送信後に断定できなければ結果不明とし自動再送しない．確定後の不正な補足は記録して結果に付けない | 通信・実行側・結果出力 |〔コード: core/google.py，write/engine.py，core/outcome.py，auto/server.py，core/receiver.py〕|
| BR-019 | GAS候補の出力 | 確認した選択と共有した版が一致するものだけを非公開の候補に出力し，原本と共有した版は変更しない | 不一致なら配置前に停止．配置不明なら照合 | 実行側・履歴DB |〔コード: write/gas.py，core/access.py〕|
| BR-020 | 実行方式の固定 | 受信プロセスを使う設定では，送信端末から直接接続へ切り替えず，互換性・上限確認に通った依頼のみ転送する | 無効値・上限超過・非互換・接続失敗で実行依頼を送らない | 転送部・環境設定 |〔コード: core/receiver.py，core/google.py〕|
| BR-021 | 受信結果の扱い | 依頼の送信開始後に切断した場合や応答の整合性を確認できない場合は結果不明として扱う | 結果不明を返し自動再送しない | 転送部・運用 |〔コード: core/receiver.py〕|
| BR-022 | 却下と見送り再送 | 人が却下した操作・取得は解除されるまで再依頼・送信・出力させず，見送り済みの変更案は継続許可があっても再確認画面を開く．確認なしの取得を許可したファイルで取得を却下すると，その許可も「確認」に戻す（禁止・却下でも既存共有の照合は妨げず，新たな取得・共有だけを止める） | 全却下は停止，一部却下は残りを確認対象とする | 実行側・履歴DB |〔コード: core/access.py，read/execution.py，write/engine.py，write/gas.py〕|
| BR-024 | AI操作の実行前保護 | 対応するツールイベントを保護方針に照らし，認証・許可・履歴・個人保存領域へのアクセス，API直接通信，人専用操作，保護対象書換えを拒否する（通常モードでは本体・フック変更も拒否） | 構文解析不能・未対応・解析異常時は拒否．サンドボックスではなく未到達操作は防がない．人専用コマンドの本体も，AIのセッションから起動されれば停止する | 実行前フック・運用モード |〔コード: core/guard.py，core/guard_syntax.py，core/protection.py，core/__init__.py の require_person〕|
| BR-029 | 適用済みの変更の取り消し | 既存タブの値・数式・メモだけを変更し，全対象を復元できる場合に限り，人が一括で承認する．AIは元の依頼番号で確認を依頼できるが，元の値や差分は受け取れない | 記録がない場合，期限切れ，承認後の記録の変更，復元対象の競合があれば全件を停止する | 実行側・確認画面・送信直前 |〔ヒアリング〕〔コード: write/undo_flow.py，write/undo.py，write/engine.py，write/sheet_review.py〕|

次の4件は不変条件ではなく実装・運用上の仕様へ分離した（旧番号は再利用しない）．

- `旧BR 006`（セル範囲の提案上限・正規表現照合）：[read.md](read.md) の依頼と構造取得・公開ファイル生成を参照．
- `旧BR 015`（Sheets一括送信量上限）：[write.md](write.md) の承認対象の確定を参照．
- `旧BR 023`（AIへのメッセージの検証・返却形式）：[core.md](core.md) の依頼者に返す情報を参照．
- `旧BR 025`（確認画面のバックアップ追加オプション）：[write.md](write.md) の承認対象の確定を参照．

BR-004 では，今回の取得で「シート名や文字も共有する」は今回だけ選べる．手動セルの個人保存は常に伏せる．構造の自動承認する内容は選好（`disclosure_prefs.auto_level`）そのものが有効値である．登録行で渡すタブ名は構造の自動承認に従い，構造の取得が実効で「許可」かつ自動承認が「渡す」のときだけ本名を渡す．次回以降の自動許可と自動承認する内容の設定は，取得と履歴の記録が済んでから保存する．旧形式のDBは `scripts/migrate_history.py` で一度だけ移行し，旧実効値を自動承認の明示値へ固定し，旧「渡せる範囲の上限」の表と登録行専用のタブ名設定を捨てる（移行手順は [履歴DBの更新と復旧](../developer/integration-db.md)）．〔コード: core/access.py の _auto_disclosure・Store.update，read/execution.py の _perform，write/gas.py の _reproduction_books〕

BR-016 で削除が他の要素に影響する場合は，人が追加承認したチケットと送信に使うチケットが同一のオブジェクトかどうかも検査する．異なる場合は追加承認を求める．〔コード: write/approval.py の ReviewTicket〕

BR-022 のSheets却下は，確認画面で対象と解除方法を確認してから記録する．下部ボタンは現在選択中の変更だけ，行ボタンはその変更だけを対象とし，一緒に承認する単位で記録する．確認をやめた場合は却下もAIへのメッセージも記録せず，状態は変えない．却下済みは選択から外れるが，残りの変更は引き続き確認・適用でき，すべてを却下すると画面を閉じる．〔コード: write/cli.py の reject_targets・reject_confirmation_text・denied_op_numbers〕

### 11.2 権限マトリクス

人と実行AIは運用上の役割であり，OSユーザーとの対応は実行方式に依存する．○は役割上可能，条件付きは委任・許可・確認を要する操作，×は役割外を示す．〔ヒアリング〕〔資料: AGENTS.md，docs/developer/on-demand.md，2026-12-17〕

| 操作 | 実行AI | 人 | 出所 |
|---|---|---|---|
| 調査依頼・共有結果の利用 | 条件付き | ○ |〔資料: AGENTS.md，2026-12-17〕|
| セルの開示決定・変更の手動承認 | × | ○ |〔資料: AGENTS.md，2026-12-17〕|
| 変更案作成・送信指定 | 条件付き | 条件付き |〔資料: docs/operator/write.md，2026-12-17〕|
| 取り消しの確認依頼 | 条件付き | ○ | BR-029〔コード: write/cli.py，auto/cli.py〕|
| 取り消しの承認・取り消し記録の個別削除 | × | ○ | BR-029〔コード: write/engine.py，auto/cli.py〕|
| 再確認・受信開始・許可管理・自分のGoogleログインでの読み取りの承認 | × | ○ |〔資料: AGENTS.md，2026-12-17〕|
| 棚卸しの実行・案件への共有・結果と認証情報の取扱い | × | ○ |〔コード: core/guard.py，auto/inventory_share.py〕〔資料: docs/user/inventory.md，docs/developer/hooks.md，2026-12-22〕|
| 本ツールからGAS原本を直接更新 | × | × |〔資料: docs/developer/gas.md，2026-12-17〕|

### 11.3 状態遷移

処理が中断すると，履歴には中断直前の状態が残ることがある．図に示す試行の状態と，依頼者に返す `status` は一対一には対応しない．〔コード: core/access.py，read/publication.py，read/execution.py，write/engine.py，write/gas.py〕

```mermaid
stateDiagram-v2
    [*] --> PREPARED
    PREPARED --> VISIBLE_UNCONFIRMED : 公開予定を記録
    VISIBLE_UNCONFIRMED --> PUBLISHED : 記録完了
    VISIBLE_UNCONFIRMED --> HISTORY_PENDING : 部分成功
    HISTORY_PENDING --> PUBLISHED : 配置済みの構造ファイルと記録が一致
    VISIBLE_UNCONFIRMED --> PUBLISHED : 次回共有時の照合（ファイルあり・一致）
    VISIBLE_UNCONFIRMED --> ABORTED_PRE_SEND : 次回共有時の照合（公開の記録もファイルもなし）
    PREPARED --> NOOP : 共有照合
    PREPARED --> REVIEW : 変更の確認開始
    REVIEW --> READY : GAS候補の選択
    READY --> DISPATCHING : 候補の配置予定を記録
    REVIEW --> DISPATCHING : Sheets送信予約
    DISPATCHING --> APPLIED : 更新確認
    DISPATCHING --> REJECTED_NOT_APPLIED : 明示拒否
    DISPATCHING --> EXPORTED : 候補配置
    DISPATCHING --> UNKNOWN : 結果不明
    DISPATCHING --> HISTORY_PENDING : 結果判明後に履歴の記録に失敗
    HISTORY_PENDING --> APPLIED : 記録済みの効果が適用で，人が確定（Sheets）
    HISTORY_PENDING --> REJECTED_NOT_APPLIED : 記録済みの効果がなしで，人が確定（Sheets）
    REVIEW --> DECLINED : 見送り
    PREPARED --> ABORTED_PRE_SEND : 事前停止
```

- `PREPARED`，`REVIEW`，`READY` は処理途中．`NOOP`，`DECLINED`，`ABORTED_PRE_SEND` はその試行での処理終了を表す．〔コード: core/access.py，write/engine.py〕
- `VISIBLE_UNCONFIRMED` は，同じ案件で次に共有を始めるときに，共有先のファイルの有無と内容から自動で確定する（判断できなければ残す）．セルと指定行では，ファイルが消えていても受領記録があれば公開済みとする．GASでは，公開を記録した後にフォルダが消えた版は判断できないものとして扱う．〔コード: read/publication.py の reconcile_pending，read/gas.py の _reconcile_unresolved_generations〕
- `DISPATCHING`，`VISIBLE_UNCONFIRMED`，`UNKNOWN`，`HISTORY_PENDING` が残れば，試行IDで依頼を特定し，配置の記録やシートの現状と照合する．`HISTORY_PENDING` の場合は `effect` も確認する．Sheetsへの書き込みでは，管理画面から記録済みの `effect` と同じ方向にだけ人が確定できる．GASの候補出力と読み取りは対象にしない．〔コード: core/access.py の ATTEMPT_HISTORY，write/engine.py の resolve_write，auto/dashboard_data.py の history_pending_result〕〔ヒアリング〕
- `APPLIED`，`EXPORTED`，`PUBLISHED` は，それぞれシートへの適用，候補の出力，ファイルの配置が完了したことを表す．`REJECTED_NOT_APPLIED` の再確認は BR-017，BR-018 に従う．〔コード: core/access.py，write/engine.py〕

### 11.4 操作結果の用語対応

確認画面の3択（承認・見送り・却下）と，永続ルール・システム停止の用語を区別する．利用者向けの言葉の意味は[用語集](../user/glossary.md)にある．この表は内部コードとの対応を示す．〔コード: core/review_frame.py の DECLINE・REJECT，core/outcome.py の REASONS〕

| 用語 | 意味 | 内部コード／状態 | 再実行・解除 |
|---|---|---|---|
| 承認（実行） | 今回の操作を行う（「取得する」「共有する」「適用する」「候補を出力する」） | `applied` / `applied_subset` / `artifact_released` / `gas_candidate_exported` | 適用済み・配置済みの同一試行は再送しない |
| 見送り | 今回だけ実行せずに閉じる | `declined`（`attempts.state=DECLINED`，`jobs.status="見送り"`） | 再依頼可（確認画面を開く） |
| 却下 | 対象操作・取得を以後止め続ける（一部却下して残りを閉じた場合は `mixed`）．Sheetsでは確認後に記録し，確認をやめれば却下もAIへのメッセージも記録しない | `vetoed`（`mixed` を含む．`jobs.status="却下"/"一部却下"`） | 管理画面で解除するまで不可 |
| 禁止 | 管理画面で設定した永続的な実行禁止ルール | `forbidden` | 管理画面で設定変更するまで不可 |
| 拒否 | システムの禁止・検査・照合やAPI応答による停止 | `rejected`（HTTP拒否は `REJECTED_NOT_APPLIED`） | 原因に応じて修正・人の再確認 |

## 12. ビルド・デプロイ構成
<!-- section: build-deploy -->

spsheet はローカルの uv ワークスペースで動く．ルートのプロジェクトは read，write，auto に依存し，各パッケージを `uv_build>=0.13.17,<0.14.0` でビルドする．〔コード: pyproject.toml，packages/*/pyproject.toml〕

| 層 | 宣言された技術・条件 | 出所 |
|---|---|---|
| 実行 | Python 3.14以上，SQLite，画面にはTkとデスクトップ |〔コード: pyproject.toml，core/access.py，auto/diagnostics.py〕|
| 接続 | google-auth 2.63.7以上，gspread 6.2.1以上，google-auth-oauthlib 1.6.0以上（`spsheet-auto` の任意依存 `inventory`．棚卸しコマンドのOAuthログイン） |〔コード: packages/spsheet-core/pyproject.toml，packages/spsheet-auto/pyproject.toml〕|
| 解析・実行前判定 | Lark 1.3.1以上，tree-sitter 0.27.0以上，tree-sitter-javascript 0.25.0以上，tree-sitter-bash 0.25.1以上，tree-sitter-zsh 0.64.3 |〔コード: packages/spsheet-core/pyproject.toml，packages/spsheet-read/pyproject.toml〕|
| 表示 | Pygments 2.19以上（GAS共有プレビューの構文色分け） |〔コード: packages/spsheet-read/pyproject.toml，read/gas.py〕|

開発手順は `uv sync --locked`，`uv run --locked --no-sync python scripts/run_tests.py`，`uv audit --locked`．履歴DBの更新では同じDBを使う処理を停止し，副ファイルと配置の記録・候補も保全する．シートの更新後にDBだけを以前の状態に戻すと，適用済みの変更を検出できず，二重に送信するおそれがある．〔資料: [開発者ガイド](../developer/README.md)，[更新手順](../developer/integration-db.md)，2026-12-17〕

## 13. 設定・環境変数
<!-- section: config -->

spsheet の実行場所と接続設定は人が管理する．〔資料: AGENTS.md，2026-12-17〕

| キー | 用途・設定上の注意 | 設定の種類 | 出所 |
|---|---|---|---|
| `SPSHEET_RECEIVER` | BR-020 の方式選択 | 方式指定 |〔コード: core/receiver.py〕|
| `SPSHEET_WRITE_KEY` | 書き込み用の認証ファイルを指定する場合は絶対パスを使う | 認証先情報 |〔コード: core/google.py の writer〕|
| `SPSHEET_GAS_READER` | 分離モードで共有したGASを読むアカウント（Windows）・グループ（POSIX）を指定する．未設定では権限を追加しない．設定変更時に既存の権限を一括で更新する処理はない（Q-011） | 受信側設定 |〔コード: read/gas.py〕|
| `SPSHEET_GUARD_DEV` | 開発用モードの選択．人が環境を用意する | 保護設定 |〔コード: core/protection.py の developing，core/guard.py〕〔資料: docs/developer/README.md〕|
| `SPSHEET_RUN_GUI_TESTS` | `1` でTkを使うGUIテストを実行 | テスト設定 |〔資料: docs/developer/README.md，2026-12-20〕|
| `SPSHEET_CAPTURE_TK` | `1` で合成画面の撮影を有効化 | テスト設定 |〔資料: docs/developer/README.md，2026-12-17〕|

## 14. 要確認・課題一覧
<!-- section: issues -->

spsheet の導入先で確認する項目と，確認済みの範囲を示す．〔資料: docs/developer/README.md，保証と運用上の制約，2026-12-17〕

| ID | 種別 | 該当する節 | 内容 | 確認先 |
|---|---|---|---|---|
| Q-001 | 解決 | 外部との参照関係 | （解決: 2026-12-21）受信プロセスの環境変数 `SPSHEET_GAS_READER` で読み取りアカウント（Windows）・グループ（POSIX）を1つ指定できる．未設定なら所有者限定のままで，空文字や解決できない名前は `gas_release_acl` で共有を止める．設定時は共有した版と `sources/`・仮名フォルダ・`releases/` に読み取り・実行だけを付け（Windowsは `icacls`，POSIXはグループ付け替えとフォルダ0750・ファイル0640），配置前の作業フォルダで権限を付ける．実際の読み取り可否はQ-012を参照．`verify_release_acl` は指定アカウントの読み取り・実行だけを共有した版の範囲で認め，書き込みなどの権限を持つ他者は拒否する．案件フォルダ自体は設定時に他者許可の判定を外し（所有者・リンク検査は残す），内容の改ざんは `_verify_tree` と共有記録の照合で検出する．原本配置・ステージの親・`archive`・候補は所有者限定のまま．同一ユーザー構成では手順書どおり認証情報を隔離しない〔コード: read/gas.py の publish・verify_release_acl〕〔資料: docs/user/advanced/separation.md の分離モード（別のOSユーザーで動かす），2026-12-22〕 | 保守担当者・導入環境の管理者 |
| Q-002 | 解決 | 業務ルールと権限 | （解決: 2026-12-17）使用中のAI環境で実行前フックの起動を確認済み．〔ヒアリング〕 | 導入担当者・[導入手順](../user/setup.md) |
| Q-003 | 解決 | サブシステム間インターフェース | （解決: 2026-12-22）応答の整合性は，spsheet 自身の応答検査と「結果不明」の扱いで担保し，実シートでの受入試験やライブラリの動作を根拠にしない．一括更新の応答が対象・件数・操作ごとの内容と一致しなければ，結果不明として再送しない．開発者は，実シートでの受入試験とライブラリが応答の整合性を保証すると考えていたが〔ヒアリング〕，試験した操作と版の記録はリポジトリにない．実際の応答との一致は，合成試験だけでは確認できない事項として残る．〔コード: core/google.py の batch_update_bytes・_matches_batch_reply〕〔資料: docs/developer/README.md，保証と運用上の制約，2026-12-22〕 | 保守担当者 |
| Q-004 | 解決 | 画面仕様・BR-007 | （解決: 2026-12-19）「AIの仮名化を無視」では，AIが設定した仮名化だけを解除する．〔[CHG-20261219-ai-mask-origin](changes/CHG-20261219-ai-mask-origin.md)〕 | 保守担当者 |
| Q-005 | 解決 | 画面仕様・BR-014 | （解決: 2026-12-19）新規タブへの `null` と空文字列の入力を削除・消去の判定から除外した．〔[CHG-20261219-new-tab-blank-write](changes/CHG-20261219-new-tab-blank-write.md)〕 | 保守担当者 |
| Q-006 | 解決 | write-dispatch・BR-011 | （解決: 2026-12-19）`duplicate` は既存タブの業務データの複製であるため，`managed` には登録せず `edit` 権限扱いに留める現行挙動を仕様として確定．〔コード: write/engine.py〕 | 保守担当者 |
| Q-007 | 解決 | screens・BR-022 | （解決: 2026-12-19）「却下の解除」ダイアログの見出し・案内を `却下した項目` / `取得や変更案` に中立化し，確認文・完了メッセージを読み取り却下（`再依頼`）と変更却下（`再送`）で出し分けた．〔コード: auto/cli.py〕 | 保守担当者 |
| Q-008 | 解決 | write-dispatch・write-gas・BR-022 | （解決: 2026-12-19）Sheets・GASともに一部却下して未送信／未出力で閉じた試行（`mixed`）の `jobs.status` を `"一部却下"` として記録し，`_retry_history` の `vetoes` に含めて全却下（`"却下"`）と区別した．〔コード: write/engine.py，write/gas.py〕 | 保守担当者 |
| Q-009 | 解決 | core-ledger・BR-022 | （解決: 2026-12-19）`outcome.REASONS["vetoed"]` を `"却下された操作または取得が含まれています"` に中立化し，末尾句点を他項目にそろえた．〔コード: core/outcome.py〕 | 保守担当者 |
| Q-010 | 解決 | auto-entry・BR-022 | （解決: 2026-12-19）管理画面の履歴一覧と詳細で，`DECLINED` かつ `attempt_reasons` が `vetoed` の試行を `"却下"`，それ以外を `"見送り"` と表示するようにした（DB変更なし）．〔コード: auto/cli.py〕 | 保守担当者 |
| Q-011 | 解決 | BR-008 | （解決: 2026-12-21）旧利用者の許可が残る共有先の親には新しい権限を付けず停止する．既存版の権限は管理者が移行する．〔コード: read/gas.py の publish〕〔資料: [分離モード](../user/advanced/separation.md)，2026-12-22〕 | 導入環境の管理者 |
| Q-012 | 解決 | BR-008 | （解決: 2026-12-21）配置前後に指定先の読み取り権限を必須とし，Windowsでは拒否設定も検出する．実際の利用者による確認は導入手順に残す．〔コード: read/gas.py の verify_release_acl〕 | 導入環境の管理者 |
| Q-013 | 解決 | BR-008 | （解決: 2026-12-21）icacls のタイムアウト（60秒）を権限付与失敗として gas_release_acl に統一した．〔コード: read/gas.py の _grant_gas_reader〕 | 保守担当者 |
| Q-014 | 要確認 | 外部との参照関係 | 【要確認】フォルダの走査は合成データだけで試験した．実際のGoogle APIで，(1) 閲覧権限だけのファイルに結び付いたGASのソースを取得できるか，(2) ダッシュボードからscriptIdを集める手順が現在の画面で働くかを，1回の走査で確かめる．公式資料では，ファイルの閲覧者は結び付いたGASを閲覧でき，Apps Script APIは設定をオンにするまでスクリプトプロジェクトにアクセスできない．ソースの取得（`projects.getContent`）に両者がどう適用されるかは明記がない．取得に失敗した対象は `relationChecks` に記録し，GASがないとは扱わない．人のGoogleログインによる読み取りの依頼（BR-002）は実際のファイルで成功を確認したが〔ヒアリング〕，この2点の確認にはならない．〔コード: auto/inventory.py，tests/test_inventory_folder.py〕〔資料: Apps Script公式ガイドの[紐付きスクリプト](https://developers.google.com/apps-script/guides/bound)と[APIの有効化](https://developers.google.com/apps-script/api/how-tos/enable)，2026-12-22〕 | 棚卸しを実行する人 |

Q-003 の応答検査は次のとおりである．Sheets の一括更新では，spsheet が HTTP セッションから直接応答を受け，対象ブック，応答件数，操作ごとの内容を検査する．例えばタブ追加では指定したタブIDとの一致，セル更新では空の応答オブジェクト，グラフの移動・サイズ変更では指定した位置・寸法と応答の一致を要求する．[オフライン契約試験](../../tests/test_sheets_contract.py)は Sheets API の Discovery 定義から抽出した資料と模擬応答を使う．〔コード: core/google.py の batch_update_bytes・_matches_batch_reply，tests/test_sheets_contract.py の SheetsContract〕

## 15. 変更履歴
<!-- section: changelog -->

spsheet 本体の変更履歴は [CHANGELOG](../../CHANGELOG.md) を参照する．

| 日付 | 変更票 | 変更内容 | 作成者 |
|---|---|---|---|
| 2026-12-17 | なし | v0.5.1 の開発・リファクタリング向け初版．本編と4分冊 | Codex |
| 2026-12-17 | なし | Q-002 の起動確認を反映し，Q-003 の確認対象を受入試験の対象版と操作範囲に限定 | Codex |
| 2026-12-18 | なし | v0.7.0 実装（DB v7・却下テーブル・決定的仮名と移出入・申し送り・GAS部分共有とPygments構文色分け・管理画面比較/診断）に本編と4分冊を整合 | Antigravity |
| 2026-12-19 | なし | 全体の見直しを反映．実行前操作保護とBash構文解析依存，Q-004を記載し，ローカル保存先保護，AIセル提案と仮名化の連動，ベンチマーク対象も明記 | Codex |
| 2026-12-19 | [CHG-20261219-ai-mask-origin](changes/CHG-20261219-ai-mask-origin.md) | Q-004を起票し，AI提案による仮名化だけを解除するよう修正 | Codex |
| 2026-12-19 | [CHG-20261219-new-tab-blank-write](changes/CHG-20261219-new-tab-blank-write.md) | Q-005を起票し，新規タブの空欄入力を削除扱いしないよう修正 | Codex |
| 2026-12-19 | なし | `e79c0ee`〜`5354dba` の実装変更（結果照合の排他・原子化，`duplicate`/`visibility`/`tabColor`/`position`，追加バックアップ，タブ色表示，不具合修正，`PRAGMA foreign_keys = ON`，UI/UX改善，GAS新規共有時の `public_artifact_ref` 利用）を本編・4分冊へ反映し，Q-006〜Q-008 を整理・解決（Q-006 仕様確定，Q-007 ダイアログ文言修正，Q-008 Sheets・GAS共通で `mixed` を `"一部却下"` として記録） | Antigravity |
| 2026-12-19 | なし | `BR` 一覧を重要ルール（不変条件21件）と仕様へ腑分けし，`旧BR 006`・`015`・`023`・`025` を各分冊へ移管．11.4に操作結果の用語対応を追加し，`Q-009`・`Q-010` を修正・解決 | Antigravity |
| 2026-12-19 | なし | `spsheet-read dependencies` と人専用の棚卸しスクリプト，実行前フックの棚卸し保護を本編と分冊へ反映 | Muse |
| 2026-12-20 | なし | 不具合修正（可視範囲優先のセル取得と検索提案，確定後の結果保持，GAS変更案の読み取り専用照合，バックアップ複製込みの上限とバックアップ名の衝突回避，管理画面の一括読取と状態保持，許可画面の期限基準，依存関係の一覧の出力先検査）を本編と分冊へ反映し，追加ファイルを記載．BR-003・BR-008・BR-018 に条件を追加 | OpenCode・Muse・Claude |
| 2026-12-21 | なし | Q-001を解決．分離モードで共有したGASを読めるよう `SPSHEET_GAS_READER` を追加し，共有した版だけへ読み取り・実行を付ける | Muse Code |
| 2026-12-21 | なし | 保守スクリプトからの利用，変更の表示と選択件数，GAS共有時の権限検査の範囲を明記し，Q-011〜Q-013を追加 | Codex |
| 2026-12-21 | なし | GAS共有の権限移行手順，配置前後の検査と時間切れの扱いを反映し，Q-011〜Q-013を解決 | Codex |
| 2026-12-21 | なし | 構造自動と登録行タブ名の独立化，手動セルとGASの詳細表示の今回限り，GASの非公開記録と旧形式の再現判定，Sheets却下の確認後の記録，履歴の件数と絞り込みの意味を本編と分冊へ反映 | Muse Ember |
| 2026-12-21 | なし | 上限の廃止と登録範囲のタブ名の扱い，棚卸しコマンドとGoogle Drive・Apps Script APIの参照，確認画面の共通の終了操作と理由表示，追加モジュール（`task_shell`，`dashboard_data`，`gas_records`，`review_cells_logic`）を反映．変更されたファイルへの行番号参照を外し，用語を画面表示（「AIへのメッセージ」）にそろえた | Claude |
| 2026-12-22 | なし | v1.0.0の取り消し（BR-029），変更案の追加操作，履歴と受信処理，Pythonの参照解析，合成試験の範囲を更新 | Codex |
| 2026-12-22 | なし | v1.0.1の履歴未確定の確定，取り消しの照合，セル共有の保留行の照合，結合・ピボット・参照順の拒否条件，棚卸しの未解決の関係を反映 | Claude |
| 2026-12-22 | なし | 人専用コマンド本体の停止，実行前フックの起動用コマンドの扱い，Muse CodeとOpenCodeへの対応を反映 | Claude |
| 2026-12-22 | なし | 棚卸しの並列取得，再試行，関係の引き継ぎ，中断時の保存，名前による追跡，gspreadの遅延読み込みを分冊へ反映 | Claude |
| 2026-12-22 | なし | フォルダの走査と，人の一括確認による案件への共有（`inventory --folder`，`inventory-share`）を本編と分冊へ反映．BR-002・BR-004・BR-008に条件を追加し，Google Formsの参照とQ-014を追加 | Claude |
| 2026-12-22 | なし | Q-003を解決し，応答の整合性の根拠を自前の検査と結果不明の扱いに限定．Q-014に公式資料で分かった範囲を反映し，確認事項を実環境の1回の走査に限定．利用者向け文書の分割（`separation.md`，`inventory-advanced.md`）に参照先を合わせた | Claude |
| 2026-12-22 | なし | 棚卸し共有の公開直前の排他，`--folder` と個別指定の併用禁止を分冊へ反映 | Claude |
| 2026-12-22 | なし | GASの名前解決の共通化（`gas_scope`），グラフの参照範囲，取り消し用データの読み取り専用の参照，管理画面の履歴の分離（`dashboard_history`）を本編と分冊へ反映 | Claude |
| 2026-12-23 | なし | GASの追えない値を伏せる側に倒す解決規則，変更案の差分の作業量の予算，構造の取得と棚卸しで共通の認証情報の伏せ処理（`secret_text`），グラフの確認提案，取り消しの表示条件を本編と分冊へ反映 | Claude |
| 2026-12-23 | なし | 棚卸し結果の相関図（`inventory-results --diagram`，共有フォルダの `diagram.md`）と，関係の追跡の分離（`inventory_graph`）を本編と分冊へ反映 | Claude |
| 2026-12-23 | なし | 変更案で拒否する仮名の範囲，結果が未確定の取り消しが使う復元データの保護，フォルダの外にある禁止ブックの除外を分冊へ反映 | Claude |
| 2026-12-23 | なし | サービスアカウントで読めない依頼を，人が依頼ごとに承認し，棚卸しで保存したGoogleログインで読む経路（BR-002）と，履歴DBの停止理由の区別を本編と分冊へ反映 | Claude |
| 2026-12-23 | なし | 禁止したフォームを走査結果の共有から除くこと（BR-002），管理対象タブへのピボットの追加が確認を省ける操作に含まれること，検索結果を追加する前の再照合を本編と分冊へ反映 | Claude |
| 2026-12-23 | なし | v1.2.0．履歴DBの停止理由を分けた後の変更を照合し直し，人のログインでの読み取りの画面と相関，認証の失敗の分類，GASの認証情報の追跡，GAS変更案のファイル名の重なり，条件値の検査，棚卸しの表示と追跡を本編と分冊へ反映 | Claude |
| 2026-12-23 | なし | v1.2.0のリリース前の監査による修正（適用済みの内容の再適用と，結果が不明な追記が残る間の自動追記の停止（BR-017），再計算の扱い，伏せた値の置き換え，検索で変わった行の読み直し，URLとスクリプトレットの伏せ方，v0.5系の履歴DBの移行）を本編と分冊へ反映 | Claude |
| 2026-12-23 | なし | 棚卸しで保存済みの見出しを引き継ぐ条件，取り直す条件，共有時の扱いを明記 | Codex |
| 2026-12-25 | なし | 変更案の保護の追加・解除と対象タブの種別表示，全件除外の確認，共有の最終確認の初期表示，GASの配置フォルダと登録の不一致（`gas_source_mismatch`）を分冊へ反映 | Claude |
| 2026-12-25 | なし | 仮名グループの追加方法，最終確認の種類別件数，行範囲の入力形式の既定，`show` の表示件数を分冊へ反映 | Claude |
| 2026-12-25 | なし | 文字の拡大率に合わせた窓の大きさと，チェックボックスの描き方を画面仕様へ反映 | Claude |
| 2026-12-25 | なし | Windowsの高DPI対応の宣言を画面仕様へ反映 | Claude |
| 2026-12-25 | なし | 禁止されたブックの取り消しを，シートを読む前に止める条件を分冊へ反映 | Claude |
| 2026-12-25 | なし | 結果不明の変更が残るブックでの受付停止（`unresolved_write`），却下の照合でそろえる書き方，取得の却下に伴う許可の取り消し，受領記録があるのにファイルが消えた共有の確定を反映 | Claude |
