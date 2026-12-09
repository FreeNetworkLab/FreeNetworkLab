#!/usr/bin/env bash
# ルーター（FRR）の IPsec（crypto isakmp / ipsec / map、IKEv1）の確認（fnl/frr:6〜）。
# 使い方: bash tools/experiments/router-ipsec-test.sh [ルーターのイメージ] [PCのイメージ]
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
  mkdir -p "$DIR/$1"; printf 'zebra=yes\nstaticd=yes\nvtysh_enable=yes\nzebra_options="  -A 127.0.0.1 -s 90000000"\nstaticd_options="-A 127.0.0.1"\n' > "$DIR/$1/daemons"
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
chk "設定する前は、charon（strongSwan）は動いていない" '! docker exec ip-r1 pidof charon >/dev/null'

echo "== 設定（Cisco と同じ書き方。R1・R2 とも、向きだけ逆）"
conf() { # ノード 自分のLAN 自分のWAN 相手のWAN 相手のLAN
rt ip-$1 "interface eth1
ip address $2.1/24
interface eth2
ip address $3/24
exit
ip route $5.0/24 $4
access-list 100 permit ip $2.0 0.0.0.255 $5.0 0.0.0.255
crypto isakmp policy 10
encryption aes 256
hash sha256
authentication pre-share
group 14
lifetime 3600
exit
crypto isakmp key SECRET address $4
crypto ipsec transform-set TS esp-aes 256 esp-sha256-hmac
mode tunnel
exit
crypto map CM 10 ipsec-isakmp
set peer $4
set transform-set TS
match address 100
exit
interface eth2
crypto map CM"; }
o1=$(conf r1 10.1.0 198.18.1.1 198.18.1.2 10.2.0); o2=$(conf r2 10.2.0 198.18.1.2 198.18.1.1 10.1.0)
chk "コマンドに、エラーが出ない" '[ -z "$o1$o2" ] || { echo "$o1$o2"; false; }'
chk "crypto map を付けると、charon が起動する" 'wait_for 20 "docker exec ip-r1 pidof charon >/dev/null && docker exec ip-r2 pidof charon >/dev/null"'
chk "swanctl.conf に、接続と ACL の範囲が入る" 'docker exec ip-r1 grep -q "remote_ts = 10.2.0.0/24" /etc/swanctl/swanctl.conf && docker exec ip-r1 grep -q "start_action = trap" /etc/swanctl/swanctl.conf'

echo "== トンネル（通信が来たら開始する）"
chk "H1 から H2 へ ping が通る（最初の通信で IKE が始まる）" 'wait_for 40 "png"'
chk "show crypto isakmp sa に、相手と QM_IDLE が出る" 'rtx ip-r1 "show crypto isakmp sa" | grep -qE "^198\.18\.1\.2 +198\.18\.1\.1 +QM_IDLE"'
docker exec ip-h1 ping -c4 -W2 10.2.0.10 >/dev/null 2>&1
sa=$(rtx ip-r1 "show crypto ipsec sa")
chk "show crypto ipsec sa に、範囲・相手・パケット数が出る" 'echo "$sa" | grep -q "interface: eth2" && echo "$sa" | grep -q "10.1.0.0/255.255.255.0/0/0" && echo "$sa" | grep -q "current_peer 198.18.1.2" && echo "$sa" | grep -qE "#pkts encaps: [1-9]" && echo "$sa" | grep -qE "#pkts decaps: [1-9]"'
chk "回線上は ESP（カーネルの SA が esp・tunnel）" 'docker exec ip-r1 ip xfrm state | grep -q "proto esp" && docker exec ip-r1 ip xfrm state | grep -q "mode tunnel"'
chk "show crypto isakmp policy・transform-set・map が出る" 'rtx ip-r1 "show crypto isakmp policy" | grep -q "Diffie-Hellman group:   #14" && rtx ip-r1 "show crypto ipsec transform-set" | grep -q "Transform set TS" && rtx ip-r1 "show crypto map" | grep -q "Peer = 198.18.1.2"'

echo "== 対話のコンソール（? ・Tab・モード）"
scr=$(console 'conf t\r' 'cr?' '\x15' 'crypto ?' '\x15' 'crypto isakmp policy 20\r' 'enc?' 'encryption aes 128\r' 'crypto isakmp policy 30\r' 'hash md5\r' 'exit\r' 'do show crypto isakmp policy\r' 'crypto ma\t')
chk "crypto ? に isakmp・ipsec・map が出る" 'echo "$scr" | grep -qE "^  isakmp +IPsec ISAKMP" && echo "$scr" | grep -qE "^  map +Enter a crypto map"'
chk "policy のモードのプロンプトが (config-isakmp)#" 'echo "$scr" | grep -q "(config-isakmp)# "'
chk "policy のモードの中から、次の policy を作れる（Cisco と同じ）" 'echo "$scr" | grep -q "Protection suite of priority 30"'
chk "Tab で crypto map と補われる" 'echo "$scr" | grep -q "crypto map "'
rt ip-r1 "no crypto isakmp policy 20
no crypto isakmp policy 30" >/dev/null

echo "== running-config・保存・再起動"
run=$(rtx ip-r1 "show running-config")
chk "running-config に、crypto の行が出る（既定の値は省く）" 'echo "$run" | grep -q "^crypto isakmp policy 10$" && echo "$run" | grep -q "^ encryption aes 256$" && echo "$run" | grep -q "^crypto isakmp key SECRET address 198.18.1.2$" && echo "$run" | grep -q "^crypto ipsec transform-set TS esp-aes 256 esp-sha256-hmac$" && echo "$run" | grep -q "^crypto map CM 10 ipsec-isakmp$" && echo "$run" | grep -q "^ match address 100$"'
chk "interface の中に crypto map CM が出る" 'echo "$run" | sed -n "/^interface eth2/,/^exit/p" | grep -q "^ crypto map CM$"'
rtx ip-r1 "write memory" >/dev/null; rtx ip-r2 "write memory" >/dev/null
conf1=$(docker exec ip-r1 cat /etc/frr/frr.conf)
chk "write memory で、frr.conf に crypto の行も入る" 'echo "$conf1" | grep -q "^crypto map CM 10 ipsec-isakmp$" && echo "$conf1" | grep -q "^ crypto map CM$"'
docker restart ip-r1 >/dev/null
wait_for 40 "docker exec ip-r1 vtysh.real -c 'show version' >/dev/null 2>&1"
# 再起動すると、つないだケーブル（veth）は消える。つなぎ直す（アドレスは、保存した設定から FRR が付ける）
link ip-r1 eth1 ip-h1 eth1; link ip-r1 eth2 ip-r2 eth2
docker exec ip-h1 sh -c 'ip addr add 10.1.0.10/24 dev eth1; ip route replace default via 10.1.0.1 dev eth1'
chk "再起動しても、設定が残り、FRR に Unknown command が出ない" 'wait_for 15 "rtx ip-r1 \"show running-config\" | grep -q \"^crypto map CM 10 ipsec-isakmp$\"" && ! docker logs ip-r1 2>&1 | grep -q "Unknown command"'
chk "再起動しても、また通信が来たらトンネルが張られる" 'wait_for 60 "png"'

echo "== SA の消去と、設定を消した時"
rtx ip-r1 "clear crypto sa" >/dev/null
chk "clear crypto sa のあと、また通信が来たら張り直す" 'wait_for 40 "png"'
[ -n "${STOP_AFTER_CLEAR:-}" ] && [ "$FAIL" -gt 0 ] && exit 1
rt ip-r1 "interface eth2
no crypto map CM" >/dev/null
chk "interface から crypto map を外すと、charon が止まる" 'wait_for 20 "! docker exec ip-r1 pidof charon >/dev/null"'

echo "== 結果: OK $PASS / NG $FAIL"
[ "$FAIL" -eq 0 ]
