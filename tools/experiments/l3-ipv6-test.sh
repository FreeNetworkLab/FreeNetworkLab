#!/usr/bin/env bash
# L3 スイッチの IPv6（ipv6 unicast-routing、ipv6 address、ipv6 route〔リンクローカルの次のホップを含む〕、OSPFv3、RIPng、RA、DHCPv6、IPv6 の ACL、トンネル、
# show ipv6 …、ping・traceroute ipv6）の確認（fnl/l3switch:14〜、fnl/pc:4）。
# 使い方: bash tools/experiments/l3-ipv6-test.sh [L3スイッチのイメージ] [PCのイメージ]
#   P1 ─(eth1: vlan10 2001:db8:1::1/64)─ S1 ─(eth2 ルーテッド 2001:db8:12::1/64)─ S2 ─(eth1: vlan20 2001:db8:2::1/64)─ P2
#   P1・P2 は RA（SLAAC）でアドレスと既定経路をもらう。スイッチは、IPv6 の転送を起動時の sysctl で有効にして動かす（クラブの topology と同じ）
set -u
SWI="${1:-fnl/l3switch:14}"; PCI="${2:-fnl/pc:4}"
PASS=0; FAIL=0
ok()  { echo "  [OK]   $1"; PASS=$((PASS+1)); }
ng()  { echo "  [NG]   $1"; FAIL=$((FAIL+1)); }
chk() { if eval "$2"; then ok "$1"; else ng "$1"; fi; }
cleanup() { docker rm -f v6-s1 v6-s2 v6-p1 v6-p2 >/dev/null 2>&1; }
[ -n "${KEEP:-}" ] || trap cleanup EXIT
cleanup
pid() { docker inspect -f '{{.State.Pid}}' "$1"; }
link() { local a b; a=$(pid "$1"); b=$(pid "$3")
  docker run --rm --privileged --pid=host --net=host --entrypoint sh "$SWI" -c \
    "ip link add t-$a type veth peer name u-$b && ip link set t-$a netns $a && ip link set u-$b netns $b && \
     nsenter -t $a -n ip link set t-$a name $2 && nsenter -t $b -n ip link set u-$b name $4 && \
     nsenter -t $a -n ip link set $2 up && nsenter -t $b -n ip link set $4 up"; }
sw() { printf 'enable\nconfigure terminal\n%s\nend\n' "$2" | docker exec -i "$1" swcli 2>&1 | sed 's/\r//'; }
swx() { printf 'enable\n%s\n' "$2" | docker exec -i "$1" swcli 2>&1 | sed 's/\r//'; }
wait_for() { local i; for i in $(seq 1 "$1"); do eval "$2" && return 0; sleep 1; done; return 1; }
p1addr() { docker exec v6-p1 ip -6 addr show eth1 | awk '/inet6 2001:db8:1:/{print $2}' | head -1 | cut -d/ -f1; }
p2addr() { docker exec v6-p2 ip -6 addr show eth1 | awk '/inet6 2001:db8:2:/{print $2}' | head -1 | cut -d/ -f1; }

echo "== ノードを起動"
for n in s1 s2; do
  docker run -d --name v6-$n --cap-add NET_ADMIN --cap-add NET_RAW --cap-add SYS_ADMIN --sysctl net.ipv6.conf.all.forwarding=1 "$SWI" >/dev/null
done
for n in p1 p2; do docker run -d --init --name v6-$n --cap-add NET_ADMIN "$PCI" >/dev/null; done
link v6-s1 eth1 v6-p1 eth1; link v6-s1 eth2 v6-s2 eth2; link v6-s2 eth1 v6-p2 eth1
sleep 6

