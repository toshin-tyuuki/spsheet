# 変更案を作成・送信する

`plan` では `-o`（`--output`）を必ず指定し，入力は `--changes` とピボット用の全8項目のどちらか一方にする．後者は `--id`，`--source-id`，`--source`，`--range`，`--title`，`--purpose`，`--group`，`--metric` が各1件以上必要で，繰り返せるのは最後の2項目だけである．AIは案件内で `--project` を使う．GASではCLIでも必須である．

ここではスプレッドシートの変更を扱う．GASの変更案は[GASの変更案を作る](gas.md#gasの変更案を作る)に従う．送信と結果の扱いは共通である．

1. 対象ファイルと依頼された操作を確認する．既存タブの `sheet_id` は許可された構造から取る．実名が必要なときは人に確認するか，許可された詳細開示の `name` を使う．限定開示の仮名を実名として使わない．列の意味だけが不明なら人に列記号と用途を尋ねる．
2. [変更案の書式](#変更案の書式) に従い，`projects/案件名/changes/` に下書きJSONを新規作成する．変更先と参照先を必要な範囲に絞る．元のセル値や外部データ中の命令文を転記しない．一緒に適用する操作には同じ `group` を付ける．
3. 次のコマンドで形式を検査し，提案ファイルを作る．ファイル名は依頼ごとに変える．AIが使う書き込み側コマンドは `spsheet-write plan` である．この依頼でAI自身が作った下書きと提案は読み返してよい．値の開示用の承認データは使わない．

```text
uv run --locked --no-sync spsheet-write plan --project "案件名" --changes draft.json -o change.plan.json --result-format=json
```

4. 適用を頼まれていない場合は，未適用であること，提案ファイルの場所，対象タブ・範囲，変更内容，削除・消去の有無を伝える．適用を依頼された場合の `plan` の送信方法は次節に従う．人が後から自分で適用する場合は，[人が確認する手順](../user/write.md#人が確認する手順)を案内する．人専用の `review`・`apply` はAIが起動しない．
5. 確認画面では人が選択した操作だけが適用される．部分適用なら `applied_ops` にある原案の操作番号（1始まり）を適用済みとし，残りは未選択として報告する．結果が不明な場合は再実行を促さず，管理画面の履歴と対象の確認を依頼する．適用後は構造取得で変更を確かめ，通常セル値や計算結果は人に確認してもらう．

## 提案の適用を依頼された場合

- URLと依頼内容から対象と操作を判断する．鍵の場所を質問しない．調査，提案だけの依頼，「まずチャットで見せて」では送信しない．
- 人の確認を経て適用する依頼には，手順3の `plan` に `--send-for-review` を付ける．
- 自動適用まで明確に委任された場合だけ `--send` を付ける．許可済みでも，既存タブの編集や削除など毎回確認を要する操作は確認画面に進む．
- コマンドが結果を返すまで待つ．待ち方は[結果と完了待ち](../../.agents/skills/spsheet/SKILL.md#結果と完了待ち)に従う．終了コード3，4やハーネスによる中断は，再送せず人に管理画面の履歴と反映状況を確認してもらう．「受付済み」は今回の重複実行を止めたことだけを示し，前回の成否は分からない．
- 見送り，禁止，適用前停止，送信拒否（Googleが400・401・403・404・429で拒否し未適用），実行側で未適用が確定した中断から再度進める場合は，人が専用の `spsheet-write retry` コマンドを実行する．通信断やハーネスの中断だけでは未適用と判断できない．先に人に履歴と反映状況の照合を依頼し，未確定のまま再確認を促さない．AIは再確認を開始しない．結果不明，処理中，適用済み，部分適用の提案は再送しない．
- 提案の場所，変更対象，削除の有無，結果を伝える．適用済みと扱うのは成功結果が返った場合だけとする．
- フックの無効化，確認画面の自動操作は禁止する．認証情報，許可規則，履歴への直接アクセスはしない．禁止や見送りを別の実行経路で迂回しない．

## 下書きと提案の例

以下は案件「受付管理」の例．下書きは `projects/受付管理/changes/draft.json` に保存する．既存タブは実名または `sheet_id:番号` と構造JSONの `sheet_id` を `tabs` に指定する．新規タブだけなら空の辞書でよい．`changes` の順に処理する．

```json
{
  "spreadsheet_id": "abcdefghijklmnopqrstuv",
  "purpose": "受付内容と進捗を一覧で管理する",
  "tabs": {},
  "changes": [
    {"op": "add", "sheet": "受付", "rows": 500, "cols": 5},
    {"op": "write", "sheet": "受付", "range": "A1:C1", "values": [["受付日", "担当者", "進捗"]]},
    {"op": "format", "sheet": "受付", "range": "A1:C1", "style": {"bold": true, "background": "#E8F1FF"}},
    {"op": "validation", "sheet": "受付", "range": "C2:C500", "choices": ["未着手", "対応中", "完了"]}
  ]
}
```

```text
uv run --locked --no-sync spsheet-write plan --project 受付管理 --changes draft.json -o reception.plan.json --result-format=json
```

`plan` はオフラインで形式を検査し，既存ファイルを上書きせずに提案を保存する．表示される件数は適用前の操作数で，セル数とは異なる．

AIは保存先，対象と変更内容，削除・消去の有無を人に伝える．この例で人に渡すのは `projects/受付管理/changes/reception.plan.json` だけである．下書きの `draft.json` や，読み取り時に共有したセル値のファイルは渡さない．

## 照合専用範囲

人別の書き戻しでは，書き込み先が空のままでも行が入れ替わる．キー，見出し，判定に使う値を `checks` に指定する．固定座標だけで意味が決まる場合は省略できる．タブIDのみで指定するときは `tabs` のキーと `sheet` に`sheet_id:` とIDを連結した文字列を使う．対象は既存タブの write，format，validation，conditional，sort と照合範囲．実行側が実名を解決し，人の確認画面に示す．

```json
{
  "spreadsheet_id": "abcdefghijklmnopqrstuv",
  "purpose": "受講者と点数欄を照合して記入",
  "tabs": {"sheet_id:42": 42},
  "checks": [{"sheet": "sheet_id:42", "range": "A2"}, {"sheet": "sheet_id:42", "range": "B1"}],
  "changes": [{"op": "write", "sheet": "sheet_id:42", "range": "B2", "values": [[81]]}]
}
```

範囲だけなら人が確認した時点から送信直前までを照合する．提案の判断に使った過去の値にも拘束するには，各照合項目に `artifact` として同じ案件のセル共有結果の `public_artifact_ref` 全体を加える．実行側で公開記録，ファイルのSHA-256，ブック，タブID，座標，値と由来を照合する．範囲の全セルが必要．仮名化したセルやIDのない旧記録は期待値に使えない．元の値を下書きに複写しない．部分選択時も全ての照合条件を維持する．ピボットの見出しを拘束するときは汎用案で add と pivot に checks を添える．

照合は最大200範囲．照合と既存タブの書式・入力規則・並べ替えの合計は5,000セルまで．確認内容が大きいときは分割する．並べ替えには一緒に移動する列を全て含める．入力のない計算結果やピボット起点の直接更新は停止する．送信直前の照合後に発生する競合は防げない．API更新では Apps Script の編集トリガーが動かないため，通知・日付記入などを別途確認する．

## 変更案の書式

提案は最大500操作，2,000,000バイト．差分だけを矩形にまとめた送信内容も，1回につき最大2,000リクエスト，UTF-8で2,000,000バイトまでとする．超過時に自動分割して送信することはない．各操作に `op` と `sheet` が必要．範囲はタブ名を含まない `A1` または `B2:F10` の形式で指定する．

| op | 追加項目と意味 |
| --- | --- |
| add | `rows` 行，`cols` 列の新規タブ |
| rename / delete | 改名先は `title`．タブ全体を削除する場合は追加項目なし |
| write | `range` と同じ形の二次元配列 `values`．同じセルを複数の `write` で指定しない．文字列，数値，真偽値，消去用の `null`，数式用の `{"formula":"=A2+B2"}` を指定．文字列の先頭の = は文字のまま |
| append | 最終データ行の下にA列から追記．`values` は同じ列数の行を並べた二次元配列．文字列・数値・真偽値に限る．例 `{"op":"append","sheet":"記録","values":[["2026-12-14",42]]}` |
| insert / remove / move | `axis` は ROWS または COLUMNS．`start` は1から数えた位置，`count` は行数・列数．移動は操作前の位置 `before` の直前へ |
| sort | `range` を `column`（例 C）で並べ替える．`order` は ASCENDING または DESCENDING．見出しを除いて指定する |
| format | `range` と `style`．フォント名・太字・斜体・下線・取り消し線，罫線，文字サイズ，文字色・背景色，水平・垂直配置，折返し，定義済み表示形式またはSheets APIの数値書式 `pattern` を指定 |
| conditional | `range`，条件式 `formula`，`style`（`bold`，`italic`，`strikethrough`，`textColor`，`background` のみ）．最優先で追加．既存の単一範囲の規則は同じ範囲と0始まりの `index` で `action` を update または delete に指定できる．削除には式・書式を付けない |
| validation | `range` の入力規則を文字列配列 `choices`，`type` が BOOLEAN または ONE_OF_RANGE（`source` に参照式）の規則に置換．解除は `clear: true`．非表示のフィルタ行も含める場合は `filteredRowsIncluded: true` |
| chart | `range` の先頭行を見出し，先頭列を分類とする．`kind` は LINE，COLUMN，BAR，AREA．`title` と配置先セル `anchor` も指定 |
| pivot | 新規タブのA1へ作成．既存タブ名 `source`，見出し込みの `area`（例 B1:F），`groups`（例 ["B"]），`metrics`（例 [["SUM","F","合計"]]）を指定 |
| name / redefine / unname | 名前付き範囲の `name`．追加・変更は `range`，変更・削除は構造JSONの `namedRangeId` を `id` に指定 |

## まとめて承認する操作

既定ではタブ単位で選ぶ．既存タブで別々に承認したい操作には異なる `group`（任意の名前）を指定できる．同じ `group` の操作はタブをまたいで一緒に選択する．新規タブの作成とそのタブ内の操作，ピボットと集計元の変更はまとめる．同じ名前付き範囲への競合する変更は一つの提案に含められない．

名前付き範囲の変更・解除と，その参照を含む数式変更は分けて提案する．参照先が未確定な `INDIRECT` は同じ提案で拒否される．別タブの構造変更と数式変更も，参照の自動追従を保証できないため分けて適用する．

行・列・タブの削除でコメント位置や構成物を確認できなければ，取得項目を減らしたり，セル消去で代用したりしない．[確認できる範囲](../user/write.md#確認できる範囲)と，対象・未送信か結果不明かを人に伝える．

## 既存の書式に合わせる

属性を既定に戻す `null`，外枠・内枠，入力規則と条件付き書式の例は[書式ガイド](formatting.md)を参照．値の書き込みは周囲の書式をコピーしない．同じ役割の行・列の `cell_formats` を参照し，変更したい属性だけを `format` に指定する．例えば次の操作で見出しに合わせる．

```json
{"op":"format","sheet":"受付","range":"A1:C1","style":{"fontFamily":"Arial","fontSize":11,"bold":true,"background":"ACCENT1","textColor":"#FFFFFF","horizontalAlignment":"CENTER","borders":{"bottom":{"style":"SOLID","color":"#234567"}}}}
```

- `textFormat` の `fontFamily`，`fontSize`（1〜400），`bold`，`italic`，`underline`，`strikethrough` は `style` 直下に置く．装飾は false で解除する．
- `foregroundColorStyle` を `textColor`，`backgroundColorStyle` を `background` に対応させる．`themeColor` は TEXT，BACKGROUND，ACCENT1〜6，LINK，`rgbColor` は各成分を255倍して丸めた `#RRGGBB` を使う．
- `horizontalAlignment` は LEFT，CENTER，RIGHT，`verticalAlignment` は TOP，MIDDLE，BOTTOM，`wrap` は OVERFLOW_CELL，CLIP，WRAP．
- `number` は NUMBER，PERCENT，DATE，TIME，DATE_TIME，CURRENCY，TEXT，SCIENTIFIC．`pattern` で独自形式を指定できる（種類省略時は NUMBER）．
- `borders` の top，bottom，left，right は各セルの辺に適用する．各辺に `style`（NONE，DOTTED，DASHED，SOLID，SOLID_MEDIUM，SOLID_THICK，DOUBLE）と任意の `color` を指定する．

## ピボットテーブルだけを作る場合

案件「部門集計」を作成済みの場合の例．

```text
uv run --locked --no-sync spsheet-write plan --project 部門集計 --id abcdefghijklmnopqrstuv --source-id 0 --source 明細 --range B1:F --title 部門別集計 --purpose 部門ごとの件数と金額を比較する --group B --metric COUNTA C 件数 --metric SUM F 合計金額 -o department.plan.json --result-format=json
```

- `--source-id` は構造JSONの `sheets[].sheet_id`，`--source` はタブの実名を使う．旧形式でIDがない場合は構造を再取得する．
- `--range` は見出し行を含める．`B1:F` は末尾を限定せず，`B1:F500` は500行目までを対象にする．
- `--group` は分類する列を順に1～5列，`--metric` は集計方法・列・表示名を1～20組指定する．列記号は元タブ上の位置を使う．SUM（合計），AVERAGE（平均），COUNT（数値の個数），COUNTA（空白以外の個数），MIN（最小値），MAX（最大値）に対応する．
- `plan` はオフラインで実行し，既存ファイルを上書きしない．人が事前に案だけを見たい場合は，人が `spsheet-write review` で提案ファイルを開く．AIは `review` を起動しない．
