# frr-router（ルーター用コンテナイメージ）

FRR公式イメージ（`quay.io/frrouting/frr:10.2.1`）に、**VLANサブインターフェースをvtyshの設定から自動で作る
エージェント**（`fnl-subif-agent`）などを足したもの（NAT・DHCP サーバーは下の節）（2026-10-14、経緯は `設計メモ（非公開）`）。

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
docker build -f backend/frr-router/Dockerfile -t fnl/frr:7 .   # リポジトリのルートで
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

## NAT と DHCP サーバー（`fnl/frr:6`、2026-12-08〜）

FRR には NAT も DHCP サーバーも無い。そこで、**`/usr/bin/vtysh` を包み（`fnl-vtysh`）に替え**、本物は `/usr/bin/vtysh.real` に移した。
学生は、いつもの vtysh の中で、Cisco と同じ書き方で打てる。

```
conf t
 interface eth1
  ip nat inside
 interface eth2
  ip nat outside
 exit
 access-list 1 permit 10.0.10.0 0.0.0.255            ! ACL は FRR の access-list をそのまま使う
 ip nat inside source list 1 interface eth2 overload  ! ほかに static（ポート指定も）・pool
 ip dhcp excluded-address 10.0.30.1 10.0.30.99
 ip dhcp pool LAN30                                   ! (dhcp-config) のモードに入る
  network 10.0.30.0 255.255.255.0
  default-router 10.0.30.1
  dns-server 10.0.30.53
  lease 0 12
```

表示：`show ip nat translations`・`show ip nat statistics`・`clear ip nat translation *`・`show ip dhcp binding`・`show ip dhcp pool`・`clear ip dhcp binding *`。
`show running-config` には、FRR の設定と同じ場所に出る（interface の中の `ip nat inside`、最後に `ip dhcp …`・`ip nat …`）。

作り（B→A：今は包み。足す機能が増えたら、入口だけを本格的な CLI に替えられるよう、中身を `rtext.py` に分けた）：

| 部品 | 役目 |
|---|---|
| `fnl-vtysh` | 呼ばれ方で分ける。対話は `fnl_pty.py`。`-c` は、こちらのコマンドがある時だけ自分で実行。`-b`（起動時）は、frr.conf からこちらの行を抜いて本物に読ませる。`-w`（`write memory` の時に watchfrr が呼ぶ）は、本物が書いた frr.conf に、こちらの行を書き足す |
| `fnl_pty.py` | 本物を疑似端末で動かして、間に立つ。画面に出た文字から「いまの行」を追い、Enter・`?`・Tab の時だけ口を出す。`ip ?` は本物の一覧に `nat`・`dhcp` を足す。こちらのコマンドも本物の履歴に残る |
| `rtext.py` | 設定（`/run/fnl-rt/running.json`）、コマンドの解釈、frr.conf との取り出し・差し込み。単体テスト `test_rtext.py` |
| `fnl-rt-agent` | 1秒ごとに設定を見て、nftables の表 `ip fnl_nat`・lo の /32・dnsmasq を合わせる。ACL は `fnl-subif-agent` が写す `/run/fnl-frr-running.conf` から読む |

- NAT・DHCP の解釈と変換は、L3 スイッチと共通（`backend/l2switch/nat.py`・`dhcp.py`・`acl.py` をイメージに入れる）。動的 NAT（overload なし）は NAPT と同じ動きの近似。
- 設定は、FRR と同じく `write memory` で frr.conf に残る。スナップショット・設定つきエクスポートは frr.conf を読むので、そのまま含まれる。
- 包みが扱えない時（画面の行が折り返した等）は、本物にそのまま渡す。最悪でも、本物の `% Unknown command` が出るだけ。
- 確認：`tools/experiments/router-nat-test.sh`（24項目：NAT の各種、DHCP で受け取る、コンソールの `?`・Tab・プールのモード、保存と再起動）。

