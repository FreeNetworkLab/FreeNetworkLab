source "$(dirname "$0")/lab2.sh"
VER=${1:-2}; KIND=${2:-gre}; RP=${3:-ospf}
build direct; start_ipsec
if [ $KIND = gre ]; then
  ipsec_conf gw1 $W1 $W2 gw2 $VER gre $W1/32 $W2/32 none | docker exec -i r1 sh -c 'cat > /etc/swanctl/swanctl.conf'
  ipsec_conf gw2 $W2 $W1 gw1 $VER gre $W2/32 $W1/32 none | docker exec -i r2 sh -c 'cat > /etc/swanctl/swanctl.conf'
  docker exec r1 sh -c "ip link add gre1 type gre local $W1 remote $W2; ip link set gre1 multicast on; ip addr add 172.16.0.1/30 dev gre1; ip link set gre1 up"
  docker exec r2 sh -c "ip link add gre1 type gre local $W2 remote $W1; ip link set gre1 multicast on; ip addr add 172.16.0.2/30 dev gre1; ip link set gre1 up"
  TUN=gre1; NETW=172.16.0.0/30
else
  ipsec_conf gw1 $W1 $W2 gw2 $VER vti 0 0 none | docker exec -i r1 sh -c 'cat > /etc/swanctl/swanctl.conf'
  ipsec_conf gw2 $W2 $W1 gw1 $VER vti 0 0 none | docker exec -i r2 sh -c 'cat > /etc/swanctl/swanctl.conf'
  docker exec r1 sh -c "ip link add xfrm42 type xfrm dev eth2 if_id 42; ip addr add 172.16.0.1/30 dev xfrm42; ip link set xfrm42 multicast on; ip link set xfrm42 up"
  docker exec r2 sh -c "ip link add xfrm42 type xfrm dev eth2 if_id 42; ip addr add 172.16.0.2/30 dev xfrm42; ip link set xfrm42 multicast on; ip link set xfrm42 up"
  TUN=xfrm42; NETW=172.16.0.0/30
fi
for g in r1 r2; do docker exec $g swanctl --load-all >/dev/null 2>&1; done
docker exec r1 swanctl --initiate --child n >/tmp/ipsec-spike-init.txt 2>&1
sleep 2
if [ $RP = ospf ]; then
vt r1 "router ospf" "ospf router-id 1.1.1.1" "network $NETW area 0" "network 10.1.0.0/24 area 0" "passive-interface eth1" "interface $TUN" "ip ospf network point-to-point" >/dev/null
vt r2 "router ospf" "ospf router-id 2.2.2.2" "network $NETW area 0" "network 10.2.0.0/24 area 0" "passive-interface eth1" "interface $TUN" "ip ospf network point-to-point" >/dev/null
for i in $(seq 1 40); do docker exec r1 vtysh -c 'show ip route 10.2.0.0/24' 2>/dev/null | grep -q 'O>\*' && break; sleep 2; done
NB=$(docker exec r1 vtysh -c 'show ip ospf neighbor' | grep -E "Full" | tr -s ' ')
RT=$(docker exec r1 vtysh -c 'show ip route 10.2.0.0/24' | grep -E "^Routing entry|via" | head -2 | tr -s ' ' | tr '\n' '|')
else
vt r1 "router bgp 65001" "bgp router-id 1.1.1.1" "no bgp ebgp-requires-policy" "neighbor 172.16.0.2 remote-as 65002" "address-family ipv4 unicast" "network 10.1.0.0/24" >/dev/null
vt r2 "router bgp 65002" "bgp router-id 2.2.2.2" "no bgp ebgp-requires-policy" "neighbor 172.16.0.1 remote-as 65001" "address-family ipv4 unicast" "network 10.2.0.0/24" >/dev/null
for i in $(seq 1 40); do docker exec r1 vtysh -c 'show ip route 10.2.0.0/24' 2>/dev/null | grep -q 'B>\*' && break; sleep 2; done
NB=$(docker exec r1 vtysh -c 'show ip bgp summary' | grep -E "172.16.0.2" | tr -s ' ')
RT=$(docker exec r1 vtysh -c 'show ip route 10.2.0.0/24' | grep -E "^Routing entry|via" | head -2 | tr -s ' ' | tr '\n' '|')
fi
echo "[IKEv$VER $KIND + $RP]"
docker exec r1 swanctl --list-sas 2>&1 | grep -E "ESTABLISHED|INSTALLED" | tr -s ' ' | sed 's/^/   /'
echo "   neighbor: $NB"; echo "   route: $RT"
docker exec -d h1 ping -c6 -W1 10.2.0.10
sleep 1
ESP=$(docker exec r1 sh -c 'timeout 4 tcpdump -ni eth2 -c 6 2>&1 | grep -cE "ESP"')
LEAK=$(docker exec r1 sh -c 'timeout 3 tcpdump -ni eth2 -c 6 2>&1 | grep -cE "GREv0|OSPFv2|\.179 "')
PG=$(docker exec h1 ping -c2 -W2 10.2.0.10 2>&1 | grep -c " 0% packet loss")
echo "   ping h1->h2 ok=$PG  ESP on wire=$ESP  leaked(plain GRE/OSPF/BGP)=$LEAK"
