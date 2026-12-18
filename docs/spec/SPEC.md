---
generated_by: system-spec-writer
system_name: spsheet システム仕様書
system_id: spsheet
doc_type: spec
profile: system
mode: analysis
status: draft
created: 2026-12-17
updated: 2026-12-19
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
  - {repository: spsheet, path: "."}
---

# spsheet システム仕様書

> v0.7.0 の開発・リファクタリング用．改修時は「ファイル相関表」で関連箇所を確認し，該当する分冊で業務ルールと回帰テストを調べる．〔ヒアリング〕〔コード: pyproject.toml〕

## 1. 要約
<!-- section: summary -->

spsheet は，人と実行AIが Google Sheets の調査や変更を行うローカルツールである．〔ヒアリング〕
読み取り時は開示する情報を絞って案件内に保存する．書き込み時は承認内容と送信内容を照合し，結果を記録する．〔コード: read/execution.py，write/cli.py〕
設定された実行前フックはAIのツール操作を解析し，保護対象へのアクセスと人専用操作を拒否する．〔コード: core/guard.py，core/guard_syntax.py〕
Google Apps Script（GAS）では，人が配置したソースを読み込み，変更後のファイルを非公開の候補として人に渡す．〔コード: read/gas.py，write/gas.py〕
シートの更新やファイルの公開に成功しても，履歴の保存や依頼者への応答が失敗することがある．〔コード: core/outcome.py，read/publication.py，write/engine.py〕

## 2. 目的・用途
<!-- section: purpose -->

個人開発者は，実行AIに業務データの調査や変更案の作成を依頼する．データに機密情報が含まれる場合があるため，人が開示範囲と変更の可否を決める．結果が不明なときは，人が履歴と対象の状態を照合する．〔ヒアリング〕

操作例は[利用者向け資料](../user/quickstart.md)，依頼の制約は[実行AI向け資料](../operator/read.md)，DBの更新は[開発者向け資料](../developer/integration-db.md)を参照する．〔資料: docs/README.md，docs/developer/README.md，2026-12-17〕

## 3. 動作概要
<!-- section: overview-5w1h -->

spsheet は依頼をコマンド内で直接実行するか，人が起動した受信プロセスに転送する．〔コード: auto/server.py，read/request.py，write/cli.py〕

| 操作と担当 | コマンド | 実行場所・処理 | 得られるもの | 出所 |
|---|---|---|---|---|
| 調査（実行AI・人） | `spsheet-read request` | 直接または受信側で構造・見出し・セル・GASを処理 | 公開結果または照合結果 |〔コード: read/execution.py〕|
| 変更案の作成（実行AI・人） | `spsheet-write plan` | 変更案を検査して保存し，送信の指定があれば実行する | 提案ファイルと処理結果 |〔コード: write/cli.py〕|
| 確認・適用（人） | `review`，`apply`，`retry` | 変更案をオフラインで確認する，適用する，または再確認する | 差分・適用結果または候補 |〔コード: write/cli.py〕|
| 許可・履歴の管理（人） | `spsheet-auto manage` | 実行側で許可を設定し，試行ごとの履歴を調べる | 設定変更・履歴照合 |〔コード: auto/cli.py〕|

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

Sheets の変更では，送信直前に対象を再取得する．再取得から更新までの間に別の利用者が編集すると，変更が競合することがある．〔コード: write/sheet_review.py:29，write/engine.py:510，core/google.py:112〕〔資料: docs/developer/README.md，保証と運用上の制約，2026-12-17〕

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
            W->>D: 未確定として照合へ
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
| core | [spsheet_core](../../packages/spsheet-core/src/spsheet_core/) | Googleへの接続，案件管理，保存先のリンク保護，実行前の操作判定，排他制御，許可判定，履歴と結果・申し送りの記録，依頼の転送 |
| read | [spsheet_get](../../packages/spsheet-read/src/spsheet_get/) | 取得，構文解析，開示，公開，表示・検査 |
| write | [spsheet_write](../../packages/spsheet-write/src/spsheet_write/) | 変更案の検査，現状の取得，承認，重複防止，変更の適用，GAS候補の作成 |
| auto | [spsheet_auto](../../packages/spsheet-auto/src/spsheet_auto/) | 待受け，管理画面，診断 |
| 共通 | [benchmarks](../../benchmarks/)，[tests](../../tests/) | 合成データで数式解析・構造抽出を測定し，オフライン数式コーパス比較とモック契約検査を行う |

## 6. サブシステム間インターフェース
<!-- section: interfaces -->

spsheet は直接実行と受信方式で同じ関数を使う．読み取りは `execute`，書き込みは `execute_local` が処理する．〔コード: auto/server.py，read/execution.py，write/cli.py〕

