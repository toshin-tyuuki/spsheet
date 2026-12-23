---
generated_by: system-spec-writer
system_id: spsheet
doc_type: spec
profile: system
mode: analysis
status: draft
created: 2026-12-17
updated: 2026-12-23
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
| `inventory` | 人のGoogleログインでDriveを列挙し，非公開フォルダへ保存する．オプション省略時は対話的に案内する | 既定はメタデータと実行状況のみ．人の明示指定でフォーム回答先，数式，GASソース，構造JSONを解析し，本文を保存せず関係と処理状況を記録する．`--folder` では配下だけを調べ，本文も非公開フォルダに保存する |
| `inventory-results` | 保存した棚卸し結果の一覧・要約・検索を表示する | 関係をたどり，人の指定で匿名化した分析用要約を表示するか，名前を含む相関図を新しいファイルに保存する．外部へ送信しない．非公開フォルダ内の結果だけを対象とする |
| `inventory-share` | フォルダの走査結果を人が一括で確認し，案件の `data/scan-<日時>/` に共有する | 認証情報を伏せ，禁止・却下されたブックとフォームを除く．人が承認しなければ何も共有しない |

[棚卸し](../user/inventory-advanced.md)では，フォームの回答先（`forms.body.readonly`）とスプレッドシートの数式（`spreadsheets.readonly`）を対象指定時だけ読み取る（`--max-targets 0` ではどちらの権限も要求しない）．GASの親は `parentId` で照合する．実行履歴の候補名から親やIDを推定しない．`--script-id` だけではソースを取得しない．

`--folder` は，フォルダを幅優先で列挙し，階層（`folder.folders` の `id`・`name`・`parentId`・`path`）と，各ファイルの `path` を記録する．検索条件に入れるIDは英数字と `_`・`-` だけに限る．ショートカットの先は調べない．`--form-id`・`--sheet-id`・`--gas-id` とは併用できない．scriptIdは，自身か親が配下にあるものを残し，配下にないと確認できたものを除く．照合に失敗したものは一覧に残すが，配下にあるとは限らないため，ソースを取得しない．スプレッドシートの本文は `spsheet_get.structure.inspect_one` の結果に見出しを加えた構造JSON（v2），フォームとGASはAPIの応答である．見出しの行は，テーブル，フィルタ，見出し色のある交互の背景色，固定行の最後の行の順に決める．どれもないタブは先頭6行を読み，2〜6行目に値があり，1行目の値が2つ以上ですべてデータらしくない文字列であり，過半数の列で，書式が2〜6行目のどれとも違うか，2〜6行目の値（2つ以上）が互いに似ていて1行目だけ型・主な文字種・文字数が違う場合に限り，1行目を見出しとする．判断できないタブからは値を保存せず，IDを `sheets_without_headers` に残す．判定のために読んだ見出し以外の値は，保存も共有もせず，AIに渡らない．同意画面などの「取得しないもの」は，この一時的な読み取りを含めずに示す．制約として，見出しのないタブでも，1行目のデータだけ型や書式が違えば（先頭の人だけ「欠席」，1行目だけ色やテーマの白を指定，など）見出しとみなし，氏名などを保存することがある．共有前に人が確認用フォルダで確かめる．数値，日付，電話番号，メールアドレス，100文字を超える文字列は見出しから除く．関係は同じ本文から求め，二重に取得しない．本文は `contents/<SHA-256>.json` に保存し，`relationChecks[].content` で参照する．〔コード: auto/inventory.py の enumerate_folder・save_content，auto/inventory_fetch.py の _saved_spreadsheet_links・_headers，auto/inventory_headings.py〕

