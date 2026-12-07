"""サーバーのノード（fnl/server）の、小さなサービス（2026-12-02〜）。Python の標準ライブラリだけ。

  syslog の受信（UDP 514）：届いた行を、facility・severity に分けて、ファイルに追記する
  TFTP サーバー（UDP 69）：読み出しと書き込み（スイッチ・ルーターの設定のバックアップ先）。busybox の tftpd は、inetd が要るので使わない

`svcli --service syslog|tftp` が、これを動かす（エージェントが起動する）。
"""
import os
import socket
import struct
import sys
import threading
import time

# ---- syslog ----
FACILITIES = ['kern', 'user', 'mail', 'daemon', 'auth', 'syslog', 'lpr', 'news', 'uucp', 'cron', 'authpriv', 'ftp',
              'ntp', 'security', 'console', 'solaris-cron', 'local0', 'local1', 'local2', 'local3', 'local4',
              'local5', 'local6', 'local7']
SEVERITIES = ['emerg', 'alert', 'crit', 'err', 'warning', 'notice', 'info', 'debug']


def parse_syslog(data, addr, now=None):
    """UDP で届いた1通を、記録する1行にする：`2026-12-02 12:00:00 10.0.10.1 local7.notice 本文`。

    先頭の `<PRI>`（PRI＝facility×8＋severity）を分解する。RFC 3164（Cisco・Linux）も RFC 5424 も、本文はそのまま残す。
    `<PRI>` が無い・壊れているときは、`user.notice` として、行をそのまま残す（捨てない）。複数行は、1行にまとめる
    """
    text = data.decode('utf-8', errors='replace').replace('\x00', '').strip()
    text = ' '.join(text.split('\n'))
    fac, sev = 'user', 'notice'
    if text.startswith('<'):
        end = text.find('>')
        if 2 <= end <= 4 and text[1:end].isdigit() and int(text[1:end]) < 192:
            pri = int(text[1:end])
            fac, sev = FACILITIES[pri // 8], SEVERITIES[pri % 8]
            text = text[end + 1:]
            if text[:2] in ('1 ', '2 ') and text[0].isdigit():   # RFC 5424 の版（`<34>1 2026-…`）は、本文に含めない
                text = text[2:]
    stamp = time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(now if now is not None else time.time()))
    return f'{stamp} {addr[0]} {fac}.{sev} {text.strip()}'.rstrip()


def trim_file(path, max_bytes=2_000_000, keep_lines=3000):
    """記録が大きくなりすぎたら、新しい方の行だけ残す"""
    try:
        if os.path.getsize(path) <= max_bytes:
            return
        with open(path, errors='replace') as f:
            lines = f.readlines()[-keep_lines:]
        with open(path, 'w') as f:
            f.writelines(lines)
    except OSError:
        pass


def syslog_receiver(path, port=514, bind='0.0.0.0', stop=None):
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind((bind, port))
    sock.settimeout(1.0)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    count = 0
    f = open(path, 'a', buffering=1)
    try:
        while not (stop and stop.is_set()):
            try:
                data, addr = sock.recvfrom(8192)
            except socket.timeout:
                continue
            f.write(parse_syslog(data, addr) + '\n')
            count += 1
            if count % 200 == 0:   # たまに、大きくなりすぎていないか見る
                f.close()
                trim_file(path)
                f = open(path, 'a', buffering=1)
    finally:
        f.close()
    sock.close()


# ---- TFTP（RFC 1350。オプション〔blksize など〕は無視して、512 バイトで送る） ----
RRQ, WRQ, DATA, ACK, ERROR = 1, 2, 3, 4, 5
BLOCK = 512
MAX_FILE = 16 * 1024 * 1024


def tftp_path(root, name):
    """要求のファイル名を、root の中の安全なパスにする。外に出る名前（`..`・絶対パス）は None"""
    name = name.replace('\\', '/').lstrip('/')
    if not name or '\x00' in name:
        return None
    full = os.path.realpath(os.path.join(root, name))
    base = os.path.realpath(root)
    if full != base and not full.startswith(base + os.sep):
        return None
    return None if full == base else full


def _err(sock, addr, code, msg):
    sock.sendto(struct.pack('!HH', ERROR, code) + msg.encode() + b'\x00', addr)


