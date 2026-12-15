# 数式解析と合成ベンチマーク

数式は構文を解析し，参照をブックの観測済みカタログへ束縛してから，依存の抽出，正規化，グループ化，限定開示に使う．構文上の受理は，Google Sheetsでの計算結果や意味の確定を保証しない．

## 解析契約

1. [sheets.lark](../../packages/spsheet-read/src/spsheet_get/sheets.lark) と [syntax.py](../../packages/spsheet-read/src/spsheet_get/syntax.py) が構文木と位置付きの Analysis を作る．明示的なスタックで木を走査する．
2. formula.bind は一つの解析結果から参照の種類，用途，範囲，相対アンカー，カタログ上の解決状態を含む BoundFormula を作る．derive は同じ束縛から依存と正規形を得る．
3. カタログはブックと読取時点に結び付けて作る．タブ名，名前付き範囲，テーブル名の衝突や，存在を確かめられない参照を解決済みとしない．キャッシュは解析単位のデータであり，他ブックや別の観測時点に流用しない．
4. 未解決，曖昧，動的，未対応，不正な式は正常な式とグループ化しない．固定カテゴリの警告を formula_analysis_issues に残す．解析警告や未知の文字列を含む式は限定開示で伏せる．

Google Sheetsの公開資料から確定できない意味は推測で補わない．実装が受理する構文とGoogle上の意味の根拠は[公開資料と未確定事項](sheets-syntax.md)を参照する．

## 合成ベンチマーク

再現用の入力生成と測定は [formula_pipeline_benchmark.py](../../benchmarks/formula_pipeline_benchmark.py) にある．合成数式のグループ化・依存抽出と限定開示を計測し，通常プロファイルではモック応答を使った構造抽出も測る．外部接続や実データは使わない．

| プロファイル | 式の数 | 主な入力 |
|---|---:|---|
| normal | 20,000 | 4系列を均等に繰り返す式 |
| complex | 2,000 | 条件式，範囲，絶対・相対参照，入れ子関数 |
| malformed | 2,000 | 構文不正の式 |
| long | 4 | 約9 KBの式 |
| repetitive | 20,000 | 同一形の範囲式 |

各プロファイルは5回測定し，中央値を比較する．例として通常入力は次のとおりである．

```powershell
uv run --locked --no-sync python benchmarks/formula_pipeline_benchmark.py --profile normal --count 20000 --repeats 5
```

complex と malformed は --count 2000，long は --count 4，repetitive は --count 20000 を指定する．いずれも --repeats 5 を付ける．

出力ではグループ化，限定開示，合計時間，式数，出力バイト数と tracemalloc による単一実行のピーク割当を区別する．この値はプロセス全体のRSSではない．通常プロファイルの構造抽出時間はモックAPIの測定であり，通信時間を含まない．入力件数・環境・実行条件が異なる結果を絶対時間だけで比較しない．

`benchmarks/` には現行の性能・構文評価に使う次の4本を置く（いずれも `--locked` で外部接続なしに実行できる）．

| スクリプト | 用途 |
| --- | --- |
| [formula_pipeline_benchmark.py](../../benchmarks/formula_pipeline_benchmark.py) | 5プロファイルの数式グループ化・限定開示・モック構造抽出の総合測定 |
| [structure_benchmark.py](../../benchmarks/structure_benchmark.py) | モックAPIによる構造抽出パイプラインの測定（テスト・総合測定と共用） |
| [formula_catalog.py](../../benchmarks/formula_catalog.py) | 多数のタブ・名前付き範囲を持つカタログ束縛の測定 |
| [gsformula_compare.py](../../benchmarks/gsformula_compare.py) | オフライン構文コーパスに対する受理・拒否・正規化の照合 |

## 関数一覧の更新

開示可能な組込み関数名は [functions.txt](../../packages/spsheet-read/src/spsheet_get/functions.txt) で管理する．更新時はGoogle公式の[関数一覧](https://support.google.com/docs/table/25273?hl=en)を確認し，tests/test_sheets_syntax.py の登録一覧テストを実行する．一覧にない名前は独自関数等と区別できないため，登録しない．組込み名の開示判定と静的参照を決められるかどうかは別に扱う．
