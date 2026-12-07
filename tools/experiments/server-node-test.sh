#!/usr/bin/env bash
# サーバーのノード（fnl/server）の確認：svcli で設定 → PC が L3 スイッチ越しに DHCP・DNS・Web・NTP・TFTP・syslog を使う。
# 設定の保存（write memory）と、コンテナを作り直しても設定・TFTP のファイルが残ることも確かめる。
# 使い方: bash tools/experiments/server-node-test.sh [サーバーのイメージ] [L3スイッチのイメージ] [PCのイメージ]
#   PC ─(eth1)─ L3SW(vlan10: 10.0.10.1/24, helper-address 10.0.20.10) ─(eth2: vlan20: 10.0.20.1/24)── SRV(10.0.20.10)
set -u
SVI="${1:-fnl/server:2}"; SWI="${2:-fnl/l3switch:12}"; PCI="${3:-fnl/pc:3}"
PASS=0; FAIL=0
ok()  { echo "  [OK]   $1"; PASS=$((PASS+1)); }
ng()  { echo "  [NG]   $1"; FAIL=$((FAIL+1)); }
chk() { if eval "$2"; then ok "$1"; else ng "$1"; fi; }
W=$(mktemp -d); chmod 750 "$W"  # ホスト側の実際の作り方（所有者だけ）
WP=$(mktemp -d); chmod 750 "$WP"   # PC の設定の置き場（pc-config/<名前>）
cleanup() { docker rm -f sn-sw sn-pc sn-srv >/dev/null 2>&1; docker run --rm -v "$W:/w" alpine:3.22 sh -c 'rm -rf /w/* /w/.[!.]*' >/dev/null 2>&1; docker run --rm -v "$WP:/w" alpine:3.22 sh -c 'rm -rf /w/* /w/.[!.]*' >/dev/null 2>&1; rmdir "$W" "$WP" 2>/dev/null; }
[ -n "${KEEP:-}" ] || trap cleanup EXIT
docker rm -f sn-sw sn-pc sn-srv >/dev/null 2>&1
pid() { docker inspect -f '{{.State.Pid}}' "$1"; }
link() { local a b; a=$(pid "$1"); b=$(pid "$3")
  docker run --rm --privileged --pid=host --net=host --entrypoint sh "$SWI" -c \
    "ip link add t-$a type veth peer name u-$b && ip link set t-$a netns $a && ip link set u-$b netns $b && \
     nsenter -t $a -n ip link set t-$a name $2 && nsenter -t $b -n ip link set u-$b name $4 && \
     nsenter -t $a -n ip link set $2 up && nsenter -t $b -n ip link set $4 up"; }
startsrv() { docker rm -f sn-srv >/dev/null 2>&1; docker run -d --name sn-srv --init --cap-add NET_ADMIN --network none -v "$W:/etc/fnl-server" "$SVI" >/dev/null; }
sv() { printf 'enable\n%s\n' "$1" | docker exec -i sn-srv svcli 2>&1 | sed 's/\r//'; }
sw() { printf 'enable\nconfigure terminal\n%s\nend\n' "$1" | docker exec -i sn-sw swcli 2>&1 | sed 's/\r//'; }
wait_for() { local i; for i in $(seq 1 "$1"); do eval "$2" && return 0; sleep 1; done; return 1; }
running() { docker exec sn-srv sh -c "pgrep -f '$1' >/dev/null"; }

echo "== ノードを起動"
startsrv
docker run -d --name sn-sw --cap-add NET_ADMIN "$SWI" >/dev/null
# PC は、画面から作ったラボと同じく、管理用の eth0（Docker の既定経路つき）を持たせる。DHCP の既定経路が、これに負けないことも確かめる
docker run -d --init --name sn-pc --cap-add NET_ADMIN -v "$WP:/etc/fnl-pc" "$PCI" >/dev/null
link sn-sw eth1 sn-pc eth1; link sn-sw eth2 sn-srv eth1
sleep 5
chk "サーバーのコンソール（svcli）が開く" 'sv "show services" | grep -q "DHCP    off"'
chk "起動直後は、IP が無いので dnsmasq は動かない" '! running dnsmasq'

echo "== L3 スイッチ（SVI 2つ、DHCP リレー）"
sw "ip routing
vlan 10
vlan 20
interface vlan 10
ip address 10.0.10.1 255.255.255.0
ip helper-address 10.0.20.10
no shutdown
interface vlan 20
ip address 10.0.20.1 255.255.255.0
no shutdown
interface eth1
switchport mode access
switchport access vlan 10
spanning-tree portfast
interface eth2
switchport mode access
switchport access vlan 20
spanning-tree portfast" >/dev/null

