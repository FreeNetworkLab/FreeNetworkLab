#!/usr/bin/env bash
# サーバーのノード（DHCP・DNS・Web・syslog）のスパイク（2026-12-01）：dnsmasq が、L3 スイッチの DHCP リレー（ip helper-address）越しに配れるか、
# DNS・Web・syslog（UDP 514 の受信。busybox の syslogd は送信専用なので、Python の小さな受信）が動くか。本物のコンテナ・veth の直結で確かめる。
# 使い方: bash tools/experiments/server-spike.sh [L3スイッチのイメージ] [PCのイメージ]
#   PC ─(eth1)─ L3SW(vlan10: 10.0.10.1/24, helper-address 10.0.20.10) ─(eth2: vlan20: 10.0.20.1/24)── SRV(10.0.20.10)
set -u
SWI="${1:-fnl/l3switch:12}"; PCI="${2:-fnl/pc:1}"
PASS=0; FAIL=0
ok()  { echo "  [OK]   $1"; PASS=$((PASS+1)); }
ng()  { echo "  [NG]   $1"; FAIL=$((FAIL+1)); }
chk() { if eval "$2"; then ok "$1"; else ng "$1"; fi; }
N="sp-sw sp-pc sp-srv"
cleanup() { docker rm -f $N >/dev/null 2>&1; }
[ -n "${KEEP:-}" ] || trap cleanup EXIT
cleanup
docker build -q -t fnl/server:spike - >/dev/null <<'DF'
FROM alpine:3.22
RUN apk add --no-cache dnsmasq python3 iproute2 busybox-extras
DF
docker run -d --name sp-sw --cap-add NET_ADMIN "$SWI" >/dev/null
docker run -d --init --name sp-srv --cap-add NET_ADMIN --network none fnl/server:spike sleep 3600 >/dev/null
docker run -d --init --name sp-pc --cap-add NET_ADMIN --network none "$PCI" sleep 3600 >/dev/null
pid() { docker inspect -f '{{.State.Pid}}' "$1"; }
link() { local a b; a=$(pid "$1"); b=$(pid "$3")
  docker run --rm --privileged --pid=host --net=host --entrypoint sh "$SWI" -c \
    "ip link add t-$a type veth peer name u-$b && ip link set t-$a netns $a && ip link set u-$b netns $b && \
     nsenter -t $a -n ip link set t-$a name $2 && nsenter -t $b -n ip link set u-$b name $4 && \
     nsenter -t $a -n ip link set $2 up && nsenter -t $b -n ip link set $4 up"; }
link sp-sw eth1 sp-pc eth1; link sp-sw eth2 sp-srv eth1
sw() { printf 'enable\nconfigure terminal\n%s\nend\n' "$1" | docker exec -i sp-sw swcli 2>&1 | sed 's/\r//'; }
show() { printf 'enable\n%s\n' "$1" | docker exec -i sp-sw swcli 2>&1 | sed 's/\r//'; }
wait_for() { local i; for i in $(seq 1 "$1"); do eval "$2" && return 0; sleep 1; done; return 1; }
sleep 5
echo "== 準備：L3 スイッチ（SVI 2つ、DHCP リレー）"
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
echo "== 準備：サーバー（dnsmasq・Web・syslog の受信）"
docker exec sp-srv sh -c 'ip addr add 10.0.20.10/24 dev eth1 && ip route add default via 10.0.20.1; mkdir -p /www /var/log/remote
echo "hello from the server node" > /www/index.html
cat > /usr/local/bin/syslog-rx.py <<"PY"
import socket
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
s.bind(("0.0.0.0", 514))
with open("/var/log/remote/messages", "a", buffering=1) as f:
    while True:
        data, addr = s.recvfrom(4096)
        f.write(addr[0] + " " + data.decode(errors="replace").strip() + "\n")
PY
dnsmasq --keep-in-foreground --interface=eth1 --bind-interfaces --no-resolv --no-hosts --log-dhcp --log-facility=/var/log/dnsmasq.log \
  --dhcp-leasefile=/var/lib/misc/dnsmasq.leases --dhcp-range=10.0.10.100,10.0.10.150,255.255.255.0,12h \
  --dhcp-option=option:router,10.0.10.1 --dhcp-option=option:dns-server,10.0.20.10 --address=/web.lab/10.0.20.10 >/dev/null 2>&1 &
httpd -p 80 -h /www &
python3 /usr/local/bin/syslog-rx.py &
sleep 1'
echo "== DHCP（リレー越し）"
chk "サーバーから、スイッチの SVI（10.0.20.1）に届く" 'wait_for 30 "docker exec sp-srv ping -c 1 -W 1 10.0.20.1 >/dev/null 2>&1"'
# 設定の直後は、リレー（dhcp-helper）が立ち上がるまで取れないことがある。取れるまで繰り返す（実機の PC の DHCP クライアントと同じ）
wait_for 45 'docker exec sp-pc sh -c "udhcpc -i eth1 -n -q -t 1 -T 2" >/dev/null 2>&1'
chk "PC が DHCP でアドレスを取る（10.0.10.x）" 'docker exec sp-pc ip -4 addr show dev eth1 | grep -q "inet 10\.0\.10\."'
chk "リース表に載る" 'docker exec sp-srv grep -q "10.0.10." /var/lib/misc/dnsmasq.leases'
chk "PC の既定経路が、スイッチの SVI になる" 'docker exec sp-pc ip route | grep -q "default via 10.0.10.1"'
echo "== DNS・Web"
chk "名前（web.lab）が引ける" 'docker exec sp-pc nslookup web.lab 10.0.20.10 2>&1 | sed -n "/^Name/,\$p" | grep -q "10.0.20.10"'
chk "Web の取得（経路は、スイッチ越し）" 'docker exec sp-pc wget -qO- -T 3 http://10.0.20.10/ | grep -q "hello from the server node"'
echo "== syslog の受信（UDP 514）"
docker exec sp-pc sh -c "echo '<189>Dec  1 12:00:00 pc1 test: hello syslog' | nc -u -w1 10.0.20.10 514"
chk "PC から送った syslog が、サーバーに届く" 'wait_for 5 "docker exec sp-srv grep -q \"hello syslog\" /var/log/remote/messages"'
chk "送信元のアドレス（10.0.10.x）が付く" 'docker exec sp-srv grep -q "^10\.0\.10\..* hello syslog\|^10\.0\.10\. " /var/log/remote/messages'
echo "== 結果: OK $PASS / NG $FAIL"
[ "$FAIL" = 0 ]
