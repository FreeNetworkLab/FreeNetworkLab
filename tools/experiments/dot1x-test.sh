set -u
apk add --no-cache hostapd wpa_supplicant >/dev/null 2>&1
ip netns add sup; ip netns add h2
ip link add br0 type bridge vlan_filtering 1 stp_state 0; ip link set br0 up
ip link add sup0 type veth peer name pport; ip link set sup0 netns sup
ip link add h20 type veth peer name hport; ip link set h20 netns h2
for d in pport hport; do ip link set $d master br0; ip link set $d up; bridge vlan del dev $d vid 1; done
# pport: 認証前は VLAN 999（どこにもつながらない）。hport: 本来の VLAN 10
bridge vlan add dev pport vid 999 pvid untagged
bridge vlan add dev hport vid 10 pvid untagged
ip -n sup link set sup0 up; ip -n sup addr add 10.0.0.1/24 dev sup0
ip -n h2 link set h20 up;  ip -n h2 addr add 10.0.0.2/24 dev h20
# EAPOL（01:80:c2:00:00:03）はブリッジが転送しない（リンクローカル）ことの確認用に、group_fwd_mask は触らない
cat > /hostapd.conf <<C
interface=pport
driver=wired
logger_stdout=-1
logger_stdout_level=2
ieee8021x=1
eap_reauth_period=0
eap_server=1
eap_user_file=/eap_user
ctrl_interface=/var/run/hostapd
C
printf '"alice"  MD5  "secret123"\n' > /eap_user
cat > /hook.sh <<'C'
#!/bin/sh
# $1=ifname $2=event $3=MAC
case "$2" in
  AP-STA-CONNECTED) bridge vlan del dev pport vid 999; bridge vlan add dev pport vid 10 pvid untagged; echo "[hook] 認証成功 $3 → ポートを VLAN 10 へ" ;;
  AP-STA-DISCONNECTED) bridge vlan del dev pport vid 10; bridge vlan add dev pport vid 999 pvid untagged; echo "[hook] 切断 $3 → VLAN 999 へ" ;;
esac
C
chmod +x /hook.sh
hostapd -B -P /h.pid -f /hostapd.log /hostapd.conf >/dev/null 2>&1 ; sleep 1
hostapd_cli -i pport -a /hook.sh -B -P /cli.pid >/tmp/cli.out 2>&1
echo "--- 認証前：supplicant(10.0.0.1) → h2(10.0.0.2) は届かないはず"
ip netns exec sup ping -c 2 -W 1 10.0.0.2 2>&1 | tail -2
mk() { cat > /wpa.conf <<C
ap_scan=0
network={
  key_mgmt=IEEE8021X
  eap=MD5
  identity="alice"
  password="$1"
  eapol_flags=0
}
C
}
echo "--- 誤ったパスワードで認証"
mk wrong; ip netns exec sup wpa_supplicant -dd -i sup0 -D wired -c /wpa.conf >/wpa.log 2>&1 & echo $! > /w.pid; sleep 5
grep -ci "authenticated\|CTRL-EVENT-EAP-SUCCESS" /wpa.log | sed 's/^/EAP成功の記録: /'
ip netns exec sup ping -c 2 -W 1 10.0.0.2 2>&1 | tail -1
kill $(cat /w.pid) 2>/dev/null; sleep 2; : > /wpa.log
echo "--- 正しいパスワードで認証"
mk secret123; ip netns exec sup wpa_supplicant -dd -i sup0 -D wired -c /wpa.conf >/wpa.log 2>&1 & echo $! > /w.pid; sleep 5
grep -i "EAP-SUCCESS\|authenticated" /wpa.log | tail -2
grep -i "authenticated\|AP-STA\|IEEE 802.1X" /hostapd.log | tail -4
bridge vlan show dev pport
ip netns exec sup ping -c 2 -W 1 10.0.0.2 2>&1 | tail -2
echo "--- 切断（supplicant 停止）→ 再び届かないはず"
kill $(cat /w.pid); sleep 3
bridge vlan show dev pport | tail -2
ip netns exec sup ping -c 2 -W 1 10.0.0.2 2>&1 | tail -1
