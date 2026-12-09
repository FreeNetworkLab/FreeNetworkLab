#!/usr/bin/env bash
# ルーター（FRR）のトンネル（interface Tunnel の GRE・GRE over IPsec〔tunnel protection〕・VTI〔tunnel mode ipsec ipv4〕）の上の OSPF・BGP の確認。
# 使い方: bash tools/experiments/router-ipsec-tunnel-test.sh [ルーターのイメージ] [PCのイメージ]
#   H1(10.1.0.10) ─ R1(10.1.0.1 / eth2 198.18.1.1) ═ IPsec ═ R2(eth2 198.18.1.2 / 10.2.0.1) ─ H2(10.2.0.10)
set -u
RI="${1:-fnl/frr:6}"; PCI="${2:-fnl/pc:3}"
PASS=0; FAIL=0
ok()  { echo "  [OK]   $1"; PASS=$((PASS+1)); }
ng()  { echo "  [NG]   $1"; FAIL=$((FAIL+1)); }
chk() { if eval "$2"; then ok "$1"; else ng "$1"; fi; }
DIR=$(mktemp -d); chmod 755 "$DIR"
cleanup() { docker rm -f ip-r1 ip-r2 ip-h1 ip-h2 >/dev/null 2>&1; rm -rf "$DIR"; }
[ -n "${KEEP:-}" ] || trap cleanup EXIT
docker rm -f ip-r1 ip-r2 ip-h1 ip-h2 >/dev/null 2>&1
pid() { docker inspect -f '{{.State.Pid}}' "$1"; }
link() { local a b; a=$(pid "$1"); b=$(pid "$3")
  docker run --rm --privileged --pid=host --net=host --entrypoint sh "$RI" -c \
    "ip link add t-$a type veth peer name u-$b && ip link set t-$a netns $a && ip link set u-$b netns $b && \
     nsenter -t $a -n ip link set t-$a name $2 && nsenter -t $b -n ip link set u-$b name $4 && \
     nsenter -t $a -n ip link set $2 up && nsenter -t $b -n ip link set $4 up"; }
rt() { local n=$1; shift; local args=() l; while IFS= read -r l; do [ -n "$l" ] && args+=(-c "$l"); done <<< "$1"
  docker exec "$n" vtysh -c 'configure terminal' "${args[@]}" 2>&1; }
rtx() { docker exec "$1" vtysh -c "$2" 2>&1; }
# PC は全ポート DHCP なので、つなぎ直しのあとなどに、付けた固定アドレスが消えることがある。ping の前に付け直す
pcfix() { docker exec ip-h1 sh -c 'ip -4 addr show eth1 | grep -q "inet " || { ip addr add 10.1.0.10/24 dev eth1; ip route replace default via 10.1.0.1 dev eth1; }' 2>/dev/null
  docker exec ip-h2 sh -c 'ip -4 addr show eth1 | grep -q "inet " || { ip addr add 10.2.0.10/24 dev eth1; ip route replace default via 10.2.0.1 dev eth1; }' 2>/dev/null; }
