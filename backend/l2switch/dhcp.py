"""DHCP サーバー（Cisco 風の ip dhcp pool）の解釈と、dnsmasq の設定への変換（2026-12-08〜。ルーター・L3 スイッチで共通に使う）

コンテナの外でもテストできる純粋な関数だけを置く。サーバーノード（backend/server/svcli.py）の DHCP と、書き方と動きを揃えてある。

設定（cfg['dhcp']）：
  {'excluded': [[先頭, 末尾], …],
   'pools': {名前: {'network': '10.0.10.0/24', 'router': ip, 'dns': [ip, …], 'domain': 名前, 'lease_hours': 24}}}
"""
import ipaddress
import re

LEASE_HOURS_DEFAULT = 24
DNS_MAX = 8


class DhcpError(Exception):
    pass


def _ip(text):
    try:
        if not re.fullmatch(r'\d+\.\d+\.\d+\.\d+', text):
            raise ValueError
        return str(ipaddress.IPv4Address(text))
    except ValueError:
        raise DhcpError("% Invalid input detected at '^' marker.")


def _mask_prefix(mask):
    m = int(ipaddress.IPv4Address(mask))
    bits = bin(m)[2:].zfill(32)
    if '01' in bits:
        return None
    return bits.count('1')


def parse_network(tokens):
    """network A.B.C.D M.M.M.M | A.B.C.D/N の後ろ。'10.0.10.0/24'"""
    try:
        if len(tokens) == 2:
            p = _mask_prefix(_ip(tokens[1]))
            if p is None:
                raise ValueError
            net = ipaddress.ip_network(f'{_ip(tokens[0])}/{p}', strict=False)
        elif len(tokens) == 1 and '/' in tokens[0]:
            net = ipaddress.ip_network(tokens[0], strict=False)
        else:
            raise DhcpError('% Incomplete command.' if not tokens else "% Invalid input detected at '^' marker.")
    except ValueError:
        raise DhcpError('% Invalid network or mask')
    if net.version != 4 or not 8 <= net.prefixlen <= 30:
        raise DhcpError('% Invalid network or mask')
    return str(net)


def parse_excluded(tokens):
    """ip dhcp excluded-address A [B] の後ろ。[A, B]"""
    if not 1 <= len(tokens) <= 2:
        raise DhcpError('% Incomplete command.' if not tokens else "% Invalid input detected at '^' marker.")
    a = _ip(tokens[0])
    b = _ip(tokens[1]) if len(tokens) == 2 else a
    if int(ipaddress.IPv4Address(b)) < int(ipaddress.IPv4Address(a)):
        raise DhcpError('% Start address must be lower than the end address')
    return [a, b]


POOL_COMMANDS = {
    # 名前: (説明, 引数の説明)
    'network': ('Network number and mask', 'A.B.C.D A.B.C.D | A.B.C.D/nn'),
    'default-router': ('Default routers', 'A.B.C.D'),
    'dns-server': ('DNS servers', 'A.B.C.D ...'),
    'domain-name': ('Domain name', 'WORD'),
    'lease': ('Address lease time', '<0-365> [<0-23>] (days hours)'),
}


def apply_pool_command(pool, word, args, negate=False):
    """プールのモードの1行（network …・default-router … など）を pool に反映する。word は完全な名前。誤りは DhcpError"""
    if negate:
        key = {'network': 'network', 'default-router': 'router', 'dns-server': 'dns', 'domain-name': 'domain', 'lease': 'lease_hours'}[word]
        pool.pop(key, None)
        return
    if word == 'network':
        pool['network'] = parse_network(args)
    elif word == 'default-router':
        if len(args) != 1:
            raise DhcpError('% Incomplete command.' if not args else "% Invalid input detected at '^' marker.")
        pool['router'] = _ip(args[0])
    elif word == 'dns-server':
        if not args or len(args) > DNS_MAX:
            raise DhcpError('% Incomplete command.' if not args else '% Too many DNS servers')
        pool['dns'] = [_ip(a) for a in args]
    elif word == 'domain-name':
        if len(args) != 1 or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9.-]{0,252}', args[0]):
            raise DhcpError('% Incomplete command.' if not args else "% Invalid input detected at '^' marker.")
        pool['domain'] = args[0]
    elif word == 'lease':
        if not 1 <= len(args) <= 2 or not all(a.isdigit() for a in args):
            raise DhcpError('% Incomplete command.' if not args else "% Invalid input detected at '^' marker.")
        days, hours = int(args[0]), int(args[1]) if len(args) == 2 else 0
        if days > 365 or hours > 23 or days * 24 + hours == 0:
            raise DhcpError("% Invalid input detected at '^' marker.")
        pool['lease_hours'] = days * 24 + hours
    else:
        raise DhcpError("% Invalid input detected at '^' marker.")


# ---- running-config ----

def pool_lines(name, p):
    out = [f'ip dhcp pool {name}']
    if p.get('network'):
        net = ipaddress.ip_network(p['network'])
        out.append(f' network {net.network_address} {net.netmask}')
    if p.get('router'):
        out.append(f' default-router {p["router"]}')
    if p.get('dns'):
        out.append(' dns-server ' + ' '.join(p['dns']))
    if p.get('domain'):
        out.append(f' domain-name {p["domain"]}')
    h = int(p.get('lease_hours', LEASE_HOURS_DEFAULT))
    if h != LEASE_HOURS_DEFAULT:
        out.append(f' lease {h // 24} {h % 24}' if h % 24 else f' lease {h // 24}')
    return out