`inventory-share` は，共有する内容をすべて組み立ててから確認用フォルダに書き，人の承認後に同じ内容を非公開領域で作り直し，同一ボリュームの案件へフォルダごと移して公開する．確認用コピーの編集は反映しない．本文はファイル名のハッシュに加え，本文内の対象IDを走査結果と照合する．スプレッドシートの本文は1ブックに限る．対象が異なれば共有を中止する．ボリュームが同じかは確認画面の前に調べる．公開中の割り込みやファイル・DBの失敗では，移動前後のフォルダの同一性を確かめ，共有済みか結果不明かを共有先とともに示す．移動が失敗して元の一時フォルダが残っていれば，共有していないと示す．移動に成功した後は，共有先が移されても共有済みとして扱う．確認の前と公開の直前で案件と `data` の実体を照合し，入れ替わっていれば共有しない．Windowsでは移動中の案件と共有先の改名を抑止する．macOS・Linuxでは照合した `data` のディレクトリ記述子を移動先に使う．移動後に案件の入れ替わりを検出したときは共有済みと伝え，許可を保存しない．作業フォルダは一意な名前で作る．中身を削除するときもWindowsでは改名を止め，macOS・Linuxでは開いたディレクトリを起点にする．作成時の実体と一致した場合だけ中身を削除し，最後に再照合して空のフォルダを取り除く．使用中のファイルがあっても残りは削除し，フォルダが残れば場所を示す．公開済みの作業パスは削除しない．禁止・却下の判定は承認の前と公開の直前に行い，変わっていれば共有しない．公開直前の判定から名前の変更までは，許可設定の変更を排他する．GASは `gas_redact.process` の詳細表示，ほかの文字列は構造の取得と共通の `secret_text.Cleaner` で認証情報だけを伏せ，走査で確認したIDは残す．`sheets_without_headers` のない以前の版の本文からは，見出しを共有しない．見出しのないタブは索引の `sheetsWithoutHeaders` にIDで示す．索引に加えるspsheet自身のパス（`file`・`headersFile`）は検査に通さない．ファイルとフォルダの名前と場所は，既知の形式の認証情報（`SECRET_PATTERNS`）だけを伏せる（`Cleaner.name`）．数式には別のブックのタブ名も現れるため，全ブックの名前を集めてから本文を伏せる．禁止・却下の判定は，フォルダの外にある親のブックとショートカットの先にも行い，該当するGASとショートカットを除く．除いた件数は，ブック，フォーム，GASに分けて `omittedByPolicy` と確認画面に示す．除いたブックのIDは，ほかのファイルに現れる場合も伏せる．履歴にはブックごとに記録する．承認しない場合と，失敗して共有していない場合は終了コード1，中断は130，共有後に履歴か許可を記録できない場合と結果不明の場合は3を返す．共有したフォルダは所有者と管理者だけが読め，分離モードの読み取り権限は付けない．「30日間の自動許可」は，構造の取得が「確認」のブックだけを「許可」に変え，自動承認する内容は変えない．許可を尋ねた後に設定が変わったブックには保存せず，対象を表示する．〔コード: auto/inventory_share.py，read/secret_text.py，tests/test_inventory_folder.py〕

Driveの一覧，scriptIdの照合，詳細の取得は最大4件を並列に行い，結果は並列数によらず同じ順序で記録する．構文解析は1件ずつ行う．応答は200秒まで待つ．再試行は，429では最大6回（合計で1分以上待つ），接続失敗と500・502・503・504では最大3回，応答待ちの時間切れでは1回とする．ただしSheets APIで60秒以上かかった失敗（429を除く）は再送せず，フォルダ走査の構造取得が範囲を分けて取り直す．1件の対象で応答を得られない通信が合計15分に達すると（回数制限の待機は含めず，応答が返れば数え直す），その対象を失敗（`reason` は `time_limit`）と記録して次へ進む．失敗した対象は，前回の結果を引き継ぐ再実行で取得し直す．30秒間どの対象も完了しなければ，処理中の対象名と経過時間を表示する．進捗の表示先が閉じても調査を続ける．詳細の取得中にCtrl+Cを受けると，残りを未処理（`reason` は `interrupted`）として保存し，終了コード130を返す．〔コード: auto/inventory.py の _in_order・AuthorizedTransport〕

