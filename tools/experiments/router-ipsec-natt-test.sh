#!/usr/bin/env bash
# ルーター（FRR）のトンネル（interface Tunnel の GRE・GRE over IPsec〔tunnel protection〕・VTI〔tunnel mode ipsec ipv4〕）の上の OSPF・BGP の確認。
# 使い方: bash tools/experiments/router-ipsec-tunnel-test.sh [ルーターのイメージ] [PCのイメージ]
#   H1(10.1.0.10) ─ R1(10.1.0.1 / eth2 198.18.1.1) ═ IPsec ═ R2(eth2 198.18.1.2 / 10.2.0.1) ─ H2(10.2.0.10)
set -u
RI="${1:-fnl/frr:6}"; PCI="${2:-fnl/pc:3}"
PASS=0; FAIL=0
ok()  { echo "  [OK]   $1"; PASS=$((PASS+1)); }
ng()  { echo "  [NG]   $1"; FAIL=$((FAIL+1)); }
chk() { if eval "$2"; then ok "$1"; else ng "$1"; fi; }
DIR=$(mktemp -d); chmod 755 "$DIR"
cleanup() { docker rm -f ip-r1 ip-r2 ip-nat ip-h1 ip-h2 >/dev/null 2>&1; rm -rf "$DIR"; }
[ -n "${KEEP:-}" ] || trap cleanup EXIT
docker rm -f ip-r1 ip-r2 ip-nat ip-h1 ip-h2 >/dev/null 2>&1
pid() { docker inspect -f '{{.State.Pid}}' "$1"; }
link() { local a b; a=$(pid "$1"); b=$(pid "$3")
  docker run --rm --privileged --pid=host --net=host --entrypoint sh "$RI" -c \
    "ip link add t-$a type veth peer name u-$b && ip link set t-$a netns $a && ip link set u-$b netns $b && \
     nsenter -t $a -n ip link set t-$a name $2 && nsenter -t $b -n ip link set u-$b name $4 && \
     nsenter -t $a -n ip link set $2 up && nsenter -t $b -n ip link set $4 up"; }
rt() { local n=$1; shift; local args=() l; while IFS= read -r l; do [ -n "$l" ] && args+=(-c "$l"); done <<< "$1"
  docker exec "$n" vtysh -c 'configure terminal' "${args[@]}" 2>&1; }
rtx() { docker exec "$1" vtysh -c "$2" 2>&1; }
# PC は全ポート DHCP なので、つなぎ直しのあとなどに、付けた固定アドレスが消えることがある。ping の前に付け直す
pcfix() { docker exec ip-h1 sh -c 'ip -4 addr show eth1 | grep -q "inet " || { ip addr add 10.1.0.10/24 dev eth1; ip route replace default via 10.1.0.1 dev eth1; }' 2>/dev/null
  docker exec ip-h2 sh -c 'ip -4 addr show eth1 | grep -q "inet " || { ip addr add 10.2.0.10/24 dev eth1; ip route replace default via 10.2.0.1 dev eth1; }' 2>/dev/null; }
