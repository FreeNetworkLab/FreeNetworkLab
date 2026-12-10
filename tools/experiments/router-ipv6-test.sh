#!/usr/bin/env bash
# ルーター（FRR）の IPv6（手動のアドレス・RA の SLAAC・静的経路・OSPFv3・RIPng・IPv6 の ACL・DHCPv6〔プレフィックス委任・リレー〕・IPv6 のトンネル）と、
# interface e1 の読み替え・管理用 eth0 の経路を隠す、の確認（fnl/frr:8、fnl/pc:4）。
# コンテナの /proc/sys は読み取り専用なので、IPv6 の転送は起動時の --sysctl（画面のトポロジでは sysctls）で有効にする。
# 使い方: bash tools/experiments/router-ipv6-spike.sh [ルーターのイメージ] [PCのイメージ]
#   H1(2001:db8:1::/64) ─ R1 ─(2001:db8:12::/64)─ R2 ─ H2(2001:db8:2::/64)
#   H1 は SLAAC（R1 の RA）でアドレスを得る。R1・R2 は、静的経路 → OSPFv3 の順で確かめる。
set -u
RI="${1:-fnl/frr:8}"; PCI="${2:-fnl/pc:4}"
PASS=0; FAIL=0
ok()  { echo "  [OK]   $1"; PASS=$((PASS+1)); }
ng()  { echo "  [NG]   $1"; FAIL=$((FAIL+1)); }
chk() { if eval "$2"; then ok "$1"; else ng "$1"; fi; }
DIR=$(mktemp -d); chmod 755 "$DIR"
cleanup() { docker rm -f v6-r1 v6-r2 v6-h1 v6-h2 >/dev/null 2>&1; rm -rf "$DIR"; }
[ -n "${KEEP:-}" ] || trap cleanup EXIT
docker rm -f v6-r1 v6-r2 v6-h1 v6-h2 >/dev/null 2>&1
pid() { docker inspect -f '{{.State.Pid}}' "$1"; }
link() { local a b; a=$(pid "$1"); b=$(pid "$3")
  docker run --rm --privileged --pid=host --net=host --entrypoint sh "$RI" -c \
    "ip link add t-$a type veth peer name u-$b && ip link set t-$a netns $a && ip link set u-$b netns $b && \
     nsenter -t $a -n ip link set t-$a name $2 && nsenter -t $b -n ip link set u-$b name $4 && \
     nsenter -t $a -n ip link set $2 up && nsenter -t $b -n ip link set $4 up"; }
rt() { local n=$1; shift; local args=() l; while IFS= read -r l; do [ -n "$l" ] && args+=(-c "$l"); done <<< "$1"
  docker exec "$n" vtysh -c 'configure terminal' "${args[@]}" 2>&1; }