`--reuse` は，同じ範囲（`source.folderId`）を調べて関係を記録した最新の結果から，確認が `ok` で状態が変わっていない対象の関係を引き継ぐ．状態は，スプレッドシートでは `modifiedTime`，GASでは `updateTime`（照合していない独立型は `modifiedTime`）と親で比べる．フォームは引き継がない．範囲の指定がない `--reuse` は，最新の結果のフォルダ（またはDrive全体）とscriptIdを使う．一部の対象だけを調べた結果では，範囲を広げずに終了する．必要な一覧が欠けた結果は引き継ぎの候補から外す．対話以外の `--reuse` は，前回照合していなければ（`source.executions`）実行状況を照合せず，その権限も要求しない．関係の抽出規則の版（`source.relationVersion`）が `REUSABLE_VERSIONS` にない結果と，構造JSONを使った結果，保存した本文が失われた対象からも引き継がない．抽出規則か本文の形式を変えたら `RELATION_VERSION` を上げる．〔コード: auto/inventory.py の _reusable_relations〕

**見出しの再利用**　フォルダを対話形式で指定すると，`_prepare_interactive` が `--reuse` を有効にする．引き継げるスプレッドシートの本文は，次のように扱う．〔コード: auto/inventory.py，auto/inventory_fetch.py，auto/inventory_share.py の build_bundle〕

| 保存済みの本文 | 再走査時の処理 | 共有時の処理 |
| --- | --- | --- |
| `sheets_without_headers` がある（空配列を含む） | 保存済みの見出しを再判定せずに引き継ぐ | 保存済みの見出しがあれば別ファイルに出力する |
| `sheets_without_headers` がない | 構造と関係を残し，見出しだけを取り直す．失敗時は元の本文を残して `summary.headings_failed` に数え，次の再利用時に再試行する | 取り直すまでは見出しを出力せず，全タブを見出し不明として扱う |

見出しの判定方法を変更しても，保存済みの判定は変わらない．たとえば，以前に太字の1行だけを見出しと判定した結果も引き継ぐ．全件を現行の方法で判定するには，`--folder` を指定し，`--reuse` を付けずに取得する．〔コード: auto/inventory.py の run，auto/inventory_headings.py の looks_like_heading〕

`relations` に参照元と参照先の種別・ID，関係の種類，解決状態を記録する．`relationChecks` は対象ごとの受信（`received`），解析（`parsed`），未処理の理由を示す．`source.contentFetched` はGoogleから詳細応答を1件以上受信したこと，`source.contentParsed` はそのうち1件以上の解析に成功したことを示す．ローカルの構造JSONはこの集計に含めない．`--trace` は両方向に関係をたどる．起点から同じ段数にある対象どうしの関係は，記録された向きのまま下流として示す．確定した関係がない既知の起点も残し，同方向の複数の参照や経路の合流だけでは循環と判定しない．参照元のIDがない未解決の関係は，参照先が追跡範囲にある場合だけ未確定として示し，経路や循環の判定には使わない．グラフの参照範囲も関係 `chart` として記録する．GASは全ファイルの最上位スコープを共有して解析し（`gas_links_project`），値が一意に決まらない名前は未解決とする．名前の解決はGASの共有と同じ `read/gas_scope.py` で行う．表名は参照先のタブIDを決めるためだけに取得し，保存しない．`--ai-brief` の出力ではIDをその出力内だけの連番に置き換え，名前，保存先，生の数式やソース，エラー詳細を含めない．人が確認した範囲だけを別途共有する．人向けの表示では名前を併記し，結果を読み込むときに制御文字と双方向制御文字を「?」に置き換える．〔コード: auto/inventory.py，auto/inventory_fetch.py，auto/inventory_links.py，auto/inventory_candidates.py，auto/inventory_results.py〕

