# AIの設定と実行前フック

初めて設定するときは，[spsheetのフォルダを開く](setup.md#ai)．「実行前フックを確認できません」と表示された場合は，Gitで取得したフォルダを開いているか，フック本体や設定に未コミットの変更がないかを確認する．原因が分かるまで実シートは扱わない．

<a id="codex-hooks"></a>
<a id="claude-hooks"></a>
<a id="更新後の確認"></a>
[Codexの承認](setup.md#codex-hooks) · [Claude Codeの信頼設定](setup.md#claude-hooks) · [更新後の確認](setup.md#更新後の確認) · [フックの動作確認](setup.md#hooks)

## 操作が拒否されたとき

フックは，鍵や許可データへのアクセス，人専用の操作などを拒否する（判定の一覧は[実行前フックの設計](../developer/hooks.md)）．AIは，取得も変更案も spsheet の正規のコマンドで行い，許可の規則と人の確認を通す．

拒否されると，AIはその操作と，それに依存する作業を止めて報告する．再試行や別の手段での実行はしない．例外は入力の構文を解析できなかった拒否だけで，AIは構文だけを直して1回だけ送り直す．報告を受けたら操作の内容と理由を確認する．

人専用のコマンドは，AIの画面から実行すると「この操作は人だけが実行できます」と表示して止まることがある．AIに頼まず，自分で[ターミナルを開いて](setup.md#terminal)実行する．

<a id="sandbox"></a>
## AIからの依頼だけが「履歴DBの保存先を開けない」で止まるとき

自分で管理画面を開けるのに，AIからの依頼だけが `history_access` で止まる場合は，AIのサンドボックスが書き込み先を制限していることがある．spsheetは，依頼のたびにホームの `.spsheet-auto` へ履歴を記録するため，そこに書き込めないと処理を始めない．

1. AIの許可画面で，`spsheet-read request` か `spsheet-write plan` のコマンドだけを，サンドボックスの外で実行することを許可する．サンドボックス全体は無効にしない．`.spsheet-auto` には許可設定と履歴があるので，AIが自由に書き込めるフォルダにも加えない．
2. AIに，新しい依頼として出し直すよう頼む．

許可画面が出ない場合は，使っているAI製品のサンドボックスの設定を確かめる．自分の端末でも同じ理由で止まる場合は，`.spsheet-auto` のアクセス権とディスクの状態を確かめる．どちらの場合も，履歴DBを移行したり削除したりしない．

自分の端末で実行した `spsheet-auto check` が `OK` でも，AIの側から書き込めるとは限らない．

## フックで防げないこと

フックは，設定したツールの操作だけを検査する．AIが書いたスクリプトの中の処理や，別のコネクタ・画面操作までは防げない．信頼できないコードやツールが動く環境では，自動許可を使わない．

フックの仕様は [Codex](https://developers.openai.com/codex/hooks/)，[Claude Code](https://code.claude.com/docs/en/hooks)，[Antigravity](https://antigravity.google/docs/hooks/)，[Muse Code](https://dev.meta.ai/docs/muse-code/extending)，[OpenCode](https://opencode.ai/docs/build/plugins/) の各ガイドを参照．