rtx() { docker exec "$1" vtysh -c "$2" 2>&1; }
wait_for() { local i; for i in $(seq 1 "$1"); do eval "$2" && return 0; sleep 1; done; return 1; }
echo "== ノードを起動"
for r in r1 r2; do
  mkdir -p "$DIR/$r"; chmod 777 "$DIR/$r"
  printf 'zebra=yes\nstaticd=yes\nospf6d=yes\nripngd=yes\nvtysh_enable=yes\nzebra_options="  -A 127.0.0.1 -s 90000000"\nospf6d_options="  -A ::1"\nripngd_options=" -A ::1"\nstaticd_options="-A 127.0.0.1"\n' > "$DIR/$r/daemons"
  echo 'service integrated-vtysh-config' > "$DIR/$r/vtysh.conf"
  printf 'frr defaults traditional\nhostname %s\nservice integrated-vtysh-config\n!\n' "$r" > "$DIR/$r/frr.conf"
  chmod 666 "$DIR/$r"/*
  docker run -d --name v6-$r --cap-add NET_ADMIN --cap-add NET_RAW --cap-add SYS_ADMIN --sysctl net.ipv6.conf.all.forwarding=1 \
    -v "$DIR/$r/daemons:/etc/frr/daemons" -v "$DIR/$r/vtysh.conf:/etc/frr/vtysh.conf" -v "$DIR/$r/frr.conf:/etc/frr/frr.conf" "$RI" >/dev/null
done
for n in v6-h1 v6-h2; do docker run -d --init --name $n --cap-add NET_ADMIN "$PCI" >/dev/null; done
link v6-r1 eth1 v6-h1 eth1; link v6-r1 eth2 v6-r2 eth2; link v6-r2 eth1 v6-h2 eth1
for r in v6-r1 v6-r2; do wait_for 30 "docker exec $r vtysh.real -c 'show version' >/dev/null 2>&1" || echo "  （$r の FRR が起動しない）"; done
sleep 3
echo "== 手動のアドレス・RA（SLAAC）"
rt v6-r1 "interface eth1
ipv6 address 2001:db8:1::1/64
no ipv6 nd suppress-ra
ipv6 nd prefix 2001:db8:1::/64
interface eth2
ipv6 address 2001:db8:12::1/64" >/dev/null
rt v6-r2 "interface eth2
ipv6 address 2001:db8:12::2/64
interface eth1
ipv6 address 2001:db8:2::1/64
no ipv6 nd suppress-ra
ipv6 nd prefix 2001:db8:2::/64" >/dev/null
chk "show ipv6 interface brief に、アドレスが出る" 'rtx v6-r1 "show interface brief" | grep -q eth1'
chk "R1 から R2（隣）へ ping6 が通る" 'wait_for 15 "docker exec v6-r1 ping -6 -c1 -W1 2001:db8:12::2 >/dev/null 2>&1"'
chk "H1 が SLAAC で 2001:db8:1::/64 のアドレスを得る" 'wait_for 30 "docker exec v6-h1 ip -6 addr show dev eth1 | grep -q \"inet6 2001:db8:1:\""'
chk "H2 が SLAAC で 2001:db8:2::/64 のアドレスを得る" 'wait_for 30 "docker exec v6-h2 ip -6 addr show dev eth1 | grep -q \"inet6 2001:db8:2:\""'
H1=$(docker exec v6-h1 ip -6 addr show dev eth1 scope global | awk '/inet6 2001/{sub(/\/.*/,"",$2); print $2; exit}')
H2=$(docker exec v6-h2 ip -6 addr show dev eth1 scope global | awk '/inet6 2001/{sub(/\/.*/,"",$2); print $2; exit}')
echo "  H1=$H1 H2=$H2"
chk "H1 の既定の経路が、R1 の RA で入る" 'docker exec v6-h1 ip -6 route | grep -q "default via fe80"'
echo "== 静的経路（ipv6 route）"
rt v6-r1 "ipv6 route 2001:db8:2::/64 2001:db8:12::2" >/dev/null
rt v6-r2 "ipv6 route 2001:db8:1::/64 2001:db8:12::1" >/dev/null
chk "show ipv6 route に、静的経路が出る" 'rtx v6-r1 "show ipv6 route" | grep -q "2001:db8:2::/64"'
chk "H1 から H2 へ ping6 が通る（静的経路）" 'wait_for 15 "docker exec v6-h1 ping -6 -c1 -W1 $H2 >/dev/null 2>&1"'
echo "== OSPFv3"
rt v6-r1 "no ipv6 route 2001:db8:2::/64 2001:db8:12::2
interface eth1
ipv6 ospf6 area 0
interface eth2
ipv6 ospf6 area 0
router ospf6
ospf6 router-id 1.1.1.1" >/dev/null
rt v6-r2 "no ipv6 route 2001:db8:1::/64 2001:db8:12::1
interface eth1
ipv6 ospf6 area 0
interface eth2
ipv6 ospf6 area 0
router ospf6
ospf6 router-id 2.2.2.2" >/dev/null
chk "OSPFv3 の隣接が Full になる" 'wait_for 60 "rtx v6-r1 \"show ipv6 ospf6 neighbor\" | grep -q Full"'
chk "show ipv6 route ospf6 に、相手の経路が出る" 'wait_for 20 "rtx v6-r1 \"show ipv6 route\" | grep -q \"^O.*2001:db8:2::/64\""'
chk "H1 から H2 へ ping6 が通る（OSPFv3）" 'wait_for 20 "docker exec v6-h1 ping -6 -c1 -W1 $H2 >/dev/null 2>&1"'
echo "== 保存と表示"
rtx v6-r1 "write memory" >/dev/null
chk "write memory で frr.conf に ipv6 の行が残る" 'docker exec v6-r1 grep -q "ipv6 address 2001:db8:12::1/64" /etc/frr/frr.conf'
chk "show running-config に ipv6 ospf6 が出る" 'rtx v6-r1 "show running-config" | grep -q "ipv6 ospf6 area"'
echo "== 読み替え（interface e1 → eth1）と、管理用 eth0 の経路"
rt v6-r1 "interface e1
ip address 10.77.0.1/24" >/dev/null
chk "interface e1 に付けた ip address が、eth1 に付く" 'docker exec v6-r1 ip -4 addr show eth1 | grep -q "inet 10.77.0.1/24"'
rt v6-r1 "interface eth1
no ip address 10.77.0.1/24" >/dev/null
chk "show ip route に、管理用 eth0 の経路が出ない" '! rtx v6-r1 "show ip route" | grep -q "eth0" && rtx v6-r1 "show ip route" | grep -q "^C"'
chk "show ipv6 route にも、eth0 が出ない" '! rtx v6-r1 "show ipv6 route" | grep -q "eth0"'