| 連携元 → 先 | 受け渡し | 変更時の照合先・出所 |
|---|---|---|
| read / write → auto | ループバック通信．`schema`，`request_ref`，`payload`，任意の `text` |〔コード: core/receiver.py，auto/server.py〕|
| auto → read | `read` と `args` を再解析し `access.run` 内で `execute` |〔コード: auto/server.py，read/execution.py〕|
| auto → write | `write` を提案に復元し `review` と `project` を `execute_local` に渡す |〔コード: auto/server.py，write/changes.py〕|
| write → read | 数式の名前解決，共有セルの証跡，GAS世代・仮名の照合 |〔コード: write/changes.py，write/gas.py〕|
| 各実行部 → core | `PolicySnapshot`，試行ID，`Outcome`．書き込み用 `Store` が共通 `Store` を拡張 |〔コード: core/access.py，core/outcome.py，write/engine.py〕|
| AIエージェント → core | `tool_name`/`tool_input` または `toolCall` のイベントJSONを受け，拒否を対応形式で返す（Antigravity形式では許可も明示） |〔コード: core/guard.py:294,1176,1192〕|

機械可読形式 `spsheet.result/7` では，終了コードに加えて `status` と `effect` を確認する．例えば `no_change` と `applied` はともに 0，`unknown` と `applied_unrecorded` はともに 3 である．1 は拒否・見送り等，2 は入力不正，4 は別の依頼を処理中で今回の依頼を開始できなかったことを示す．見送り・却下の位置（`skipped_cells`，`denied_cells`，`denied_ops`）と任意の申し送り（`feedback`，本文は履歴DBに保存しない）もこの形式で返す．〔コード: core/outcome.py:10，core/feedback.py〕

## 7. 外部との参照関係
<!-- section: relations -->

spsheet の利用元は，同じリポジトリでGitが管理する文書とコードから，コマンド名と利用手順を手掛かりに調べた．下位スコープはない．実案件，フックの設定，別リポジトリ，稼働中の呼び出し元は調査範囲外である．〔資料: Git管理ファイル一覧，AGENTS.md，docs/operator，2026-12-17〕

矢印は，人，実行AI，外部サービスの間で依頼やデータが流れる方向を示す．〔コード: core/google.py，read/gas.py，write/gas.py〕〔ヒアリング〕

```mermaid
flowchart LR
    A["実行AI"] -->|依頼・提案| P["spsheet"]
    H["人"] -->|確認・運用| P
    P <-->|読取・変更| S["Google Sheets"]
    G["Google Apps Script"] -->|人が取得したファイル| P
    P -->|非公開候補| H
    P -->|共有結果| A
```

| 方向・相手 | 接点と用途 | 出所 |
|---|---|---|
| 参照・Sheets | メタデータ・グリッドの取得，一括更新 |〔コード: core/google.py，read/structure.py，write/changes.py〕|
| 参照・GAS | ファイル連携．Apps Script APIでの取得・反映・実行は対象外 |〔資料: [GAS設計](../developer/gas.md)，冒頭，2026-12-17〕|
| 被参照・実行AI | 設定された実行前フックでの操作判定，取得依頼，変更案，機械向け結果 |〔コード: core/guard.py〕〔資料: [依頼結果](../operator/results.md)，AGENTS.md，2026-12-17〕|
| 被参照・人 | 確認画面，管理，照合，再確認 |〔資料: [運用](../user/auto.md)，[変更](../user/write.md)，2026-12-17〕|

## 8. ファイル相関表
<!-- section: file-correlation -->

spsheet の機能を変更するときは，次の経路に沿って呼び出し元と出力の利用先を確認する．

| 変更箇所 | 影響を追う経路 | 確認する契約 |
|---|---|---|
| 結果の項目 |〔コード: core/outcome.py，core/feedback.py → auto/server.py → core/receiver.py〕| 公開用の項目，申し送り，終了コード，照合番号が送受信側で一致するか |
| 開示設定 |〔コード: core/permissions.py → core/access.py → read/execution.py → read/publication.py〕| 画面を開いた後に許可を取り消すと公開が止まるか |
| 数式の解釈 |〔コード: read/syntax.py → read/formula.py → read/structure.py，write/changes.py〕| 集約結果と変更グループの依存判定 |
| 共有形式・仮名 |〔コード: read/redact.py → read/cell_selection.py → read/cell_exports.py → write/changes.py，auto/cli.py〕| 形式の版，決定的仮名と移出入，ブック，ハッシュ，照合用範囲 |
| 案件・ローカル保存先 |〔コード: core/projects.py → core/access.py，read/publication.py，read/cell_exports.py，read/gas.py〕| 案件内のリンク拒否，履歴・ロック・ログのハードリンク拒否，公開先とGAS取込先のパス検査 |
| AI操作の実行前判定 |〔コード: core/guard.py → core/guard_syntax.py，core/protection.py〕| イベント解釈，構文解析，保護パス・人専用操作の拒否，判定不能時の拒否，モード別の境界 |
| 変更案の操作・却下 |〔コード: write/changes.py → write/engine.py → write/sheet_review.py → write/approval.py → core/google.py，auto/cli.py〕| 権限分類，承認単位，却下記録，送信内容，応答検査 |
| GASの世代形式 |〔コード: read/gas.py → read/cell_exports.py → write/gas.py〕| 部分共有，公開世代と原本の対応，却下記録，候補の配置結果 |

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