相関図は，Mermaidの図と，記号をファイルに対応付ける表からなるMarkdownである．つながりのあるファイルごとに図を分け，場所ごとに囲む．矢印はデータの流れの向きとし，`IMPORTRANGE` と読み取り候補は参照先から参照元へ描く．向きの分からない参照と親子の結び付きは別の線で，未解決の関係は点線で示す．同じファイル間に向きの分かる関係か結び付きがあれば参照を省き，同じブック内の参照も省く．特定できない参照先は参照元ごとに別の点とする．関係のないファイルは件数だけを示す．名前に含まれるMermaidとMarkdownの記号は無効にする．`--mask-names` はファイル名とフォルダ名を，`--mask-ids` はIDを固定の文字か連番に置き換え，対応表は残さない．Mermaidの既定の上限（線500本，5万文字）を超える図には注記を付ける．`--trace` と併用した場合は追跡した範囲だけを描く．既存のファイルは上書きしない．`inventory-share` は，伏せる処理を終えた `index.json` の内容から同じ形式の `diagram.md` を作るため，除いた対象と認証情報は図に現れない．〔コード: auto/inventory_diagram.py，auto/inventory_graph.py，auto/inventory_results.py の _write_diagram，auto/inventory_share.py の build_bundle〕

管理画面の補助機能はいずれも自動送信や自動確定を行わない．〔コード: auto/cli.py の dashboard，auto/dashboard_history.py，auto/dashboard_data.py の diagnostic_text・prepare_unresolved_write・compare_prepared_write，auto/diagnostics.py，core/receiver.py，auto/server.py〕

