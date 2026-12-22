# 棚卸しの詳しい使い方

[フォルダを調べてAIに渡す](inventory.md)手順のほかに，Drive全体の一覧を作る，ファイルどうしの関係をたどる，名前やIDを見せずにAIに相談する，といった使い方をまとめる．先に[準備](inventory.md#1-準備する)を済ませ，リポジトリのルートで人が実行する．山括弧の部分は実際のIDやパスに置き換える．

## Drive全体の一覧を作る

`spsheet-auto inventory` の対話で，フォルダを空のまま進める．マイドライブと共有ドライブにあるスプレッドシートと独立型GASが一覧になる．ファイルの内容は取得しない．

- **依存関係の調査**を選ぶと，フォーム，スプレッドシート，GASをすべて読み，参照関係だけを記録する（既定は調べない）．本文は保存しない．
- 依存関係の調査中に中断すると，そこまでの結果を保存する．それより前に中断した場合や，Driveの一覧に失敗した場合は，何も保存しない．

## オプションを指定する

オプションを付けると，対話なしで実行する．

```text
uv run --locked --no-sync spsheet-auto inventory --folder <フォルダのURL> --script-ids-file <一覧ファイル> --reuse
```

| オプション | 内容 |
| --- | --- |
| `--folder` | 調べるフォルダのURLかID．省略するとDrive全体の一覧を作る |
| `--script-id` | 照合するscriptId（複数指定できる） |
| `--script-ids-file` | scriptIdを1行に1件書いた一覧ファイル（複数指定できる） |
| `--reuse` | 更新されていないスプレッドシートとGASを，前回の結果から引き継ぐ |
| `--credentials`，`--token`，`--output` | 認証情報，トークン，結果の場所（`~/.spsheet-auto/inventory/` の中だけ指定できる） |
| `--without-executions` | 実行状況を照合しない |

結果は `~/.spsheet-auto/inventory/inventory-<日時>.json` に保存される．既存のファイルは上書きしない．

### 前回の結果を引き継ぐ

`--reuse` は，関係を記録した最新の結果と更新時刻を比べる．中断したときや件数を区切って調べるときは，同じコマンドを繰り返せば残りから進む．フォルダを指定した対話では，自動で引き継ぐ．

- フォームは，回答先の変更が更新時刻に表れるとは限らないため，毎回取得する．
- 引き継ぐのは，同じフォルダ（指定しなかった場合はDrive全体）を調べた直前の1件の結果だけである．対象を減らして実行すると，次回に引き継げる関係も減る．
- 手元の構造JSONを使った結果からは引き継がない．
- 更新の直後は，Driveの更新時刻に変更が反映されていないことがある．確実に調べ直すときは `--reuse` を付けない．

## 要求する権限

| 権限 | 用途 | 要求するとき |
| --- | --- | --- |
| `drive.metadata.readonly` | ファイルの名前，親，更新時刻などの一覧 | 常に |
| `script.projects.readonly` | GASの親とタイトル，ソース | 常に（ソースの取得は，フォルダか対象を指定した場合だけ） |
| `script.metrics`，`script.processes` | GASの実行数，失敗数，最近の実行記録 | 実行状況を照合する場合 |
| `spreadsheets.readonly` | スプレッドシートの構造と数式 | フォルダか対象を指定した場合 |
| `forms.body.readonly` | フォームの設問と回答先 | フォルダか対象を指定した場合 |

権限は指定したファイル以外にも及ぶため，取得する対象はコマンドで絞る．

## 結果を見る

```text
uv run --locked --no-sync spsheet-auto inventory-results              # 保存した結果の一覧
uv run --locked --no-sync spsheet-auto inventory-results --latest     # 最新の結果の要約
uv run --locked --no-sync spsheet-auto inventory-results --search <文字列>  # 名前やIDで検索
```

結果ファイルのパスを付けると，その結果を対象にする．検索は大文字と小文字を区別しない．

- 指定したscriptIdは，親IDがあれば「ファイルに結び付いたスクリプト」，なければ「独立型」と記録される．取得に失敗したものは不明として扱う．
- 親IDが一覧のスプレッドシートと一致しないときは，ドキュメントなど別の親か，一覧の範囲外の可能性がある．
- Driveの検索が未完了だった結果には警告が出る．時間をおいて再実行する．
- Driveで見つかった独立型GASは，ファイルのIDがそのままscriptIdになる．次回 `--script-id` に指定すると，実行状況も照合できる．

## 対象を選んで関係を調べる

フォルダにまとまっていないファイルの関係を調べるときに使う．

```text
uv run --locked --no-sync spsheet-auto inventory --form-id <フォームID> --sheet-id <スプレッドシートID> --gas-id <scriptId> --without-executions
uv run --locked --no-sync spsheet-auto inventory --all-sheets --all-gas --max-targets 50 --reuse
```

| 指定 | 調べる内容 |
| --- | --- |
| `--form-id`，`--all-forms` | フォームの回答先のスプレッドシート |
| `--sheet-id`，`--all-sheets` | 数式などが参照するスプレッドシート |
| `--gas-id`，`--all-gas` | GASのソースに現れる参照．GASの実行や反映は行わない |
| `--max-targets N` | 詳しく調べる件数の上限．`--reuse` で引き継いだ対象は数えない．`0` では内容を取得しない |
| `--relations` | Drive上のフォームも一覧にし，指定したGASの親と照合する |
| `--structure-json <構造JSON>` | 手元の構造ファイルから参照を抽出する．仮名から実IDは推測しない |
| `--candidate-pages N` | 自分の実行履歴をNページまで調べ，GASの候補名と件数を示す．`--without-executions` とは併用できない |

各IDは繰り返し指定できる．`--form-id`，`--sheet-id`，`--gas-id` は `--folder` と併用できない．全件の指定は取得量が大きくなるため，少数のIDから始める．フォルダを指定しない場合，本文は保存しない．

- 上限で処理しなかった対象や取得に失敗した対象は，「参照なし」を意味しない．参照先は自動で追加取得しないので，必要なものは次回の対象に含める．
- `--candidate-pages` の候補は，同名でも同じGASとは限らず，実行履歴にないGASもある．候補名を手掛かりに，ダッシュボードでIDを確かめる．

対象ごとの成否は，結果ファイルの `relationChecks` に記録される．`received` はGoogleから取得できたか，`parsed` は解析できたか，`reused` は前回から引き継いだかを表す．中断した対象の `reason` は，未着手なら `interrupted`，取得の途中なら `interrupted_in_flight` で，後者は受信を確認した時点で `received` が `true` になる．中断時点で受信を確認できなければ `false` のままになる．解析が終わっていない本文は共有せず，再開時に取り直す．手元の構造JSONや引き継いだ対象は，今回取得していないため `received` が `false` になる．

## 関係をたどる

```text
uv run --locked --no-sync spsheet-auto inventory-results --trace <起点のIDまたは名前> --depth 2
```

起点から2段先までを表示する．`--depth` を省略すると，つながっている範囲全体をたどる．名前は一部だけでもよい．複数の対象に一致したときは候補が表示されるので，IDで指定し直す．

- フォームの関係は，フォームから回答先へデータが流れることを示す．`IMPORTRANGE` は，参照先から式のあるブックへデータが流れる．
- GASの読み書きは，コードから分かる候補であり，実際に実行されたことを示さない．親子関係や参照だけでは，読み書きの方向は決まらない．
- 同じGASプロジェクトのファイルは，最上位の定数や変数を共有しているものとして解析する．ファイルによって値が食い違う名前は未解決とする．
- `INDIRECT` や動的なIDなど，参照先を特定できないものは「未解決」と表示する．参照元が分からない関係は「参照元不明・未解決」と表示し，その先はたどらない．
- `IMPORTXML`，`IMPORTHTML`，`IMPORTDATA`，`IMPORTFEED` は関数名だけを示し，参照先のURLは記録しない．

<a id="関係をたどり必要な部分だけaiに渡す"></a>
## 名前やIDを見せずにAIに相談する

```text
uv run --locked --no-sync spsheet-auto inventory-results --trace <起点ID> --depth 2 --ai-brief
```

`--ai-brief` は，実IDや名前を除いた接続関係を画面に表示する．AIには自動で送らない．接続関係だけでも業務内容が推測されることがあるため，表示を確かめ，必要な部分だけをコピーしてAIに渡す．例えば「回答から集計までの経路と，向きが未確認の接続を分けて」と頼む．