```mermaid
flowchart LR
    R["取得依頼"] --> S["構造の開示選択"]
    R --> C["見出し・セル選択"]
    R --> G["GASの開示確認"]
    W["変更依頼"] --> P["操作選択・差分確認"]
    P -->|影響あり| I["削除影響の確認"]
    W --> E["GAS変更の選択・最終確認"]
    M["管理画面"] --> A["許可・対象範囲の編集"]
    M --> L["試行履歴・詳細"]
```

| 人が操作する画面 | 表示契機と入力・出力 | 関連ルール | 出所 |
|---|---|---|---|
| 構造 | 確認時に開示水準を選び，必要なら申し送りを添える．今回の結果と今後の許可保存は別に返す．設定開閉と申し送りボタンは1行に並ぶ | BR-004，BR-009，BR-023 |〔コード: read/execution.py，core/feedback.py〕|
| セル | 初期の共有対象は空．範囲を分割して読み込み，検索結果を一括操作できる．AI提案の範囲を追加すると選択と仮名化を同時に適用するが，仮名化の無視を切り替えて選択を保てる．手動の仮名化と選択は別操作で，条件を指定して案件内で同じ仮名を使える．限定開示で仮名設定を読み込めない場合は共有を中止する．却下・見送りの位置と申し送りを返す | BR-005～BR-007，BR-023 |〔コード: read/review_cells.py，read/cell_selection.py〕|
| GAS | 貼り付け・ファイル・フォルダからの取り込み，ファイル単位の部分共有，構文色分け・行番号・検索付きプレビュー，変更候補の却下とコピー，申し送りを扱う | BR-008，BR-019，BR-022，BR-023 |〔コード: read/gas.py，write/gas.py〕|
| Sheets変更 | 組ごとの選択・却下と部分適用，セル単位の書式変更前後，警告，必要に応じた非表示バックアップの追加，削除影響と申し送りを確認．設定開閉と申し送りボタンは1行に並ぶ | BR-014，BR-016，BR-022，BR-023，BR-025 |〔コード: write/cli.py，write/sheet_review.py，write/approval.py，core/feedback.py〕|
| 管理 | 許可と対象範囲を設定し（競合時は「競合の内容」を表示，期限切れは強調），自動実行を一時停止できる．試行の詳細の表示（要対応行を強調），仮名生成情報の移出入（上限16MB），結果不明の書き込みの排他・原子的な照合，対象確認・排他付きの却下解除，動作環境の確認，診断情報のコピーに対応する | BR-001，BR-003，BR-022 |〔コード: auto/cli.py，core/permissions.py〕|

## 11. 業務ルールと権限
<!-- section: business-rules -->

spsheet が依頼を受け付けてから結果を返すまでの判定条件を示す．「判定と定義」には，判定する箇所と条件の設定元を記す．〔ヒアリング〕

### 11.1 業務ルール一覧

