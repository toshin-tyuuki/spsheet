---
generated_by: system-spec-writer
system_name: spsheet
system_id: spsheet
doc_type: spec
profile: system
mode: analysis
status: draft
created: 2026-12-14
updated: 2026-12-15
settings: ../../spec-settings.yaml
requirements: []
scope:
  - repository: spsheet
    include: ["packages/**", "tests/**", ".agents/**", ".claude/**", ".codex/**", pyproject.toml, uv.lock, .python-version, AGENTS.md, CLAUDE.md]
    exclude: []
    sub_scopes: []
units:
  - {name: spsheet-core, role: 共通処理と保護, include: ["packages/spsheet-core/**"]}
  - {name: spsheet-read, role: 取得と共有, include: ["packages/spsheet-read/**"]}
  - {name: spsheet-write, role: 提案と適用, include: ["packages/spsheet-write/**"]}
  - {name: spsheet-auto, role: 許可管理と受信, include: ["packages/spsheet-auto/**"]}
relations_search:
  - repository: spsheet
    path: "."
---

# spsheet システム仕様書

[利用者向け概要](OVERVIEW.md) · [操作手順](../README.md) · [許可判定](#11-業務ルールと権限) · [障害時の判断](#実行結果の読み方)

## 1. 要約
<!-- section: summary -->

spsheetは，Googleスプレッドシートの構造調査，選んだセル値の共有，変更案の作成と適用を支援する．AIは利用者の依頼をコマンドに変換する．実行前フックがツール操作を検査し，実行側が対象ごとの許可を判定する．既定ではコマンド自身がGoogleに接続し，任意の受信方式では人が起動したプロセスが接続する．〔コード: packages/spsheet-core/src/spsheet_core/access.py，packages/spsheet-auto/src/spsheet_auto/server.py〕

## 2. 目的・用途
<!-- section: purpose -->

spsheetの目的は，AIにシートの調査や編集を任せながら，認証情報を保護し，どのデータを渡し，どの変更を適用するかを人が制御できるようにすることにある．〔ヒアリング〕

「計算方法を調べる」なら構造と数式から始める．「集計用のタブを作る」なら提案だけを保存し，内容を見てから適用できる．確認画面を操作するのは利用者であり，別の職位や承認用アカウントを登録する機構はない．〔資料: README.md，docs/user/write.md，2026-12-14〕〔コード: packages/spsheet-write/src/spsheet_write/cli.py〕

## 3. 動作概要
<!-- section: overview-5w1h -->

spsheetは利用者の端末で，依頼ごとに起動する．定期実行の設定は対象範囲にない．〔コード: pyproject.toml，各パッケージの pyproject.toml〕

| 契機 | 操作と結果 | 根拠 |
| --- | --- | --- |
| 利用者が対象と目的を伝える | AIが案件を選び，取得を依頼する．構造の保存先と任意セルの共有先は分かれる | 〔資料: .agents/skills/spsheet/SKILL.md，2026-12-14〕 |
| 利用者が変更を依頼する | AIが変更案を新規保存する．送信を伴う場合は差分を照合し，適用結果を返す | 〔コード: spsheet_write/cli.py〕 |
| 人が許可を見直す | 管理画面でファイルごとの設定，履歴，一時停止を扱う．画面を閉じても設定は残る | 〔コード: spsheet_auto/cli.py〕 |
| 人が受信を開始する | 起動中だけ同じ端末からの転送を受け付ける．管理画面とは独立して動く | 〔コード: spsheet_auto/server.py〕 |

以下のパスは[各パッケージ](../../packages/)の `src/` を基準とする．配布設定とテストのパスはリポジトリのルートを基準とする．

## 4. 構成と処理の図解
<!-- section: architecture -->

spsheetの4パッケージの依存関係と，変更を依頼したときに人が判断する場所を示す．

### システム構成

実線は呼び出し，破線は受信方式でのプロセス間通信を示す．〔コード: spsheet_auto/server.py，spsheet_core/receiver.py，各パッケージの pyproject.toml〕

```mermaid
flowchart TB
    U["利用者"] --> A["AI実行環境"]
    U --> M["spsheet-auto<br/>許可管理・受信"]
    A --> R["spsheet-read<br/>取得・共有"]
    A --> W["spsheet-write<br/>提案・適用"]
    M -->|"取得を実行"| R
    M -->|"変更を実行"| W
    R --> C["spsheet-core<br/>許可・認証・案件・通信"]
    W --> C
    M --> C
    C -.->|"転送する場合だけ"| M
    C --> G["Google Sheets"]
    C --> D[("実行ユーザーの許可と履歴")]
    classDef shared fill:#dcf5ef,stroke:#128574,color:#10493f
    class C shared
```

### 変更案の処理フロー

人が適用前に見られる差分は，Googleから照合に必要な情報を取得した後に作る．分岐の条件はBR-008〜BR-012にまとめた．〔コード: spsheet_write/engine.py，spsheet_write/cli.py〕

```mermaid
flowchart TB
    subgraph L1["利用者とAI"]
      Ask["対象と目的を指定"] --> Draft["変更案を保存"]
      Draft -->|"提案のみ"| Done["未適用で終了"]
    end
    subgraph L2["実行側"]
      Claim["重複を照合して予約"] --> Gate{"許可を判定"}
      Gate -->|"禁止"| Stop["適用せず終了"]
      Gate -->|"照合に進む"| Inspect["Googleから対象を読み，差分を作る"]
      Inspect --> Review{"確認が必要か"}
      Review -->|"不要"| Check["対象・許可を再照合"]
    end
    subgraph L3["利用者の確認画面"]
      Pick["変更を選び，差分を見る"] --> Accept{"適用するか"}
    end
    subgraph L4["Google Sheets と履歴"]
      Batch["変更を一括送信"] --> Result["結果を記録"]
    end
    Draft -->|"送信"| Claim
    Review -->|"必要"| Pick
    Accept -->|"見送り"| Stop
    Accept -->|"適用"| Check
    Check -->|"条件を満たす"| Batch
    Check -->|"不一致"| Stop
    classDef human fill:#fff3d6,stroke:#b86d13,color:#593708
    class Pick,Accept human
```

### 受信方式の通信

受信方式の構造取得では，受信側が引数を再検査し，共有する案件フォルダへ結果を書き込む．〔コード: spsheet_core/receiver.py，spsheet_auto/server.py，spsheet_get/execution.py〕

```mermaid
sequenceDiagram
    participant C as 送信コマンド
    participant R as 受信プロセス
    participant U as 利用者
    participant G as Google Sheets
    C->>R: 接続して乱数を送る
    R-->>C: 受信側の乱数と受信側を検証するコード
    C->>R: 検証用コード付きの取得依頼
    R->>R: 引数・実行環境・許可を検査
    opt 今回の確認が必要
        R->>U: 案件・対象・取得内容を表示
        U-->>R: 許可または見送り
    end
    alt 実行できる
        R->>G: 構造と数式を要求
        G-->>R: 対象データ
        R->>R: 保存して履歴を記録
        R-->>C: 終了コードと保存先
    else 禁止または見送り
        R-->>C: 終了コードと理由
    end
```

### 変更案の状態

次の図は変更案の履歴を表す．「適用前に停止」は送信前の照合や通信で処理を中止した状態である．「送信拒否」はGoogleが400・401・403・404・429で応答した状態で，一括更新が原子的なので未適用である．その他の4xx（408，409，499など）は結果未確認とする．同じ内容を再度送ったときの「受付済み」は既存の履歴を変更しない．〔コード: spsheet_write/engine.py，spsheet_core/google.py，tests/test_auto.py〕

```mermaid
stateDiagram-v2
    state "確認中・再確認中" as Pending
    state "禁止・見送り・変更なし・適用前に停止" as Closed
    state "送信中・結果未確認" as Sending
    state "送信拒否" as Rejected
    state "自動適用・確認して適用" as Applied
    state "結果未確認" as Unknown
    [*] --> Pending : 初回の予約・人の再確認
    Pending --> Closed : 送信せず終了
    Pending --> Sending : 送信直前の予約を確定
    Sending --> Applied : 成功を記録
    Sending --> Rejected : 400・401・403・404・429応答を記録
    Sending --> Unknown : 5xx・その他の4xx・通信断・送信後の例外を記録
    Applied --> [*]
    Closed --> [*]
    Rejected --> [*]
```

強制終了や記録失敗では直前の状態が残り得る．「送信中・結果未確認」は成功を保証しない．中断で残った「確認中・再確認中」は送信前の状態であり，実行ロックの取得後に人が再確認できる．再確認できるのは，履歴が禁止・見送り・適用前に停止・送信拒否・確認中・再確認中だけの案である．〔コード: spsheet_write/engine.py〕


## 5. ファイル・コンポーネント一覧
<!-- section: files -->

[解析設定](../../spec-settings.yaml)に従い，4パッケージ，テスト，共通設定，AI向けの設定と手順を対象とする．

| 実装 | 主なファイルと役割 |
| --- | --- |
| [共通処理](../../packages/spsheet-core/src/spsheet_core/) | `access.py` 許可・排他・履歴，`google.py` 認証・通信，`receiver.py` 転送，`guard.py` ツール操作の検査，`protection.py` Gitとの照合，`projects.py` 案件，`permissions.py` 許可設定，`access_scopes.py` タブと範囲，`review_style.py` 画面部品 |
| [取得](../../packages/spsheet-read/src/spsheet_get/) | `cli.py` コマンド選択，`request.py` 依頼，`execution.py` 取得の制御，`structure.py` 抽出，`formula.py` 数式解析，`compact.py` 出力の集約，`progress.py` 進捗，`review_cells.py` 確認画面，`cell_selection.py` 選択と仮名化，`cell_grid.py` 表描画，`cell_exports.py` 保存と共有記録，`redact.py` 構造の限定開示・仮名化，`gas.py` GASの共有・照合，`gas_redact.py` ソースの隠蔽と字句対応，`review_output.py` 共有前の確認，`show.py` 表示，`check.py` 検査 |
| [変更](../../packages/spsheet-write/src/spsheet_write/) | `cli.py` 提案・差分確認・適用，`plan.py` ピボットテーブル，`changes.py` 変更案の検査と一括更新への変換，`engine.py` 予約・判定・記録，`gui.py` 今後の許可 |
| [管理・受信](../../packages/spsheet-auto/src/spsheet_auto/) | `cli.py` 管理画面と起動処理，`server.py` 通信と依頼の振り分け，`diagnostics.py` 環境診断 |
| [回帰テスト](../../tests/) | コマンド，権限，画面，別プロセス通信，構造抽出，提案と適用を合成データで検査 |

各行のリンク先が定義元である．〔コード: packages/，tests/〕フックの設定は「外部との参照関係」，ルートの設定は「ビルド・デプロイ構成」に示す．

## 6. サブシステム間インターフェース
<!-- section: interfaces -->

spsheetは，依頼がどちらの方式で届いても同じ取得処理と変更処理を使う．〔コード: spsheet_get/request.py，spsheet_auto/server.py，spsheet_write/cli.py〕

| 入口 | 受け渡す内容 | 実行先 |
| --- | --- | --- |
| `spsheet-read request` | 種類 `structure / header / cells / gas` と引数列．転送時は `read, args` | `execution.read_request` で検査し，`access.run` から `execution.execute`．`gas` は確認画面で人が確定した処理済みソースだけを `sources/` に保存 |
| `spsheet-write plan` | ピボットの項目または `--changes` の下書き．送信指定がなければ新規保存で終了 | `Plan`，`ChangePlan`，GASの変更は `GasPlan`（共有一覧のSHA-256を記録） |
| `plan --send`，`plan --send-for-review`，`apply` | 転送時は `write` に提案本体，`review` に確認の強制有無，`project` に案件名または空値 | `parse_plan` で復元し，`execute_local` から `engine.process` |
| `spsheet-write retry` | 人が保存済みの案を指定．受信方式では受信側の端末で実行し，転送しない．受信側も `retry` を含む依頼を拒否する | `claim_retry` で履歴を確認し，許可と差分を再検査 |
| `spsheet-auto check`，`check-receiver` | 前者はローカル診断，後者は `health` のみを送信 | 環境検査または認証付きの応答確認．Google接続なし |
| `spsheet-auto manage` | 実行ユーザーの許可と実行履歴と未解決試行 | `access.run(manage=True)` が実行ロックを取らずに管理画面を開く |

### 受信方式の通信仕様

同じ端末の `127.0.0.1` と自動割当ポートを使う．起動時に生成した32バイトの秘密とポートを `.spsheet-receiver/session.json` に置き，通常の終了時に削除する．双方の乱数とHMAC-SHA256で受信側，依頼，応答を検証する．通信内容は暗号化しない．JSON部分はUTF-8で末尾の改行を含めて最大4,000,000バイト．応答は終了コードと利用者向けメッセージの組で，プロセスの出力全体は転送しない．〔コード: spsheet_core/receiver.py，spsheet_auto/server.py〕

### 実行結果の読み方

次はオンライン依頼の終了コードである．個々のオフラインコマンドは[リファレンス](../user/reference.md)を参照．〔コード: spsheet_core/access.py，spsheet_core/receiver.py，spsheet_get/execution.py，spsheet_write/cli.py〕

| コード | 意味 | 次の判断 |
| --- | --- | --- |
| 0 | 取得成功，自動適用，確認して適用，または変更なし | メッセージで結果を区別する |
| 1 | 禁止，見送り，受付済み，送信拒否，実行失敗，転送前の接続失敗など | 理由を確認する．受付済みはBR-010，送信拒否はBR-013を参照 |
| 2 | コマンド引数や入力形式の不備 | 対象，案件名，範囲，提案形式を点検する |
| 3 | 送信後の応答不明，書き込み結果不明，取得成功後の履歴記録失敗など | BR-013に従い保存先・履歴・反映先を照合する |
| 4 | 別の依頼が実行ロックを保持しており今回は未実行 | 先の依頼の結果を確認する |

### 人が直接使う入口

`spsheet-read structure` と `review-cells` は人が直接取得するための入口で，送信端末では使えない．`show`，`check`，`review-output` は保存済みの出力を扱う．`spsheet-write review` は提案をオフラインで確認し，`apply` は手動適用のために実行側へ渡す．〔コード: spsheet_get/cli.py，spsheet_write/cli.py〕

`show` は既定構造出力の概要または一つのシートを表示する．大きな数式一覧は `--search`，`--offset`，`--limit` で最大100グループずつ取得できる．次ページの `--cursor` は文書内容，シート，検索条件に結び付き，内容が変わると拒否する．ページ指定を使わない既存の全件表示は維持する．

## 7. 外部との参照関係
<!-- section: relations -->

spsheetの業務データの接続先はGoogle Sheetsで，AI実行環境からの入口はコマンドと実行前フックである．図の矢印は呼び出す向きを示す．〔コード: spsheet_core/google.py，spsheet_core/protection.py，各フック設定〕

```mermaid
flowchart LR
    A["Codex"] --> S["spsheet"]
    B["Claude Code"] --> S
    C["Antigravity"] --> S
    S -->|"取得・一括変更"| G["Google Sheets"]
    S -->|"保護対象の照合"| V["Git"]
```

| 向き | 相手 | 境界と根拠 |
| --- | --- | --- |
| 参照 | Google Sheets | サービスアカウントとgspreadを使い，メタデータやセルを取得し，変更を一括送信する．〔コード: spsheet_core/google.py，spsheet_write/cli.py〕 |
| 参照 | Git | `diff` と `ls-files` で保護対象を照合する．〔コード: spsheet_core/protection.py〕 |
| 被参照 | Codex | `PreToolUse` から共通フックを起動する設定．〔コード: .codex/hooks.json〕 |
| 被参照 | Claude Code | 共通フックと，鍵・許可データ・共有データ・エージェント設定のファイル操作の拒否規則を併用．コマンドの判定はフックだけが行う．〔コード: .claude/settings.json，CLAUDE.md〕 |
| 被参照 | Antigravity | `--agy` 付きで共通フックを起動し，専用の応答形式を使う．〔コード: .agents/hooks.json，spsheet_core/guard.py〕 |

調査範囲は同じリポジトリの対象74件とREADME，利用者・実行AI・開発者向け資料．下位スコープなし．収集時に除外される `.agents`，`.claude`，`.codex` はGit管理下の7件を別途照合した．外部での利用実績，別リポジトリ，実案件，認証情報，実シートは調査していない．上表の被参照は配布設定による接続点を数えたもので，稼働実績を示さない．〔資料: 2026-12-14の解析対象一覧と[導入手順](../user/agent-installation.md)〕

## 8. ファイル相関表
<!-- section: file-correlation -->

spsheetは，案件を共有するためのファイルと実行ユーザーに属する記録を別に保存する．〔コード: spsheet_core/projects.py，spsheet_core/access.py，spsheet_write/engine.py〕

| 保存先 | 作成・更新 | 読み手と用途 |
| --- | --- | --- |
| `projects/<案件>/PROJECT.md`，`notes/` | 案件コマンド，利用者，AI | 案件の目的とメモ．指示や承認として扱わない |
| `data/` | 構造取得 | AIや利用者が数式，タブID，依存関係を調べる |
| `shared/` | 人が共有を確定したセル，許可済み見出し | `request structure --reviewed-cells` で同じ案件・対象の共有記録と照合して結合 |
| `sources/<仮名>/gas/` | 人がGASの共有を確定 | AIは `request gas --verify` で照合してからGASの処理を調べる．仮名は限定開示の構造と共通．原本は実行側の `~/.spsheet-auto/sources/` に人が置く |
| `reviewed/` | 人の直接保存，旧版の結果 | 人専用．自動移行しない |
| `~/.spsheet-auto/private/` | 依頼画面の「保存のみ」 | 実行ユーザーの個人用ファイル |
| `~/.spsheet-auto/releases.sqlite` | 共有時に実行側が記録 | セル共有とGAS一覧の照合，GAS原本のハッシュ，案件鍵，構造取得時の仮名索引 |
| `changes/` | 下書き作成，`plan` | 送信，オフライン確認，人による手動適用 |
| `~/.spsheet-auto/history.sqlite` | 管理画面と実行側 | `rules / headers / appends / disclosures` は許可と範囲，`settings` は一時停止，`managed` は作成タブ，`jobs / reservations / retry_attempts` は履歴と重複防止 |
| `~/.spsheet-auto/execution.lock` | 実行側 | オンライン依頼を直列化するSQLiteの排他ロック |
| `.spsheet-receiver/` | 受信側 | 起動の重複防止と通信先の共有．依頼内容は蓄積しない |

案件内のパスと許可情報の関係を示す．同じ案件に複数の対象を置ける．〔コード: spsheet_core/projects.py，spsheet_get/execution.py，spsheet_write/changes.py〕

```mermaid
flowchart LR
    S["構造取得"] --> D["構造・数式"]
    C["セルの選択と共有"] --> V["共有した値"]
    C -->|"保存のみ"| Private["個人用フォルダ"]
    V -->|"共有記録と対象IDを照合して結合"| S
    D -->|"タブID・名前"| P["変更案"]
    P --> E["変更の適用"]
    E --> L[("実行履歴・予約")]
    R[("ファイル別の許可")] --> S
    R --> E
```

## 9. モジュール詳細
<!-- section: module-detail -->

spsheetの処理を変更するときは，各入口と次の判定箇所を合わせて確認する．

- **共通処理**　`guard.inspect_event` はツール入力を解析し，既知のコマンドの引数を入力元・出力先・通信先・データに分けて判定する．Pythonではパスの生成とファイルの読み書きを区別する．[判定範囲](../developer/hooks.md#操作と引数の対応)外の動的な呼び出しは追跡しない．`protection.warning` は開発設定と保護対象の差分を検査する．`access.run` は実行ユーザーの保存領域を開く．検査に通ったことだけではフックの実発火を確認できない．〔コード: spsheet_core/guard.py，spsheet_core/guard_syntax.py，spsheet_core/protection.py，spsheet_core/access.py〕
- **取得**　`structure.extract` は数式の相対参照をそろえ，エラー種別や設定をまとめる．集約・依存抽出・限定開示はLarkによる共通の数式解析結果を使う．`redact.limited` は名称・文字列・条件値を伏せ，未解析の数式は全文を伏せる．詳細開示や直接取得では入力規則の説明文を既定で伏せるが，数式内の文字列，条件値，シート名，参照先IDは残り得る．共有済みセルの結合は保存済みの値を使う．`check` は形式の検査であり，機密情報の有無を保証しない．〔コード: spsheet_get/structure.py，spsheet_get/formula.py，spsheet_get/check.py〕
- **変更**　`Plan` はピボット用の新規タブ，`ChangePlan` は複数の変更を表す．`compile_changes` がリクエストを作り，`approval_groups` が一緒に選ぶ変更をまとめる．対象の再照合と送信は `apply_once` に集約する．[変更案の書式](../operator/write.md)を参照．`GasPlan` はGASの共有済みソースへの置換を表し，Googleに接続せず実行者専用の候補に出力する（[設計](../developer/gas.md)）．〔コード: spsheet_write/plan.py，spsheet_write/changes.py，spsheet_write/cli.py，spsheet_write/gas.py〕
- **管理・受信**　`dashboard` は履歴と許可を扱う．`server.dispatch` は取得か変更かを識別して検査し直し，許可設定を送信元から受け取らない．〔コード: spsheet_auto/cli.py，spsheet_auto/server.py〕

## 10. 画面仕様
<!-- section: screens -->

spsheetの確認画面は，セルを保存する操作と共有する操作，変更を選ぶ操作と適用する操作を分ける．〔コード: spsheet_get/review_cells.py，spsheet_write/cli.py，spsheet_write/gui.py，spsheet_auto/cli.py〕

次の図はAIからの依頼で人が操作する主な画面を示す．

```mermaid
flowchart TB
    subgraph Cells["通常セルの共有"]
      Open["対象を自動読み込み"] --> Sel["セルを選ぶ（A1入力・全選択・提案採用可）"]
      Sel --> Preview["共有内容を確認（検索・フィルタ付）"]
      Preview -->|"選び直す"| Sel
      Preview -->|"保存のみ"| Private["個人用フォルダに保存して終了"]
      Preview --> Share["この内容をAIに共有"]
      Share -->|"確定"| Check["許可と対象を再確認"]
      Check -->|"許可"| Notify["共有用に保存しファイル名と件数を通知"]
      Check -->|"禁止"| Stop["保存せず終了"]
    end
    subgraph Write["変更の確認"]
      Pick["適用する変更を選択"] --> Diff["変更内容の確認"]
      Diff -->|"選択に戻る"| Pick
      Diff -->|"確認して適用"| Submit["適用中"]
      Submit --> Result["結果を確認"]
      Diff --> Defer["今回は見送る"]
    end
```

構造取得の確認には案件・ファイル名・IDが表示され，管理上の開示上限と今回の取得レベル（限定／詳細）および今後の自動取得設定を区別して選べる．管理画面は「権限と開示の管理」を主画面，「実行履歴」を独立タブとし，任意の対象ファイル登録，ファイル名表示，タブ名の自動取得による範囲設定，開示上限・自動既定の編集，自動実行の一時停止・再開を行える．GAS確認画面では配置フォルダの変更を自動検知し，伏せ字の色分けプレビューと開示レベルの切替を行える．ピボット用の提案は「確認してタブを追加」で確定する．〔コード: spsheet_get/execution.py，spsheet_get/gas.py，spsheet_write/cli.py，spsheet_auto/cli.py〕


## 11. 業務ルールと権限
<!-- section: business-rules -->

spsheetでは，利用者がAIに依頼した範囲と，実行時に保存済みの許可で認められる範囲を別々に判定する．人が確認画面で判断することは，独立した職位を意味しない．〔ヒアリング〕〔資料: .agents/skills/spsheet/SKILL.md，2026-12-14〕

### 判定条件

「手順」はAIが守る運用上の制限，「フック」はツール呼び出し時の検査，「実行」はコマンド内の判定を表す．判定箇所の右に定義元を示す．

| ID | 対象・条件 | 実装上の境界と条件を満たさない場合 | 判定箇所・出所 |
| --- | --- | --- | --- |
| BR-001 | AIは委任された案件と操作だけを扱う | 取得は `request`，変更は `plan`．提案だけなら送信しない．確認付きは `--send-for-review`，自動適用まで任された場合だけ `--send`．案件の記述を承認に使わない | 手順〔資料: AGENTS.md，.agents/skills/spsheet/SKILL.md，2026-12-14〕 |
| BR-002 | 通常利用では保護を有効にする | フックが拒否した操作と依存作業は停止．実行側では開発設定，保護対象の未コミット差分，照合不能時にオンライン依頼・管理・受信開始を拒否．人の直接取得は依頼の許可・排他を通らない | フック・実行 `inspect_event / warning`〔コード: spsheet_core/guard.py，spsheet_core/protection.py，spsheet_get/cli.py〕 |
| BR-003 | 受信方式を選んだ端末では直接接続しない | `SPSHEET_RECEIVER` 未設定で直接，文字列 `1` で転送，その他は失敗．停止中も直接接続に切り替えない．送信端末では管理画面，受信開始，人の直接取得も拒否 | 実行 `submit / require_local`〔コード: spsheet_core/receiver.py，spsheet_core/google.py，spsheet_auto/cli.py〕 |
| BR-004 | 許可はファイルIDと操作に対して有効 | 案件をまたいで適用．禁止を優先し，未設定・一時停止・期限切れは確認．期限は設定時のUNIX秒に1・7・30日分を加算し，1日を86,400秒とする．現在時刻が期限以上なら失効，0は無期限．表示は端末の現地時刻 | 実行 `Store.mode`・画面 `expiry`〔コード: spsheet_core/access.py，spsheet_core/permissions.py〕 |
| BR-005 | 構造取得は依頼した1ファイルに限る | 通常セルの値・計算結果は既定で含めない．構造の開示は既定で「限定」．参照先追跡や任意の出力先は依頼では拒否．別の参照先は個別に依頼．共有済みセルは同じ対象の保存分だけ結合 | 実行 `read_request / fetch_structure`〔コード: spsheet_get/execution.py，spsheet_get/structure.py〕 |
| BR-006 | 見出しの自動取得は登録範囲内だけ | 各範囲は1行．タブID・行が一致し，登録開始列≦先頭列≦末尾列≦登録終了列．行列は1から数える．複数行指定は入力エラー，有効な範囲でも一つが登録外なら全体を確認．同一座標の値の変化は検知しない | 実行 `allows_header / _perform`〔コード: spsheet_core/access.py，spsheet_get/execution.py〕 |
| BR-007 | 任意セルの共有は毎回人が決める | 提案は12範囲まで，各200セル以下，理由600文字以下．上限超過は拒否．人が選んで必要に応じて仮名化し，共有を確定してから案件に保存．保存のみでは値も保存先も通知しない | 画面・実行 `suggestion_from_args / _review_cells`〔コード: spsheet_get/review_cells.py，spsheet_get/execution.py〕 |
| BR-008 | 変更案は含まれる全操作で判定 | 一つでも禁止なら全体を拒否．`edit / delete` は毎回確認．既存タブへの追記は対象タブIDがすべて登録済みの場合だけ自動許可の候補．管理対象は作成記録のタブIDと名前を照合し，削除・改名時は登録を外す | 実行 `classify / decide / sent`〔コード: spsheet_write/engine.py〕 |
| BR-009 | 変更の適用前に必要な確認を省かない | `apply` と確認付き送信では適用前に人が確認．通常送信でも手動判定の操作，数式，リッチテキスト，上書きがあれば確認．削除・行列除去・名前解除・入力値の消去は破壊的変更．変更対象がなければ送信しない | 実行 `process / destructive`〔コード: spsheet_write/engine.py，spsheet_write/changes.py〕 |
| BR-010 | 同じ変更を再適用しない | 目的文・グループ名などを除いた提案のSHA-256を判定前に予約．禁止や見送りでも予約が残る．人による再確認は元の予約を維持し別の試行として記録する．部分適用では選択内容も予約．重複なら「受付済み」．前回の成否は履歴と対象で確認 | 実行 `fingerprint / claim / claim_retry / start_send`〔コード: spsheet_write/engine.py〕 |
| BR-011 | 送信直前に対象と許可を再検査 | 照合対象の差分変化，禁止への変更，自動適用での許可失効時は停止．送信前に「送信中・結果未確認」を記録．送信後の許可取消は実行済みの変更を戻さない | 実行 `apply_once / start_send`〔コード: spsheet_write/cli.py，spsheet_write/engine.py〕 |
| BR-012 | 同じ実行ユーザーではオンライン依頼を1件ずつ処理 | 実行ロックが競合した場合は未実行．管理画面は実行中にも設定変更可．別OSユーザー間では許可・排他・予約を共有しない | 実行 `exclusive / run`〔コード: spsheet_core/access.py〕 |
| BR-013 | 成否不明の変更は再送しない | 接続・認証時の通信待ちは各5秒，送信後の応答待ちは3,600秒．送信後の切断で受信側の処理は取り消されない．人が履歴と反映先を照合する．5xx応答も結果不明とする．400・401・403・404・429応答は未適用の「送信拒否」とし，その他の4xxは結果不明とする．見送り・禁止・適用前停止・送信拒否・中断だけが記録された案は人が `retry` で再確認できる．受信方式では受信側で実行する．禁止中は適用不可 | 実行・手順〔コード: spsheet_core/receiver.py，spsheet_write/engine.py〕〔資料: docs/user/auto.md，2026-12-14〕 |
| BR-014 | 案件の保存先を限定する | 新規案件名は1〜100文字で禁止文字・予約名を検査．案件内のJSON名にディレクトリを指定できない．既存の同名結果は上書きしない | 実行 `project_name / json_path / save`〔コード: spsheet_core/projects.py，spsheet_get/structure.py，spsheet_write/changes.py〕 |
| BR-015 | GASソースの共有は毎回人が決める | 原本は実行側の配置フォルダだけに置く．認証情報は開示レベルにかかわらず伏せ，限定開示では文字列・コメントも伏せる．構文を解析できないファイルは共有しない．確認画面で確定した内容だけを `sources/` に置き換える．禁止は管理画面で設定できる | 画面・実行 `gas.review / gas_redact.process`〔コード: spsheet_get/gas.py，spsheet_get/gas_redact.py〕 |
| BR-016 | GASの変更は毎回人が決める | AIは共有済みソースへの置換だけを提案する．実行側は共有記録・原本・隠蔽し直した結果の一致を確かめ，字句の対応で原本に写像する．伏せた字句の一部だけを変える変更と，再共有で伏せた値の全部または一部が見える選択は拒否する．選択した最終合成差分を確認して非公開の候補を出力する．原本への取り込みと公開は別操作である．禁止は管理画面で設定できる | 実行 `spsheet_write.gas.process`〔コード: spsheet_write/gas.py〕 |

### 権限マトリクス

列は操作する主体を表す．利用者は同じ人が依頼と確認を兼ねられる．〔資料: AGENTS.md，docs/user/auto.md，2026-12-14〕

| 操作 | 利用者 | AI | 条件・根拠 |
| --- | --- | --- | --- |
| 案件の選択，構造の取得依頼 | ○ | 条件付き | BR-001，BR-005，BR-014 |
| 見出し・セルの範囲を提案 | ○ | 条件付き | BR-006，BR-007 |
| 通常セルの選択・共有の確定 | ○ | × | BR-007 |
| 提案の保存・送信 | ○ | 条件付き | BR-001，BR-008，BR-009 |
| 手動適用・確認画面の操作 | ○ | × | BR-001，BR-009 |
| 鍵の設定・受信の開始・許可管理 | ○ | × | BR-002，BR-003，BR-004 |
| 成否不明のまま再送 | × | × | BR-013 |

## 12. ビルド・デプロイ構成
<!-- section: build-deploy -->

spsheetはPython 3.14以上のuvワークスペースで動く．リポジトリのルートで `uv sync --locked` を実行する．画面の表示にはTkとデスクトップ環境が必要．フックやスキルはリポジトリ単位で配布する．〔コード: pyproject.toml，uv.lock，.python-version〕〔資料: docs/developer/README.md，2026-12-14〕

- [開発者ガイド](../developer/README.md)の全体テストは，合成データと一時ホームで行う．`tests/test_receiver.py` は別プロセス，`tests/test_on_demand.py` は直接実行，`tests/test_guard.py` はツール入力を検査する．実際のAI環境での発火は[動作確認手順](../user/agent-installation.md#hooks)で別途確認する．〔コード: tests/test_receiver.py，tests/test_on_demand.py，tests/test_guard.py〕
- 既存環境の更新は[変更履歴と移行手順](../../CHANGELOG.md#旧版からの移行)に従う．履歴の初期化と移行は同じトランザクションで処理する．〔コード: spsheet_core/access.py〕

## 13. 設定・環境変数
<!-- section: config -->

spsheetの実行方式と鍵の選択は独立している．鍵の設定はGoogleへ接続する側で行う．〔コード: spsheet_core/google.py，spsheet_core/receiver.py〕

| 項目 | 意味 | 根拠 |
| --- | --- | --- |
| `SPSHEET_RECEIVER` | 送信側の方式を選ぶ．受信側では未設定にする | BR-003 |
| `SPSHEET_WRITE_KEY` | 未設定なら読み取りと同じ既定鍵を使う．指定する場合は別鍵の絶対パス．空文字・相対パス・読込失敗で既定鍵に戻さない | 〔コード: spsheet_core/google.py〕 |
| `SPSHEET_GUARD_DEV` | `1` は開発用．通常利用の端末には設定しない | BR-002 |
| Google通信 | 接続10秒，応答待ち200秒．取得用クライアントの429・500・502は最大5回再試行．書き込み用には同じ再試行処理を使わない | 〔コード: spsheet_core/google.py〕 |

フックは対象のツール操作を検査する．同じOSユーザーの任意コードから鍵を隔離するには不十分である．別ユーザーで運用する場合は，AI側に鍵の読み取りや受信側のコード・環境の変更を許さず，案件と通信に必要なアクセスだけを与える．[権限の設定](../developer/on-demand.md#任意の受信方式)を参照．〔資料: docs/developer/on-demand.md，2026-12-14〕

## 14. 要確認・課題一覧
<!-- section: issues -->

spsheetの実装と同梱資料から確定できない運用上の事項を示す．いずれも【要確認】であり，組織の規則としては未確定である．〔資料: AGENTS.md，docs/user/auto.md，2026-12-14〕

| ID | 種別 | 該当する節 | 内容 | 確認先 |
| --- | --- | --- | --- | --- |
| Q-001 | 要確認 | 目的・用途 | 利用部署，主管部署，他システムでの利用の有無 | 導入先 |
| Q-002 | 要確認 | 実行結果の読み方 | 業務上の重要度，復旧の優先度，障害時の連絡先 | 導入先 |
| Q-003 | 要確認 | ファイル相関表 | 案件データの機密区分，保存期間，削除・共有の基準 | データ管理者 |

### 既知の制約と未実施の検証

0.1.1の制約と，導入先で確認する事項を示す．回帰試験には合成データとモックを使っている．

| 区分 | 内容 | 対応 |
| --- | --- | --- |
| 保護の範囲 | [実行前フック](../developer/hooks.md)はイベントのパス，パッチの追加行，Bash・PowerShell・Pythonの構文から操作ごとに判定する．通常はフックや本体の変更と直接接続モジュールの利用を制限し，開発時は保守を許す．両モードで鍵・非公開データの直接操作と人専用コマンドを制限する．任意コード実行や後から実行するファイルの内容までは保証しない | 鍵を隔離する場合は[実行ユーザーを分ける](../user/auto.md#実行ユーザーを分ける) |
| 実環境での確認 | Windows開発モードでの[ハーネス別の確認範囲](../developer/hooks.md#windows開発モードでの実機確認)を記録した．通常モードの発火，Google Sheets APIへの実際の取得と書き込み，別OSユーザーでの受信方式の権限は未確認 | 導入時に[フックの動作確認](../user/agent-installation.md#hooks)を行い，試験用のスプレッドシートで取得と適用を確かめる |
| 人の操作の待機 | ハーネスの時間制限でコマンドが打ち切られると，確認画面も閉じることがある．CodexとAntigravityの待機方法は公式資料で確認できていない | [待ち方](../../.agents/skills/spsheet/SKILL.md#人の操作を待つコマンドの実行)に従う．打ち切られた場合は結果未確認として扱う |
| 書き込み結果の分類 | 「送信拒否」（未適用）は400・401・403・404・429に限る．この分類は，batchUpdateが検証に失敗すると何も適用しないという公開仕様と，Googleのエラーコードの定義に基づく | 他の応答は結果未確認として，人が履歴と対象を照合する |
| 案件の識別 | 仮名の鍵と共有記録は，実行ユーザーと案件フォルダの絶対パスに結び付く．リポジトリを移動すると仮名が変わり，共有済みのセルとGASを照合できなくなる | 移動後は構造を取得し直し，セルとGASを再共有する |
| GASの変更 | 共有後に構造を取得し直してタブ名や名前付き範囲の仮名が変わると，変更案は適用前に停止する | 再共有し，最新の共有から変更案を作り直す |
| 開示の検査 | 限定開示とGASの隠蔽，`check`・`review-output` は，機密情報が残っていないことを保証しない．数式解析は全構文を網羅しない | 共有前に人が内容を確認する |

## 15. 変更履歴
<!-- section: changelog -->

spsheetの仕様書の改訂を記録する．製品の変更は[変更履歴](../../CHANGELOG.md)を参照．

| 日付 | リリース | 変更票 | 主な変更 |
| --- | --- | --- | --- |
| 2026-12-14 | 未リリース | なし | 初版．直接実行と任意の受信方式，鍵の分離，取得・共有・変更の判定と障害時の扱いを整理．〔資料: 同日の解析対象一覧〕 |
| 2026-12-14 | 未リリース | なし | 個人用保存と確定共有の分離，開示上限，タブと範囲の選択，再確認，診断と接続確認を反映．〔資料: [変更履歴](../../CHANGELOG.md)〕 |
| 2026-12-15 | 0.1.0 | なし | GASの変更支援，モジュール実行のフック判定，送信前障害と4xx応答の分類を反映し，既知の制約と未実施の検証を整理．〔資料: [変更履歴](../../CHANGELOG.md)〕 |
| 2026-12-15 | 0.1.1 | なし | 実行前フックの構文解析と，コマンドごとの引数・操作対象の判定を反映．〔資料: [変更履歴](../../CHANGELOG.md)〕 |
