#!/usr/bin/env bash
# 802.1X の通し確認（本物のスイッチ・PC・サーバーのコンテナで、認証から切断まで）。
# 使い方: bash tools/experiments/dot1x-e2e.sh [スイッチのイメージ] [PCのイメージ]   （docker が使えること。数分かかる）
#   PC ──(eth1)─ SW ─(eth2)── H（認証後に届く）        SW の eth3 ── G（guest VLAN 999 の相手）。リンクは veth で直結（実際のラボと同じ）
set -u
SWI="${1:-fnl/l2switch:16}"; PCI="${2:-fnl/pc:1}"
PASS=0; FAIL=0
ok()  { echo "  [OK]   $1"; PASS=$((PASS+1)); }
ng()  { echo "  [NG]   $1"; FAIL=$((FAIL+1)); }
chk() { if eval "$2"; then ok "$1"; else ng "$1"; fi; }
cleanup() { docker rm -f e2e-sw e2e-pc e2e-h e2e-g >/dev/null 2>&1; }
[ -n "${KEEP:-}" ] || trap cleanup EXIT   # KEEP=1：終わっても、試験用のコンテナを残す（調べるとき）
cleanup
# 実際のラボ（containerlab）と同じく、コンテナ同士を veth で直結する。Docker のネットワーク（間に Linux のブリッジが入る）は使わない：
# ブリッジは、802.1X の EAPOL（宛先 01:80:c2:00:00:03）を転送しない
docker run -d --name e2e-sw --cap-add NET_ADMIN "$SWI" >/dev/null
for c in e2e-pc e2e-h e2e-g; do
  img=alpine:3.22; [ $c = e2e-pc ] && img="$PCI"
  docker run -d --init --name $c --cap-add NET_ADMIN --network none $img sleep 3600 >/dev/null
done
pid() { docker inspect -f '{{.State.Pid}}' "$1"; }
link() { # $1,$2=片方（コンテナ, ポート名） $3,$4=もう片方
  local a b; a=$(pid "$1"); b=$(pid "$3")
  docker run --rm --privileged --pid=host --net=host --entrypoint sh "$SWI" -c \
    "ip link add t-$a type veth peer name u-$b && ip link set t-$a netns $a && ip link set u-$b netns $b && \
     nsenter -t $a -n ip link set t-$a name $2 && nsenter -t $b -n ip link set u-$b name $4 && \
     nsenter -t $a -n ip link set $2 up && nsenter -t $b -n ip link set $4 up"
}
link e2e-sw eth1 e2e-pc eth1      # SW の eth1 ── PC
link e2e-sw eth2 e2e-h eth1       # SW の eth2 ── H
link e2e-sw eth3 e2e-g eth1       # SW の eth3 ── G
ipset() { docker exec "$1" sh -c "ip addr add $2/24 dev eth1"; }
ipset e2e-pc 10.0.0.1; ipset e2e-h 10.0.0.2; ipset e2e-g 10.0.9.2
docker exec e2e-pc ip addr add 10.0.9.1/24 dev eth1     # guest VLAN の相手と話すためのアドレス
sw() { printf 'enable\nconfigure terminal\n%s\nend\n' "$1" | docker exec -i e2e-sw swcli >/dev/null 2>&1; }
show() { printf 'enable\n%s\n' "$1" | docker exec -i e2e-sw swcli 2>&1 | sed 's/\r//'; }
# PEM の取り出し（パイプで流すと、プロンプトが行の頭や末尾に混ざるので、-----BEGIN … -----END の部分だけにする）
pem() { sed 's/^.*\(-----BEGIN\)/\1/; s/\(-----END [A-Z ]*-----\).*/\1/' | sed -n '/-----BEGIN/,/-----END/p'; }
pingok() { docker exec "$1" ping -c 1 -W 2 "$2" >/dev/null 2>&1; }
# 認証を待つ。25秒で通らなければ、supplicant を同じ設定で起動し直して、もう一度待つ（最初の EAPOL-Start・TLS の最初の通信が落ちることが、たまにある。
# 落ちると supplicant は 30 秒（startPeriod）待つので、起動し直す方が早い。再試行したら、その回数を出す）
RETRIES=0
wait_auth() {
  wait_for 25 "$1" && return 0
  RETRIES=$((RETRIES+1)); echo "  （再試行：supplicant を起動し直します）"
  docker exec e2e-pc sh -c 'pkill wpa_supplicant 2>/dev/null; sleep 1; wpa_supplicant -B -i eth1 -D wired -c /etc/wpa.conf >/dev/null 2>&1'
  wait_for 25 "$1"
}
wait_for() { local i; for i in $(seq 1 "$1"); do eval "$2" && return 0; sleep 1; done; return 1; }
sup() { # $1=設定ファイルの中身  → PC で wpa_supplicant を起動
  docker exec e2e-pc sh -c "pkill wpa_supplicant 2>/dev/null; printf '%s' '$1' > /etc/wpa.conf; wpa_supplicant -B -i eth1 -D wired -c /etc/wpa.conf >/dev/null 2>&1; sleep 1"; }