| ID | 対象 | 条件 | 実装上の判定 | 条件外・失敗時 | 判定と定義 | 出所 |
|---|---|---|---|---|---|---|
| BR-001 | 禁止の優先 | 禁止の指定を他の条件より優先する | `mode` が「禁止」，または必要な操作の一つでも「禁止」 | 処理を拒否 | 実行部・許可DB |〔コード: core/access.py:45，write/engine.py:82〕|
| BR-002 | 常時確認 | 任意セル，GAS共有，既存編集，削除，GAS変更を自動で許可しない | ALWAYS_REVIEWED に含まれる | 禁止以外は人に確認 | 実行部・コード |〔コード: core/access.py:30〕|
| BR-003 | 許可の有効期間 | 一時停止中または期限に達した場合は人に確認する | `paused` が真，または `expires` が0以外で現在のUNIX時刻（秒）以下．1日・7日・30日は1日を86,400秒として換算．0は無期限 | 確認へ戻す．未設定も確認 | 実行部・許可DB |〔コード: core/access.py:45，core/permissions.py:16〕|
| BR-004 | 構造の詳細依頼 | 詳細を求めるときは理由を付け，人が今回の開示を決める | `--request-detail` は印字可能な1～200文字で，空白だけの指定は不可．指定時は自動許可でも確認 | 入力不正は拒否，見送り時は取得しない | 引数検査・画面・コード |〔コード: read/execution.py:61,588〕|
| BR-005 | 見出し | 各範囲は1行．自動取得は許可範囲内に限る | 「許可」で仮名化提案（`--mask-group`・`--mask-if`）がなく，各範囲が同じタブID・行の一つの登録区間に収まる．取得前後は全範囲を一括照合し，各範囲の取得直前にも再確認する | 複数行は拒否，範囲外は確認へ．途中の失効は停止 | 実行部・許可DB |〔コード: read/execution.py:106,744，core/access.py:627〕|
| BR-006 | セル範囲の提案 | 候補と仮名化条件を小さく区切る | `--suggest` は最大12件，1件あたり200セル以下．`--mask-if` は最大12件（部分一致・完全一致・正規表現，同じセルには異なるグループを指定できない）．正規表現の照合は別プロセスで実行し，制限時間を設ける．理由は600文字以下 | 引数エラーまたは照合打ち切り | 引数検査・実行部・コード |〔コード: read/cell_args.py:119,145，read/regex_search.py〕|
| BR-007 | セルの開示 | 人が選んだセルだけを共有する | 提案範囲の追加は選択と提案仮名化を同時に適用する．無視を選べばAI提案で設定した仮名化だけを解除し，以後の提案追加では仮名化しない．同名の手動設定とセルの選択は保つ．既存の別グループと競合すると上書き・維持・取消を確認する．案件指定時は案件鍵による決定的仮名（`redact.Pseudonyms.cell_value`）を付与．未共有の提案位置は `denied_cells` と `skipped_cells` に分けて返す | 選択しなかったセルの値は含めない．仮名化条件の照合に失敗した場合は範囲追加も取り消す．見送り時は共有しない | 画面・出力処理・コード |〔コード: read/review_cells.py，read/cell_selection.py:743，read/execution.py:802〕|
| BR-008 | GASの対象 | スプレッドシートに紐づくGASと独立型を区別し，選択ファイルだけ共有する | `--id` と `--standalone` のどちらかを1回指定．確認画面でファイル単位の除外可（除外分は件数のみ公開）．独立型の詳細開示は今回限り．新規共有（`artifact_released`）は `public_artifact_ref` を返し，再利用・再開時と変更案作成前は `--verify` で照合する | 指定不正・不一致で停止．0件時は共有不可 | 引数検査・画面・実行部・コード |〔コード: read/execution.py の _perform，read/gas.py の GasReview.share，read/publication.py:75〕|
| BR-009 | 公開時の権限 | 確認後の権限変更を見落とさない | 公開直前にブック別・全体の設定の版と現在の許可を確認．独立型では全体の版を確認．GASで詳細を開示する参照先も検査 | 公開を中止 | 実行部・許可DB |〔コード: read/execution.py:555，read/publication.py:60〕|
| BR-010 | 公開先 | 別案件への混入・上書きを防ぐ | 案件と親ディレクトリが同じ実体を指し，公開先が種別ごとの所定の位置にあり，検査する案件・公開先パスにシンボリックリンクやジャンクションがなく，同名のファイルやディレクトリがないことを確認 | リンクや同名の項目があれば公開前に停止 | 公開処理・コード |〔コード: core/projects.py:24，read/publication.py:26〕|
| BR-011 | 管理タブ | 作成済みタブの管理権限を別タブに流用しない | 対象ブック内のタブIDと名前の組が managed と一致．`addSheet` のみ登録し，`duplicate`（`_BACKUP_*` を含む）は既存タブの写しであるため登録しない | 既存の通常編集・複製先は edit に分類 | 実行部・履歴DB |〔コード: write/engine.py:54-73,555-566〕|
| BR-012 | 追記範囲 | 自動追記は登録済みタブに限る | 既存タブへの追記先が1件以上あり，全タブのIDが許可リストに登録済み | 手動確認へ移る | 実行部・許可DB |〔コード: write/engine.py:92〕|
| BR-013 | 自動適用 | 手動確認を要する変更を自動で送らない | 必要な操作が1件以上あり，すべて「許可」．`classify` の `manual` は偽（`duplicate`・`visibility`・`tabColor` 等は常に真）で，確認の指定・追加バックアップがなく，差分の `rich`，`formulas`，`overwrites` がすべて偽 | 禁止は停止，差分なしは送信省略，その他は確認 | 実行部・コードと許可DB |〔コード: write/engine.py の classify・start_send，write/approval.py の approve〕|
| BR-014 | 削除の選択と表示タブ維持 | 削除・消去を含む組は人が選び，表示中のタブを1枚以上残す | `delete`，`remove`，`unname`，`action` が `delete`，`clear` が真，または既存タブへの `write` に `null` か空文字列がある場合は初期選択から外す．同じ案で作成するタブへの空欄入力は消去に含めない．`visibility`・`delete` の後に表示中タブが0枚になる変更を拒否 | 未選択の組は送信対象外．空選択・全タブ非表示化は拒否 | 選択処理・変換処理・コード |〔コード: write/changes.py の destructive・default_choices・compile_changes〕|
| BR-015 | 一括送信量 | 一度に扱う変更量を制限 | 生成した `requests` が2,000件以下で，リクエスト本文が2,000,000バイト以下 | 分割を促し停止 | 変換処理・コード |〔コード: write/changes.py:461〕|
| BR-016 | 承認の一致 | 確認した変更だけを送る | 同じタブIDで現状を再取得し，元の変更案，操作の選択と順序，取得結果，表示内容，警告，削除の影響，送信データを含む承認チケット全体を照合 | 差異の種類を返し未送信で停止 | 実行部・コード |〔コード: write/approval.py:43,86，write/sheet_review.py:29〕|
| BR-017 | 重複防止 | 同じ変更・追記の二重送信を防ぐ | 元の変更案に禁止操作がないか，選択した操作の許可と予約，追記キーを送信前に確認．拒否後の再確認（`未適用を確認` を含む）は管理画面からの起動時に `expected_ref` と照合し，直前の追記を指定した再入力では履歴も照合 | 既存予約・未確定・承認不一致で停止 | 実行部・履歴DB |〔コード: write/engine.py の _retry_history・resolve_write・start_send，write/cli.py の _main，auto/cli.py〕|
| BR-018 | 送信結果 | 未適用を断定できる応答を限定 | `APIError` のHTTPステータス（`response.status_code` を優先）が400，401，403，404，429なら未適用．成功には2xx応答と，対象ブック・応答件数・各操作の応答内容（`duplicateSheet` のID/名前を含む）の一致が必要 | 送信後にどちらも確認できなければ未確定．自動再送しない | 通信・実行部・コード |〔コード: core/google.py の RetryingReader・_matches_batch_reply，write/engine.py〕|
| BR-019 | GAS候補 | 確認した選択だけを非公開候補にする | 選択内容と件数，元の共有世代と現状を照合し，2段階の `BEGIN IMMEDIATE`（意図記録で却下再検査，rename直前に `gas_edit` 禁止と原本登録を再確認）で配置．`Plan` 保存時は2,000,000バイト上限を検査 | 不一致なら配置前に停止．配置不明なら照合（`close_attempt` 失敗も通知） | 実行部・履歴DB |〔コード: write/gas.py の GasPlan・export_candidate・on_export，core/access.py の create_gas_candidate_intent〕|
| BR-020 | 実行方式 | 送信端末から直接接続へ切り替えない | `SPSHEET_RECEIVER` が未設定なら直接実行．値が `1` のときだけ，送信データ4,000,000バイト以下を確認し受信側の対応スキーマを検証して転送 | 無効値・上限超過（`not_sent`）・非互換・接続失敗で実行依頼を送らない | 転送部・環境設定 |〔コード: core/receiver.py の enabled・LIMIT・send，core/google.py〕|
| BR-021 | 受信結果 | 受信側で処理した可能性があれば人が照合 | 依頼の送信開始後に切断した場合や，受信した結果を公開形式に戻すと元の応答と異なる場合，終了コードが一致しない場合 | `unknown` を返し，再送しない | 転送部・コードと運用 |〔コード: core/receiver.py:101〕|
| BR-022 | 変更・取得の却下と見送り再送 | 却下した操作・取得を再送させず，見送り案は再送時も確認する | `write_vetoes`・`write_veto_members`・`write_veto_labels` でSheetsの依存組/操作（スプレッドシート単位），GAS編集（ブックまたは独立型単位），読み取り却下（`read:structure`，`read:gas`）を保持．`blocked_groups` は旧版互換時のみ部分再ハッシュを使う．Sheets・GASとも全却下して未出力／未送信で閉じた試行は `jobs.status` を `"却下"`，一部却下して残りを閉じた試行（`mixed`）は `"一部却下"`，`attempts.state` は `DECLINED` で記録．`_retry_history` は `"却下"`・`"一部却下"`・`"却下済みの変更"` を対象に解除後のみ再確認を許す | 全却下は `vetoed` で停止，一部却下は残りを確認し `denied_ops` を返す．一部却下して残りを見送ると `mixed`．`--verify` は読み取り却下に妨げられない | 実行部・履歴DB |〔コード: core/access.py の reject_read・read_vetoed，read/execution.py，write/engine.py の blocked_groups・_retry_history・without_vetoed_groups，write/gas.py の reject_selected・process〕|
| BR-023 | 申し送り | 確認画面で入力した申し送りは，同じ依頼の結果にだけ含める | 依頼全体の `target` は0，個別は原案の提案範囲または操作の1始まりの番号．Sheets変更では承認の組にかかわらず操作ごとに指定する．`Feedback` の入力は1件につき1行で500文字以内，合計4,000文字以内．共有・承認・見送り・却下を明示したときに `feedback` として返し，履歴DBには保存しない．`Esc`/×は破棄確認のみ | 入力条件を満たさなければ画面で拒否．新たな承認の根拠にはしない | 画面・結果投影・コード |〔コード: core/feedback.py，core/outcome.py，auto/server.py〕|
| BR-024 | AI操作の実行前保護 | 対応するツールイベントを保護方針に照らして判定する | 認証・許可・履歴・個人保存領域へのアクセス，Google APIへの直接通信，人専用操作，保護対象の書き込みを拒否する．`restricted()` は `access_scopes` を含み，`ENV_PATH_COMMANDS` は `env:` 引数を含む場合に全展開引数を検査する．通常モードでは本体・フック設定の変更も拒否し，開発モードだけ人が用意した環境で許可する | 構文解析不能，未対応・不正なイベント，解析器の異常時は拒否．この判定はサンドボックスではなく，イベントがフックへ届かない操作を防がない | 実行前フック・運用モード |〔コード: core/guard.py，core/guard_syntax.py，core/protection.py，tests/test_guard.py〕|
| BR-025 | 確認画面のバックアップ追加 | 変更前に既存タブの非表示複製を追加できる | 確認画面でチェックしたときのみ，未カバーかつ変更のある既存タブごとに `_BACKUP_YYYYMMDD_HHMMSS_元タブ名`（`hidden: true`）を先頭へ付与．既に同タブの非表示 `_BACKUP_` 複製がある場合と，値が変わらない書き込みだけのタブは除外 | 常に人の確認を必須とし，`create` が禁止の場合は画面で無効化し送信前にも `forbidden` で拒否 | 承認処理・実行部・コード |〔コード: write/approval.py の backup_sources・issue・approve，write/changes.py の omit_unchanged，write/engine.py の start_send，write/cli.py〕|

