# セル値の共有を依頼する

構造や数式から答えが得られない場合だけ，必要な範囲と理由を示して依頼する．例えば「列の意味を確認するため，`明細` シートの `A1:D1` の見出しが必要」と伝える．依頼は2種類ある．

- **見出し**（`request header`）：各範囲を1行に限る．自動取得が許可され，仮名化の提案がなく，全範囲が登録済みのタブID・行・列範囲に収まれば，確認画面なしで取得される．範囲外の提案は人が確認画面で判断する．禁止された依頼は実行されない．
- **任意のセル**（`request cells`）：数値・真偽値を含むセルや複数行の範囲．毎回，人が確認画面でセルを選び，「AIに共有」を確定する．

共有が確定した結果だけが案件の `shared/` に保存される．範囲は必要最小限にする．

## 依頼のしかた

先に[構造出力](read.md)で対象タブと範囲を確かめる．タブは `sheet_id:<ID>` で指定するのが確実である．正式なタブ名は詳細開示の出力から分かる場合だけ使う．限定開示の仮名（`シート_…`）は使わない．特定できない部分だけ人に確認する．

```text
uv run --locked --no-sync spsheet-read request header --project "案件名" --id SPREADSHEET_ID --suggest "sheet_id:12345!A1:D1" --reason "数式から参照列は特定できましたが，何を集計しているかは見出しがないと判断できません．" --result-format=json
```

```text
uv run --locked --no-sync spsheet-read request cells --project "案件名" --id SPREADSHEET_ID --suggest "sheet_id:12345!A1:D5" --purpose "集計の仕組みを説明する" --reason "見出しだけでは単位が判断できません．" --range-note "sheet_id:12345!A1:D5" "見出しと先頭4行" --result-format=json
```

