---
generated_by: system-spec-writer
system_id: spsheet
doc_type: spec
profile: system
mode: analysis
status: draft
created: 2026-12-17
updated: 2026-12-20
settings: ../../spec-settings.yaml
unit: read
---

# spsheet / read — 数式解析，開示，公開証跡

[本編](SPEC.md)の「モジュール詳細」の分冊．出所の短縮パスは「ファイル・コンポーネント一覧」，BR番号は「業務ルールと権限」を参照する．

## 1. 依頼と構造取得
<!-- section: read-entry -->

読み取りパッケージの配布名は `spsheet-read`，Pythonモジュール名は `spsheet_get` である．`spsheet-read` と `spsheet-get` の入口はそれぞれ `cli.read_main` と `cli.main`．`request._submit` は `execution.read_request` で引数を検査する．直接実行では解析済みの引数を渡し，受信プロセスへ転送するときは依頼種別と元の引数列を渡す．〔コード: packages/spsheet-read/pyproject.toml，read/cli.py，read/request.py:50〕

[構造抽出](../../packages/spsheet-read/src/spsheet_get/structure.py)では，メタデータだけ取得できたタブと，グリッドの抽出を完了したタブを区別する．タブの種類，行数・列数，識別情報を取得できない場合，そのタブを空とみなすと依存関係の欠落を見逃す．〔コード: read/structure.py:257，read/grid_read.py:7〕

- `GridReadSpec` はブック，タブIDと名前，半開区間の矩形，取得項目，観測単位を保持する．応答に対象ブックの GRID タブが一つ，データブロックが一つだけ含まれることを確認する．開始位置が指定と一致し，右端・下端を超えていなければ，末尾のセルが省略されていても受け付ける．〔コード: read/grid_read.py:15,40〕
- `grid_payloads` は行数の指定があればその単位で分割し，指定がなければ全行を一括取得する．500行を超えるタブで分割対象のエラーが起きた場合は500行ずつ取得する．ただし HTTP 503 では分割前にもう一度一括取得を試し，再び分割対象のエラーが出た場合に限って分割する．〔コード: read/structure.py:181〕
- `compact.to_v2` は従来形式の構造を版2へ変換する．`show.render_sheet` はタブ色（`tab_color`）がある場合に `タブ色` を表示する．`structure.mask_ids` は非辞書・非文字列を安全に飛ばし，長さ降順の単一正規表現で置換する．`review_output` は共有前の確認，`check` は既定形式の判定を担当する．形式検査だけでは公開証跡を確認できない．構造の詳細依頼 `--request-detail` は印字可能な1〜200文字（空白のみ不可），見出し依頼の各範囲は1行に制限する．セル依頼（旧BR 006 仕様）では `--suggest` 最大12件・1件200セル以下・理由600文字以下，`--mask-if` 最大12件（部分一致・完全一致・正規表現，同一セルへの異グループ指定不可）を `cell_args.py` で検証し，正規表現の照合は `regex_search.py` の期限付き別プロセスで行う．〔コード: read/compact.py:433，read/show.py:105-106，read/structure.py:471-486，read/execution.py:61,106，read/check.py，read/cell_args.py，read/regex_search.py，read/cell_exports.py:325〕
- 見出し依頼 `--header` の範囲も `cell_selection.parse_range` で解釈する．タブは，引用符付きの名前（内部の `'` は `''`），`[A-Za-z0-9_.]+` の無引用名，または `sheet_id:<数字>` で指定する．`sheet_id:` の場合はタブIDでタブを引き，タブ名で指定した場合も，取得範囲は実際のタブ名を引用符で囲み内部の `'` を二重化して組み立てる．結果の `sheet` には実際のタブ名を入れる．〔コード: read/cell_selection.py:20,127-145，read/structure.py:448-469〕
- 構造開示の確認画面は `structure_disclosure.py` にあり，Tkは画面関数の中でだけ読み込む．セル取得と応答変換は `cell_fetch.py` にあり，`review_cells.py` から再公開する．自動見出し取得など画面のない経路はこの2モジュールを使い，Tkを読み込まずに取得できる．〔コード: read/structure_disclosure.py:1-10，read/cell_fetch.py:1-5,72-112，read/execution.py:13-17〕
- セル確認の表示取得は，見えている範囲を覆うタイルだけを先に読み，画面外へ広げて先読みしない．表示範囲の未読がなくなってから確認済みの検索を再開し，次にAI提案範囲の背景取得を行う．検索バッチの完了後も，表示取得を検索の再開より先に確認する．〔コード: read/review_cells.py:1259-1262,1991-2025〕
- 検索提案 `--search-suggest RANGE MODE QUERY COLUMNS` は，単一列の有界なA1範囲（最大10,000,000行），部分一致・完全一致・正規表現，印字可能な1〜200文字の検索語，大文字1〜3文字の列名で重複のない結果列（最大26列）を最大12件まで指定する．見出し依頼では使えない．画面では提案を選んで対象・条件・結果列を確認・修正してから開始する．検索は4,000セル以内のバッチに分けて到着順に照合し，一致セルは選択せず表示だけに留める．一致行の結果列は通常の読み込みと選択の経路で追加し，最終確認を経たセルだけを共有する（BR-007）．取得や照合の失敗・中止は一致なしと区別し，古い世代の応答は反映しない．〔コード: read/cell_args.py:12-15,31-33,164-188，read/cell_search.py:10-53，read/cell_search_panel.py:3-6,127-203，read/review_cells.py:1152-1262〕

