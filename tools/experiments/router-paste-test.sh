#!/usr/bin/env bash
# ルーター（FRR）のコンソールに、複数行を一度に貼り付けた時の確認（fnl/frr:6〜。fnl_pty.py）。
# 使い方: bash tools/experiments/router-paste-test.sh [ルーターのイメージ]
#   FNL_PTY=<fnl_pty.py のパス> を付けると、イメージの中の fnl_pty.py をそのファイルに差し替えて試す（イメージを作り直さずに確認できる）。
# 確認すること：こちらの独自コマンド（crypto・ip nat など）が、本物の vtysh に渡って Unknown command にならない。
#   1 行ごとに改行される。本物と独自のモードが、貼り付けの中でも正しく追える。
set -u
RI="${1:-fnl/frr:6}"
PASS=0; FAIL=0
ok()  { echo "  [OK]   $1"; PASS=$((PASS+1)); }
ng()  { echo "  [NG]   $1"; FAIL=$((FAIL+1)); }
chk() { if eval "$2"; then ok "$1"; else ng "$1"; fi; }
DIR=$(mktemp -d); chmod 755 "$DIR"
cleanup() { docker rm -f ps-r >/dev/null 2>&1; rm -rf "$DIR"; }
[ -n "${KEEP:-}" ] || trap cleanup EXIT
docker rm -f ps-r >/dev/null 2>&1
printf 'zebra=yes\nstaticd=yes\nvtysh_enable=yes\nzebra_options="  -A 127.0.0.1 -s 90000000"\nstaticd_options="-A 127.0.0.1"\n' > "$DIR/daemons"
echo 'service integrated-vtysh-config' > "$DIR/vtysh.conf"
printf 'frr defaults traditional\nhostname router-1\nservice integrated-vtysh-config\n!\n' > "$DIR/frr.conf"
chmod 666 "$DIR"/*
extra=(); [ -n "${FNL_PTY:-}" ] && extra=(-v "$FNL_PTY:/usr/local/lib/fnl/fnl_pty.py:ro")
docker run -d --name ps-r --hostname router-1 --cap-add NET_ADMIN --cap-add NET_RAW --cap-add SYS_ADMIN \
  -v "$DIR/daemons:/etc/frr/daemons" -v "$DIR/vtysh.conf:/etc/frr/vtysh.conf" -v "$DIR/frr.conf:/etc/frr/frr.conf" "${extra[@]}" "$RI" >/dev/null
for i in $(seq 1 30); do docker exec ps-r vtysh.real -c 'show version' >/dev/null 2>&1 && break; sleep 1; done
sleep 2
echo "== 貼り付け（IPsec の設定 28 行を、一度に・3 行ずつ・1 行ずつ・40 桁の狭い画面で一度に）"
for mode in all chunk slow narrow; do
  res=$(python3 - "$mode" <<'PY'
import os, pty, select, time, fcntl, termios, struct, sys, re
mode = sys.argv[1]
pid, fd = pty.fork()
if pid == 0:
    os.execvp('docker', ['docker', 'exec', '-it', '-e', 'TERM=xterm-256color', 'ps-r', 'vtysh'])
fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack('HHHH', 40, 40 if mode == 'narrow' else 120, 0, 0))
def rd(t):
    out = b''; end = time.time() + t
    while time.time() < end:
        r, _, _ = select.select([fd], [], [], 0.05)
        if r:
            try: out += os.read(fd, 65536)
            except OSError: break
    return out
def quiet(maxt=60, q=3.0):
    out = b''; last = time.time(); end = time.time() + maxt
    while time.time() < end and time.time() - last < q:
        r, _, _ = select.select([fd], [], [], 0.1)
        if r:
            try: d = os.read(fd, 65536)
            except OSError: break
            out += d; last = time.time()
    return out
rd(2.0)
lines = """configure terminal
interface eth1
ip address 10.1.0.1/24
interface eth2
ip address 198.18.1.1/24
exit
ip route 10.2.0.0/24 198.18.1.2
access-list 100 permit ip 10.1.0.0 0.0.0.255 10.2.0.0 0.0.0.255
crypto isakmp policy 10
encryption aes 256
hash sha256
authentication pre-share
group 14
lifetime 3600
exit
crypto isakmp key SECRET address 198.18.1.2
crypto ipsec transform-set TS esp-aes 256 esp-sha256-hmac
mode tunnel
exit
crypto map CM 10 ipsec-isakmp
set peer 198.18.1.2
set transform-set TS
match address 100
exit
interface eth2
crypto map CM
end""".split('\n')
out = b''
if mode in ('all', 'narrow'):
    os.write(fd, ('\r'.join(lines) + '\r').encode()); out += quiet()
elif mode == 'chunk':
    for i in range(0, len(lines), 3):
        os.write(fd, ('\r'.join(lines[i:i + 3]) + '\r').encode()); out += rd(1.5)
    out += quiet()
else:
    for l in lines:
        os.write(fd, (l + '\r').encode()); out += rd(0.6)
    out += quiet()
txt = re.sub(r'\x1b\[[0-9;?]*[A-Za-z]', '', out.decode(errors='replace')).replace('\r', '')
os.write(fd, b'show running-config\r'); run = quiet(15, 2.0)
unknown = txt.count('% Unknown command')
crypto = b'crypto map CM 10' in run and b'crypto isakmp policy 10' in run
modes = all(m in txt for m in ('(config-isakmp)#', '(cfg-crypto-trans)#', '(config-crypto-map)#'))
sep = sum(1 for l in txt.split('\n') if re.search(r'#.*#', l))   # 1 行に、プロンプトが 2 回出ていたら、改行が抜けている
print(f'{unknown} {sep} {int(crypto)} {int(modes)}')
PY
)
  read -r U S C M <<< "$res"
  chk "$mode：Unknown command が出ない" '[ "${U:-9}" = 0 ]'
  chk "$mode：コマンドごとに改行される（1 行にプロンプトが 2 つ出ない）" '[ "${S:-9}" = 0 ]'
  chk "$mode：running-config に crypto の設定が入る" '[ "${C:-0}" = 1 ]'
  chk "$mode：独自のモードのプロンプト（isakmp・transform-set・crypto-map）が出る" '[ "${M:-0}" = 1 ]'
  docker restart ps-r >/dev/null; sleep 8
done
echo "== 結果: OK $PASS / NG $FAIL"
