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
eap_reauth_period=${REAUTH:-0}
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
ip netns exec sup wpa_supplicant -dd -i sup0 -D wired -c /wpa.conf >/wpa.log 2>&1 & W=$!
sleep 5; echo "[認証後]"; vl; reach
MAC=$(ip -n sup -br link show sup0 | awk '{print $3}')
case "$SCEN" in
 C) # リンクダウンを監視して、その端末を deauthenticate する（スイッチ側の仕組みの試作）
    ( ip monitor link dev pport | while read -r l; do
        case "$l" in *NO-CARRIER*|*"state DOWN"*) hostapd_cli -i pport deauthenticate $MAC >/dev/null 2>&1; echo "$(date +%T) linkdown→deauth" >> /events.log;; esac
      done ) &
    sleep 1; ip -n sup link set sup0 down ;;
 D) kill $W ;;   # 止めただけ。再認証の周期で検知できるか
esac
for i in $(seq 1 ${N:-6}); do sleep 5; printf "[+%ds] " $((i*5)); vl | tr '\n' ' '; reach; done
echo "=== events"; cat /events.log | grep -v PROPOSED | tail -12
