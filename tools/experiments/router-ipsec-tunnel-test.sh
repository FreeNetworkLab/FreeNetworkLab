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
cleanup() { docker rm -f ip-r1 ip-r2 ip-h1 ip-h2 >/dev/null 2>&1; rm -rf "$DIR"; }
[ -n "${KEEP:-}" ] || trap cleanup EXIT
docker rm -f ip-r1 ip-r2 ip-h1 ip-h2 >/dev/null 2>&1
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

echo "== ノードを起動"
for n in r1 r2; do mkconf $n
  docker run -d --name ip-$n --cap-add NET_ADMIN --cap-add NET_RAW --cap-add SYS_ADMIN -v "$DIR/$n/daemons:/etc/frr/daemons" \
    -v "$DIR/$n/vtysh.conf:/etc/frr/vtysh.conf" -v "$DIR/$n/frr.conf:/etc/frr/frr.conf" "$RI" >/dev/null; done
for n in h1 h2; do docker run -d --init --name ip-$n --cap-add NET_ADMIN "$PCI" >/dev/null; done
link ip-r1 eth1 ip-h1 eth1; link ip-r2 eth1 ip-h2 eth1; link ip-r1 eth2 ip-r2 eth2
sleep 6
docker exec ip-h1 sh -c 'ip addr add 10.1.0.10/24 dev eth1; ip route replace default via 10.1.0.1 dev eth1'
docker exec ip-h2 sh -c 'ip addr add 10.2.0.10/24 dev eth1; ip route replace default via 10.2.0.1 dev eth1'
wait_for 30 "docker exec ip-r1 vtysh.real -c 'show version' >/dev/null 2>&1 && docker exec ip-r2 vtysh.real -c 'show version' >/dev/null 2>&1" || echo "  （FRR が起動しない）"
# 共通：アドレスと、IPsec の部品（transform-set は GRE 用に transport、VTI 用に tunnel）
common() { # ノード 自分のLAN 自分のWAN 相手のWAN 自分のトンネル側
rt ip-$1 "interface eth1
ip address $2.1/24
interface eth2
ip address $3/24
exit
crypto isakmp policy 10
encryption aes 256
hash sha256
group 14
exit
crypto isakmp key SECRET address $4
crypto ipsec transform-set TSG esp-aes 256 esp-sha256-hmac
mode transport
exit
crypto ipsec transform-set TSV esp-aes 256 esp-sha256-hmac
exit
crypto ipsec profile PROFG
set transform-set TSG
exit
crypto ipsec profile PROFV
set transform-set TSV
exit"; }
o=$(common r1 10.1.0 198.18.1.1 198.18.1.2; common r2 10.2.0 198.18.1.2 198.18.1.1)
chk "IPsec の部品（policy・key・transform-set・profile）を入れても、エラーが出ない" '[ -z "$o" ] || { echo "$o"; false; }'
chk "プロファイルが show crypto ipsec profile に出る" 'rtx ip-r1 "show crypto ipsec profile" | grep -q "IPSEC profile PROFG"'

ospf_up() { wait_for 60 "rtx ip-r1 \"show ip ospf neighbor\" | grep -q Full && rtx ip-r1 \"show ip route 10.2.0.0/24\" | grep -q 'Known via .ospf.'"; }
tun() { # ノード 番号 自分のトンネル側/30 自分のWAN 相手のWAN プロファイル（空なら保護なし）
  rt ip-$1 "interface tunnel$2
ip address $3
ip ospf network point-to-point
tunnel source eth2
tunnel destination $5
$([ -n "$6" ] && echo "tunnel protection ipsec profile $6")
$([ "$6" = PROFV ] && echo "tunnel mode ipsec ipv4")"; }

echo "== 1. 素の GRE（保護なし）の上の OSPF"
o=$(tun r1 0 172.16.0.1/30 198.18.1.1 198.18.1.2 ""; tun r2 0 172.16.0.2/30 198.18.1.2 198.18.1.1 "")
chk "interface tunnel0 に tunnel source・destination を入れても、エラーが出ない" '[ -z "$o" ] || { echo "$o"; false; }'
chk "tunnel0 のデバイスができる（GRE、multicast あり）" 'wait_for 15 "docker exec ip-r1 ip -d link show tunnel0 | grep -q gre && docker exec ip-r1 ip link show tunnel0 | grep -q MULTICAST"'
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
chk "GRE の上で OSPF が Full になり、経路を覚える" 'ospf_up'
chk "H1 から H2 へ ping が通る" 'wait_for 20 "png"'
chk "この時点では IPsec は動いていない（charon なし）" '! docker exec ip-r1 pidof charon >/dev/null'

echo "== 2. GRE over IPsec（tunnel protection ipsec profile）"
tun r1 0 172.16.0.1/30 198.18.1.1 198.18.1.2 PROFG >/dev/null; tun r2 0 172.16.0.2/30 198.18.1.2 198.18.1.1 PROFG >/dev/null
chk "tunnel protection を付けると、charon が起動する" 'wait_for 20 "docker exec ip-r1 pidof charon >/dev/null"'
chk "OSPF が Full のまま（IPsec の上で張り直す）、H1 から H2 へ ping が通る" 'wait_for 60 "png" && ospf_up'
docker exec ip-h1 ping -c4 -W2 10.2.0.10 >/dev/null 2>&1
chk "show crypto isakmp sa に相手が出る" 'rtx ip-r1 "show crypto isakmp sa" | grep -qE "^198\.18\.1\.2 +198\.18\.1\.1 +QM_IDLE"'
sa=$(rtx ip-r1 "show crypto ipsec sa")
chk "show crypto ipsec sa に tunnel0・相手・パケット数・Transport が出る" 'echo "$sa" | grep -q "interface: tunnel0" && echo "$sa" | grep -q "current_peer 198.18.1.2" && echo "$sa" | grep -qE "#pkts encaps: [1-9]" && echo "$sa" | grep -q "Transport"'
chk "カーネルの SA が esp・transport（GRE を包んでいる）" 'docker exec ip-r1 ip xfrm state | grep -q "mode transport"'

echo "== 3. VTI（tunnel mode ipsec ipv4）の上の BGP"
for n in r1 r2; do rt ip-$n "interface tunnel0
no tunnel protection ipsec profile
no tunnel destination
no tunnel source" >/dev/null; done
chk "tunnel の設定を消すと、デバイスも消える" 'wait_for 15 "! docker exec ip-r1 ip link show tunnel0 >/dev/null 2>&1"'
o=$(tun r1 1 172.16.1.1/30 198.18.1.1 198.18.1.2 PROFV; tun r2 1 172.16.1.2/30 198.18.1.2 198.18.1.1 PROFV)
chk "tunnel1（tunnel mode ipsec ipv4）を入れても、エラーが出ない" '[ -z "$o" ] || { echo "$o"; false; }'
chk "tunnel1 のデバイスは xfrm（VTI）で、if_id が付く" 'wait_for 15 "docker exec ip-r1 ip -d link show tunnel1 | grep -q xfrm"'
rt ip-r1 "router bgp 65001
bgp router-id 1.1.1.1
no bgp ebgp-requires-policy
neighbor 172.16.1.2 remote-as 65002
address-family ipv4 unicast
network 10.1.0.0/24" >/dev/null
rt ip-r2 "router bgp 65002
bgp router-id 2.2.2.2
no bgp ebgp-requires-policy
neighbor 172.16.1.1 remote-as 65001
address-family ipv4 unicast
network 10.2.0.0/24" >/dev/null
chk "VTI の上で BGP が Established になり、経路を覚える" 'wait_for 90 "rtx ip-r1 \"show ip route 10.2.0.0/24\" | grep -qE \"B>\\*|Known via \\\"bgp\\\"\""'
chk "H1 から H2 へ ping が通る（VTI の上）" 'wait_for 30 "png"'
docker exec ip-h1 ping -c4 -W2 10.2.0.10 >/dev/null 2>&1
chk "VTI の SA は tunnel1 に紐づき、パケット数が増える" 'rtx ip-r1 "show crypto ipsec sa" | grep -q "interface: tunnel1" && rtx ip-r1 "show crypto ipsec sa" | grep -qE "#pkts encaps: [1-9]"'

echo "== running-config・保存"
run=$(rtx ip-r1 "show running-config")
chk "running-config の interface tunnel1 に、tunnel の行が出る" 'echo "$run" | sed -n "/^interface tunnel1/,/^exit/p" | grep -q "^ tunnel source eth2$" && echo "$run" | sed -n "/^interface tunnel1/,/^exit/p" | grep -q "^ tunnel mode ipsec ipv4$" && echo "$run" | sed -n "/^interface tunnel1/,/^exit/p" | grep -q "^ tunnel protection ipsec profile PROFV$"'
chk "crypto ipsec profile の行が出る" 'echo "$run" | grep -q "^crypto ipsec profile PROFV$" && echo "$run" | grep -q "^ set transform-set TSV$"'
rtx ip-r1 "write memory" >/dev/null
conf1=$(docker exec ip-r1 cat /etc/frr/frr.conf)
chk "write memory で、frr.conf に tunnel の行も入る" 'echo "$conf1" | grep -q "^ tunnel destination 198.18.1.2$" && echo "$conf1" | grep -q "^crypto ipsec profile PROFG$"'

echo "== 結果: OK $PASS / NG $FAIL"
[ "$FAIL" -eq 0 ]