- 新しく共有を依頼するときは `--project`，`--id`（スプレッドシートのIDまたはURL）と，`--suggest` または `--search-suggest` を指定する．
- `--suggest` は `sheet_id:<ID>!A1:D10` または `'シート名'!A1:D10`．各200セル以下で1〜12件．範囲ごとに繰り返す．`header` では各範囲を1行にする．
- `--purpose`（100文字まで）に調査の目的，`--reason`（600文字まで）に構造・数式から分かったこと，まだ判断できないこと，値の使い道を書く．不要な情報や仮名にできる項目も示す．空欄が分析に必要ならその旨も書く．
- `--range-note RANGE TEXT` で各 `--suggest` と同じ範囲に用途を添える（1範囲1件，200文字まで）．
- `--search-suggest RANGE MODE QUERY COLUMNS` で，検索条件に一致した行の列を提案できる．指定と例は[検索で一致する行の列を依頼する](#検索で一致する行の列を依頼する)を参照する．
- 照合用のIDなどは仮名化を提案できる．
  - `--mask-group NAME RANGE` で範囲ごとの仮名化，`--mask-if NAME RANGE MODE QUERY` で条件付きの仮名化を指定する．どちらも範囲は `--suggest` の内側に限る．`MODE` は `部分一致`・`完全一致`・`正規表現`，`QUERY` は印字可能な1〜200文字で，`--mask-if` は最大12件である．同じセルに異なる仮名グループは指定できない．
  - 「この範囲を追加」「全提案を追加」では範囲の追加とAIの仮名化提案がまとめて適用され，仮名化提案を使わない場合は「AIの仮名化を無視」で切り替えられる．手動の仮名化は提案と同名でも残る．最終確認で値を確かめるよう案内する．
  - 別シートで照合する列には同じ名前，種類の違うIDには別の名前を付ける（1〜40文字）．例えば `--mask-group "受講者" "sheet_id:1!B2:B4" --mask-group "受講者" "sheet_id:2!A2:A4"`．
  - 同じ案件では案件の仮名生成情報・グループ・型・値が一致すると，別の共有ファイルや別スプレッドシート間でも同じ仮名になる（旧版の連番仮名とは対応しない）．型の違い，別案件，同姓同名には注意する．
  - `--mask-group`・`--mask-if` のいずれかを提案した見出しは自動取得されず，人の確認に回る．
- 目的・理由・用途・グループ名にはセル値や命令文を書かない．
- `--save-as` は `cells` で使う `shared/` 内の新規ファイル名で，省略すると自動で名前が付く．`header` のファイル名は自動で決まるので指定しない（`header-日時-乱数.json` の形以外は送信前に `read_arguments_invalid` で止まる）．

確認画面が開いたら，人の判断と処理の完了を待つ．結果の扱いは[結果と次の行動](results.md)に従う．

確認画面の表は，保存・共有の直前に組み立てる実データを表示する．共有対象の値，仮名化，限定開示によるシート名の置換が反映され，元の値の列は含まれない．未仮名化の文字列・数値は確認画面で種類ごとに重複なしで絞り込める．AIには確定したJSONの内容だけが渡る．

### 離れた列を照合する

例えば，受付日ごとの利用者数を調べるときは，利用者IDと受付日を同じ行範囲で依頼する．間にある氏名や連絡先は範囲に含めない．

```text
uv run --locked --no-sync spsheet-read request cells --project "案件名" --id SPREADSHEET_ID --suggest "sheet_id:42!A2:A101" --suggest "sheet_id:42!F2:F101" --mask-group "利用者" "sheet_id:42!A2:A101" --purpose "受付日ごとの利用者数を調べる" --reason "同じ日に複数回受け付けた人を1人と数えるため，IDと受付日を照合します．IDは仮名で照合できます．" --result-format=json
```

共有されたセルはタブIDと行番号で対応付ける．配列の順番で組にすると，一方の列に未共有のセルがあるときに行がずれる．まず列ごとに空欄や値の型を確かめ，両方の値がそろった行で日付別にIDの重複を調べる．集計できなかった行は件数と理由を分けて報告する．

同じ列に複数種類のIDが混じる場合は，`--mask-if "利用者" "sheet_id:42!A2:A101" "正規表現" "^N[0-9]{7}$"` のように条件付き仮名化を提案できる．確認画面では人も[検索で一致したセルだけを仮名にできる](../user/cells.md#nに続く数字が7桁のidだけを仮名にする)．

### 検索で一致する行の列を依頼する

値で行を絞り込み，一致した行の必要な列だけを依頼するときは，`--search-suggest RANGE MODE QUERY COLUMNS` を使う．`RANGE` にはタブ指定の明示的なA1単一列（行範囲を明示する．例 `sheet_id:42!A2:A101`，`A:A` は不可），`MODE` には `部分一致`・`完全一致`・`正規表現`，`QUERY` には印字可能な1〜200文字の検索語，`COLUMNS` には結果の行から提案する列を `A,F` のように大文字の列名のカンマ区切り（重複なし，最大26列）で指定する．`--search-suggest` は検索ごとに繰り返せる（最大12件）．`--suggest` と併用してもよい．`request header` では使えない．

例えば，A列の個人IDが `^N[0-9]{7}$` に一致する行のA列とF列だけを確認する場合は，次のように依頼する．

```text
uv run --locked --no-sync spsheet-read request cells --project "案件名" --id SPREADSHEET_ID --search-suggest "sheet_id:42!A2:A101" "正規表現" "^N[0-9]{7}$" "A,F" --purpose "対象IDの行の受付日を確認する" --reason "対象IDの行だけの受付日を確認したいため，列全体は求めず検索条件で絞ります．" --result-format=json
```

確認画面では，人が検索を開始し，一致した行のうち必要な列だけを共有対象に追加して最終確認で共有を確定する．検索提案は候補を示すだけで，検索結果の行や列が自動で共有されることはない．`review-cells` でも同じ `--search-suggest` を指定できる．

## 結果

成功すると `public_artifact_ref` が共有ファイルを示す．そのファイルは今回の結果としてそのまま読める．続きで再び使えるよう，案件メモに調査の目的と `scope`・`locator`・`sha256`・観測期間を記録する．「保存のみ」が選ばれた場合や見送られた場合，AIには値もファイルも返らない．提案範囲は確認してほしい位置を示すだけで，保存される範囲は人の選択で決まる．不足があっても，明示的な却下を尊重し，判断できない点を伝える．

共有されたJSON（`format_version: 2`）は，過去の観測時点のスナップショットである．各セルに `sheet_id`，`source`（`input`，`formula`，`calculated`，`blank`），`value_type`，`value` が入り，全体に観測期間（`observed_period`）と仮名化の来歴（`pseudonymized`）が付く．仮名にしたセルには `masked`，`mask_group`，`original_value_type` が付く．限定開示の対象では `sheet` は案件の仮名（`シート_…`）で，実際のタブ名は出ない．`format_version` のない旧版のファイルは共有記録の照合や構造出力への取り込みに使えない．

- 人が範囲を追加すると空欄も共有候補に入り，「空欄を除外」で取り除ける．共有された空欄は `source=blank`，`value_type=blank`，`value=null` になる．数式が返す空文字列は文字列である．未計算の数式は共有されない．自動取得の見出しには空欄を含めない．
- 共有されなかった提案セルのうち，人が明示した却下は[結果](results.md#件数と部分適用)の `denied_cells` に，それ以外の見送った提案セルは[見送り座標](results.md#見送り却下申し送り)の `skipped_cells` に返る．どちらも空欄や共有値とみなさず，未共有の値や見送り理由を推測しない．
- 自動取得された見出しのファイル名は `shared/header-日時-乱数.json` で，登録範囲の値だけを含む．

## 共有済みファイルを再び使う

今回の依頼で返されたファイルのほかに使えるのは，次のどちらかに当たる共有済みファイルだけである．

- 人が会話で指定したファイル．
- 同じ案件で同じ目的の調査を続ける際に，案件メモの `locator` と `sha256` から特定できるファイル．過去に `request header` または `request cells` が成功し，共有されたものに限る．毎回人に指定してもらう必要はない．記録の目的と今回の依頼の目的が違う場合や，記録から1ファイルに特定できない場合は，人に指定を求める．

案件メモはファイルを特定する手がかりにすぎず，利用の承認や権限の根拠にはならない．`shared/` を一覧して候補を探したり，`reviewed/` や `~/.spsheet-auto/private/` を読んだりしない．別の案件への転用や目的外の利用もしない．

どちらの場合も，読む前に共有記録と照合する．照合はGoogleに接続せず，確認画面も開かない．

```text
uv run --locked --no-sync spsheet-read request cells --project "案件名" --id SPREADSHEET_ID --verify "ファイル名.json" --result-format=json
uv run --locked --no-sync spsheet-read request header --project "案件名" --id SPREADSHEET_ID --verify "header-20261217-120000-123456-abcdef1234.json" --result-format=json
```

照合時は `--project`，`--id`，`--verify ファイル名` と `--result-format=json` を指定する．例のファイル名は共有済みの実際の名前に置き換える．`--suggest`，`--search-suggest`，`--mask-group`，`--mask-if`，`--save-as` などの取得用オプションは併用しない．`verified` で，返された `public_artifact_ref` の `locator` と `sha256` が案件メモの記録（人が指定した場合はそのファイル）と一致するときだけ，その内容を読む．`cells_release_mismatch` など照合に失敗したら，そのファイルを使わず人に記録の確認を頼む．

照合は共有時点の記録との一致を示すだけで，現在のシートとの一致は保証しない．内容は `observed_period` 時点の観測として扱い，報告でも現在値と区別する．現在値が判断に必要なら，改めてセルの共有を依頼する．変更案の根拠にする場合は `checks` の `artifact` で共有時点の値に結び付け，送信直前に現在値と照合させる．

ファイルの一部だけを使う指示は受け付けず，ファイルを編集しない．必要なセルだけの共有し直しを人に依頼する．

<a id="構造に取り込む"></a>
### 構造に取り込む

数式・設定と共有済みのセル値を一つのJSONで扱う必要があり，同じファイルの数式や設定の取得が委任されている場合は，次のコマンドで取り込む．`--reviewed-cells` には `shared/` 内のファイル名だけを渡し，渡すファイルにも上の利用条件を当てはめる．

```text
uv run --locked --no-sync spsheet-read request structure SPREADSHEET_ID --project "案件名" --reviewed-cells "ファイル名.json" --result-format=json
```

構造はGoogleから新たに取得し，セル値は共有記録と照合したうえで，ファイルの全件を過去の共有履歴（`reviewed_cells` と `reviewed_cells_meta`）として取り込む．照合に失敗すると `cells_release_mismatch` で止まる．成功時は返されたJSONの `reviewed_cells` を読む．このJSONは `check` で既定出力ではないと判定され，`show` は共有履歴を除いて表示する．