- **仮名の共有**: 案件は `projects.list_projects()` の一覧（`pseudonym_project` コンボボックス．タブ切替・「一覧を更新」・画面更新で再読込）から選ぶ．選択時は `dashboard_data.project_pseudonym_status` が `.spsheet-project-id` と `releases.sqlite`（`?mode=ro`）から鍵の有無と索引の分類数・件数だけを読み取り専用で取得し（鍵本体は読まず，ファイルや表も作らない），状態を表示する．書き出しは `save_project_pseudonyms` が `cell_exports.export_project_pseudonyms` の結果を `projects.write_new(..., mode=0o600)` で同名ファイルを上書きせずに公開し，案件名・索引件数・分類数・バイト数を返す．取り込みは `import_project_pseudonyms_summary` が上限16MBの検証後に `cell_exports.import_project_pseudonyms` へ委ね，成功時だけ新規／同じ鍵の追加・照合の別，ファイル内と取り込み後の索引件数・分類数，バイト数を返す．同じ鍵で対応が矛盾しなければ再度取り込める．
- **結果不明の書き込みの照合**: `prepare_unresolved_write` は画面側で試行が `UNKNOWN` / `DISPATCHING` の `sheets_write` であること，提案参照とスプレッドシートIDが一致すること，予約済みの送信対象操作が1通りに特定できることを検証する（Google接続は開かない）．検証済みの選択を引き継いだ `compare_prepared_write` を `ThreadWorker` で実行し，提案の値・数式をシートの現在値と比較する．照合中は対象ボタンを無効化して状態欄に照合中であることを表示し，二重に開始させない．一致だけで適用済みと判定せず，再送もしない．人が変更履歴を確認してから適用の有無を答えた場合だけ，`access.exclusive` 下の `store.resolve_write` で原子的に記録する．
- **復旧と却下解除**: 見送った試行や未適用を確認した試行などから，人が `expected_ref` を伴って `spsheet-write retry` を起動できる（`retry_offered`）．取り消しの試行には通常の提案ファイルによる再確認を提示しない．`manage_vetoes` は履歴タブで未選択時に許可タブの選択へフォールバックせず，対象名とIDを表示・確認して `access.exclusive` 下で `restore_veto` を呼ぶ（変更案は送信しない）．スプレッドシートIDの形をしていない記録（独立型スクリプト）では，シートを開く操作とGoogleへの問い合わせを無効にする（`dashboard_data.is_spreadsheet`）．
- **診断と動作環境**: `diagnostic_text` は版とOS，結論，および開発者向けの記録コードを出力し，シートIDや本文は含めない．`diagnostics.checks` は `try/finally` でTkウィンドウを破棄する．管理画面からは `gui_ok=True` で呼び，Tkに触れずに別のワーカーで実行するため，検査中も画面を操作できる．フックの状態は検査するまで `UNCHECKED`（未確認）とし，正常とも異常とも表示しない．さらに `runtime_modes` でこの端末の実行モード（`SPSHEET_RECEIVER` の有無と値．不正値でも直接実行には戻らない），分離モード設定（`SPSHEET_GAS_READER` の有無と空文字），実行前フック状態を要約し，`check_history_db` が `history.sqlite` を `?mode=ro` で開いて `PRAGMA user_version`・旧形式判定（`access.reject_legacy_history`）・未解決件数（`access.ATTEMPT_HISTORY["unresolved"]`）だけを読み取り専用で検査する．移行が必要なら `docs/developer/integration-db.md` と `scripts/migrate_history.py` を案内し，新しい版は更新を促す．DBは変更しない．鍵・ユーザー設定・許可や試行の中身・実シート接続は検査しない．管理画面上部には `runtime_mode_badge` で短い構成表示とツールチップを置く．
- **一覧と画面配置**: ファイル名の取得が終わったときは履歴行を作り直さず，`history_title_updates` で名前列だけを更新する．読み込み済みの履歴ページと選択は保つ．一覧と許可の要約は `management_reads.overview` から表示用に作り，保存時の版比較には使わない．ブック一覧は構造の取得が禁止・確認・自動（伏せる／含める）のどれかで示す．許可管理画面の左右ペインは `uniform="cols"`（比率2:3）で配分し，幅960未満では上下に折り返す．右上のボタンは「IDをコピー」に短縮し，初期幅1120で一覧の「許可/禁止」列と各ボタンが欠けずに読めるようにする．
- **履歴の件数・詳細・番号コピー・検索**: 一覧には件数を載せず，詳細ダイアログ（`attempt_detail_dialog`）は `attempt_detail_sections` を使って最初に結論と人向けの要約（内部コードなし）を示す．結論の直後に依頼番号の先頭（`short_request_ref`）と「依頼番号をコピー」を1行で置き，完全な依頼番号はコピーと開発者向けの詳細だけに出す．内部コード・履歴ID・提案参照・共有記録のハッシュは「開発者向けの詳細を表示」で折りたたんで出す．件数は種類ごとに示し（Sheets変更とピボット作成は確認画面と同じ変更番号の数，GAS候補はGASの変更数，選択件数を記録しない種類は件数を示さない），承認が記録される前の予約（選択0件・未選択N件）は「提案 N件・承認記録なし」と読む．コピーボタン（`copy_reference_button`）は `reference_kind`・`copy_reference_label`・`copy_reference_tooltip` で実際にコピーする番号の種類に合わせてボタン名とツールチップを切り替える．結果の絞り込み（すべて／取得・適用／見送り・禁止・停止／結果不明）は検索欄の下の段に常時表示のセグメント切替ボタン（`review_style.segmented_choice`）として配置する．絞り込みの「結果不明」は結果不明の状態だけを示し，見送り・禁止・停止（送信拒否・適用前の停止・見送り・却下）とは分ける．検索は，完全な生成ID（依頼番号 `R-`＋32桁，履歴ID `att-`＋32桁，64桁の提案参照）だけを最後まで入力したときに大文字・小文字を区別せず完全一致とし，途中の文字列は通常の部分一致検索にする（説明はツールチップに置く）．部分一致は依頼番号・履歴ID・提案参照・ブックID・タイトル・状態や種類の表示名のいずれか1項目に含まれる行を，SQLの `LIKE`（`\ % _` はエスケープ，大文字・小文字はASCIIの範囲だけ区別しない）と，表示名から状態・種類のコードへの逆引きで絞り込む．項目をまたぐ文字列は一致しない．一覧は101件取得し100件を表示し，101件目で続きの有無を決める（新しい順の索引 `attempts_created_attempt` を使い，開いたときに欠落していれば作る）．表示用のタイトルと却下理由の文脈はページの読み直しで使い回し，行ごとには引かない．
- **説明文とツールチップ**: 常時表示は判断に必要な情報（一時停止・禁止・期限切れ・結果不明の再送禁止・継続開示の範囲・仮名情報の共有リスク・構成モード）に絞り，補助説明は共通の `review_style.tooltip` へ移す．不要な既定フッター文（「閉じても設定は維持されます」等）は置かない．

