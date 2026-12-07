# frr-router（ルーター用コンテナイメージ）

FRR公式イメージ（`quay.io/frrouting/frr:10.2.1`）に、**VLANサブインターフェースをvtyshの設定から自動で作る
エージェント**（`fnl-subif-agent`）を足したもの（2026-10-14、経緯は `設計メモ（非公開）`）。

FRRはVLANデバイス（`eth1.10`）を自分では作れないが、存在しないインターフェースにも設定は入れられ、
デバイスができた時点でアドレス等を適用する。エージェントは2秒ごとに`show running-config`を見て（2026-10-15に1秒から変更。vtyshの起動がルーター1台あたりCPU約2.5%を使っていたため）、

- `interface ethN.V` があり、カーネルにデバイスが無ければ `ip link add link ethN name ethN.V type vlan id V` で作る
- running-configから消えた（`no ip address`等で設定が空になった）サブインターフェースはデバイスも削除する

これで学生はCiscoと同じ感覚でサブインターフェースを設定できる（省略形も通る）。

```
conf t
int eth1.10
 ip add 10.10.0.1/24
```

`write memory` しておけば、再起動後もfrr.confの設定から同じように作り直される。
注意：FRRは動いているインターフェースを`no interface`で消せない（`only inactive interfaces can be deleted`）。
消すときは`no ip address ...`で設定を空にする。VLAN IDは名前の「.」の後ろ（1〜4094）で決まる。

## ビルド

```sh
docker build -f backend/frr-router/Dockerfile -t fnl/frr:5 .   # リポジトリのルートで
```

## LLDP/CDP（`fnl/frr:3`、2026-10-14〜）

lldpd（`-ccc -l -H 0`）を動かし、LLDPとCDPv2を送る。スイッチの`show lldp neighbors`・`show cdp neighbors`に
ルーターが出る（Capability R）。名乗る名前は`/etc/frr/frr.conf`のhostname（無ければrunning-config、さらに無ければ
コンテナのホスト名）。FRRではvtyshの`hostname`がそのセッションの中でしか効かないため、実際にはGUIのノード名に
なることが多い。ルーター側で近隣を見るコマンド（vtyshの`show lldp neighbors`）は無い。

## ログを syslog サーバーへ送る（`fnl/frr:5`、2026-12-02〜）

FRR の vtysh には、リモートの syslog サーバーを指定するコマンドが無い（`log syslog`・`log facility` はローカル宛て）。そこで、
サブインターフェースと同じく、**FRR が受け付ける設定を、エージェントが読んで動く**形にした（`fnl-syslog-fwd`）。

```
conf t
 log file syslog@10.0.20.10 informational   ! syslog@ の後ろが送り先。末尾のレベルが下限（trap）
 log record-priority                                          ! 行ごとの重大度が付く（無ければ informational 扱い）
 log facility local5                                          ! 無ければ local7（Cisco の既定）
```

- 送るもの：FRR のログファイルに足された行（BGP の隣接、`log-adjacency-changes` を付けた OSPF の隣接、VRRP など）と、リンクの上げ下げ
  （`%LINK-3-UPDOWN`。FRR のログには出ないので、carrier を見て作る）。UDP 514、Cisco と同じ `<PRI>連番: …` の形。
- ディレクトリは書かない。FRR は、相対のファイル名の頭に `/` を付けて開く（`show running-config` には `log file //syslog@10.0.20.10 informational` と出る）ので、起動時に `/` を frr が書ける（sticky）ようにしてある。
- 送り先は1つ（FRR の `log file` は1つだけ）。`no log file …` で止まる。`write memory` すれば、再起動後も同じ。
- 確認：`tools/experiments/router-syslog-test.sh`（受け手を立てて、7項目）、単体テスト `test_syslog_fwd.py`。

## 実機確認（2026-10-14、containerlab CLI）

- `int eth1.10` / `ip add` で約1〜2秒後にeth1.10が作られ、トランク越しのVLAN間ルーティングが通る
- `sh run`に出る。`write memory`→ノード停止/起動でも作り直される
- `no ip add` でデバイスも消える
