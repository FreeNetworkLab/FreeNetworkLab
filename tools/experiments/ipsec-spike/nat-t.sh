source "$(dirname "$0")/lab2.sh"
VER=${1:-2}; KIND=${2:-tunnel}
build nat; start_ipsec
# r1（NAT の内側）が開始。r2 は待つ側（相手は NAT の外側のアドレスで来る）
if [ $KIND = gre ]; then LT1=$W1/32; RT1=$W2/32; LT2=$W2/32; RT2=%dynamic; else LT1=10.1.0.0/24; RT1=10.2.0.0/24; LT2=10.2.0.0/24; RT2=10.1.0.0/24; fi
ipsec_conf gw1 $W1 $W2 gw2 $VER $KIND $LT1 $RT1 none | docker exec -i r1 sh -c 'cat > /etc/swanctl/swanctl.conf'
ipsec_conf gw2 $W2 %any gw1 $VER $KIND $LT2 $RT2 none | docker exec -i r2 sh -c 'cat > /etc/swanctl/swanctl.conf'
for g in r1 r2; do docker exec $g swanctl --load-all >/dev/null 2>&1; done
docker exec r1 swanctl --initiate --child n >/tmp/ipsec-spike-init.txt 2>&1; sleep 3
echo "[NAT 越し IKEv$VER $KIND]"
docker exec r1 swanctl --list-sas 2>&1 | grep -E "ESTABLISHED|INSTALLED|local |remote " | tr -s ' ' | sed 's/^/   /' | head -5
docker exec nat vtysh -c 'show ip nat translations' | grep -E "udp" | head -3 | sed 's/^/   nat: /'
docker exec -d h1 ping -c6 -W1 10.2.0.10; sleep 1
echo "   wire(NAT の外側): $(docker exec r2 sh -c 'timeout 4 tcpdump -ni eth2 -c 8 2>&1 | grep -oE "UDP-encap|ESP|\\.4500|\\.500" | sort | uniq -c | tr "\\n" " "')"
echo "   ping h1->h2 ok=$(docker exec h1 ping -c2 -W2 10.2.0.10 2>&1 | grep -c ' 0% packet loss')"