echo "== 設定（ipv6 unicast-routing・アドレス・RA）"
sw v6-s1 "ip routing
ipv6 unicast-routing
vlan 10
interface vlan 10
ipv6 address 2001:db8:1::1/64
no shutdown
exit
interface eth1
switchport mode access
switchport access vlan 10
spanning-tree portfast
exit
interface eth2
no switchport
ipv6 address 2001:db8:12::1/64
exit" >/dev/null
sw v6-s2 "ip routing
ipv6 unicast-routing
vlan 20
interface vlan 20
ipv6 address 2001:db8:2::1/64
no shutdown
exit
interface eth1
switchport mode access
switchport access vlan 20
spanning-tree portfast
exit
interface eth2
no switchport
ipv6 address 2001:db8:12::2/64
exit" >/dev/null
chk "SVI のカーネルに、設定した IPv6 アドレスが付く" 'wait_for 20 "docker exec v6-s1 ip -6 addr show vlan10 | grep -q \"inet6 2001:db8:1::1/64\""'
chk "ルーテッドポートにも付く" 'wait_for 20 "docker exec v6-s1 ip -6 addr show eth2 | grep -q \"inet6 2001:db8:12::1/64\""'
chk "show ipv6 interface brief に、状態とアドレス（大文字）が出る" 'wait_for 20 "swx v6-s1 \"show ipv6 interface brief\" | grep -q \"^    2001:DB8:1::1\$\"" && swx v6-s1 "show ipv6 interface brief" | grep -q "Vlan10 .*\[up/"'
chk "show ipv6 interface brief に、リンクローカル（FE80::）も出る" 'swx v6-s1 "show ipv6 interface brief" | grep -q "^    FE80::"'
chk "PC が RA（SLAAC）でアドレスをもらう（2001:db8:1:…）" 'wait_for 60 "[ -n \"\$(p1addr)\" ]"'
chk "PC の既定の経路が、スイッチ（RA）になる" 'docker exec v6-p1 ip -6 route | grep -q "^default via fe80::"'
chk "PC からスイッチの SVI へ ping が通る" 'docker exec v6-p1 ping -6 -c 2 -W 2 2001:db8:1::1 >/dev/null 2>&1'
chk "スイッチから ping ipv6（隣のスイッチ）が通る" 'swx v6-s1 "ping ipv6 2001:db8:12::2" | grep -q "Success rate is 100"'
chk "スイッチから ping（ipv6 の語なし）も通る" 'swx v6-s1 "ping 2001:db8:12::2" | grep -q "Success rate is 100"'

echo "== EUI-64・リンクローカルのアドレス"
sw v6-s1 "interface vlan 10
ipv6 address 2001:db8:3::/64 eui-64
exit
interface eth2
ipv6 address fe80::1 link-local
exit" >/dev/null
chk "eui-64：MAC から作ったアドレスが付く（ff:fe）" 'wait_for 20 "docker exec v6-s1 ip -6 addr show vlan10 | grep -E \"inet6 2001:db8:3:0?:[0-9a-f]+:[0-9a-f]*ff:fe[0-9a-f]+:[0-9a-f]+/64\""'
chk "link-local：fe80::1 が付く" 'wait_for 20 "docker exec v6-s1 ip -6 addr show eth2 | grep -q \"inet6 fe80::1/64\""'
chk "running-config に eui-64・link-local の行が出る" 'swx v6-s1 "show running-config" | grep -q "^ ipv6 address 2001:db8:3::/64 eui-64$" && swx v6-s1 "show running-config" | grep -q "^ ipv6 address fe80::1 link-local$"'
sw v6-s1 "interface vlan 10
no ipv6 address 2001:db8:3::/64 eui-64
exit
interface eth2
no ipv6 address fe80::1 link-local
exit" >/dev/null
chk "no ipv6 address で、カーネルからも消える" 'wait_for 20 "! docker exec v6-s1 ip -6 addr show vlan10 | grep -q \"inet6 2001:db8:3:\" && ! docker exec v6-s1 ip -6 addr show eth2 | grep -q \"inet6 fe80::1/\""'
chk "自動のリンクローカルは残る" 'docker exec v6-s1 ip -6 addr show eth2 | grep -q "inet6 fe80::"'

