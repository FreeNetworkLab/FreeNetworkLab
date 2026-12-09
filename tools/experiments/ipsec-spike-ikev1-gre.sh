# IPsec スパイク：IKEv1・ID=アドレス・転送モードの GRE over IPsec。引数は ipsec-spike-ikev1.sh と同じ
# 使い方: bash v1.sh <名前> <version> <ike提案> <esp提案> <aggressive yes|no>
NAME=$1; VER=$2; IKE=$3; ESP=$4; AGG=${5:-no}
docker rm -f g1 g2 h1 h2 >/dev/null 2>&1; docker network rm wan >/dev/null 2>&1; docker network create --subnet 198.18.77.0/24 wan >/dev/null
for n in 1 2; do docker run -d --name g$n --cap-add NET_ADMIN --network wan --ip 198.18.77.1$n ipsec-spike >/dev/null; docker run -d --name h$n --cap-add NET_ADMIN --network none ipsec-spike >/dev/null; done
pid() { docker inspect -f '{{.State.Pid}}' "$1"; }
link() { local a b; a=$(pid $1); b=$(pid $3)
  docker run --rm --privileged --pid=host --net=host --entrypoint sh ipsec-spike -c "ip link add t$a type veth peer name u$b && ip link set t$a netns $a && ip link set u$b netns $b && nsenter -t $a -n ip link set t$a name $2 && nsenter -t $b -n ip link set u$b name $4 && nsenter -t $a -n ip link set $2 up && nsenter -t $b -n ip link set $4 up"; }
link g1 lan0 h1 eth1; link g2 lan0 h2 eth1
docker exec g1 ip addr add 10.1.0.1/24 dev lan0; docker exec g2 ip addr add 10.2.0.1/24 dev lan0
docker exec h1 sh -c 'ip addr add 10.1.0.10/24 dev eth1; ip route add default via 10.1.0.1'
docker exec h2 sh -c 'ip addr add 10.2.0.10/24 dev eth1; ip route add default via 10.2.0.1'
cfg() { cat <<C
connections {
  c {
    version = $VER
    aggressive = $AGG
    local_addrs = $2
    remote_addrs = $3
    proposals = $IKE
    local {
      auth = psk
      id = $2
    }
    remote {
      auth = psk
      id = $3
    }
    children {
      n {
        local_ts = $4
        remote_ts = $5
        esp_proposals = $ESP
        mode = transport
        start_action = none
      }
    }
  }
}
secrets {
  ike-1 {
    secret = "labsecret"
  }
}
C
}
for g in g1 g2; do docker exec $g sh -c 'printf "bypass-lan {\n  load = no\n}\n" > /etc/strongswan.d/charon/bypass-lan.conf; echo "charon { i_dont_care_about_security_and_use_aggressive_mode_psk = yes }" > /etc/strongswan.d/aggr.conf'; done
cfg gw1 198.18.77.11 198.18.77.12 198.18.77.11/32 198.18.77.12/32 gw2 | docker exec -i g1 sh -c 'cat > /etc/swanctl/swanctl.conf'
cfg gw2 198.18.77.12 198.18.77.11 198.18.77.12/32 198.18.77.11/32 gw1 | docker exec -i g2 sh -c 'cat > /etc/swanctl/swanctl.conf'
for g in g1 g2; do docker exec -d $g sh -c 'ipsec start --nofork >/tmp/ipsec.log 2>&1'; done
sleep 4; for g in g1 g2; do :; done
for g in g1 g2; do docker exec $g swanctl --load-all 2>&1 | grep -iE "fail|invalid|error|unsupported"; done
docker exec g1 sh -c 'ip link add gre1 type gre local 198.18.77.11 remote 198.18.77.12; ip addr add 172.16.0.1/30 dev gre1; ip link set gre1 up; ip route add 10.2.0.0/24 via 172.16.0.2'
docker exec g2 sh -c 'ip link add gre1 type gre local 198.18.77.12 remote 198.18.77.11; ip addr add 172.16.0.2/30 dev gre1; ip link set gre1 up; ip route add 10.1.0.0/24 via 172.16.0.1'
docker exec g1 swanctl --initiate --child n >/tmp/claude-1000/init.txt 2>&1
sleep 3
st=$(docker exec g1 swanctl --list-sas 2>&1 | grep -E "ESTABLISHED|INSTALLED" | tr -s ' ' | tr '\n' '|')
png=$(docker exec h1 ping -c2 -W2 10.2.0.10 2>&1 | grep -c "2 received")
esp=$(docker exec g1 sh -c 'timeout 3 tcpdump -ni eth0 -c 2 esp 2>&1 | grep -c ESP & sleep 0.5; ping -c2 -W1 -I 10.1.0.1 10.2.0.10 >/dev/null; wait')
echo "[$NAME] v$VER aggr=$AGG  ping_ok=$png esp_on_wire=${esp:-0}"; echo "    $st"
grep -iE "no (proposal|acceptable)|unsupported|not supported|error|failed|AGGRESSIVE|ID_PROT|MAIN" /tmp/claude-1000/init.txt | head -3
docker exec g1 swanctl --list-sas 2>&1 | grep -E "IKEv1|AES|3DES|DES|HMAC" | head -3
