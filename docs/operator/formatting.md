# 書式・罫線・入力規則・条件付き書式の指定

変更案の `changes` 配列には，書式を `format`，入力規則を `validation`，条件付き書式を `conditional` で指定する．全体の手順は[変更案を作成・送信する](write.md)を参照する．

## 書式（`format`）

`op: "format"` は `sheet`，`range`，`style` を指定する．変更したい属性だけを `style` に含める．

### セル属性と `null` リセット

| キー | 値 | `null` 指定時 |
| --- | --- | --- |
| `bold` / `italic` / `underline` / `strikethrough` | 真偽値 | 書式を既定へ戻す（`false` は明示的に無効化） |
| `fontFamily` | フォント名（100文字以内） | 既定フォントへ戻す |
| `fontSize` | 整数（1〜400） | 既定サイズへ戻す |
| `textColor` / `background` | `#RRGGBB` またはテーマ色（`TEXT`，`BACKGROUND`，`ACCENT1`〜`ACCENT6`，`LINK`） | 既定色へ戻す |
| `horizontalAlignment` | `LEFT`，`CENTER`，`RIGHT` | 既定の水平配置へ戻す |
| `verticalAlignment` | `TOP`，`MIDDLE`，`BOTTOM` | 既定の垂直配置へ戻す |
| `wrap` | `OVERFLOW_CELL`，`CLIP`，`WRAP` | 既定の折り返しへ戻す |
| `number` / `pattern` | `number`: `NUMBER`，`PERCENT`，`DATE`，`TIME`，`DATE_TIME`，`CURRENCY`，`TEXT`，`SCIENTIFIC`．`pattern`: 数値書式文字列（250文字以内，種類省略時は `NUMBER`） | `number: null`（または `number` 省略で `pattern: null`）で表示形式を既定へ戻す．`number: null` と非 `null` の `pattern` は併用不可 |
| `borders`（セル単位） | `top`，`bottom`，`left`，`right` の各辺に `{"style": ..., "color": ...}` | `borders: null` で全辺リセット，各辺に `null` でその辺をリセット |

```json
{"op": "format", "sheet": "受付", "range": "A2:C10", "style": {"background": null, "bold": null, "number": null}}
```

### 構造出力から写す

構造出力の `cell_formats` はSheets APIの書式の形で出る．`style` へは次のように写す．

- `textFormat` の `fontFamily`，`fontSize`，`bold`，`italic`，`underline`，`strikethrough` は `style` の直下に置く．
- `textFormat.foregroundColorStyle` は `textColor`，`backgroundColorStyle` は `background` にする．`…ColorStyle` がなく `foregroundColor`・`backgroundColor` だけがある場合も同じ．`themeColor` はその名前（`ACCENT1` など），`rgbColor` は各成分を255倍して丸めた `#RRGGBB` で書く．
- `horizontalAlignment`，`verticalAlignment` はそのまま，`wrapStrategy` は `wrap` にする．
- `numberFormat` の `type` は `number`，`pattern` は `pattern` にする．
- `borders` の各辺は `style` と `color` に写す．

### 外枠・内枠の罫線（`updateBorders`）

`borders` に `outer`，`inner`，`innerHorizontal`，`innerVertical`，または `scope: "range"` を指定すると，範囲全体に対する外枠・内枠の罫線（`updateBorders`）として適用する．`op` は `format` のままである．

- `outer` は範囲の外周4辺（`top`，`bottom`，`left`，`right`）を一括指定する．
- `inner` は範囲内の格子線（`innerHorizontal`，`innerVertical`）を一括指定する．
- 個別の辺（`top`，`bottom`，`left`，`right`，`innerHorizontal`，`innerVertical`）を併用すると，その辺が `outer` / `inner` を上書きする．
- 各辺の `style` は `NONE`，`DOTTED`，`DASHED`，`SOLID`，`SOLID_MEDIUM`，`SOLID_THICK`，`DOUBLE` のいずれか．`color` は任意．`null` を指定すると `{"style": "NONE"}` として消去する．
- 範囲罫線の `format` 操作では，`style` に `borders` 以外の属性（`bold` や `background` など）を混在させられない．他の書式は別の `format` 操作に分ける．
- `top`・`bottom`・`left`・`right` だけを `scope` なしで指定した場合，または `"scope": "cells"` を付けた場合は，各セルの辺（`repeatCell`）として適用し，他の書式と同じ操作に含められる．`scope` に指定できるのは `"cells"` または `"range"` のみである（`null` は拒否され，既定を使う場合はキーごと省略する）．`"scope": "cells"` では `outer`・`inner`・`innerHorizontal`・`innerVertical` を併用できない．範囲の外周の一部だけに引きたい場合は `"scope": "range"` を付ける．

