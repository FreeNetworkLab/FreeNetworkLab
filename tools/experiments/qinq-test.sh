set -eu
ip netns add h1; ip netns add h2
mkbr() { ip link add $1 type bridge vlan_filtering 1 vlan_protocol 802.1ad stp_state 0; ip link set $1 up; }
mkbr p1; mkbr p2
ip link add h1e type veth peer name p1a; ip link set h1e netns h1
ip link add h2e type veth peer name p2a; ip link set h2e netns h2
ip link add t1 type veth peer name t2
for x in p1a:p1 t1:p1 p2a:p2 t2:p2; do ip link set ${x%%:*} master ${x##*:}; ip link set ${x%%:*} up; done
for d in p1a t1 p2a t2; do bridge vlan del dev $d vid 1; done
bridge vlan add dev p1a vid 100 pvid untagged
bridge vlan add dev p2a vid 100 pvid untagged
bridge vlan add dev t1 vid 100
bridge vlan add dev t2 vid 100
for n in 1 2; do
  ip -n h$n link set h${n}e up
  ip -n h$n link add link h${n}e name h${n}e.10 type vlan id 10
  ip -n h$n addr add 10.0.0.$n/24 dev h${n}e.10; ip -n h$n link set h${n}e.10 up
done
echo "--- provider bridge の設定"; ip -d link show p1 | grep -o 'vlan_protocol [^ ]*'; bridge vlan show | sed -n 1,12p
python3 - <<'PY' &
import socket,struct,time,ctypes
SOL_PACKET=263; PACKET_AUXDATA=8
s=socket.socket(socket.AF_PACKET,socket.SOCK_RAW,socket.ntohs(3)); s.bind(('t2',0)); s.settimeout(6)
s.setsockopt(SOL_PACKET,PACKET_AUXDATA,1)
seen=set(); t=time.time()
while time.time()-t<6:
    try: data,anc,fl,ad=s.recvmsg(2000,1024)
    except socket.timeout: break
    tci=tpid=None
    for lvl,typ,d in anc:
        if lvl==SOL_PACKET and typ==PACKET_AUXDATA:
            # tpacket_auxdata: status,len,snaplen,mac,net (5xu32), vlan_tci,vlan_tpid (2xu16)
            st,ln,sn,mac,net,vt,vp=struct.unpack('IIIIIHH',d[:28]); 
            if st & 0x10: tci,tpid=vt&0xfff,vp
    et=struct.unpack('!H',data[12:14])[0]
    if tpid==0x88a8:   # 外側が802.1ad（auxdataに移ったタグ）
        seen.add(('S-tag(0x88a8)',tci,'内側のタイプ',hex(et), 'C-VLAN',struct.unpack('!H',data[14:16])[0]&0xfff if et==0x8100 else None))
print("トランクで見えたフレーム:")
for x in sorted(seen,key=str): print(" ",x)
if not seen: print("  802.1adのフレームなし")
PY
sleep 1
echo "--- h1 -> h2 ping (C-VLAN 10 over S-VLAN 100)"
ip netns exec h1 ping -c 3 -W 2 10.0.0.2 | tail -3
wait
echo "--- 対照：顧客が VLAN 20 を使っても通るか（S-VLANはそのまま）"
for n in 1 2; do ip -n h$n link add link h${n}e name h${n}e.20 type vlan id 20; ip -n h$n addr add 10.1.0.$n/24 dev h${n}e.20; ip -n h$n link set h${n}e.20 up; done
ip netns exec h1 ping -c 2 -W 2 10.1.0.2 | tail -2

echo "--- 対照：トランクから S-VLAN 100 を外すと、通らなくなるはず"
bridge vlan del dev t1 vid 100
ip netns exec h1 ping -c 2 -W 1 10.0.0.2 | tail -2 || true