def tftp_serve_one(root, pkt, addr, allow_write=True, timeout=1.0):
    """1つの要求を、新しい UDP ソケット（相手ごとの TID）で処理する"""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.settimeout(timeout)
    try:
        sock.bind(('0.0.0.0', 0))
        op = struct.unpack('!H', pkt[:2])[0]
        parts = pkt[2:].split(b'\x00')
        if len(parts) < 2:
            return _err(sock, addr, 4, 'Illegal TFTP operation')
        path = tftp_path(root, parts[0].decode(errors='replace'))
        if path is None:
            return _err(sock, addr, 2, 'Access violation')
        if op == RRQ:
            try:
                with open(path, 'rb') as f:
                    data = f.read(MAX_FILE)
            except OSError:
                return _err(sock, addr, 1, 'File not found')
            blocks = [data[i:i + BLOCK] for i in range(0, len(data), BLOCK)]
            if not data or len(data) % BLOCK == 0:
                blocks.append(b'')
            for n, chunk in enumerate(blocks, 1):
                pkt_out = struct.pack('!HH', DATA, n & 0xFFFF) + chunk
                for _ in range(5):
                    sock.sendto(pkt_out, addr)
                    try:
                        ack, src = sock.recvfrom(1024)
                    except socket.timeout:
                        continue
                    if src == addr and len(ack) >= 4 and struct.unpack('!HH', ack[:4]) == (ACK, n & 0xFFFF):
                        break
                else:
                    return
        elif op == WRQ:
            if not allow_write:
                return _err(sock, addr, 2, 'Access violation')
            os.makedirs(os.path.dirname(path), exist_ok=True)
            sock.sendto(struct.pack('!HH', ACK, 0), addr)
            buf, n = bytearray(), 1
            while True:
                for _ in range(5):
                    try:
                        pk, src = sock.recvfrom(4 + 65536)
                    except socket.timeout:
                        sock.sendto(struct.pack('!HH', ACK, (n - 1) & 0xFFFF), addr)
                        continue
                    if src == addr and len(pk) >= 4:
                        o, b = struct.unpack('!HH', pk[:4])
                        if o == DATA and b == n & 0xFFFF:
                            break
                        if o == DATA and b == (n - 1) & 0xFFFF:
                            sock.sendto(struct.pack('!HH', ACK, b), addr)
                else:
                    return
                buf += pk[4:]
                if len(buf) > MAX_FILE:
                    return _err(sock, addr, 3, 'Disk full or allocation exceeded')
                if len(pk) - 4 < BLOCK:   # 最後のブロック：ファイルを書いてから、最後の ACK を返す
                    with open(path, 'wb') as f:
                        f.write(buf)
                    sock.sendto(struct.pack('!HH', ACK, n & 0xFFFF), addr)
                    break
                sock.sendto(struct.pack('!HH', ACK, n & 0xFFFF), addr)
                n += 1
        else:
            _err(sock, addr, 4, 'Illegal TFTP operation')
    except OSError:
        pass
    finally:
        sock.close()


def tftp_server(root, port=69, bind='0.0.0.0', stop=None, allow_write=True, ready=None):
    os.makedirs(root, exist_ok=True)
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind((bind, port))
    sock.settimeout(1.0)
    if ready is not None:
        ready.set()
    while not (stop and stop.is_set()):
        try:
            pkt, addr = sock.recvfrom(1024)
        except socket.timeout:
            continue
        if len(pkt) >= 4 and struct.unpack('!H', pkt[:2])[0] in (RRQ, WRQ):
            threading.Thread(target=tftp_serve_one, args=(root, pkt, addr, allow_write), daemon=True).start()
    sock.close()


if __name__ == '__main__':
    # 試験・調査用： python3 svsvc.py syslog FILE [PORT]  /  python3 svsvc.py tftp ROOT [PORT]
    which = sys.argv[1]
    if which == 'syslog':
        syslog_receiver(sys.argv[2], int(sys.argv[3]) if len(sys.argv) > 3 else 514)
    else:
        tftp_server(sys.argv[2], int(sys.argv[3]) if len(sys.argv) > 3 else 69)