echo "== RIPng（router ripng）"
rt v6-r1 "no router ospf6
router ripng
network eth1
network eth2
redistribute connected" >/dev/null
rt v6-r2 "no router ospf6
router ripng
network eth1
network eth2
redistribute connected" >/dev/null
chk "show ipv6 route に、RIPng の経路（R）が出る" 'wait_for 90 "rtx v6-r1 \"show ipv6 route\" | grep -qE \"^R.*2001:db8:2::/64\""'
chk "H1 から H2 へ、RIPng の経路で通る" 'wait_for 30 "docker exec v6-h1 ping -6 -c1 -W1 $H2 >/dev/null 2>&1"'
rt v6-r1 "no router ripng" >/dev/null
rt v6-r2 "no router ripng" >/dev/null

echo "== IPv6 の ACL（ipv6 access-list・ipv6 traffic-filter）"
rt v6-r1 "ipv6 route 2001:db8:2::/64 2001:db8:12::2" >/dev/null
rt v6-r2 "ipv6 route 2001:db8:1::/64 2001:db8:12::1" >/dev/null
rt v6-r1 "ipv6 access-list BLOCK
deny icmp any any echo-request
permit ipv6 any any
exit
interface eth1
ipv6 traffic-filter BLOCK in" >/dev/null
chk "show running-config に ACL と traffic-filter が出る" 'rtx v6-r1 "show running-config" > /tmp/r6-acl.txt; grep -q "^ipv6 access-list BLOCK$" /tmp/r6-acl.txt && grep -q "^ deny icmp any any echo-request sequence 10$" /tmp/r6-acl.txt && grep -q "^ ipv6 traffic-filter BLOCK in$" /tmp/r6-acl.txt'
chk "ACL を付けると、H1 から H2 への ping が止まる" 'wait_for 15 "! docker exec v6-h1 ping -6 -c1 -W1 $H2 >/dev/null 2>&1"'
chk "show ipv6 access-list に、一致の数が出る" 'rtx v6-r1 "show ipv6 access-list" | grep -qE "deny icmp any any echo-request sequence 10 \\([0-9]+ matches\\)"'
rt v6-r1 "interface eth1
no ipv6 traffic-filter BLOCK in
exit
no ipv6 access-list BLOCK" >/dev/null
chk "外すと、また通る" 'wait_for 15 "docker exec v6-h1 ping -6 -c1 -W1 $H2 >/dev/null 2>&1"'

