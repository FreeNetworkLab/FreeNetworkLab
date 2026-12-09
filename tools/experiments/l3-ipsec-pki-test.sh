#!/usr/bin/env bash
# L3 スイッチの証明書認証（crypto key / crypto pki、rsa-sig）の確認（fnl/l3switch:13〜）。
# 使い方: bash tools/experiments/l3-ipsec-pki-test.sh [L3スイッチのイメージ] [PCのイメージ]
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
chk "設定する前は、charon（strongSwan）は動いていない" '! docker exec li-s1 pidof charon >/dev/null'

echo "== 1. ルーテッドポートの設定と、CA（s2）"
base() { # ノード 自分のLAN 自分のWAN 相手のLAN 相手のWAN
sw $1 "ip routing
interface eth1
no switchport
ip address $2.1 255.255.255.0
exit
interface eth2
no switchport
ip address $3 255.255.255.0
exit
ip route $4.0 255.255.255.0 $5"; }
base s1 10.1.0 198.18.1.1 10.2.0 198.18.1.2 >/dev/null; base s2 10.2.0 198.18.1.2 10.1.0 198.18.1.1 >/dev/null
o=$(sw s2 "crypto pki server CA1
issuer-name CN=FNL Lab CA
no shutdown
exit")
chk "crypto pki server を入れても、エラーが出ない" '! echo "$o" | grep -qE "^%|Invalid|Incomplete"'
chk "show crypto pki server に enabled が出る" 'swx s2 "show crypto pki server" | grep -q "Status: enabled"'
chk "CA の HTTP（80 番）が答える" 'wait_for 20 "docker exec li-s1 wget -qO- http://198.18.1.2/ca.pem 2>/dev/null | grep -q BEGIN"'

echo "== 2. 鍵・trustpoint・認証・登録"
for n in s1 s2; do
  o=$(sw $n "crypto key generate rsa label K modulus 2048
crypto pki trustpoint TP
enrollment url http://198.18.1.2
subject-name CN=$n
rsakeypair K
revocation-check none
exit")
  chk "$n：鍵を作り、trustpoint を入れても、エラーが出ない" 'echo "$o" | grep -q "Generating 2048 bit RSA keys" && ! echo "$o" | grep -qE "Invalid|Incomplete|^%"'
  chk "$n：show crypto key mypubkey rsa に鍵が出る" 'swx $n "show crypto key mypubkey rsa" | grep -q "Key name: K"'
  o=$(sw $n "crypto pki authenticate TP")
  chk "$n：authenticate で CA の証明書を受け取る" 'echo "$o" | grep -q "FNL Lab CA"'
  o=$(sw $n "crypto pki enroll TP")
  chk "$n：enroll で証明書が発行される" 'echo "$o" | grep -q "granted"'
  chk "$n：show crypto pki certificates に subject と issuer が出る" 'swx $n "show crypto pki certificates" | grep -q "Subject: CN=$n" && swx $n "show crypto pki certificates" | grep -q "Issuer: CN=FNL Lab CA"'
done

echo "== 3. IKEv1（authentication rsa-sig）のサイト間"
for n in s1 s2; do
  if [ $n = s1 ]; then peer=198.18.1.2; l=10.1.0; r=10.2.0; else peer=198.18.1.1; l=10.2.0; r=10.1.0; fi
  sw $n "access-list 100 permit ip $l.0 0.0.0.255 $r.0 0.0.0.255
crypto isakmp policy 10
encryption aes 256
hash sha256
group 14
authentication rsa-sig
exit
crypto ipsec transform-set TS esp-aes 256 esp-sha256-hmac
exit
crypto map CM 10 ipsec-isakmp
set peer $peer
set transform-set TS
match address 100
exit
interface eth2
crypto map CM" >/dev/null
done
chk "show crypto isakmp policy に Rivest-Shamir-Adleman Signature が出る" 'swx s1 "show crypto isakmp policy" | grep -q "Rivest-Shamir-Adleman Signature"'
chk "H1 から H2 へ ping が通り、鍵交換が終わる（QM_IDLE）" 'wait_for 90 "png; swx s1 \"show crypto isakmp sa\" | grep -q QM_IDLE"'
docker exec li-h1 ping -c4 -W2 10.2.0.10 >/dev/null 2>&1
chk "charon の SA は、証明書の subject（CN=s2）で認証している" 'docker exec li-s1 swanctl --list-sas | grep -q "CN=s2"'
chk "鍵交換に、事前共有鍵（auth = psk）を使っていない" '! docker exec li-s1 grep -q "auth = psk" /etc/swanctl/swanctl.conf'
chk "show crypto ipsec sa に暗号化したパケットが出る" 'swx s1 "show crypto ipsec sa" | grep -qE "#pkts encaps: [1-9]"'

echo "== 4. IKEv2（authentication local / remote rsa-sig）"
for n in s1 s2; do
  if [ $n = s1 ]; then peer=198.18.1.2; else peer=198.18.1.1; fi
  sw $n "crypto ikev2 profile PF
match identity remote address $peer 255.255.255.255
authentication remote rsa-sig
authentication local rsa-sig
pki trustpoint TP
exit
crypto map CM 10 ipsec-isakmp
set ikev2-profile PF
exit" >/dev/null
done
swx s1 "clear crypto sa" >/dev/null; swx s2 "clear crypto sa" >/dev/null
chk "H1 から H2 へ ping が通り、IKEv2 の鍵交換が終わる" 'wait_for 90 "png; docker exec li-s1 swanctl --list-sas | grep -q IKEv2"'

echo "== 5. 保存"
run=$(swx s1 "show running-config")
chk "running-config に trustpoint・鍵・証明書・IKEv2 profile の行が出る" 'echo "$run" | grep -q "^crypto pki trustpoint TP$" && echo "$run" | grep -q "^crypto key rsa K " && echo "$run" | grep -q "^crypto pki certificate TP certificate " && echo "$run" | grep -q " authentication local rsa-sig"'
swx s1 "write memory" >/dev/null; swx s2 "write memory" >/dev/null
chk "write memory のあとの startup-config に、鍵と証明書が入る" 'swx s1 "show startup-config" | grep -q "^crypto key rsa K " && swx s1 "show startup-config" | grep -q "^crypto pki certificate TP ca "'
chk "CA（s2）の startup-config に、CA の鍵・証明書・no shutdown が入る" 'swx s2 "show startup-config" | grep -q "^crypto pki server CA1 key " && swx s2 "show startup-config" | grep -q "^ no shutdown"'

echo "== 結果: OK $PASS / NG $FAIL"
[ "$FAIL" -eq 0 ]