## 2. 数式の解析と集約
<!-- section: read-formula -->

spsheet は数式を実行せずに構文を解析し，参照先と依存関係を調べる．〔コード: read/syntax.py，read/formula.py，read/structure.py:220〕

| 段階 | 入力 → 出力 | 注意点 |
|---|---|---|
| 構文解析 | 数式，ロケールの小数点方式 → トークン，呼出し，束縛，警告 | `sheets.lark` と `functions.txt` を使用．10,000文字超は `formula_too_long` |
| 参照解決 | 解析結果，位置，タブID，名前とカタログ → `BoundFormula` | `Resolved`，`Ambiguous`，`Unresolved`，`Dynamic` を区別 |
| 依存情報 | `derive` → タブ，外部参照，動的参照，未解決件数，警告 | 未解析と依存先なしを区別 |
| 集約 | 正規形，トークンの種類と並び，参照の種類・同一性・相対位置・解決状態 → 件数，範囲，代表式 | 正規形がない場合は位置をキーに含め，別セルとまとめない |

〔コード: read/formula.py:30,145,336,498，read/structure.py:220，read/syntax.py〕

同じ列で参照行が1行ずつずれる数式は，正規形と参照情報が一致すれば一つのグループにまとめる．`formula.bind` と `redact._formula` は `!` 直後の列トークンのみ名前付き範囲照合から除外し，`=SUM(A1:tax)` のような範囲内の名前付き範囲を維持する．文字列中のタブ名や動的参照を静的な参照として扱うと，[write](write.md) のグループ判定にも影響する．〔コード: read/formula.py:397，read/redact.py:138，tests/test_formula.py，tests/test_sheets_syntax.py，write/changes.py:1161〕

`structure.inspect_one` は `catalog_index(catalog)` を1回作り，設定内数式の束縛と全タブの `formula_groups` に同じ索引を渡す．`formula_groups` は引き継いだ索引を各セルの `bind` に渡し，索引を渡さない場合はキャッシュ済みの索引を使う．索引を共有しても共有しなくても，正規形・参照・依存情報は同じになる．〔コード: read/structure.py:216-227,295,345,426，read/formula.py:128-142,338-357〕

