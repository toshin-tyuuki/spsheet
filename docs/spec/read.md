---
generated_by: system-spec-writer
system_id: spsheet
doc_type: spec
profile: system
mode: analysis
status: draft
created: 2026-12-17
updated: 2026-12-17
settings: ../../spec-settings.yaml
unit: read
---

# spsheet / read — 数式解析，開示，公開証跡

[本編](SPEC.md)の「モジュール詳細」の分冊．出所の短縮パスは「ファイル・コンポーネント一覧」，BR番号は「業務ルールと権限」を参照する．

## 1. 依頼と構造取得
<!-- section: read-entry -->

spsheet の読み取りパッケージの配布名は `spsheet-read`，Pythonのモジュール名は `spsheet_get` である．`spsheet-read` と `spsheet-get` の入口はそれぞれ `cli.read_main` と `cli.main`．`request._submit` は `execution.read_request` で引数を確認し，直接実行では解析済み引数，転送時は種別と元の引数列を渡す．〔コード: packages/spsheet-read/pyproject.toml，read/cli.py，read/request.py:50〕

[構造抽出](../../packages/spsheet-read/src/spsheet_get/structure.py)では，メタデータだけ取得できたタブと，グリッドの抽出を完了したタブを区別する．タブの種類，行数・列数，識別情報を取得できなかったときに，そのタブを空とみなすと，依存関係の欠落を検出できなくなる．〔コード: read/structure.py:257，read/grid_read.py:7〕

- `GridReadSpec` はブック，タブIDと名前，半開区間の矩形，取得項目，観測単位を保持する．応答に対象ブックの GRID タブが一つ，データブロックが一つだけ含まれることを確認する．開始位置が指定と一致し，右端・下端を超えていなければ，末尾のセルが省略されていても受け付ける．〔コード: read/grid_read.py:15,40〕
- `grid_payloads` は行数の指定があればその単位で分割し，指定がなければ全行を一括取得する．500行を超えるタブで分割対象のエラーが起きた場合は500行ずつ取得する．ただし HTTP 503 では分割前にもう一度一括取得を試し，再び分割対象のエラーが出た場合に限って分割する．〔コード: read/structure.py:181〕
- `compact.to_v2` は従来形式の構造を版2へ変換する．`show` は表示，`review_output` は共有前の確認，`check` は既定形式の判定を担当する．形式検査だけでは公開証跡を確認できない．〔コード: read/compact.py:433，read/cli.py，read/check.py，read/cell_exports.py:278〕

## 2. 数式の解析と集約
<!-- section: read-formula -->

spsheet は数式を実行せずに構文を解析し，参照先と依存関係を抽出する．〔コード: read/syntax.py，read/formula.py，read/structure.py:220〕

| 段階 | 入力 → 出力 | 注意点 |
|---|---|---|
| 構文解析 | 数式，ロケールの小数点方式 → トークン，呼出し，束縛，警告 | `sheets.lark` と `functions.txt` を使用．10,000文字超は `formula_too_long` |
| 参照解決 | 解析結果，位置，タブID，名前とカタログ → `BoundFormula` | `Resolved`，`Ambiguous`，`Unresolved`，`Dynamic` を区別 |
| 依存情報 | `derive` → タブ，外部参照，動的参照，未解決件数，警告 | 未解析と依存先なしを区別 |
| 集約 | 正規形，トークンの種類と並び，参照の種類・同一性・相対位置・解決状態 → 件数，範囲，代表式 | 正規形がない場合は位置をキーに含め，別セルとまとめない |

〔コード: read/formula.py:30,145,336,498，read/structure.py:220，read/syntax.py〕

同じ列で1行ずつずれた相対参照は，正規形と参照情報が一致すれば一つのグループにまとまる．文字列中のタブ名や動的参照を静的な参照として扱うと，[write](write.md) のグループ判定にも影響する．〔コード: tests/test_formula.py，write/changes.py:1161〕

## 3. 公開ファイルの生成と照合
<!-- section: read-publication -->

spsheet の公開物は種別により保存先と再利用方法が異なる．以下のパスは案件からの相対位置を示す．BR-004～BR-010 を参照する．〔コード: read/publication.py:26〕

| 種別 | 位置・形式 | 作成と利用 |
|---|---|---|
| 構造 | `data/` の構造JSON | 開示水準に応じて `redact` が変換．同一案件で仮名を共有 |
| 見出し・セル | `shared/` の選択結果 | 値の型，値，表示値，出所，座標を区別．版2は観測期間や仮名化情報を格納可能 |
| GAS | `sources/対象/releases/世代` | JavaScript，マニフェスト，HTMLを区別して処理．共有世代のファイル集合とダイジェストを検証 |

〔コード: read/redact.py，read/cell_selection.py:255，read/gas_redact.py:983，read/gas.py:516,568〕

[Publication](../../packages/spsheet-read/src/spsheet_get/publication.py) は次の順で永続化する．この順序がファイルとDBの間で障害が起きた場合の照合点になる．〔コード: read/publication.py:42–89，read/execution.py:790〕

1. 公開先と内容のSHA-256を含む参照を検査し，公開予定の記録 `PENDING` と試行 `VISIBLE_UNCONFIRMED` を同一トランザクションで確定する．
2. 次の書込トランザクションで保存先と権限を再検査してから公開処理を呼び出す．公開開始と完了は別のフラグで記録する．
3. `complete` で試行と公開記録を更新する．公開済みで記録に失敗した場合は `published_unrecorded`，公開されたか確認できない場合は `publication_unknown` を返すことがある．
4. `verify_shared` は登録済みのファイルを読み，ブックと形式を検査し，現行形式では案件・位置に対応する単一の確定記録と内容・種別を照合する．旧形式には公開意図がなく，既存の登録記録だけを使う経路がある．〔コード: read/cell_exports.py:278〕

構造の限定開示では既知の項目から出力を組み立て，予期しない項目は落とす．項目を追加するときは抽出側と限定開示側を別々に確認する．共有済みセルを取り込む際は観測期間などを引き継ぐため，構造の取得日時と値の観測日時が異なることがある．構造の公開後に仮名索引の保存が失敗すると部分成功になる．〔コード: read/redact.py の limited，read/execution.py:142〕

GASの世代記録と共通の試行記録は別である．非公開の作業領域でマニフェストとファイル集合，アクセス権を検証し，保管用の複製を作る．世代を `READY` として登録し，共通の公開処理でディレクトリ名を変更する．公開先を再検査し，原本と対応付けた記録を残してから有効世代を切り替える．名前変更後の例外では，旧世代が有効なままでも新しいファイルが見える可能性がある．〔コード: read/gas.py:595–638，read/cell_exports.py:147〕

## 4. 回帰テスト
<!-- section: read-tests -->

spsheet の読み取り変更は保存後の利用先まで確認する．各リンクが対象テストの出所である．〔コード: tests/test_publication.py，tests/test_gas.py，tests/test_formula.py，tests/test_typed_results.py〕

- [数式](../../tests/test_formula.py)と[構文](../../tests/test_sheets_syntax.py)で，引用文字列，動的参照，不完全な式を確認する．
- [セル出力](../../tests/test_cell_exports.py)と[機械向け結果](../../tests/test_typed_results.py)で，人が選んだ範囲と返却参照を確認する．
- [公開](../../tests/test_publication.py)で，非公開準備中の許可取消しと公開後の記録失敗を分ける．
- [GAS](../../tests/test_gas.py)で，解析不能なファイルの除外，詳細開示でも機密情報を伏せる処理，世代とファイルの照合を確認する．
