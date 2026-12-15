# GAS候補出力・公開世代の統合状況

2026-12-15時点の実装記録．本変更は合成データだけを使用し，GAS原本・本番サービスには接続しない．

## 実装

- 変更レビューは選択済み操作の最終合成差分を再表示し，その内容を非公開候補として出力する．原本への自動適用，ロールバック，再共有は行わない．候補は新しいIDのディレクトリに作られ，manifestは元共有manifestのdigest，選択操作ID，変更前後のdigestを記録する．
- GAS試行を共通台帳に登録し，`PREPARED → REVIEW → READY → DISPATCHING → EXPORTED` と，拒否・見送り・履歴未確定の各終端状態を使う．AI向け結果は共通の `Outcome` を返し，attempt IDと候補の人向けIDを混同しない．
- 共有元は `sources/<label>/releases/rel-<id>/` の不変世代として配置する．READY世代はactive pointerから参照できず，`before_visible` callbackの成功後にのみ可視renameを行う．可視rename後に異常があれば `PublicationUncertain` として区別する．active pointerは確認済みの `PUBLISHED` 世代にだけ向く．旧世代は保持する．
- `before_visible` はrename直前の権限版再照合・台帳更新に用いる．公開先のACL検査が通らない場合は公開を拒否する．N5の相対パスはUnicode NFCとcasefoldの同名衝突，およびファイルと親子パスの衝突を拒否する．
- `gas.verify()` はprivate registryのactive generationだけを返し，受領digestと完全なファイル集合を照合する．旧固定パスやディレクトリ探索から公開世代を推測しない．

## 検証状況

Windowsの合成フォルダで公開，世代照合，公開直前の中止，可視化後の障害，候補出力を検証した．ACLはWin32 APIで所有者と許可先を検査する．OWNER RIGHTSを所有者以外の利用者と誤判定していた．所有者限定の許可とEveryoneへの許可を区別し，確認不能時は公開しない．独立したOSユーザー間の静的共有は未検証で，利用できない．

公開元は非公開側の `sources/<ProjectId>/archive/<ReleaseId>/` にも保全する．一覧だけでなく，検証したバイト列そのものを利用する．可視化の成否を確定できない世代を残して次の公開を行わない．[候補の最終差分](screens/gas-final.png)では改行とBOM，検索・ページ移動を確認した．原本取り込みとApps Scriptへの反映は人が別に行う．
