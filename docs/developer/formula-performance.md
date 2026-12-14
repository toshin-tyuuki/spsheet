# 数式解析パイプラインの性能測定

## 測定条件

基準はコミット `c94c1a2` の旧実装，新実装はLark 1.3.1を組み込んだ実装である．Windows x64，AMD Ryzen 9 7900，CPython 3.14.10，uv管理の環境で測定した．各処理を5回実行し，中央値を記録した．外部サービスと実シートは使わず，構造抽出はモック応答を使った．

ベンチマークは合成数式の集約・依存抽出，生成された数式群の限定開示，および通常ケースでの `structure.extract` を測る．単独処理のメモリ値はPythonの `tracemalloc` によるピークで，プロセス全体のRSSではない．数式の計算やGoogle API通信時間は含まない．

## 結果

| 合成ケース | 件数 | 旧実装 | Lark実装 | Lark側のピーク割当量 |
| --- | ---: | ---: | ---: | ---: |
| 通常の4系列，集約・依存抽出・限定開示 | 20,000 | 0.433秒 | 1.454秒 | 5.82 MB |
| 入れ子の多い数式，集約・依存抽出・限定開示 | 2,000 | 0.086秒 | 0.513秒 | 0.44 MB |
| 不正な数式，集約・依存抽出・限定開示 | 2,000 | 0.049秒 | 0.189秒 | 3.62 MB |
| 約9 KBの数式，集約・依存抽出・限定開示 | 4 | 0.0087秒 | 0.181秒 | 6.85 MB |
| 同一の数式群を20,000セルに展開 | 20,000 | 0.291秒 | 0.906秒 | 4.16 MB |

通常ケースでは集約と依存抽出が旧実装の0.407秒から1.431秒へ増加した．限定開示は0.0247秒と0.0247秒でほぼ同等だった．構造抽出は別の入力で，主タブ20,000式の半数が同一の `IMPORTRANGE` であり，キャッシュが効く．追跡先に1式ある．モック応答からJSON出力までの構造抽出全体は，旧実装0.383秒，新実装0.441秒となり，約15％増加した．

複雑式と不正式では処理時間が約3.9～6.0倍となった．特に約9 KBの式は1式あたりの時間とメモリが大きい．通常の数式群に対する構造抽出全体では絶対差が約0.058秒だったが，長大式の扱いは別途改善・評価が必要である．

検査用文字列を埋め込んだケースで`PRIVATE_CANARY` が限定開示出力に残らないことを確認した．不正式では新実装が式全体を伏せ，解析警告をセルごとに記録した．これは合成ケースでの確認であり，未知の構文すべてに対する安全性証明ではない．

## 再現

作業ツリーで通常ケースを実行する．

```powershell
uv run --locked --no-sync python benchmarks/formula_pipeline_benchmark.py --profile normal --count 20000 --repeats 5
```

複雑式，不正式，長大式，反復式を個別に測る場合は，次を実行する．

```powershell
uv run --locked --no-sync python benchmarks/formula_pipeline_benchmark.py --profile complex --count 2000 --repeats 5
uv run --locked --no-sync python benchmarks/formula_pipeline_benchmark.py --profile malformed --count 2000 --repeats 5
uv run --locked --no-sync python benchmarks/formula_pipeline_benchmark.py --profile long --count 4 --repeats 5
uv run --locked --no-sync python benchmarks/formula_pipeline_benchmark.py --profile repetitive --count 20000 --repeats 5
```

旧実装は `c94c1a2` からパッケージソースを一時ディレクトリに展開し，そのディレクトリを `PYTHONPATH` の先頭にして同じコマンドを実行した．作業ツリーは変更していない．

## 解釈上の制約

- 数式は合成した5種類のケースであり，実際のブックにおける分布を代表するとは限らない．
- `structure.extract` はモックAPI応答を使うため，通信待ちや大規模シートの分割取得は測定していない．
- 処理時間は特定のWindows機での実行結果である．別のCPU，Python版，運用時のキャッシュ状態では変動する．
- ピークメモリはPython管理下の割当量であり，Larkの内部オブジェクトやプロセス全体の常駐メモリ比較には使えない．
- 長大式は現行上限の10,000文字未満で試験した．正当な長大式の本番分布は未確認である．

長大式の時間・割当量が支配的になるブックでは，解析器の走査・中間表現の保持を見直す必要がある．
