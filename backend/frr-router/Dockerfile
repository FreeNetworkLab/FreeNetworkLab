# ルーター用イメージ（2026-10-14）。FRR公式イメージに、VLANサブインターフェースを
# vtyshの設定から自動で作るエージェント（fnl-subif-agent）を足したもの。詳細はREADME.md
#   fnl/frr:1（2026-10-14）：サブインターフェースのエージェント
#   fnl/frr:2（2026-10-14）：lldpd（LLDP/CDPv2を送り、スイッチの show lldp/cdp neighbors に出る）
#   fnl/frr:3（2026-10-15）：lldpdが送らなくなったら起動し直す（fnl-lldpd-start）
#   fnl/frr:4（2026-11-18）：/licenses（ライセンスの明記）を追加。ビルドの文脈をリポジトリのルートに変更
#   fnl/frr:5（2026-12-02）：ログを syslog サーバーへ送る（fnl-syslog-fwd。`log file syslog@A.B.C.D [レベル]`・`log facility`）
#   fnl/frr:6（2026-12-08）：NAT と DHCP サーバー（vtysh の包み fnl-vtysh、fnl-rt-agent。nftables・conntrack・dnsmasq）。
#                           本物の vtysh は /usr/bin/vtysh.real に移す。NAT・DHCP の中身は L3 スイッチと共通（backend/l2switch/nat.py・dhcp.py・acl.py）
#   fnl/frr:6 に、IPsec（crypto isakmp / ipsec / map。strongSwan の charon を、設定がある時だけ起動。ipsec.py）も含める（2026-12-08）
#   fnl/frr:7（2026-12-10）：コンソールの貼り付けの修正（fnl_pty.py）。複数行の貼り付けで、こちらの独自コマンドが本物に渡って Unknown command になる不具合と、
#                           画面の幅で折り返す長い行で、いまの行を取り違える不具合を直す。端末の幅の変更も追う
#   fnl/frr:8（2026-12-10）：IPv6 の ACL（ipv6 access-list・ipv6 traffic-filter）、DHCPv6（ipv6 dhcp pool・server・relay、プレフィックス委任。Kea の kea-dhcp6 と fnl-dhcp6-relay）、
#                           IPv6 のトランスポートのトンネル（ip6gre）。interface e1 → eth1 の読み替え、show ip interface brief、管理用 eth0 の経路を show ip route に出さない
#   fnl/frr:9（2026-12-11）：interface の名前を、実在するもの（eth・そのサブインターフェース・Cisco 風の別名・tunnel）だけに絞る。
#                           t1・s1・ppp0 など実在しない名前は弾く（FRR は無い名前の interface も黙って作ってしまうため）
#   fnl/frr:10（2026-12-11）：router ospf 1（Cisco のプロセス番号）を router ospf に読み替え（FRR は普通のモードでは番号を受け付けないため）。
#                            ip address A.B.C.D M.M.M.M（マスク形式）を ip address A.B.C.D/M（プレフィックス長）に読み替え
#   fnl/frr:11（2026-12-11）：OSPF の network A.B.C.D <ワイルドカード|サブネットマスク> area N を network A.B.C.D/M area N に読み替え
#                            （FRR の ospfd は /長さ 形しか受けないため。Cisco 風のワイルドカードもサブネットマスクも通せるようにする）
#   bypass-lan は外してある（同じセグメントの相手との通信が暗号化されなくなるため。docs/ipsec-spike.md）
#
#   docker build -f backend/frr-router/Dockerfile -t fnl/frr:11 .      ← リポジトリのルートで
FROM quay.io/frrouting/frr:10.2.1
RUN apk add --no-cache lldpd nftables conntrack-tools dnsmasq strongswan kea-dhcp6 \
 && printf 'bypass-lan {\n  load = no\n}\n' > /etc/strongswan.d/charon/bypass-lan.conf
COPY backend/frr-router/fnl-subif-agent backend/frr-router/fnl-start backend/frr-router/fnl-lldpd-start backend/frr-router/fnl-syslog-fwd \
     backend/frr-router/fnl-rt-agent /usr/local/bin/
COPY backend/frr-router/rtext.py backend/frr-router/fnl_pty.py backend/l2switch/nat.py backend/l2switch/dhcp.py backend/l2switch/ipsec.py backend/l2switch/acl.py backend/l2switch/routeview.py /usr/local/lib/fnl/
COPY backend/frr-router/fnl-vtysh /usr/local/bin/fnl-vtysh
COPY backend/l2switch/fnl-dhcp6-relay /usr/local/bin/fnl-dhcp6-relay
RUN chmod 755 /usr/local/bin/fnl-subif-agent /usr/local/bin/fnl-start /usr/local/bin/fnl-lldpd-start /usr/local/bin/fnl-syslog-fwd \
              /usr/local/bin/fnl-rt-agent /usr/local/bin/fnl-vtysh \
 && mv /usr/bin/vtysh /usr/bin/vtysh.real && ln -s /usr/local/bin/fnl-vtysh /usr/bin/vtysh
# ライセンスの明記（2026-11-18〜）：このリポジトリの LICENSE、外部ソフトの一覧、GPL-2.0、入っている Alpine のパッケージの一覧
COPY LICENSE THIRD-PARTY-LICENSES.md licenses/GPL-2.0.txt /licenses/
COPY backend/docker/collect-licenses.sh /tmp/collect-licenses.sh
RUN sh /tmp/collect-licenses.sh /licenses && rm /tmp/collect-licenses.sh
CMD ["/usr/local/bin/fnl-start"]