「依頼の記録」で適用済みの行を選ぶと，取り消し用の記録がある場合に「変更を取り消す」と「取り消し記録を削除」を使える．前者は人の確認画面を開き，後者は確認後に復元用データだけを削除する．一覧の再取得に失敗した場合は，前回の内容を表示していることを画面下部に示す．履歴を読み込めない場合は，表示中の行を残して画面下部に示す．履歴の部分一致検索は別のワーカーで，専用の読み取り専用接続（`Store.reader`）を使う．〔コード: auto/dashboard_history.py，auto/cli.py の refresh_lists_only〕

## 2. 転送プロトコル
<!-- section: auto-wire -->

spsheet の[送信側](../../packages/spsheet-core/src/spsheet_core/receiver.py)と[受信側](../../packages/spsheet-auto/src/spsheet_auto/server.py)は同じ結果スキーマを使う．BR-020，BR-021 を参照する．〔コード: core/receiver.py，auto/server.py〕

送信側は受信側の対応スキーマを問い合わせ，互換性を確認してから別の接続で依頼を送る．〔コード: core/receiver.py，auto/server.py〕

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
        R->>E: 読み取り，変更案，または取り消しの確認依頼
        E-->>R: 処理結果
        R-->>C: 認証コードと応答
        C->>C: 結果形式と依頼参照を照合
    else 版が不一致
        C->>C: 本依頼を送らず終了
    end
