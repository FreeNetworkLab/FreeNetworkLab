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
        if len(w) >= 4 and w[0].isdigit() and ':' not in w[2]:   # IPv6 の貸出（DHCPv6）は parse_leases6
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


# ---- DHCPv6（ipv6 dhcp pool、2026-12-10〜。L3 スイッチ・ルーター。Kea の kea-dhcp6）----
# 設定（cfg['dhcp6']）：
#   {'pools': {名前: {'prefix': '2001:db8:1::/64', 'dns': [ipv6, …], 'domain': 名前, 'lease_hours': 24, 'pd_pool': ローカルプール名}},
#    'local_pools': {名前: {'prefix': '2001:db8:100::/40', 'len': 48}}}      ← ipv6 local pool 名前 プレフィックス 割り当ての長さ
# 適用：SVI・ルーテッドポートの dhcp6_server（ipv6 dhcp server 名前）。リレー：dhcp6_relay（ipv6 dhcp relay destination）
# prefix があるプールは、そのプレフィックスのアドレスを貸す（ステートフル）。無ければ、DNS などの情報だけを渡す（ステートレス。
# サブネットはインターフェースのアドレスから取る）。pd_pool があれば、プレフィックスの委任（IA_PD）もする。
# RA の M・O フラグは、Cisco と同じく自動では付けない（ipv6 nd managed-config-flag・other-config-flag）

POOL6_COMMANDS = {
    'address': ('IPv6 address allocation', 'prefix X:X::/N [lifetime <seconds>|infinite]'),
    'prefix-delegation': ('IPv6 prefix delegation', 'pool NAME [lifetime <seconds>|infinite]'),
    'dns-server': ('DNS servers', 'X:X::X ...'),
    'domain-name': ('Domain name', 'WORD'),
}
POOL6_RANGE_SIZE = 0x100   # 貸すアドレスの数。プレフィックスの先頭から 0x100 の次から


def _ip6(text):
    try:
        if ':' not in text or '/' in text or '%' in text:
            raise ValueError
        return str(ipaddress.IPv6Address(text))
    except ValueError:
        raise DhcpError("% Invalid input detected at '^' marker.")


def parse_local_pool(tokens):
    """ipv6 local pool 名前 X:X::/長さ 割り当ての長さ の、名前の後ろ。{'prefix', 'len'}"""
    if len(tokens) < 2:
        raise DhcpError('% Incomplete command.')
    if len(tokens) > 2 or not tokens[1].isdigit():
        raise DhcpError("% Invalid input detected at '^' marker.")
    try:
        net = ipaddress.IPv6Network(tokens[0], strict=True)
    except ValueError:
        raise DhcpError('% Invalid prefix')
    n = int(tokens[1])
    if net.is_link_local or net.is_multicast or not net.prefixlen < n <= 128 or n - net.prefixlen > 16:
        raise DhcpError('% Invalid assigned prefix length (must be longer than the pool prefix, at most 16 bits longer)')
    return {'prefix': str(net), 'len': n}


def _lifetime_hours(word):
    return 24 * 365 if word.lower() == 'infinite' else max(1, int(word) // 3600)


def apply_pool6_command(pool, word, args, negate=False, local_pools=None):
    """DHCPv6 のプールのモードの1行を反映する。word は完全な名前。誤りは DhcpError。local_pools：ipv6 local pool の名前の集まり（無ければ確かめない）"""
    if negate:
        pool.pop({'address': 'prefix', 'prefix-delegation': 'pd_pool', 'dns-server': 'dns', 'domain-name': 'domain'}[word], None)
        if word == 'address':
            pool.pop('lease_hours', None)
        return
    if word == 'address':
        if not args or args[0].lower() != 'prefix':
            raise DhcpError('% Incomplete command.' if not args else "% Invalid input detected at '^' marker.")
        if len(args) < 2:
            raise DhcpError('% Incomplete command.')
        try:
            net = ipaddress.IPv6Network(args[1], strict=True)
        except ValueError:
            raise DhcpError('% Invalid prefix')
        if not 16 <= net.prefixlen <= 112 or net.is_link_local or net.is_multicast:
            raise DhcpError('% Invalid prefix length')
        pool['prefix'] = str(net)
        if len(args) > 2:
            if args[2].lower() != 'lifetime' or len(args) < 4 or not (args[3].isdigit() or args[3].lower() == 'infinite'):
                raise DhcpError("% Invalid input detected at '^' marker.")
            pool['lease_hours'] = _lifetime_hours(args[3])
    elif word == 'prefix-delegation':
        if not args or args[0].lower() != 'pool':
            raise DhcpError('% Incomplete command.' if not args else "% Invalid input detected at '^' marker.")
        if len(args) < 2:
            raise DhcpError('% Incomplete command.')
        if local_pools is not None and args[1] not in local_pools:
            raise DhcpError(f'% Local pool {args[1]} is not defined (ipv6 local pool …)')
        pool['pd_pool'] = args[1]
        if len(args) > 2:
            if args[2].lower() != 'lifetime' or len(args) < 4 or not (args[3].isdigit() or args[3].lower() == 'infinite'):
                raise DhcpError("% Invalid input detected at '^' marker.")
            pool['lease_hours'] = _lifetime_hours(args[3])
    elif word == 'dns-server':
        if not args or len(args) > DNS_MAX:
            raise DhcpError('% Incomplete command.' if not args else '% Too many DNS servers')
        pool['dns'] = [_ip6(a) for a in args]
    elif word == 'domain-name':
        if len(args) != 1 or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9.-]{0,252}', args[0]):
            raise DhcpError('% Incomplete command.' if not args else "% Invalid input detected at '^' marker.")
        pool['domain'] = args[0]
    else:
        raise DhcpError("% Invalid input detected at '^' marker.")


