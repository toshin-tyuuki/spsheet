# spsheet

**更新前に**　履歴DBは初回起動でv5へ移行する．[全プロセスの停止とバックアップ](docs/developer/integration-db.md#移行運用)を先に行う．[第四次修正記録](docs/developer/10-stage4.md)と[検証・出荷条件](docs/developer/11-stage4.md)も参照する．

Googleスプレッドシートの構造と数式を調べ，必要なセル値を人の確認後に共有し，変更案を確認して適用するためのツールである．人が取得したGoogle Apps Script（GAS）も，認証情報などを確認・隠蔽してから分析に使え，人が選んだ変更を非公開の候補ファイルに出力できる．原本への取り込みと再共有は人が別に行う．

更新前に[権限DBの移行と復旧](docs/developer/integration-db.md)を確認する．旧版の全プロセスを停止してバックアップを取る．[機械可読の結果](docs/user/results.md)と[統合検証の状況](docs/developer/integration.md)も参照．

**[クイックスタート](docs/user/quickstart.md)** から始める．Google側の準備は[サービスアカウントの設定](docs/user/service-account.md)を参照．

[文書一覧](docs/README.md) · [開発者ガイド](docs/developer/README.md) · [変更履歴](CHANGELOG.md)