peap() { printf 'ctrl_interface=/var/run/wpa_supplicant\nap_scan=0\nnetwork={\n key_mgmt=IEEE8021X\n eap=PEAP\n identity="alice"\n password="%s"\n phase1="peapver=0"\n phase2="auth=MSCHAPV2"\n ca_cert="/etc/ca.pem"\n eapol_flags=0\n}\n' "$1"; }

echo "== 準備：スイッチの設定（eth1=認証するポート VLAN10、eth2=H の VLAN10、eth3=guest の VLAN 999）"
sleep 4
sw "vlan 10
vlan 999
interface eth1
switchport access vlan 10
spanning-tree portfast
dot1x port-control auto
dot1x guest-vlan 999
interface eth2
switchport access vlan 10
interface eth3
switchport access vlan 999
dot1x user alice password secret123
dot1x system-auth-control"
sleep 3
show "show dot1x all" | grep -E "Sysauthcontrol|PortControl|Port Status|GuestVlan" | sed 's/^/    /'

[ -n "${PREP_ONLY:-}" ] && { echo "準備だけ（PREP_ONLY）"; exit 0; }
echo "== 1. 認証前：guest VLAN の相手 G には届く。認証後の相手 H には届かない"
chk "認証前に G（guest VLAN 999）へ ping できる（最初の証明書の作成に、数秒かかる）" "wait_for 40 'pingok e2e-pc 10.0.9.2'"
chk "認証前に H（VLAN 10）へ ping できない" "! pingok e2e-pc 10.0.0.2"

echo "== 2. CA 証明書を PC に置く（show dot1x ca の出力）"
show "show dot1x ca" | pem > /tmp/e2e-ca.pem
chk "CA 証明書を取り出せた" "grep -q 'BEGIN CERTIFICATE' /tmp/e2e-ca.pem"
docker cp /tmp/e2e-ca.pem e2e-pc:/etc/ca.pem

echo "== 3. PEAP：誤ったパスワード"
sup "$(peap wrongpass)"
sleep 8
chk "誤ったパスワードでは、H に届かない" "! pingok e2e-pc 10.0.0.2"
chk "ログに失敗が残る（%DOT1X-5-FAIL）" "show 'show logging' | grep -q 'DOT1X-5-FAIL'"

echo "== 4. PEAP：正しいパスワード"
sup "$(peap secret123)"
# 45秒：supplicant は、最初の EAPOL-Start が落ちると、30秒（startPeriod）待ってからやり直す
chk "認証に成功して、H に届く" "wait_auth 'pingok e2e-pc 10.0.0.2'"
chk "認証後は、guest VLAN の G に届かない" "! pingok e2e-pc 10.0.9.2"
chk "show dot1x が AUTHORIZED と端末の MAC を出す" "show 'show dot1x interface eth1' | grep -q 'Port Status               = AUTHORIZED' && show 'show dot1x interface eth1' | grep -q 'Supplicant MAC'"
chk "ログに成功が残る（%DOT1X-5-SUCCESS）" "show 'show logging' | grep -q 'DOT1X-5-SUCCESS'"

