set -u
apk add --no-cache hostapd wpa_supplicant openssl >/dev/null 2>&1
ip netns add sup; ip netns add h2
ip link add br0 type bridge vlan_filtering 1 stp_state 0; ip link set br0 up
ip link add sup0 type veth peer name pport; ip link set sup0 netns sup
ip link add h20 type veth peer name hport; ip link set h20 netns h2
for d in pport hport; do ip link set $d master br0; ip link set $d up; bridge vlan del dev $d vid 1; done
bridge vlan add dev pport vid 999 pvid untagged
bridge vlan add dev hport vid 10 pvid untagged
ip -n sup link set sup0 up; ip -n sup addr add 10.0.0.1/24 dev sup0
ip -n h2 link set h20 up;  ip -n h2 addr add 10.0.0.2/24 dev h20
cat > /hostapd.conf <<C
interface=pport
driver=wired
ieee8021x=1
eap_reauth_period=${REAUTH:-0}
eap_server=1
eap_user_file=/eap_user
server_cert=/pki/server.pem
private_key=/pki/server.key
ca_cert=/pki/ca.pem
ctrl_interface=/var/run/hostapd
C
printf '"alice"  MD5  "secret123"\n' > /eap_user
cat > /hook.sh <<'C'
#!/bin/sh
echo "$(date +%T) hook: $2 $3" >> /events.log
case "$2" in
  AP-STA-CONNECTED) bridge vlan del dev pport vid 999; bridge vlan add dev pport vid 10 pvid untagged ;;
  AP-STA-DISCONNECTED) bridge vlan del dev pport vid 10; bridge vlan add dev pport vid 999 pvid untagged ;;
esac
C
chmod +x /hook.sh
cat > /wpa.conf <<C
ctrl_interface=/var/run/wpa
ap_scan=0
network={
  key_mgmt=IEEE8021X
  eap=MD5
  identity="alice"
  password="secret123"
  eapol_flags=0
}
C

mkdir -p /pki && cd /pki
openssl req -x509 -newkey rsa:2048 -nodes -keyout ca.key -out ca.pem -days 30 -subj "/CN=FNL Test CA" >/dev/null 2>&1
openssl req -x509 -newkey rsa:2048 -nodes -keyout other.key -out other.pem -days 30 -subj "/CN=Other CA" >/dev/null 2>&1
mkleaf() { # 名前 CN 用途(serverAuth|clientAuth)
  openssl req -newkey rsa:2048 -nodes -keyout $1.key -out $1.csr -subj "/CN=$2" >/dev/null 2>&1
  printf "extendedKeyUsage=$3\n" > $1.ext
  openssl x509 -req -in $1.csr -CA ca.pem -CAkey ca.key -CAcreateserial -out $1.pem -days 30 -extfile $1.ext >/dev/null 2>&1
}
mkleaf server sw.fnl.test serverAuth
mkleaf client alice clientAuth
cd /

case "$SCEN" in
 PEAP*) printf '* PEAP\n"alice" MSCHAPV2 "secret123" [2]\n' > /eap_user
   PW=secret123; [ "$SCEN" = PEAP_BADPW ] && PW=wrongpass
   CA=/pki/ca.pem; [ "$SCEN" = PEAP_BADCA ] && CA=/pki/other.pem
   cat > /wpa.conf <<C
ctrl_interface=/var/run/wpa
ap_scan=0
network={
  key_mgmt=IEEE8021X
  eap=PEAP
  identity="alice"
  password="$PW"
  phase1="peapver=0"
  phase2="auth=MSCHAPV2"
  ca_cert="$CA"
  eapol_flags=0
}
C
 ;;
 TLS) printf '* TLS\n' > /eap_user
   cat > /wpa.conf <<C
ctrl_interface=/var/run/wpa
ap_scan=0
network={
  key_mgmt=IEEE8021X
  eap=TLS
  identity="alice"
  ca_cert="/pki/ca.pem"
  client_cert="/pki/client.pem"
  private_key="/pki/client.key"
  eapol_flags=0
}
C
 ;;
esac
hostapd -dd /hostapd.conf >/hostapd.log 2>&1 &
sleep 1
hostapd_cli -i pport -a /hook.sh >/dev/null 2>&1 &
vl() { bridge vlan show dev pport | tail -1 | awk '{print "ポートのVLAN: "$2}'; }
reach() { ip netns exec sup ping -c 1 -W 1 10.0.0.2 >/dev/null 2>&1 && echo "  通信: できる" || echo "  通信: できない"; }
ip netns exec sup wpa_supplicant -dd -i sup0 -D wired -c /wpa.conf >/wpa.log 2>&1 & W=$!
sleep 8; echo "[$SCEN 認証後]"; vl; reach
echo "--- supplicant:"; grep -i "EAP-SUCCESS\|EAP-FAILURE\|TLS: \(Certificate\|.*fail\)\|certificate verif\|CTRL-EVENT-EAP-\(PEER\|TLS\)\|SSL_connect\|MSCHAPV2\|openssl.*error\|unsupported" /wpa.log | cut -c1-140 | sort -u | head -8
echo "--- hostapd:"; grep -i "EAP-SUCCESS\|EAP-FAILURE\|MSCHAPV2\|no.*method\|not supported\|SSL.*error\|TLS.*fail\|authenticated" /hostapd.log | cut -c1-140 | sort -u | head -8
