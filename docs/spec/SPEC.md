---
generated_by: system-spec-writer
system_name: spsheet システム仕様書
system_id: spsheet
doc_type: spec
profile: system
mode: analysis
status: draft
created: 2026-12-17
updated: 2026-12-17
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

> v0.5.1 の開発・リファクタリング用．個々の変更は「ファイル相関表」から該当する分冊へ進み，関連するルールと回帰テストを確認する．〔ヒアリング〕〔コード: pyproject.toml〕

## 1. 要約
<!-- section: summary -->

spsheet は，実行AIと人が Google Sheets の調査と変更を分担するローカルツールである．〔ヒアリング〕
読み取りでは開示対象を絞ってファイルを公開する．変更では提案と実際に送る内容を照合し，結果を記録する．〔コード: read/execution.py，write/cli.py〕
Google Apps Script（GAS）は人が配置したソースを扱い，変更結果は非公開の候補として渡す．〔コード: read/gas.py，write/gas.py〕
改修時には，外部への効果，ローカル履歴の確定，依頼者への応答を別々に追う．〔コード: core/outcome.py，read/publication.py，write/engine.py〕

## 2. 目的・用途
<!-- section: purpose -->

spsheet の利用者は個人開発者と実行AIであり，機密情報を含み得る業務データを扱う．人が開示と適用を判断し，結果が不明な場合は人が照合する．本書はこの責任分担を保ちながら内部構成を変更するために用いる．〔ヒアリング〕

操作例は[利用者向け資料](../user/quickstart.md)，依頼の制約は[実行AI向け資料](../operator/read.md)，移行は[開発者向け資料](../developer/integration-db.md)を参照する．本書は静的解析に基づき，個別案件の設定値や稼働状況を示さない．〔資料: docs/README.md，docs/developer/README.md，2026-12-17〕

## 3. 動作概要
<!-- section: overview-5w1h -->

spsheet は依頼ごとに処理を開始する．受信プロセスの待受けと個別依頼の実行は別である．〔コード: auto/server.py，read/request.py，write/cli.py〕

| 誰が・いつ | 入口 | 実行場所・処理 | 得られるもの | 出所 |
|---|---|---|---|---|
| AIまたは人が調査時 | `spsheet-read request` | 直接または受信側で構造・見出し・セル・GASを処理 | 公開結果または照合結果 |〔コード: read/execution.py〕|
| AIまたは人が提案時 | `spsheet-write plan` | ローカルで検査・保存．送信指定時は実行経路へ進む | 提案ファイルと処理結果 |〔コード: write/cli.py〕|
| 人が確認時 | `review`，`apply`，`retry` | 提案のみの確認，接続しての適用，再確認を区別 | 差分・適用結果または候補 |〔コード: write/cli.py〕|
| 人が管理時 | `spsheet-auto manage` | 実行側で許可と試行を管理 | 設定変更・履歴照合 |〔コード: auto/cli.py〕|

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

次の図は，依頼を処理する側と人が判断する箇所を示す．確認の要否は操作ごとに異なる．〔コード: read/execution.py，write/engine.py，auto/server.py〕

```mermaid
flowchart TD
    subgraph U["依頼者"]
        I["依頼を作成"] --> P["引数・提案を検査"]
        O["結果と効果を確認"]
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
    T -->|意図を記録| L
    T -->|処理| F
    F -->|結果| L
    L --> O
    X --> O
```

次の図は Sheets の変更を例に，再観測と送信の順序を示す．観測から更新までの外部編集は完全には排除できない．〔コード: write/cli.py:38，write/engine.py:619，core/google.py:112〕〔資料: docs/developer/README.md，保証と運用上の制約，2026-12-17〕

