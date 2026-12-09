#!/usr/bin/env bash
# 802.1X を RADIUS ノードで認証する通し確認（本物のスイッチ・RADIUS ノード・PC・サーバーのコンテナ。リンクは実際のラボと同じ veth の直結）。
# 使い方: bash tools/experiments/dot1x-radius-e2e.sh [スイッチのイメージ] [RADIUSのイメージ] [PCのイメージ]   （数分かかる）
#   PC ─(eth1)─ SW ─(eth2)── H            ← 認証後に届く相手
#               SW ─(eth3)── RAD(eth1)    ← RADIUS ノード。SW の SVI（vlan 10）から、RADIUS に問い合わせる
set -u
SWI="${1:-fnl/l2switch:16}"; RDI="${2:-fnl/radius:2}"; PCI="${3:-fnl/pc:1}"
PASS=0; FAIL=0
ok()  { echo "  [OK]   $1"; PASS=$((PASS+1)); }
ng()  { echo "  [NG]   $1"; FAIL=$((FAIL+1)); }
chk() { if eval "$2"; then ok "$1"; else ng "$1"; fi; }
N="re-sw re-pc re-h re-rad"
cleanup() { docker rm -f $N >/dev/null 2>&1; }
[ -n "${KEEP:-}" ] || trap cleanup EXIT
cleanup
docker run -d --name re-sw --cap-add NET_ADMIN "$SWI" >/dev/null
docker run -d --init --name re-rad --cap-add NET_ADMIN --network none "$RDI" >/dev/null
for c in re-pc re-h; do
  img=alpine:3.22; [ $c = re-pc ] && img="$PCI"
  docker run -d --init --name $c --cap-add NET_ADMIN --network none $img sleep 3600 >/dev/null
done
pid() { docker inspect -f '{{.State.Pid}}' "$1"; }
link() { local a b; a=$(pid "$1"); b=$(pid "$3")
  docker run --rm --privileged --pid=host --net=host --entrypoint sh "$SWI" -c \
    "ip link add t-$a type veth peer name u-$b && ip link set t-$a netns $a && ip link set u-$b netns $b && \
     nsenter -t $a -n ip link set t-$a name $2 && nsenter -t $b -n ip link set u-$b name $4 && \
     nsenter -t $a -n ip link set $2 up && nsenter -t $b -n ip link set $4 up"; }
link re-sw eth1 re-pc eth1; link re-sw eth2 re-h eth1; link re-sw eth3 re-rad eth1
docker exec re-pc ip addr add 10.0.0.1/24 dev eth1
docker exec re-h ip addr add 10.0.0.2/24 dev eth1
sw()  { printf 'enable\nconfigure terminal\n%s\nend\n' "$1" | docker exec -i re-sw swcli >/dev/null 2>&1; }
show() { printf 'enable\n%s\n' "$1" | docker exec -i re-sw swcli 2>&1 | sed 's/\r//'; }
rd()  { printf 'enable\n%s\n' "$1" | docker exec -i re-rad rdcli 2>&1 | sed 's/\r//'; }
pem() { sed 's/^.*\(-----BEGIN\)/\1/; s/\(-----END [A-Z ]*-----\).*/\1/' | sed -n '/-----BEGIN/,/-----END/p'; }
wait_for() { local i; for i in $(seq 1 "$1"); do eval "$2" && return 0; sleep 1; done; return 1; }
pingok() { docker exec "$1" ping -c 1 -W 2 "$2" >/dev/null 2>&1; }
status() { show "show dot1x interface eth1" | grep 'Port Status' | awk '{print $NF}'; }
sup() { # $1=ユーザー $2=パスワード
  docker exec re-pc sh -c "pkill wpa_supplicant 2>/dev/null; sleep 1; printf 'ctrl_interface=/var/run/wpa_supplicant\nap_scan=0\nnetwork={\n key_mgmt=IEEE8021X\n eap=PEAP\n identity=\"$1\"\n password=\"$2\"\n phase1=\"peapver=0\"\n phase2=\"auth=MSCHAPV2\"\n ca_cert=\"/etc/ca.pem\"\n eapol_flags=0\n}\n' > /etc/wpa.conf; wpa_supplicant -B -i eth1 -D wired -c /etc/wpa.conf >/dev/null"; }