echo "== サーバーを svcli で設定"
sv "configure terminal
interface eth1
ip address 10.0.20.10/24
exit
ip default-gateway 10.0.20.1
ip dhcp excluded-address 10.0.10.1 10.0.10.9
ip dhcp pool LAN10
network 10.0.10.0 255.255.255.0
default-router 10.0.10.1
dns-server 10.0.20.10
exit
ip host web.lab 10.0.20.10
ip http server
ip http page Hello from the FNL server
service syslog
service tftp
ntp master
end
write memory" >/dev/null
chk "show running-config に、プールが出る" 'sv "show running-config" | grep -q "network 10.0.10.0 255.255.255.0"'
chk "IP アドレスが付く" 'wait_for 10 "docker exec sn-srv ip -4 addr show dev eth1 | grep -q 10.0.20.10/24"'
chk "既定の経路が付く" 'wait_for 10 "docker exec sn-srv ip route | grep -q \"default via 10.0.20.1\""'
for p in dnsmasq httpd "svcli --service syslog" "svcli --service tftp" ntpd; do
  chk "$p が動く" "wait_for 15 \"running '$p'\""
done
chk "サーバーから、スイッチの SVI（10.0.20.1）に届く" 'wait_for 30 "docker exec sn-srv ping -c 1 -W 1 10.0.20.1 >/dev/null 2>&1"'

echo "== DHCP（リレー越し）・DNS・Web"
wait_for 60 'docker exec sn-pc ip -4 addr show dev eth1 | grep -q "inet 10.0.10."'   # 何も設定しなくても、eth1 は DHCP（fnl-pc-start）
chk "PC が DHCP でアドレスを取る（10.0.10.10 以降＝除外の .1〜.9 は配らない）" 'docker exec sn-pc ip -4 addr show dev eth1 | grep -qE "inet 10\.0\.10\.([1-9][0-9]|1[0-9][0-9]|2[0-4][0-9])/"'
chk "show ip dhcp binding に載る" 'sv "show ip dhcp binding" | grep -q "10.0.10."'
chk "PC の既定経路が、スイッチの SVI になる（管理用 eth0 の既定経路を置き換える）" 'docker exec sn-pc ip route | grep -q "default via 10.0.10.1 dev eth1"'
chk "PC の DNS（resolv.conf）が、DHCP で受けたサーバーになる" 'docker exec sn-pc grep -q "nameserver 10.0.20.10" /etc/resolv.conf'
chk "PC は、別のネットワークのサーバーに届く（既定経路が管理用 eth0 に負けない）" 'docker exec sn-pc ping -c 1 -W 2 10.0.20.10 >/dev/null 2>&1'
chk "名前（web.lab）が引ける" 'docker exec sn-pc nslookup web.lab 10.0.20.10 2>&1 | sed -n "/^Name/,\$p" | grep -q "10.0.20.10"'
chk "Web のページが、名前（web.lab）で取れる（設定した文字）" 'docker exec sn-pc wget -qO- -T 3 http://web.lab/ 2>/dev/null | grep -q "Hello from the FNL server"'

echo "== PC：線の抜き差しと、802.1X の設定ファイル（/etc/fnl-pc）"
chk "線を抜く（スイッチ側を down）と、PC は DHCP のアドレスを手放す" 'docker exec sn-sw ip link set eth1 down; wait_for 15 "! docker exec sn-pc ip -4 addr show dev eth1 | grep -q \"inet 10.0.10.\""'
chk "線をつなぎ直すと、DHCP でアドレスを取り直す" 'docker exec sn-sw ip link set eth1 up; wait_for 40 "docker exec sn-pc ip -4 addr show dev eth1 | grep -q \"inet 10.0.10.\""'
chk "/etc/fnl-pc に、802.1X の設定の例が作られる（ホスト側に残る）" '[ -s "$WP/wpa_supplicant.conf.example" ]'
docker exec sn-pc sh -c 'sed -e "s/alice/bob/" /etc/fnl-pc/wpa_supplicant.conf.example > /etc/fnl-pc/wpa_supplicant.conf'
chk "wpa_supplicant.conf を置くと、wpa_supplicant が動く" 'wait_for 10 "docker exec sn-pc pgrep wpa_supplicant >/dev/null"'
docker exec sn-pc sh -c 'rm /etc/fnl-pc/wpa_supplicant.conf; touch /etc/fnl-pc/no-dhcp-eth1; pkill udhcpc; ip addr flush dev eth1; ip addr add 10.0.10.77/24 dev eth1'
chk "no-dhcp-eth1 があると、DHCP をしない（手で付けたアドレスが残る）" 'sleep 4; docker exec sn-pc ip -4 addr show dev eth1 | grep -q 10.0.10.77/24 && ! docker exec sn-pc pgrep udhcpc >/dev/null && ! docker exec sn-pc pgrep wpa_supplicant >/dev/null'
docker exec sn-pc sh -c 'ip addr flush dev eth1; rm /etc/fnl-pc/no-dhcp-eth1'
chk "印を消すと、また DHCP でアドレスを取る" 'wait_for 40 "docker exec sn-pc ip -4 addr show dev eth1 | grep -q \"inet 10.0.10.[1-9][0-9]*/\" && ! docker exec sn-pc ip -4 addr show dev eth1 | grep -q 10.0.10.77"'