## IPsec（`fnl/frr:6`、2026-12-08〜。サイト間・GRE over IPsec・VTI、IKEv1）

Cisco の `crypto map` と同じ書き方。strongSwan（charon）を、**設定がある時だけ**起動する（`crypto map` を interface に付けるまで動かない）。実測と設計は `docs/ipsec-spike.md`。

```
access-list 100 permit ip 10.1.0.0 0.0.0.255 10.2.0.0 0.0.0.255       ! 守る通信（FRR の access-list）
crypto isakmp policy 10                                               ! (config-isakmp)#。省くと Cisco の既定（des・sha・group 1・86400秒）
 encryption aes 256
 hash sha256
 group 14
 lifetime 3600
crypto isakmp key SECRET address 198.18.1.2
crypto ipsec transform-set TS esp-aes 256 esp-sha256-hmac            ! (cfg-crypto-trans)#（mode tunnel|transport）
crypto map CM 10 ipsec-isakmp                                         ! (config-crypto-map)#
 set peer 198.18.1.2
 set transform-set TS
 set pfs group14                                                      ! 省略可
 match address 100
interface eth2
 crypto map CM
```

- 表示：`show crypto isakmp sa`・`show crypto isakmp policy`・`show crypto ipsec sa`・`show crypto ipsec transform-set`・`show crypto map`、`clear crypto sa`。
- 開始は、通信が来たら（`start_action = trap`。Cisco と同じ）。IKEv1（主モード）。NAT の背後（NAT-T）も動く（crypto map・GRE over IPsec・VTI）。NAT の背後にいる相手には、`crypto isakmp key KEY address 0.0.0.0 0.0.0.0` を入れる（相手の IKE の ID が、見えるアドレスと違うため。どの相手にも使う鍵になる）。確認：`tools/experiments/router-ipsec-natt-test.sh`（13項目）。
- ACL は、`permit ip` の行だけを守る範囲にする（`deny`・ポート指定・tcp/udp の行は、IPsec では表せないので無視）。
- 中身は `backend/l2switch/ipsec.py`（解釈・swanctl.conf への変換・表示。L3 スイッチと共通にできる）。反映は `fnl-rt-agent`。保存は frr.conf に書き足す（NAT・DHCP と同じ）。
- `bypass-lan`（strongSwan の、つながっているサブネット間を暗号化しない機能）は、イメージで外してある。
- 確認：`tools/experiments/router-ipsec-test.sh`（20項目）、単体テスト `backend/l2switch/test_ipsec.py`。

### トンネル（interface tunnelN）：GRE・GRE over IPsec・VTI
Cisco の `interface Tunnel` と同じ書き方。デバイスは `fnl-rt-agent` が作る（`ip link add … type gre`／`type xfrm`。multicast あり。保護する時は mtu 1400）。アドレスや OSPF・BGP は、FRR のコマンドで設定する。

```
crypto ipsec transform-set TSG esp-aes 256 esp-sha256-hmac
 mode transport                       ! GRE over IPsec は transport、VTI は tunnel（既定）
crypto ipsec profile PROFG             ! (ipsec-profile)#：set transform-set・set pfs・set security-association lifetime seconds
 set transform-set TSG
interface tunnel0
 ip address 172.16.0.1/30
 ip ospf network point-to-point        ! トンネルの上の OSPF（FRR）
 tunnel source eth2                    ! アドレスでもよい
 tunnel destination 198.18.1.2
 tunnel protection ipsec profile PROFG ! 付けなければ、素の GRE
 ! VTI にするなら：tunnel mode ipsec ipv4（transform-set は tunnel、profile を付ける）
```
- GRE over IPsec は、2 台のアドレス間（/32）の通信を、まとめて ESP（transport）で守る。VTI は xfrm インターフェース（`if_id` は名前から決まる）に経路で入れる。
- 確認：`tools/experiments/router-ipsec-tunnel-test.sh`（21項目：素の GRE の上の OSPF → GRE over IPsec → VTI の上の BGP、保存）。
- L3 スイッチにも同じものがある（`backend/l2switch/README.md`）。
- NAT の背後（NAT-T）は、GRE over IPsec・VTI・crypto map とも動く（`tools/experiments/router-ipsec-natt-test.sh`、13項目）。