```json
{"op": "format", "sheet": "受付", "range": "A1:E20", "style": {"borders": {"outer": {"style": "SOLID_MEDIUM", "color": "#234567"}, "inner": {"style": "DOTTED"}, "bottom": {"style": "DOUBLE"}}}}
```

```json
{"op": "format", "sheet": "受付", "range": "A1:E20", "style": {"borders": {"scope": "range", "top": {"style": "SOLID"}, "bottom": null}}}
```

## 部分書式（`textFormatRuns`）

既存の文字列の一部を強調する．例えば，A1に「重要：本日締切」と入力されているとき，次の操作は「重要：」を太字にし，「本日締切」を赤字にする．

```json
{"op":"textFormatRuns","sheet":"受付","range":"A1","runs":[{"startIndex":0,"style":{"bold":true}},{"startIndex":3,"style":{"textColor":"#CC0000"}}]}
```

`startIndex` は先頭を0とし，UTF-16のコード単位で数える．例えば「😀受付」の「受」は2から始まる．開始位置は小さい順に並べ，1文字を表すサロゲートペアの途中を指定しない．各書式は次の開始位置の直前まで，最後の書式は末尾まで適用される．

`style` には `bold`，`italic`，`underline`，`strikethrough`，`fontFamily`，`fontSize`，`textColor` を使える．既存の部分書式は一覧ごと置き換わる．残す書式も含めて指定し，すべて解除する場合は `"runs":[]` とする．すべての区間で `style` が空か，各項目が `null` の場合も，全解除として削除の許可を確認する．

## 入力規則（`validation`）

`op: "validation"` は `sheet` と `range` に加え，次のいずれか1種類の規則を指定する．全種別で任意の `filteredRowsIncluded`（真偽値，フィルタで非表示の行にも適用するか）を付けられる．

| 種類 | 必須・指定項目 | 意味 |
| --- | --- | --- |
| リスト選択（既定） | `choices`: 文字列配列（`=` 始まりの数式は不可）．`type: "ONE_OF_LIST"` は省略可 | 指定した候補からのプルダウン選択（`ONE_OF_LIST`） |
| 範囲参照リスト | `type: "ONE_OF_RANGE"`，`source`: `=` で始まる参照式（例 `=マスタ!A2:A50`） | 別範囲の値を候補とするプルダウン選択（`ONE_OF_RANGE`） |
| チェックボックス | `type: "BOOLEAN"` | 真偽値のチェックボックス（`BOOLEAN`） |
| 条件 | `type` に下の条件の種類，`values` に条件値の配列 | 条件に合う値だけを受け付ける |
| 解除 | `clear: true` | 対象範囲の入力規則を削除 |

条件の種類と，`values` に指定する条件値の数は次のとおり．入力規則と条件付き書式で共通である．

| 条件値の数 | 種類 |
| --- | --- |
| なし | `BLANK`，`NOT_BLANK`，`DATE_IS_VALID`，`BOOLEAN`，`TEXT_IS_EMAIL`，`TEXT_IS_URL` |
| 1つ | `NUMBER_GREATER`，`NUMBER_GREATER_THAN_EQ`，`NUMBER_LESS`，`NUMBER_LESS_THAN_EQ`，`NUMBER_EQ`，`NUMBER_NOT_EQ`，`TEXT_CONTAINS`，`TEXT_NOT_CONTAINS`，`TEXT_STARTS_WITH`，`TEXT_ENDS_WITH`，`TEXT_EQ`，`TEXT_NOT_EQ`，`DATE_EQ`，`DATE_NOT_EQ`，`DATE_BEFORE`，`DATE_AFTER`，`DATE_ON_OR_BEFORE`，`DATE_ON_OR_AFTER`，`CUSTOM_FORMULA`（`=` で始まる数式） |
| 2つ | `NUMBER_BETWEEN`，`NUMBER_NOT_BETWEEN`，`DATE_BETWEEN`，`DATE_NOT_BETWEEN` |
| 1つ以上 | `ONE_OF_LIST`（`choices` と同じ），`ONE_OF_RANGE`（`=` で始まる参照式1つ．`source` と同じ） |

