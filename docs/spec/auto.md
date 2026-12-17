---
generated_by: system-spec-writer
system_id: spsheet
doc_type: spec
profile: system
mode: analysis
status: draft
created: 2026-12-17
updated: 2026-12-17
settings: ../../spec-settings.yaml
unit: auto
---

# spsheet / auto — 受信プロトコル，管理，診断

[本編](SPEC.md)の「モジュール詳細」の分冊．出所の短縮パスは「ファイル・コンポーネント一覧」，BR番号は「業務ルールと権限」を参照する．

## 1. プロセスの役割
<!-- section: auto-entry -->

spsheet の `spsheet-auto` は人が用途別に起動する．管理画面と受信プロセスのライフサイクルは独立している．〔コード: auto/cli.py:765，auto/server.py，tests/test_manage.py〕

| コマンド | 実行する処理 | 結果の読み方 |
|---|---|---|
| `manage` | `access.run(dashboard, manage=True)` で管理画面を開く | 実行側の許可・履歴を表示．送信側では開始しない |
| `start` | `listen` で待受けを用意し `serve_one` を反復 | 一度に1接続を処理．処理中に停止した場合は照合が必要 |
| `check` | 作業場所，Python，パッケージ，Tk，保護状態を検査 | ローカル環境の検査．Googleの接続成功は判定しない |
| `check-receiver` | 受信側への疎通を検査 | 業務依頼の適用結果は判定しない |

〔コード: auto/cli.py:765，auto/diagnostics.py:11，core/receiver.py:72，auto/server.py〕

## 2. 転送プロトコル
<!-- section: auto-wire -->

spsheet の[送信側](../../packages/spsheet-core/src/spsheet_core/receiver.py)と[受信側](../../packages/spsheet-auto/src/spsheet_auto/server.py)は同じ結果スキーマを使う．BR-020，BR-021 を参照する．〔コード: core/receiver.py，auto/server.py〕

次の図は受信端末の確認と業務依頼の送信を別の接続で行う順序を示す．〔コード: core/receiver.py:48,95,101，auto/server.py:21,82〕

```mermaid
sequenceDiagram
    participant C as 送信側
    participant R as 受信側
    participant E as 実行関数
    C->>R: 認証付きの版照会
    R-->>C: 対応スキーマ
    alt 互換性あり
        C->>R: 新規接続とチャレンジ
        R-->>C: 乱数と認証コード
        C->>R: 認証コードと依頼JSON
        R->>R: 検証と引数の再解析
        R->>E: 読み取りまたは変更
        E-->>R: 処理結果
        R-->>C: 認証コードと応答
        C->>C: 結果形式と依頼参照を照合
    else 版が不一致
        C->>C: 本依頼を送らず終了
    end
```

- `listen` はループバックの動的ポートに束縛する．待受け用の排他下でセッション情報を一時ファイルから置き換え，終了時に削除を試みる．業務処理側の排他とは対象が異なる．〔コード: auto/server.py，core/access.py:774〕
- `encode` は非有限数を拒否する．`receive` は改行込み4000000バイト以内の1行を読む．チャレンジと乱数は各32バイト．HMAC-SHA256の入力にはサーバー確認，依頼，結果を区別する接頭辞を使う．〔コード: core/receiver.py:23–70，auto/server.py:82〕
- `dispatch` は疎通・版照会と業務依頼を分離する．読み取りは `execution.read_request`，書き込みは案件名・確認フラグの検査と `changes.plan_from_obj` を経由する．再確認と追記の再入力は転送経路に載せない．〔コード: auto/server.py:21–80，write/cli.py:609〕

## 3. 結果と障害の切り分け
<!-- section: auto-result -->

spsheet の受信側は依頼参照と結果を処理単位に設定し，人向けテキストと機械向け投影を分ける．機械応答は送信側で `Outcome` に再構成し，投影し直した結果と照合する．〔コード: auto/server.py:21，core/receiver.py:101，core/outcome.py〕

| 障害点 | 結果・影響 |
|---|---|
| 版の不一致 | `unsupported`．業務依頼は未送信 |
| 接続・認証時の通信例外 | 交換開始前なら `connection_unconfirmed`．既に別の処理中の可能性がある |
| 受信後の入力検査 | `_InvalidRequest` は `invalid` に変換 |
| 実行中の予期しない例外 | `unknown` と固定の理由を返す．生の例外は応答に含めない |
| 交換開始後の切断または応答不整合 | BR-021．管理画面の試行と対象を照合 |

〔コード: core/receiver.py:101，auto/server.py:21，auto/cli.py:71,112〕

## 4. 回帰テスト
<!-- section: auto-tests -->

spsheet の受信機能では，入力の再検査と切断時の効果の扱いをそれぞれ確認する．〔コード: tests/test_receiver.py，tests/test_manage.py，tests/test_diagnostics.py〕

- [test_receiver.py](../../tests/test_receiver.py) で直接実行への切替防止，再確認の転送拒否，送信後切断を確認する．
- [test_manage.py](../../tests/test_manage.py) で管理画面単独の起動と未確定証跡の扱いを確認する．
- [test_diagnostics.py](../../tests/test_diagnostics.py) で環境診断を確認する．OSユーザーが異なる構成では，本編 Q-001 の確認が別途必要になる．
