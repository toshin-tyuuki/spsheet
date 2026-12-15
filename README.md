# spsheet

Googleスプレッドシートの構造と数式を調べ，必要なセル値を人の確認後に共有し，変更案を確認して適用するためのツールである．人が取得したGoogle Apps Script（GAS）も，認証情報などを確認・隠蔽してから分析に使え，人が選んだ変更を非公開の候補ファイルに出力できる．原本への取り込みと再共有は人が別に行う．

**[クイックスタート](docs/user/quickstart.md)** から始める．Google側の準備は[サービスアカウントの設定](docs/user/service-account.md)を参照．

**旧版から更新する場合**　初回起動で履歴DBがv5に移行する．先に受信側を含む全プロセスを停止し，[バックアップと移行手順](docs/developer/integration-db.md)を確認する．送信側と受信側をそろえて更新してから再起動する．

[文書一覧](docs/README.md) · [開発者ガイド](docs/developer/README.md) · [変更履歴](CHANGELOG.md)