`bind` は参照解決と同じ走査の中で正規形を組み立てる．セルはソースセルからの相対位置へ，束縛されていない列・行トークンは行列軸の相対表記へ置き換える．解析状態が `parsed` でない場合，途中で未解決の参照が出た場合，またはセル表記を解釈できない場合は正規形を作らない．単独で呼ぶ `normalize_formula` は `_normalize_analysis` を使う．〔コード: read/formula.py:220-248,372-404,532-535〕

## 3. 公開ファイルの生成と照合
<!-- section: read-publication -->

公開するデータは種別ごとに保存先と利用方法が異なる．以下のパスは案件フォルダからの相対位置である．BR-004，BR-005，BR-007～BR-010 を参照する．〔コード: read/publication.py:26〕

| 種別 | 位置・形式 | 作成と利用 |
|---|---|---|
| 構造 | `data/` の構造JSON | 開示水準に応じて `redact` が変換．同一案件で仮名を共有 |
| 見出し・セル | `shared/` の選択結果 | 値の型，値，表示値，出所，座標を区別．版2のみ受け付け，観測期間と案件内で再現できる仮名（`Pseudonyms.cell_value`）を格納可能．共有しなかったセルの位置は `denied_cells`・`skipped_cells` で返す |
| GAS | `sources/対象/releases/世代` | 貼り付け・ファイル・フォルダから取り込み，ファイル単位の部分共有に対応（除外分は件数のみ公開）．JavaScript，マニフェスト，HTMLを区別して処理し，共有世代のファイル集合とダイジェストを検証 |

〔コード: read/redact.py の Pseudonyms.cell_value，read/cell_selection.py の SelectionStore.aliases，read/gas_redact.py，read/gas.py の GasReview・publish・verified_contents〕

提案一覧と申し送り先には原案順の番号を使い，同じ範囲が複数あっても選択した番号を保つ．AI提案の範囲を追加すると共有対象の選択と提案仮名化を同時に適用する．「AIの仮名化を無視」では選択を保ったまま，AI提案で設定した仮名化だけを解除する．手動で同じグループを設定した場合は，提案の適用前後を問わず手動設定を保つ．設定元はUndo/Redoで復元し，共有結果や仮名の生成には含めない．既存の別グループと競合するセルがあれば上書き・既存維持・取消を確認し，正規表現の照合に失敗した場合は範囲追加と仮名化をまとめて戻す．無視中は仮名化提案との不一致警告を表示しない．限定開示（`mask_sheet_names=True`）で `pseudonyms` を取得できない場合は共有を中止し，`confirm_release` には確定時点の `selected_keys` スナップショットを渡す．通常の見送り・保存のみ時は `resolved_ranges` を返す．〔コード: read/review_cells.py，read/execution.py:534〕

GASの貼り付け・ファイル・フォルダ取り込みでは，走査（`_iter_safe_files`）でシンボリックリンクとWindowsジャンクションを除外し，コピー前に相対名検証（`validate_relative_names`）を行って新規ファイルを排他的に作成する（`private_open` 成功後のみクリーンアップ対象へ追加）．隠蔽処理（`gas_redact.py`）は `SECRET_HOSTS` の末尾ドット除去，詳細開示シートURLのID外秘密検査，`TEMPLATE_A1` の限定，`==`/`!=`・`getActiveRange` 対応，複数参照役割定数の未開示時マスクを行う．案件識別用の `.spsheet-project-id` は排他作成（`"x"`）成功後にDBを移行し，リンクとハードリンクを拒否する．置換を含まない静的テンプレートは引用符の有無にかかわらず通常の文字列と同じ開示判定（`string_value`）で扱い，エントロピーが高いスプレッドシートIDを，文字列全体の秘密検査だけを理由に伏せない．属性値にスクリプトレットのマーカーが含まれる場合は，マーカーを除いた結合値に秘密検査を適用し，URL属性ではURL検査も適用する．URL属性では `@` を含む接続先，秘密ホストで終わるホスト名，異常なポート，シートID以外でエントロピーが高いパス要素，機密性の高いクエリ名，エントロピーが高いクエリ値を秘密として扱い，マーカーを残したまま各断片を伏せる．〔コード: read/gas.py，read/gas_redact.py:595-616,757-782,873-902,943-951，read/cell_exports.py:60-77〕

