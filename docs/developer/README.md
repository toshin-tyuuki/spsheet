# 開発者ガイド

spsheet は，Google スプレッドシートの構造を読み取り，変更案を確認して適用する Python の uv ワークスペースである．このガイドでは，コード，テスト，数式解析，履歴DBを保守する方法を説明する．利用者向けの手順は [操作ガイド](../user/quickstart.md)，AI向けスキルの役割はルートの [AGENTS.md](../../AGENTS.md) を参照する．

| 作業 | 参照先 |
|---|---|
| コードの変更，テスト，レビュー | [spsheet-dev](../../.agents/skills/spsheet-dev/SKILL.md) |
| 案件の開始と再開 | [spsheet](../../.agents/skills/spsheet/SKILL.md) |
| 実シートへの依頼 | [spsheet-access](../../.agents/skills/spsheet-access/SKILL.md) |
| 構造の取得と把握 | [spsheet-structure](../../.agents/skills/spsheet-structure/SKILL.md) |
| 数式や表の分析 | [spsheet-analysis](../../.agents/skills/spsheet-analysis/SKILL.md) |
| 新しいシートの作成 | [spsheet-create](../../.agents/skills/spsheet-create/SKILL.md) |
| GASの共有，処理の調査，修正案 | [spsheet-gas](../../.agents/skills/spsheet-gas/SKILL.md) |

開発では合成データとモックを使い，認証情報や実案件にアクセスしない．

## 開発と検証

ロックファイルに記録された依存関係を用意し，全テストと依存関係の監査を実行する．

```text
uv sync --locked
uv run --locked --no-sync python -m unittest discover -s tests -v
uv audit --locked
git diff --check
```

テストは，何を読み・承認し・送信し・公開し・記録するかという契約，安全性，健全性に限る．画面の配置，ボタンの文言，クリック手順に依存するテストは新たに置かない．画面に関わる安全上の判断（既定の選択など）は関数に切り出して試験する．既存の画面テストは，変更で壊れた場合や対象の機能がなくなった場合に限って書き換えるか削除する．

GUIテストにはTkとデスクトップ環境が必要である．通常のテストは画像を出力しない．Windowsで合成画面を撮影する場合は，`SPSHEET_CAPTURE_TK=1` を設定して次を実行する．撮影先は `docs/_build/screenshots/` で，対象窓の識別条件は[撮影ヘルパー](../../tests/tk_screenshot.py)にある．

```text
uv run --locked --no-sync python tests/test_review_cells.py
uv run --locked --no-sync python tests/test_policy_ui.py
uv run --locked --no-sync python tests/_manage_ui_probe.py
```

性能測定は[数式解析と合成ベンチマーク](formula.md)，構文の根拠は[Google Sheets数式の公開資料](sheets-syntax.md)を参照する．

## 開発用の環境

通常環境では `packages/*/src/` と実行前フック本体・設定を変更できない．本体やフックを修正する場合は，人が専用端末で `SPSHEET_GUARD_DEV=1` を設定して起動した開発用AIを使う．AI自身で環境を切り替えない．この変数はユーザー共通の設定に保存しない．開発時は鍵や許可データを読めないOSユーザーを使う．作業後は専用端末を閉じ，変更をコミットした後に通常環境で[フックを再確認する](../user/agent-installation.md#hooks)．

開発環境は任意コードを実行できる．実案件のオンライン依頼や管理画面は起動せず，鍵・許可・承認データにも触れない．詳しい判定と保護範囲は[実行前フックの設計](hooks.md)にある．

コマンドの入口（`spsheet-read` など）は作業ディレクトリを `sys.path` に加えずに起動する．作業ディレクトリ内の `gspread.py` などで依存モジュールを差し替えられないようにするためである．`python -m spsheet_get.structure` のようにモジュールとして実行する場合は `python -P` を付ける．

## 依存関係の保守

Python 3.14以降を使う．直接使うライブラリは該当パッケージで宣言する．更新時は `uv lock --upgrade-package パッケージ名` で対象を絞り，`uv sync --locked`，全テスト，必要な性能測定を行う．`uv.lock` を更新し，利用者に影響する変更と更新手順を[変更履歴](../../CHANGELOG.md)に記す．

## パッケージ

| パッケージ | 主な役割 |
| --- | --- |
| [spsheet-core](../../packages/spsheet-core/src/spsheet_core/) | 共通保存先，Google接続，許可・履歴，画面，実行前フック |
| [spsheet-read](../../packages/spsheet-read/src/spsheet_get/) | 構造・数式の取得，セル確認，GASの隠蔽と共有 |
| [spsheet-write](../../packages/spsheet-write/src/spsheet_write/) | Sheets・GASの変更案の検査，確認，適用 |
| [spsheet-auto](../../packages/spsheet-auto/src/spsheet_auto/) | 人が起動する受信方式と管理画面 |

## 変更時に確認する

- 読み取り出力を変える場合は，抽出，限定開示，検査，表示，未対応形式の拒否を追う．
- 変更・適用経路は入力検査，許可判定，人の確認，送信直前の再照合を確認する．
- 保存先や実行ロックは一時ディレクトリに分離し，失敗時の既存データを保つ回帰試験を追加する．
- ハーネスの設定を変える場合は公式資料と照合し，合成イベント試験と実際のハーネスでの確認を区別する．
- 利用者向け，実行AI向け，設計資料のうち影響するものを更新し，リンクと操作例を実装に照合する．

## 保証と運用上の制約

実行前フックはAIツールからの操作を制限する．同じOSユーザーで動く任意のプログラムから認証情報を隔離する機能ではない．別OSユーザー間でファイルを共有する場合は，親ディレクトリを含む実際のアクセス権が意図どおりか確認する．

Google Sheets側には，読み取った状態と更新時点のあいだの外部編集を原子的に防ぐ仕組みがない．送信直前に対象と差分を再照合するが，競合を完全には排除できない．送信後の結果が不明なときは再送せず，試行IDと外部状態を照合する．

履歴DBを更新するときは，同じDBを開くwriter，receiver，管理画面を停止し，DBとWAL等の副ファイル，公開記録・候補を保全してから起動する．手順は[DBの更新と復旧](integration-db.md)を参照する．DBと公開ファイルは一つの原子的操作では更新できないため，送信後のバックアップをそのまま戻してはならない．

別OSユーザー間のACL，実際のGoogle API応答，ハーネス固有のフック起動は，合成試験だけでは確認できない環境固有の事項である．必要な場合に対象環境で個別に確認する．

## 文書の配置

利用者向けの操作手順は `docs/user/`，AIエージェント向けの手順は `docs/operator/`，実装と保守の資料は `docs/developer/` に置く．現行の操作方法と実装契約については，各領域の文書を正本とする．改修時の影響範囲は[システム仕様書](../spec/SPEC.md)の「ファイル相関表」で確認できる．監査や受入の記録はリポジトリに置かず，過去の作業はGit履歴で確認する．

[実行方式と許可判定](on-demand.md) · [ハーネスのフック設計](hooks.md) · [GAS設計](gas.md)

[履歴DB v6の更新と復旧](integration-db.md)
