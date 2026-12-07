set -u
apk add --no-cache hostapd wpa_supplicant >/dev/null 2>&1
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
eap_reauth_period=0
eap_server=1
eap_user_file=/eap_user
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
hostapd -dd /hostapd.conf >/hostapd.log 2>&1 &
sleep 1
hostapd_cli -i pport -a /hook.sh >/dev/null 2>&1 &
vl() { bridge vlan show dev pport | tail -1 | awk '{print "ポートのVLAN: "$2}'; }
reach() { ip netns exec sup ping -c 1 -W 1 10.0.0.2 >/dev/null 2>&1 && echo "  通信: できる" || echo "  通信: できない"; }
start() { ip netns exec sup wpa_supplicant -dd -i sup0 -D wired -c /wpa.conf >/wpa.log 2>&1 & W=$!; sleep 5; }
cycle() { # 引数：名前、切断の操作
  echo "=== $1"; start; vl; reach
  eval "$2"; sleep 4
  echo "  [切断後]"; vl; reach
  kill $W 2>/dev/null; wait $W 2>/dev/null
  ip -n sup link set sup0 up 2>/dev/null; sleep 2
  # 次の試験のために、未認証に戻す
  bridge vlan del dev pport vid 10 2>/dev/null; bridge vlan add dev pport vid 999 pvid untagged 2>/dev/null
}
: > /events.log
cycle "A: wpa_cli logoff（supplicant が EAPOL-Logoff を送る）" "ip netns exec sup wpa_cli -p /var/run/wpa -i sup0 logoff >/dev/null"
cycle "B: supplicant を止める（kill）" 'kill $W'
cycle "C: ケーブルを抜く（supplicant 側のリンクダウン）" "ip -n sup link set sup0 down"
echo "=== hostapd のイベント"; cat /events.log
echo "=== hostapd のログ（802.1X・STA 関連）"; grep -i "IEEE 802.1X\|logoff\|STA\b\|authenticated\|link\|DISCONNECT" /hostapd.log | tail -25 | cut -c1-150