GAS変更案の受理前照合では，共有元と仮名生成情報を登録せずに解決する．`project_pseudonyms(create=False)`，`gas_project_id(create=False)`，`gas_source_id(register=False)` は読み取り専用に開いた登録記録から既存の鍵・索引・識別子だけを読み，ホーム，DBファイル，表，鍵行，識別子ファイル，配置フォルダを作らない．未登録の案件や原本は拒否し，フォルダの作成と登録は共有時の責務に残す．候補照合で配置フォルダを引く場合は `existing_folder` を使い，`ensure_folder` で作り直さない．識別子ファイルがない案件では，旧形式の絶対パスで残る行があればその鍵を読み取り専用で解決する．〔コード: read/cell_exports.py:44-57,96-118,227-268，read/cell_exports.py の project_pseudonyms，read/gas.py:194-207,253-271〕

[Publication](../../packages/spsheet-read/src/spsheet_get/publication.py) は次の順で永続化する．この順序がファイルとDBの間で障害が起きた場合の照合点になる．〔コード: read/publication.py:42–88，read/execution.py:791〕

1. 公開先と内容のSHA-256を含む参照を検査し，公開予定の記録 `PENDING` と試行 `VISIBLE_UNCONFIRMED` を同一トランザクションで確定する．
2. 次の書き込みトランザクションで保存先（`os.path.lexists` によるリンク含む存在検査）と権限を再検査してから公開処理を呼び出す．公開開始と完了は別のフラグで記録し，`cell_exports.publish` は `publisher` が `None` の場合を含め公開開始前の `BaseException` で `pending_cells` を解除する．
3. `complete` で試行と公開記録を更新する．公開済みで記録に失敗した場合は `published_unrecorded`，公開されたか確認できない場合は `publication_unknown` を返すことがある．新規GAS共有では `Publication.__call__` が `self.ref` を設定し，`artifact_released` として `public_artifact_ref` を返す．
4. `verify_shared` は登録済みのファイルを読み，ブックと形式を検査し，案件・位置に対応する単一の確定記録と内容・種別を照合する．形式は `format_version: 2` に限る．〔コード: read/cell_exports.py:325〕

案件の仮名生成情報（`releases.sqlite` の `project_keys` と `name_index`）は `cell_exports.export_project_pseudonyms`・`import_project_pseudonyms` で形式版1のJSONとして移出入できる．元の値や平文名は含めず，別の鍵での上書きは拒否する．同じ鍵なら，既存の対応と矛盾しない索引を取り込める．案件を指定せずに直接起動した `review-cells` のみ，保存ファイルごとの連番仮名を使う．〔コード: read/cell_exports.py の export_project_pseudonyms・import_project_pseudonyms，read/review_cells.py の pseudonyms_factory〕

構造を限定開示するときは，許可された項目だけで出力を組み立てる．`failed_imports` は検証済みの `<spreadsheet-...>` と `error: "unavailable"` のみ保持する．非鍵モードの名前付き範囲は `formula.normalized_name` で正規化し衝突名を除外する．`_ranges` は裸の座標形式を厳格化する．数式中のテーブル・テーブル列・属性の名前は `formula.normalized_name` で正規化してから仮名にするため，表記の違う同じ名前はテーブルの定義と同じ仮名になる．`setting_dependencies` は各階層の型を確かめ，型の違う位置・タブ・インポートの記録は捨てる．解決状況と解析状態は既知の値だけを通し，それ以外は `Unresolved`・`unsupported` とする．項目を追加した場合は，抽出処理と限定開示処理の両方を確認する．共有済みセルを取り込む際は観測期間などを引き継ぐため，構造の取得日時と値の観測日時が異なることがある．構造の公開後に仮名索引の保存が失敗すると部分成功になる．〔コード: read/redact.py の limited・_formula・_ranges・_safe_setting_dependencies，read/execution.py:142〕

