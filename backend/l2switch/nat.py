"""NAT（Cisco風のアドレス変換）の解釈とnftablesへの変換（2026-12-07〜。L3スイッチ・ルーターで共通に使う）

コンテナの外でもテストできる純粋な関数だけを置く（l3.py のプラグインが使う）。

設定（cfg['nat']）：
  {'pools': {名前: {'start': '203.0.113.10', 'end': '203.0.113.20', 'mask': '255.255.255.0'}},
   'rules': [静的 {'kind': 'static', 'proto': None|'tcp'|'udp', 'local': ip, 'lport': int|None, 'glob': ip, 'gport': int|None},
             一覧 {'kind': 'list', 'acl': ACLの名前, 'pool': 名前|None, 'iface': デバイス名|None, 'overload': bool}]}
インターフェース（cfg['svi'][N] と cfg['interfaces'][ethN]）：  nat に 'inside' | 'outside'

変換の作り：nftablesの表 ip fnl_nat（prerouting＝dnat、postrouting＝snat）。
  ・静的：外→内は dnat、内→外は snat（ポートの指定があれば、そのポートだけ）
  ・一覧（ip nat inside source list ACL …）：ACLが permit する送信元を、プールの範囲か、出口のインターフェースのアドレスに変える
  ・プール（overload なし＝動的NAT）は、近似：Linux には1対1で割り当てるプールが無く、overload と同じ動きになる（ポートが衝突した時だけ変える）
"""
import ipaddress

import acl

PROTOS = ('tcp', 'udp')
POOL_ADDRESSES_MAX = 256  # プールのアドレスをARPに答えさせる上限


class NatError(Exception):
    pass


def _ip(text):
    if not acl.is_ipv4(text):
        raise NatError("Invalid input detected at '^' marker.")
    return str(ipaddress.IPv4Address(text))


def _port(text):
    name = acl.PORT_NAMES.get(text.lower())
    if name is not None:
        return name
    if text.isdigit() and 1 <= int(text) <= 65535:
        return int(text)
    raise NatError("Invalid input detected at '^' marker.")


# ---- 解釈 ----

def parse_pool(tokens):
    """ip nat pool NAME START END (netmask MASK | prefix-length N) の NAME 以降。(名前, プール) を返す"""
    if len(tokens) < 5:
        raise NatError('Incomplete command.')
    name, start, end = tokens[0], _ip(tokens[1]), _ip(tokens[2])
    if tokens[3].lower() == 'netmask':
        mask = _ip(tokens[4])
        try:
            ipaddress.ip_network(f'{start}/{mask}', strict=False)
        except ValueError:
            raise NatError('% Invalid netmask')
    elif tokens[3].lower() == 'prefix-length' and tokens[4].isdigit() and 1 <= int(tokens[4]) <= 32:
        mask = str(ipaddress.ip_network(f'0.0.0.0/{int(tokens[4])}').netmask)
    else:
        raise NatError("Invalid input detected at '^' marker.")
    if len(tokens) > 5:
        raise NatError("Invalid input detected at '^' marker.")
    if int(ipaddress.IPv4Address(end)) < int(ipaddress.IPv4Address(start)):
        raise NatError('% Start address must be lower than the end address')
    return name, {'start': start, 'end': end, 'mask': mask}


def parse_source(tokens, resolve_iface):
    """ip nat inside source の後ろ。static [tcp|udp] LOCAL [LPORT] GLOBAL [GPORT] / list ACL (pool NAME | interface IF) [overload]
    resolve_iface(語のリスト) → (デバイス名, 使った語の数)。読めなければ None"""
    if not tokens:
        raise NatError('Incomplete command.')
    kind = tokens[0].lower()
    if kind == 'static':
        t = tokens[1:]
        proto = None
        if t and t[0].lower() in PROTOS:
            proto, t = t[0].lower(), t[1:]
        want = 4 if proto else 2
        if len(t) < want:
            raise NatError('Incomplete command.')
        if len(t) > want:
            raise NatError("Invalid input detected at '^' marker.")
        if proto:
            return {'kind': 'static', 'proto': proto, 'local': _ip(t[0]), 'lport': _port(t[1]), 'glob': _ip(t[2]), 'gport': _port(t[3])}
        return {'kind': 'static', 'proto': None, 'local': _ip(t[0]), 'lport': None, 'glob': _ip(t[1]), 'gport': None}
    if kind == 'list':
        if len(tokens) < 4:
            raise NatError('Incomplete command.')
        rule = {'kind': 'list', 'acl': tokens[1], 'pool': None, 'iface': None, 'overload': False}
        how = tokens[2].lower()
        rest = tokens[4:]
        if how == 'pool':
            rule['pool'] = tokens[3]
        elif how == 'interface':
            found = resolve_iface(tokens[3:])
            if found is None:
                raise NatError("Invalid input detected at '^' marker.")
            rule['iface'], used = found
            rest = tokens[3 + used:]
        else:
            raise NatError("Invalid input detected at '^' marker.")
        if rest:
            if len(rest) == 1 and rest[0].lower() == 'overload':
                rule['overload'] = True
            else:
                raise NatError("Invalid input detected at '^' marker.")
        return rule
    raise NatError("Invalid input detected at '^' marker.")