echo "== DHCPv6（address・プレフィックス委任・リレー）"
rt v6-r1 "ipv6 local pool PDP 2001:db8:100::/40 56
ipv6 dhcp pool P1
address prefix 2001:db8:1::/64
prefix-delegation pool PDP
dns-server 2001:db8::53
exit
interface eth1
ipv6 nd managed-config-flag
ipv6 dhcp server P1" >/dev/null
chk "kea-dhcp6 が動く" 'wait_for 30 "docker exec v6-r1 pidof kea-dhcp6 >/dev/null"'
docker exec v6-h1 sh -c ': > /etc/resolv.conf'
chk "H1 が dhcp6 -p で、アドレス（2001:db8:1::1xx）・プレフィックス（/56）・DNS をもらう" 'wait_for 30 "docker exec v6-h1 dhcp6 -p eth1 > /tmp/r6-pd.txt 2>&1" && docker exec v6-h1 ip -6 addr show eth1 | grep -qE "inet6 2001:db8:1::1[0-9a-f]{2}/64" && grep -q "prefix delegated: 2001:db8:1" /tmp/r6-pd.txt && docker exec v6-h1 grep -qi "nameserver 2001:0*db8:0*:.*53" /etc/resolv.conf'
chk "show ipv6 dhcp binding・pool・local pool に出る" 'rtx v6-r1 "show ipv6 dhcp binding" | grep -q "Address: 2001:DB8:1::1" && rtx v6-r1 "show ipv6 dhcp binding" | grep -q "Prefix: 2001:DB8:1" && rtx v6-r1 "show ipv6 dhcp pool P1" | grep -q "Active clients: 1" && rtx v6-r1 "show ipv6 local pool" | grep -q "2001:DB8:100::/40/56"'
chk "running-config に、local pool・pool・server が出る" 'rtx v6-r1 "show running-config" > /tmp/r6-d.txt; grep -q "^ipv6 local pool PDP 2001:db8:100::/40 56$" /tmp/r6-d.txt && grep -q "^ prefix-delegation pool PDP$" /tmp/r6-d.txt && grep -q "^ ipv6 dhcp server P1$" /tmp/r6-d.txt'
rt v6-r1 "interface eth1
no ipv6 dhcp server
no ipv6 nd managed-config-flag
exit
no ipv6 dhcp pool P1
no ipv6 local pool PDP" >/dev/null
rt v6-r2 "ipv6 dhcp pool R2
address prefix 2001:db8:1::/64
dns-server 2001:db8::77
exit
interface eth2
ipv6 dhcp server R2" >/dev/null
rt v6-r1 "interface eth1
ipv6 nd managed-config-flag
ipv6 dhcp relay destination 2001:db8:12::2" >/dev/null
docker exec v6-h1 sh -c ': > /etc/resolv.conf'
chk "リレー越しに、R2 のサーバーからアドレスと DNS をもらう" 'wait_for 40 "docker exec v6-h1 dhcp6 eth1 >/dev/null 2>&1" && docker exec v6-h1 grep -qi "nameserver 2001:0*db8:0*:.*77" /etc/resolv.conf'
chk "running-config に relay destination が出る" 'rtx v6-r1 "show running-config" | grep -q "^ ipv6 dhcp relay destination 2001:db8:12::2$"'
rt v6-r1 "interface eth1
no ipv6 dhcp relay destination 2001:db8:12::2
no ipv6 nd managed-config-flag" >/dev/null

echo "== IPv6 のトランスポートのトンネル（tunnel mode gre ipv6）"
rt v6-r1 "interface tunnel0
ipv6 address 2001:db8:fe::1/64
tunnel source 2001:db8:12::1
tunnel destination 2001:db8:12::2
tunnel mode gre ipv6" >/dev/null
rt v6-r2 "interface tunnel0
ipv6 address 2001:db8:fe::2/64
tunnel source 2001:db8:12::2
tunnel destination 2001:db8:12::1
tunnel mode gre ipv6" >/dev/null
chk "ip6gre のデバイスができ、トンネルの上で ping が通る" 'wait_for 40 "docker exec v6-r1 ip -d link show tunnel0 | grep -q ip6gre && docker exec v6-r1 ping -6 -c1 -W1 2001:db8:fe::2 >/dev/null 2>&1"'
chk "running-config に tunnel mode gre ipv6 が出る" 'rtx v6-r1 "show running-config" | grep -q "^ tunnel mode gre ipv6$"'
echo "== 結果: OK $PASS / NG $FAIL"