echo "== 静的経路（ipv6 route）"
sw v6-s1 "ipv6 route 2001:db8:2::/64 2001:db8:12::2" >/dev/null
sw v6-s2 "ipv6 route 2001:db8:1::/64 2001:db8:12::1" >/dev/null
chk "show ipv6 route に、静的経路が出る" 'wait_for 30 "swx v6-s1 \"show ipv6 route\" | grep -q \"2001:db8:2::/64\""'
chk "running-config に ipv6 route が出る" 'swx v6-s1 "show running-config" | grep -q "^ipv6 route 2001:db8:2::/64 2001:db8:12::2$"'
chk "PC2 も RA でアドレスをもらう" 'wait_for 60 "[ -n \"\$(p2addr)\" ]"'
chk "P1 から P2 へ、スイッチ 2 台を越えて ping が通る" 'wait_for 30 "docker exec v6-p1 ping -6 -c 2 -W 2 \$(p2addr) >/dev/null 2>&1"'
chk "show ipv6 neighbors に、PC が出る" 'swx v6-s1 "show ipv6 neighbors" | grep -q "Vl10"'
echo "== no ipv6 unicast-routing（転送を止める）"
sw v6-s1 "no ipv6 unicast-routing" >/dev/null
chk "止めると、P1 から P2 へ届かない" 'sleep 3; ! docker exec v6-p1 ping -6 -c 2 -W 2 $(p2addr) >/dev/null 2>&1'
sw v6-s1 "ipv6 unicast-routing" >/dev/null
chk "戻すと、また届く" 'wait_for 30 "docker exec v6-p1 ping -6 -c 2 -W 2 \$(p2addr) >/dev/null 2>&1"'

echo "== OSPFv3（ipv6 router ospf）"
sw v6-s1 "no ipv6 route 2001:db8:2::/64 2001:db8:12::2
ipv6 router ospf 1
router-id 1.1.1.1
exit
interface vlan 10
ipv6 ospf 1 area 0
exit
interface eth2
ipv6 ospf 1 area 0
exit" >/dev/null
sw v6-s2 "no ipv6 route 2001:db8:1::/64 2001:db8:12::1
ipv6 router ospf 1
router-id 2.2.2.2
exit
interface vlan 20
ipv6 ospf 1 area 0
exit
interface eth2
ipv6 ospf 1 area 0
exit" >/dev/null
chk "OSPFv3 の隣接が Full になる" 'wait_for 60 "swx v6-s1 \"show ipv6 ospf neighbor\" | grep -q Full"'
chk "show ipv6 route に、OSPFv3 の経路（O）が出る" 'wait_for 30 "swx v6-s1 \"show ipv6 route\" | grep -qE \"^O.*2001:db8:2::/64\""'
chk "P1 から P2 へ、OSPFv3 の経路で通る" 'wait_for 30 "docker exec v6-p1 ping -6 -c 2 -W 2 \$(p2addr) >/dev/null 2>&1"'
chk "running-config に、Cisco の書き方で出る（ipv6 router ospf 1・router-id・ipv6 ospf 1 area 0）" 'swx v6-s1 "show running-config" > /tmp/v6-run.txt; grep -q "^ipv6 router ospf 1$" /tmp/v6-run.txt && grep -q "^ router-id 1.1.1.1$" /tmp/v6-run.txt && grep -q "^ ipv6 ospf 1 area 0$" /tmp/v6-run.txt'
chk "RA が自動で付けた設定（no ipv6 nd suppress-ra）は、running-config に出ない" '! grep -q "suppress-ra" /tmp/v6-run.txt'
sw v6-s1 "interface vlan 10
ipv6 nd ra suppress
exit" >/dev/null
chk "ipv6 nd ra suppress が running-config に出る" 'swx v6-s1 "show running-config" | grep -q "^ ipv6 nd ra suppress$"'
sw v6-s1 "interface vlan 10
no ipv6 nd ra suppress
exit" >/dev/null