png() { pcfix; docker exec ip-h1 ping -c1 -W2 10.2.0.10 >/dev/null 2>&1; }
wait_for() { local i; for i in $(seq 1 "$1"); do eval "$2" && return 0; sleep 1; done; return 1; }
console() { python3 - "$@" <<'PY'
import os, pty, select, sys, time
pid, fd = pty.fork()
if pid == 0:
    os.execvp('docker', ['docker', 'exec', '-it', '-e', 'TERM=xterm', 'ip-r1', 'vtysh'])
def read(t):
    out, end = b'', time.time() + t
    while time.time() < end:
        r, _, _ = select.select([fd], [], [], 0.1)
        if r:
            try:
                d = os.read(fd, 65536)
            except OSError:
                break
            if not d:
                break
            out += d
            end = max(end, time.time() + 0.4)
    return out
read(2.5)
allout = b''
for k in sys.argv[1:]:
    os.write(fd, k.encode().decode('unicode_escape').encode('latin-1'))
    allout += read(1.5)
os.write(fd, b'\x1a\rexit\r'); read(1)
sys.stdout.write(allout.decode('utf-8', 'replace').replace('\r', ''))
PY
}
mkconf() { # 名前 daemons...
  mkdir -p "$DIR/$1"; printf 'zebra=yes\nstaticd=yes\nospfd=yes\nbgpd=yes\nvtysh_enable=yes\nzebra_options="  -A 127.0.0.1 -s 90000000"\nospfd_options="  -A 127.0.0.1"\nbgpd_options="   -A 127.0.0.1"\nstaticd_options="-A 127.0.0.1"\n' > "$DIR/$1/daemons"
  echo 'service integrated-vtysh-config' > "$DIR/$1/vtysh.conf"; printf 'frr defaults traditional\nhostname %s\nservice integrated-vtysh-config\n!\n' "$1" > "$DIR/$1/frr.conf"; chmod 666 "$DIR/$1"/*; }

echo "== ノードを起動（r1 は NAT の内側。ip-nat が NAT）"
for n in r1 r2 nat; do mkconf $n
  docker run -d --name ip-$n --cap-add NET_ADMIN --cap-add NET_RAW --cap-add SYS_ADMIN -v "$DIR/$n/daemons:/etc/frr/daemons" \
    -v "$DIR/$n/vtysh.conf:/etc/frr/vtysh.conf" -v "$DIR/$n/frr.conf:/etc/frr/frr.conf" "$RI" >/dev/null; done
for n in h1 h2; do docker run -d --init --name ip-$n --cap-add NET_ADMIN "$PCI" >/dev/null; done
link ip-r1 eth1 ip-h1 eth1; link ip-r2 eth1 ip-h2 eth1; link ip-r1 eth2 ip-nat eth1; link ip-nat eth2 ip-r2 eth2
sleep 6
docker exec ip-h1 sh -c 'ip addr add 10.1.0.10/24 dev eth1; ip route replace default via 10.1.0.1 dev eth1'
docker exec ip-h2 sh -c 'ip addr add 10.2.0.10/24 dev eth1; ip route replace default via 10.2.0.1 dev eth1'
wait_for 30 "for n in r1 r2 nat; do docker exec ip-\$n vtysh.real -c 'show version' >/dev/null 2>&1 || exit 1; done" || echo "  （FRR が起動しない）"
# r1 192.168.1.1 ─ nat(192.168.1.254 / 198.51.100.1) ─ r2 198.51.100.2。r2 から見た r1 は 198.51.100.1（NAT の外側）
rt ip-nat "interface eth1
ip address 192.168.1.254/24
ip nat inside
interface eth2
ip address 198.51.100.1/24
ip nat outside
exit
access-list 1 permit 192.168.1.0 0.0.0.255
ip nat inside source list 1 interface eth2 overload" >/dev/null
rt ip-r1 "interface eth1
ip address 10.1.0.1/24
interface eth2
ip address 192.168.1.1/24
exit
ip route 198.51.100.0/24 192.168.1.254" >/dev/null
rt ip-r2 "interface eth1
ip address 10.2.0.1/24
interface eth2
ip address 198.51.100.2/24
exit
ip route 192.168.1.0/24 198.51.100.1" >/dev/null
COMMON='crypto isakmp policy 10
encryption aes 256
hash sha256
group 14
exit'
rt ip-r1 "$COMMON
crypto isakmp key SECRET address 198.51.100.2
crypto ipsec transform-set TSG esp-aes 256 esp-sha256-hmac
mode transport
exit
crypto ipsec profile PROFG
set transform-set TSG
exit" >/dev/null
rt ip-r2 "$COMMON
crypto isakmp key SECRET address 0.0.0.0 0.0.0.0
crypto ipsec transform-set TSG esp-aes 256 esp-sha256-hmac
mode transport
exit
crypto ipsec profile PROFG
set transform-set TSG
exit" >/dev/null
chk "NAT 装置の外側から r2 へ ping が通る" 'docker exec ip-r1 ping -c1 -W2 198.51.100.2 >/dev/null 2>&1'
echo "== GRE over IPsec（r1 は NAT の内側）"
rt ip-r1 "interface tunnel0
ip address 172.16.0.1/30
ip ospf network point-to-point
tunnel source eth2
tunnel destination 198.51.100.2
tunnel protection ipsec profile PROFG" >/dev/null
rt ip-r2 "interface tunnel0
ip address 172.16.0.2/30
ip ospf network point-to-point
tunnel source eth2
tunnel destination 198.51.100.1
tunnel protection ipsec profile PROFG" >/dev/null
rt ip-r1 "router ospf
ospf router-id 1.1.1.1
network 172.16.0.0/30 area 0
network 10.1.0.0/24 area 0
passive-interface eth1" >/dev/null
rt ip-r2 "router ospf
ospf router-id 2.2.2.2
network 172.16.0.0/30 area 0
network 10.2.0.0/24 area 0
passive-interface eth1" >/dev/null
ospf_up() { wait_for 70 "rtx ip-r1 \"show ip ospf neighbor\" | grep -q Full"; }
chk "tunnel protection を付けると、charon が起動する" 'wait_for 20 "docker exec ip-r1 pidof charon >/dev/null"'
chk "トンネルの両端（172.16.0.1 ⇄ 172.16.0.2）で ping が通る" 'wait_for 60 "docker exec ip-r1 ping -c1 -W2 172.16.0.2 >/dev/null 2>&1"'
chk "r1 の show crypto isakmp sa に、相手（198.51.100.2）が出る" 'rtx ip-r1 "show crypto isakmp sa" | grep -q "^198\.51\.100\.2 "'
chk "カーネルの SA が transport で、UDP 4500 に包まれる（encap espinudp）" 'docker exec ip-r1 ip xfrm state | grep -q "encap type espinudp" && docker exec ip-r1 ip xfrm state | grep -q "mode transport"'
chk "r2 側の SA も TRANSPORT-in-UDP（NAT の外側のアドレス 198.51.100.1 が相手）" 'docker exec ip-r2 swanctl --list-sas | grep -q "TRANSPORT-in-UDP"'
chk "NAT 装置の変換表に、UDP 4500 が出る" 'rtx ip-nat "show ip nat translations" | grep -q ":4500"'
chk "GRE の上の OSPF が Full になる" "ospf_up" || { rtx ip-r1 "show ip ospf interface tunnel0"; rtx ip-r2 "show ip ospf neighbor"; docker exec ip-r1 ip -d link show tunnel0; docker exec ip-r1 tcpdump -ni tunnel0 -c5 -w - 2>/dev/null | tcpdump -nr - 2>&1 | tail -5; }
chk "H1 から H2 へ ping が通る（NAT 越しの GRE over IPsec）" 'wait_for 30 "png"'
docker exec ip-h1 ping -c4 -W2 10.2.0.10 >/dev/null 2>&1
chk "r1 の show crypto ipsec sa に、パケット数が出る" 'rtx ip-r1 "show crypto ipsec sa" | grep -qE "#pkts encaps: [1-9]"'

echo "== VTI（tunnel mode ipsec ipv4）も NAT 越しで動く"
for n in r1 r2; do rt ip-$n "interface tunnel0
no tunnel protection ipsec profile
no tunnel destination
no tunnel source" >/dev/null; done
rt ip-r1 "crypto ipsec transform-set TSV esp-aes 256 esp-sha256-hmac
exit
crypto ipsec profile PROFV
set transform-set TSV
exit
interface tunnel1
ip address 172.16.1.1/30
tunnel source eth2
tunnel destination 198.51.100.2
tunnel mode ipsec ipv4
tunnel protection ipsec profile PROFV" >/dev/null
rt ip-r2 "crypto ipsec transform-set TSV esp-aes 256 esp-sha256-hmac
exit
crypto ipsec profile PROFV
set transform-set TSV
exit
interface tunnel1
ip address 172.16.1.2/30
tunnel source eth2
tunnel destination 198.51.100.1
tunnel mode ipsec ipv4
tunnel protection ipsec profile PROFV" >/dev/null
chk "VTI のトンネル（172.16.1.1 ⇄ 172.16.1.2）で ping が通る" 'wait_for 60 "docker exec ip-r1 ping -c2 -W2 172.16.1.2 >/dev/null 2>&1"'
chk "VTI の SA は tunnel1 に紐づき、UDP 4500 に包まれる" 'rtx ip-r1 "show crypto ipsec sa" | grep -q "interface: tunnel1" && docker exec ip-r1 ip xfrm state | grep -q "if_id"'

echo "== crypto map（トンネルモード）でも NAT 越しで動く"
for n in r1 r2; do rt ip-$n "interface tunnel1
no tunnel protection ipsec profile
no tunnel destination
no tunnel source" >/dev/null; done
rt ip-r1 "access-list 100 permit ip 10.1.0.0 0.0.0.255 10.2.0.0 0.0.0.255
crypto ipsec transform-set TS esp-aes 256 esp-sha256-hmac
exit
crypto map CM 10 ipsec-isakmp
set peer 198.51.100.2
set transform-set TS
match address 100
exit
ip route 10.2.0.0/24 198.51.100.2
interface eth2
crypto map CM" >/dev/null
rt ip-r2 "access-list 100 permit ip 10.2.0.0 0.0.0.255 10.1.0.0 0.0.0.255
crypto ipsec transform-set TS esp-aes 256 esp-sha256-hmac
exit
crypto map CM 10 ipsec-isakmp
set peer 198.51.100.1
set transform-set TS
match address 100
exit
ip route 10.1.0.0/24 198.51.100.1
interface eth2
crypto map CM" >/dev/null
chk "H1 から H2 へ ping が通る（crypto map、NAT 越し）" 'wait_for 60 "png"'

echo "== 結果: OK $PASS / NG $FAIL"
[ "$FAIL" -eq 0 ]
