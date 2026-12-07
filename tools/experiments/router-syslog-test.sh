#!/usr/bin/env bash
# ルーター（fnl/frr）のログを、syslog サーバーへ送る確認：vtysh の `log file syslog@A.B.C.D`・`log facility` を設定 →
# リンクの上げ下げ（%LINK-3-UPDOWN）と、FRR のログが、受け手（UDP 514）に届く。レベルで絞れること、設定を消すと止まることも見る。
# 使い方: bash tools/experiments/router-syslog-test.sh [FRRのイメージ]
set -u
IMG="${1:-fnl/frr:5}"
PASS=0; FAIL=0
ok()  { echo "  [OK]   $1"; PASS=$((PASS+1)); }
ng()  { echo "  [NG]   $1"; FAIL=$((FAIL+1)); }
chk() { if eval "$2"; then ok "$1"; else ng "$1"; fi; }
wait_for() { local i; for i in $(seq 1 "$1"); do eval "$2" && return 0; sleep 1; done; return 1; }
cleanup() { docker rm -f rs-rx rs-r >/dev/null 2>&1; }
[ -n "${KEEP:-}" ] || trap cleanup EXIT
cleanup
docker run -d --name rs-rx python:3-alpine python3 -c "
import socket
s=socket.socket(socket.AF_INET,socket.SOCK_DGRAM); s.bind(('0.0.0.0',514))
while True:
    d,a=s.recvfrom(4096); print(d.decode(), flush=True)" >/dev/null
RX=$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' rs-rx)
docker run -d --name rs-r --cap-add NET_ADMIN --cap-add SYS_ADMIN "$IMG" >/dev/null
sleep 8
r() { docker exec rs-r sh -c "$1"; }
v() { docker exec rs-r vtysh -c "configure terminal" "$@" 2>&1 | grep -v "vtysh.conf\|processing"; }
r "ip link add eth1 type veth peer name p1; ip link set p1 up; ip link set eth1 up"
sleep 3
echo "== 設定（送り先 $RX、レベル informational、facility local5）"
v -c "log file syslog@$RX informational" -c "log record-priority" -c "log facility local5" >/dev/null
chk "running-config に、log file・log facility が出る" 'docker exec rs-r vtysh -c "show running-config" | grep -q "log file //syslog@$RX informational" && docker exec rs-r vtysh -c "show running-config" | grep -q "log facility local5"'
sleep 4
r "ip link set p1 down"
chk "リンクが落ちると、%LINK-3-UPDOWN（down）が届く（PRI＝local5×8＋3＝171）" 'wait_for 10 "docker logs rs-rx 2>&1 | grep -q \"<171>.*%LINK-3-UPDOWN: Interface eth1, changed state to down\""'
r "ip link set p1 up"
chk "リンクが上がると、%LINK-3-UPDOWN（up）が届く" 'wait_for 10 "docker logs rs-rx 2>&1 | grep -q \"<171>.*changed state to up\""'
echo "== FRR のログ（log commands で、vty の操作がログに出る）"
v -c "log commands" >/dev/null
chk "FRR のログの行が届く（重大度つき。PRI＝local5×8＋5＝173）" 'wait_for 10 "docker logs rs-rx 2>&1 | grep -q \"<173>[0-9]*: .* notifications: \""'
echo "== レベルで絞る・止める"
v -c "log file syslog@$RX errors" >/dev/null
sleep 3
N=$(docker logs rs-rx 2>&1 | wc -l)
sleep 5
chk "レベルを errors にすると、notifications の行は届かない（行が増えない）" 'sleep 4; [ "$(docker logs rs-rx 2>&1 | wc -l)" -le $((N + 2)) ]'
r "ip link set p1 down"
chk "…が、リンクの上げ下げ（レベル3）は、errors でも届く" 'wait_for 10 "docker logs rs-rx 2>&1 | tail -3 | grep -q \"changed state to down\""'
v -c "no log file" >/dev/null
sleep 4
M=$(docker logs rs-rx 2>&1 | wc -l)
r "ip link set p1 up"; sleep 4
chk "設定を消すと、送らなくなる" '[ "$(docker logs rs-rx 2>&1 | wc -l)" -eq "$M" ]'
echo "== 結果: OK $PASS / NG $FAIL"
[ "$FAIL" -eq 0 ]