### IKEv2 と、IKEv1 の攻撃モード
```
crypto ikev2 proposal P1               ! (config-ikev2-proposal)#：encryption aes-cbc-128|192|256|3des、integrity md5|sha1|sha256|sha384|sha512、group
 encryption aes-cbc-256
 integrity sha256
 group 14
crypto ikev2 policy POL                ! proposal P1（無ければ aes256-sha256-modp2048,aes128-sha1-modp1024）
 proposal P1
crypto ikev2 keyring KR                ! (config-ikev2-keyring)# → peer R2 で (config-ikev2-keyring-peer)#
 peer R2
  address 198.18.1.2
  pre-shared-key V2SECRET
crypto ikev2 profile PF                ! match・authentication の local／remote・keyring が揃った時だけ動く
 match identity remote address 198.18.1.2 255.255.255.255
 authentication remote pre-share
 authentication local pre-share
 keyring local KR
crypto map CM 10 ipsec-isakmp
 set ikev2-profile PF                  ! 付けなければ IKEv1。crypto ipsec profile（トンネル）にも同じ行
crypto isakmp peer address 198.18.1.2  ! IKEv1 の攻撃モード（(config-isakmp-peer)#）
 set aggressive-mode password AGGRPW
 set aggressive-mode client-endpoint ipv4-address 198.18.1.1
```
- `show crypto ikev2 sa`（IKEv1 は `show crypto isakmp sa`）。
- 攻撃モード（`set aggressive-mode …` を書いた時）は、strongSwan が既定で拒む「攻撃モード＋PSK」を、`/etc/strongswan.d/fnl-aggressive.conf` で許す（charon を起動し直す）。消すと、また拒む。
- 確認：`tools/experiments/router-ipsec-ikev2-test.sh`（15項目：IKEv2 でサイト間、コンソールのモード、攻撃モード、IKEv2 の VTI）。
- 注意：ルーターの BGP は FRR のまま。eBGP で経路を交換させるには、`no bgp ebgp-requires-policy`（または route-map）が要る（L3 スイッチは、これを自動で入れる）。

### 証明書認証（`crypto key`・`crypto pki`、`authentication rsa-sig`）
CA は、ルーターか L3 スイッチのどれか 1 台が務める（HTTP の 80 番。実装は `ipsec.py` の `PkiServer`）。使う側は、CA に HTTP でつないで、CA の証明書を取り、要求を送って、証明書を受け取る。長い PEM を貼り付ける作りにしなかったのは、vtysh の包みが、画面から 1 行ずつ読むため。
```
! CA にする機器
crypto pki server CA1                  ! (cs-server)#：issuer-name CN=…、grant auto（既定）、lifetime certificate 日数、no shutdown で鍵と CA の証明書を作って動かす
 issuer-name CN=FNL Lab CA
 no shutdown
! 証明書をもらう機器
crypto key generate rsa label K modulus 2048
crypto pki trustpoint TP               ! (ca-trustpoint)#：enrollment url http://A.B.C.D、subject-name、rsakeypair、revocation-check none
 enrollment url http://198.18.1.2
 subject-name CN=r1
 rsakeypair K
crypto pki authenticate TP             ! CA の証明書を取る
crypto pki enroll TP                   ! 要求を送り、証明書を受け取る（自動で許可）
crypto isakmp policy 10
 authentication rsa-sig                ! IKEv1。そろった trustpoint（鍵・証明書・CA）の先頭を使う
crypto ikev2 profile PF                ! IKEv2：authentication local rsa-sig／remote rsa-sig、pki trustpoint TP
```
- 表示：`show crypto pki trustpoints|certificates|server`、`show crypto key mypubkey rsa`。`crypto key zeroize rsa [label K]`。
- 相手の ID は問わず、CA が署名した証明書なら受ける（strongSwan の `cacerts`）。失効の確認（CRL・OCSP）、SCEP、外部の CA はない。
- 実機と違い、秘密鍵と証明書も、設定（running-config・frr.conf）に持つ（`crypto key rsa …`・`crypto pki certificate …` の行。保存・スナップショットで残すため）。
- 確認：`tools/experiments/router-ipsec-pki-test.sh`（28項目）。

