#!/usr/bin/env bash
# L3 スイッチの IKEv2（crypto ikev2 …）と、IKEv1 の攻撃モード（crypto isakmp peer）の確認（fnl/l3switch:13〜）。
# 使い方: bash tools/experiments/l3-ipsec-ikev2-test.sh [L3スイッチのイメージ] [PCのイメージ]
#   H1(10.1.0.10) ─ S1(eth1 10.1.0.1 / eth2 198.18.1.1) ═ IPsec ═ S2(eth2 198.18.1.2 / eth1 10.2.0.1) ─ H2(10.2.0.10)（eth は no switchport のルーテッドポート）
set -u
SWI="${1:-fnl/l3switch:13}"; PCI="${2:-fnl/pc:3}"
PASS=0; FAIL=0
ok()  { echo "  [OK]   $1"; PASS=$((PASS+1)); }
ng()  { echo "  [NG]   $1"; FAIL=$((FAIL+1)); }
chk() { if eval "$2"; then ok "$1"; else ng "$1"; fi; }
cleanup() { docker rm -f li-s1 li-s2 li-h1 li-h2 >/dev/null 2>&1; }
[ -n "${KEEP:-}" ] || trap cleanup EXIT
docker rm -f li-s1 li-s2 li-h1 li-h2 >/dev/null 2>&1
pid() { docker inspect -f '{{.State.Pid}}' "$1"; }
link() { local a b; a=$(pid "$1"); b=$(pid "$3")
  docker run --rm --privileged --pid=host --net=host --entrypoint sh "$SWI" -c \
    "ip link add t-$a type veth peer name u-$b && ip link set t-$a netns $a && ip link set u-$b netns $b && \
     nsenter -t $a -n ip link set t-$a name $2 && nsenter -t $b -n ip link set u-$b name $4 && \
     nsenter -t $a -n ip link set $2 up && nsenter -t $b -n ip link set $4 up"; }
sw()  { printf 'enable\nconfigure terminal\n%s\nend\n' "$2" | docker exec -i "li-$1" swcli 2>&1 | sed 's/\r//'; }
swx() { printf 'enable\n%s\n' "$2" | docker exec -i "li-$1" swcli 2>&1 | sed 's/\r//'; }
# PC は全ポート DHCP なので、つなぎ直しのあとなどに、付けた固定アドレスが消えることがある。ping の前に付け直す
pcfix() { docker exec li-h1 sh -c 'ip -4 addr show eth1 | grep -q "inet " || { ip addr add 10.1.0.10/24 dev eth1; ip route replace default via 10.1.0.1 dev eth1; }' 2>/dev/null
  docker exec li-h2 sh -c 'ip -4 addr show eth1 | grep -q "inet " || { ip addr add 10.2.0.10/24 dev eth1; ip route replace default via 10.2.0.1 dev eth1; }' 2>/dev/null; }
png() { pcfix; docker exec li-h1 ping -c1 -W2 10.2.0.10 >/dev/null 2>&1; }
wait_for() { local i; for i in $(seq 1 "$1"); do eval "$2" && return 0; sleep 1; done; return 1; }

echo "== ノードを起動"
for n in s1 s2; do docker run -d --name li-$n --cap-add NET_ADMIN --cap-add SYS_ADMIN "$SWI" >/dev/null; done
for n in h1 h2; do docker run -d --init --name li-$n --cap-add NET_ADMIN "$PCI" >/dev/null; done
link li-s1 eth1 li-h1 eth1; link li-s2 eth1 li-h2 eth1; link li-s1 eth2 li-s2 eth2
sleep 6
docker exec li-h1 sh -c 'ip addr add 10.1.0.10/24 dev eth1; ip route replace default via 10.1.0.1 dev eth1'
docker exec li-h2 sh -c 'ip addr add 10.2.0.10/24 dev eth1; ip route replace default via 10.2.0.1 dev eth1'