BR-004 では，開示上限を「限定」に保ったまま，今回だけ「詳細」を選べる．保存した上限に基づいて詳細を開示する場合は，公開時にも上限が「詳細」であることを確認する．次回以降の自動許可と自動開示の設定は，取得と履歴の記録が済んでから保存する．〔コード: read/execution.py:595–638,837–856〕

BR-016 で削除が他の要素に影響する場合は，人が追加承認したチケットと送信に使うチケットが同一のオブジェクトかどうかも検査する．異なる場合は追加承認を求める．〔コード: write/approval.py:33〕

### 11.2 権限マトリクス

人と実行AIは運用上の役割であり，OSユーザーとの対応は実行方式に依存する．○は役割上可能，条件付きは委任・許可・確認を要する操作，×は役割外を示す．〔ヒアリング〕〔資料: AGENTS.md，docs/developer/on-demand.md，2026-12-17〕

| 操作 | 実行AI | 人 | 出所 |
|---|---|---|---|
| 調査依頼・共有結果の利用 | 条件付き | ○ |〔資料: AGENTS.md，2026-12-17〕|
| セルの開示決定・変更の手動承認 | × | ○ |〔資料: AGENTS.md，2026-12-17〕|
| 変更案作成・送信指定 | 条件付き | 条件付き |〔資料: docs/operator/write.md，2026-12-17〕|
| 再確認・受信開始・許可管理 | × | ○ |〔資料: AGENTS.md，2026-12-17〕|
| 本ツールからGAS原本を直接更新 | × | × |〔資料: docs/developer/gas.md，2026-12-17〕|

