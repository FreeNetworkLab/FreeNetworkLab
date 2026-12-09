# IPsec スパイク（docs/ipsec-spike.md）：GRE over IPsec（転送モード）。ipsec-spike-s2s.sh のあとに、同じコンテナで走らせる。bypass-lan を外すのが要
mk() { # id remote-id local-addr remote-addr
cat <<C
connections {
  gre {
    version = 2
    local_addrs = $3
    remote_addrs = $4
    proposals = aes256-sha256-modp2048
    local {
      auth = psk
      id = $1
    }
    remote {
      auth = psk
      id = $2
    }
    children {
      g {
        local_ts = $3/32
        remote_ts = $4/32
        mode = transport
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
for g in g1 g2; do docker exec $g swanctl --terminate --ike s2s >/dev/null 2>&1; done
mk gw1 gw2 198.18.77.11 198.18.77.12 | docker exec -i g1 sh -c 'cat > /etc/swanctl/swanctl.conf'
mk gw2 gw1 198.18.77.12 198.18.77.11 | docker exec -i g2 sh -c 'cat > /etc/swanctl/swanctl.conf'
for g in g1 g2; do docker exec $g swanctl --load-all >/dev/null 2>&1; done
docker exec g1 sh -c 'ip link add gre1 type gre local 198.18.77.11 remote 198.18.77.12; ip addr add 172.16.0.1/30 dev gre1; ip link set gre1 up; ip route add 10.2.0.0/24 via 172.16.0.2'
docker exec g2 sh -c 'ip link add gre1 type gre local 198.18.77.12 remote 198.18.77.11; ip addr add 172.16.0.2/30 dev gre1; ip link set gre1 up; ip route add 10.1.0.0/24 via 172.16.0.1'
sleep 5
docker exec g1 swanctl --list-sas 2>&1 | grep -E "ESTABLISHED|INSTALLED|TRANSPORT|bytes"
echo "--- ping h1 -> h2 (GRE over IPsec); capture on wire"
docker exec -d g1 sh -c 'timeout 4 tcpdump -ni eth0 -c 6 > /tmp/cap.txt 2>&1'
sleep 1; docker exec h1 ping -c3 -W2 10.2.0.10 | tail -2
sleep 3; docker exec g1 cat /tmp/cap.txt | grep -E "ESP|GREv0|proto" | head -4