数値の条件値は数値か数値の文字列で，絶対値を9,007,199,254,740,991以下にする．日付の条件値は `"2026-12-22"` のような日付の文字列，`=` で始まる数式，`{"relativeDate": "TODAY"}`（`YESTERDAY`，`TOMORROW` も可）のいずれかで指定する．日付として読めない文字列や実在しない日付は受け付けない．`12/22/2026` のような書き方はファイルの地域で読み方が変わるため，`YYYY-MM-DD` を使う．

```json
{"op": "validation", "sheet": "受付", "range": "G2:G100", "type": "NUMBER_BETWEEN", "values": [0, 100]}
```

```json
{"op": "validation", "sheet": "受付", "range": "C2:C100", "choices": ["未着手", "対応中", "完了"], "filteredRowsIncluded": true}
```

```json
{"op": "validation", "sheet": "受付", "range": "D2:D100", "type": "ONE_OF_RANGE", "source": "=担当者マスタ!A2:A30"}
```

```json
{"op": "validation", "sheet": "受付", "range": "E2:E100", "type": "BOOLEAN"}
```

```json
{"op": "validation", "sheet": "受付", "range": "F2:F100", "clear": true, "filteredRowsIncluded": true}
```

## 条件付き書式（`conditional`）

`op: "conditional"` は `sheet` と `range` を常に指定し，`action` で追加・更新・削除を選ぶ．`style` に指定できるのは `bold`，`italic`，`strikethrough`，`textColor`，`background` のみで，`null` リセットは使えない．

| `action` | 追加項目 | 意味 |
| --- | --- | --- |
| `add`（省略時の既定） | 条件と `style`，またはグラデーション | 先頭（`index: 0`）に条件付き書式を追加 |
| `update` | `index`（0以上の整数）と，条件と `style`，またはグラデーション | 既存の `index` 番目の条件付き書式を置換 |
| `delete` | `index`（0以上の整数） | 既存の `index` 番目の条件付き書式を削除．`formula`・`style` は付けない |

条件は，`formula`（`=` で始まる数式．`CUSTOM_FORMULA` と同じ）か，`type` と `values`（[入力規則](#入力規則validation)と同じ種類）のどちらかで指定する．色の濃淡で値の大小を示す場合は，`style` の代わりに `gradient` を指定する．`minpoint` と `maxpoint` は必須，`midpoint` は任意で，各点は `type`（`MIN`，`MAX`，`NUMBER`，`PERCENT`，`PERCENTILE`），`value`（`MIN`・`MAX` 以外で必須），`color` を持つ．

```json
{"op": "conditional", "sheet": "受付", "range": "G2:G100", "type": "NUMBER_LESS", "values": [0], "style": {"textColor": "#C00000"}}
```

```json
{"op": "conditional", "sheet": "受付", "range": "G2:G100", "gradient": {"minpoint": {"type": "MIN", "color": "#F8696B"}, "maxpoint": {"type": "MAX", "color": "#63BE7B"}}}
```

### 複数操作での `index` ずれ防止

同一タブ内で複数の条件付き書式を変更する場合，適用順序による `index` のずれを防ぐため次の制約がある．

- 同じタブで `add` と `update`・`delete` を混在させない．
- 同じタブの同じ `index` を複数回 `update` / `delete` しない．
- 同じタブで `delete` の後に，同じか大きい `index` を `update` / `delete` しない．複数削除や削除と更新の併用では，先に `update` を行うか，`delete` を `index` の大きい順に並べる．

```json
{"op": "conditional", "sheet": "受付", "range": "C2:C100", "action": "update", "index": 0, "formula": "=C2=\"完了\"", "style": {"background": "#E6F4EA", "bold": true}}
```

```json
{"op": "conditional", "sheet": "受付", "range": "C2:C100", "action": "delete", "index": 2}
```

更新・削除では指定したタブの既存ルールが単一の指定範囲と一致する必要がある．構造で `C2:C` のように末尾まで開いているルールは，タブの最終行・最終列までの範囲（100行のタブなら `C2:C100`）で指定する．更新しても末尾まで開いた範囲のまま残る．複数範囲のルールは他の範囲まで変わるため対象外とする．
