#!/usr/bin/env bash
# NAT（L3 スイッチの ip nat …）の確認：静的・ポートの静的・NAPT（出口のアドレス／プール）・変換表・保存。
# 使い方: bash tools/experiments/nat-test.sh [L3スイッチのイメージ] [PCのイメージ]
#   IN(10.0.10.10) ─(eth1: vlan10 inside 10.0.10.1/24)─ L3SW ─(eth2: vlan20 outside 10.0.20.1/24)─ OUT(10.0.20.10)
set -u
SWI="${1:-fnl/l3switch:13}"; PCI="${2:-fnl/pc:3}"
PASS=0; FAIL=0
ok()  { echo "  [OK]   $1"; PASS=$((PASS+1)); }
ng()  { echo "  [NG]   $1"; FAIL=$((FAIL+1)); }
chk() { if eval "$2"; then ok "$1"; else ng "$1"; fi; }
cleanup() { docker rm -f nt-sw nt-in nt-out >/dev/null 2>&1; }
[ -n "${KEEP:-}" ] || trap cleanup EXIT
docker rm -f nt-sw nt-in nt-out >/dev/null 2>&1
pid() { docker inspect -f '{{.State.Pid}}' "$1"; }
link() { local a b; a=$(pid "$1"); b=$(pid "$3")
  docker run --rm --privileged --pid=host --net=host --entrypoint sh "$SWI" -c \
    "ip link add t-$a type veth peer name u-$b && ip link set t-$a netns $a && ip link set u-$b netns $b && \
     nsenter -t $a -n ip link set t-$a name $2 && nsenter -t $b -n ip link set u-$b name $4 && \
     nsenter -t $a -n ip link set $2 up && nsenter -t $b -n ip link set $4 up"; }
sw() { printf 'enable\nconfigure terminal\n%s\nend\n' "$1" | docker exec -i nt-sw swcli 2>&1 | sed 's/\r//'; }
swx() { printf 'enable\n%s\n' "$1" | docker exec -i nt-sw swcli 2>&1 | sed 's/\r//'; }
wait_for() { local i; for i in $(seq 1 "$1"); do eval "$2" && return 0; sleep 1; done; return 1; }
# IN が OUT の（毎回違う）ポートに繋いで、OUT から見た相手のアドレスを返す
peer() { local port=$((20000 + RANDOM % 20000)) i out=""
  docker exec -d nt-out sh -c "nc -l -p $port >/dev/null 2>&1"
  for i in 1 2 3 4 5 6 7 8; do docker exec nt-out busybox netstat -tln 2>/dev/null | grep -q ":$port " && break; sleep 0.3; done
  docker exec nt-in sh -c "echo x | nc -w2 $1 $port >/dev/null 2>&1"
  for i in 1 2 3 4 5 6; do
    out=$(docker exec nt-out busybox netstat -tn 2>/dev/null | awk -v p=":$port\$" '$4 ~ p {print $5; exit}')
    [ -n "$out" ] && break; sleep 0.3; done
  echo "$out" | sed 's/^::ffff://; s/:[0-9]*$//'
  docker exec nt-out sh -c 'pkill nc' >/dev/null 2>&1; }

echo "== ノードを起動"
docker run -d --name nt-sw --cap-add NET_ADMIN --cap-add SYS_ADMIN "$SWI" >/dev/null
docker run -d --init --name nt-in --cap-add NET_ADMIN "$PCI" >/dev/null
docker run -d --init --name nt-out --cap-add NET_ADMIN "$PCI" >/dev/null
link nt-sw eth1 nt-in eth1; link nt-sw eth2 nt-out eth1
sleep 5
docker exec nt-in sh -c 'ip addr add 10.0.10.10/24 dev eth1; ip route replace default via 10.0.10.1 dev eth1' 2>&1 | head -2
docker exec nt-out sh -c 'ip addr add 10.0.20.10/24 dev eth1; ip route replace default via 10.0.20.1 dev eth1' 2>&1 | head -2

echo "== L3 スイッチ（vlan10 = inside、vlan20 = outside）"
sw "ip routing
vlan 10
vlan 20
interface vlan 10
ip address 10.0.10.1 255.255.255.0
ip nat inside
no shutdown
interface vlan 20
ip address 10.0.20.1 255.255.255.0
ip nat outside
no shutdown
interface eth1
switchport mode access
switchport access vlan 10
spanning-tree portfast
interface eth2
switchport mode access
switchport access vlan 20
spanning-tree portfast" >/dev/null
chk "NAT なしでも、IN から OUT へ ping が通る" 'wait_for 20 "docker exec nt-in ping -c1 -W1 10.0.20.10 >/dev/null 2>&1"'
chk "NAT なしの時、OUT から見た IN のアドレスは、そのまま 10.0.10.10" '[ "$(peer 10.0.20.10)" = 10.0.10.10 ]'