GASの世代記録と共通の試行記録は別である．非公開の作業領域でマニフェストとファイル集合，アクセス権を検証し，保管用の複製を作る．世代を `READY` として登録し，共通の公開処理でディレクトリ名を変更する．公開先を再検査し，原本と対応付けた記録を残してから有効世代を切り替える．名前変更後の例外では，旧世代が有効なままでも新しいファイルが見える可能性がある．失敗時の後片付けは，この試行で作成できたステージと保管用複製だけを対象とし，作成に失敗した場合は既存フォルダを削除しない．名前変更で公開が始まった後は，世代が見えなくなっていても結果不明として扱い，ステージと保管用複製を照合用に残す．〔コード: read/gas.py:619-706〕

候補出力では，履歴の意図に記録する生成結果を1回だけ作り，配置にも同じ生成結果を使う．配置するファイルの実体と記録するダイジェストが同じ生成から作られるため，再生成で食い違うことはない．配置直前の境界では，原本と登録，許可を再照合し，候補が置き換わっていた場合は拒否する（BR-019）．〔コード: write/gas.py:495-530,557-563,940-950〕

## 4. 依存関係の台帳
<!-- section: read-dependencies -->

`dependencies` は明示した資料だけを読み，Googleに接続せずPythonを実行しない．入力は `--python-repo`，`--structure`，`--gas-manifest` のいずれか1つ以上を指定する（いずれも繰り返せる）．リンク先は指定できない．出力先 `-o` は資料の走査前に検査し，既存ファイルとシンボリックリンク（リンク切れを含む）を拒否する．親フォルダは作らず，存在しない場合は中止する．生成後の書き出しは `write_new` による排他作成で行う．〔コード: read/dependencies.py:1327-1376〕

