#!/usr/bin/env bash
# ルーター（FRR）の IPv6（手動のアドレス・RA の SLAAC・静的経路・OSPFv3）の確認（fnl/frr:6）。
# コンテナの /proc/sys は読み取り専用なので、IPv6 の転送は起動時の --sysctl（画面のトポロジでは sysctls）で有効にする。
# 使い方: bash tools/experiments/router-ipv6-spike.sh [ルーターのイメージ] [PCのイメージ]
#   H1(2001:db8:1::/64) ─ R1 ─(2001:db8:12::/64)─ R2 ─ H2(2001:db8:2::/64)
#   H1 は SLAAC（R1 の RA）でアドレスを得る。R1・R2 は、静的経路 → OSPFv3 の順で確かめる。
set -u
RI="${1:-fnl/frr:6}"; PCI="${2:-fnl/pc:3}"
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
  printf 'zebra=yes\nstaticd=yes\nospf6d=yes\nvtysh_enable=yes\nzebra_options="  -A 127.0.0.1 -s 90000000"\nospf6d_options="  -A ::1"\nstaticd_options="-A 127.0.0.1"\n' > "$DIR/$r/daemons"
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
echo "== 結果: OK $PASS / NG $FAIL"
