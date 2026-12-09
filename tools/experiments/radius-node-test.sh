#!/usr/bin/env bash
# RADIUS ノード（fnl/radius）の確認：rdcli で設定 → スイッチ役の hostapd が問い合わせ → PC 役の wpa_supplicant が PEAP で認証。
# 設定の保存（write memory）と、コンテナを作り直しても設定・CA が残ることも確かめる。
# 使い方: bash tools/experiments/radius-node-test.sh [RADIUSのイメージ] [スイッチのイメージ] [PCのイメージ]
set -u
RDI="${1:-fnl/radius:2}"; SWI="${2:-fnl/l2switch:16}"; PCI="${3:-fnl/pc:1}"
PASS=0; FAIL=0
ok()  { echo "  [OK]   $1"; PASS=$((PASS+1)); }
ng()  { echo "  [NG]   $1"; FAIL=$((FAIL+1)); }
chk() { if eval "$2"; then ok "$1"; else ng "$1"; fi; }
W=$(mktemp -d); chmod 750 "$W"  # ホスト側の実際の作り方（所有者だけ）。radiusd（radius ユーザー）が辿れるかも確かめる
# コンテナの root が作ったファイルは、自分では消せないので、コンテナで消す
cleanup() { docker rm -f rn-rad rn-sw rn-pc >/dev/null 2>&1; docker run --rm -v "$W:/w" alpine:3.22 sh -c 'rm -rf /w/* /w/.[!.]*' >/dev/null 2>&1; rmdir "$W" 2>/dev/null; }
[ -n "${KEEP:-}" ] || trap cleanup EXIT
docker rm -f rn-rad rn-sw rn-pc >/dev/null 2>&1
# PEM の取り出し（パイプで流すと、プロンプトが行頭や行末に混ざるので、-----BEGIN … -----END の部分だけにする）
pem() { sed 's/^.*\(-----BEGIN\)/\1/; s/\(-----END [A-Z ]*-----\).*/\1/' | sed -n '/-----BEGIN/,/-----END/p'; }
rd() { printf 'enable\n%s\n' "$1" | docker exec -i rn-rad rdcli 2>&1 | sed 's/\r//'; }
startrad() { docker rm -f rn-rad >/dev/null 2>&1; docker run -d --name rn-rad --init --cap-add NET_ADMIN -v "$W:/etc/fnl-radius" "$RDI" >/dev/null; }
wait_ready() { for i in $(seq 1 40); do docker exec rn-rad sh -c 'pgrep radiusd >/dev/null && [ -f /etc/raddb/certs/ca.pem ]' 2>/dev/null && return 0; sleep 1; done; return 1; }

echo "== RADIUS ノードを起動して、rdcli で設定"
startrad; chk "起動して、FreeRADIUS が動く" 'wait_ready'
RIP=$(docker inspect rn-rad --format '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}')
docker run -d --name rn-sw --cap-add NET_ADMIN "$SWI" >/dev/null
docker run -d --init --name rn-pc --cap-add NET_ADMIN --network none "$PCI" sleep 3600 >/dev/null
SIP=$(docker inspect rn-sw --format '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}')
rd "configure terminal
username alice password secret123
client $SIP key testing123
end
write memory" >/dev/null
chk "show radius clients に、スイッチが出る" 'rd "show radius clients" | grep -q "$SIP"'
chk "show running-config に、ユーザーが出る" 'rd "show running-config" | grep -q "username alice password secret123"'
sleep 3

echo "== スイッチ役（hostapd）と PC 役を veth で直結して、PEAP"
a=$(docker inspect -f '{{.State.Pid}}' rn-sw); b=$(docker inspect -f '{{.State.Pid}}' rn-pc)
docker run --rm --privileged --pid=host --net=host --entrypoint sh "$SWI" -c \
  "ip link add t-$a type veth peer name u-$b && ip link set t-$a netns $a && ip link set u-$b netns $b && \
   nsenter -t $a -n ip link set t-$a name eth1 && nsenter -t $b -n ip link set u-$b name eth1 && \
   nsenter -t $a -n ip link set eth1 up && nsenter -t $b -n ip link set eth1 up"
docker exec rn-sw sh -c "pkill swcli; mkdir -p /tmp/h; printf 'interface=eth1\ndriver=wired\nieee8021x=1\neap_server=0\nauth_server_addr=$RIP\nauth_server_port=1812\nauth_server_shared_secret=testing123\nctrl_interface=/tmp/h/ctrl\n' > /tmp/h/h.conf; hostapd -B /tmp/h/h.conf >/dev/null"
rd "show radius ca" | pem | docker exec -i rn-pc sh -c 'cat > /etc/ca.pem'
sup() { docker exec rn-pc sh -c "pkill wpa_supplicant 2>/dev/null; sleep 1; printf 'ctrl_interface=/var/run/wpa_supplicant\nap_scan=0\nnetwork={\n key_mgmt=IEEE8021X\n eap=PEAP\n identity=\"$1\"\n password=\"$2\"\n phase1=\"peapver=0\"\n phase2=\"auth=MSCHAPV2\"\n ca_cert=\"/etc/ca.pem\"\n eapol_flags=0\n}\n' > /etc/wpa.conf; wpa_supplicant -B -i eth1 -D wired -c /etc/wpa.conf >/dev/null; for i in \$(seq 1 30); do wpa_cli -i eth1 status 2>/dev/null | grep -q suppPortStatus=Authorized && break; sleep 1; done; sleep 1; wpa_cli -i eth1 status | grep suppPortStatus"; }
chk "正しいユーザー・パスワードで、認証が通る" 'sup alice secret123 | grep -q Authorized'
chk "hostapd が、ユーザー名 alice を取れる" 'docker exec rn-sw sh -c "hostapd_cli -p /tmp/h/ctrl -i eth1 sta \$(hostapd_cli -p /tmp/h/ctrl -i eth1 all_sta | head -1)" | grep -q "UserName=alice"'
chk "パスワードが違うと、拒否される" 'sup alice wrong | grep -q Unauthorized'
chk "存在しないユーザーは、拒否される" 'sup nobody x | grep -q Unauthorized'
chk "test aaa：正しいパスワードは、成功と出る" 'rd "test aaa group radius alice secret123 new-code" | grep -q "successfully authenticated"'
chk "test aaa：違うパスワードは、拒否と出る" 'rd "test aaa user alice password wrong" | grep -q "rejected by server"'
chk "test aaa：存在しないユーザーは、未定義と拒否が出る" 'rd "test aaa user nobody password x" | grep -q "is not defined"'
chk "show radius log に、成功と失敗が残る" 'rd "show radius log" | grep -q "Login OK" && rd "show radius log" | grep -q "Login incorrect"'

echo "== ユーザーの追加（反映）と、作り直し（設定・CA が残る）"
rd "configure terminal
username carol password c4rolpw
end" >/dev/null; sleep 3
chk "追加したユーザー carol でも、認証が通る（再起動なしで反映）" 'sup carol c4rolpw | grep -q Authorized'
rd "write memory" >/dev/null
CA1=$(rd "show radius ca" | pem | md5sum)
startrad; wait_ready; sleep 3
chk "作り直しても、startup-config が戻る（ユーザー）" 'rd "show running-config" | grep -q "username carol"'
chk "作り直しても、CA が同じ" '[ "$(rd "show radius ca" | pem | md5sum)" = "$CA1" ]'
echo "== 結果: OK $PASS / NG $FAIL"
[ "$FAIL" = 0 ]
