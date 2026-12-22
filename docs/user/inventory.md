# スプレッドシートとGASの棚卸し

自分のGoogleアカウントで，マイドライブや共有ドライブにあるスプレッドシートと独立型GASを一覧にする．結果は非公開フォルダに保存する．既定ではセル値・数式・GASのソースは取得しない．フォルダを指定すると，その中の構造，フォームの設問，GASのソースをまとめて取得し，確認してからAIに渡せる．ゴミ箱のファイルは対象外である．用語の意味は[用語集](glossary.md)にある．

棚卸しは人が実行する．結果ファイル，認証情報，指定したscriptIdの一覧をAIに直接渡さない．AIに分析を頼む方法は2つある．

| やりたいこと | 方法 |
| --- | --- |
| 中身の分からないフォルダを丸ごと調べて，AIに分析させる | [フォルダを調べてAIに渡す](#3-フォルダを調べてaiに渡す) |
| 名前やIDを見せずに，つながりだけを相談する | [`--ai-brief` で匿名の要約を作る](#関係をたどり必要な部分だけaiに渡す) |

## 1. 事前に用意するもの

### GoogleアカウントとCloudプロジェクト

対象ファイルにアクセスできる自分のGoogleアカウントを使う．spsheet本体が使うサービスアカウントとは別のログインである．

自分で作成したGoogle Cloudプロジェクトで，次を行う．

1. Drive APIとApps Script APIを有効にする．フォルダや依存関係を調べる場合は，Sheets APIとForms APIも有効にする．
2. OAuthクライアントID（種類は「デスクトップアプリ」）を作成し，JSONをダウンロードする．手順は[Googleの資料](https://developers.google.com/identity/protocols/oauth2#installed)に従う．

GASを調べる場合は，Cloudプロジェクトとは別に，自分のアカウントの設定も変える．[Apps Scriptのダッシュボード](https://script.google.com/)の「設定」で「Google Apps Script API」をオンにする．[初期状態はオフ](https://developers.google.com/apps-script/guides/dashboard#settings)で，オフのままではGASを取得できないことがある．オンにすると，自分が許可したほかのアプリもスクリプトを変更できるようになる．棚卸しが終わったらオフに戻せる．棚卸し自体は読み取り権限しか要求しない．

### 認証情報の配置

ダウンロードしたJSONを，次の非公開フォルダに `credentials.json` という名前で置く．フォルダがなければ自分で作る．配置をAIに頼まない．このフォルダの外にある認証情報は受け付けない．

- Windows：`C:\Users\<ユーザー名>\.spsheet-auto\inventory\credentials.json`
- macOS・Linux：`~/.spsheet-auto/inventory/credentials.json`

初回の実行でブラウザに同意画面が開く．同意すると同じフォルダに `token.json` が保存され，次回からは同意なしで使える．要求する権限は読み取りだけである．

| 権限 | 用途 |
| --- | --- |
| `drive.metadata.readonly` | スプレッドシートとスクリプトファイルの名前，親，更新時刻などの一覧 |
| `script.projects.readonly` | scriptIdから親IDとタイトルを取得する．フォルダか対象を指定した場合は，ソースも取得する |
| `script.metrics` | 日ごとの実行数と失敗数 |
| `script.processes` | 最近の実行記録の状態 |
| `spreadsheets.readonly` | スプレッドシートの構造と数式（フォルダか対象を指定した場合だけ） |
| `forms.body.readonly` | フォームの設問と回答先（フォルダか対象を指定した場合だけ） |

実行状況を照合しない場合，`script.metrics` と `script.processes` は要求しない．

`credentials.json` と `token.json` は鍵と同じように扱い，共有・転載・コミットしない．

権限が不足すると表示されたら，`token.json` を削除して同意し直す．旧版で保存したトークンでは不足を検出できないことがある．Google側で権限不足として拒否されたときも，同じように同意し直す．

### 依存関係の導入

最初に一度，リポジトリのフォルダで次を実行する．

```text
uv sync --locked --package spsheet-auto --extra inventory
```

## 2. 棚卸しを実行する（対話）

次を実行すると，対話で案内される．

```text
uv run --locked --no-sync spsheet-auto inventory
```

1. **準備の確認**　認証情報，トークン，保存先の場所が表示される．`credentials.json` がなければ配置の手順を表示して終わるので，配置してから再実行する．
2. **フォルダの入力**　調べるフォルダのURLかIDを入力する．空のまま進めば，Drive全体の一覧を作る．
3. **scriptIdの入力**　照合するscriptIdをカンマ区切りで貼り付けるか，1行に1件書いた一覧ファイルのパスを入力する．空のまま進めば指定なしになる．一覧ファイルも非公開の場所に置く．
4. **実行状況の照合**　実行数・失敗数・最近の実行記録を照合するかを選ぶ（既定は照合する）．
5. **依存関係の調査**　フォルダを指定しなかった場合だけ尋ねる．一覧にあるフォーム・スプレッドシートと，独立型または指定したGASをすべて読み，参照関係を調べるかを選ぶ（既定は調べない）．[必要なAPIと権限](#対象を選んで詳しく調べる)が増えるため，先にAPIを有効にする．前回の結果があれば，更新されていない対象の関係を引き継ぐ．
6. **実行前の確認**　取得するもの，取得しないもの，権限，保存先が表示される．`y` を入力したときだけ実行する．
7. **実行**　進捗として，ページ数と件数だけが表示される．ファイル名やIDは表示されない．Ctrl+C で中断できる．依存関係の調査中に中断すると，そこまでの結果を保存する．それより前に中断した場合は何も保存しない．一部で失敗しても，取得できた分は保存して終わる（Driveの一覧自体に失敗したときは保存しない）．

### scriptIdを集める

ファイルに結び付いた（バインドされた）スクリプトは，Driveの一覧だけでは見つからない．スプレッドシートのIDからscriptIdを引く公式の方法もない．独立型スクリプトはDriveの一覧にも出る．

1件だけなら，スプレッドシートの「拡張機能」→「Apps Script」を開き，プロジェクト設定でscriptIdを確かめる．

多数ある場合は，[Apps Scriptのダッシュボード](https://script.google.com/home/all)に並ぶプロジェクトからまとめて集める．

1. ダッシュボードを開き，ブラウザーの開発者ツール（F12）のコンソールに次を貼り付けて実行する．表示中のページからIDの形をした文字列を拾うだけで，通信はしない．

   ```js
   window.gasIds = new Set();
   setInterval(() => {
     const page = document.documentElement.innerHTML;
     for (const [id] of page.matchAll(/(?<![\w-])1[\w-]{56}(?![\w-])/g)) gasIds.add(id);
   }, 1000);
   ```

2. 一覧を最後までゆっくりスクロールする．
3. `copy([...gasIds].join("\n"))` を実行し，コピーされた一覧を非公開の場所にテキストファイルとして保存する．
4. 件数が画面の一覧と大きく違わないか確かめ，ファイルを `--script-ids-file` か対話の入力に指定する．

IDはどのファイルに属するか分からなくてよい．フォルダを指定した棚卸しでは，親を照合し，フォルダの外のGASを自動で除く．ダッシュボードに出るのは，自分が所有するか，共有されて開いたことのあるプロジェクトである．載っていないGASは集められない．この手順はダッシュボードの画面構造に依存するため，画面の変更でIDを拾えなくなることがある．

### オプションを指定して実行する（非対話）

```text
uv run --locked --no-sync spsheet-auto inventory --script-id <scriptId>
uv run --locked --no-sync spsheet-auto inventory --script-ids-file <一覧ファイル>
```

| オプション | 内容 |
| --- | --- |
| `--folder` | 調べるフォルダのURLかID．省略するとDrive全体の一覧を作る |
| `--script-id` | 照合するscriptId（複数指定できる） |
| `--script-ids-file` | scriptIdを1行に1件書いた一覧ファイル（複数指定できる） |
| `--credentials`，`--token`，`--output` | 認証情報，トークン，結果の場所（非公開フォルダの中だけ指定できる） |
| `--without-executions` | 実行状況を照合しない |

結果は既定で `~/.spsheet-auto/inventory/inventory-<日時>.json` に保存される．既存のファイルは上書きしない．

## 3. フォルダを調べてAIに渡す

閲覧できるフォルダの中身をまとめて取得し，一度の確認でAIに渡す．Driveの共有設定やGoogle側の権限は変えない．

### フォルダを調べる

```text
uv run --locked --no-sync spsheet-auto inventory --folder <フォルダのURL> --script-ids-file <一覧ファイル> --reuse
```

| 対象 | 取得する内容 |
| --- | --- |
| フォルダ | サブフォルダを含む名前と階層（空のフォルダも含む） |
| スプレッドシート | タブ，数式，入力規則，条件付き書式，グラフなどの構造と，見出しの文字列 |
| フォーム | 題名，説明，設問，選択肢，回答先 |
| GAS | 独立型と，指定したscriptIdのうち親がフォルダの中にあるもののソース |

見出しは，各タブの固定行（最大5行．なければ1行目）の文字列である．1行目からデータを入力しているタブでは，その行の文字列が含まれる．それ以外のセル値とフォームの回答は取得しない．ドキュメントやPDFなどは種類ごとの件数だけ，ショートカットは名前と参照先のIDだけを記録し，参照先は調べない．

- スプレッドシートは，タブの数に応じて何度か読み取る．Sheets APIの回数制限があるため，タブの合計が数百になると数分以上かかる．Ctrl+C で中断し，同じコマンドで残りから続けられる．
- 取得した本文は `~/.spsheet-auto/inventory/contents/` に平文で保存する．`--reuse` は，更新されていないスプレッドシートとGASの本文を再利用する．不要になったら，結果ファイルと一緒に `contents` フォルダを削除する．
- 閲覧権限だけのファイルに結び付いたGASは，ソースを取得できないことがある．失敗は結果に記録される．

### 内容を確認してAIに渡す

先に[案件](agent-installation.md)を作ってから実行する．

```text
uv run --locked --no-sync spsheet-auto inventory-share --project <案件名>
```

最新のフォルダの結果を使う．別の結果を使う場合は，末尾に結果ファイルのパスを付ける．

1. 件数，除いた対象，認証情報として伏せた箇所の数と，確認用フォルダの場所が表示される．
2. 確認用フォルダを開き，渡してよい内容か確かめる．
3. `y` を入力したときだけ，`projects/<案件名>/data/scan-<日時>/` に共有する．確認用フォルダは，共有の有無によらず削除される．
4. スプレッドシートの構造を，AIが30日間，確認なしで取得し直せるようにするかを選ぶ（既定はしない）．GASとセル値は，選んでも毎回確認になる．シート名や文字を伏せるかは，各ファイルの「自動承認する内容」に従う．
5. 表示された `index.json` のパスを添えて，AIに分析を頼む．

- **そのまま渡すもの**：ファイル名，フォルダ名と階層，タブ名，見出し，数式，設問，ソースとコメント，ID．業務内容や人名が含まれ得る．
- **伏せるもの**：検出した認証情報（トークン，鍵，パスワードらしい値，URLに含まれる秘密の値）．検出は完全ではない．
- **除くもの**：管理画面で構造の取得を禁止または却下したスプレッドシートと，それに結び付いたGAS．GASの共有だけを禁止または却下した場合は，そのGASだけを除く．除いた対象は件数だけを伝える．

渡さない対象があるときは，先に[管理画面](auto.md)で禁止にする．一度共有した内容は，後から禁止にしても消えない．不要になったら `scan-<日時>` フォルダを削除する．

## 4. 結果を確認する

結果の確認も人だけが行う．

```text
uv run --locked --no-sync spsheet-auto inventory-results              # 保存した結果の一覧
uv run --locked --no-sync spsheet-auto inventory-results --latest     # 最新の結果の要約
uv run --locked --no-sync spsheet-auto inventory-results --search <文字列>  # 名前やIDで検索
```

結果ファイルのパスを付けると，その結果を対象にする（非公開フォルダの中だけ）．

要約には，件数，共有ドライブ別の件数，実行状況を取得できなかったGAS，照合できなかったscriptId，更新が古い順のファイル（最大5件）が表示される．検索は大文字と小文字を区別しない．同じ関係が複数のセルにある場合は，1行にまとめて件数を示す．ファイル名などに含まれる制御文字は「?」に置き換えて表示する．

### 結果の読み方

- 指定したscriptIdは，親IDがあれば「ファイルに結び付いたスクリプト」，なければ「独立型」と記録される．取得に失敗したものは不明として扱い，独立型とは断定しない．
- 親IDが一覧のスプレッドシートと一致しないときは，ドキュメントなど別の親か，一覧の範囲外の可能性がある．見つからなかったとは断定しない．
- Driveの検索が未完了だった結果には警告が出る．時間をおいて再実行する．
- Driveでは見つかったがscriptIdを指定しなかったスクリプトファイルは，件数が表示される．独立型ならファイルのIDがそのままscriptIdなので，次回 `--script-id` に指定すると親や実行状況も照合できる．

## 5. 依存関係とデータの流れを調べる

最初は一覧と手元の構造JSONだけで調べる．以下は人がリポジトリのルートから実行する例で，山括弧の部分は実際のIDやパスに置き換える．

```text
uv run --locked --no-sync spsheet-auto inventory --relations --structure-json <構造JSON> --script-id <scriptId> --without-executions
uv run --locked --no-sync spsheet-auto inventory --candidate-pages 2
```

- `--relations` はDrive上のフォームも列挙し，指定したGASの親IDと照合する．[紐付きGAS](https://developers.google.com/apps-script/guides/bound)はDrive一覧に現れないため，親からすべてのGASを逆引きすることはできない．
- `--candidate-pages` は[本人の実行履歴](https://developers.google.com/apps-script/api/reference/rest/v1/processes/list)を指定ページ数まで調べる．候補名と件数を手掛かりにダッシュボードでIDを確認する．同名でも同一のGASとは限らず，実行履歴にないGASもある．`--without-executions` とは併用できない．
- `--structure-json` は指定した構造ファイルの参照を抽出する．このファイルの解析はローカルで行うが，棚卸し自体はDriveに接続する．仮名から実IDを推測しない．

### 対象を選んで詳しく調べる

```text
uv run --locked --no-sync spsheet-auto inventory --form-id <フォームID> --sheet-id <スプレッドシートID> --gas-id <scriptId> --without-executions
uv run --locked --no-sync spsheet-auto inventory --all-forms --all-sheets --all-gas --max-targets 20
```

| 指定 | 取得する情報 | 必要なAPIと読み取り権限 |
| --- | --- | --- |
| `--form-id` | [回答先のスプレッドシートID](https://developers.google.com/workspace/forms/api/reference/rest/v1/forms)．回答本文は取得しない | Forms API，`forms.body.readonly` |
| `--sheet-id` | [数式など参照の解析に必要な項目](https://developers.google.com/workspace/sheets/api/reference/rest/v4/spreadsheets/get) | Sheets API，`spreadsheets.readonly` |
| `--gas-id` | [スクリプトの内容](https://developers.google.com/apps-script/api/reference/rest/v1/projects/getContent)．実行や反映は行わない | Apps Script API，`script.projects.readonly` |

対応するAPIをCloudプロジェクトで有効にする．OAuthの権限は指定したファイル以外にも及ぶため，取得対象はコマンドで絞る．`--max-targets 0` では詳細を取得しないため，フォームとスプレッドシートの内容を読む権限は要求しない．数式やソースには機密情報が含まれ得る．対象のIDや全件の指定だけでは，本文を保存しない．

各IDは繰り返し指定できる．種類ごとの全件指定は取得量が大きくなるため，最初は少数のIDから始める．上限で処理しなかった対象や取得失敗は「参照なし」を意味しない．参照先を自動で追加取得しないため，必要なものは次回の対象に含める．

#### 続きから調べる・変更分だけ調べ直す

```text
uv run --locked --no-sync spsheet-auto inventory --all-sheets --all-gas --max-targets 50 --reuse
```

`--reuse` を付けると，関係を記録した最新の結果と更新時刻を比べ，更新されていないスプレッドシートとGASの関係を引き継ぐ．引き継いだ対象は `--max-targets` の数に含めない．中断したときや件数を区切って調べるときは，同じコマンドを繰り返せば残りから進む．

- フォームは，回答先の変更が更新時刻に表れるとは限らないため，毎回取得する．
- 引き継ぐのは，同じフォルダ（指定しなかった場合はDrive全体）を調べた直前の1件の結果だけである．対象を減らして実行すると，次回に引き継げる関係も減る．
- 手元の構造JSONを使った結果からは引き継がない．
- 更新の直後は，Driveの更新時刻に変更が反映されていないことがある．確実に調べ直すときは `--reuse` を付けない．

Sheets APIなどの回数制限に達すると，自動で待ってから再試行する．対象が多いときは進捗がしばらく止まることがある．

Googleから内容を取得できても，解析に失敗することがある．保存したJSONの `relationChecks` で，対象ごとに取得できたか（`received`）と解析できたか（`parsed`）を確認する．手元の構造JSONを解析した場合は，Googleから取得していないため `received` は `false` になる．前回の結果から引き継いだ対象も `received` は `false` で，`reused` が `true` になる．

### 関係をたどり，必要な部分だけAIに渡す

```text
uv run --locked --no-sync spsheet-auto inventory-results --trace <起点のIDまたは名前> --depth 2
uv run --locked --no-sync spsheet-auto inventory-results --trace <起点ID> --depth 2 --ai-brief
```

例では起点から2段先までを調べる．名前は一部だけでもよい．複数の対象に一致したときは候補が表示されるので，IDで指定し直す．参照先が未解決の場合や確認に失敗した場合も，記録にある起点は残る．参照元を特定できない関係は「参照元不明・未解決」と表示し，その先はたどらない．複数の経路で同じ対象に到達しても，関係の向きに沿って元に戻れる場合だけ「循環」と表示する．`--depth` を省略するとつながっている範囲全体をたどる．

フォームから回答先へデータが流れる．`IMPORTRANGE` は式のあるブックが別のブックを参照し，データは参照先から式のあるブックへ流れる．GASの親やコードに現れる参照だけでは，読み書きの方向や実行の有無は確定しない．値の取得や書き込みをコードから特定できる場合も，表示するのは実行時に起こり得る読み書きの候補である．同じGASプロジェクトのファイルは，最上位の定数や変数を共有しているものとして解析する．複数のファイルで値が食い違う名前は未解決とする．動的なID，アクセスできないファイル，未実行の分岐は個別に確認する．

別タブへの参照はタブIDで区別する．`INDIRECT` などで対象を特定できない場合は未解決とする．`IMPORTXML`，`IMPORTHTML`，`IMPORTDATA`，`IMPORTFEED` は関数名だけを手掛かりとし，参照先URLは記録しない．

`--ai-brief` は実IDや名前を除いた分析用の情報を画面に出す．接続関係だけでも業務内容が推測されることがある．人が表示範囲を確認し，必要な部分だけをコピーして，例えば「回答から集計までの経路と，向きが未確認の接続を分けて」と指示する．AIへの自動送信は行わない．この要約は原本へのアクセス許可にはならない．

## 6. うまくいかないとき

| 症状 | 確認すること |
| --- | --- |
| `credentials.json` が見つからない | 表示された場所に `credentials.json` を置く．Drive APIとApps Script APIが有効かも確かめる |
| 403 が記録される，403 で終わる | 対象ファイルや共有ドライブへのアクセス権と，APIの有効化を確かめる．GASだけが失敗するときは，[Apps Scriptの設定](#googleアカウントとcloudプロジェクト)で「Google Apps Script API」がオンかを確かめる．同意し直すときは `token.json` を削除する |
| 権限が不足すると表示される | `token.json` を削除して同意し直す．実行状況が要らなければ照合なしを選ぶ |
| ログインを確認できない | `credentials.json` の形式と場所，ネットワークを確かめる |
| 404 が記録される | scriptIdが正しいか，そのプロジェクトにアクセスできるかを確かめる |
| バインドされたスクリプトが一覧にない | [scriptIdを集めて](#scriptidを集める)指定する |
| フォルダを調べられない | フォルダのURLか，アクセス権を確かめる．ショートカットではなく元のフォルダを指定する |
| 共有後の一覧に `failed` がある | HTTPの番号を見て，アクセス権とAPIの有効化を確かめ，`--reuse` を付けて調べ直す |
| 保存できない | 保存先が非公開フォルダの中で，既存のファイルと重ならないかを確かめる |
| 結果を読み取れない | 途中まで書かれたか，形式が古い．棚卸しを再実行する |

結果ファイルそのものはAIに渡さない．分析に必要なセル値は，[セルの選択と共有](cells.md)の手順で共有する．GASの変更案を作る場合は，走査で渡したソースとは別に[GASの共有](gas.md)を行う．