### 11.3 状態遷移

処理が中断すると，履歴には中断直前の状態が残ることがある．図に示す試行の状態と，依頼者に返す `status` は一対一には対応しない．〔コード: core/access.py，read/publication.py，read/execution.py，write/engine.py，write/gas.py〕

```mermaid
stateDiagram-v2
    [*] --> PREPARED
    PREPARED --> VISIBLE_UNCONFIRMED : 公開予定を記録
    VISIBLE_UNCONFIRMED --> PUBLISHED : 記録完了
    VISIBLE_UNCONFIRMED --> HISTORY_PENDING : 部分成功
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
    REVIEW --> DECLINED : 見送り
    PREPARED --> ABORTED_PRE_SEND : 事前停止
```

- `PREPARED`，`REVIEW`，`READY` は処理途中．`NOOP`，`DECLINED`，`ABORTED_PRE_SEND` はその試行での処理終了を表す．〔コード: core/access.py，write/engine.py〕
- `DISPATCHING`，`VISIBLE_UNCONFIRMED`，`UNKNOWN`，`HISTORY_PENDING` が残れば，試行IDで依頼を特定し，公開記録やシートの現状と照合する．`HISTORY_PENDING` の場合は `effect` も確認する．〔コード: core/access.py:35，write/engine.py:372〕〔ヒアリング〕
- `APPLIED`，`EXPORTED`，`PUBLISHED` は，それぞれシートへの適用，候補の出力，ファイルの公開が完了したことを表す．`REJECTED_NOT_APPLIED` の再確認は BR-017，BR-018 に従う．〔コード: core/access.py，write/engine.py〕

