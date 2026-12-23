# 数式解析と合成ベンチマーク

数式の構文を解析し，ブックから取得したタブ名や名前付き範囲などの一覧（カタログ）を使って参照先を特定する．その結果は，依存関係の抽出，正規化，グループ化と，シート名や文字を伏せる場合の処理に使う．構文を解析できても，Google Sheetsでの計算結果や式の意味が確定するとは限らない．

## 解析契約

1. [sheets.lark](../../packages/spsheet-read/src/spsheet_get/sheets.lark) と [syntax.py](../../packages/spsheet-read/src/spsheet_get/syntax.py) が構文木と位置付きの Analysis を作る．明示的なスタックで木を走査する．
2. `formula.bind` は解析結果から，参照の種類，用途，範囲，相対アンカー，カタログ上の解決状態を含む `BoundFormula` を作る．正規形は `BoundFormula.normal_form` に格納し，依存関係は `formula.derive` で取り出す．
3. カタログはブックを読み取るたびに作る．タブ名，名前付き範囲，テーブル名が重複して参照先を絞れない場合や，参照先の存在を確認できない場合は，解決済みとしない．別のブックや別の時点で取得したカタログのキャッシュは使わない．
4. 参照先を解決できない式，解決先が曖昧な式，動的な式，未対応または不正な式は，他の式とグループ化しない．警告はあらかじめ定義した分類ごとに `formula_analysis_issues` に記録する．解析警告がある式や未知の文字列を含む式は，シート名や文字を伏せる場合は，その式も伏せる．

Google Sheetsの公開資料で意味を確認できない式は，推測で解釈しない．実装が受理する構文とGoogle Sheets上での意味の根拠は，[公開資料だけでは確定できない事項](sheets-syntax.md)を参照する．

## 合成ベンチマーク

測定条件を再現する入力生成とベンチマークは [formula_pipeline_benchmark.py](../../benchmarks/formula_pipeline_benchmark.py) にある．合成数式のグループ化，依存関係の抽出，シート名や文字を伏せる処理を計測する．通常プロファイルでは，モック応答を使った構造抽出も測る．外部サービスや実データには接続しない．

| プロファイル | 式の数 | 主な入力 |
|---|---:|---|
| normal | 20,000 | 4系列を均等に繰り返す式 |
| complex | 2,000 | 条件式，範囲，絶対・相対参照，入れ子関数 |
| malformed | 2,000 | 構文不正の式 |
| long | 4 | 約9 KBの式 |
| repetitive | 20,000 | 同一形の範囲式 |

各プロファイルは5回測定し，中央値を比較する．通常入力の実行例を示す．

```powershell
uv run --locked --no-sync python benchmarks/formula_pipeline_benchmark.py --profile normal --count 20000 --repeats 5
```

他のプロファイルでは `--profile complex --count 2000`，`--profile malformed --count 2000`，`--profile long --count 4`，`--profile repetitive --count 20000` を指定する．各プロファイルで `--repeats 5` を使う．

出力には，グループ化と伏せる処理の時間，合計時間，式数，出力バイト数，`tracemalloc` で測定した1回の実行中のメモリ割り当て量の最大値を示す．この値とプロセス全体の常駐メモリ量（RSS）は測定範囲が異なる．通常プロファイルの構造抽出時間はモックAPIで測り，通信時間を含まない．入力件数や実行環境，条件が異なる結果は，絶対時間だけで比較しない．

`--locked --no-sync` を付けて実行すると，ロック済みの環境を使い，依存関係の同期を行わない．ベンチマークは外部サービスに接続しない．関連する評価スクリプトを示す．

| スクリプト | 用途 |
| --- | --- |
| [formula_pipeline_benchmark.py](../../benchmarks/formula_pipeline_benchmark.py) | 5プロファイルの数式グループ化とシート名や文字を伏せる処理，モック構造抽出の総合測定 |
| [structure_benchmark.py](../../benchmarks/structure_benchmark.py) | モックAPIによる構造抽出パイプラインの測定（テスト・総合測定と共用） |
| [formula_catalog.py](../../benchmarks/formula_catalog.py) | 多数のタブ・名前付き範囲を持つカタログ束縛の測定 |
| [gsformula_compare.py](../../benchmarks/gsformula_compare.py) | オフライン構文コーパスに対する受理・拒否・正規化の照合 |

## 関数一覧の更新

開示可能な組込み関数名は [functions.txt](../../packages/spsheet-read/src/spsheet_get/functions.txt) で管理する．更新時はGoogle公式の[関数一覧](https://support.google.com/docs/table/25273?hl=en)を確認し，[数式構文テスト](../../tests/test_sheets_syntax.py)を実行する．一覧にない名前は，Google公式の説明ページで組込み関数と確かめられた場合に限り，そのURLをコメントに書いて登録する．確かめられない名前は独自関数等と区別できないため，登録しない．組込み名の開示判定と静的参照を決められるかどうかは別に扱う．
