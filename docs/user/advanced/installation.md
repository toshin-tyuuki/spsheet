# 手動で導入する

このページは，AIに頼まずspsheetを導入する人向けである．通常は[AIに導入を頼む手順](../setup.md)を使う．

## 用意するもの

- Windows，macOS（Appleシリコン搭載機のみ），Linuxのいずれか
- Linuxでは，Tkのウィンドウを表示できる環境と，fontconfig，日本語フォント．確認画面で日本語を入力するには，[入力メソッドの設定](../troubleshooting.md#linux-ime)も要る
- Git
- uv
- WindowsではPowerShell 7（`pwsh`）

LinuxとmacOSへの対応は暫定的なものである．確認画面まで実機で試したのは，Windows，WSLgを使ったWSL上のArch Linux，Arch Linux（KDE Plasma，Wayland）である．WSLを使わないArch Linuxでは架空のデータだけで試し，Googleへの接続は確かめていない．macOSは実機未確認である．

[Git](https://git-scm.com/downloads) と [uv](https://docs.astral.sh/uv/getting-started/installation/) は公式配布元から導入する．

## リポジトリを取得する

新しく導入するときは，ターミナルで次を実行する．既に取得している場合は，`README.md`，`AGENTS.md`，`pyproject.toml` が並ぶspsheetフォルダを開き，最後の2行だけを実行する．

```text
git clone https://github.com/toshin-tyuuki/spsheet
cd spsheet
uv sync --locked
uv run --locked --no-sync spsheet-auto check
```

`check` の全項目が「OK」なら，spsheetフォルダをAIエージェントで直接開く．「要対応」が表示された場合は案内に従う．

`uv sync` でプロジェクトが見つからない場合は，ターミナルの作業フォルダに `pyproject.toml` があるか確かめる．

この後のフック確認，Googleの接続設定，鍵の配置は[初期設定の手順](../setup.md#ai)に従う．