```mermaid
sequenceDiagram
    participant W as 変更処理
    participant H as 人または許可判定
    participant D as 履歴DB
    participant S as Google Sheets
    W->>S: 実行側で認証し対象を観測
    S-->>W: メタデータと現状
    W->>H: 選択対象と差分
    H-->>W: 承認
    W->>S: 同じ割当で再観測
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

spsheet の出所表記では次のリンク先を起点に `core/`，`read/`，`write/`，`auto/` と略記する．テスト名は [tests/](../../tests/) 起点とする．〔コード: packages/*/pyproject.toml〕

| 単位 | 実装ディレクトリ | 主な責務 |
|---|---|---|
| core | [spsheet_core](../../packages/spsheet-core/src/spsheet_core/) | 接続，案件，排他，許可・履歴，結果，受信クライアント |
| read | [spsheet_get](../../packages/spsheet-read/src/spsheet_get/) | 取得，構文解析，開示，公開，表示・検査 |
| write | [spsheet_write](../../packages/spsheet-write/src/spsheet_write/) | 提案，観測，承認，予約，適用，候補作成 |
| auto | [spsheet_auto](../../packages/spsheet-auto/src/spsheet_auto/) | 待受け，管理画面，診断 |
| 共通 | [benchmarks](../../benchmarks/)，[tests](../../tests/) | 数式・構造の性能測定，合成データ・モックによる契約検査 |

## 6. サブシステム間インターフェース
<!-- section: interfaces -->

spsheet の直接実行と受信実行は，読み取り・書き込みそれぞれの実行関数に合流する．〔コード: auto/server.py，read/execution.py，write/cli.py〕

| 連携元 → 先 | 受け渡し | 変更時の照合先・出所 |
|---|---|---|
| read / write → auto | ループバック通信．`schema`，`request_ref`，`payload`，任意の `text` |〔コード: core/receiver.py，auto/server.py〕|
| auto → read | `read` と `args` を再解析し `access.run` 内で `execute` |〔コード: auto/server.py，read/execution.py〕|
| auto → write | `write` を提案に復元し `review` と `project` を `execute_local` に渡す |〔コード: auto/server.py，write/changes.py〕|
| write → read | 数式の名前解決，共有セルの証跡，GAS世代・仮名の照合 |〔コード: write/changes.py，write/gas.py〕|
| 各実行部 → core | `PolicySnapshot`，試行ID，`Outcome`．書き込み用 `Store` が共通 `Store` を拡張 |〔コード: core/access.py，core/outcome.py，write/engine.py〕|

機械向け結果は `spsheet.result/6`．終了コードだけでは効果を判断できない．例えば `no_change` と `applied` はともに 0，`unknown` と `applied_unrecorded` はともに 3 である．1 は拒否・見送り等，2 は入力不正，4 は処理中を示す．〔コード: core/outcome.py:10〕

## 7. 外部との参照関係
<!-- section: relations -->

spsheet の調査範囲は同一リポジトリの追跡対象である．コマンド名と利用手順を照合した．下位スコープはない．実案件，フックの設定，別リポジトリ，稼働中の呼び出し元は調査外とした．〔資料: Git管理ファイル一覧，AGENTS.md，docs/operator，2026-12-17〕

次の図は外部の利用主体とデータの受け渡しを示す．矢印は依頼またはデータの流れである．〔コード: core/google.py，read/gas.py，write/gas.py〕〔ヒアリング〕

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
| 被参照・実行AI | 取得依頼，変更案，機械向け結果 |〔資料: [依頼結果](../operator/results.md)，AGENTS.md，2026-12-17〕|
| 被参照・人 | 確認画面，管理，照合，再確認 |〔資料: [運用](../user/auto.md)，[変更](../user/write.md)，2026-12-17〕|

## 8. ファイル相関表
<!-- section: file-correlation -->

spsheet の改修で，一つのファイルの変更が離れた利用箇所に及ぶ代表例を示す．各行の出所は変更箇所と利用先の組である．

| 変更箇所 | 影響を追う経路 | 確認する契約 |
|---|---|---|
| 結果の項目 |〔コード: core/outcome.py → auto/server.py → core/receiver.py〕| 投影後の項目，終了コード，依頼参照の一致 |
| 開示設定 |〔コード: core/permissions.py → core/access.py → read/execution.py → read/publication.py〕| 画面表示後の変更が公開に間に合うか |
| 数式の解釈 |〔コード: read/syntax.py → read/formula.py → read/structure.py，write/changes.py〕| 集約結果と変更グループの依存判定 |
| 共有形式 |〔コード: read/cell_selection.py → read/cell_exports.py → write/changes.py〕| 旧形式，ブック，ハッシュ，照合用範囲 |
| 変更案の操作追加 |〔コード: write/changes.py → write/engine.py → write/approval.py → core/google.py〕| 権限分類，承認単位，送信内容，応答検査 |
| GASの世代形式 |〔コード: read/gas.py → read/cell_exports.py → write/gas.py〕| 公開世代と原本の対応，候補の配置結果 |

## 9. モジュール詳細
<!-- section: module-detail -->

spsheet の詳細は，入力，処理順序，出力，異常時の挙動，回帰テストを単位別に整理した．〔コード: packages/*/pyproject.toml〕

- [core — 許可，履歴，接続，結果](core.md)
- [read — 数式解析，開示，公開証跡](read.md)
- [write — 差分，承認，予約，適用](write.md)
- [auto — 受信プロトコル，管理，診断](auto.md)

## 10. 画面仕様
<!-- section: screens -->

spsheet の確認画面は処理の種類に応じて開く．下図は人が操作する主な画面と分岐を示す．〔コード: read/execution.py，write/cli.py，write/gas.py，auto/cli.py〕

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
| 構造 | 確認時に開示水準を選ぶ．今回の結果と今後の許可保存は別に返す | BR-004，BR-009 |〔コード: read/execution.py〕|
| セル | 候補範囲から取得し，選択結果を共有用に変換 | BR-005，BR-007 |〔コード: read/review_cells.py，read/cell_selection.py〕|
| GAS | 共有時に伏字処理後の内容，変更時に編集結果を確認 | BR-008，BR-019 |〔コード: read/gas.py，write/gas.py〕|
| Sheets変更 | 操作群を選択し，差分・警告・削除影響を確認 | BR-014，BR-016 |〔コード: write/cli.py，write/approval.py〕|
| 管理 | ブック別設定，対象範囲，全体停止，試行詳細を扱う | BR-001，BR-003 |〔コード: auto/cli.py，core/permissions.py〕|

## 11. 業務ルールと権限
<!-- section: business-rules -->

spsheet の判断条件を以下に集約する．独立した要件リストはない．判定と定義の列には実行箇所と設定元を示す．〔ヒアリング〕

### 11.1 業務ルール一覧

| ID | 対象 | 条件 | 実装上の判定 | 条件外・失敗時 | 判定と定義 | 出所 |
|---|---|---|---|---|---|---|
| BR-001 | 禁止の優先 | 操作に禁止指定があれば他の条件に優先 | mode が禁止，または必要操作に禁止を含む | 処理を拒否 | 実行部・許可DB |〔コード: core/access.py:53，write/engine.py:118〕|
| BR-002 | 常時確認 | 任意セル，GAS共有，既存編集，削除，GAS変更を自動許可しない | ALWAYS_REVIEWED に含まれる | 禁止以外は人に確認 | 実行部・コード |〔コード: core/access.py:30〕|
| BR-003 | 許可の有効期間 | 自動処理は停止中・期限到達時に無効 | paused または expires ≠ 0 かつ expires ≤ 現在のUnix秒．1・7・30日を各日86400秒で換算，0は無期限 | 確認へ戻す．未設定も確認 | 実行部・許可DB |〔コード: core/access.py:53，core/permissions.py:16〕|
| BR-004 | 構造の詳細依頼 | 詳細を求めるときは理由を付け，人が今回の開示を決める | request_detail は空白だけでない印字可能な1～200文字．指定時は自動許可でも確認 | 入力不正は拒否，見送り時は取得しない | 引数検査・画面・コード |〔コード: read/execution.py:61,588〕|
| BR-005 | 見出し | 各範囲は1行．自動取得は許可範囲内に限る | 許可かつグループなし，各範囲のタブID・行が一致し両端列を単一登録区間が含む | 複数行は拒否，範囲外は確認へ．途中の失効は停止 | 実行部・許可DB |〔コード: read/execution.py:110,721，core/access.py:690〕|
| BR-006 | セルの提案量 | 候補を小さく区切る | 通常の suggest は最大12件，各200セル以下，理由は連続空白を1文字にまとめ前後の空白を除いて600文字以下 | 引数エラー | 引数検査・コード |〔コード: read/cell_args.py:113，read/cell_selection.py:151〕|
| BR-007 | セルの開示 | 人が選んだセルだけを共有する | 手動確認の選択から approved_payload を構成 | 非選択値は掲載せず，見送り時は共有しない | 画面・出力処理・コード |〔コード: read/cell_selection.py:255，read/execution.py:760〕|
| BR-008 | GASの対象 | 紐付きと独立型を区別する | id または standalone の一方を1回．確認後もIDまたは独立名を照合．独立型の詳細選択は今回限り | 指定不正・不一致で停止 | 引数検査・画面・実行部・コード |〔コード: read/execution.py:75,115,679〕|
| BR-009 | 公開時の権限 | 確認後の権限変更を見落とさない | 公開直前にブック・全体の版と実効許可を再確認．独立型は全体版，GASの詳細参照先も検査 | 公開を中止 | 実行部・許可DB |〔コード: read/execution.py:555，read/publication.py:60〕|
| BR-010 | 公開先 | 別案件への混入・上書きを防ぐ | 案件・親の同一性，種別別の相対位置，未存在を検査 | 衝突時は既存物を維持し停止 | 公開処理・コード |〔コード: read/publication.py:26〕|
| BR-011 | 管理タブ | 作成済みタブの管理権限を別タブに流用しない | 対象ブック内のタブIDと名前の組が managed と一致 | 既存の通常編集なら edit に分類 | 実行部・履歴DB |〔コード: write/engine.py:84〕|
| BR-012 | 追記範囲 | 自動追記は登録済みタブに限る | 既存タブへの追記先ID集合が空でなく全件許可 | 手動確認へ移る | 実行部・許可DB |〔コード: write/engine.py:128〕|
| BR-013 | 自動適用 | 手動確認を要する変更を自動で送らない | 必要操作があり全て許可，classify の manual が偽，確認強制なし，差分に rich・formulas・overwrites なし | 禁止は停止，差分なしは送信省略，その他は確認 | 実行部・コードと許可DB |〔コード: write/engine.py:84,714〕|
| BR-014 | 削除の選択 | 削除・消去を含む組は人が選ぶ | delete，remove，unname，削除指定，clear，null を含む write のいずれかで初期選択を外す | 未選択の組は送信対象外．空選択は拒否 | 選択処理・コード |〔コード: write/changes.py:1155,1224〕|
| BR-015 | 一括送信量 | 一度に扱う変更量を制限 | 生成後の requests が2000件以下，本文が2000000バイト以下 | 分割を促し停止 | 変換処理・コード |〔コード: write/changes.py:461〕|
| BR-016 | 承認の一致 | 確認した変更だけを送る | 同一割当で再観測し，元提案，選択順，観測，表示，警告，影響，送信バイト列を含むチケット全体が一致 | 差異の種類を返し未送信で停止 | 実行部・コード |〔コード: write/approval.py:43,86，write/cli.py:38〕|
| BR-017 | 重複防止 | 同じ変更・追記の二重送信を防ぐ | 送信前に元案の禁止，選択案の許可，選択の予約と追記キーを検査．拒否済み再確認と直前の適用済み追記を指定した再入力は別途照合 | 既存予約・未確定・承認不一致で停止 | 実行部・履歴DB |〔コード: write/engine.py:377,402,519〕|
| BR-018 | 送信結果 | 未適用を断定できる応答を限定 | APIError のHTTP応答が400，401，403，404，429なら明示拒否．成功には2xxと対象・応答列の一致が必要 | 送信後にどちらも確認できなければ未確定．自動再送しない | 通信・実行部・コード |〔コード: core/google.py:101，write/engine.py:684〕|
| BR-019 | GAS候補 | 確認した選択だけを非公開候補にする | 選択対象・件数，紐付きの変更禁止，元の世代・現状を再照合し配置意図を記録 | 不一致なら配置前に停止．配置不明なら照合 | 実行部・履歴DB |〔コード: write/gas.py:801〕|
| BR-020 | 実行方式 | 送信端末から直接接続へ切り替えない | SPSHEET_RECEIVER 未設定なら直接，設定時は文字列1のみ転送．受信側の版を事前確認 | 無効値・非互換・接続失敗で実行依頼を送らない | 転送部・環境設定 |〔コード: core/receiver.py:18,101，core/google.py:185〕|
| BR-021 | 受信結果 | 受信側で処理した可能性があれば人が照合 | 交換開始後に切断，または機械応答の再投影・終了コード照合が失敗 | unknown として再送を止める | 転送部・コードと運用 |〔コード: core/receiver.py:101〕|

BR-004 の開示判断では，保存済み上限が限定のまま人が今回だけ詳細を選んだ場合と，上限を詳細に更新した場合を区別する．後者や既存の詳細設定に依存する場合は公開時にも詳細上限を要求する．今後の自動許可・自動開示の保存は取得と履歴確定の後に行う．〔コード: read/execution.py:595–638,836–855〕

BR-016 で削除影響がある場合，承認元が人で，追加確認したチケットが今回と同一のオブジェクトであることも要求する．不一致では追加承認を求める．〔コード: write/approval.py:33〕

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

図は試行の主要経路である．処理中断で最後の記録が残ることがあり，応答の状態名とは一対一に対応しない．〔コード: core/access.py，read/publication.py，read/execution.py，write/engine.py，write/gas.py〕

```mermaid
stateDiagram-v2
    [*] --> PREPARED
    PREPARED --> VISIBLE_UNCONFIRMED : 公開意図
    VISIBLE_UNCONFIRMED --> PUBLISHED : 記録完了
    VISIBLE_UNCONFIRMED --> HISTORY_PENDING : 部分成功
    PREPARED --> NOOP : 共有照合
    PREPARED --> REVIEW : 変更の確認開始
    REVIEW --> READY : GAS候補の選択
    READY --> DISPATCHING : 配置意図
    REVIEW --> DISPATCHING : Sheets送信予約
    DISPATCHING --> APPLIED : 更新確認
    DISPATCHING --> REJECTED_NOT_APPLIED : 明示拒否
    DISPATCHING --> EXPORTED : 候補配置
    DISPATCHING --> UNKNOWN : 結果不明
    DISPATCHING --> HISTORY_PENDING : 効果判明後に記録失敗
    REVIEW --> DECLINED : 見送り
    PREPARED --> ABORTED_PRE_SEND : 事前停止
