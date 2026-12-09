#!/usr/bin/env bash
# ルーター（FRR）の NAT と DHCP サーバーの確認（fnl/frr:6〜。vtysh の包み fnl-vtysh と fnl-rt-agent）。
# 使い方: bash tools/experiments/router-nat-test.sh [ルーターのイメージ] [PCのイメージ]
#   IN(10.0.10.10) ─(eth1 inside 10.0.10.1/24)─ R ─(eth2 outside 10.0.20.1/24)─ OUT(10.0.20.10)
#                                               └─(eth3 10.0.30.1/24、DHCP で配る)─ DH
set -u
RI="${1:-fnl/frr:6}"; PCI="${2:-fnl/pc:3}"
PASS=0; FAIL=0
ok()  { echo "  [OK]   $1"; PASS=$((PASS+1)); }
ng()  { echo "  [NG]   $1"; FAIL=$((FAIL+1)); }
chk() { if eval "$2"; then ok "$1"; else ng "$1"; fi; }
DIR=$(mktemp -d)
cleanup() { docker rm -f rt-r rt-in rt-out rt-dh >/dev/null 2>&1; rm -rf "$DIR"; }
[ -n "${KEEP:-}" ] || trap cleanup EXIT
docker rm -f rt-r rt-in rt-out rt-dh >/dev/null 2>&1
pid() { docker inspect -f '{{.State.Pid}}' "$1"; }
link() { local a b; a=$(pid "$1"); b=$(pid "$3")
  docker run --rm --privileged --pid=host --net=host --entrypoint sh "$RI" -c \
    "ip link add t-$a type veth peer name u-$b && ip link set t-$a netns $a && ip link set u-$b netns $b && \
     nsenter -t $a -n ip link set t-$a name $2 && nsenter -t $b -n ip link set u-$b name $4 && \
     nsenter -t $a -n ip link set $2 up && nsenter -t $b -n ip link set $4 up"; }
# 設定モードで、1行ずつ -c にして渡す（こちらのコマンドと、FRR のコマンドが混ざっていてよい）
rt() { local args=() l; while IFS= read -r l; do [ -n "$l" ] && args+=(-c "$l"); done <<< "$1"
  docker exec rt-r vtysh -c 'configure terminal' "${args[@]}" 2>&1; }
rtx() { docker exec rt-r vtysh -c "$1" 2>&1; }
wait_for() { local i; for i in $(seq 1 "$1"); do eval "$2" && return 0; sleep 1; done; return 1; }
peer() { local port=$((20000 + RANDOM % 20000)) i out=""
  docker exec -d rt-out sh -c "nc -l -p $port >/dev/null 2>&1"
  for i in 1 2 3 4 5 6 7 8; do docker exec rt-out busybox netstat -tln 2>/dev/null | grep -q ":$port " && break; sleep 0.3; done
  docker exec rt-in sh -c "echo x | nc -w2 $1 $port >/dev/null 2>&1"
  for i in 1 2 3 4 5 6; do
    out=$(docker exec rt-out busybox netstat -tn 2>/dev/null | awk -v p=":$port\$" '$4 ~ p {print $5; exit}')
    [ -n "$out" ] && break; sleep 0.3; done
  echo "$out" | sed 's/^::ffff://; s/:[0-9]*$//'
  docker exec rt-out sh -c 'pkill nc' >/dev/null 2>&1; }
# 対話のコンソール（docker exec -it … vtysh）にキーを送り、画面の文字を返す
console() { python3 - "$@" <<'EOF'
import os, pty, select, sys, time
pid, fd = pty.fork()
if pid == 0:
    os.execvp('docker', ['docker', 'exec', '-it', '-e', 'TERM=xterm', 'rt-r', 'vtysh'])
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
EOF
}