- Pythonリポジトリでは記録したHEADコミットのツリーから，追跡されている `.py` のblobだけを原文のまま読み静的解析する．GAS共有のような隠蔽は行わず，人が指定したリポジトリへの追加の審査も課さない．作業ツリーの未コミット変更は反映されない．Gitへの問い合わせは `--no-lazy-fetch` 付きで行うため，部分クローンで欠落したオブジェクトを暗黙に取得することはなく，`--no-lazy-fetch` に未対応のGitや欠落オブジェクトがある場合は再試行せず台帳を作らずに中止する．指定できるのはリポジトリのルートだけで，サブフォルダとベアリポジトリは拒否する．上限は解析できるファイル1,000件，1ファイル1,000,000バイトで，リンク，通常ファイルでないもの，対象外フォルダ，認証情報らしい明確な名前のファイル，大きすぎるファイル，UTF-8として読めないファイル，構文を解析できないファイル，構文の深さが上限を超えたファイルは除外し，理由を `sources.excluded_files` に記録する．解決できるのは，リテラル又は一意に束縛された名前，辞書の定数，定数の連結など静的に見えるID・タブ・範囲だけで，実IDの形（20文字以上の英数字・`_`・`-`）を満たす場合に限り解決扱いとする．短い文字列は `invalid_id` として未解決に残す．`%` 形式や `format` による文字列構築は評価せず，動的に決まる呼び出しはブックなしで残す．汎用の `open`・`create` はgspreadクライアントと見えるレシーバだけを対象とする．複数範囲の `batchGet`・`batch_get` と `ranges=` は範囲ごとに1行ずつ記録し，動的な要素は未解決として残す．環境変数の値は読まないが，`os.getenv`・`os.environ` から読む名前は `env_names` として根拠に残す．認証情報らしい名前の値は解決しない．解析ではASTを1回だけ走査して節点の一覧を作り，各収集器がその一覧を共有する．環境変数の伝播でも代入ごとに直接読みと参照名を1回だけ抽出し，その集合で固定点計算を行う．同じ呼び出し節点から複数の範囲を出す場合は環境名の計算結果を再利用する．〔コード: read/dependencies.py の read_python_repo，read/python_refs.py:69-74,102-108,598-610,645-654〕
- 構造JSONでは数式参照，`IMPORTRANGE`（たどっていない・失敗した参照先を含む），動的参照（セル文字列だけ），未解決・曖昧・未解析の数式，設定内の参照，ピボットの元範囲，名前付き範囲の参照先を台帳に統合する．見出しと承認済みセル値は含めず，未知の項目にある参照は検出できない．設定の参照は `dynamic`・`unparsed` か `resolution` が `Resolved` でない場合だけ問題として記録する．同じブックの構造が複数ファイルに，又は1ファイル内に重複する場合は台帳を作らず拒否する．数式・設定・ピボットには元のタブとブックを `detail` に残す．〔コード: read/dependencies.py の load_structure〕
- 構造内の `GridRange` は `compact.grid_range_coords` で半開区間として1か所で解釈する．開始の欠落は0，終了の欠落は無制限とし，非辞書，非整数・負数，終了が開始以前の空範囲は座標なしとする．台帳ではタブ名と座標を別々に保ち，タブ全体は座標なしで使用可能，行全体・列全体は座標テキストあり，片側開放などA1で表せない範囲は使用不可として区別する．名前付き範囲とピボットの元範囲では，使用不可の範囲とタブを解決できない範囲で元の `grid_range` を `detail` に残す．〔コード: read/compact.py:43-96，read/dependencies.py:491-516,672-690,748-753〕
- GAS manifestでは `spsheet-gas-v1` の形式，ファイル数200件まで，1ファイル1,000,000バイトまで，重複・衝突する相対名，親フォルダのリンク，manifest内のダイジェストとの不一致を拒否し，`references` を統合する（manifestに掲載されたファイルの参照だけが対象）．manifest自体は全ファイルと参照の集約ファイルのため，1ファイル上限とは別に200,000,000バイトまでとし，個別の共有ファイルは従来どおり1,000,000バイトまでとする（集約に1ファイル上限を適用すると，最大世代の正当なmanifestを拒否してしまう）．参照はAPIごとにタブ・範囲・名前付き範囲・Driveファイル・URLを区別する．manifestの `resolved` は共有時点の仮名索引との一致も含むため台帳の解決とは区別し，台帳の `resolved` はmanifestのブック・対象表記から静的に特定できたかどうかで決め，元の値は `detail.manifest_resolved` に根拠として残す．未確認の対象表記（〈未解決…〉）は未解決のままとし，欠落とはみなさない．実行側の記録との照合は行わないため，その確認は先に `request gas --verify` で済ませる．〔コード: read/dependencies.py の load_gas_manifest〕
- 出力は `spsheet-dependencies-v1` で，`dependencies`，次の調査を促す `proposals`，入力情報の `sources`，制約の `limits` を含む．各入力には通し番号付きの `source_id`（`python-repo:1` など）を付け，依存行にも同じ値を残すため，同名ファイルでも出所を特定できる．絶対パスは含まれず，ソース名はフォルダ名・ファイル名だけである．提案は実行しない．実IDのブックで構造が不足し，限定開示の入力がない場合は `request-structure` を，実IDで未解析の数式がある場合は今回だけ詳細開示を求める `request-structure-detail` を提案する．仮名のブック，短いID，動的に決まるタブやブック，未解決・曖昧な参照，設定内の問題には依頼コマンドを作らず `manual-check` を提案する．限定開示の構造だけがある場合は実IDとの対応を推測せず入力不足として手動確認にする．鍵付き仮名のブックとタブが入力構造に一致する参照（Python・GAS）には提案を作らない．構造の `IMPORTRANGE` の範囲は数式のある元のセルで参照先のタブ名を含まないため，ブックだけを照合する．番号付き仮名は入力文書の範囲だけとし，実IDとの対応は推測しない．構造にないタブは，仮名タブは仮名の一覧と，実名は詳細開示と直接取得した構造（`disclosure` なし）の場合だけに判定し，マスク生成形式の鍵付き仮名（ブック10桁・タブや名前付き範囲24桁の16進）がある入力では実名を判定しない．実名かどうかは入力時に一度だけ判定し，参照ごとの判定ではタブを走査しない．一覧には概要のタブも含めるため，タブ一覧が部分的な結果でも判定できる．`sheet_ref` などの未確認の参照先は欠落とみなさない．数式セルでは，動的 `INDIRECT` や未解決 `IMPORTRANGE` が `dependencies`・`dynamic_references`・`formula_analysis_issues` に重なって現れても，同一原因の行は1件にまとめ，提案も重複させない（未解決 `IMPORTRANGE` は元のセルの範囲と警告を残したインポート行に集約し，連結式と `INDIRECT` の併用など複数原因のセルでは動的行に警告を残して原因を失わず，独立した参照や別の未解決原因の行は保持する）．番号付き仮名（`<spreadsheet-1>`，`シート1` など）は文書固有のため入力ごとに区別し，同じ表記の別ブックを重複として拒否しない（同一文書内の重複は従来どおり拒否する）．詳細開示の `シート1` などは仮名ではなく実名として扱い，詳細インベントリの実タブ名と照合する．`resolved` は静的に特定できたことを表し，タブの存在確認を意味しないため，名前が静的に判明している欠落タブには `resolved=True` でも `manual-check` 提案が出る．`summary.unresolved` は依存行のうち未解決の件数で，`manual-check` を含む確認提案の件数（`summary.proposals`）とは別に数える．GASの `insertSheet`（新規タブ作成）・`getFileById`・`getFolderById`（Driveファイル）・`getRangeByName`（名前付き範囲）はタブの欠落と同一視せず，それぞれの確認を提案する．Pythonの `add_worksheet`・`insert_sheet` も新規タブの作成であり，既存タブの欠落としない．ただし構造が入力にない実IDのブックでは，作成や未解決の範囲の確認とは別にブックの取得提案を残す．作成直後のタブへの書込（`created_sheet`）も既存タブの欠落とせず，動的な範囲の参照はタブ名ではなく範囲が特定できない旨を提案する．タイトルでブックを開く参照はタイトルからIDを推測せず対象ブックの確認を，インデックスやタブIDでタブを選ぶ参照はタブ名を特定できない旨の確認を提案し，タブ名が動的に決まる参照とは区別する．PythonでIDが環境変数から決まる場合は，値ではなく名前を理由に添える．取得は既存の依頼で人が決め，台帳を作り直して再解析する．台帳は開示の根拠にせず，対象の原典を人と確認する．静的に解決できた参照も，実行時の値を保証するものではない．台帳には資料中のID・タブ名・範囲がそのまま入る場合があるため，共有する前に確認する．〔コード: read/dependencies.py の _proposals，build_ledger〕

