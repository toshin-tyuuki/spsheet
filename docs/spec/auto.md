---
generated_by: system-spec-writer
system_id: spsheet
doc_type: spec
profile: system
mode: analysis
status: draft
created: 2026-12-17
updated: 2026-12-21
settings: ../../spec-settings.yaml
unit: auto
---

# spsheet / auto — 受信プロトコル，管理，診断

[本編](SPEC.md)の「モジュール詳細」の分冊．出所の短縮パスは「ファイル・コンポーネント一覧」，BR番号は「業務ルールと権限」を参照する．

## 1. プロセスの役割
<!-- section: auto-entry -->

spsheet の `spsheet-auto` は人が用途別に起動する．管理画面と受信プロセスはそれぞれ独立して起動・終了できる．Windowsでは `spsheet管理画面.cmd` からも管理画面を起動できる．〔コード: auto/cli.py の main，auto/server.py，tests/test_manage.py〕

| コマンド | 実行する処理 | 結果の読み方 |
|---|---|---|
| `manage` | `access.run(dashboard, manage=True)` で管理画面を開く | 許可と履歴を管理し，仮名生成情報の移出入，却下の解除，結果不明の書き込みの照合，動作環境の確認，診断情報のコピーができる．送信側では開始しない |
| `start` | `listen` で接続を待ち受け，接続ごとに `serve_one` を呼ぶ | 一度に1接続を処理．処理中に停止した場合は照合が必要 |
| `check` | 作業場所，Python，パッケージ，Tk，保護状態を検査 | ローカル環境の検査．Googleの接続成功は判定しない |
| `check-receiver` | 受信側への疎通を検査 | 業務依頼の適用結果は判定しない |
| `inventory` | 人のGoogleログインでDriveを列挙し，非公開フォルダへ保存する．オプション省略時は対話的に案内する | セル値とGASのソースは取得しない．実行中・完了時は件数だけを表示する |
| `inventory-results` | 保存した棚卸し結果の一覧・要約・検索を表示する | 結果の形式は変えず，読み取りだけを行う．非公開フォルダ内の結果だけを対象とする |

管理画面の補助機能はいずれも自動送信や自動確定を行わない．〔コード: auto/cli.py の run_local_environment_checks・dashboard，auto/dashboard_data.py の diagnostic_text・compare_unresolved_write，auto/diagnostics.py，core/receiver.py，auto/server.py〕

