# 第四次受入監査 R3・R5 GAS候補

GAS候補出力は非公開のローカルファイル操作として扱う．出力先ID，承認済み全ファイルとmanifestの決定的SHA-256，ベース公開世代，選択数を，候補ファイルを作る前に `gas_candidate_intents` と試行台帳へ同一SQLiteトランザクションで記録する．試行と受付記録はこの時点で出力中となる．

候補の各ファイルは `private_open` で0600，候補・各親ディレクトリは一段ずつ0700で作成する．`parents=True` とプロセス全体のumask変更を使わない．書込み後は共有読取側のACL検査でルートから全階層を照合し，非公開stageを候補IDの確定ディレクトリへrenameした後も全ファイルのACLと保存内容digestを再確認する．Windowsでは従来のDACL検査を用いる．原本と公開世代は変更しない．

rename前の失敗はstageを削除し，intent・試行・受付記録を同一トランザクションで未適用終了にする．rename後に履歴確定が失敗した場合は，候補を削除せずintentを残し，結果を `exported_unrecorded` とする．intentの候補IDとdigestによって既存候補を照合し，重複出力しない．候補digestとファイルツリーの照合，出力前にintentが存在すること，rename失敗後のstage破棄と未適用記録，履歴確定障害後の再出力抑止を合成試験で確認する．

## 検証状態

Windows DACL とLinuxのumask 022・077で同一主体の合成試験を実施した．[全件結果](11-stage4.md)を参照．別OS主体の隔離，実電源断，実運用DBは未検証．