echo "== syslog・NTP・TFTP"
docker exec sn-pc sh -c "echo '<189>Dec  2 12:00:00 pc1 test: hello syslog' | nc -u -w1 10.0.20.10 514"
chk "PC から送った syslog が、show logging に出る（facility.severity つき）" 'wait_for 5 "sv \"show logging | include local7.notice\" | grep -q \"hello syslog\""'
chk "送信元のアドレス（10.0.10.x）が付く" 'sv "show logging" | grep -q " 10\.0\.10\.[0-9]* local7"'
chk "PC が NTP で時刻を問い合わせられる（stratum 1）" 'docker exec sn-pc ntpd -wnq -p 10.0.20.10 2>&1 | grep -q "strat:1"'
# スイッチのログを、サーバーへ送る（logging host）。設定を終える（end）と %SYS-5-CONFIG_I が出る。ポートの shutdown は %LINK-5-CHANGED
sw "logging host 10.0.20.10
logging facility local5" >/dev/null
chk "スイッチの show running-config に logging host が出る" 'printf "enable\nshow running-config\n" | docker exec -i sn-sw swcli | grep -q "logging host 10.0.20.10"'
sleep 2
sw "interface eth1
shutdown" >/dev/null
chk "スイッチのログ（%SYS-5-CONFIG_I）が、サーバーの show logging に出る（local5.notice）" 'wait_for 8 "sv \"show logging\" | grep -q \"local5.notice .*%SYS-5-CONFIG_I\""'
chk "ポートの shutdown（%LINK-5-CHANGED）も届く" 'wait_for 30 "sv \"show logging\" | grep -q \"local5.notice .*%LINK-5-CHANGED\""'
sw "interface eth1
no shutdown" >/dev/null
# TFTP：スイッチのコンテナの python3 で、書き込み → 読み出し（busybox の tftp は、PC・スイッチに無い）
TFTP_PY='
import socket, struct, sys
def req(op, name, data=None):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.settimeout(3)
    s.sendto(struct.pack("!H", op) + name.encode() + b"\0octet\0", ("10.0.20.10", 69))
    if op == 2:
        p, srv = s.recvfrom(1024)
        s.sendto(struct.pack("!HH", 3, 1) + data, srv); p, _ = s.recvfrom(1024); return p[:4] == struct.pack("!HH", 4, 1)
    p, srv = s.recvfrom(1024); s.sendto(struct.pack("!HH", 4, 1), srv); return p[4:]
if sys.argv[1] == "put": print("PUT", req(2, "r1-confg", b"hostname r1\n"))
else: print("GET", req(1, "r1-confg").decode().strip())'
chk "TFTP で、ファイルを書き込める" 'docker exec -i sn-sw python3 -c "$TFTP_PY" put | grep -q "PUT True"'
chk "TFTP で、ファイルを読み出せる" 'docker exec -i sn-sw python3 -c "$TFTP_PY" get | grep -q "GET hostname r1"'
chk "show tftp に出る" 'sv "show tftp" | grep -q r1-confg'

echo "== 保存と、作り直し（startup-config・TFTP のファイルが残る）"
chk "write memory で、startup.json が置き場に残る" '[ -s "$W/startup.json" ]'
chk "TFTP のファイルが、置き場（ホストの側）に残る" '[ -f "$W/tftp/r1-confg" ]'
startsrv
link sn-sw eth2 sn-srv eth1
chk "配線が起動より後でも、IP アドレスが付く" 'wait_for 20 "docker exec sn-srv ip -4 addr show dev eth1 | grep -q 10.0.20.10/24"'
chk "作り直しても、設定（running-config）が戻る" 'wait_for 20 "sv \"show running-config\" | grep -q \"ip host web.lab 10.0.20.10\""'
chk "作り直しても、サービスが動く（dnsmasq・httpd・TFTP）" 'wait_for 20 "running dnsmasq && running httpd && running \"svcli --service tftp\""'
docker exec sn-pc sh -c 'cp /etc/fnl-pc/wpa_supplicant.conf.example /etc/fnl-pc/wpa_supplicant.conf'
docker rm -f sn-pc >/dev/null 2>&1
docker run -d --init --name sn-pc --cap-add NET_ADMIN -v "$WP:/etc/fnl-pc" "$PCI" >/dev/null; link sn-sw eth1 sn-pc eth1
chk "PC を作り直しても、802.1X の設定が残り、wpa_supplicant が動く" 'wait_for 15 "docker exec sn-pc pgrep wpa_supplicant >/dev/null"'
chk "作り直しても、TFTP のファイルが読める" 'wait_for 20 "sv \"show tftp\" | grep -q r1-confg"'
echo "== 結果: OK $PASS / NG $FAIL"
[ "$FAIL" = 0 ]