- **仮名の共有**: `cell_exports.export_project_pseudonyms` / `import_project_pseudonyms` で案件の仮名生成情報を書き出すか，16MB上限付きで取り込む．書き出しは `save_project_pseudonyms` がデータを生成してから `projects.write_new(..., mode=0o600)` で同名ファイルを上書きせずに公開する．同じ鍵で対応が矛盾しなければ再度取り込める．
- **結果不明の書き込みの照合**: `prepare_unresolved_write` は画面側で試行が `UNKNOWN` / `DISPATCHING` の `sheets_write` であること，提案参照とスプレッドシートIDが一致すること，予約済みの送信対象操作が1通りに特定できることを検証する（Google接続は開かない）．検証済みの選択を引き継いだ `compare_prepared_write` を `ThreadWorker` で実行し，提案の値・数式をシートの現在値と比較する．照合中は対象ボタンを無効化して状態欄に照合中であることを表示し，二重に開始させない．一致だけで適用済みと判定せず，再送もしない．人が変更履歴を確認してから適用の有無を答えた場合だけ，`access.exclusive` 下の `store.resolve_write` で原子的に記録する．`compare_unresolved_write` は準備と比較を続けて呼ぶ入口である．
- **復旧と却下解除**: 見送った試行や未適用を確認した試行などから，人が `expected_ref` を伴って `spsheet-write retry` を起動できる（`retry_offered`）．`manage_vetoes` は履歴タブで未選択時に許可タブの選択へフォールバックせず，対象名とIDを表示・確認して `access.exclusive` 下で `restore_veto` を呼ぶ（変更案は送信しない）．`open_selected_sheet` は独立型スクリプトのキーを除外する．
- **診断と動作環境**: `diagnostic_text` は版とOSを出力し，試行を選んだ場合は試行ID，操作，状態，段階，理由，`effect`，`resolution` を加える．シートIDや本文は含めない．`diagnostics.checks` は `try/finally` でTkウィンドウを破棄し，`run_local_environment_checks` は既存のTkルートを流用して実行する．鍵・設定・履歴・実シート接続は検査しない．
- **一覧と画面配置**: ファイル名の取得が終わったときは履歴行を作り直さず，`history_title_updates` で名前列だけを更新する．読み込み済みの履歴ページと選択は保つ．一覧と許可の要約は `management_reads.overview` から表示用に作り，保存時の版比較には使わない．ブック一覧は構造の取得が禁止・確認・自動（伏せる／含める）のどれかで示す．許可管理画面の左右ペインは `uniform="cols"`（比率2:3）で配分し，幅960未満では上下に折り返す．右上のボタンは「IDをコピー」に短縮し，初期幅1120で一覧の「許可/禁止」列と各ボタンが欠けずに読めるようにする．
- **履歴の件数と検索**: 一覧には件数を載せず，詳細では種類ごとに件数を示す（Sheets変更とピボット作成は内部操作数，GAS候補はGASの変更数，選択件数を記録しない種類は件数を示さない）．承認が記録される前の予約で選択0件・未選択N件の記録は「提案 N件・承認記録なし」と読み，人がN件を外した意味にはしない．結果の絞り込み（すべて／取得・適用／見送り・禁止・停止／結果不明）は検索欄の下の段に常時表示のセグメント切替ボタン（`review_style.segmented_choice`）として配置する．絞り込みの「結果不明」は結果不明の状態だけを示し，見送り・禁止・停止（送信拒否・適用前の停止・見送り・却下）とは分ける．検索は，完全な生成ID（依頼番号 `R-`＋32桁，履歴ID `att-`＋32桁，64桁の提案参照）だけを最後まで入力したときに大文字・小文字を区別せず完全一致とし，途中の文字列は通常の部分一致検索にする．一覧は101件取得し100件を表示し，101件目で続きの有無を決める．タイトルと却下理由の文脈はページの読み直しで使い回し，行ごとには引かない．

## 2. 転送プロトコル
<!-- section: auto-wire -->

spsheet の[送信側](../../packages/spsheet-core/src/spsheet_core/receiver.py)と[受信側](../../packages/spsheet-auto/src/spsheet_auto/server.py)は同じ結果スキーマを使う．BR-020，BR-021 を参照する．〔コード: core/receiver.py，auto/server.py〕

送信側は受信側の対応スキーマを問い合わせ，互換性を確認してから別の接続で依頼を送る．〔コード: core/receiver.py:48,95,101，auto/server.py:21,82〕

```mermaid
sequenceDiagram
    participant C as 送信側
    participant R as 受信側
    participant E as 実行関数
    C->>R: 認証して対応スキーマを照会
    R-->>C: 対応スキーマ
    alt 互換性あり
        C->>R: 新規接続とチャレンジ
        R-->>C: 乱数と認証コード
        C->>R: 認証コードと依頼JSON
        R->>R: 検証と引数の再解析
        R->>E: 読み取りまたは変更
        E-->>R: 処理結果
        R-->>C: 認証コードと応答
        C->>C: 結果形式と依頼参照を照合
    else 版が不一致
        C->>C: 本依頼を送らず終了
    end
```