def rule_key(rule):
    """同じ設定を入れ直した時に置き換える単位"""
    if rule['kind'] == 'static':
        return ('static', rule['proto'], rule['local'], rule['lport'])
    return ('list', rule['acl'])


def format_rule(rule, iface_name=lambda dev: dev):
    """running-config の1行"""
    if rule['kind'] == 'static':
        if rule['proto']:
            return f'ip nat inside source static {rule["proto"]} {rule["local"]} {rule["lport"]} {rule["glob"]} {rule["gport"]}'
        return f'ip nat inside source static {rule["local"]} {rule["glob"]}'
    target = f'pool {rule["pool"]}' if rule['pool'] else f'interface {iface_name(rule["iface"])}'
    return f'ip nat inside source list {rule["acl"]} {target}' + (' overload' if rule['overload'] else '')


def config_lines(nat, iface_name=lambda dev: dev):
    """running-config のグローバルな行（プールのあとに規則）"""
    out = []
    for name in sorted(nat.get('pools', {})):
        p = nat['pools'][name]
        out.append(f'ip nat pool {name} {p["start"]} {p["end"]} netmask {p["mask"]}')
    out += [format_rule(r, iface_name) for r in nat.get('rules', [])]
    if out:
        out.append('!')
    return out


# ---- nftablesへの変換 ----

def _devs(devs):
    return '{ ' + ', '.join(f'"{d}"' for d in sorted(devs)) + ' }'


def _static_port(rule):
    return rule['proto'] and rule['lport'] is not None


def compile_nft(nat, acls, inside, outside, iface_addr=lambda dev: None):
    """nftablesのスクリプト。nat：cfg['nat']。inside／outside：デバイス名の集まり。
    iface_addr(dev)：デバイスのIPv4アドレス（interface 指定の一覧で、出口が持つアドレスに変える時に使う。無ければ masquerade）。何も要らなければ ''"""
    rules = nat.get('rules', [])
    inside, outside = sorted(inside), sorted(outside)
    if not rules or not inside or not outside:
        return ''
    pre, post, chains = [], [], []
    ins, outs = _devs(inside), _devs(outside)
    for rule in rules:
        if rule['kind'] != 'static':
            continue
        if _static_port(rule):
            port_g = f'{rule["proto"]} dport {rule["gport"]} '
            port_l = f'{rule["proto"]} sport {rule["lport"]} '
            pre.append(f'iifname {outs} ip daddr {rule["glob"]} {port_g}dnat to {rule["local"]}:{rule["lport"]}')
            post.append(f'iifname {ins} oifname {outs} ip saddr {rule["local"]} {port_l}snat to {rule["glob"]}:{rule["gport"]}')
        else:
            pre.append(f'iifname {outs} ip daddr {rule["glob"]} dnat to {rule["local"]}')
            post.append(f'iifname {ins} oifname {outs} ip saddr {rule["local"]} snat to {rule["glob"]}')
    n = 0
    for rule in rules:
        if rule['kind'] != 'list' or rule['acl'] not in acls:
            continue  # 存在しないACLを指す規則は何も変換しない（Ciscoと同じ）
        if rule['pool']:
            pool = nat.get('pools', {}).get(rule['pool'])
            if not pool:
                continue
            action = f'snat to {pool["start"]}' if pool['start'] == pool['end'] else f'snat to {pool["start"]}-{pool["end"]}'
        else:
            action = 'masquerade'
        n += 1
        chain = f'nat_rule_{n}'
        lines = [f'  chain {chain} {{']
        a = acls[rule['acl']]
        for entry in sorted(a['entries'], key=lambda e: e['seq']):
            conds, verdict = acl.nft_conditions(a['type'], entry)
            if verdict == 'permit':
                lines.append('    ' + ' '.join(conds + ['counter', action, f'comment "{rule["acl"]} {entry["seq"]}"']))
            else:
                lines.append('    ' + ' '.join(conds + ['return']))
        lines.append('  }')
        chains.append('\n'.join(lines))
        post.append(f'iifname {ins} oifname {outs} jump {chain}')
    if not pre and not post:
        return ''
    out = ['table ip fnl_nat {']
    out += chains
    out.append('  chain prerouting {\n    type nat hook prerouting priority dstnat; policy accept;')
    out += [f'    {x}' for x in pre]
    out.append('  }')
    out.append('  chain postrouting {\n    type nat hook postrouting priority srcnat; policy accept;')
    out += [f'    {x}' for x in post]
    out.append('  }')
    out.append('}')
    return '\n'.join(out) + '\n'


