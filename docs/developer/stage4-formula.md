# 第四次受入監査 R8 数式解析の修正記録

## 変更

- `Analysis` の反復構文木走査で，A1セル範囲の名前付き範囲端点を一度記録する．名前解決は式ごとの `BoundFormula` 作成時に行い，深い関数ごとに部分構文木を再走査しない．600段のネストでも依存抽出がPythonの再帰上限に依存しない．
- 不変の `WorkbookCatalog` からシート名，名前付き範囲，テーブル名の正規化索引を構築し，最大32個までカタログ値ごとに再利用する．異なるカタログは別キーになる．
- 正規化，参照の束縛，依存関係，グループ化で同じ `Analysis` と `BoundFormula` を使う．旧 `_dependencies_analysis` による独立した意味解釈を除き，`dependencies()` も同じ束縛結果を返す．
- 名前付き範囲，テーブル，局所LET変数，動的参照，曖昧・未解決状態の既存契約を維持する．名前束縛のないR1C1式，Google固有の未確定意味論，未知の動的参照先を確定扱いしない．

## 回帰試験

`tests.test_formula` と `tests.test_sheets_syntax` は，構文・束縛・参照，R1C1，名前空間，動的式，壊れた式を検査する．新規試験は600段ネストの依存抽出と，500名称を含む異なるカタログの索引分離・再利用を検証する．`tests.test_structure` と `tests.test_gas` も数式出力と利用者互換性の回帰確認に含めた．

Windows，CPython 3.14の既存仮想環境で以下が成功した．

```text
python -m unittest tests.test_formula tests.test_sheets_syntax tests.test_structure tests.test_gas
Ran 99 tests in 3.080s
OK (skipped=1)
```

skipは既存の表示環境依存試験1件であり，数式試験は実行された．600段ネストの独立再現プローブも依存結果を返し，`RecursionError` は発生しなかった．

## 同一環境での性能比較

`benchmarks/formula_catalog.py` は同じ合成カタログと式5,000件を7回処理し，中央値を報告する．実データ，API接続，認証情報を使わない．Windows NT 10.0.29716，CPython 3.14.10，Tk 9.0.4，現行仮想環境で，同じスクリプトを次の3ソースに対して実行した．

| ソース | 200タブ・500名称・5,000式，中央値 |
|---|---:|
| 基準 `06887962` | 27.169 ms |
| 監査対象 `5ea19a28` | 1,191.000 ms |
| 今回の修正 | 57.649 ms |

監査対象より約20.6倍速く，基準より約2.1倍遅い．基準は新しい参照束縛，曖昧性分類，型付き参照を行わないため，この差を同一機能の純粋な性能退行とはみなせない．今回の変更は監査対象のカタログ全走査を除去し，新意味解析を保ったまま同ケースの時間を大幅に短縮する．測定はローカルの単一Windows環境の合成fixtureであり，Google Sheetsの応答時間を示さない．

再実行は各コミットのcheckoutルートで以下を行う．

```text
uv run --locked --no-sync python benchmarks/formula_catalog.py
```

## 残る意味上の範囲

数式の計算や再計算は行わない．Google固有の意味が確定できない式は曖昧，動的，未解決または未対応として保持する．Googleの実ブックにおける未確定意味論は別途確認が必要である．