png() { pcfix; docker exec ip-h1 ping -c1 -W2 10.2.0.10 >/dev/null 2>&1; }
wait_for() { local i; for i in $(seq 1 "$1"); do eval "$2" && return 0; sleep 1; done; return 1; }
console() { python3 - "$@" <<'PY'
import os, pty, select, sys, time
pid, fd = pty.fork()
if pid == 0:
    os.execvp('docker', ['docker', 'exec', '-it', '-e', 'TERM=xterm', 'ip-r1', 'vtysh'])
def read(t):
    out, end = b'', time.time() + t
    while time.time() < end:
        r, _, _ = select.select([fd], [], [], 0.1)
        if r:
            try:
                d = os.read(fd, 65536)
            except OSError:
                break
            if not d:
                break
            out += d
            end = max(end, time.time() + 0.4)
    return out
read(2.5)
allout = b''
for k in sys.argv[1:]:
    os.write(fd, k.encode().decode('unicode_escape').encode('latin-1'))
    allout += read(1.5)
os.write(fd, b'\x1a\rexit\r'); read(1)
sys.stdout.write(allout.decode('utf-8', 'replace').replace('\r', ''))
PY
}
mkconf() { # 名前 daemons...
  mkdir -p "$DIR/$1"; printf 'zebra=yes\nstaticd=yes\nospfd=yes\nbgpd=yes\nvtysh_enable=yes\nzebra_options="  -A 127.0.0.1 -s 90000000"\nospfd_options="  -A 127.0.0.1"\nbgpd_options="   -A 127.0.0.1"\nstaticd_options="-A 127.0.0.1"\n' > "$DIR/$1/daemons"
  echo 'service integrated-vtysh-config' > "$DIR/$1/vtysh.conf"; printf 'frr defaults traditional\nhostname %s\nservice integrated-vtysh-config\n!\n' "$1" > "$DIR/$1/frr.conf"; chmod 666 "$DIR/$1"/*; }

echo "== ノードを起動（r2 が CA を兼ねる）"
for n in r1 r2; do mkconf $n
  docker run -d --name ip-$n --cap-add NET_ADMIN --cap-add NET_RAW --cap-add SYS_ADMIN -v "$DIR/$n/daemons:/etc/frr/daemons" \
    -v "$DIR/$n/vtysh.conf:/etc/frr/vtysh.conf" -v "$DIR/$n/frr.conf:/etc/frr/frr.conf" "$RI" >/dev/null; done
for n in h1 h2; do docker run -d --init --name ip-$n --cap-add NET_ADMIN "$PCI" >/dev/null; done
link ip-r1 eth1 ip-h1 eth1; link ip-r2 eth1 ip-h2 eth1; link ip-r1 eth2 ip-r2 eth2
sleep 6
docker exec ip-h1 sh -c 'ip addr add 10.1.0.10/24 dev eth1; ip route replace default via 10.1.0.1 dev eth1'
docker exec ip-h2 sh -c 'ip addr add 10.2.0.10/24 dev eth1; ip route replace default via 10.2.0.1 dev eth1'
wait_for 30 "docker exec ip-r1 vtysh.real -c 'show version' >/dev/null 2>&1 && docker exec ip-r2 vtysh.real -c 'show version' >/dev/null 2>&1" || echo "  （FRR が起動しない）"
rt ip-r1 "interface eth1
ip address 10.1.0.1/24
interface eth2
ip address 198.18.1.1/24
exit
ip route 10.2.0.0/24 198.18.1.2" >/dev/null
rt ip-r2 "interface eth1
ip address 10.2.0.1/24
interface eth2
ip address 198.18.1.2/24
exit
ip route 10.1.0.0/24 198.18.1.1" >/dev/null

echo "== 1. CA（r2）を立てる"
o=$(rt ip-r2 "crypto pki server CA1
issuer-name CN=FNL Lab CA
grant auto
no shutdown
exit")
chk "crypto pki server を入れても、エラーが出ない" '[ -z "$o" ] || { echo "$o"; false; }'
chk "show crypto pki server に enabled が出る" 'rtx ip-r2 "show crypto pki server" | grep -q "Status: enabled"'
chk "CA の HTTP（80 番）が答える（/ca.pem）" 'wait_for 15 "docker exec ip-r1 wget -qO- http://198.18.1.2/ca.pem 2>/dev/null | grep -q BEGIN"'

echo "== 2. 鍵・trustpoint・認証・登録（r1 と r2）"
for n in r1 r2; do
  ip=$([ $n = r1 ] && echo 1 || echo 2)
  o=$(rt ip-$n "crypto key generate rsa label K modulus 2048
crypto pki trustpoint TP
enrollment url http://198.18.1.2
subject-name CN=$n
rsakeypair K
revocation-check none
exit")
  chk "$n：鍵を作り、trustpoint を入れても、エラーが出ない（出力は鍵の作成だけ）" 'echo "$o" | grep -q "Generating 2048 bit RSA keys" && ! echo "$o" | grep -qE "Invalid|Unknown|Incomplete"'
  chk "$n：show crypto key mypubkey rsa に鍵が出る" 'rtx ip-$n "show crypto key mypubkey rsa" | grep -q "Key name: K"'
  o=$(rt ip-$n "crypto pki authenticate TP")
  chk "$n：crypto pki authenticate で CA の証明書を受け取る" 'echo "$o" | grep -q "FNL Lab CA"'
  o=$(rt ip-$n "crypto pki enroll TP")
  chk "$n：crypto pki enroll で証明書が発行される" 'echo "$o" | grep -q "granted"'
  chk "$n：show crypto pki certificates に subject と issuer が出る" 'rtx ip-$n "show crypto pki certificates" | grep -q "Subject: CN=$n" && rtx ip-$n "show crypto pki certificates" | grep -q "Issuer: CN=FNL Lab CA"'
done

echo "== 3. IKEv1（authentication rsa-sig）のサイト間"
for n in r1 r2; do
  if [ $n = r1 ]; then peer=198.18.1.2; l=10.1.0.0; r=10.2.0.0; else peer=198.18.1.1; l=10.2.0.0; r=10.1.0.0; fi
  rt ip-$n "access-list 100 permit ip $l 0.0.0.255 $r 0.0.0.255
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
chk "show crypto isakmp policy に Rivest-Shamir-Adleman Signature が出る" 'rtx ip-r1 "show crypto isakmp policy" | grep -q "Rivest-Shamir-Adleman Signature"'
chk "H1 から H2 へ ping が通り、鍵交換が終わる（QM_IDLE）" 'wait_for 60 "png; rtx ip-r1 \"show crypto isakmp sa\" | grep -q QM_IDLE"'
chk "charon の SA は、証明書の subject（CN=r2）で認証している" 'docker exec ip-r1 swanctl --list-sas | grep -q "CN=r2"'
chk "鍵交換は、事前共有鍵（secrets）なしで動いている" '! docker exec ip-r1 grep -q "auth = psk" /etc/swanctl/swanctl.conf'
docker exec ip-h1 ping -c4 -W2 10.2.0.10 >/dev/null 2>&1
chk "show crypto ipsec sa に暗号化したパケットが出る" 'rtx ip-r1 "show crypto ipsec sa" | grep -qE "#pkts encaps: [1-9]"'

echo "== 4. 証明書の無い相手は通さない"
rt ip-r2 "crypto pki server CA2
issuer-name CN=Other CA
no shutdown
exit" >/dev/null
rt ip-r1 "crypto pki trustpoint TP2
enrollment url http://198.18.1.1
exit" >/dev/null
chk "CA の URL がつながらない時は、エラーになる（% Could not reach the CA）" 'rtx ip-r1 "crypto pki authenticate TP2" | grep -q "Could not reach the CA"'
chk "鍵が無いまま enroll すると、エラーになる" 'rtx ip-r1 "crypto pki enroll TP2" | grep -q "Authenticate the CA first"'

echo "== 5. IKEv2（authentication local / remote rsa-sig）"
for n in r1 r2; do
  if [ $n = r1 ]; then peer=198.18.1.2; else peer=198.18.1.1; fi
  rt ip-$n "crypto ikev2 profile PF
match identity remote address $peer 255.255.255.255
authentication remote rsa-sig
authentication local rsa-sig
pki trustpoint TP
exit
crypto map CM 10 ipsec-isakmp
set ikev2-profile PF
exit" >/dev/null
done
rtx ip-r1 "clear crypto sa" >/dev/null; rtx ip-r2 "clear crypto sa" >/dev/null
chk "H1 から H2 へ ping が通り、IKEv2 の鍵交換が終わる" 'wait_for 60 "png; docker exec ip-r1 swanctl --list-sas | grep -q IKEv2"'
chk "show crypto ikev2 sa に相手が出る" 'wait_for 20 "rtx ip-r1 \"show crypto ikev2 sa\" | grep -q 198.18.1.2"'
chk "charon の SA は IKEv2" 'docker exec ip-r1 swanctl --list-sas | grep -q "IKEv2"'

echo "== 6. 保存"
run=$(rtx ip-r1 "show running-config")
chk "running-config に trustpoint と IKEv2 profile の行が出る" 'echo "$run" | grep -q "^crypto pki trustpoint TP$" && echo "$run" | grep -q " authentication local rsa-sig"'
chk "running-config に、鍵と証明書の行（crypto key rsa / crypto pki certificate）が出る" 'echo "$run" | grep -q "^crypto key rsa K " && echo "$run" | grep -q "^crypto pki certificate TP certificate "'
rtx ip-r1 "write memory" >/dev/null; rtx ip-r2 "write memory" >/dev/null
conf1=$(docker exec ip-r1 cat /etc/frr/frr.conf)
chk "write memory で、frr.conf に鍵・証明書・trustpoint が入る" 'echo "$conf1" | grep -q "^crypto key rsa K " && echo "$conf1" | grep -q "^crypto pki certificate TP ca " && echo "$conf1" | grep -q "^crypto pki trustpoint TP$"'
conf2=$(docker exec ip-r2 cat /etc/frr/frr.conf)
chk "CA（r2）の frr.conf に、CA の鍵と証明書、no shutdown が入る" 'echo "$conf2" | grep -q "^crypto pki server CA1 key " && echo "$conf2" | grep -q "^ no shutdown"'
docker exec ip-r1 sh -c 'rm -rf /run/fnl-rt'
chk "設定の読み直し（/run/fnl-rt を消して frr.conf から作る）でも、証明書が戻る" 'docker exec ip-r1 python3 -c "
import sys; sys.path.insert(0, \"/usr/local/lib/fnl\")
import rtext
cfg = rtext.load()
tp = cfg[\"ipsec\"][\"pki\"][\"trustpoints\"][\"TP\"]
sys.exit(0 if tp.get(\"cert\") and tp.get(\"ca\") and \"K\" in cfg[\"ipsec\"][\"pki\"][\"keys\"] else 1)"'

echo "== 結果: OK $PASS / NG $FAIL"
[ "$FAIL" -eq 0 ]
