# 開発者ガイド

## 開発環境

Python 3.14以降とuvを使用する．画面のテストにはTkとデスクトップ環境が必要．リポジトリのルートで実行する．

```text
uv sync --locked
uv run --locked --no-sync python -m unittest discover -s tests -v
```

テストには合成データとモックを使う．Googleの認証設定や実シートへの共有は不要．画面を開けない環境では，スキップされたテストと理由を確認する．分析プロジェクトのテストだけを実行する場合は，次のコマンドを使う．

```text
uv run --locked --no-sync python -m unittest discover -s tests -p test_projects.py -v
```

## 開発用の環境

通常利用中は，`packages/*/src/` 以下の編集と，そのパスを含むシェル操作を拒否する．閲覧には読み取りツールを使う．本体の変更やフック本体・設定の変更を明示的に依頼する場合だけ，人が専用の端末で環境変数 `SPSHEET_GUARD_DEV` を `1` に設定し，その端末から開発用のAIを起動する．作業後はAIと専用端末を閉じる．共通設定には保存しない．

保護対象は [protection.py](../../packages/spsheet-core/src/spsheet_core/protection.py) の `FILES` に列挙する．通常は，対象のパスを指定した閲覧・編集と，対象ファイル名を含むシェル操作を拒否する．パスを指定しないリポジトリ全体の検索は止めない．開発時も人専用の操作は拒否し，受信画面は起動しない．変更を確認してコミットした後，通常の環境で[動作確認](../user/agent-installation.md#hooks)を行う．

## パッケージ構成

[uvワークスペース](../../pyproject.toml)の各パッケージをまとめて開発する．

| パッケージ | 主な責務 |
| --- | --- |
| [spsheet-core](../../packages/spsheet-core/src/spsheet_core/) | 共通の列・セル表記，案件ごとの保存先，画面の部品，実行前フック |
| [spsheet-read](../../packages/spsheet-read/src/spsheet_get/) | 構造と数式の抽出，セルの確認・仮名化，出力の検査．旧コマンド `spsheet-get` も同じ実装を使う |
| [spsheet-write](../../packages/spsheet-write/src/spsheet_write/) | 変更案の検査・保存・送信，操作のグループ化，差分確認と適用 |
| [spsheet-auto](../../packages/spsheet-auto/src/spsheet_auto/) | 提案の受信，許可判定，履歴と重複判定．適用処理は書き込みパッケージを使う |

## 変更時の確認事項

- 読み取りでは，既定出力と人が追加した値を区別する．出力形式を変えるときは抽出，検査，表示，旧形式の読み込みを一緒に確認する．
- `project list` は `PROJECT.md` の末尾から最大96バイトを調べ，空白行を除いた最後の行から最終調査日を読み取る．メモや取得結果は開かない．
- `--project` を指定して送信すると，受信ファイルの `project` に案件名，`plan` に変更案が入る．受信側は従来の変更案単体も受け付ける．案件名は表示専用で，許可判定や重複判定には含めない．受信側を更新してから送信側を更新する．
- 保存先は呼び出しごとに決める．既存ファイルの上書き，別案件への書き込み，Gitへの混入を防ぐ．テストには一時フォルダを使う．
- 変更案の作成とシートへの適用は別の処理である．操作を追加するときは，入力の検査，確認画面，承認グループ，自動許可の分類，送信直前の再照合まで確認する．
- 受信処理では，一部承認，権限の失効，通信結果が不明な場合，再起動後の重複判定をテストする．
- フックのテストはツールの入出力を模擬する．各AIが実際にフックを読み込むかは[利用環境で確認する](../user/agent-installation.md#hooks)．

## 文書とスキルの保守

[文書一覧](../README.md)から対象読者に合う場所を選ぶ．利用者の操作は `docs/user/`，実行AIのコマンドと提案の書式は `docs/operator/`，実装と検証の情報はこのフォルダに置く．

[AGENTS.md](../../AGENTS.md) は役割の振り分けと共通の制約を扱う．役割別の指示は `.agents/skills/` の `spsheet` と `spsheet-dev` で管理する．Claude Codeでは [CLAUDE.md](../../CLAUDE.md) と `.claude/skills/` から同じ指示を参照する．