echo "== IKEv2（crypto ikev2 proposal / policy / keyring / profile、set ikev2-profile）でサイト間"
conf() { # ノード 自分のLAN 自分のWAN 相手のWAN 相手のLAN 相手の名前
sw $1 "ip routing
interface eth1
no switchport
ip address $2.1 255.255.255.0
exit
interface eth2
no switchport
ip address $3 255.255.255.0
exit
ip route $5.0 255.255.255.0 $4
access-list 100 permit ip $2.0 0.0.0.255 $5.0 0.0.0.255
crypto ikev2 proposal P1
encryption aes-cbc-256
integrity sha256
group 14
exit
crypto ikev2 policy POL
proposal P1
exit
crypto ikev2 keyring KR
peer $6
address $4
pre-shared-key V2SECRET
exit
exit
crypto ikev2 profile PF
match identity remote address $4 255.255.255.255
authentication remote pre-share
authentication local pre-share
keyring local KR
exit
crypto isakmp policy 10
encryption aes 256
hash sha256
group 14
exit
crypto isakmp key V1SECRET address $4
crypto ipsec transform-set TS esp-aes 256 esp-sha256-hmac
exit
crypto map CM 10 ipsec-isakmp
set peer $4
set transform-set TS
match address 100
set ikev2-profile PF
exit
interface eth2
crypto map CM"; }
o1=$(conf s1 10.1.0 198.18.1.1 198.18.1.2 10.2.0 R2); o2=$(conf s2 10.2.0 198.18.1.2 198.18.1.1 10.1.0 R1)
chk "コマンドに、エラーが出ない" '! echo "$o1$o2" | grep -qE "^%|Invalid|Incomplete"'
chk "H1 から H2 へ ping が通る（IKEv2 で張る）" 'wait_for 150 "png"'
docker exec li-h1 ping -c4 -W2 10.2.0.10 >/dev/null 2>&1
chk "show crypto ikev2 sa に READY が出る（IKEv1 の show crypto isakmp sa には出ない）" 'swx s1 "show crypto ikev2 sa" | grep -qE "198\.18\.1\.1/[0-9]+ +198\.18\.1\.2/[0-9]+ .* READY" && ! swx s1 "show crypto isakmp sa" | grep -q "198.18.1.2"'
chk "SA は IKEv2、show crypto ipsec sa にパケット数が出る" 'docker exec li-s1 swanctl --list-sas | grep -q "IKEv2" && swx s1 "show crypto ipsec sa" | grep -qE "#pkts encaps: [1-9]"'
run=$(swx s1 "show running-config")
chk "running-config に IKEv2 の各ブロックと set ikev2-profile が出る" 'echo "$run" | grep -q "^crypto ikev2 proposal P1$" && echo "$run" | grep -q "^crypto ikev2 keyring KR$" && echo "$run" | grep -q "^  pre-shared-key V2SECRET$" && echo "$run" | grep -q "^ set ikev2-profile PF$"'

echo "== IKEv1 の攻撃モード"
for n in s1 s2; do
  if [ $n = s1 ]; then P=198.18.1.2; L=198.18.1.1; else P=198.18.1.1; L=198.18.1.2; fi
  sw $n "crypto map CM 10 ipsec-isakmp
no set ikev2-profile
exit
crypto isakmp peer address $P
set aggressive-mode password AGGRPW
set aggressive-mode client-endpoint ipv4-address $L" >/dev/null
done
swx s1 "clear crypto sa" >/dev/null; swx s2 "clear crypto sa" >/dev/null
chk "swanctl.conf が aggressive = yes になり、charon が許可の設定つきで動く" 'wait_for 90 "docker exec li-s1 grep -q \"aggressive = yes\" /etc/swanctl/swanctl.conf && docker exec li-s1 test -f /etc/strongswan.d/fnl-aggressive.conf && docker exec li-s1 pidof charon >/dev/null"'
chk "H1 から H2 へ ping が通る（攻撃モードで張る）" 'wait_for 120 "png"'
docker exec li-h1 ping -c4 -W2 10.2.0.10 >/dev/null 2>&1
chk "show crypto isakmp sa に QM_IDLE が出る（IKEv1）" 'swx s1 "show crypto isakmp sa" | grep -q "QM_IDLE" && docker exec li-s1 swanctl --list-sas | grep -q "IKEv1"'
chk "running-config に crypto isakmp peer の行が出る" 'swx s1 "show running-config" | grep -q "^crypto isakmp peer address 198.18.1.2$" && swx s1 "show running-config" | grep -q "^ set aggressive-mode password AGGRPW$"'

echo "== 結果: OK $PASS / NG $FAIL"
[ "$FAIL" -eq 0 ]