## 12. ビルド・デプロイ構成
<!-- section: build-deploy -->

spsheet はローカルの uv ワークスペースで動く．ルートのプロジェクトは read，write，auto に依存し，各パッケージを `uv_build>=0.13.17,<0.14.0` でビルドする．〔コード: pyproject.toml，packages/*/pyproject.toml〕

| 層 | 宣言された技術・条件 | 出所 |
|---|---|---|
| 実行 | Python 3.14以上，SQLite，画面にはTkとデスクトップ |〔コード: pyproject.toml，core/access.py，auto/diagnostics.py〕|
| 接続 | google-auth 2.63.7以上，gspread 6.2.1以上 |〔コード: packages/spsheet-core/pyproject.toml〕|
| 解析・実行前判定 | Lark 1.3.1以上，tree-sitter 0.27.0以上，tree-sitter-javascript 0.25.0以上，tree-sitter-bash 0.25.1以上 |〔コード: packages/spsheet-core/pyproject.toml，packages/spsheet-read/pyproject.toml〕|
| 表示 | Pygments 2.19以上（GAS共有プレビューの構文色分け） |〔コード: packages/spsheet-read/pyproject.toml，read/gas.py〕|

開発手順は `uv sync --locked`，`uv run --locked --no-sync python -m unittest discover -s tests -v`，`uv audit --locked`．履歴DBの更新では同じDBを使う処理を停止し，副ファイルと公開記録・候補も保全する．シートの更新後にDBだけを以前の状態に戻すと，適用済みの変更を検出できず，二重に送信するおそれがある．〔資料: [開発者ガイド](../developer/README.md)，[更新手順](../developer/integration-db.md)，2026-12-17〕

## 13. 設定・環境変数
<!-- section: config -->

spsheet の実行場所と接続設定は人が管理する．〔資料: AGENTS.md，2026-12-17〕

| キー | 用途・設定上の注意 | 設定の種類 | 出所 |
|---|---|---|---|
| `SPSHEET_RECEIVER` | BR-020 の方式選択 | 方式指定 |〔コード: core/receiver.py〕|
| `SPSHEET_WRITE_KEY` | 書き込み用の認証ファイルを指定する場合は絶対パスを使う | 認証先情報 |〔コード: core/google.py:197〕|
| `SPSHEET_GUARD_DEV` | 開発用モードの選択．人が環境を用意する | 保護設定 |〔コード: core/protection.py:50，core/guard.py〕〔資料: docs/developer/README.md〕|
| `SPSHEET_CAPTURE_TK` | 合成画面の撮影用 | テスト設定 |〔資料: docs/developer/README.md，2026-12-17〕|

## 14. 要確認・課題一覧
<!-- section: issues -->

spsheet の導入先で確認する項目と，確認済みの範囲を示す．〔資料: docs/developer/README.md，保証と運用上の制約，2026-12-17〕

| ID | 種別 | 該当する節 | 内容 | 確認先 |
|---|---|---|---|---|
| Q-001 | 要確認 | 外部との参照関係 | 【要確認】別OSユーザーで受信する構成で，公開先と非公開領域のアクセス権が意図どおりか | 導入環境の管理者 |
| Q-002 | 解決 | 業務ルールと権限 | （解決: 2026-12-17）使用中のAI環境で実行前フックの起動を確認済み．〔ヒアリング〕 | 導入担当者・[導入手順](../user/agent-installation.md) |
| Q-003 | 要確認 | サブシステム間インターフェース | 【要確認】開発者は，実シートでの受入試験とライブラリが応答の整合性を保証すると考えている．〔ヒアリング〕現行の応答検査のうち，どの操作をどの版で試験したかを照合する． | 保守担当者・受入試験の対象操作と対象版 |
| Q-004 | 解決 | 画面仕様・BR-007 | （解決: 2026-12-19）「AIの仮名化を無視」では，AIが設定した仮名化だけを解除する．〔[CHG-20261219-ai-mask-origin](changes/CHG-20261219-ai-mask-origin.md)〕 | 保守担当者 |
| Q-005 | 解決 | 画面仕様・BR-014 | （解決: 2026-12-19）新規タブへの `null` と空文字列の入力を削除・消去の判定から除外した．〔[CHG-20261219-new-tab-blank-write](changes/CHG-20261219-new-tab-blank-write.md)〕 | 保守担当者 |
| Q-006 | 解決 | write-dispatch・BR-011 | （解決: 2026-12-19）`duplicate` は既存タブの業務データの複製であるため，`managed` には登録せず `edit` 権限扱いに留める現行挙動を仕様として確定．〔コード: write/engine.py:555-566〕 | 保守担当者 |
| Q-007 | 解決 | screens・BR-022 | （解決: 2026-12-19）「却下の解除」ダイアログの見出し・案内を `却下した項目` / `取得や変更案` に中立化し，確認文・完了メッセージを読み取り却下（`再依頼`）と変更却下（`再送`）で出し分けた．〔コード: auto/cli.py:1095-1135〕 | 保守担当者 |
| Q-008 | 解決 | write-dispatch・write-gas・BR-022 | （解決: 2026-12-19）Sheets・GASともに一部却下して未送信／未出力で閉じた試行（`mixed`）の `jobs.status` を `"一部却下"` として記録し，`_retry_history` の `vetoes` に含めて全却下（`"却下"`）と区別した．〔コード: write/engine.py:322,834-839，write/gas.py:1005-1012〕 | 保守担当者 |

Q-003 の確認範囲を判断する際は，通信と応答の判定を分ける．Sheets の一括更新では，spsheet が HTTP セッションから直接応答を受け，対象ブック，応答件数，操作ごとの内容を検査する．例えばタブ追加では指定したタブIDとの一致，セル更新では空の応答オブジェクトを要求する．[オフライン契約試験](../../tests/test_sheets_contract.py)は Sheets API の Discovery 定義から抽出した資料と模擬応答を使う．〔コード: core/google.py:112–177，tests/test_sheets_contract.py:119–253〕

## 15. 変更履歴
<!-- section: changelog -->

spsheet 本体の変更履歴は [CHANGELOG](../../CHANGELOG.md) を参照する．

| 日付 | 変更票 | 変更内容 | 作成者 |
|---|---|---|---|
| 2026-12-17 | なし | v0.5.1 の開発・リファクタリング向け初版．本編と4分冊 | Codex |
| 2026-12-17 | なし | Q-002 の起動確認を反映し，Q-003 の確認対象を受入試験の対象版と操作範囲に限定 | Codex |
| 2026-12-18 | なし | v0.7.0 実装（DB v7・却下テーブル・決定的仮名と移出入・申し送り・GAS部分共有とPygments構文色分け・管理画面比較/診断）に本編と4分冊を整合 | Antigravity |
| 2026-12-19 | なし | 全体再監査を反映．実行前操作保護とBash構文解析依存，Q-004を記載し，ローカル保存先保護，AIセル提案と仮名化の連動，ベンチマーク対象も明記 | Codex |
| 2026-12-19 | [CHG-20261219-ai-mask-origin](changes/CHG-20261219-ai-mask-origin.md) | Q-004を起票し，AI提案による仮名化だけを解除するよう修正 | Codex |
| 2026-12-19 | [CHG-20261219-new-tab-blank-write](changes/CHG-20261219-new-tab-blank-write.md) | Q-005を起票し，新規タブの空欄入力を削除扱いしないよう修正 | Codex |
| 2026-12-19 | なし | `e79c0ee`〜`5354dba` の実装変更（結果照合の排他・原子化，`duplicate`/`visibility`/`tabColor`/`position`，追加バックアップ BR-025，タブ色表示，監査修正，`PRAGMA foreign_keys = ON`，UI/UX改善，GAS新規共有時の `public_artifact_ref` 利用）を本編・4分冊へ反映し，Q-006〜Q-008 を整理・解決（Q-006 仕様確定，Q-007 ダイアログ文言修正，Q-008 Sheets・GAS共通で `mixed` を `"一部却下"` として記録） | Antigravity |