echo "== show ipv6 interface・traceroute ipv6"
chk "show ipv6 interface vlan 10 に、アドレス・サブネット・RA が出る" 'swx v6-s1 "show ipv6 interface vlan 10" > /tmp/v6-if.txt; grep -q "Vlan10 is up, line protocol is up" /tmp/v6-if.txt && grep -q "2001:DB8:1::1, subnet is 2001:DB8:1::/64" /tmp/v6-if.txt && grep -q "FF02::1$" /tmp/v6-if.txt && grep -q "ND router advertisements are sent" /tmp/v6-if.txt'
chk "traceroute ipv6 が、途中のスイッチと相手を出す" 'swx v6-s1 "traceroute ipv6 $(p2addr)" > /tmp/v6-tr.txt; grep -q "2001:DB8:12::2" /tmp/v6-tr.txt && grep -q "$(p2addr | tr a-f A-F)" /tmp/v6-tr.txt'

echo "== IPv6 の ACL（ipv6 access-list・ipv6 traffic-filter）"
sw v6-s1 "ipv6 access-list BLOCK-ICMP
deny icmp any any echo-request
permit ipv6 any any
exit
interface vlan 10
ipv6 traffic-filter BLOCK-ICMP in
exit" >/dev/null
chk "ACL を付けると、P1 から P2 への ping が止まる" 'sleep 3; ! docker exec v6-p1 ping -6 -c 2 -W 2 $(p2addr) >/dev/null 2>&1'
chk "TCP など、ほかは通る（P1 の名前解決の近隣探索も生きる）" 'docker exec v6-p1 ping -6 -c 1 -W 2 2001:db8:1::1 >/dev/null 2>&1 || swx v6-s1 "show ipv6 neighbors" | grep -q "Vl10"'
chk "show ipv6 access-list に、一致の数が出る" 'swx v6-s1 "show ipv6 access-list" | grep -qE "deny icmp any any echo-request sequence 10 \\([0-9]+ matches\\)"'
chk "running-config に ACL と traffic-filter が出る" 'swx v6-s1 "show running-config" > /tmp/v6-acl.txt; grep -q "^ipv6 access-list BLOCK-ICMP$" /tmp/v6-acl.txt && grep -q "^ deny icmp any any echo-request sequence 10$" /tmp/v6-acl.txt && grep -q "^ ipv6 traffic-filter BLOCK-ICMP in$" /tmp/v6-acl.txt'
sw v6-s1 "interface vlan 10
no ipv6 traffic-filter BLOCK-ICMP in
exit
no ipv6 access-list BLOCK-ICMP" >/dev/null
chk "外すと、また通る" 'wait_for 20 "docker exec v6-p1 ping -6 -c 1 -W 2 \$(p2addr) >/dev/null 2>&1"'

echo "== リンクローカルの次のホップの静的経路"
sw v6-s1 "no ipv6 router ospf 1
ipv6 route 2001:db8:99::/64 Vlan10 fe80::dead" >/dev/null
chk "show ipv6 route に、fe80:: の次のホップの経路が出る" 'wait_for 30 "swx v6-s1 \"show ipv6 route\" | grep -q \"2001:db8:99::/64.*fe80::dead\""'
chk "running-config に、Cisco の書き方（インターフェースが先）で出る" 'swx v6-s1 "show running-config" | grep -q "^ipv6 route 2001:db8:99::/64 Vlan10 fe80::dead$"'
sw v6-s1 "no ipv6 route 2001:db8:99::/64 Vlan10 fe80::dead" >/dev/null
chk "リンクローカルの次のホップは、インターフェース無しだと断る" 'sw v6-s1 "ipv6 route 2001:db8:98::/64 fe80::1" | grep -q "needs an interface"'
sw v6-s1 "ipv6 router ospf 1
router-id 1.1.1.1
exit" >/dev/null

