# IPsec スパイク（docs/ipsec-spike.md）：サイト間の IKEv2 トンネル（NET_ADMIN だけの 2 台のコンテナ）。先に ipsec-spike イメージ（Alpine＋strongswan）を作る。このあと ipsec-spike-gre.sh
set -u
CAP="${CAPS:---cap-add NET_ADMIN}"
docker rm -f g1 g2 h1 h2 >/dev/null 2>&1
docker network rm wan >/dev/null 2>&1; docker network create --subnet 198.18.77.0/24 wan >/dev/null
docker run -d --name g1 $CAP --network wan --ip 198.18.77.11 ipsec-spike >/dev/null
docker run -d --name g2 $CAP --network wan --ip 198.18.77.12 ipsec-spike >/dev/null
for n in h1 h2; do docker run -d --name $n --cap-add NET_ADMIN --network none ipsec-spike >/dev/null; done
pid() { docker inspect -f '{{.State.Pid}}' "$1"; }
link() { local a b; a=$(pid $1); b=$(pid $3)
  docker run --rm --privileged --pid=host --net=host --entrypoint sh ipsec-spike -c "ip link add t$a type veth peer name u$b && ip link set t$a netns $a && ip link set u$b netns $b && nsenter -t $a -n ip link set t$a name $2 && nsenter -t $b -n ip link set u$b name $4 && nsenter -t $a -n ip link set $2 up && nsenter -t $b -n ip link set $4 up"; }
link g1 lan0 h1 eth1; link g2 lan0 h2 eth1
docker exec g1 ip addr add 10.1.0.1/24 dev lan0; docker exec g2 ip addr add 10.2.0.1/24 dev lan0
docker exec h1 sh -c 'ip addr add 10.1.0.10/24 dev eth1; ip route add default via 10.1.0.1'
docker exec h2 sh -c 'ip addr add 10.2.0.10/24 dev eth1; ip route add default via 10.2.0.1'
for g in g1 g2; do docker exec $g cat /proc/sys/net/ipv4/ip_forward; done
cfg() { # local-id remote-addr local-ts remote-ts remote-id
cat <<C
connections {
  s2s {
    version = 2
    local_addrs = %any
    remote_addrs = $2
    proposals = aes256-sha256-modp2048
    local {
      auth = psk
      id = $1
    }
    remote {
      auth = psk
      id = ${5}
    }
    children {
      net {
        local_ts = $3
        remote_ts = $4
        esp_proposals = aes256-sha256
        start_action = start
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
cfg gw1 198.18.77.12 10.1.0.0/24 10.2.0.0/24 gw2 | docker exec -i g1 sh -c 'cat > /etc/swanctl/swanctl.conf'
cfg gw2 198.18.77.11 10.2.0.0/24 10.1.0.0/24 gw1 | docker exec -i g2 sh -c 'cat > /etc/swanctl/swanctl.conf'
for g in g1 g2; do docker exec -d $g charon-systemd 2>/dev/null || docker exec -d $g sh -c 'ipsec start --nofork >/tmp/ipsec.log 2>&1'; done
sleep 4
for g in g1 g2; do docker exec $g swanctl --load-all 2>&1 | tail -3; done
sleep 4
docker exec g1 swanctl --list-sas 2>&1 | head -20
echo "--- ping h1 -> h2"; docker exec h1 ping -c2 -W2 10.2.0.10 | tail -3
echo "--- xfrm state"; docker exec g1 ip xfrm state | head -6