## 5. 回帰テスト
<!-- section: read-tests -->

spsheet の読み取り変更は保存後の利用先まで確認する．各リンクが対象テストの出所である．〔コード: tests/test_publication.py，tests/test_gas.py，tests/test_formula.py，tests/test_typed_results.py〕

- [数式](../../tests/test_formula.py)と[構文](../../tests/test_sheets_syntax.py)で，引用文字列，動的参照，不完全な式を確認する．共有するブック索引を使っても，正規形・参照・依存情報が共有しない場合と同じことを合成データで確認する．
- [構造](../../tests/test_structure.py)で，`--header` の `sheet_id:` 形式を受け付け，実際のタブ名を引用して取得することを確認する．
- [セル出力](../../tests/test_cell_exports.py)，[セル確認](../../tests/test_review_cells.py)，[正規表現検索](../../tests/test_regex_search.py)，[機械向け結果](../../tests/test_typed_results.py)で，仮名の再現性と移出入，AI提案の選択・仮名化，競合時の判断，無視切替とUndo/Redo，照合失敗時のロールバック，選択範囲，見送り・却下位置，結果の参照情報を確認する．あわせて[ヘッドレス取得](../../tests/test_cell_review_headless.py)で，可視タイルだけを先に計画すること，検索と背景取得より可視取得が先行すること，取得と開示のモジュールがTkなしで読み込めることを確認し，[検索提案](../../tests/test_search_suggestions.py)で提案の検証を確認する．
- [公開](../../tests/test_publication.py)で，非公開準備中の許可取消しと公開後の記録失敗を分ける．
- [GAS](../../tests/test_gas.py)で，リンクを含む保存先への取り込み拒否，部分共有，解析不能なファイルの除外，詳細開示でも機密情報を伏せる処理，世代とファイルの照合を確認する．読み取り専用の登録解決で何も作らないこと，公開前の失敗では世代も保管用複製も残らないこと，公開後の失敗・名前変更の失敗・公開後の消失では照合用に残ること，ステージや保管用フォルダの衝突で既存フォルダを消さないこと，静的テンプレートが文字列と同じ判定になること，スクリプトレットで分割された秘密が結合値で伏せられること，画面なしのモジュールがTkinterとPygmentsなしで読み込めることを確認する．
- [GAS変更案](../../tests/test_gas_change.py)で，未登録の共有元への提案がフォルダも登録行も作らず，仮名生成情報がない案件では登録を作らないこと，候補の実体とダイジェストを1回の生成で作ることを確認する．
- [依存関係の台帳](../../tests/test_dependencies.py)と[Python参照](../../tests/test_python_refs.py)で，HEADのblobだけを読むこと，Pythonを実行しないこと，Git呼び出しに `--no-lazy-fetch` を付け未対応時は暗黙取得せず中止すること，サブフォルダの拒否，認証情報らしい明確な名前のファイルの除外と一般的な名前の走査，環境変数名だけを残し値は読まないこと，短いIDの未解決，複数範囲の分割，`resolved=True` の欠落タブへの確認提案，`source_id` の一意性と絶対パスを含まないこと，同じブックの複数世代の拒否，構造（設定式の`Resolved`を問題にしないこと，ピボット・名前付き範囲を含む）とGAS（対象種別の区別，上限・重複・親フォルダのリンク・ダイジェスト不一致の拒否）の統合，仮名を推測で対応付けない提案，提案が実行されないことを確認する．あわせて，同一セルの動的 `INDIRECT`・未解決 `IMPORTRANGE` の重複行と重複提案がないこと（独立した参照と別の未解決原因は保持する），GAS manifestの `resolved`（索引一致を含む）を台帳の静的特定と区別し未確認対象を欠落としないこと，番号付き仮名を入力別に区別して別ブックを重複拒否しないことと詳細開示の実名 `シート1` を仮名扱いしないこと，Pythonの新規タブ作成を欠落とせずタイトル開示とインデックス選択の提案文言が選定方法に合うこと，1ファイル上限を超える集約manifestを受け付けることを合成データで確認する．あわせて，鍵付き仮名のブックとタブ（IMPORTRANGEはブックのみ）が一致するときに入力不足を提案せず番号付き仮名を入力境界の内側だけに閉じること，直接取得の構造を実名として欠落判定しマスクされた入力では実名を判定しないこと，`insertSheet` や未解決の範囲でも実IDブックの提案を残すこと，実 `formula_groups` から複合原因の動的警告を保持すること，作成直後のタブへの書込を欠落とせず，APIの動的範囲（タブも範囲もNone）とworksheetの動的タブの理由を区別し，`シート_売上`のような実名タブがあっても欠落判定を保ち，IMPORTRANGE単独の動的警告をインポート行に残すことを合成データで確認する．あわせて[構造圧縮](../../tests/test_compact.py)でタブ名と座標を分けて範囲の形状を区別すること，`GridRange` が単一セルとして記録されないこと，未解決タブの `grid_range` が残ること，出力先の親フォルダを作らずリンク切れの出力先を走査前に拒否することを合成データで確認する．