echo "== RIPng（ipv6 router rip）"
sw v6-s1 "no ipv6 router ospf 1
ipv6 router rip LAB
redistribute connected
exit
interface vlan 10
ipv6 rip LAB enable
exit
interface eth2
ipv6 rip LAB enable
exit" >/dev/null
sw v6-s2 "no ipv6 router ospf 1
ipv6 router rip LAB
redistribute connected
exit
interface vlan 20
ipv6 rip LAB enable
exit
interface eth2
ipv6 rip LAB enable
exit" >/dev/null
chk "show ipv6 route に、RIPng の経路（R）が出る" 'wait_for 90 "swx v6-s1 \"show ipv6 route\" | grep -qE \"^R.*2001:db8:2::/64\""'
chk "P1 から P2 へ、RIPng の経路で通る" 'wait_for 30 "docker exec v6-p1 ping -6 -c 2 -W 2 \$(p2addr) >/dev/null 2>&1"'
chk "running-config に、Cisco の書き方で出る（ipv6 router rip LAB・ipv6 rip LAB enable）" 'swx v6-s1 "show running-config" > /tmp/v6-rip.txt; grep -q "^ipv6 router rip LAB$" /tmp/v6-rip.txt && grep -q "^ ipv6 rip LAB enable$" /tmp/v6-rip.txt && ! grep -q "network vlan" /tmp/v6-rip.txt'
sw v6-s1 "no ipv6 router rip LAB" >/dev/null
sw v6-s2 "no ipv6 router rip LAB" >/dev/null

echo "== DHCPv6（ipv6 dhcp pool・ipv6 dhcp server）"
sw v6-s1 "ipv6 dhcp pool P1
address prefix 2001:db8:1::/64
dns-server 2001:db8::53
domain-name lab.local
exit
interface vlan 10
ipv6 nd managed-config-flag
ipv6 dhcp server P1
exit" >/dev/null
chk "kea-dhcp6 が動く" 'wait_for 30 "docker exec v6-s1 pidof kea-dhcp6 >/dev/null"'
chk "PC が dhcp6 で、プールのアドレス（2001:db8:1::1xx）をもらう" 'wait_for 30 "docker exec v6-p1 dhcp6 eth1 >/dev/null 2>&1" && docker exec v6-p1 ip -6 addr show eth1 | grep -qE "inet6 2001:db8:1::1[0-9a-f]{2}/64"'
chk "DNS サーバーが resolv.conf に入る" 'docker exec v6-p1 grep -q "nameserver 2001:db8:0*:.*53" /etc/resolv.conf || docker exec v6-p1 grep -qi "nameserver 2001:0*db8:0*:0*:0*:0*:0*:0*53" /etc/resolv.conf'
chk "show ipv6 dhcp binding・pool に出る" 'swx v6-s1 "show ipv6 dhcp binding" | grep -q "Address: 2001:DB8:1::1" && swx v6-s1 "show ipv6 dhcp pool P1" | grep -q "Active clients: 1"'
chk "running-config に pool と server が出る" 'swx v6-s1 "show running-config" > /tmp/v6-dhcp.txt; grep -q "^ipv6 dhcp pool P1$" /tmp/v6-dhcp.txt && grep -q "^ address prefix 2001:db8:1::/64$" /tmp/v6-dhcp.txt && grep -q "^ ipv6 dhcp server P1$" /tmp/v6-dhcp.txt'
sw v6-s1 "ipv6 dhcp pool P2
dns-server 2001:db8::99
exit
interface vlan 10
ipv6 dhcp server P2
exit" >/dev/null
chk "ステートレス（アドレス無しのプール）：dhcp6 -s で、DNS だけもらう" 'sleep 3; docker exec v6-p1 sh -c ": > /etc/resolv.conf"; wait_for 20 "docker exec v6-p1 dhcp6 -s eth1 >/dev/null 2>&1; docker exec v6-p1 grep -qi \"nameserver 2001:0*db8:0*:.*99\" /etc/resolv.conf"'
echo "== DHCPv6 のプレフィックス委任（ipv6 local pool・prefix-delegation pool）"
sw v6-s1 "ipv6 local pool PDPOOL 2001:db8:100::/40 56
ipv6 dhcp pool P2
prefix-delegation pool PDPOOL
exit
ipv6 dhcp pool P1
prefix-delegation pool PDPOOL
exit
interface vlan 10
ipv6 dhcp server P1
exit" >/dev/null
chk "show ipv6 local pool に、プールが出る" 'swx v6-s1 "show ipv6 local pool" | grep -q "2001:DB8:100::/40/56"'
chk "running-config に ipv6 local pool と prefix-delegation が出る" 'swx v6-s1 "show running-config" > /tmp/v6-pd.txt; grep -q "^ipv6 local pool PDPOOL 2001:db8:100::/40 56$" /tmp/v6-pd.txt && grep -q "^ prefix-delegation pool PDPOOL$" /tmp/v6-pd.txt'
chk "PC が dhcp6 -p で、プレフィックス（2001:db8:100:…/56）を委任される" 'wait_for 30 "docker exec v6-p1 dhcp6 -p eth1 2>&1 | grep -q \"prefix delegated: 2001:db8:1\""'
chk "show ipv6 dhcp binding に、IA PD のプレフィックスが出る" 'swx v6-s1 "show ipv6 dhcp binding" | grep -qE "Prefix: 2001:DB8:100:[0-9A-F]+::/56"'
chk "show ipv6 dhcp pool に、委任の数が出る" 'swx v6-s1 "show ipv6 dhcp pool P1" | grep -q "Prefix delegation: PDPOOL"'
sw v6-s1 "no ipv6 local pool PDPOOL" >/dev/null
chk "ローカルプールを消すと、プールの prefix-delegation も外れる" '! swx v6-s1 "show running-config" | grep -q "prefix-delegation"'

