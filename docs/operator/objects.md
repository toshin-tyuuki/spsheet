# グラフ・ピボット・結合・保護などの操作

[変更案の書式](write.md#変更案の書式)の `changes` に書く操作のうち，構成物を扱うもの．共通の項目，上限，承認の単位は変更案の書式に従う．

| op | 追加項目と意味 |
| --- | --- |
| chart | `range` の先頭行を見出し，先頭列を分類とする．`kind` は LINE，COLUMN，BAR，AREA，SCATTER，COMBO（先頭の系列を縦棒，残りを折れ線），PIE（分類列と数値列を1列ずつ），HISTOGRAM（全列を系列）．`title` と配置先セル `anchor` も指定 |
| chartUpdate / chartDelete | 構造JSONの `charts` の `chart_id` を `id` に指定する．更新は `range`，`kind`，`title` を指定する．`chart` と同じ8種類に対応する．既存のグラフと同じ種類を指定する．別タブのデータや非連続の範囲を参照するグラフは更新できない．系列を減らすと末尾から順に設定も失われる．位置は変わらない |
| chartPosition | 同じタブ上のグラフの `id` と，配置先の左上のセル `anchor`，幅 `width`，高さ `height` のうち変更する項目を指定する．幅と高さの単位はピクセル |
| pivot | 新規タブのA1へ作成．既存タブのキー `source`，見出し込みの `area`（例 B1:F），`groups`（例 ["B"]），`metrics`（例 [["SUM","F","合計"]]）．出力先のタブへの入力は同じ案に含めない |
| pivotUpdate / pivotDelete | 既存ピボットの起点セルを `range`（1セル）で指定する．更新は `source`，`area`，`groups`，`metrics` を pivot と同じ形で指定する．`source` はピボットと同じタブでもよいが，起点セルを `area` の外に置く．既存の計算フィールドを引き継げない場合は更新が止まるため，人が確認する．元タブの構造変更と，起点より下かつ右（同じ行・列を含む）への入力は，別の案に分ける．集計結果が変わる変更と削除は確認画面で示される |
| merge / unmerge | `range` を結合・解除する．結合は `mode` に MERGE_ALL（2セル以上．1行や1列でもよい），MERGE_COLUMNS，MERGE_ROWS．結合ごとに左上（行ごとの結合では各行の左端，列ごとの結合では各列の上端）以外の値，メモ，入力規則は失われ，削除・消去として扱われる．削除・消去が禁止されている場合，これらを失う結合は手動で選んでも適用できない．新規タブでは，結合で失われる位置への入力・メモの指定は，操作順にかかわらず同じ案に含められない．既存の結合と重なる結合や，現在の結合と一致しない解除は止まる．既存タブでは単独操作にする．既に結合されている範囲の左上以外のセルへの入力，メモ，部分書式と，結合範囲に重なる並べ替えは受け付けない |
| bandingAdd / bandingUpdate / bandingDelete | 交互の背景色．追加は `range`，`firstBandColor`，`secondBandColor`（`"#FFFFFF"` などの色）．更新と削除は構造JSONの `banded_ranges` の `banded_range_id` を整数のまま `id` に指定する．更新には `range`，`firstBandColor`，`secondBandColor` も必要である．同じ背景色への更新や削除は，1つの案で重ねて指定できない |
| groupAdd / groupDelete / groupUpdate | 行・列のグループ化．`axis`，`start`，`count` で範囲を指定する．解除と更新は既存のグループと範囲が完全に一致する必要がある．更新は `collapsed`（true で折りたたむ）だけを変える．同じ案で追加したグループの解除・更新は別の案に分ける |
| protect / unprotect | 保護の追加と解除．追加は `warningOnly` が必須で，`true` は編集時に警告を出すだけ，`false` は編集できる人を制限する．`range` を省くとタブ全体を保護する．`false` のとき，編集を許す人のメールアドレスを `editors` に指定できる．省くと，ファイルのオーナーとspsheetの接続アカウントだけが編集できる想定になる．`editors` に使えるのは，表示できるASCII文字だけのアドレスである．利用者が指定したアドレスだけを書き，AIが探したり推測したりしない．誰が編集できるようにするかを利用者に確かめてから提案する．解除は構造JSONの `protected_ranges` の `protectedRangeId` を整数のまま `id` に指定し，削除として扱う．既存の保護の内容は変更できないため，解除してから追加する |

グラフの種類が確認できない場合は更新できない．同じグラフの仕様変更は1回にまとめる．仕様と位置は一緒に変更できるが，削除とは併用できない．位置と寸法は，同じ項目を重ねて指定しない．

## ピボットテーブルを作る場合

下書きの `changes` に，出力先を作る `add` と同じタブを指定した `pivot` を順に書き，通常どおり `plan --changes` に渡す．

```json
{
  "spreadsheet_id": "abcdefghijklmnopqrstuv",
  "purpose": "部門ごとの件数と金額を比較する",
  "tabs": {"明細": 0},
  "changes": [
    {"op": "add", "sheet": "部門別集計", "rows": 1000, "cols": 26},
    {"op": "pivot", "sheet": "部門別集計", "source": "明細", "area": "B1:F",
     "groups": ["B"], "metrics": [["COUNTA", "C", "件数"], ["SUM", "F", "合計金額"]]}
  ]
}
```

`source` は `tabs` にある既存タブのキー（実名または `sheet_id:番号`），`area` は見出しを含む範囲．`B1:F` は末尾を限定せず，`B1:F500` は500行目までを対象にする．`groups` は分類する列を順に1〜5列，`metrics` は集計方法・列・表示名を1〜20組指定する．列記号は元タブ上の位置で，集計方法は SUM，AVERAGE，COUNT（数値の個数），COUNTA（空白以外の個数），MIN，MAX．
