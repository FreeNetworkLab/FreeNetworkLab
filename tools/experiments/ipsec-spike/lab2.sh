# 使い方: source lab2.sh; build direct|nat   （r1,r2,h1,h2[,nat] を作る）
IMG=ipsec-frr; PC=fnl/pc:3
D=$(mktemp -d); chmod 755 $D
pid() { docker inspect -f '{{.State.Pid}}' "$1"; }
link() { local a b; a=$(pid $1); b=$(pid $3)
  docker run --rm --privileged --pid=host --net=host --entrypoint sh $IMG -c "ip link add t$a type veth peer name u$b && ip link set t$a netns $a && ip link set u$b netns $b && nsenter -t $a -n ip link set t$a name $2 && nsenter -t $b -n ip link set u$b name $4 && nsenter -t $a -n ip link set $2 up && nsenter -t $b -n ip link set $4 up"; }
frrnode() { # 名前 [イメージ]
  mkdir -p $D/$1; printf 'zebra=yes\nstaticd=yes\nospfd=yes\nbgpd=yes\nvtysh_enable=yes\nzebra_options="  -A 127.0.0.1 -s 90000000"\nospfd_options="  -A 127.0.0.1"\nbgpd_options="   -A 127.0.0.1"\nstaticd_options="-A 127.0.0.1"\n' > $D/$1/daemons
  echo 'service integrated-vtysh-config' > $D/$1/vtysh.conf; printf 'frr defaults traditional\nhostname %s\nservice integrated-vtysh-config\n!\n' $1 > $D/$1/frr.conf; chmod 666 $D/$1/*
  docker run -d --name $1 --cap-add NET_ADMIN --cap-add NET_RAW --cap-add SYS_ADMIN -v $D/$1/daemons:/etc/frr/daemons -v $D/$1/vtysh.conf:/etc/frr/vtysh.conf -v $D/$1/frr.conf:/etc/frr/frr.conf ${2:-$IMG} >/dev/null; }
cleanup2() { docker rm -f r1 r2 h1 h2 nat >/dev/null 2>&1; rm -rf $D; }
vt() { local n=$1; shift; local a=(); for l in "$@"; do a+=(-c "$l"); done; docker exec $n vtysh -c 'configure terminal' "${a[@]}" 2>&1; }
build() {
  cleanup2; D=$(mktemp -d); chmod 755 $D
  frrnode r1; frrnode r2
  for n in h1 h2; do docker run -d --init --name $n --cap-add NET_ADMIN $PC >/dev/null; done
  link r1 eth1 h1 eth1; link r2 eth1 h2 eth1
  if [ "$1" = nat ]; then frrnode nat fnl/frr:6; link r1 eth2 nat eth1; link nat eth2 r2 eth2; else link r1 eth2 r2 eth2; fi
  sleep 6
  docker exec h1 sh -c 'ip addr add 10.1.0.10/24 dev eth1; ip route replace default via 10.1.0.1 dev eth1'
  docker exec h2 sh -c 'ip addr add 10.2.0.10/24 dev eth1; ip route replace default via 10.2.0.1 dev eth1'
  docker exec r1 ip addr add 10.1.0.1/24 dev eth1; docker exec r2 ip addr add 10.2.0.1/24 dev eth1
  if [ "$1" = nat ]; then
    W1=192.168.1.1; W2=198.51.100.2; R2ADDR=198.51.100.1
    docker exec r1 sh -c 'ip addr add 192.168.1.1/24 dev eth2; ip route add 198.51.100.0/24 via 192.168.1.254'
    docker exec r2 sh -c 'ip addr add 198.51.100.2/24 dev eth2; ip route add 192.168.1.0/24 via 198.51.100.1'
    vt nat "interface eth1" "ip address 192.168.1.254/24" "ip nat inside" "interface eth2" "ip address 198.51.100.1/24" "ip nat outside" "exit" "access-list 1 permit 192.168.1.0 0.0.0.255" "ip nat inside source list 1 interface eth2 overload" >/dev/null
  else
    W1=198.18.1.1; W2=198.18.1.2; R2ADDR=$W1
    docker exec r1 ip addr add 198.18.1.1/24 dev eth2; docker exec r2 ip addr add 198.18.1.2/24 dev eth2
  fi
}
# ipsec_conf  自分のID 自分のアドレス 相手のアドレス 相手のID version 種類(tunnel|gre|vti) 自分のTS 相手のTS 開始(start|none) 攻撃(yes|no)
ipsec_conf() {
  local mode=; local extra=; local lts=$7 rts=$8
  case $6 in gre) mode="mode = transport";; vti) extra="if_id_in = 42
        if_id_out = 42"; lts=0.0.0.0/0; rts=0.0.0.0/0;; esac
  cat <<C
connections {
  c {
    version = $5
    aggressive = ${10:-no}
    local_addrs = $2
    remote_addrs = $3
    proposals = aes256-sha256-modp2048,aes128-sha1-modp1024
    local {
      auth = psk
      id = $1
    }
    remote {
      auth = psk
      id = $4
    }
    children {
      n {
        local_ts = $lts
        remote_ts = $rts
        esp_proposals = aes256-sha256,aes128-sha1
        $mode
        $extra
        start_action = ${9:-none}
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
start_ipsec() { for g in r1 r2; do docker exec $g sh -c 'echo "charon { i_dont_care_about_security_and_use_aggressive_mode_psk = yes }" > /etc/strongswan.d/aggr.conf'; docker exec -d $g sh -c 'ipsec start --nofork >/tmp/ipsec.log 2>&1'; done; sleep 4; }