echo "== ノードを起動"
cat > "$DIR/daemons" <<'EOF'
zebra=yes
staticd=yes
ospfd=yes
vtysh_enable=yes
zebra_options="  -A 127.0.0.1 -s 90000000"
ospfd_options="  -A 127.0.0.1"
staticd_options="-A 127.0.0.1"
EOF
echo 'service integrated-vtysh-config' > "$DIR/vtysh.conf"
printf 'frr defaults traditional\nhostname R\nservice integrated-vtysh-config\n!\n' > "$DIR/frr.conf"
chmod 666 "$DIR"/*
docker run -d --name rt-r --cap-add NET_ADMIN --cap-add NET_RAW --cap-add SYS_ADMIN \
  -v "$DIR/daemons:/etc/frr/daemons" -v "$DIR/vtysh.conf:/etc/frr/vtysh.conf" -v "$DIR/frr.conf:/etc/frr/frr.conf" "$RI" >/dev/null
for n in rt-in rt-out rt-dh; do docker run -d --init --name $n --cap-add NET_ADMIN "$PCI" >/dev/null; done
link rt-r eth1 rt-in eth1; link rt-r eth2 rt-out eth1; link rt-r eth3 rt-dh eth1
sleep 5   # PC の起動処理が終わってから、アドレスを付ける
docker exec rt-in sh -c 'ip addr add 10.0.10.10/24 dev eth1; ip route replace default via 10.0.10.1 dev eth1'
docker exec rt-out sh -c 'ip addr add 10.0.20.10/24 dev eth1; ip route replace default via 10.0.20.1 dev eth1'
wait_for 30 "docker exec rt-r vtysh.real -c 'show version' >/dev/null 2>&1" || echo "  （FRR が起動しない）"
rt "interface eth1
ip address 10.0.10.1/24
interface eth2
ip address 10.0.20.1/24
interface eth3
ip address 10.0.30.1/24" >/dev/null
chk "NAT なしでも、IN から OUT へ ping が通る" 'wait_for 20 "docker exec rt-in ping -c1 -W1 10.0.20.10 >/dev/null 2>&1"'
chk "NAT なしの時、OUT から見た IN のアドレスは、そのまま 10.0.10.10" '[ "$(peer 10.0.20.10)" = 10.0.10.10 ]'

echo "== 静的 NAT（vtysh の中で、Cisco と同じ書き方）"
out=$(rt "interface eth1
ip nat inside
interface eth2
ip nat outside
exit
ip nat inside source static 10.0.10.10 10.0.20.100")
chk "こちらのコマンドに、エラーが出ない" '[ -z "$out" ] || { echo "$out"; false; }'
chk "NAT の表（nftables）が入る" 'wait_for 15 "docker exec rt-r nft list table ip fnl_nat >/dev/null 2>&1"'
chk "OUT から見た IN のアドレスが、10.0.20.100 になる" 'wait_for 15 "[ \"\$(peer 10.0.20.10)\" = 10.0.20.100 ]"'
chk "OUT から 10.0.20.100 へ ping が通る（外→内の変換。ARP にも答える）" 'wait_for 15 "docker exec rt-out ping -c1 -W1 10.0.20.100 >/dev/null 2>&1"'
chk "show ip nat translations に、静的の行と、変換中の接続が出る" 'docker exec rt-in ping -c1 -W1 10.0.20.10 >/dev/null; rtx "show ip nat translations" | grep -qE "^--- +10.0.20.100 +10.0.10.10" && rtx "show ip nat translations" | grep -qE "icmp +10.0.20.100:"'

echo "== NAPT（出口のインターフェース。ACL は FRR の access-list）"
rt "no ip nat inside source static 10.0.10.10 10.0.20.100
access-list 1 permit 10.0.10.0 0.0.0.255
ip nat inside source list 1 interface eth2 overload" >/dev/null
chk "OUT から見た IN のアドレスが、出口の 10.0.20.1 になる" 'wait_for 15 "[ \"\$(peer 10.0.20.10)\" = 10.0.20.1 ]"'

echo "== NAPT（プール）"
rt "no ip nat inside source list 1 interface eth2 overload
ip nat pool P1 10.0.20.50 10.0.20.60 netmask 255.255.255.0
ip nat inside source list 1 pool P1 overload" >/dev/null
chk "OUT から見た IN のアドレスが、プールの範囲（10.0.20.50〜60）になる" 'wait_for 15 "peer 10.0.20.10 | grep -qE \"^10\\.0\\.20\\.(5[0-9]|60)\$\""'
chk "show ip nat statistics が出る" 'rtx "show ip nat statistics" | grep -q "Inside interfaces: eth1"'

echo "== ポートの静的割り当て"
rt "no ip nat inside source list 1 pool P1 overload
ip nat inside source static tcp 10.0.10.10 9000 10.0.20.101 9000" >/dev/null
docker exec rt-in rm -f /tmp/got
docker exec -d rt-in sh -c 'nc -l -p 9000 >/tmp/got 2>&1'; sleep 0.5
chk "OUT が 10.0.20.101:9000 に繋いで送ると、IN の 9000 番に届く" 'wait_for 15 "docker exec rt-out sh -c \"echo portmap-ok | nc -w2 10.0.20.101 9000\" >/dev/null 2>&1; docker exec rt-in grep -q portmap-ok /tmp/got"'
docker exec rt-in sh -c 'pkill nc' >/dev/null 2>&1

echo "== DHCP サーバー"
rt "ip dhcp excluded-address 10.0.30.1 10.0.30.99
ip dhcp pool LAN30
network 10.0.30.0 255.255.255.0
default-router 10.0.30.1
dns-server 10.0.30.53
lease 0 12" >/dev/null
chk "DH が DHCP でアドレスをもらう（除外の後ろ、10.0.30.100〜）" 'wait_for 20 "docker exec rt-dh udhcpc -i eth1 -n -q -t 3 -T 2 >/dev/null 2>&1" && docker exec rt-dh ip -4 addr show eth1 | grep -qE "inet 10\.0\.30\.(1[0-9][0-9]|2[0-4][0-9]|25[0-4])/24"'
chk "既定の経路が、default-router になる" 'docker exec rt-dh ip route | grep -q "default via 10.0.30.1"'
chk "show ip dhcp binding に出る" 'rtx "show ip dhcp binding" | grep -qE "^10\.0\.30\.[0-9]+ "'
chk "show ip dhcp pool に、貸している数が出る" 'rtx "show ip dhcp pool LAN30" | grep -q "Leased addresses               : 1"'

echo "== 対話のコンソール（? ・Tab・プールのモード）"
scr=$(console 'conf t\r' 'ip ?' 'nat ?' '\x15' 'ip nat ins\t' '\x15' 'ip dhcp pool C1\r' 'network 10.0.40.0/24\r' 'lease2\r' 'do show ip dhcp pool C1\r' 'exit\r' 'do show running-config\r')
chk "ip ? の一覧に、FRR の語と、nat・dhcp が並ぶ" 'echo "$scr" | grep -q "^  route " && echo "$scr" | grep -q "^  nat " && echo "$scr" | grep -q "^  dhcp "'
chk "ip nat ? で、こちらの語が出る" 'echo "$scr" | grep -qE "^  inside +Inside address translation"'
chk "Tab で ip nat inside と補われる" 'echo "$scr" | grep -q "ip nat inside "'
chk "ip dhcp pool で、(dhcp-config) のモードになる。打ち間違いでも留まる" 'echo "$scr" | grep -q "(dhcp-config)# lease2" && echo "$scr" | grep -q "^Pool C1 :"'
chk "show running-config に、こちらの行が出る" 'echo "$scr" | grep -q "^ ip nat inside$" && echo "$scr" | grep -q "^ip dhcp pool C1$" && echo "$scr" | grep -q "^ip nat inside source static tcp 10.0.10.10 9000 10.0.20.101 9000$"'

echo "== 保存と再起動"
rt "no ip dhcp pool C1" >/dev/null
rtx "write memory" >/dev/null
conf=$(docker exec rt-r cat /etc/frr/frr.conf)
chk "write memory で、frr.conf にこちらの行も入る" 'echo "$conf" | grep -q "^ ip nat outside$" && echo "$conf" | grep -q "^ip dhcp pool LAN30$" && echo "$conf" | grep -q "^ip nat inside source static tcp"'
docker restart rt-r >/dev/null
wait_for 30 "docker exec rt-r vtysh.real -c 'show version' >/dev/null 2>&1"
chk "再起動しても、設定が残る（FRR の分も、こちらの分も）" 'wait_for 10 "rtx \"show running-config\" | grep -q \"^ ip address 10.0.10.1/24$\"" && rtx "show running-config" | grep -q "^ip nat inside source static tcp 10.0.10.10 9000 10.0.20.101 9000$" && rtx "show running-config" | grep -q "^ lease 0 12$"'
chk "起動の時、FRR にこちらの行を渡さない（Unknown command が出ない）" '! docker logs rt-r 2>&1 | grep -q "Unknown command"'
chk "再起動しても、変換の表（nftables）と dnsmasq が戻る" 'wait_for 15 "docker exec rt-r nft list table ip fnl_nat 2>/dev/null | grep -q \"dnat to 10.0.10.10:9000\"" && wait_for 10 "docker exec rt-r pgrep -x dnsmasq >/dev/null"'

echo "== 結果: OK $PASS / NG $FAIL"
[ "$FAIL" -eq 0 ]
