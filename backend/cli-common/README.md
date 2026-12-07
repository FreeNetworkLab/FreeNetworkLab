# ノード共通の CLI の部品（`clikit.py`）

RADIUS サーバー（`rdcli`）と、これから作るサーバーのノード（`svcli`）が使う、Cisco 風の CLI の部品（2026-12-01〜）。

- コマンドの木と解釈（略語、`?` のヘルプ、Tab の補完、`do`）、質問（`ask`・`pick`）、番号のメニュー（`run_menu`）、初期設定（`run_setup`）、入力のループ（`run`）。
- 使い方：`CliBase` を継承し、`ARG_CHECK`・`ARG_HELP`・`BANNER` と、`build_grammar()`・`hostname()`・`on_start()` を書く。コマンドの中身（設定の読み書き）は、ノードごとに持つ。
- スイッチの CLI（`backend/l2switch/swcli.py`）は、規模が違うので、この部品を使わない。
- イメージには、`COPY backend/cli-common/clikit.py /usr/local/bin/clikit.py` で入れる（リポジトリのルートでビルドする）。リポジトリの中で直接動かすときは、`rdcli.py` が、この場所を探す。
- テスト：`cd backend/cli-common && python3 -m unittest test_clikit`（CI にも入っている）。ノード側のテスト（`backend/radius/test_rdcli.py`）が、部品の使い方の確認も兼ねる。
- 出力の絞り込み：`show … | include|exclude|begin 正規表現`（`execute_piped`。どのノードでも使える）。
- 使っているノード：RADIUS（`backend/radius/rdcli.py`）、サーバー（`backend/server/svcli.py`）。
