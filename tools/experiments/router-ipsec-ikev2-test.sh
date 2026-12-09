#!/usr/bin/env bash
# ルーター（FRR）の IKEv2（crypto ikev2 proposal/policy/keyring/profile）と、IKEv1 の攻撃モード（crypto isakmp peer）の確認（fnl/frr:6〜）。
# 使い方: bash tools/experiments/router-ipsec-ikev2-test.sh [ルーターのイメージ] [PCのイメージ]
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

echo "== IKEv2 の部品（Cisco と同じ書き方）で、サイト間"
conf() { # ノード 自分のLAN 自分のWAN 相手のWAN 相手のLAN 相手の名前
rt ip-$1 "interface eth1
ip address $2.1/24
interface eth2
ip address $3/24
exit
ip route $5.0/24 $4
access-list 100 permit ip $2.0 0.0.0.255 $5.0 0.0.0.255
crypto ikev2 proposal P1
encryption aes-cbc-256
integrity sha256
group 14
exit
crypto ikev2 policy POL
proposal P1
exit
crypto ikev2 keyring KR
peer $6
address $4
pre-shared-key V2SECRET
exit
exit
crypto ikev2 profile PF
match identity remote address $4 255.255.255.255
authentication remote pre-share
authentication local pre-share
keyring local KR
exit
crypto isakmp policy 10
encryption aes 256
hash sha256
group 14
exit
crypto isakmp key V1SECRET address $4
crypto ipsec transform-set TS esp-aes 256 esp-sha256-hmac
exit
crypto map CM 10 ipsec-isakmp
set peer $4
set transform-set TS
match address 100
set ikev2-profile PF
exit
interface eth2
crypto map CM"; }
o1=$(conf r1 10.1.0 198.18.1.1 198.18.1.2 10.2.0 R2); o2=$(conf r2 10.2.0 198.18.1.2 198.18.1.1 10.1.0 R1)
chk "コマンドに、エラーが出ない" '[ -z "$o1$o2" ] || { echo "$o1$o2"; false; }'
chk "H1 から H2 へ ping が通る（IKEv2 で張る）" 'wait_for 60 "png"'
docker exec ip-h1 ping -c4 -W2 10.2.0.10 >/dev/null 2>&1
chk "show crypto ikev2 sa に READY が出る（IKEv1 の show crypto isakmp sa には出ない）" 'rtx ip-r1 "show crypto ikev2 sa" | grep -qE "198\.18\.1\.1/[0-9]+ +198\.18\.1\.2/[0-9]+ .* READY" && ! rtx ip-r1 "show crypto isakmp sa" | grep -q "198.18.1.2"'
chk "SA は IKEv2（swanctl）、show crypto ipsec sa にパケット数が出る" 'docker exec ip-r1 swanctl --list-sas | grep -q "IKEv2" && rtx ip-r1 "show crypto ipsec sa" | grep -qE "#pkts encaps: [1-9]"'
chk "swanctl.conf は version 2 で、IKEv2 の提案（AES-256・SHA-256・group 14）になる" 'docker exec ip-r1 grep -q "version = 2" /etc/swanctl/swanctl.conf && docker exec ip-r1 grep -q "proposals = aes256-sha256-modp2048" /etc/swanctl/swanctl.conf'
run=$(rtx ip-r1 "show running-config")
chk "running-config に IKEv2 の proposal・policy・keyring・profile と set ikev2-profile が出る" 'echo "$run" | grep -q "^crypto ikev2 proposal P1$" && echo "$run" | grep -q "^ encryption aes-cbc-256$" && echo "$run" | grep -q "^crypto ikev2 keyring KR$" && echo "$run" | grep -q "^  pre-shared-key V2SECRET$" && echo "$run" | grep -q "^ match identity remote address 198.18.1.2 255.255.255.255$" && echo "$run" | grep -q "^ set ikev2-profile PF$"'

echo "== 対話のコンソール（keyring → peer のモード）"
scr=$(console 'conf t\r' 'crypto ikev2 keyring K9\r' 'peer X\r' 'address 1.2.3.4\r' '?' 'exit\r' 'exit\r' 'crypto ikev2 profile P9\r' 'match ?' '\x15' 'exit\r' 'no crypto ikev2 keyring K9\r' 'do show running-config | include K9\r' 'crypto isakmp peer address 9.9.9.9\r' 'set aggressive-mode password PW\r' 'exit\r' 'no crypto isakmp peer address 9.9.9.9\r' 'no crypto ikev2 profile P9\r')
chk "keyring の中の peer で (config-ikev2-keyring-peer)#、exit で keyring に戻る" 'echo "$scr" | grep -q "(config-ikev2-keyring-peer)# " && echo "$scr" | grep -q "(config-ikev2-keyring)# "'
chk "profile のモードのプロンプトが (config-ikev2-profile)#、isakmp peer が (config-isakmp-peer)#" 'echo "$scr" | grep -q "(config-ikev2-profile)# " && echo "$scr" | grep -q "(config-isakmp-peer)# "'

echo "== IKEv1 の攻撃モード（crypto isakmp peer address … set aggressive-mode）"
for n in r1 r2; do
  if [ $n = r1 ]; then P=198.18.1.2; L=198.18.1.1; else P=198.18.1.1; L=198.18.1.2; fi
  rt ip-$n "crypto map CM 10 ipsec-isakmp
no set ikev2-profile
exit
crypto isakmp peer address $P
set aggressive-mode password AGGRPW
set aggressive-mode client-endpoint ipv4-address $L
exit" >/dev/null
done
rtx ip-r1 "clear crypto sa" >/dev/null; rtx ip-r2 "clear crypto sa" >/dev/null
chk "swanctl.conf が aggressive = yes になり、charon が許可の設定つきで動く" 'wait_for 40 "docker exec ip-r1 grep -q \"aggressive = yes\" /etc/swanctl/swanctl.conf && docker exec ip-r1 test -f /etc/strongswan.d/fnl-aggressive.conf && docker exec ip-r1 pidof charon >/dev/null"'
chk "H1 から H2 へ ping が通る（攻撃モードで張る）" 'wait_for 90 "png"'
docker exec ip-h1 ping -c4 -W2 10.2.0.10 >/dev/null 2>&1
chk "show crypto isakmp sa に QM_IDLE が出る（IKEv1）" 'rtx ip-r1 "show crypto isakmp sa" | grep -q "QM_IDLE" && docker exec ip-r1 swanctl --list-sas | grep -q "IKEv1"'
chk "running-config に crypto isakmp peer の行が出る" 'rtx ip-r1 "show running-config" | grep -q "^crypto isakmp peer address 198.18.1.2$" && rtx ip-r1 "show running-config" | grep -q "^ set aggressive-mode password AGGRPW$"'
for n in r1 r2; do if [ $n = r1 ]; then P=198.18.1.2; else P=198.18.1.1; fi; rt ip-$n "no crypto isakmp peer address $P" >/dev/null; done
chk "peer を消すと、攻撃モードの許可（charon の設定）も消える" 'wait_for 40 "! docker exec ip-r1 test -f /etc/strongswan.d/fnl-aggressive.conf"'

echo "== IKEv2 の VTI（crypto ipsec profile の set ikev2-profile）"
for n in r1 r2; do
  if [ $n = r1 ]; then L=198.18.1.1; P=198.18.1.2; A=172.16.1.1/30; N=10.2.0.0/24; NH=172.16.1.2; else L=198.18.1.2; P=198.18.1.1; A=172.16.1.2/30; N=10.1.0.0/24; NH=172.16.1.1; fi
  rt ip-$n "interface eth2
no crypto map CM
exit
no ip route $N $P
crypto ipsec transform-set TSV esp-aes 256 esp-sha256-hmac
exit
crypto ipsec profile PROFV
set transform-set TSV
set ikev2-profile PF
exit
interface tunnel1
ip address $A
tunnel source eth2
tunnel destination $P
tunnel mode ipsec ipv4
tunnel protection ipsec profile PROFV
exit
ip route $N $NH" >/dev/null
done
chk "H1 から H2 へ ping が通る（VTI を IKEv2 で張る）" 'wait_for 90 "png"'
docker exec ip-h1 ping -c4 -W2 10.2.0.10 >/dev/null 2>&1
chk "show crypto ikev2 sa に READY、tunnel1 の SA でパケット数が増える" 'rtx ip-r1 "show crypto ikev2 sa" | grep -q READY && rtx ip-r1 "show crypto ipsec sa" | grep -q "interface: tunnel1" && rtx ip-r1 "show crypto ipsec sa" | grep -qE "#pkts encaps: [1-9]"'

echo "== 結果: OK $PASS / NG $FAIL"
[ "$FAIL" -eq 0 ]