- `listen` はループバックアドレスでOSが割り当てたポートを使う．受信プロセスの多重起動を防ぐロックを取得し，セッション情報をランダム名の一時ファイルへ `"xb"`（排他作成）で `0o600` を指定して書いてから `replace` でセッション名へ置き換えて公開する．待受けの開始に失敗した場合も含め，終了時には一時ファイルとセッション情報の削除を試みる．このロックは個々の依頼で使う実行ロックとは別である．〔コード: auto/server.py の listen，core/access.py:707〕
- `encode` は無限大とNaNを拒否する．`receive` は改行を含めて4,000,000バイト以内の1行を読む．送信側も上限超過時は接続前に `not_sent`（終了コード1）で停止する．チャレンジと乱数は各32バイト．HMAC-SHA256の入力にはサーバー確認，依頼，結果を区別する接頭辞を使う．〔コード: core/receiver.py:23-70,120-121，auto/server.py:82〕
- `dispatch` は疎通・版照会と業務依頼を分離し，`type(text) is not bool` と非空時の `feedback.validate` を検査する．読み取りは `execution.read_request`，書き込みは案件名・確認フラグの検査と `changes.plan_from_obj` を経由する．再確認と追記の再入力は転送経路に載せない．実行関数が結果を確定（`finish`）した後に例外・`SystemExit`・`KeyboardInterrupt` を出しても確定済みの結果を返し，例外と `KeyboardInterrupt` は `stage="execute"` で記録する（`SystemExit` は記録しない）．確定前に `SystemExit`・`KeyboardInterrupt` が出た場合はそのまま伝播させ，確定前の予期しない例外は `unknown` として返す．不正な申し送りも結果を変えず，除いて記録する．〔コード: auto/server.py の dispatch，write/cli.py:469〕

## 3. 結果と障害の切り分け
<!-- section: auto-result -->

spsheet の受信側は，依頼ごとに照合番号と結果を管理し，人が読む文章か機械可読形式のJSONを返す．送信側は受け取ったJSONから `Outcome` を復元し，そこから作り直したJSONが受信内容と一致するかを検査する．〔コード: auto/server.py:21，core/receiver.py:101，core/outcome.py〕

| 障害点 | 結果・影響 |
|---|---|
| 版の不一致 | `unsupported`．業務依頼は未送信 |
| 接続・認証時の通信例外 | 依頼の送信開始前なら `connection_unconfirmed`．既に別の処理中の可能性がある |
| 受信後の入力検査 | `_InvalidRequest` は `invalid` に変換 |
| 確定前の予期しない例外 | `unknown` と固定の理由を返す．例外メッセージの原文は応答に含めない |
| 結果確定後の例外・`SystemExit`・`KeyboardInterrupt` | 確定済みの結果を保持して返す．不正な申し送りも，結果を変えずに除く |
| 確定前の `SystemExit`・`KeyboardInterrupt` | そのまま伝播する．結果は返さず，受信プロセスが止まった場合は履歴と対象を確認する |
| 依頼の送信開始後の切断または応答不整合 | BR-021．管理画面の試行と対象を照合 |

〔コード: core/receiver.py:101，auto/server.py:21，auto/cli.py:71,111〕

## 4. 回帰テスト
<!-- section: auto-tests -->

spsheet の受信機能では，入力を受信側でも検査することと，通信が切れた時点に応じて結果を区別できることを確認する．〔コード: tests/test_receiver.py，tests/test_manage.py，tests/test_diagnostics.py〕

- [test_receiver.py](../../tests/test_receiver.py) で直接実行への切替防止，再確認の転送拒否，送信後切断を確認する．あわせて，結果確定後の例外・`SystemExit`・`KeyboardInterrupt` で確定済みの結果を保持すること，確定前の停止が伝播すること，不正な申し送りを除いて結果を保つこと，セッション一時ファイルの排他作成と失敗時の後処理を確認する．
- [test_manage.py](../../tests/test_manage.py) で管理画面の単独起動，履歴未確定の場合の表示，結果不明の書き込みの照合（準備ではGoogle接続を開かないこと），却下の解除，診断情報の出力を確認する．あわせて，一覧のタイトル更新で履歴行と選択対応を保つこと，仮名生成情報の移出で既存ファイルを上書きしないこと，`management_reads` の一括取得を確認する．履歴については，完全な生成IDだけが完全一致検索になること，大文字・小文字を区別しないこと，「結果不明」の絞り込みが結果不明だけを示すこと，100件境界で次の1件を先読みして続きを判定すること，読み直した文脈を使い回すことを確認する．
- [test_diagnostics.py](../../tests/test_diagnostics.py) と [test_formatting_and_diagnostics.py](../../tests/test_formatting_and_diagnostics.py) で環境診断と管理画面からのローカル動作環境確認を検証する．OSユーザーが異なる構成では，本編 Q-001 の確認が別途必要になる．