echo "== 5. 切断：リンクダウン（ケーブルを抜く）"
docker exec e2e-pc ip link set eth1 down
chk "リンクが落ちて、15秒以内に UNAUTHORIZED に戻る" "wait_for 15 'show \"show dot1x interface eth1\" | grep -q \"Port Status               = UNAUTHORIZED\"'"
docker exec e2e-pc ip link set eth1 up
docker exec e2e-pc pkill wpa_supplicant 2>/dev/null
sleep 5   # 切断の直後に新しい supplicant を起動すると、hostapd の片付けと重なって最初の EAPOL-Start が落ち、30 秒（startPeriod）待たされる

echo "== 6. 切断：ログオフ（supplicant を正常に終了）"
sup "$(peap secret123)"
chk "再び認証できる" "wait_auth 'pingok e2e-pc 10.0.0.2'"
docker exec e2e-pc sh -c 'wpa_cli -i eth1 logoff >/dev/null 2>&1; true'
chk "ログオフで、10秒以内に届かなくなる" "wait_for 10 '! pingok e2e-pc 10.0.0.2'"

echo "== 7. EAP-TLS（クライアント証明書）"
printf 'enable\ndot1x client-cert alice\n' | docker exec -i e2e-sw swcli 2>&1 | sed 's/\r//' > /tmp/e2e-cert.txt
sed -n '/--- client.pem ---/,/--- client.key/p' /tmp/e2e-cert.txt | pem > /tmp/e2e-client.pem
sed -n '/--- client.key/,$p' /tmp/e2e-cert.txt | pem > /tmp/e2e-client.key
chk "クライアント証明書と鍵を作れた" "grep -q 'BEGIN CERTIFICATE' /tmp/e2e-client.pem && grep -q 'PRIVATE KEY' /tmp/e2e-client.key"
docker cp /tmp/e2e-client.pem e2e-pc:/etc/client.pem; docker cp /tmp/e2e-client.key e2e-pc:/etc/client.key
sup "$(printf 'ctrl_interface=/var/run/wpa_supplicant\nap_scan=0\nnetwork={\n key_mgmt=IEEE8021X\n eap=TLS\n identity="alice"\n ca_cert="/etc/ca.pem"\n client_cert="/etc/client.pem"\n private_key="/etc/client.key"\n eapol_flags=0\n}\n')"
chk "EAP-TLS で認証できて、H に届く" "wait_auth 'pingok e2e-pc 10.0.0.2'"
docker exec e2e-pc pkill wpa_supplicant 2>/dev/null

echo "== 8. 応答なし（電源断）：再認証の周期（10秒）で検知する"
sw "interface eth1
dot1x reauthentication
dot1x timeout reauth-period 10"
sup "$(peap secret123)"
chk "認証できる" "wait_auth 'pingok e2e-pc 10.0.0.2'"
docker exec e2e-pc pkill -9 wpa_supplicant 2>/dev/null     # 何も送らずに止める
chk "応答がなくなり、150秒以内に届かなくなる" "wait_for 150 '! pingok e2e-pc 10.0.0.2'"

echo "== 9. 設定を戻すと、802.1X が止まる（全体を無効に）"
sw "no dot1x system-auth-control"
chk "全体を無効にしたら、認証なしで H に届く（ポートの設定は効かない）" "wait_for 20 'pingok e2e-pc 10.0.0.2'"

echo; echo "（再試行：$RETRIES 回）"
echo "結果：OK $PASS 件、NG $FAIL 件"; [ "$FAIL" = 0 ]
