#!/usr/bin/env bash
# L3 スイッチの IPsec（crypto isakmp / ipsec / map、interface Tunnel の GRE over IPsec・VTI）の確認（fnl/l3switch:13〜）。
# 使い方: bash tools/experiments/l3-ipsec-test.sh [L3スイッチのイメージ] [PCのイメージ]
#   H1(10.1.0.10) ─ S1(eth1 10.1.0.1 / eth2 198.18.1.1) ═ IPsec ═ S2(eth2 198.18.1.2 / eth1 10.2.0.1) ─ H2(10.2.0.10)（eth は no switchport のルーテッドポート）
set -u
SWI="${1:-fnl/l3switch:13}"; PCI="${2:-fnl/pc:3}"
PASS=0; FAIL=0
ok()  { echo "  [OK]   $1"; PASS=$((PASS+1)); }
ng()  { echo "  [NG]   $1"; FAIL=$((FAIL+1)); }
chk() { if eval "$2"; then ok "$1"; else ng "$1"; fi; }
cleanup() { docker rm -f li-s1 li-s2 li-h1 li-h2 >/dev/null 2>&1; }
[ -n "${KEEP:-}" ] || trap cleanup EXIT
docker rm -f li-s1 li-s2 li-h1 li-h2 >/dev/null 2>&1
pid() { docker inspect -f '{{.State.Pid}}' "$1"; }
link() { local a b; a=$(pid "$1"); b=$(pid "$3")
  docker run --rm --privileged --pid=host --net=host --entrypoint sh "$SWI" -c \
    "ip link add t-$a type veth peer name u-$b && ip link set t-$a netns $a && ip link set u-$b netns $b && \
     nsenter -t $a -n ip link set t-$a name $2 && nsenter -t $b -n ip link set u-$b name $4 && \
     nsenter -t $a -n ip link set $2 up && nsenter -t $b -n ip link set $4 up"; }
sw()  { printf 'enable\nconfigure terminal\n%s\nend\n' "$2" | docker exec -i "li-$1" swcli 2>&1 | sed 's/\r//'; }
swx() { printf 'enable\n%s\n' "$2" | docker exec -i "li-$1" swcli 2>&1 | sed 's/\r//'; }
# PC は全ポート DHCP なので、つなぎ直しのあとなどに、付けた固定アドレスが消えることがある。ping の前に付け直す
pcfix() { docker exec li-h1 sh -c 'ip -4 addr show eth1 | grep -q "inet " || { ip addr add 10.1.0.10/24 dev eth1; ip route replace default via 10.1.0.1 dev eth1; }' 2>/dev/null
  docker exec li-h2 sh -c 'ip -4 addr show eth1 | grep -q "inet " || { ip addr add 10.2.0.10/24 dev eth1; ip route replace default via 10.2.0.1 dev eth1; }' 2>/dev/null; }
png() { pcfix; docker exec li-h1 ping -c1 -W2 10.2.0.10 >/dev/null 2>&1; }
wait_for() { local i; for i in $(seq 1 "$1"); do eval "$2" && return 0; sleep 1; done; return 1; }

echo "== ノードを起動"
for n in s1 s2; do docker run -d --name li-$n --cap-add NET_ADMIN --cap-add SYS_ADMIN "$SWI" >/dev/null; done
for n in h1 h2; do docker run -d --init --name li-$n --cap-add NET_ADMIN "$PCI" >/dev/null; done
link li-s1 eth1 li-h1 eth1; link li-s2 eth1 li-h2 eth1; link li-s1 eth2 li-s2 eth2
sleep 6
docker exec li-h1 sh -c 'ip addr add 10.1.0.10/24 dev eth1; ip route replace default via 10.1.0.1 dev eth1'
docker exec li-h2 sh -c 'ip addr add 10.2.0.10/24 dev eth1; ip route replace default via 10.2.0.1 dev eth1'
chk "設定する前は、charon（strongSwan）は動いていない" '! docker exec li-s1 pidof charon >/dev/null'

