#!/usr/bin/env bash
# L3 スイッチの DHCP サーバー（ip dhcp pool）の確認。使い方: bash tools/experiments/l3-dhcp-test.sh [L3スイッチのイメージ] [PCのイメージ]
#   PC ─(eth1: vlan10, 10.0.10.1/24)─ L3SW。PC は DHCP でアドレスをもらう
set -u
SWI="${1:-fnl/l3switch:13}"; PCI="${2:-fnl/pc:3}"
PASS=0; FAIL=0
ok()  { echo "  [OK]   $1"; PASS=$((PASS+1)); }
ng()  { echo "  [NG]   $1"; FAIL=$((FAIL+1)); }
chk() { if eval "$2"; then ok "$1"; else ng "$1"; fi; }
cleanup() { docker rm -f ld-sw ld-pc >/dev/null 2>&1; }
[ -n "${KEEP:-}" ] || trap cleanup EXIT
docker rm -f ld-sw ld-pc >/dev/null 2>&1
pid() { docker inspect -f '{{.State.Pid}}' "$1"; }
link() { local a b; a=$(pid "$1"); b=$(pid "$3")
  docker run --rm --privileged --pid=host --net=host --entrypoint sh "$SWI" -c \
    "ip link add t-$a type veth peer name u-$b && ip link set t-$a netns $a && ip link set u-$b netns $b && \
     nsenter -t $a -n ip link set t-$a name $2 && nsenter -t $b -n ip link set u-$b name $4 && \
     nsenter -t $a -n ip link set $2 up && nsenter -t $b -n ip link set $4 up"; }
sw() { printf 'enable\nconfigure terminal\n%s\nend\n' "$1" | docker exec -i ld-sw swcli 2>&1 | sed 's/\r//'; }
swx() { printf 'enable\n%s\n' "$1" | docker exec -i ld-sw swcli 2>&1 | sed 's/\r//'; }
wait_for() { local i; for i in $(seq 1 "$1"); do eval "$2" && return 0; sleep 1; done; return 1; }

echo "== ノードを起動"
docker run -d --name ld-sw --cap-add NET_ADMIN --cap-add SYS_ADMIN "$SWI" >/dev/null
docker run -d --init --name ld-pc --cap-add NET_ADMIN "$PCI" >/dev/null
link ld-sw eth1 ld-pc eth1
sleep 5
echo "== 設定"
sw "ip routing
vlan 10
interface vlan 10
ip address 10.0.10.1 255.255.255.0
no shutdown
interface eth1
switchport mode access
switchport access vlan 10
spanning-tree portfast
exit
ip dhcp excluded-address 10.0.10.1 10.0.10.99
ip dhcp pool LAN10
network 10.0.10.0 255.255.255.0
default-router 10.0.10.1
dns-server 10.0.10.53
lease 0 12" >/dev/null
chk "dnsmasq が動く" 'wait_for 90 "docker exec ld-sw pidof dnsmasq >/dev/null"'
chk "PC が DHCP でアドレスをもらう（除外の後ろ、10.0.10.100〜）" 'wait_for 30 "docker exec ld-pc udhcpc -i eth1 -n -q -t 3 -T 2 >/dev/null 2>&1" && docker exec ld-pc ip -4 addr show eth1 | grep -qE "inet 10\.0\.10\.(1[0-9][0-9]|2[0-4][0-9]|25[0-4])/24"'
chk "既定の経路が default-router になる" 'docker exec ld-pc ip route | grep -q "default via 10.0.10.1"'
chk "show ip dhcp binding に出る" 'swx "show ip dhcp binding" | grep -qE "^10\.0\.10\.[0-9]+ "'
chk "show ip dhcp pool に貸した数が出る" 'swx "show ip dhcp pool LAN10" | grep -q "Leased addresses               : 1"'
chk "running-config に出る" 'swx "show running-config" | grep -q "^ip dhcp pool LAN10$" && swx "show running-config" | grep -q "^ lease 0 12$"'
echo "== 保存と再起動"
swx "write memory" >/dev/null
docker restart ld-sw >/dev/null; sleep 6
chk "再起動しても設定が残り、dnsmasq が戻る" 'swx "show running-config" | grep -q "^ip dhcp excluded-address 10.0.10.1 10.0.10.99$" && wait_for 90 "docker exec ld-sw pidof dnsmasq >/dev/null"'
chk "プールを消すと dnsmasq が止まる" 'sw "no ip dhcp pool LAN10" >/dev/null; wait_for 90 "! docker exec ld-sw pidof dnsmasq >/dev/null"'
echo "== 結果: OK $PASS / NG $FAIL"
[ "$FAIL" -eq 0 ]