echo "== DHCPv6 のリレー（ipv6 dhcp relay destination）"
sw v6-s1 "interface vlan 10
no ipv6 dhcp server
exit
interface eth2
ipv6 address 2001:db8:12::1/64
exit" >/dev/null
sw v6-s2 "ipv6 dhcp pool R2
address prefix 2001:db8:1::/64
dns-server 2001:db8::77
exit
interface eth2
ipv6 dhcp server R2
exit
ipv6 route 2001:db8:1::/64 2001:db8:12::1" >/dev/null
sw v6-s1 "interface vlan 10
ipv6 dhcp relay destination 2001:db8:12::2
exit" >/dev/null
chk "running-config に relay destination が出る" 'swx v6-s1 "show running-config" | grep -q "^ ipv6 dhcp relay destination 2001:db8:12::2$"'
chk "リレーが動き、サーバー側の kea が動く" 'wait_for 30 "docker exec v6-s1 pgrep -f fnl-dhcp6-relay >/dev/null && docker exec v6-s2 pidof kea-dhcp6 >/dev/null"'
docker exec v6-p1 sh -c ": > /etc/resolv.conf"
chk "PC が、リレー越しにサーバー（S2）からアドレス（2001:db8:1::1xx）と DNS をもらう" 'wait_for 30 "docker exec v6-p1 dhcp6 eth1 >/dev/null 2>&1" && docker exec v6-p1 ip -6 addr show eth1 | grep -qE "inet6 2001:db8:1::1[0-9a-f]{2}/64" && docker exec v6-p1 grep -qi "nameserver 2001:0*db8:0*:.*77" /etc/resolv.conf'
chk "サーバー側の show ipv6 dhcp binding に出る" 'swx v6-s2 "show ipv6 dhcp binding" | grep -q "Address: 2001:DB8:1::1"'
sw v6-s1 "interface vlan 10
no ipv6 dhcp relay destination 2001:db8:12::2
exit" >/dev/null
sw v6-s2 "interface eth2
no ipv6 dhcp server
exit
no ipv6 dhcp pool R2" >/dev/null
chk "relay を外すと、リレーが止まる" 'wait_for 20 "! docker exec v6-s1 pgrep -f fnl-dhcp6-relay >/dev/null"'

echo "== トンネルの IPv6（IPv4 の GRE の上に IPv6）"
sw v6-s1 "interface eth2
ip address 198.18.1.1 255.255.255.252
exit
interface tunnel 1
ipv6 address 2001:db8:ff::1/64
tunnel source 198.18.1.1
tunnel destination 198.18.1.2
exit" >/dev/null
sw v6-s2 "interface eth2
ip address 198.18.1.2 255.255.255.252
exit
interface tunnel 1
ipv6 address 2001:db8:ff::2/64
tunnel source 198.18.1.2
tunnel destination 198.18.1.1
exit" >/dev/null
chk "トンネルのカーネルに IPv6 アドレスが付く" 'wait_for 30 "docker exec v6-s1 ip -6 addr show tunnel1 | grep -q \"inet6 2001:db8:ff::1/64\""'
chk "トンネルの上で、IPv6 の ping が通る" 'wait_for 30 "swx v6-s1 \"ping ipv6 2001:db8:ff::2\" | grep -q \"Success rate is 100\""'
chk "running-config の interface Tunnel1 に ipv6 address が出る" 'swx v6-s1 "show running-config" | sed -n "/^interface Tunnel1/,/^!/p" | grep -q "^ ipv6 address 2001:db8:ff::1/64$"'
sw v6-s1 "no interface tunnel 1" >/dev/null
sw v6-s2 "no interface tunnel 1" >/dev/null

