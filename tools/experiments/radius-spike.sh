#!/usr/bin/env bash
# RADIUS のスパイク：スイッチの hostapd（driver=wired）が、外部の FreeRADIUS に問い合わせて、PEAP/MSCHAPv2 の認証が通るか。
# 使い方: bash tools/experiments/radius-spike.sh [スイッチのイメージ] [PCのイメージ]
set -u
SWI="${1:-fnl/l2switch:15}"; PCI="${2:-fnl/pc:1}"
cleanup() { docker rm -f spk-rad spk-sw spk-pc >/dev/null 2>&1; }
[ -n "${KEEP:-}" ] || trap cleanup EXIT
cleanup
# FreeRADIUS（Alpine）。証明書は付属の Makefile で作る。台帳は mods-config/files/authorize
docker run -d --name spk-rad alpine:3.22 sleep 3600 >/dev/null
docker exec spk-rad sh -c '
  apk add -q freeradius freeradius-eap make openssl >/dev/null 2>&1
  (cd /etc/raddb/certs && make >/dev/null 2>&1)
  printf "client any {\n ipaddr = 0.0.0.0/0\n secret = testing123\n}\n" >> /etc/raddb/clients.conf
  sed -i "1i alice Cleartext-Password := \"secret123\"" /etc/raddb/mods-config/files/authorize
  (radiusd -X >/tmp/radiusd.log 2>&1 &); sleep 4'
RIP=$(docker inspect spk-rad --format '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}')
docker run -d --name spk-sw --cap-add NET_ADMIN "$SWI" >/dev/null
docker run -d --init --name spk-pc --cap-add NET_ADMIN --network none "$PCI" sleep 3600 >/dev/null
a=$(docker inspect -f '{{.State.Pid}}' spk-sw); b=$(docker inspect -f '{{.State.Pid}}' spk-pc)
docker run --rm --privileged --pid=host --net=host --entrypoint sh "$SWI" -c \
  "ip link add t-$a type veth peer name u-$b && ip link set t-$a netns $a && ip link set u-$b netns $b && \
   nsenter -t $a -n ip link set t-$a name eth1 && nsenter -t $b -n ip link set u-$b name eth1 && \
   nsenter -t $a -n ip link set eth1 up && nsenter -t $b -n ip link set eth1 up"
# スイッチ：swcli は使わず、hostapd を RADIUS 向けの設定で直接動かす
docker exec spk-sw sh -c "pkill swcli; pkill hostapd; mkdir -p /tmp/h; cat > /tmp/h/h.conf <<E
interface=eth1
driver=wired
ieee8021x=1
eap_server=0
auth_server_addr=$RIP
auth_server_port=1812
auth_server_shared_secret=testing123
ctrl_interface=/tmp/h/ctrl
E
hostapd -B -dd -f /tmp/h/log /tmp/h/h.conf"
docker cp spk-rad:/etc/raddb/certs/ca.pem /tmp/spk-ca.pem; docker cp /tmp/spk-ca.pem spk-pc:/etc/ca.pem
pw="${PW:-secret123}"
docker exec spk-pc sh -c "cat > /etc/wpa.conf <<E
ctrl_interface=/var/run/wpa_supplicant
ap_scan=0
network={
 key_mgmt=IEEE8021X
 eap=PEAP
 identity=\"alice\"
 password=\"$pw\"
 phase1=\"peapver=0\"
 phase2=\"auth=MSCHAPV2\"
 ca_cert=\"/etc/ca.pem\"
 eapol_flags=0
}
E
wpa_supplicant -B -i eth1 -D wired -c /etc/wpa.conf >/dev/null; sleep 8; wpa_cli -i eth1 status | grep -E 'EAP state|suppPortStatus|selectedMethod'"
echo "--- hostapd のログ"; docker exec spk-sw sh -c 'grep -E "AUTHORIZED|authenticated|Access-Accept|Access-Reject|RADIUS" /tmp/h/log | tail -8'
echo "--- radiusd のログ"; docker exec spk-rad sh -c 'grep -E "Login OK|Login incorrect" /tmp/radiusd.log | tail -3'