```

- `PREPARED`，`REVIEW`，`READY` は処理途中．`NOOP`，`DECLINED`，`ABORTED_PRE_SEND` はその試行での処理終了を表す．〔コード: core/access.py，write/engine.py〕
- `DISPATCHING`，`VISIBLE_UNCONFIRMED`，`UNKNOWN`，`HISTORY_PENDING` が残れば，試行IDで対象・公開証跡・外部状態を照合する．`HISTORY_PENDING` は `effect` も読む．〔コード: core/access.py:35，write/engine.py:482〕〔ヒアリング〕
- `APPLIED`，`EXPORTED`，`PUBLISHED` は効果別の成功である．`REJECTED_NOT_APPLIED` の再確認は BR-017，BR-018 に従う．〔コード: core/access.py，write/engine.py〕

## 12. ビルド・デプロイ構成
<!-- section: build-deploy -->

spsheet はローカルの uv ワークスペースで動く．ルートは read，write，auto を依存に持ち，各パッケージを `uv_build>=0.13.10,<0.14.0` でビルドする．〔コード: pyproject.toml，packages/*/pyproject.toml〕

| 層 | 宣言された技術・条件 | 出所 |
|---|---|---|
| 実行 | Python 3.14以上，SQLite，画面にはTkとデスクトップ |〔コード: pyproject.toml，core/access.py，auto/diagnostics.py〕|
| 接続 | google-auth 2.63.5以上，gspread 6.2.1以上 |〔コード: packages/spsheet-core/pyproject.toml〕|
| 解析 | Lark 1.3.1以上，tree-sitter 0.27.0以上，tree-sitter-javascript 0.25.0以上 |〔コード: packages/spsheet-read/pyproject.toml〕|

開発手順は `uv sync --locked`，`uv run --locked --no-sync python -m unittest discover -s tests -v`，`uv audit --locked`．履歴DBの移行では同じDBを使う処理を停止し，副ファイルと公開記録・候補も保全する．外部反映後にDBだけを巻き戻すと重複判定を失うおそれがある．〔資料: [開発者ガイド](../developer/README.md)，[移行手順](../developer/integration-db.md)，2026-12-17〕

## 13. 設定・環境変数
<!-- section: config -->

spsheet の実行場所と接続設定は人が管理する．秘密値は記載しない．〔資料: AGENTS.md，2026-12-17〕

| キー | 用途・設定上の注意 | 機密性 | 出所 |
|---|---|---|---|
| `SPSHEET_RECEIVER` | BR-020 の方式選択 | 方式指定 |〔コード: core/receiver.py〕|
| `SPSHEET_WRITE_KEY` | 書込用の認証ファイル指定．指定時は絶対パス必須 | 認証先情報 |〔コード: core/google.py:197〕|
| `SPSHEET_GUARD_DEV` | 開発専用端末の区別 | 保護設定 |〔資料: docs/developer/README.md，2026-12-17〕|
| `SPSHEET_CAPTURE_TK` | 合成画面の撮影用 | テスト設定 |〔資料: docs/developer/README.md，2026-12-17〕|

## 14. 要確認・課題一覧
<!-- section: issues -->

spsheet の静的解析で保証できない環境依存事項を示す．不具合の発生を示すものではない．〔資料: docs/developer/README.md，保証と運用上の制約，2026-12-17〕

| ID | 種別 | 該当する節 | 内容 | 確認先 |
|---|---|---|---|---|
| Q-001 | 要確認 | 外部との参照関係 | 【要確認】別OSユーザーで受信する構成で，公開先と非公開領域のアクセス権が意図どおりか | 導入環境の管理者 |
| Q-002 | 解決 | 業務ルールと権限 | （解決: 2026-12-17）使用中のAI環境で実行前フックの起動を確認済み．〔ヒアリング〕 | 導入担当者・[導入手順](../user/agent-installation.md) |
| Q-003 | 要確認 | サブシステム間インターフェース | 【要確認】実シートでの受入試験とライブラリで応答の整合性を担保しているとの認識がある．〔ヒアリング〕受入試験で確認した操作が，現行の操作別応答検査のどこまでをカバーするかは未照合． | 保守担当者・受入試験の対象操作と対象版 |

Q-003 の確認範囲を判断する際は，通信と応答の判定を分ける．Sheets の一括更新では，spsheet が HTTP セッションから直接応答を受け，対象ブック，応答件数，操作ごとの内容を検査する．例えばタブ追加では指定したタブIDとの一致，セル更新では空の応答オブジェクトを要求する．[オフライン契約試験](../../tests/test_sheets_contract.py)は Sheets API の Discovery 定義から抽出した資料と模擬応答を使う．〔コード: core/google.py:112–177，tests/test_sheets_contract.py:119–253〕

## 15. 変更履歴
<!-- section: changelog -->

spsheet の仕様書の改訂を記録する．製品の変更履歴は [CHANGELOG](../../CHANGELOG.md) を参照する．

| 日付 | 変更票 | 変更内容 | 作成者 |
|---|---|---|---|
| 2026-12-17 | なし | v0.5.1 の開発・リファクタリング向け初版．本編と4分冊 | Codex |
| 2026-12-17 | なし | Q-002 の起動確認を反映し，Q-003 の確認対象を受入試験の対象版と操作範囲に限定 | Codex |