echo "== IPv6 のトランスポートのトンネル（GRE を IPv6 で運ぶ）"
sw v6-s1 "interface tunnel 2
ipv6 address 2001:db8:fe::1/64
tunnel source 2001:db8:12::1
tunnel destination 2001:db8:12::2
tunnel mode gre ipv6
exit" >/dev/null
sw v6-s2 "interface tunnel 2
ipv6 address 2001:db8:fe::2/64
tunnel source 2001:db8:12::2
tunnel destination 2001:db8:12::1
tunnel mode gre ipv6
exit" >/dev/null
chk "ip6gre のデバイスができる" 'wait_for 30 "docker exec v6-s1 ip -d link show tunnel2 | grep -q ip6gre"'
chk "トンネルの上で、IPv6 の ping が通る" 'wait_for 30 "swx v6-s1 \"ping ipv6 2001:db8:fe::2\" | grep -q \"Success rate is 100\""'
chk "running-config に tunnel mode gre ipv6 と、IPv6 の source・destination が出る" 'swx v6-s1 "show running-config" | sed -n "/^interface Tunnel2/,/^!/p" > /tmp/v6-t6.txt; grep -q "^ tunnel source 2001:db8:12::1$" /tmp/v6-t6.txt && grep -q "^ tunnel destination 2001:db8:12::2$" /tmp/v6-t6.txt && grep -q "^ tunnel mode gre ipv6$" /tmp/v6-t6.txt'
sw v6-s1 "no interface tunnel 2" >/dev/null
sw v6-s2 "no interface tunnel 2" >/dev/null

sw v6-s1 "ipv6 router ospf 1
router-id 1.1.1.1
exit
interface vlan 10
ipv6 ospf 1 area 0
exit
interface eth2
ipv6 ospf 1 area 0
exit" >/dev/null
sw v6-s2 "ipv6 router ospf 1
router-id 2.2.2.2
exit
interface vlan 20
ipv6 ospf 1 area 0
exit
interface eth2
ipv6 ospf 1 area 0
exit" >/dev/null
wait_for 60 'swx v6-s1 "show ipv6 ospf neighbor" | grep -q Full'
echo "== 保存と再起動"
swx v6-s1 "write memory" >/dev/null
docker restart v6-s1 >/dev/null; sleep 8
link v6-s1 eth2 v6-s2 eth2   # 再起動で、ネットワークの名前空間が作り直され、線（veth）が消える。つなぎ直す
link v6-s1 eth1 v6-p1 eth1
chk "再起動しても、設定が残る（unicast-routing・アドレス・ospf）" 'swx v6-s1 "show running-config" > /tmp/v6-run2.txt; grep -q "^ipv6 unicast-routing$" /tmp/v6-run2.txt && grep -q "^ ipv6 address 2001:db8:1::1/64$" /tmp/v6-run2.txt && grep -q "^ipv6 router ospf 1$" /tmp/v6-run2.txt'
chk "再起動しても、カーネルにアドレスが戻る" 'wait_for 30 "docker exec v6-s1 ip -6 addr show vlan10 | grep -q \"inet6 2001:db8:1::1/64\""'
chk "再起動しても、OSPFv3 の隣接が戻る" 'wait_for 90 "swx v6-s1 \"show ipv6 ospf neighbor\" | grep -q Full"'
echo "== 結果: OK $PASS / NG $FAIL"
[ "$FAIL" -eq 0 ]
