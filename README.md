# spsheet

Googleスプレッドシートの構造を調べ，タブやセル，数式，書式などの変更を提案・適用するツール．

- `spsheet-read` は構造と数式を読み取る．必要なセル値だけ人が画面で選べる．従来の `spsheet-get` も使える．
- `spsheet-write` はAIが変更案を作り，人が専用環境で変更内容を確認して一括適用する．[変更の手順](docs/write.md)を参照．
- `spsheet-core` は列記号の変換や画面の共通部品を提供する．

## AIに分析を頼む場合

[初期設定](docs/getting-started.md#setup)が済んだら，対象のURLと調べたいことをAIに伝える．

> このスプレッドシートの構造と数式を取得して，集計の仕組みを説明して．

AIはアクセスを許可されたシートの構造と数式を自動で取得する．追加でセルの値が必要なときだけ，[確認画面](docs/getting-started.md#cells)で共有するセルを選んで保存し，保存先をチャットで伝える．

## 自分で構造を取得する場合

```text
uv sync --locked
uv run --locked --no-sync spsheet-read structure スプレッドシートID -o output/structure.json
```

全シートの数式，エラー種別，入力規則，条件付き書式，名前付き範囲，シート間の依存関係が，`output/structure.json` に入る．コマンドはWindows（PowerShell）とmacOS・Linuxで共通である．初めて使う場合は，[はじめての使い方](docs/getting-started.md)から読む．

## 読み取りの認証

対象のスプレッドシートをサービスアカウントに閲覧者として共有し，gspreadの既定の場所にサービスアカウントのJSON鍵を置く．読み取り専用のスコープを使うので，シートやGASは変更されない．鍵の内容は出力しない．設定の詳細は[gspreadの認証ガイド](https://docs.gspread.org/en/latest/oauth2.html#for-bots-using-service-account)を参照する．

## 読み取りコマンド

| コマンド | 用途 |
| --- | --- |
| `structure` | 数式・構造をJSONに抽出する． |
| `review-cells` | 人がセルの値を画面で選び，保存する． |
| `review-output` | JSONをAIへ渡す前に，含まれる文字列を確認する． |
| `check` | 保存したJSONが既定出力かどうかを判定する．値は表示しない． |
| `show` | 保存したJSONを，概要やシート単位で読む． |

## 出力に入るもの

- 数式は，相対参照をそろえて同じ形をまとめる．エラーは種別と範囲だけで，メッセージは取得しない．
- 通常セルの入力値と計算結果は取得しない．見出しなどの値が必要なときは，人が `--header` で範囲を指定するか，`review-cells` で選ぶ．
- 数式内の文字列・URL，入力規則・条件付き書式の条件値，スプレッドシート名，シート名，名前付き範囲名，数式が参照するシート名，`IMPORTRANGE` の参照先IDは，そのまま出力する．人名などが含まれ得るので，共有する前に確認する．

オプションと出力JSONの詳細は[リファレンス](docs/reference.md)にある．

## AIで使うとき

AIの操作は [AGENTS.md](AGENTS.md) に従い，取得や開示の範囲を広げる操作は人が行う．これは同じOSアカウント上の運用ルールであり，技術的なアクセス制御ではない．準備と権限設定は[AIエージェント向けインストールガイド](docs/agent-installation.md)，AI向けの手順は [SKILL.md](.agents/skills/spsheet-get/SKILL.md) に書いてある．

## テスト

```powershell
uv run --locked --no-sync python -m unittest discover -s tests -v
```

テストは合成データとモックを使い，Googleには接続しない．