## IPv6（`fnl/frr:8`、2026-12-10〜）

アドレス・RA・静的経路・OSPFv3・RIPng は FRR のまま（`ipv6 address`、`ipv6 nd …`、`ipv6 route`、`router ospf6`、`router ripng`）。IPv6 の転送は、トポロジの `sysctls` で起動時に有効にする。
RIPng は、新しいラボから `ripngd` を有効にする（`ovs-helper` の既定の daemons）。古いラボは、daemons の `ripngd=no` を `yes` にして、ルーターを起動し直す。
FRR に無い部分は、L3 スイッチと同じ書き方で、包み（`fnl-vtysh`）が足す。解釈と変換は共通の部品（`acl.py`・`dhcp.py`・`ipsec.py`）。

| コマンド | 内容 |
| --- | --- |
| `ipv6 access-list 名前`（中で `permit｜deny ipv6｜icmp｜tcp｜udp 送信元 [ポート] 宛先 [ポート] [established｜ICMP の種類] [sequence N]`） | IPv6 の ACL。`(config-ipv6-acl)#`。FRR の経路用の `ipv6 access-list 名前 seq … permit …`（1 行）とは、語の数で見分ける |
| `interface …` → `ipv6 traffic-filter 名前 in｜out` | ACL の適用（nftables の `table ip6 fnl_acl6`）。暗黙の拒否の前に、ND（nd-ns・nd-na）を通す |
| `ipv6 dhcp pool 名前`（中で `address prefix`・`prefix-delegation pool`・`dns-server`・`domain-name`） | DHCPv6（Kea の `kea-dhcp6`）。`(config-dhcpv6)#` |
| `ipv6 local pool 名前 X:X::/長さ 割り当ての長さ` | プレフィックス委任（IA_PD）で配るプレフィックスの元 |
| `interface …` → `ipv6 dhcp server 名前`、`ipv6 dhcp relay destination X:X::X [インターフェース]` | DHCPv6 サーバー／リレー（`fnl-dhcp6-relay`） |
| `interface tunnelN` → `tunnel source｜destination`（IPv6）、`tunnel mode gre ipv6` | GRE を IPv6 で運ぶ（`ip6gre`）。IPsec の保護（`tunnel protection`）・VTI は、IPv4 のトンネルだけ |
| `show ipv6 access-list`、`show ipv6 dhcp binding｜pool`、`show ipv6 local pool` | 表示 |

- `interface e1`・`int Ethernet 1`・`interface gi0/1` のような Cisco の書き方は、`interface eth1` に読み替える（FRR は、無い名前の `interface` も黙って作り、そこへの `ip address` はどこにも付かない）。
  `show ip interface brief` は `show interface brief` に読み替える。
- `show ip route`・`show ipv6 route` は、管理用の `eth0`（Docker が付ける既定経路・接続した経路）の行を隠す（カーネルの経路は変えない）。
- 確認：`tools/experiments/router-ipv6-test.sh`（読み替え・RIPng・ACL・DHCPv6〔アドレス・委任・リレー〕・トンネルを含む）。

## 実機確認（2026-10-14、containerlab CLI）

- `int eth1.10` / `ip add` で約1〜2秒後にeth1.10が作られ、トランク越しのVLAN間ルーティングが通る
- `sh run`に出る。`write memory`→ノード停止/起動でも作り直される
- `no ip add` でデバイスも消える