def config_lines(dhcp):
    """running-config のグローバルな行（除外のあとにプール）"""
    out = []
    for a, b in dhcp.get('excluded', []):
        out.append(f'ip dhcp excluded-address {a}' + (f' {b}' if b != a else ''))
    if out:
        out.append('!')
    for name in sorted(dhcp.get('pools', {})):
        out += pool_lines(name, dhcp['pools'][name])
        out.append('!')
    return out


# ---- dnsmasq ----

def free_ranges(net, excluded):
    """ネットワークのホストアドレスから、除外を引いた、つながった範囲 [(先頭, 末尾)]（整数）"""
    lo, hi = int(net.network_address) + 1, int(net.broadcast_address) - 1
    segs = [(lo, hi)]
    for a, b in sorted(excluded):
        nxt = []
        for s, e in segs:
            if b < s or a > e:
                nxt.append((s, e))
                continue
            if a > s:
                nxt.append((s, a - 1))
            if b < e:
                nxt.append((b + 1, e))
        segs = nxt
    return segs


def render_dnsmasq(dhcp, own_addresses, lease_file, except_interfaces=('lo', 'eth0')):
    """dnsmasq の設定（DHCP だけ。DNS は止める）。配るプールが無ければ ''"""
    pools = [(n, p) for n, p in sorted(dhcp.get('pools', {}).items()) if p.get('network')]
    if not pools:
        return ''
    o = ['# FNL が生成する。手で編集しない（ip dhcp pool で設定する）',
         'keep-in-foreground', 'port=0', 'bind-dynamic', 'dhcp-authoritative', f'dhcp-leasefile={lease_file}']
    o += [f'except-interface={i}' for i in except_interfaces]
    ex = [(int(ipaddress.IPv4Address(a)), int(ipaddress.IPv4Address(b))) for a, b in dhcp.get('excluded', [])]
    ex += [(int(ipaddress.IPv4Address(x)),) * 2 for x in own_addresses]
    for name, p in pools:
        net = ipaddress.ip_network(p['network'])
        mine = ex + ([(int(ipaddress.IPv4Address(p['router'])),) * 2] if p.get('router') else [])
        lease = f'{int(p.get("lease_hours", LEASE_HOURS_DEFAULT))}h'
        for s, e in free_ranges(net, mine):
            o.append(f'dhcp-range=set:{name},{ipaddress.IPv4Address(s)},{ipaddress.IPv4Address(e)},{net.netmask},{lease}')
        # 設定していない項目は送らない（dnsmasq の既定は、自分を送る）
        o.append(f'dhcp-option=tag:{name},option:router' + (f',{p["router"]}' if p.get('router') else ''))
        o.append(f'dhcp-option=tag:{name},option:dns-server' + (',' + ','.join(p['dns']) if p.get('dns') else ''))
        if p.get('domain'):
            o.append(f'dhcp-option=tag:{name},option:domain-name,{p["domain"]}')
    return '\n'.join(o) + '\n'


# ---- 表示 ----

def parse_leases(text):
    """dnsmasq の leases ファイル（期限 MAC IP 名前 クライアントID）。[{'expiry', 'mac', 'ip', 'name'}]"""
    rows = []
    for line in text.splitlines():
        w = line.split()
        if len(w) >= 4 and w[0].isdigit():
            rows.append({'expiry': int(w[0]), 'mac': w[1].lower(), 'ip': w[2], 'name': w[3]})
    return sorted(rows, key=lambda r: int(ipaddress.IPv4Address(r['ip'])))


def _cisco_mac(mac):
    h = mac.replace(':', '')
    return '01' + h if len(h) == 12 else h


def show_binding(leases_text, now):
    import time
    out = ['Bindings from all pools not associated with VRF:',
           f'{"IP address":<18}{"Client-ID/":<26}{"Lease expiration":<26}Type',
           f'{"":<18}{"Hardware address/":<26}',
           f'{"":<18}{"User name":<26}']
    for r in parse_leases(leases_text):
        exp = 'Infinite' if r['expiry'] == 0 else time.strftime('%b %d %Y %I:%M %p', time.localtime(r['expiry']))
        out.append(f'{r["ip"]:<18}{_cisco_mac(r["mac"]):<26}{exp:<26}Automatic')
    return '\n'.join(out)


def show_pool(dhcp, leases_text, only=None):
    pools = dhcp.get('pools', {})
    names = [only] if only else sorted(pools)
    if only and only not in pools:
        return f'% Pool {only} is not found'
    if not names:
        return 'No DHCP pools.'
    leases = parse_leases(leases_text)
    out = []
    for name in names:
        p = pools[name]
        out.append(f'Pool {name} :')
        if not p.get('network'):
            out.append(' (no network configured)')
            continue
        net = ipaddress.ip_network(p['network'])
        used = [x for x in leases if ipaddress.IPv4Address(x['ip']) in net]
        total = max(net.num_addresses - 2, 0)
        out.append(f' Total addresses                : {total}')
        out.append(f' Leased addresses               : {len(used)}')
        out.append(f' Network                        : {net.network_address} {net.netmask}')
        out.append(f' Default router                 : {p.get("router", "(none)")}')
        out.append(f' DNS servers                    : {" ".join(p.get("dns", [])) or "(none)"}')
        h = int(p.get('lease_hours', LEASE_HOURS_DEFAULT))
        out.append(f' Lease                          : {h // 24} days {h % 24} hours')
    return '\n'.join(out)
