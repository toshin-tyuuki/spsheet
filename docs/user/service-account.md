# 共有先とサービスアカウントの鍵を管理する

<a id="api"></a>
<a id="create"></a>
<a id="key"></a>
初めて接続するときは，クイックスタートで[Google Sheets APIの有効化とアカウント作成](quickstart.md#api)，[ファイルの共有](quickstart.md#share)，[鍵の配置](quickstart.md#key)を順に行う．設定済みのアカウントで別のファイルを調べるときは，そのファイルを共有すればよい．

<a id="roles"></a>
<a id="share"></a>
## 調査するファイルを追加する

1. [サービス アカウント](https://console.cloud.google.com/iam-admin/serviceaccounts)で利用中のプロジェクトを選び，対象アカウントのメールアドレスをコピーする．
2. 対象スプレッドシートの「共有」に貼り付け，下表で用途に合う権限を選んで確定する．「一般的なアクセス」は変えない．
3. 「共有」を開き直し，アドレスと権限を確かめる．参照先の別ファイルも直接調べるときは，そのファイルにも閲覧権限が必要になる．

| 使い方 | 対象スプレッドシートの「共有」で指定する権限 |
| --- | --- |
| 構造・数式の調査，見出し・セル値の取得 | 閲覧者 |
| 上記に加えて変更案を適用する | 編集者 |
| 読み取りと書き込みでアカウントを分ける | 読み取り用は閲覧者，書き込み用は変更を認めるファイルだけ編集者 |

権限はファイル内の全タブに及ぶ．編集者は既存タブも削除できる．同じサービスアカウントの鍵を使う人やプログラムは，そのアカウントに共有されたすべてのファイルに接続できる．担当者や業務ごとに閲覧範囲を分けるには，アカウントを分ける．spsheetでAIへの開示を「限定」にしても，鍵を使って読める範囲は変わらない．

<a id="writer"></a>
## 読み取りと書き込みを分ける場合

書き込みを一部の利用者だけに認める場合は，書き込み用に別のサービスアカウントを作る．同じアカウントで鍵を2本発行しても，Google側の共有権限は分かれない．

書き込み用の鍵は既定の鍵とは別の非公開フォルダに置く．人が実際の鍵ファイルの絶対パスに置き換え，AIまたは受信プロセスを起動する前に，起動するターミナルで設定する．

PowerShell

```powershell
$env:SPSHEET_WRITE_KEY = "C:\private\spsheet-writer.json"
```

macOS・Linux

```sh
export SPSHEET_WRITE_KEY="$HOME/.config/gspread/spsheet-writer.json"
```

未設定時は書き込みにも既定の鍵を使う．同じOSユーザーで動くプログラムから鍵を隔離したい場合は，[実行ユーザーを分ける](auto.md#実行ユーザーを分ける)．

<a id="check"></a>
## 接続できないとき

通常はGoogle Sheets APIとサービスアカウントのJSON鍵を使う．Drive API，Apps Script API，個人ログイン用のOAuthクライアントは不要である．鍵を作成できない場合は管理者に作成権限と組織の制限を確認する．個人のGoogleログインでは代用できない．

既定の鍵はWindowsでは `%APPDATA%\gspread\service_account.json`，macOS・Linuxでは `~/.config/gspread/service_account.json` に置く．受信方式では受信プロセスを起動するユーザーの保存先を確認する．

`spsheet-auto check` はローカル環境だけを検査する．Googleへの接続は，機密情報を含まないテスト用のスプレッドシートを共有して確認する．

- **読み取り**　[AIの動作確認](agent-installation.md#hooks)後にテスト用シートのタブ一覧と数式を調べるようAIに依頼する．人が直接確認する場合は[手動取得](reference.md#structure)を使う．取得に成功したら対象とタブ数を確認する．
- **書き込み**　書き込みも使う場合だけ，テスト用シートに空のタブを1枚追加する案を確認画面で適用する．シートを開いてタブが増えたことを確かめる．提案の作成だけでは編集権限を確認できない．

| 症状 | 確認すること |
| --- | --- |
| 鍵が見つからない | 起動したOSユーザー，配置先，拡張子．書き込み用は絶対パスと起動元のターミナル |
| 認証に失敗する | JSON鍵の種類，アカウントや鍵が無効になっていないか，PCの時計 |
| API無効・403・ファイルが見つからない | APIを有効にしたプロジェクト，対象ID，共有先のメールアドレス，組織の共有制限 |
| 取得できるが適用できない | 書き込み用アカウントの編集権限，保護された範囲，spsheet側の禁止設定 |

## 鍵を更新・廃止するとき，漏洩が疑われるとき

- **更新**　新しい鍵を作り，利用箇所を切り替え，受信プロセスなどを起動し直す．接続を確認して旧鍵を無効化し，他の利用箇所にも影響がないと確認してから旧鍵を削除する．
- **利用終了**　不要になったファイルの共有を解除する．専用鍵が不要になったらGoogle Cloud側で無効化・削除し，端末のコピーも処分する．
- **漏洩の疑い**　該当鍵を速やかに無効化し，管理者へ連絡する．共有範囲と利用記録を確認し，必要な鍵を再発行する．端末のファイルを消すだけでは，流出したコピーは無効にならない．

[Googleの鍵のローテーション](https://cloud.google.com/iam/docs/key-rotation) · [鍵の管理に関する推奨事項](https://cloud.google.com/iam/docs/best-practices-for-managing-service-account-keys)


## 公式資料

[APIの有効化](https://developers.google.com/workspace/guides/enable-apis) · [サービスアカウントの作成](https://cloud.google.com/iam/docs/service-accounts-create) · [Google Sheets APIの権限範囲](https://developers.google.com/workspace/sheets/api/scopes) · [鍵の作成と削除](https://cloud.google.com/iam/docs/keys-create-delete) · [gspreadの鍵の保存先](https://docs.gspread.org/en/latest/oauth2.html#for-bots-using-service-account)