echo "== サイト間（crypto map を、ルーテッドポートに付ける）"
conf() { # ノード 自分のLAN 自分のWAN 相手のWAN 相手のLAN
sw $1 "ip routing
interface eth1
no switchport
ip address $2.1 255.255.255.0
exit
interface eth2
no switchport
ip address $3 255.255.255.0
exit
ip route $5.0 255.255.255.0 $4
access-list 100 permit ip $2.0 0.0.0.255 $5.0 0.0.0.255
crypto isakmp policy 10
encryption aes 256
hash sha256
group 14
lifetime 3600
exit
crypto isakmp key SECRET address $4
crypto ipsec transform-set TS esp-aes 256 esp-sha256-hmac
exit
crypto ipsec transform-set TSG esp-aes 256 esp-sha256-hmac
mode transport
exit
crypto ipsec profile PROFG
set transform-set TSG
exit
crypto ipsec profile PROFV
set transform-set TS
exit
crypto map CM 10 ipsec-isakmp
set peer $4
set transform-set TS
match address 100
exit
interface eth2
crypto map CM"; }
o1=$(conf s1 10.1.0 198.18.1.1 198.18.1.2 10.2.0); o2=$(conf s2 10.2.0 198.18.1.2 198.18.1.1 10.1.0)
chk "コマンドに、エラーが出ない" '! echo "$o1$o2" | grep -qE "^%|Invalid|Incomplete"'
chk "crypto map を付けると、charon が起動する" 'wait_for 120 "docker exec li-s1 pidof charon >/dev/null && docker exec li-s2 pidof charon >/dev/null"'
chk "H1 から H2 へ ping が通る（最初の通信で IKE が始まる）" 'wait_for 60 "png"'
chk "show crypto isakmp sa に、相手と QM_IDLE が出る" 'swx s1 "show crypto isakmp sa" | grep -qE "^198\.18\.1\.2 +198\.18\.1\.1 +QM_IDLE"'
docker exec li-h1 ping -c4 -W2 10.2.0.10 >/dev/null 2>&1
sa=$(swx s1 "show crypto ipsec sa")
chk "show crypto ipsec sa に、interface・範囲・相手・パケット数が出る" 'echo "$sa" | grep -q "interface: eth2" && echo "$sa" | grep -q "10.1.0.0/255.255.255.0/0/0" && echo "$sa" | grep -q "current_peer 198.18.1.2" && echo "$sa" | grep -qE "#pkts encaps: [1-9]"'
chk "show crypto isakmp policy・transform-set・map・profile が出る" 'swx s1 "show crypto isakmp policy" | grep -q "Diffie-Hellman group:   #14" && swx s1 "show crypto ipsec transform-set" | grep -q "Transform set TS" && swx s1 "show crypto map" | grep -q "Peer = 198.18.1.2" && swx s1 "show crypto ipsec profile" | grep -q "IPSEC profile PROFG"'
run=$(swx s1 "show running-config")
chk "running-config に、crypto の行と interface の crypto map が出る" 'echo "$run" | grep -q "^crypto isakmp policy 10$" && echo "$run" | grep -q "^crypto map CM 10 ipsec-isakmp$" && echo "$run" | sed -n "/^interface eth2/,/^!/p" | grep -q "^ crypto map CM$"'

echo "== GRE over IPsec（interface Tunnel 0）の上の OSPF"
for n in s1 s2; do sw $n "interface eth2
no crypto map CM
exit
no ip route 10.1.0.0 255.255.255.0 198.18.1.1
no ip route 10.2.0.0 255.255.255.0 198.18.1.2" >/dev/null; done
chk "crypto map を外すと、charon が止まる" 'wait_for 60 "! docker exec li-s1 pidof charon >/dev/null"'
tunc() { # ノード 番号 自分のトンネル側 自分のWAN 相手のWAN プロファイル
sw $1 "interface tunnel $2
ip address $3 255.255.255.252
tunnel source $4
tunnel destination $5
tunnel protection ipsec profile $6
ip ospf network point-to-point"; }
o=$(tunc s1 0 172.16.0.1 198.18.1.1 198.18.1.2 PROFG; tunc s2 0 172.16.0.2 198.18.1.2 198.18.1.1 PROFG)
chk "interface tunnel 0 に tunnel の行を入れても、エラーが出ない" '! echo "$o" | grep -qE "^%|Invalid|Incomplete"'
chk "tunnel0 のデバイスができ、アドレスが付く（GRE、multicast あり）" 'wait_for 60 "docker exec li-s1 ip -d link show tunnel0 | grep -q gre && docker exec li-s1 ip -4 addr show tunnel0 | grep -q 172.16.0.1/30"'
sw s1 "router ospf 1
network 172.16.0.0 0.0.0.3 area 0
network 10.1.0.0 0.0.0.255 area 0" >/dev/null
sw s2 "router ospf 1
network 172.16.0.0 0.0.0.3 area 0
network 10.2.0.0 0.0.0.255 area 0" >/dev/null
chk "GRE over IPsec の上で OSPF が Full になり、H1 から H2 へ ping が通る" 'wait_for 120 "swx s1 \"show ip ospf neighbor\" | grep -q Full" && wait_for 60 "png"'
docker exec li-h1 ping -c4 -W2 10.2.0.10 >/dev/null 2>&1
sa=$(swx s1 "show crypto ipsec sa")
chk "show crypto ipsec sa に tunnel0・Transport が出て、カーネルの SA も transport" 'echo "$sa" | grep -q "interface: tunnel0" && echo "$sa" | grep -q "Transport" && docker exec li-s1 ip xfrm state | grep -q "mode transport"'
run=$(swx s1 "show running-config")
chk "running-config の interface Tunnel0 に、tunnel の行が出る" 'echo "$run" | sed -n "/^interface Tunnel0/,/^!/p" | grep -q "^ tunnel source 198.18.1.1$" && echo "$run" | sed -n "/^interface Tunnel0/,/^!/p" | grep -q "^ tunnel protection ipsec profile PROFG$" && echo "$run" | sed -n "/^interface Tunnel0/,/^!/p" | grep -q "^ ip address 172.16.0.1 255.255.255.252$"'

echo "== VTI（tunnel mode ipsec ipv4）の上の BGP"
for n in s1 s2; do sw $n "no interface tunnel 0
router ospf 1
no network 172.16.0.0 0.0.0.3 area 0" >/dev/null; done
chk "interface Tunnel を消すと、デバイスも消える" 'wait_for 60 "! docker exec li-s1 ip link show tunnel0 >/dev/null 2>&1"'
tunv() { sw $1 "interface tunnel 1
ip address $2 255.255.255.252
tunnel source $3
tunnel destination $4
tunnel mode ipsec ipv4
tunnel protection ipsec profile PROFV"; }
o=$(tunv s1 172.16.1.1 198.18.1.1 198.18.1.2; tunv s2 172.16.1.2 198.18.1.2 198.18.1.1)
chk "tunnel mode ipsec ipv4 を入れても、エラーが出ない" '! echo "$o" | grep -qE "^%|Invalid|Incomplete"'
chk "tunnel1 のデバイスは xfrm（VTI）になる" 'wait_for 60 "docker exec li-s1 ip -d link show tunnel1 | grep -q xfrm"'
sw s1 "router bgp 65001
neighbor 172.16.1.2 remote-as 65002
network 10.1.0.0 mask 255.255.255.0" >/dev/null
sw s2 "router bgp 65002
neighbor 172.16.1.1 remote-as 65001
network 10.2.0.0 mask 255.255.255.0" >/dev/null
chk "VTI の上で BGP が Established になり、H1 から H2 へ ping が通る" 'wait_for 150 "swx s1 \"show ip bgp summary\" | grep -qE \"^172\\.16\\.1\\.2 +4 +65002 +[0-9]+ +[0-9]+ +[0-9]+ +[0-9]+ +[0-9]+ +[^ ]+ +[0-9]+\"" && wait_for 60 "png"'
docker exec li-h1 ping -c4 -W2 10.2.0.10 >/dev/null 2>&1
chk "VTI の SA は tunnel1 に紐づき、パケット数が増える" 'swx s1 "show crypto ipsec sa" | grep -q "interface: tunnel1" && swx s1 "show crypto ipsec sa" | grep -qE "#pkts encaps: [1-9]"'

[ -n "${SKIP_RESTART:-}" ] && { swx s1 "show ip bgp summary" | tail -6; swx s1 "show ip route 10.2.0.0" | tail -4; exit 0; }
echo "== 保存と再起動"
swx s1 "write memory" >/dev/null
docker restart li-s1 >/dev/null; sleep 8
chk "再起動しても、crypto と Tunnel の設定が残る" 'swx s1 "show running-config" | grep -q "^crypto map CM 10 ipsec-isakmp$" && swx s1 "show running-config" | grep -q "^interface Tunnel1$" && swx s1 "show running-config" | grep -q "^ tunnel mode ipsec ipv4$"'
chk "再起動しても、charon とトンネルのデバイスが戻る" 'wait_for 120 "docker exec li-s1 pidof charon >/dev/null && docker exec li-s1 ip link show tunnel1 >/dev/null 2>&1"'

echo "== 結果: OK $PASS / NG $FAIL"
[ "$FAIL" -eq 0 ]