echo "== 静的 NAT"
sw "ip nat inside source static 10.0.10.10 10.0.20.100" >/dev/null
# エージェントは FRR の起動中、次の周期に進めない（起動から1分近く）。最初の NAT が入るまで待つ
chk "NAT の表（nftables）が入る" 'wait_for 90 "docker exec nt-sw nft list table ip fnl_nat >/dev/null 2>&1"'
chk "OUT から見た IN のアドレスが、10.0.20.100 になる" 'wait_for 15 "[ \"\$(peer 10.0.20.10)\" = 10.0.20.100 ]"'
chk "OUT から 10.0.20.100 へ ping が通る（外→内の変換。ARP にも答える）" 'wait_for 15 "docker exec nt-out ping -c1 -W1 10.0.20.100 >/dev/null 2>&1"'
chk "show ip nat translations に、静的の行が出る" 'swx "show ip nat translations" | grep -qE "^--- +10.0.20.100 +10.0.10.10"'
chk "show ip nat translations に、変換中の接続が出る" 'docker exec nt-in ping -c1 -W1 10.0.20.10 >/dev/null; swx "show ip nat translations" | grep -qE "icmp +10.0.20.100:.* +10.0.10.10:"'

echo "== NAPT（出口のインターフェース）"
sw "no ip nat inside source static 10.0.10.10 10.0.20.100
access-list 1 permit 10.0.10.0 0.0.0.255
ip nat inside source list 1 interface vlan 20 overload" >/dev/null
chk "OUT から見た IN のアドレスが、出口の 10.0.20.1 になる" 'wait_for 15 "[ \"\$(peer 10.0.20.10)\" = 10.0.20.1 ]"'
chk "静的を消すと、10.0.20.100 は使われない" '! swx "show ip nat translations" | grep -q "^--- "'

echo "== NAPT（プール）。deny したホストは変換されない"
sw "no ip nat inside source list 1 interface vlan 20 overload
ip nat pool P1 10.0.20.50 10.0.20.60 netmask 255.255.255.0
no access-list 1
access-list 1 deny host 10.0.10.99
access-list 1 permit 10.0.10.0 0.0.0.255
ip nat inside source list 1 pool P1 overload" >/dev/null
chk "OUT から見た IN のアドレスが、プールの範囲（10.0.20.50〜60）になる" 'wait_for 15 "peer 10.0.20.10 | grep -qE \"^10\\.0\\.20\\.(5[0-9]|60)\$\""'
chk "show ip nat statistics が出る" 'swx "show ip nat statistics" | grep -q "Total active translations"'

echo "== ポートの静的割り当て"
sw "no ip nat inside source list 1 pool P1 overload
ip nat inside source static tcp 10.0.10.10 9000 10.0.20.101 9000" >/dev/null
docker exec nt-in rm -f /tmp/got
docker exec -d nt-in sh -c 'nc -l -p 9000 >/tmp/got 2>&1'; sleep 0.5
chk "OUT が 10.0.20.101:9000 に繋いで送ると、IN の 9000 番に届く" 'wait_for 15 "docker exec nt-out sh -c \"echo portmap-ok | nc -w2 10.0.20.101 9000\" >/dev/null 2>&1; docker exec nt-in grep -q portmap-ok /tmp/got"'
docker exec nt-in sh -c 'pkill nc' >/dev/null 2>&1

echo "== 設定の表示と保存"
sw "no access-list 1" >/dev/null
sw "access-list 1 permit 10.0.10.0 0.0.0.255
ip nat inside source list 1 interface vlan 20 overload" >/dev/null
chk "running-config に、ip nat inside / outside が出る" 'swx "show running-config" | grep -q "^ ip nat inside$" && swx "show running-config" | grep -q "^ ip nat outside$"'
chk "running-config に、静的・一覧・プールが出る" 'swx "show running-config" | grep -q "^ip nat inside source static tcp 10.0.10.10 9000 10.0.20.101 9000$" && swx "show running-config" | grep -q "^ip nat inside source list 1 interface Vlan20 overload$" && swx "show running-config" | grep -q "^ip nat pool P1 10.0.20.50 10.0.20.60 netmask 255.255.255.0$"'
swx "write memory" >/dev/null
docker restart nt-sw >/dev/null; sleep 6
chk "再起動しても、NAT の設定が残る" 'swx "show running-config" | grep -q "^ip nat inside source list 1 interface Vlan20 overload$"'
# 再起動すると、つないだケーブル（veth）は消えるので、通信ではなく、nftables の表が戻ることで確かめる
chk "再起動しても、変換の表（nftables）が戻る" 'wait_for 90 "docker exec nt-sw nft list table ip fnl_nat 2>/dev/null | grep -q masquerade"'

echo "== 結果: OK $PASS / NG $FAIL"
[ "$FAIL" -eq 0 ]