def global_addresses(nat):
    """外側のネットワークに見せるアドレス（静的の global と、使われているプールの範囲）。
    Linuxは、自分のアドレスにしかARPに答えないので、答えさせるアドレスとして使う"""
    out = set()
    pools_used = set()
    for r in nat.get('rules', []):
        if r['kind'] == 'static':
            out.add(r['glob'])
        elif r['pool']:
            pools_used.add(r['pool'])
    for name in pools_used:
        p = nat.get('pools', {}).get(name)
        if not p:
            continue
        a, b = int(ipaddress.IPv4Address(p['start'])), int(ipaddress.IPv4Address(p['end']))
        for i in range(a, min(b, a + POOL_ADDRESSES_MAX - 1) + 1):
            out.add(str(ipaddress.IPv4Address(i)))
    return out


# ---- 変換表（conntrack）----

def parse_conntrack(text):
    """conntrack -L -o extended の出力から、変換されている接続だけ取り出す。
    [{'proto', 'inside_global', 'inside_local', 'outside_local', 'outside_global'}]（アドレスは ip か ip:port）"""
    rows = []
    for line in text.splitlines():
        words = line.split()
        if len(words) < 4 or words[0] != 'ipv4':
            continue  # conntrack -L -o extended と /proc/net/nf_conntrack は、どちらも ipv4 2 tcp 6 … で始まる
        proto = words[2]
        orig, reply = {}, {}
        cur = orig
        for w in words[4:]:
            if '=' not in w:
                continue
            k, v = w.split('=', 1)
            if k not in ('src', 'dst', 'sport', 'dport', 'id'):
                continue
            if k in cur:
                if cur is reply:
                    break
                cur = reply
            cur[k] = v
        if not orig.get('src') or not reply.get('src'):
            continue

        def at(side, host, port):
            p = side.get(port) if port != 'id' else side.get('id')
            return f'{side[host]}:{p}' if p else side[host]

        sport, dport = ('sport', 'dport') if proto in PROTOS else ('id', 'id')
        if orig['src'] != reply['dst']:  # 内→外（snat）
            rows.append({'proto': proto, 'inside_global': at(reply, 'dst', dport), 'inside_local': at(orig, 'src', sport),
                         'outside_local': at(orig, 'dst', dport), 'outside_global': at(reply, 'src', sport)})
        elif orig['dst'] != reply['src']:  # 外→内（dnat）
            rows.append({'proto': proto, 'inside_global': at(orig, 'dst', dport), 'inside_local': at(reply, 'src', sport),
                         'outside_local': at(orig, 'src', sport), 'outside_global': at(orig, 'src', sport)})
    return rows


def show_translations(nat, conntrack_text):
    """show ip nat translations（Ciscoの列）。静的の設定は、使われていなくても --- で出る"""
    out = [f'{"Pro":<5}{"Inside global":<24}{"Inside local":<24}{"Outside local":<24}{"Outside global":<24}']
    for r in nat.get('rules', []):
        if r['kind'] != 'static':
            continue
        if _static_port(r):
            out.append(f'{r["proto"]:<5}{r["glob"] + ":" + str(r["gport"]):<24}{r["local"] + ":" + str(r["lport"]):<24}{"---":<24}{"---":<24}')
        else:
            out.append(f'{"---":<5}{r["glob"]:<24}{r["local"]:<24}{"---":<24}{"---":<24}')
    for r in parse_conntrack(conntrack_text):
        out.append(f'{r["proto"]:<5}{r["inside_global"]:<24}{r["inside_local"]:<24}{r["outside_local"]:<24}{r["outside_global"]:<24}')
    return '\n'.join(out)


def show_statistics(nat, inside, outside, conntrack_text):
    rows = parse_conntrack(conntrack_text)
    static = sum(1 for r in nat.get('rules', []) if r['kind'] == 'static')
    lines = [f'Total active translations: {len(rows) + static} ({static} static, {len(rows)} dynamic; {len(rows)} extended)',
             f'Outside interfaces: {", ".join(sorted(outside)) or "none"}',
             f'Inside interfaces: {", ".join(sorted(inside)) or "none"}']
    for r in nat.get('rules', []):
        if r['kind'] == 'list':
            target = f'pool {r["pool"]}' if r['pool'] else f'interface {r["iface"]}'
            lines.append(f'Dynamic mappings:\n-- Inside Source\n[Id: ] access-list {r["acl"]} {target}' + (' refcount 0 (overload)' if r['overload'] else ''))
    return '\n'.join(lines)
