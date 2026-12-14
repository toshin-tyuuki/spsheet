# Google Sheets用の数式文法を使った比較

2026-12-14に，[tree-sitter-gsformula 0.5.0](https://github.com/colinperel/tree-sitter-gsformula/tree/30cf90447f1b79a967348e2d3169972a844d753a) と [tree-sitter 0.27.0](https://pypi.org/project/tree-sitter/0.27.0/) をWindows x64，CPython 3.14.10で評価した．比較対象は移行前の正規表現による解析器（`c94c1a2`）である．採用した[Lark版の設計と制約](formula.md)は別にまとめた．

## 構文の判定

旧実装は `dependencies` の `unparsed` が偽なら受理と数えた．Tree-sitterではエラーや欠落のない構文木に名前付きの直下ノードが一つあることを求めた．上流の文法は編集中の空入力も許すため，この条件で `=` 単独を除いた．

| 構成 | 正常例の受理 | 不正例の検出 |
| --- | ---: | ---: |
| 旧実装 | 15 / 18 | 6 / 9 |
| 旧実装の警告時のみTree-sitter | 18 / 18 | 6 / 9 |
| 単純なセル参照と一部の `SUM` だけ旧実装，ほかはTree-sitter | 18 / 18 | 9 / 9 |
| 全式をTree-sitterで解析 | 18 / 18 | 9 / 9 |

正常例には `LET`，`LAMBDA` の即時呼出し，省略引数，配列，`QUERY` などを含めた．旧実装が未解析とした3式は `=SUM(Table1[点数])`，`=Table1[[#HEADERS],[氏名]:[点数]]`，`=Table1[資料].[file name]` である．Tree-sitterではテーブル列やチップの属性など，期待した種類のノードも確認した．旧実装が警告を返さなかった不正例は `=A1+*B1`，`=A1 B2`，`=1.2.3` だった．

[既存の17テスト](../../tests/test_formula.py)を旧実装で実行し，走査した844種類の式から10,000文字を超える負荷試験用の5式を除いた．839式のうち831式は双方が受理し，5式は双方が拒否した．差があった3式は次のとおり．

- 101文字のシート名を含む2式は，引用符の有無にかかわらず文法が受理した．spsheet側の長さ検査を残す．
- エラー値を列挙する1式は文法が拒否した．単独の `=#LOADING...` でも再現した．未知の式を依存先なしと扱わず，未解析のまま保持する．

839式のうち800式は4系列を行方向に展開したものなので，一致率を一般の数式の正解率とはみなせない．小数点がコンマの `=IF(A1;1,5;0)` は上流の対象外であり，別枠で測った．

## 正規化と開示の確認

- 位置をC2とする6例を期待値と照合した．旧実装では `=SUM(B2:C$3)` の終点が `C[0]$3` になった．両端を個別のセルとして扱う試作では `R3C[0]` になった．この差だけで誤集約が起きるとは確認していない．
- `=IF(A1,,"x")` と `=IF(A1,"","x")` はどちらの処理でも別の式として残った．試作では，参照以外の部分を元のUTF-8バイト列から復元した．`LOG10` は文法上，関数位置でも参照ノードになり得るため，呼出し内の役割を確認した．
- 旧実装では `=SUM(Table1[点数])` の列名「点数」が限定開示に残った．Lark版ではテーブル名と列名を別々に置換する．[回帰テスト](../../tests/test_sheets_syntax.py)でセル，入力規則，条件付き書式の出力を検査する．

## 静的な参照処理の速度

[4系列の合成式](../../benchmarks/formula_benchmark.py)20,000件で，各式の正規化結果と直接参照するタブ名を比較した．実行順を各回で入れ替え，5回の中央値を示す．

| 構成 | 20,000式の処理時間 |
| --- | ---: |
| 旧実装 | 0.3761秒 |
| 単純な5,000式は旧実装，残りはTree-sitter | 0.3310秒 |
| 全式をTree-sitterで解析 | 0.3020秒 |

全構成で20,000件の出力が一致し，4グループにまとまった．試作も座標の変換には既存の関数を使う．旧実装は `dependencies` 全体を実行する一方，試作側は静的なタブ参照だけを取り出す．動的参照や外部参照の解決，マスキング，範囲集約を含む処理全体の優劣は未確定である．

## 再現手順

上流には[Pythonバインディング](https://github.com/colinperel/tree-sitter-gsformula/tree/30cf90447f1b79a967348e2d3169972a844d753a/bindings/python)と生成済みのCソースがある．文法のPyPI配布は確認できなかった．上流のMITライセンスとビルド処理を確認し，uv 0.13.15で `cp310-abi3-win_amd64` のwheelを作成して読み込んだ．他のOSやCPUでのビルドと配布は未検証．

[本番文法の検査手順](lark.md#本番文法の検査)では上流のテストデータだけを読み，Tree-sitterを実行しない．

## 構文解析で確定できる範囲

[テーブル参照](https://support.google.com/docs/answer/15637642?hl=en)の列が存在するかを確認するには，列名とテーブル定義の照合が必要になる．試作では名前付き範囲，変数の有効範囲，動的参照先を解決していない．`QUERY` の第2引数は文字列として扱った．

<a id="formualizer"></a>
## formualizer 0.17.1の互換性試験

2026-12-14にWindows x64，CPython 3.14.10で[PyPIのwheel](https://pypi.org/project/formualizer/0.17.1/#files)を一時フォルダに導入した．Python配布物のメタデータは `License-Expression: MIT` で，MITとApacheの両ライセンス文書が同梱されていた．

formualizerは文字列の位置や省略引数を扱えるが，参照の種類と範囲を正しく復元するにはSheets向けの追加処理が必要だった．

共通の正常例18件中17件を受理し，不正例9件中7件を拒否した．正常例の `=Table1[資料].[file name]` は拒否した．不正例の `=A1 B2` は空白を二項演算子，`=1.2.3` は参照として受理した．既存テストの上限内839式中834式を受理したが，不正例や境界値も含むため正解率には使えない．

### 構文木と参照の照合

| 試験対象 | 0.17.1で観測した結果 |
| --- | --- |
| 開放範囲 | `A2:A` と `A2:B` は `to_dict()` の参照文字列で区別できる．`collect_references` の `RangeRef.end` はどちらも `None` |
| 混合参照 | `B2:C$3` の終点は行固定・列相対 |
| テーブル | `Table1[点数]` のテーブル名と列指定を分離 |
| スマートチップ | `A2.[file name]` はテーブル名 `A2.`，列指定 `file name` の `TableRef` に誤分類．前回のTree-sitter文法もこの例を `table_reference` とし，`chip_field` を生成しない |
| 省略引数 | `IF(A1,,"x")` は `Omitted`，`IF(A1,"","x")` は空文字の `Literal`．フィンガープリントも異なる |
| 即時呼出し | `LAMBDA(x,x*2)(A1)` は `Call` の呼出し先が `LAMBDA`．参照一覧に変数 `x` が2回入る |
| 変数束縛 | `LET(x,A1,x+1)` の参照一覧は `x, A1, x`．ローカル変数の除外にはスコープの解決が必要 |
| 配列 | `{A1:A5,B1:B5}` は1行に2つの範囲参照を持つ |
| 累乗 | `2^3^2` は左結合．前回のTree-sitter文法は右結合．Google Sheets実機との照合は未実施 |
| 動的参照 | `INDIRECT("Data!A"&B1)` は連結式を保持し，参照一覧は `B1` のみ．実際の参照先は未確定 |
| エラー | `IFERROR(A1,#N/A)` と文字列 `"#N/A"` を使った式の `to_dict()` は一致．字句の種別は `Error` と `Text` で区別できる |
| 不正構文 | `=SUM(A1+)` は `ParserError` |

日本語を含む `=SUM(明細!A2:A,"値")` では，各トークンの開始・終了位置でUTF-8バイト列を切り出すと元の字句に一致した．Python文字列の添字としては扱わない．

20,000式を `parse` に渡した時間は5回の中央値で約25ミリ秒．構文木からの参照抽出，正規化，マスキングを含まないため，上の静的参照処理の測定値とは直接比較できない．

### 再現手順

[検査コード](../../benchmarks/formualizer_probe.py)はTree-sitterをインストールせずに実行できる．プロジェクトの依存関係を準備した後，ルートからPowerShellで実行する．

```powershell
$libs = Join-Path ([IO.Path]::GetTempPath()) ([guid]::NewGuid().ToString())
uv pip install --target $libs --only-binary :all: formualizer==0.17.1
$previous = $env:PYTHONPATH
try {
    $env:PYTHONPATH = $libs
    uv run --offline --locked --no-sync python benchmarks/formualizer_probe.py
} finally {
    $env:PYTHONPATH = $previous
}
```
