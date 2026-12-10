"""経路表（show ip route・show ipv6 route）の見せ方（ルーター・L3 スイッチで共通。2026-12-10〜）

コンテナの管理用インターフェース（eth0）の経路（Docker が付ける既定経路・接続した経路・自分のアドレス）は、FRR がカーネルから拾って、
経路表に出してしまう。授業で見せたいのは、ラボのネットワークの経路だけなので、表示のときに eth0 の行を隠す（カーネルの経路は変えない）。
"""
import re

MGMT_DEVICES = ('eth0',)


def hide_mgmt_routes(text):
    """vtysh の経路表の出力から、管理用インターフェースの行を除く"""
    pattern = re.compile(r'(?:,|\s)(?:' + '|'.join(MGMT_DEVICES) + r')(?:,|\s|$)')
    out = []
    for line in text.splitlines():
        if pattern.search(line) and re.match(r'^[A-Za-z>*\s]{2,8}\S|^\s+\*?\s*via ', line):
            continue
        out.append(line)
    return '\n'.join(out) + ('\n' if text.endswith('\n') else '')


def is_route_command(command):
    """show ip route …・show ipv6 route … か"""
    w = command.split()
    return len(w) >= 3 and w[0] == 'show' and w[1] in ('ip', 'ipv6') and w[2] == 'route'