echo "== 準備：RADIUS ノードの設定（IP 10.0.0.10、クライアント＝スイッチの SVI 10.0.0.1）"
wait_for 60 'docker exec re-rad sh -c "pgrep radiusd >/dev/null && [ -f /etc/raddb/certs/ca.pem ]"' || ng "RADIUS ノードが起動しない"
rd "configure terminal
interface eth1
ip address 10.0.0.10/24
exit
username alice password secret123
client 10.0.0.1 key testing123
end" >/dev/null
sleep 4
echo "== 準備：スイッチの設定（SVI、RADIUS サーバー、aaa）"
sleep 3
sw "vlan 10
vlan 999
interface vlan 10
ip address 10.0.0.1 255.255.255.0
no shutdown
interface eth1
switchport access vlan 10
spanning-tree portfast
dot1x port-control auto
dot1x guest-vlan 999
interface eth2
switchport access vlan 10
spanning-tree portfast
interface eth3
switchport access vlan 10
spanning-tree portfast
radius server RAD1
address ipv4 10.0.0.10 auth-port 1812 acct-port 1813
key testing123
exit
aaa authentication dot1x default group radius
dot1x system-auth-control"
rd "show radius ca" | pem | docker exec -i re-pc sh -c 'cat > /etc/ca.pem'
chk "スイッチから RADIUS ノードに届く（SVI 経由）" 'wait_for 20 "show \"ping 10.0.0.10\" | grep -q \"Success rate is [1-9]\""'
chk "show dot1x all が、認証方式を RADIUS と表示する" 'show "show dot1x all" | grep -q "RADIUS (RAD1 10.0.0.10:1812)"'

[ -n "${PREP_ONLY:-}" ] && { echo "準備だけで止めました（PREP_ONLY=1）。コンテナ：$N"; trap - EXIT; exit 0; }
echo "== 認証前"
chk "認証前は UNAUTHORIZED" '[ "$(status)" = UNAUTHORIZED ]'
chk "認証前は、PC から H に届かない" '! pingok re-pc 10.0.0.2'

echo "== PEAP（RADIUS の台帳のユーザー alice）"
sup alice secret123
chk "認証が通り、AUTHORIZED になる" 'wait_for 40 "[ \"\$(status)\" = AUTHORIZED ]"'
chk "認証後は、PC から H に届く" 'wait_for 15 "pingok re-pc 10.0.0.2"'
chk "show dot1x に、認証したユーザー名 alice が出る" 'show "show dot1x interface eth1" | grep -q "User *= alice"'
chk "RADIUS 側のログに、alice の Login OK が残る" 'rd "show radius log" | grep -q "Login OK: \[alice\]"'
chk "ログ %DOT1X-5-SUCCESS が出る" 'show "show logging" | grep -q "DOT1X-5-SUCCESS"'

echo "== ログオフ・パスワードの誤り"
docker exec re-pc wpa_cli -i eth1 logoff >/dev/null
chk "ログオフで UNAUTHORIZED に戻る" 'wait_for 15 "[ \"\$(status)\" = UNAUTHORIZED ]"'
sleep 4   # ログオフの直後に新しい supplicant を起動すると、hostapd の片付けと重なって最初の EAPOL-Start が落ち、30 秒待たされる
sup alice wrongpass
chk "パスワードが違うと、UNAUTHORIZED のまま" 'sleep 10; [ "$(status)" = UNAUTHORIZED ]'
chk "RADIUS 側のログに、Login incorrect が残る" 'wait_for 10 "rd \"show radius log\" | grep -q \"Login incorrect\""'
chk "show dot1x interface に、失敗の理由（RADIUS が拒否）が出る" 'wait_for 25 "show \"show dot1x interface eth1\" | grep -q \"Last failure .*Rejected by the RADIUS server\""'
chk "ログ %DOT1X-5-FAIL が出る（RADIUS のとき）" 'wait_for 20 "show \"show logging\" | grep -q DOT1X-5-FAIL"'

echo "== RADIUS に、後からユーザーを足す（スイッチの設定は変えない）"
rd "configure terminal
username carol password c4rolpw
end" >/dev/null
sleep 3
sup carol c4rolpw
chk "carol で認証が通る" 'wait_for 40 "[ \"\$(status)\" = AUTHORIZED ]"'
chk "ユーザー名 carol が出る" 'show "show dot1x interface eth1" | grep -q "User *= carol"'

echo "== RADIUS ノードが止まったとき・戻ったとき"
docker exec re-pc wpa_cli -i eth1 logoff >/dev/null; sleep 2
docker stop re-rad >/dev/null
sup alice secret123
chk "RADIUS が止まっていると、認証できない（UNAUTHORIZED のまま）" 'sleep 15; [ "$(status)" = UNAUTHORIZED ]'
chk "RADIUS が止まっていると、理由に「応答が無い」が出る" 'wait_for 20 "show \"show dot1x interface eth1\" | grep -q \"Last failure .*No response from the RADIUS server\""'
docker start re-rad >/dev/null
# 起動し直すとネットワークの設定が消えるので、veth をつなぎ直す代わりに、止めずに「クライアントの再設定」で確かめる方が確実。ここでは起動し直した後の認証は対象外

echo "== 台帳に戻す"
sw "no aaa authentication dot1x default
dot1x user local1 password localpw"
chk "show dot1x が LOCAL に戻る" 'show "show dot1x all" | grep -q "LOCAL (dot1x user)"'
chk "running-config から aaa authentication が消え、radius server は残る" '! show "show running-config" | grep -q "aaa authentication" && show "show running-config" | grep -q "radius server RAD1"'
echo "== 結果: OK $PASS / NG $FAIL"
[ "$FAIL" = 0 ]