```

- `listen` はループバックアドレスでOSが割り当てたポートを使う．受信プロセスの多重起動を防ぐロックを取得し，セッション情報をランダム名の一時ファイルへ `"xb"`（排他作成）で `0o600` を指定して書いてから `replace` でセッション名へ置き換えて公開する．待受けの開始に失敗した場合も含め，終了時には一時ファイルとセッション情報の削除を試みる．このロックは個々の依頼で使う実行ロックとは別である．〔コード: auto/server.py の listen，core/access.py〕
- `encode` は無限大とNaNを拒否する．`receive` は改行を含めて4,000,000バイト以内の1行を読む．送信側も上限超過時は接続前に `not_sent`（終了コード1）で停止する．チャレンジと乱数は各32バイト．HMAC-SHA256の入力にはサーバー確認，依頼，結果を区別する接頭辞を使う．〔コード: core/receiver.py，auto/server.py〕
- `dispatch` は疎通・版照会と業務依頼を分離し，`type(text) is not bool` と非空時の `feedback.validate` を検査する．読み取りは `execution.read_request`，通常の変更案は案件名・確認フラグの検査と `changes.plan_from_obj` を経由する．再確認と追記の再入力は転送経路に載せない．実行関数が結果を確定（`finish`）した後に例外・`SystemExit`・`KeyboardInterrupt` を出しても確定済みの結果を返し，例外と `KeyboardInterrupt` は `stage="execute"` で記録する（`SystemExit` は記録しない）．確定前に `SystemExit`・`KeyboardInterrupt` が出た場合はそのまま伝播させ，確定前の予期しない例外は `unknown` として返す．AIへのメッセージが不正でも結果は変えず，そのメッセージを除いて記録する．〔コード: auto/server.py の dispatch，write/cli.py〕

BR-029の取り消し依頼では，受信側が `undo_ref`（`R-` と小文字の16進数字32桁），`review=true`，`project=null`，`file=null` を検査する．通常の変更案との混在は拒否する．受信側が依頼番号から元の試行を一意に特定し，復元案を作る．依頼側には処理結果だけを返す．〔コード: auto/server.py の dispatch，write/undo_flow.py，tests/test_undo_flow.py〕

## 3. 結果と障害の切り分け
<!-- section: auto-result -->

spsheet の受信側は，依頼ごとに照合番号と結果を管理し，人が読む文章か機械可読形式のJSONを返す．送信側は受け取ったJSONから `Outcome` を復元し，そこから作り直したJSONが受信内容と一致するかを検査する．〔コード: auto/server.py，core/receiver.py，core/outcome.py〕

| 障害点 | 結果・影響 |
|---|---|
| 版の不一致 | `unsupported`．業務依頼は未送信 |
| 接続・認証時の通信例外 | 依頼の送信開始前なら `connection_unconfirmed`．既に別の処理中の可能性がある |
| 受信後の入力検査 | `_InvalidRequest` は `invalid` に変換 |
| 確定前の予期しない例外 | `unknown` と固定の理由を返す．例外メッセージの原文は応答に含めない |
| 結果確定後の例外・`SystemExit`・`KeyboardInterrupt` | 確定済みの結果を保持して返す．AIへのメッセージが不正でも，結果を変えずにそのメッセージを除く |
| 確定前の `SystemExit`・`KeyboardInterrupt` | そのまま伝播する．結果は返さず，受信プロセスが止まった場合は履歴と対象を確認する |
| 依頼の送信開始後の切断または応答不整合 | BR-021．管理画面の試行と対象を照合 |

〔コード: core/receiver.py，auto/server.py，auto/cli.py〕

## 4. 回帰テスト
<!-- section: auto-tests -->

spsheet の受信機能では，入力を受信側でも検査することと，通信が切れた時点に応じて結果を区別できることを確認する．〔コード: tests/test_receiver.py，tests/test_manage.py，tests/test_diagnostics.py〕

- [test_receiver.py](../../tests/test_receiver.py) で直接実行への切替防止，再確認の転送拒否，送信後切断を確認する．あわせて，結果確定後の例外・`SystemExit`・`KeyboardInterrupt` で確定済みの結果を保持すること，確定前の停止が伝播すること，不正なAIへのメッセージを除いて結果を保つこと，セッション一時ファイルの排他作成と失敗時の後処理を確認する．
- [test_manage.py](../../tests/test_manage.py) で管理画面の単独起動，履歴未確定の場合の表示，結果不明の書き込みの照合（準備ではGoogle接続を開かないこと．取り消しは [test_manage_undo_compare.py](../../tests/test_manage_undo_compare.py)，履歴未確定の確定は [test_history_settlement.py](../../tests/test_history_settlement.py)），却下の解除，診断情報の出力を確認する．あわせて，一覧のタイトル更新で履歴行と選択対応を保つこと，仮名生成情報の移出で既存ファイルを上書きしないこと，`management_reads` の一括取得を確認する．履歴については，完全な生成IDだけが完全一致検索になること，大文字・小文字を区別しないこと，「結果不明」の絞り込みが結果不明だけを示すこと，100件境界で次の1件を先読みして続きを判定すること，読み直した文脈を使い回すことを確認する．
- [test_diagnostics.py](../../tests/test_diagnostics.py) と [test_formatting_and_diagnostics.py](../../tests/test_formatting_and_diagnostics.py) で環境診断と管理画面からのローカル動作環境確認を検証する．OSユーザーが異なる構成では，本編 Q-001 の確認が別途必要になる．