def pool6_lines(name, p):
    out = [f'ipv6 dhcp pool {name}']
    h = p.get('lease_hours')
    life = f' lifetime {int(h) * 3600} {int(h) * 3600}' if h and int(h) != LEASE_HOURS_DEFAULT else ''
    if p.get('prefix'):
        out.append(f' address prefix {p["prefix"]}{life}')
    if p.get('pd_pool'):
        out.append(f' prefix-delegation pool {p["pd_pool"]}{life}')
    if p.get('dns'):
        out.append(' dns-server ' + ' '.join(p['dns']))
    if p.get('domain'):
        out.append(f' domain-name {p["domain"]}')
    return out


def config_lines6(dhcp6):
    """running-config のグローバルな行（ローカルプールのあとにプール）"""
    out = []
    for name in sorted(dhcp6.get('local_pools', {})):
        lp = dhcp6['local_pools'][name]
        out.append(f'ipv6 local pool {name} {lp["prefix"]} {lp["len"]}')
    if out:
        out.append('!')
    for name in sorted(dhcp6.get('pools', {})):
        out += pool6_lines(name, dhcp6['pools'][name])
        out.append('!')
    return out


def render_kea6(dhcp6, bindings, iface_prefix, lease_file, global_addrs=None):
    """kea-dhcp6 の設定（JSON の文字列）。bindings：[(デバイス, プール名)]。iface_prefix：{デバイス: 'プレフィックス/長さ'}（ステートレスのサブネットに使う）。global_addrs：{デバイス: [グローバルなアドレス]}（リレーからの通信を受ける）。
    配るものが無ければ ''"""
    import json
    pools = dhcp6.get('pools', {})
    local = dhcp6.get('local_pools', {})
    subnets, devs, seen = [], [], {}
    for dev, name in sorted(bindings, key=lambda b: (b[1], b[0])):
        p = pools.get(name)
        if not p:
            continue
        prefix = p.get('prefix') or iface_prefix.get(dev)
        if not prefix:
            continue
        if dev not in devs:
            devs.append(dev)
        if prefix in seen:
            continue
        seen[prefix] = True
        net = ipaddress.IPv6Network(prefix, strict=False)
        valid = int(p.get('lease_hours', LEASE_HOURS_DEFAULT)) * 3600
        sub = {'id': len(subnets) + 1, 'subnet': str(net), 'valid-lifetime': valid, 'preferred-lifetime': valid // 2, 'pools': [], 'pd-pools': [], 'option-data': []}
        # 直接つながったクライアントのサブネットは、受けたインターフェースで選ばれる（Kea はアドレスの範囲では選ばない）。
        # リレー越しのクライアントは、link-address がサブネットの範囲に入ることで選ばれる（interface に関わらない）
        if prefix == iface_prefix.get(dev):
            sub['interface'] = dev
        if p.get('prefix') and net.prefixlen <= 112:
            start = ipaddress.IPv6Address(int(net.network_address) + POOL6_RANGE_SIZE)
            end = ipaddress.IPv6Address(int(net.network_address) + 2 * POOL6_RANGE_SIZE - 1)
            sub['pools'].append({'pool': f'{start} - {end}'})
        lp = local.get(p.get('pd_pool') or '')
        if lp:
            lnet = ipaddress.IPv6Network(lp['prefix'])
            sub['pd-pools'].append({'prefix': str(lnet.network_address), 'prefix-len': lnet.prefixlen, 'delegated-len': lp['len']})
        if p.get('dns'):
            sub['option-data'].append({'name': 'dns-servers', 'data': ', '.join(p['dns'])})
        if p.get('domain'):
            sub['option-data'].append({'name': 'domain-search', 'data': p['domain']})
        subnets.append(sub)
    if not subnets:
        return ''
    # インターフェース名だけでは、リンクローカルと ff02::1:2 にしか待ち受けない。リレーは、サーバーのグローバルアドレスへ、ユニキャストで送ってくる
    # ので、そのアドレスでも待ち受ける（名前/アドレスの書き方）。アドレスが無いうちは、名前だけ
    listen = []
    for d in devs:
        listen.append(d)
        for a in (global_addrs or {}).get(d, []):
            listen.append(f'{d}/{a}')
    conf = {'Dhcp6': {
        'interfaces-config': {'interfaces': listen, 're-detect': True},
        'lease-database': {'type': 'memfile', 'persist': True, 'name': lease_file, 'lfc-interval': 3600},
        'subnet6': subnets,
        'loggers': [{'name': 'kea-dhcp6', 'output_options': [{'output': 'stderr'}], 'severity': 'WARN'}],
    }}
    return json.dumps(conf, indent=1) + '\n'


def parse_leases6(text, now=None):
    """Kea の memfile の CSV（address,duid,valid_lifetime,expire,subnet_id,pref_lifetime,lease_type,iaid,prefix_len,…,hwaddr,state）。
    期限内の貸出 [{'ip', 'duid', 'expire', 'type': 'NA'|'PD', 'iaid', 'plen'}]（同じアドレスは、あとの行が勝つ）"""
    import time
    now = time.time() if now is None else now
    by = {}
    for line in text.splitlines():
        w = line.split(',')
        if len(w) < 9 or w[0] == 'address' or not w[3].isdigit():
            continue
        by[(w[0], w[8] if w[6] == '2' else '')] = w
    rows = []
    for w in by.values():
        if int(w[3]) <= now or (len(w) > 13 and w[13] not in ('', '0')):
            continue
        rows.append({'ip': w[0], 'duid': w[1], 'expire': int(w[3]), 'type': 'PD' if w[6] == '2' else 'NA', 'iaid': w[7], 'plen': int(w[8]) if w[8].isdigit() else 0})
    return sorted(rows, key=lambda r: (r['type'], int(ipaddress.IPv6Address(r['ip']))))


def show_binding6(leases_text, now=None):
    import time
    out = []
    for r in parse_leases6(leases_text, now):
        out.append(f'Client: {r["duid"].upper()}')
        out.append(f'  DUID: {r["duid"].upper()}')
        out.append('  Username : unassigned')
        exp = time.strftime('%b %d %Y %I:%M %p', time.localtime(r['expire']))
        if r['type'] == 'NA':
            out.append(f'  IA NA: IA ID 0x{int(r["iaid"]) & 0xFFFFFFFF:08X}')
            out.append(f'    Address: {ipaddress.IPv6Address(r["ip"]).compressed.upper()}')
        else:
            out.append(f'  IA PD: IA ID 0x{int(r["iaid"]) & 0xFFFFFFFF:08X}')
            out.append(f'    Prefix: {ipaddress.IPv6Address(r["ip"]).compressed.upper()}/{r["plen"]}')
        out.append(f'            expires at {exp}')
    return '\n'.join(out) if out else 'No DHCPv6 bindings.'


def show_pool6(dhcp6, bindings, leases_text, only=None):
    pools = dhcp6.get('pools', {})
    local = dhcp6.get('local_pools', {})
    names = [only] if only else sorted(pools)
    if only and only not in pools:
        return f'% Pool {only} is not found'
    if not names:
        return 'No DHCPv6 pools.'
    leases = parse_leases6(leases_text)
    out = []
    for name in names:
        p = pools[name]
        out.append(f'DHCPv6 pool: {name}')
        if p.get('prefix'):
            net = ipaddress.IPv6Network(p['prefix'])
            used = [x for x in leases if x['type'] == 'NA' and ipaddress.IPv6Address(x['ip']) in net]
            out.append(f'  Address allocation prefix: {str(net).upper()}')
            out.append(f'  Active clients: {len(used)}')
        else:
            out.append('  Stateless (no address allocation)')
        lp = local.get(p.get('pd_pool') or '')
        if lp:
            lnet = ipaddress.IPv6Network(lp['prefix'])
            used = [x for x in leases if x['type'] == 'PD' and ipaddress.IPv6Address(x['ip']) in lnet]
            out.append(f'  Prefix delegation: {p["pd_pool"]} ({str(lnet).upper()}, /{lp["len"]} each), active: {len(used)}')
        for a in p.get('dns', []):
            out.append(f'  DNS server: {ipaddress.IPv6Address(a).compressed.upper()}')
        if p.get('domain'):
            out.append(f'  Domain name: {p["domain"]}')
        out.append('  Interfaces: ' + (', '.join(d for d, n in sorted(bindings) if n == name) or '(none)'))
    return '\n'.join(out)


def show_local_pool(dhcp6, leases_text, only=None):
    local = dhcp6.get('local_pools', {})
    names = [only] if only else sorted(local)
    if only and only not in local:
        return f'% Pool {only} is not found'
    if not names:
        return 'No IPv6 local pools.'
    leases = parse_leases6(leases_text)
    out = []
    for name in names:
        lp = local[name]
        lnet = ipaddress.IPv6Network(lp['prefix'])
        total = 2 ** (lp['len'] - lnet.prefixlen)
        used = [x for x in leases if x['type'] == 'PD' and ipaddress.IPv6Address(x['ip']) in lnet]
        out.append('Pool                  Prefix                                       Free   In use')
        out.append(f'{name:<21} {str(lnet).upper() + "/" + str(lp["len"]):<44} {total - len(used):<6} {len(used)}')
    return '\n'.join(out)
