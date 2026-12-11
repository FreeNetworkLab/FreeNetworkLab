"""L3スイッチの機能（swcliのプラグイン、2026-10-21〜。設計：設計メモ（非公開））

fnl/l3switch のイメージにだけ入れる。swcliは起動時に `import l3` し、無ければL2スイッチのまま動く。

段階1（このファイル）：
  ・ip routing / no ip routing（既定は no ip routing。実機のCatalystも ip routing を入れるまでL3スイッチとして動かない）
  ・SVI（interface vlan N）の間のルーティング、静的経路（ip route）、show ip route
  ・ルーテッドポート（no switchport ＋ ip address）

方針：入力の窓口は swcli、経路の計算役は同じコンテナのFRR（zebra・staticd）。静的経路は設定（running-config）に持ち、
エージェントがFRRに入れる（FRRの設定ファイルは起動のたびに作り直すだけで、保存先は startup.json の1か所のまま）。

段階2（OSPF。BGP・RIPも同じ仕組み）：
  ・router ospf / router bgp N / router rip のモードに入り、中のコマンドをFRRのvtyshに渡す（Cisco風の書き方は翻訳する）
  ・interface vlan N / ルーテッドポートの ip ospf … もFRRに渡す
  ・FRRの設定（router … と interface … の塊）は設定の frr キーに行のリストで持ち、FRRの起動のたびに frr.conf に書き戻す
  ・show ip ospf … / show ip bgp … / show ip protocols はvtyshの出力のまま

設定のキー（cfg）：
  ip_routing : true の時だけ経路制御を動かす
  frr        : FRRの設定の行（'router ospf'、' network 10.0.0.0/24 area 0'、'!' …）。FRRの show running-config から写す
  routes     : [{"net": "10.1.0.0/24", "nh": "10.0.0.2"}, …]
  interfaces[<ethN>]: {"routed": true, "address": "10.0.0.1/30"}   （ルーテッドポート）
"""
import ipaddress
import json
import os
import re
import subprocess
import time

import acl
import dhcp
import ipsec
import nat
import routeview

FRR_DAEMONS = '/etc/frr/daemons'
FRR_CONF = '/etc/frr/frr.conf'
FRR_VTYSH_CONF = '/etc/frr/vtysh.conf'
DHCP_CONF = '/run/fnl-dhcp.conf'
DHCP_LEASES = '/run/fnl-dhcp.leases'
KEA6_CONF = '/run/kea/fnl-dhcp6.conf'
KEA6_LEASES = '/var/lib/kea/fnl-dhcp6.leases'
FRR_INIT = '/usr/lib/frr/frrinit.sh'
NFT_TABLE = 'fnl_l3'
ROUTE_CHECK_SEC = 5
FRR_RETRY_SEC = 15
FRR_WAIT_SEC = 10
FRR_LOG = '/run/fnl-switch/frr-init.log'

NOT_ENABLED = 'Default gateway is not set'


# ---- IPv6（2026-12-10〜） ----
# 設定のキー：ipv6_routing（ipv6 unicast-routing）、routes6（ipv6 route）、
#   SVI・ルーテッドポートの下：addr6（['2001:db8::1/64', '2001:db8:1::/64 eui-64', 'fe80::1 link-local']）、ipv6_enable、ra_suppress
LINK_LOCAL_NET = ipaddress.IPv6Network('fe80::/10')


def parse_addr6(tokens):
    """ipv6 address の引数（X:X::X/長さ、X:X::/長さ eui-64、X:X::X link-local）を、保存する文字列にする。(文字列, エラー文)"""
    bad = "% Invalid input detected at '^' marker."
    if not tokens:
        return None, '% Incomplete command.'
    kind = tokens[1].lower() if len(tokens) > 1 else None
    if len(tokens) > 2 or kind not in (None, 'eui-64', 'link-local'):
        return None, bad
    text = tokens[0]
    try:
        if kind == 'link-local':
            if '/' in text:
                return None, bad
            ip = ipaddress.IPv6Address(text)
            if ip not in LINK_LOCAL_NET:
                return None, '% Invalid link-local address'
            return f'{ip} link-local', None
        if '/' not in text:
            return None, '% Incomplete command.'
        itf = ipaddress.IPv6Interface(text)
        if itf.ip.is_multicast or itf.ip.is_unspecified or itf.ip.is_loopback or itf.network.prefixlen == 0:
            return None, '% Invalid IPv6 address'
        if itf.ip in LINK_LOCAL_NET:
            return None, '% Link-local address needs the link-local keyword'
        if kind == 'eui-64':
            if itf.network.prefixlen > 64:
                return None, '% Prefix length must be 64 or less for EUI-64'
            return f'{itf.network} eui-64', None
        return f'{itf.ip}/{itf.network.prefixlen}', None
    except ValueError:
        return None, bad


def eui64_address(prefix_net, mac):
    """prefix（ネットワーク）に、MAC から作った EUI-64 の下位 64 ビットを付けた 'アドレス/長さ'"""
    b = bytearray(int(x, 16) for x in mac.split(':'))
    b[0] ^= 2
    low = int.from_bytes(bytes(b[:3]) + b'\xff\xfe' + bytes(b[3:]), 'big')
    net = ipaddress.IPv6Network(prefix_net)
    return f'{ipaddress.IPv6Address(int(net.network_address) | low)}/{net.prefixlen}'


def resolve_addr6(entry, mac):
    """保存した文字列を、カーネルに付ける 'アドレス/長さ' にする。MAC が分からない EUI-64 は None"""
    parts = entry.split()
    if len(parts) == 2 and parts[1] == 'link-local':
        return f'{parts[0]}/64'
    if len(parts) == 2:
        try:
            return eui64_address(parts[0], mac) if mac else None
        except ValueError:
            return None   # MAC を持たないデバイス（トンネル）
    return entry


def parse_route6(tokens, devices=None):
    """ipv6 route の引数 → ({'net','nh','if','ad'}, エラー文)。
    書き方：NET NH / NET NH IF / NET IF NH（Cisco）/ 末尾に距離。リンクローカルの次のホップは、インターフェースが要る。
    devices：使えるデバイス名の集まり（None なら確かめない）"""
    bad = "% Invalid input detected at '^' marker."
    if len(tokens) < 2:
        return None, '% Incomplete command.'
    try:
        net = ipaddress.IPv6Network(tokens[0], strict=True)
    except ValueError as e:
        return None, '% Inconsistent address and mask' if 'host bits' in str(e) else bad
    nh = dev = ad = None
    for t in join_vlan_names(tokens[1:]):
        if t.isascii() and t.isdigit():
            if ad is not None or nh is None and dev is None:
                return None, bad
            if not 1 <= int(t) <= 255:
                return None, bad
            ad = int(t)
            continue
        try:
            addr = ipaddress.IPv6Address(t)
        except ValueError:
            if dev is not None or ad is not None:
                return None, bad
            dev = t.lower() if re.fullmatch(r'(?i)vlan\d+', t) else t
            continue
        if nh is not None or ad is not None:
            return None, bad
        nh = addr
    if nh is None:
        return None, '% Incomplete command. Give the next hop (an IPv6 address).'
    if dev is not None and devices is not None and dev not in devices:
        return None, f'% Invalid interface {dev}'
    if nh in LINK_LOCAL_NET and dev is None:
        return None, '% A link-local next hop needs an interface (ipv6 route X:X::/N fe80::1 vlan10)'
    ent = {'net': str(net), 'nh': str(nh)}
    if dev:
        ent['if'] = dev
    if ad:
        ent['ad'] = ad
    return ent, None


def route6_key(r):
    return (r['net'], r['nh'], r.get('if'))


def route6_line(r):
    """running-config の書き方（Cisco：インターフェースは次のホップの前）"""
    dev = r.get('if')
    label = ('Vlan' + dev[4:]) if dev and dev.startswith('vlan') else dev
    return f'ipv6 route {r["net"]} ' + (f'{label} ' if label else '') + r['nh'] + (f' {r["ad"]}' if r.get('ad') else '')


def frr_route6_command(r):
    """FRR に渡す書き方"""
    return f'ipv6 route {r["net"]} {r["nh"]}' + (f' {r["if"]}' if r.get('if') else '') + (f' {r["ad"]}' if r.get('ad') else '')


def parse_net(ip, mask, mask_to_prefix, is_ipv4):
    """`ip route` の宛先とマスクを 'a.b.c.d/p' にする。ホスト部が立っていたらエラー文を返す"""
    prefix = mask_to_prefix(mask)
    if not is_ipv4(ip) or prefix is None:
        return None, '% Invalid input detected at \'^\' marker.'
    net = ipaddress.ip_network(f'{ip}/{prefix}', strict=False)
    if str(net.network_address) != ip:
        return None, '% Inconsistent address and mask'
    return str(net), None


def parse_net_cidr(prefix_text):
    """`ip route 10.0.0.0/24 …` の 'a.b.c.d/p' を検証して返す。ホスト部が立っていたらエラー文を返す"""
    ip, _, p = prefix_text.partition('/')
    net = ipaddress.ip_network(prefix_text, strict=False)
    if str(net.network_address) != ip:
        return None, '% Inconsistent address and mask'
    return str(net), None


# ---- Cisco風の書き方 ⇄ FRRの書き方（コンテナの外でもテストできる純粋な関数） ----

KEEP_PREFIXES = ('router ', 'interface ', 'route-map ', 'ip prefix-list ', 'ipv6 prefix-list ', 'ip as-path ', 'ip community-list ', 'bfd')  # access-list はACL（acl.py）の写しなので除く
ROUTER_PROTOCOLS = ('ospf', 'ospf6', 'ripng', 'bgp', 'rip')
SINGLE_LINE_PREFIXES = ('ip prefix-list ', 'ip as-path ', 'ip community-list ')


def wildcard_to_prefix(wildcard, is_ipv4, mask_to_prefix):
    """0.0.0.255 → 24（ワイルドカードマスク）。連続していなければ None"""
    if not is_ipv4(wildcard):
        return None
    inverse = '.'.join(str(255 - int(x)) for x in wildcard.split('.'))
    return mask_to_prefix(inverse)


def wildcard_or_mask_to_prefix(x, is_ipv4, mask_to_prefix):
    """OSPF の network のマスク部を /プレフィックス長 にする。Cisco 正式のワイルドカード（0.0.0.255）を優先し、
    それで解けなければ、親切のためサブネットマスク（255.255.255.0）としても受ける。どちらでもなければ None"""
    p = wildcard_to_prefix(x, is_ipv4, mask_to_prefix)
    return p if p is not None else (mask_to_prefix(x) if is_ipv4(x) else None)


def classful_prefix(ip):
    first = int(ip.split('.')[0])
    return 8 if first < 128 else 16 if first < 192 else 24


def prefix_to_mask(prefix):
    mask = (0xFFFFFFFF << (32 - prefix)) & 0xFFFFFFFF if prefix else 0
    return '.'.join(str((mask >> shift) & 255) for shift in (24, 16, 8, 0))


def prefix_to_wildcard(prefix):
    mask = (0xFFFFFFFF << (32 - prefix)) & 0xFFFFFFFF if prefix else 0
    inv = mask ^ 0xFFFFFFFF
    return '.'.join(str((inv >> shift) & 255) for shift in (24, 16, 8, 0))


def join_vlan_names(tokens):
    """['passive-interface', 'vlan', '10'] → [..., 'vlan10']（カーネルのデバイス名。swcliは 'vlan 10' と分けて渡す）"""
    out = []
    i = 0
    while i < len(tokens):
        if tokens[i].lower() == 'vlan' and i + 1 < len(tokens) and tokens[i + 1].isdigit():
            out.append(f'vlan{tokens[i + 1]}')
            i += 2
        else:
            out.append(tokens[i].lower() if re.fullmatch(r'(?i)vlan\d+', tokens[i]) else tokens[i])
            i += 1
    return out


def translate_router_command(proto, tokens, is_ipv4, mask_to_prefix):
    """router ospf/bgp/rip の中のコマンドを、FRRのコマンドにする。(コマンド, エラー文)"""
    negate = bool(tokens) and tokens[0].lower() == 'no'
    body = join_vlan_names(tokens[1:] if negate else tokens)
    if not body:
        return None, '% Incomplete command.'
    head = body[0].lower()
    if proto == 'ospf':
        if head == 'network' and len(body) >= 5 and body[3].lower() == 'area':
            if '/' in body[1]:
                pass  # FRRの書き方のまま
            else:
                prefix = wildcard_or_mask_to_prefix(body[2], is_ipv4, mask_to_prefix)
                if not is_ipv4(body[1]) or prefix is None:
                    return None, "% Invalid input detected at '^' marker."
                body = ['network', f'{body[1]}/{prefix}', 'area', body[4]]
        elif head == 'router-id':
            body = ['ospf', 'router-id'] + body[1:]
        elif head == 'redistribute':
            body = [t for t in body if t.lower() != 'subnets']
    elif proto == 'ospf6':
        if head == 'router-id':
            body = ['ospf6', 'router-id'] + body[1:]
    elif proto == 'bgp':
        if head == 'network' and len(body) >= 2 and '/' not in body[1]:
            # network 10.10.1.0 mask 255.255.255.0 → network 10.10.1.0/24（maskを省くとクラスフルだが、FRRにはその形が無いので断る）
            if len(body) < 4 or body[2].lower() != 'mask':
                return None, '% Incomplete command. Use "network A.B.C.D mask M.M.M.M".'
            prefix = mask_to_prefix(body[3])
            if not is_ipv4(body[1]) or prefix is None:
                return None, "% Invalid input detected at '^' marker."
            body = ['network', f'{body[1]}/{prefix}'] + body[4:]
        elif head == 'aggregate-address' and len(body) >= 3 and '/' not in body[1]:
            prefix = mask_to_prefix(body[2])
            if not is_ipv4(body[1]) or prefix is None:
                return None, "% Invalid input detected at '^' marker."
            body = ['aggregate-address', f'{body[1]}/{prefix}'] + body[3:]
        elif head == 'address-family' and len(body) == 2:
            body = body + ['unicast']  # Ciscoの address-family ipv4 は、FRRでは ipv4 unicast
    elif proto == 'rip':
        if head in ('auto-summary',):
            return '', None  # FRRのRIPには無い（常にクラスレス）。Ciscoの no auto-summary は何もしない
        if head == 'network' and len(body) == 2 and '/' not in body[1] and is_ipv4(body[1]):
            body = ['network', f'{body[1]}/{classful_prefix(body[1])}']  # クラスフルの network
    return ('no ' if negate else '') + ' '.join(body), None


def translate_interface_command(tokens):
    """interface の中の ip ospf … をFRRのコマンドにする（ip ospf 1 area 0 → ip ospf area 0）"""
    body = list(tokens)
    if len(body) >= 5 and body[0:2] == ['ip', 'ospf'] and body[2].isdigit() and body[3].lower() == 'area':
        body = ['ip', 'ospf', 'area', body[4]]
    return ' '.join(body)


def translate_interface6_command(tokens):
    """interface の中の ipv6 ospf … をFRRのコマンドにする（ipv6 ospf 1 area 0 → ipv6 ospf6 area 0。ipv6 ospf cost 10 → ipv6 ospf6 cost 10）"""
    body = list(tokens)
    if len(body) >= 5 and body[0:2] == ['ipv6', 'ospf'] and body[2].isdigit() and body[3].lower() == 'area':
        return f'ipv6 ospf6 area {body[4]}'
    if body[0:2] == ['ipv6', 'ospf']:
        body[1] = 'ospf6'
    return ' '.join(body)


def translate_vrrp_command(tokens):
    """interface の中の vrrp … をFRRのコマンドにする（Cisco：timers advertise 秒 → FRR：advertisement-interval ミリ秒）"""
    body = list(tokens)
    if len(body) >= 4 and body[1:3] == ['timers', 'advertise'] and body[3].isdigit():
        body = [body[0], 'advertisement-interval', str(int(body[3]) * 1000)] + body[4:]
    return ' '.join(['vrrp'] + body)


# ---- track（VRRPの優先度を、インターフェース・経路の状態で下げる。FRRのvrrpdには無いので、エージェントが優先度を付け替える） ----

DEFAULT_VRRP_PRIORITY = 100
DEFAULT_TRACK_DECREMENT = 10


def parse_track_object(tokens, norm_iface, is_ipv4, mask_to_prefix):
    """`track N` に続く部分から対象を読む。(対象, エラー文)。
    interface <ethN|poN|vlan N> line-protocol → {'type': 'interface', 'dev': 'eth1'}
    ip route <網> <マスク|/長さ> reachability → {'type': 'route', 'net': '10.0.0.0/8'}"""
    bad = "% Invalid input detected at '^' marker."
    words = [t.lower() for t in tokens]
    if len(words) >= 3 and words[0] == 'interface' and words[-1] == 'line-protocol':
        name = ''.join(tokens[1:-1])
        m = re.fullmatch(r'vlan(\d+)', name, re.I)
        dev = f'vlan{int(m.group(1))}' if m and 1 <= int(m.group(1)) <= 4094 else norm_iface(name)
        return ({'type': 'interface', 'dev': dev}, None) if dev else (None, bad)
    if len(words) >= 4 and words[:2] == ['ip', 'route'] and words[-1] == 'reachability':
        spec = tokens[2:-1]
        try:
            if len(spec) == 1 and '/' in spec[0]:
                net = ipaddress.ip_network(spec[0], strict=False)
            elif len(spec) == 2:
                prefix = mask_to_prefix(spec[1])
                if not is_ipv4(spec[0]) or prefix is None:
                    return None, bad
                net = ipaddress.ip_network(f'{spec[0]}/{prefix}', strict=False)
                if str(net.network_address) != spec[0]:
                    return None, '% Inconsistent address and mask'
            else:
                return None, bad
        except ValueError:
            return None, bad
        if net.version != 4:
            return None, bad
        return {'type': 'route', 'net': str(net)}, None
    return None, bad


def describe_track(obj):
    if obj.get('type') == 'interface':
        return f'Interface {obj["dev"]} line-protocol'
    return f'IP route {obj["net"]} reachability'


def track_running_line(tid, obj):
    if obj.get('type') == 'interface':
        return f'track {tid} interface {obj["dev"]} line-protocol'
    net = ipaddress.ip_network(obj['net'])
    return f'track {tid} ip route {net.network_address} {net.netmask} reachability'


def parse_vrrp_track(tokens):
    """`vrrp N track M [decrement D]` の N 以降（['1', 'track', '1', 'decrement', '20']）→ (VRID, track番号, 減らす値)。違えば None"""
    if len(tokens) < 3 or tokens[1].lower() != 'track' or not tokens[0].isdigit() or not tokens[2].isdigit():
        return None
    dec = DEFAULT_TRACK_DECREMENT
    rest = [t.lower() for t in tokens[3:]]
    if rest:
        if len(rest) != 2 or rest[0] != 'decrement' or not rest[1].isdigit() or not 1 <= int(rest[1]) <= 254:
            return None
        dec = int(rest[1])
    return int(tokens[0]), int(tokens[2]), dec


def effective_priority(base, decrements, down):
    """設定した優先度から、落ちている対象の分を引く（下限1。Ciscoと同じ）。decrements：{track番号: 減らす値}、down：落ちている番号の集合"""
    return max(1, base - sum(dec for tid, dec in decrements.items() if tid in down))


def live_vrrp_priorities(running):
    """FRRの show running-config から {(デバイス, VRID): 今の優先度}。優先度の行が無い（既定の100）インスタンスも含める"""
    found = {}
    dev = None
    for raw in running.splitlines():
        line = raw.strip()
        if raw.startswith('interface '):
            dev = raw.split(None, 1)[1].strip()
            continue
        if not raw.startswith(' '):
            dev = None
            continue
        m = re.fullmatch(r'vrrp (\d+)(?: priority (\d+))?(?: .*)?', line)
        if dev and m:
            key = (dev, int(m.group(1)))
            found.setdefault(key, DEFAULT_VRRP_PRIORITY)
            if m.group(2):
                found[key] = int(m.group(2))
    return found


def normalize_priority_lines(lines, bases):
    """保存用のFRRの行で、track中のインスタンスの優先度を、設定した値（bases：{(デバイス, VRID): 値か None}）に戻す。
    トラッキングで下げた今の値は、保存しない（再起動でも、設定した値から始める）"""
    out = []
    dev = None
    seen = set()
    for line in lines:
        if line.startswith('interface '):
            dev = line.split(None, 1)[1].strip()
        elif not line.startswith(' '):
            dev = None
        m = re.match(r' vrrp (\d+)\b', line)
        key = (dev, int(m.group(1))) if dev and m else None
        if key not in bases:
            out.append(line)
            continue
        if not re.fullmatch(r' vrrp \d+ priority \d+', line):
            out.append(line)
        if key not in seen:
            seen.add(key)
            if bases[key] is not None:
                out.append(f' vrrp {key[1]} priority {bases[key]}')
    return out


def parse_frr_config(text):
    """vtyshの show running-config から、保存する塊（router … / interface … 等）の行を取り出す。
    ヘッダー・ip route（swcliの設定が持つ）・end・exit は含めない"""
    out = []
    keep = False
    for raw in text.splitlines():
        if not raw.strip() or raw.startswith('!'):
            continue
        if raw[0] not in ' \t':
            keep = raw.startswith(KEEP_PREFIXES)
            if keep:
                if out:
                    out.append('!')
                out.append(raw)
        elif keep and raw.strip() != 'no ipv6 nd suppress-ra':   # RA は、こちらが自動で付ける（sync_ra）。設定には写さない
            out.append(raw)
    return out


def split_stanzas(lines):
    stanzas, cur = [], []
    for line in lines:
        if line == '!':
            if cur:
                stanzas.append(cur)
            cur = []
        else:
            cur.append(line)
    if cur:
        stanzas.append(cur)
    return stanzas


def display_line(line, proto=None):
    """FRRの行をCiscoの書き方にして見せる（running-config用）。proto：router の種類（ospf/bgp/rip）"""
    if proto in ('bgp', 'rip'):
        m = re.fullmatch(r'(\s*)network (\d+\.\d+\.\d+\.\d+)/(\d+)', line)
        if m and proto == 'bgp':
            return f'{m.group(1)}network {m.group(2)} mask {prefix_to_mask(int(m.group(3)))}'
        if m and proto == 'rip' and int(m.group(3)) == classful_prefix(m.group(2)):
            return f'{m.group(1)}network {m.group(2)}'  # クラスフルの network（入れ直すと同じ長さに戻る形だけ）
        m = re.fullmatch(r'(\s*)aggregate-address (\d+\.\d+\.\d+\.\d+)/(\d+)(.*)', line)
        if m and proto == 'bgp':
            return f'{m.group(1)}aggregate-address {m.group(2)} {prefix_to_mask(int(m.group(3)))}{m.group(4)}'
    m = re.fullmatch(r'(\s*)network (\d+\.\d+\.\d+\.\d+)/(\d+) area (\S+)', line)
    if m:
        return f'{m.group(1)}network {m.group(2)} {prefix_to_wildcard(int(m.group(3)))} area {m.group(4)}'
    m = re.fullmatch(r'(\s*)ospf router-id (\S+)', line)
    if m:
        return f'{m.group(1)}router-id {m.group(2)}'
    m = re.fullmatch(r'(\s*)ip ospf area (\S+)', line)
    if m:
        return f'{m.group(1)}ip ospf 1 area {m.group(2)}'
    m = re.fullmatch(r'(\s*)ipv6 ospf6 area (\S+)', line)
    if m:
        area = m.group(2)
        if re.fullmatch(r'0\.0\.0\.\d+', area):
            area = str(int(area.split('.')[-1]))   # FRR は 0.0.0.0 と出す
        return f'{m.group(1)}ipv6 ospf 1 area {area}'
    m = re.fullmatch(r'(\s*)ipv6 ospf6 (.*)', line)
    if m:
        return f'{m.group(1)}ipv6 ospf {m.group(2)}'
    m = re.fullmatch(r'(\s*)ospf6 router-id (\S+)', line)
    if m:
        return f'{m.group(1)}router-id {m.group(2)}'
    return line


def render_frr_conf(hostname, lines):
    head = f'frr defaults traditional\nhostname {hostname}\nservice integrated-vtysh-config\n!\n'
    return head + ('\n'.join(lines) + '\n!\n' if lines else '') + 'end\n'


def is_up(name):
    try:
        with open(f'/sys/class/net/{name}/flags') as f:
            return bool(int(f.read(), 16) & 1)
    except (OSError, ValueError):
        return False


class L3Plugin:
    def __init__(self, sw):
        self.sw = sw  # swcli自身（関数・値の参照用）
        self.routed_prev = set()
        self.ll_added = {}   # デバイス → こちらが付けたリンクローカル（消してよいのはこれだけ）
        self.forward_state = None
        self.dhcp_state = None
        self.acl_state = None
        self.acl6_state = None
        self.kea6_conf = None
        self.kea6_started = 0.0
        self.relay6_state = None
        self.nat_state = None
        self.nat_aliases = set()
        self.dnsmasq_conf = None
        self.charon = ipsec.Charon()
        self.pki_server = ipsec.PkiServer()
        self.tunnel_devs = {}
        self.last_route_check = 0.0
        self.frr_started = 0.0

    # ---- 設定の見え方 ----
    @staticmethod
    def routing(cfg):
        return bool(cfg.get('ip_routing'))

    @staticmethod
    def routing6(cfg):
        return bool(cfg.get('ipv6_routing'))

    @classmethod
    def any_routing(cls, cfg):
        """FRR を動かすか（IPv4・IPv6 のどちらかの経路制御が入っている）"""
        return cls.routing(cfg) or cls.routing6(cfg)

    @staticmethod
    def routes6(cfg):
        return [r for r in cfg.get('routes6', []) if isinstance(r, dict) and r.get('net') and r.get('nh')]

    @staticmethod
    def routes(cfg):
        return [r for r in cfg.get('routes', []) if isinstance(r, dict) and r.get('net') and r.get('nh')]

    @staticmethod
    def routed_ports(cfg):
        return {n for n, p in cfg.get('interfaces', {}).items() if p.get('routed')}

    # ---- running-config ----
    def global_lines(self, cfg):
        out = ['ip routing', '!'] if self.routing(cfg) else []
        if self.routing6(cfg):
            out += ['ipv6 unicast-routing', '!']
        tracks = cfg.get('tracks', {})
        for tid in sorted(tracks, key=int):
            out.append(track_running_line(tid, tracks[tid]))
        return out + ['!'] if tracks else out

    def routed_interface_lines(self, cfg, name):
        """ルーテッドポートなら、interface の下の行（スイッチポートの設定は出さない）。違えば None"""
        p = cfg.get('interfaces', {}).get(name, {})
        if not p.get('routed'):
            return None
        lines = [' no switchport']
        if p.get('description'):
            lines.append(f' description {p["description"]}')
        if p.get('address'):
            lines.append(f' ip address {p["address"]}')
        else:
            lines.append(' no ip address')
        lines += self.interface_extra_lines(cfg, name)
        if p.get('shutdown'):
            lines.append(' shutdown')
        return lines

    def route_lines(self, cfg):
        out = []
        for r in self.routes(cfg):
            net = ipaddress.ip_network(r['net'])
            out.append(f'ip route {net.network_address} {net.netmask} {r["nh"]}')
        out = out + ['!'] if out else []
        v6 = [route6_line(r) for r in self.routes6(cfg)]
        out += v6 + ['!'] if v6 else []
        out += self.acl_lines(cfg)
        out += nat.config_lines(cfg.get('nat', {}), self.nat_iface_name)
        out += dhcp.config_lines(cfg.get('dhcp', {}))
        out += dhcp.config_lines6(cfg.get('dhcp6', {}))
        out += ipsec.config_lines(cfg.get('ipsec', {}))
        out += self.tunnel_lines(cfg)
        # interface vlan N と ルーテッドポートの塊は、swcliの interface の下に出すので、ここでは出さない
        shown = {f'vlan{v}' for v in self.sw.svi_ids(cfg)} | self.routed_ports(cfg) | {f'tunnel{n}' for n in cfg.get('tunnels', {})}
        run_kind = None  # 1行だけの設定（ip prefix-list …）は、Ciscoと同じく続けて出す
        for stanza in split_stanzas(cfg.get('frr', [])):
            if stanza[0].startswith('interface ') and stanza[0].split(None, 1)[1] in shown:
                continue
            kind = next((k for k in SINGLE_LINE_PREFIXES if stanza[0].startswith(k)), None) if len(stanza) == 1 else None
            if run_kind and kind != run_kind:
                out.append('!')
            run_kind = kind
            if kind:
                out.append(stanza[0])
                continue
            head = {'router ospf': 'router ospf 1', 'router ospf6': 'ipv6 router ospf 1', 'router ripng': f'ipv6 router rip {cfg.get("ripng_name", "1")}'}.get(stanza[0], stanza[0])
            words = stanza[0].split()
            proto = words[1] if words[0] == 'router' and len(words) > 1 else None
            hidden = lambda x: (proto == 'bgp' and x.strip() == 'no bgp ebgp-requires-policy') or (proto == 'ripng' and x.strip().startswith('network '))   # ripng の network は、interface の下の ipv6 rip NAME enable で見せる
            out += [head] + [display_line(x, proto) for x in stanza[1:] if not hidden(x)] + ['!']
        if run_kind:
            out.append('!')
        return out

    def tunnel_lines(self, cfg):
        """interface Tunnel N の塊（swcli の interface の下ではなく、ここで出す）"""
        out = []
        for n in sorted(cfg.get('tunnels', {}), key=int):
            t = cfg['tunnels'][n]
            out.append(f'interface Tunnel{n}')
            if t.get('address'):
                out.append(f' ip address {t["address"]}')
            else:
                out.append(' no ip address')
            out += ipsec.tunnel_lines(t.get('tunnel', {}))
            out += self.interface_extra_lines(cfg, f'tunnel{n}')
            if t.get('shutdown'):
                out.append(' shutdown')
            out.append('!')
        return out

    @staticmethod
    def tunnel_view(cfg):
        """ipsec.tunnel_specs に渡す形（デバイス名 → {'tunnel': …}）"""
        return {f'tunnel{n}': {'tunnel': t.get('tunnel', {})} for n, t in cfg.get('tunnels', {}).items()}

    @staticmethod
    def holder_of(cfg, dev):
        """SVI・ルーテッドポートの設定の辞書（helpers・acl_in・acl_out を持つ）"""
        m = re.fullmatch(r'vlan(\d+)', dev)
        t = re.fullmatch(r'tunnel(\d+)', dev)
        if t:
            return cfg.get('tunnels', {}).get(t.group(1), {})
        return cfg.get('svi', {}).get(m.group(1), {}) if m else cfg.get('interfaces', {}).get(dev, {})

    def helpers_of(self, cfg, dev):
        return list(self.holder_of(cfg, dev).get('helpers', []))

    @staticmethod
    def acl_lines(cfg):
        """running-configのACL。番号付きは access-list N …、名前付きは ip access-list standard|extended NAME の下に番号付きで"""
        out = []
        for name in sorted(cfg.get('acls', {}), key=lambda n: (not n.isdigit(), int(n) if n.isdigit() else 0, n)):
            a = cfg['acls'][name]
            entries = sorted(a['entries'], key=lambda e: e['seq'])
            if acl.acl_kind_of_number(name):
                out += [f'access-list {name} {e["text"]}' for e in entries]
            else:
                out.append(f'ip access-list {a["type"]} {name}')
                out += [f' {e["seq"]} {e["text"]}' for e in entries]
                out.append('!')
        for name in sorted(cfg.get('acls6', {})):
            out.append(f'ipv6 access-list {name}')
            out += [f' {e["text"]} sequence {e["seq"]}' for e in sorted(cfg['acls6'][name]['entries'], key=lambda e: e['seq'])]
            out.append('!')
        if out and out[-1] != '!':
            out.append('!')
        return out

    def show_acls(self, cfg, only=None):
        counters = {}
        dump = self.sw.sh('nft', 'list', 'table', 'ip', 'fnl_acl')
        if dump.returncode == 0:
            counters = acl.parse_counters(dump.stdout)
        out = []
        for name in sorted(cfg.get('acls', {}), key=lambda n: (not n.isdigit(), int(n) if n.isdigit() else 0, n)):
            if only and name != only:
                continue
            a = cfg['acls'][name]
            out.append(f'{a["type"].capitalize()} IP access list {name}')
            for e in sorted(a['entries'], key=lambda e: e['seq']):
                hits = counters.get((name, e['seq']), 0)
                out.append(f'    {e["seq"]} {e["text"]}' + (f' ({hits} matches)' if hits else ''))
        return '\n'.join(out)

    def show_acls6(self, cfg, only=None):
        counters = {}
        dump = self.sw.sh('nft', 'list', 'table', 'ip6', 'fnl_acl6')
        if dump.returncode == 0:
            counters = acl.parse_counters(dump.stdout)
        out = []
        for name in sorted(cfg.get('acls6', {})):
            if only and name != only:
                continue
            out.append(f'IPv6 access list {name}')
            for e in sorted(cfg['acls6'][name]['entries'], key=lambda e: e['seq']):
                hits = counters.get((name, e['seq']), 0)
                out.append(f'    {e["text"]} sequence {e["seq"]}' + (f' ({hits} matches)' if hits else ''))
        return '\n'.join(out)

    def interface_extra_lines(self, cfg, dev):
        """interface <dev> の下に出す設定：ip helper-address（swcliの設定）と、FRRの設定（ip ospf cost、vrrp 等）"""
        lines = []
        holder6 = self.holder_of(cfg, dev)
        if holder6.get('ipv6_enable'):
            lines.append(' ipv6 enable')
        lines += [f' ipv6 address {e}' for e in holder6.get('addr6', [])]
        if dev in self.ripng_devices(cfg):
            lines.append(f' ipv6 rip {cfg.get("ripng_name", "1")} enable')
        if holder6.get('ra_suppress'):
            lines.append(' ipv6 nd ra suppress')
        for direction in ('in', 'out'):
            name = self.holder_of(cfg, dev).get('acl_' + direction)
            if name:
                lines.append(f' ip access-group {name} {direction}')
        for direction in ('in', 'out'):
            name = self.holder_of(cfg, dev).get('acl6_' + direction)
            if name:
                lines.append(f' ipv6 traffic-filter {name} {direction}')
        for dest in self.holder_of(cfg, dev).get('dhcp6_relay', []):
            lines.append(f' ipv6 dhcp relay destination {dest.replace("%", " ")}')
        if self.holder_of(cfg, dev).get('dhcp6_server'):
            lines.append(f' ipv6 dhcp server {self.holder_of(cfg, dev)["dhcp6_server"]}')
        if self.holder_of(cfg, dev).get('nat'):
            lines.append(f' ip nat {self.holder_of(cfg, dev)["nat"]}')
        if self.holder_of(cfg, dev).get('crypto_map'):
            lines.append(f' crypto map {self.holder_of(cfg, dev)["crypto_map"]}')
        lines += [f' ip helper-address {h}' for h in self.helpers_of(cfg, dev)]
        for vrid, ent in sorted(cfg.get('vrrp_tracks', {}).get(dev, {}).items(), key=lambda kv: int(kv[0])):
            for tid, dec in sorted(ent.get('tracks', {}).items(), key=lambda kv: int(kv[0])):
                lines.append(f' vrrp {vrid} track {tid} decrement {dec}')
        for stanza in split_stanzas(cfg.get('frr', [])):
            if stanza[0] == f'interface {dev}':
                return lines + [display_line(x) for x in stanza[1:]]
        return lines

    # ---- コマンド ----
    def grammar(self, cli):
        sw = self.sw

        def set_routing(on):
            def fn(_args):
                def change(cfg):
                    if on:
                        cfg['ip_routing'] = True
                    else:
                        cfg.pop('ip_routing', None)

                cli.modify(change)

            return fn

        def route_args(a):
            net, err = parse_net(a[0], a[1], sw.mask_to_prefix, sw.is_ipv4)
            if err:
                print(err)
            return net

        def store_route(net, nh):
            def change(cfg):
                routes = [r for r in cfg.get('routes', []) if not (r.get('net') == net and r.get('nh') == nh)]
                routes.append({'net': net, 'nh': nh})
                cfg['routes'] = routes

            cli.modify(change)

        def remove_route(net, nh):
            def change(cfg):
                routes = [r for r in cfg.get('routes', []) if not (r.get('net') == net and (nh is None or r.get('nh') == nh))]
                if routes:
                    cfg['routes'] = routes
                else:
                    cfg.pop('routes', None)

            cli.modify(change)

        def add_route(a):  # ip route A.B.C.D M.M.M.M A.B.C.D（宛先・サブネットマスク・next-hop）
            net = route_args(a)
            if net is None:
                return
            if not sw.is_ipv4(a[2]):
                print("% Invalid input detected at '^' marker.")
                return
            store_route(net, a[2])

        def del_route(a):
            net = route_args(a)
            if net is None:
                return
            remove_route(net, a[2] if len(a) > 2 else None)

        def add_route_p(a):  # ip route A.B.C.D/M A.B.C.D（宛先を /長さ で。next-hop）
            net, err = parse_net_cidr(a[0])
            if err:
                print(err)
                return
            if not sw.is_ipv4(a[1]):
                print("% Invalid input detected at '^' marker.")
                return
            store_route(net, a[1])

        def del_route_p(a):
            net, err = parse_net_cidr(a[0])
            if err:
                print(err)
                return
            remove_route(net, a[1] if len(a) > 1 else None)

        def set_routing6(on):
            def fn(_args):
                def change(cfg):
                    if on:
                        cfg['ipv6_routing'] = True
                    else:
                        cfg.pop('ipv6_routing', None)

                cli.modify(change)

            return fn

        def add_route6(a):
            ent, err = parse_route6(a[0].split(), set(self.l3_devices(cli.cfg(), self.routed_ports(cli.cfg()))))
            if err:
                print(err)
                return

            def change(cfg):
                routes = [r for r in cfg.get('routes6', []) if route6_key(r) != route6_key(ent)]
                routes.append(ent)
                cfg['routes6'] = routes

            cli.modify(change)

        def del_route6(a):
            tokens = a[0].split()
            try:
                net = str(ipaddress.IPv6Network(tokens[0], strict=True))
            except ValueError:
                print("% Invalid input detected at '^' marker.")
                return
            nh = None
            if len(tokens) > 1:
                ent, err = parse_route6(tokens)
                if err:
                    print(err)
                    return
                nh = route6_key(ent)

            def change(cfg):
                routes = [r for r in cfg.get('routes6', []) if not (r.get('net') == net and (nh is None or route6_key(r) == nh))]
                if routes:
                    cfg['routes6'] = routes
                else:
                    cfg.pop('routes6', None)

            cli.modify(change)

        def single_port():
            if len(cli.ifaces) != 1:
                print('% This command works on one interface at a time.')
                return None
            return cli.ifaces[0]

        def no_switchport(_args):
            name = single_port()
            if name is None:
                return
            if name.startswith('po'):
                print('% Port-channel cannot be a routed port in this switch.')
                return
            if sw.member_of(cli.cfg(), name):
                print(f'% {name} is a member of a port-channel. Remove it first.')
                return
            cli.modify(lambda cfg: sw.port_cfg(cfg, name).update({'routed': True}))

        def switchport(_args):
            name = single_port()
            if name is None:
                return

            def change(cfg):
                p = sw.port_cfg(cfg, name)
                if p.pop('routed', None):
                    p.pop('address', None)

            cli.modify(change)

        def ip_address(a):
            name = single_port()
            if name is None:
                return
            if not sw.port_cfg(cli.cfg(), name).get('routed'):
                print('% This is a switchport. Use "no switchport" to make it a routed port first.')
                return
            cidr = sw.addr_args_to_cidr(a)
            if cidr is None:
                print("% Invalid input detected at '^' marker.")
                return
            cli.modify(lambda cfg: sw.port_cfg(cfg, name).update({'address': cidr}))

        def no_ip_address(_args):
            name = single_port()
            if name is not None:
                cli.modify(lambda cfg: sw.port_cfg(cfg, name).pop('address', None))

        show_route = (['show', 'ip', 'route'], lambda a: print(self.show_ip_route(cli.cfg())), 'IP routing table')

        def frr_show(prefix):
            return lambda a: self.run_show(cli, prefix + (' ' + a[0] if a else ''))

        def show_track(a):
            print(self.show_tracks(cli.cfg(), int(a[0]) if a and a[0].isdigit() else None))

        def show_vrrp(a):
            self.run_show(cli, 'show vrrp' + (' ' + a[0] if a else ''))
            note = self.track_summary(cli.cfg())
            if note and self.routing(cli.cfg()):
                print(note)

        shows = [
            (['show', 'ip', 'route', '<line>'], frr_show('show ip route'), 'IP routing table'),
            (['show', 'ip', 'ospf'], frr_show('show ip ospf'), 'OSPF information'),
            (['show', 'ip', 'ospf', '<line>'], frr_show('show ip ospf'), 'OSPF information'),
            (['show', 'ip', 'bgp'], frr_show('show ip bgp'), 'BGP information'),
            (['show', 'ip', 'bgp', '<line>'], frr_show('show ip bgp'), 'BGP information'),
            (['show', 'ip', 'rip'], frr_show('show ip rip'), 'IP RIP information'),
            (['show', 'ip', 'protocols'], frr_show('show ip protocols'), 'IP routing protocol process parameters and statistics'),
            (['show', 'ip', 'prefix-list'], frr_show('show ip prefix-list'), 'List IP prefix lists'),
            (['show', 'ip', 'prefix-list', '<line>'], frr_show('show ip prefix-list'), 'List IP prefix lists'),
            (['show', 'ipv6', 'route'], frr_show('show ipv6 route'), 'IPv6 routing table'),
            (['show', 'ipv6', 'route', '<line>'], frr_show('show ipv6 route'), 'IPv6 routing table'),
            (['show', 'ipv6', 'rip'], frr_show('show ipv6 ripng'), 'IPv6 RIP information'),
            (['show', 'ipv6', 'rip', 'database'], frr_show('show ipv6 ripng'), 'IPv6 RIP database'),
            (['show', 'ipv6', 'ospf', 'neighbor'], frr_show('show ipv6 ospf6 neighbor'), 'OSPFv3 neighbor information'),
            (['show', 'ipv6', 'ospf', 'interface'], frr_show('show ipv6 ospf6 interface'), 'OSPFv3 interface information'),
            (['show', 'ipv6', 'ospf', 'interface', '<line>'], frr_show('show ipv6 ospf6 interface'), 'OSPFv3 interface information'),
            (['show', 'ipv6', 'ospf', 'database'], frr_show('show ipv6 ospf6 database'), 'OSPFv3 link state database'),
            (['show', 'ipv6', 'ospf'], frr_show('show ipv6 ospf6'), 'OSPFv3 information'),
            (['show', 'ipv6', 'interface'], lambda a: print(self.show_ipv6_interface(cli.cfg(), None)), 'IPv6 interface status and configuration'),
            (['show', 'ipv6', 'interface', '<line>'], lambda a: print(self.show_ipv6_interface(cli.cfg(), a[0])), 'IPv6 interface status and configuration'),
            (['show', 'ipv6', 'interface', 'brief'], lambda a: print(self.show_ipv6_interface_brief(cli.cfg())), 'Brief summary of IPv6 status and configuration'),
            (['show', 'ipv6', 'neighbors'], lambda a: print(self.show_ipv6_neighbors(cli.cfg())), 'IPv6 neighbor discovery cache information'),
            (['show', 'vrrp'], show_vrrp, 'VRRP information'),
            (['show', 'vrrp', 'brief'], show_vrrp, 'VRRP information'),
            (['show', 'vrrp', '<line>'], show_vrrp, 'VRRP information'),
            (['show', 'track'], show_track, 'Tracking information'),
            (['show', 'track', '<word>'], show_track, 'Tracking information'),
            (['show', 'route-map'], frr_show('show route-map'), 'route-map information'),
            (['show', 'route-map', '<line>'], frr_show('show route-map'), 'route-map information'),
        ]

        def enter_router(proto, name=False):
            def fn(a):
                if name and a:
                    cli.modify(lambda cfg: cfg.__setitem__('ripng_name', a[0]))
                head = f'router {proto}' + (f' {a[0]}' if proto == 'bgp' and a else '')
                is_new = not any(st[0] == head for st in split_stanzas(cli.cfg().get('frr', [])))
                if self.run_config(cli, [], head):
                    if proto == 'bgp' and is_new:
                        # Cisco の eBGP は、route-map が無くても経路を交換する。FRR 10 の既定は交換しない（(Policy)）ので、作る時に外す（running-config には出さない）
                        self.run_config(cli, [head], 'no bgp ebgp-requires-policy')
                    cli.mode = 'router'
                    cli.frr_router = head
                    cli.frr_af = None

            return fn

        def leave_router(proto):
            def fn(a):
                self.run_config(cli, [], f'no router {proto}' + (f' {a[0]}' if proto == 'bgp' and a else ''))

            return fn

        def config_fallthrough(tokens):
            """Ciscoと同じく、router・route-map・ACLのモードの中でも、設定モードのコマンド（interface …、別の router …、ip route …）はそのまま通る"""
            try:
                node, args = sw.walk(cli.trees['config'], tokens)
            except sw.ParseError:
                return False
            if node is None or node.func is None:
                return False
            cli.mode = 'config'
            node.func(args)
            return True

        def router_line(a):
            tokens = a[0].split()
            if config_fallthrough(tokens):
                return
            words = cli.frr_router.split()
            proto = words[1] if words[0] == 'router' else None  # route-map の中は翻訳しない（Ciscoと同じ書き方）
            command, err = translate_router_command(proto, tokens, sw.is_ipv4, sw.mask_to_prefix)
            if err:
                print(err)
                return
            if command == '':
                return
            af = getattr(cli, 'frr_af', None)
            if command.startswith('address-family ') and not command.startswith('no '):
                # vtyshは1コマンドずつ起動し直すので、address-family の中にいることはこちらで覚える
                if self.run_config(cli, [cli.frr_router], command):
                    cli.frr_af = command
                return
            if command == 'exit-address-family':
                cli.frr_af = None
                return
            self.run_config(cli, [cli.frr_router] + ([af] if af else []), command)

        def router_kw(keyword):
            # router ospf/bgp/rip の中の主な語を ? とTab補完に出すための入口。実体は router_line（FRRへ翻訳して渡す）に戻す。
            # 無い語（distance 等）は従来どおり <line> の網で router_line に落ちる
            return lambda a: router_line([keyword + (' ' + a[0] if a else '')])

        def router_exit(a):
            if getattr(cli, 'frr_af', None):
                cli.frr_af = None  # address-family から router に戻る
            else:
                cli.do_exit(a)

        def enter_route_map(a):
            # route-map NAME permit|deny [SEQ]（SEQ省略は10）
            head = f'route-map {a[0]} {a[1].lower()} {a[2] if len(a) > 2 else 10}'
            if self.run_config(cli, [], head):
                cli.mode = 'route-map'
                cli.frr_router = head
                cli.frr_af = None

        def frr_global(prefix, negate=False):
            def fn(a):
                self.run_config(cli, [], ('no ' if negate else '') + prefix + ' ' + a[0])

            return fn

        def iface_device():
            if cli.mode == 'svi':
                return f'vlan{cli.svi}'
            if cli.mode == 'tunnel':
                return f'tunnel{cli.tunnel_id}'
            name = single_port()
            if name is None:
                return None
            if not sw.port_cfg(cli.cfg(), name).get('routed'):
                print('% This is a switchport. Use "no switchport" to make it a routed port first.')
                return None
            return name

        def iface_ospf(negate):
            def fn(a):
                dev = iface_device()
                if dev is None:
                    return
                command = translate_interface_command(['ip', 'ospf'] + a[0].split())
                self.run_config(cli, [f'interface {dev}'], ('no ' if negate else '') + command)

            return fn

        def holder_rw(cfg, dev):
            m = re.fullmatch(r'vlan(\d+)', dev)
            t = re.fullmatch(r'tunnel(\d+)', dev)
            if t:
                return cfg.setdefault('tunnels', {}).setdefault(t.group(1), {})
            if m:
                return cfg.setdefault('svi', {}).setdefault(m.group(1), {})
            return sw.port_cfg(cfg, dev)

        def iface6_device():
            return iface_device()

        def ip6_address(a):
            dev = iface6_device()
            if dev is None:
                return
            entry, err = parse_addr6(a[0].split())
            if err:
                print(err)
                return

            def change(cfg):
                h = holder_rw(cfg, dev)
                lst = [e for e in h.get('addr6', []) if not (entry.endswith(' link-local') and e.endswith(' link-local'))]
                if entry not in lst:
                    lst.append(entry)
                h['addr6'] = lst

            cli.modify(change)

        def no_ip6_address(a):
            dev = iface6_device()
            if dev is None:
                return
            entry = None
            if a:
                entry, err = parse_addr6(a[0].split())
                if err:
                    print(err)
                    return

            def change(cfg):
                h = holder_rw(cfg, dev)
                lst = [] if entry is None else [e for e in h.get('addr6', []) if e != entry]
                if lst:
                    h['addr6'] = lst
                else:
                    h.pop('addr6', None)

            cli.modify(change)

        def ip6_enable(on):
            def fn(_a):
                dev = iface6_device()
                if dev is None:
                    return

                def change(cfg):
                    h = holder_rw(cfg, dev)
                    if on:
                        h['ipv6_enable'] = True
                    else:
                        h.pop('ipv6_enable', None)

                cli.modify(change)

            return fn

        def ripng_enable(negate):
            """ipv6 rip NAME enable → router ripng の network <デバイス>（FRR の書き方）"""
            def fn(a):
                dev = iface6_device()
                if dev is None:
                    return
                tokens = a[0].split()
                if len(tokens) != 2 or tokens[1].lower() != 'enable':
                    print("% Invalid input detected at '^' marker.")
                    return
                if not self.any_routing(cli.cfg()):
                    print('% IP routing not enabled. Use "ip routing" first.')
                    return
                cli.modify(lambda cfg: cfg.__setitem__('ripng_name', tokens[0]))
                self.run_config(cli, ['router ripng'], ('no ' if negate else '') + f'network {dev}')

            return fn

        def iface6_frr(prefix, negate):
            """ipv6 ospf … / ipv6 nd … をFRRに渡す。RA の止め方（ipv6 nd ra suppress）は、こちらの設定にして、FRR へは渡さない"""
            def fn(a):
                dev = iface6_device()
                if dev is None:
                    return
                tokens = a[0].split()
                if prefix == 'nd' and tokens and (tokens[0].lower() == 'suppress-ra' or tokens[:2] == ['ra', 'suppress']):
                    def change(cfg):
                        h = holder_rw(cfg, dev)
                        if negate:
                            h.pop('ra_suppress', None)
                        else:
                            h['ra_suppress'] = True

                    cli.modify(change)
                    return
                if prefix == 'ospf':
                    command = translate_interface6_command(['ipv6', 'ospf'] + tokens)
                else:
                    command = ' '.join(['ipv6', 'nd'] + tokens)
                self.run_config(cli, [f'interface {dev}'], ('no ' if negate else '') + command)

            return fn

        def stored_priority(cfg, dev, vrid):
            """保存してあるFRRの設定にある、そのインスタンスの優先度（無ければ None＝既定）"""
            for stanza in split_stanzas(cfg.get('frr', [])):
                if stanza[0] == f'interface {dev}':
                    for line in stanza[1:]:
                        m = re.fullmatch(rf'\s*vrrp {vrid} priority (\d+)', line)
                        if m:
                            return int(m.group(1))
            return None

        def restore_priority(dev, vrid, base):
            """trackをやめたインスタンスの優先度を、設定した値に戻す（FRRが動いていれば）"""
            if not self.frr_running():
                return
            command = f'vrrp {vrid} priority {base}' if base is not None else f'no vrrp {vrid} priority'
            sw.sh('vtysh', '-c', 'configure terminal', '-c', f'interface {dev}', '-c', command, timeout=10)
            self.store_frr(cli)

        def drop_vrrp_tracks(cfg, dev, vrid, only=None):
            """cfg から track の参照を外す。そのインスタンスの track が無くなったら (設定した優先度) を返す"""
            groups = cfg.get('vrrp_tracks', {}).get(dev, {})
            ent = groups.get(str(vrid))
            if ent is None:
                return None
            if only is None:
                ent['tracks'] = {}
            else:
                ent['tracks'].pop(str(only), None)
            if ent['tracks']:
                return None
            base = ent.get('base')
            groups.pop(str(vrid), None)
            if not groups:
                cfg['vrrp_tracks'].pop(dev, None)
            if not cfg['vrrp_tracks']:
                cfg.pop('vrrp_tracks', None)
            return (base,)

        def vrrp_track(dev, tokens, negate):
            parsed = parse_vrrp_track(tokens)
            if parsed is None:
                print("% Invalid input detected at '^' marker.")
                return
            vrid, tid, dec = parsed
            restored = []

            def change(cfg):
                if negate:
                    gone = drop_vrrp_tracks(cfg, dev, vrid, tid)
                    if gone:
                        restored.append(gone[0])
                    return
                if str(tid) not in cfg.get('tracks', {}):
                    print(f'% Track object {tid} is not defined. Use "track {tid} interface … line-protocol" first.')
                    return
                ent = cfg.setdefault('vrrp_tracks', {}).setdefault(dev, {}).setdefault(str(vrid), {'base': stored_priority(cfg, dev, vrid), 'tracks': {}})
                ent['tracks'][str(tid)] = dec

            cli.modify(change)
            if restored:
                restore_priority(dev, vrid, restored[0])

        def iface_vrrp(negate):
            def fn(a):
                dev = iface_device()
                if dev is None:
                    return
                tokens = a[0].split()
                if len(tokens) >= 2 and tokens[1].lower() == 'track':
                    vrrp_track(dev, tokens, negate)
                    return
                if tokens and tokens[0].isdigit() and str(int(tokens[0])) in cli.cfg().get('vrrp_tracks', {}).get(dev, {}):
                    vrid = int(tokens[0])
                    if len(tokens) == 1 and negate:
                        cli.modify(lambda cfg: drop_vrrp_tracks(cfg, dev, vrid))  # no vrrp N：インスタンスごと消えるので、trackも消す
                    elif len(tokens) >= 2 and tokens[1].lower() == 'priority':
                        value = int(tokens[2]) if not negate and len(tokens) > 2 and tokens[2].isdigit() else None
                        cli.modify(lambda cfg: cfg['vrrp_tracks'][dev][str(vrid)].update({'base': value}))
                self.run_config(cli, [f'interface {dev}'], ('no ' if negate else '') + translate_vrrp_command(tokens))

            return fn

        def set_track(head):
            def fn(a):
                if not a[0].isdigit() or not 1 <= int(a[0]) <= 500:
                    print("% Invalid input detected at '^' marker.")
                    return
                obj, err = parse_track_object(head + a[1].split(), sw.norm_iface, sw.is_ipv4, sw.mask_to_prefix)
                if err:
                    print(err)
                    return
                cli.modify(lambda cfg: cfg.setdefault('tracks', {}).update({str(int(a[0])): obj}))

            return fn

        def del_track(a):
            if not a[0].isdigit():
                print("% Invalid input detected at '^' marker.")
                return
            tid = int(a[0])
            restored = []

            def change(cfg):
                if str(tid) not in cfg.get('tracks', {}):
                    return
                cfg['tracks'].pop(str(tid))
                if not cfg['tracks']:
                    cfg.pop('tracks')
                for dev, groups in list(cfg.get('vrrp_tracks', {}).items()):
                    for vrid in list(groups):
                        gone = drop_vrrp_tracks(cfg, dev, vrid, tid)
                        if gone:
                            restored.append((dev, int(vrid), gone[0]))

            cli.modify(change)
            for dev, vrid, base in restored:
                restore_priority(dev, vrid, base)


        def helper_holder(cfg):
            """ip helper-address を持つ設定の辞書（SVIか、ルーテッドポート）。持てない場所なら None"""
            if cli.mode == 'svi':
                return cfg.setdefault('svi', {}).setdefault(str(cli.svi), {})
            name = single_port()
            if name is None:
                return None
            if not sw.port_cfg(cfg, name).get('routed'):
                print('% This is a switchport. Use "no switchport" to make it a routed port first.')
                return None
            return sw.port_cfg(cfg, name)

        def helper_add(a):
            if not sw.is_ipv4(a[0]):
                print("% Invalid input detected at '^' marker.")
                return

            def change(cfg):
                holder = helper_holder(cfg)
                if holder is not None and a[0] not in holder.get('helpers', []):
                    holder['helpers'] = holder.get('helpers', []) + [a[0]]

            cli.modify(change)

        def helper_del(a):
            def change(cfg):
                holder = helper_holder(cfg)
                if holder is None:
                    return
                left = [h for h in holder.get('helpers', []) if a and h != a[0]]
                if left:
                    holder['helpers'] = left
                else:
                    holder.pop('helpers', None)

            cli.modify(change)

        # ---- ACL（パケットフィルタ、acl.py。nftablesに変換する） ----
        def acl_error(e):
            text = str(e)
            print(text if text.startswith('%') else (text if text.startswith('Incomplete') or text.startswith('Invalid') else '% ' + text))

        def enter_acl(kind):
            def fn(a):
                name = a[0]
                existing = cli.cfg().get('acls', {}).get(name)
                if existing and existing['type'] != kind:
                    print(f'% Access-list {name} is {existing["type"]}; cannot change its type.')
                    return
                if not existing:
                    cli.modify(lambda cfg: cfg.setdefault('acls', {}).setdefault(name, {'type': kind, 'entries': []}))
                cli.mode = 'acl-std' if kind == 'standard' else 'acl-ext'
                cli.acl_name, cli.acl_kind = name, kind

            return fn

        def add_acl_entry(name, kind, tokens):
            seq = None
            if tokens and tokens[0].isdigit():
                seq, tokens = int(tokens[0]), tokens[1:]
            try:
                text = acl.entry_text(kind, tokens)
            except acl.AclError as e:
                acl_error(e)
                return
            entries = cli.cfg()['acls'][name]['entries']
            if seq is None:
                if any(e['text'] == text for e in entries):
                    print('% Duplicate sequence number')  # 同じ行はもう有る
                    return
                seq = (max((e['seq'] for e in entries), default=0) // acl.SEQ_STEP + 1) * acl.SEQ_STEP
            elif any(e['seq'] == seq for e in entries):
                print('% Duplicate sequence number')
                return

            def change(cfg):
                cfg['acls'][name]['entries'] = sorted(cfg['acls'][name]['entries'] + [{'seq': seq, 'text': text}], key=lambda e: e['seq'])

            cli.modify(change)

        def del_acl_entry(name, kind, tokens):
            if len(tokens) == 1 and tokens[0].isdigit():
                match = lambda e: e['seq'] == int(tokens[0])  # noqa: E731
            else:
                try:
                    text = acl.entry_text(kind, tokens)
                except acl.AclError as e:
                    acl_error(e)
                    return
                match = lambda e: e['text'] == text  # noqa: E731

            def change(cfg):
                cfg['acls'][name]['entries'] = [e for e in cfg['acls'][name]['entries'] if not match(e)]

            cli.modify(change)

        def acl_line(a):
            tokens = a[0].split()
            if config_fallthrough(tokens):
                return
            if tokens[0].lower() == 'remark':
                return
            if tokens[0].lower() == 'no':
                del_acl_entry(cli.acl_name, cli.acl_kind, tokens[1:])
            else:
                add_acl_entry(cli.acl_name, cli.acl_kind, tokens)

        # ---- IPv6 の ACL（ipv6 access-list、acl.py の *6。nftables の table ip6 fnl_acl6） ----
        def enter_acl6(a):
            if not cli.cfg().get('acls6', {}).get(a[0]):
                cli.modify(lambda cfg: cfg.setdefault('acls6', {}).setdefault(a[0], {'entries': []}))
            cli.mode = 'acl6'
            cli.acl_name = a[0]

        def add_acl6_entry(name, tokens):
            try:
                text, seq = acl.entry_text6(tokens[1:] if tokens and tokens[0].isdigit() else tokens)
            except acl.AclError as e:
                acl_error(e)
                return
            if tokens and tokens[0].isdigit():
                seq = int(tokens[0])
            entries = cli.cfg()['acls6'][name]['entries']
            if seq is None:
                if any(e['text'] == text for e in entries):
                    print('% Duplicate sequence number')
                    return
                seq = (max((e['seq'] for e in entries), default=0) // acl.SEQ_STEP + 1) * acl.SEQ_STEP
            elif any(e['seq'] == seq for e in entries):
                print('% Duplicate sequence number')
                return

            def change(cfg):
                cfg['acls6'][name]['entries'] = sorted(cfg['acls6'][name]['entries'] + [{'seq': seq, 'text': text}], key=lambda e: e['seq'])

            cli.modify(change)

        def del_acl6_entry(name, tokens):
            if len(tokens) == 1 and tokens[0].isdigit():
                match = lambda e: e['seq'] == int(tokens[0])  # noqa: E731
            else:
                try:
                    text, seq = acl.entry_text6(tokens)
                except acl.AclError as e:
                    acl_error(e)
                    return
                match = lambda e: (seq is not None and e['seq'] == seq) or (seq is None and e['text'] == text)  # noqa: E731

            def change(cfg):
                cfg['acls6'][name]['entries'] = [e for e in cfg['acls6'][name]['entries'] if not match(e)]

            cli.modify(change)

        def acl6_line(a):
            tokens = a[0].split()
            if config_fallthrough(tokens):
                return
            if tokens[0].lower() == 'remark':
                return
            if tokens[0].lower() == 'no':
                del_acl6_entry(cli.acl_name, tokens[1:])
            else:
                add_acl6_entry(cli.acl_name, tokens)

        def delete_acl6(a):
            def change(cfg):
                cfg.get('acls6', {}).pop(a[0], None)
                if not cfg.get('acls6'):
                    cfg.pop('acls6', None)

            cli.modify(change)

        def set_traffic_filter(a):
            if a[1].lower() not in ('in', 'out'):
                print("% Invalid input detected at '^' marker.")
                return

            def change(cfg):
                holder = helper_holder(cfg)
                if holder is not None:
                    holder['acl6_' + a[1].lower()] = a[0]

            cli.modify(change)

        def unset_traffic_filter(a):
            direction = a[-1].lower()
            if direction not in ('in', 'out'):
                print("% Invalid input detected at '^' marker.")
                return

            def change(cfg):
                holder = helper_holder(cfg)
                if holder is not None and (len(a) == 1 or holder.get('acl6_' + direction) == a[0]):
                    holder.pop('acl6_' + direction, None)

            cli.modify(change)

        def numbered_acl(a):
            kind = acl.acl_kind_of_number(a[0])
            if kind is None:
                print("% Invalid input detected at '^' marker.")
                return
            cli.modify(lambda cfg: cfg.setdefault('acls', {}).setdefault(a[0], {'type': kind, 'entries': []}))
            add_acl_entry(a[0], kind, a[1].split())

        def delete_acl(name):
            def change(cfg):
                cfg.get('acls', {}).pop(name, None)
                if not cfg.get('acls'):
                    cfg.pop('acls', None)

            cli.modify(change)

        def set_access_group(a):
            if a[1].lower() not in ('in', 'out'):
                print("% Invalid input detected at '^' marker.")
                return

            def change(cfg):
                holder = helper_holder(cfg)
                if holder is not None:
                    holder['acl_' + a[1].lower()] = a[0]

            cli.modify(change)

        def unset_access_group(a):
            direction = a[-1].lower()
            if direction not in ('in', 'out'):
                print("% Invalid input detected at '^' marker.")
                return

            def change(cfg):
                holder = helper_holder(cfg)
                if holder is not None and (len(a) == 1 or holder.get('acl_' + direction) == a[0]):
                    holder.pop('acl_' + direction, None)

            cli.modify(change)

        def set_nat_role(role):
            def fn(_a):
                def change(cfg):
                    holder = helper_holder(cfg)
                    if holder is not None:
                        if role is None:
                            holder.pop('nat', None)
                        else:
                            holder['nat'] = role

                cli.modify(change)

            return fn

        def nat_error(e):
            text = str(e)
            print(text if text.startswith(('%', 'Incomplete', 'Invalid')) else '% ' + text)

        def resolve_nat_iface(tokens):
            m = re.fullmatch(r'vlan(\d+)?', tokens[0], re.I)
            if m and m.group(1) and 1 <= int(m.group(1)) <= 4094:
                return f'vlan{int(m.group(1))}', 1
            if m and not m.group(1) and len(tokens) > 1 and tokens[1].isdigit() and 1 <= int(tokens[1]) <= 4094:
                return f'vlan{int(tokens[1])}', 2
            dev = sw.norm_iface(tokens[0])
            return (dev, 1) if dev else None

        def nat_pool(a):
            try:
                name, pool = nat.parse_pool([a[0]] + a[1].split())
            except nat.NatError as e:
                nat_error(e)
                return
            cli.modify(lambda cfg: cfg.setdefault('nat', {}).setdefault('pools', {}).__setitem__(name, pool))

        def nat_pool_del(a):
            def change(cfg):
                cfg.get('nat', {}).get('pools', {}).pop(a[0], None)
                prune_nat(cfg)

            cli.modify(change)

        def prune_nat(cfg):
            n = cfg.get('nat', {})
            if not n.get('pools'):
                n.pop('pools', None)
            if not n.get('rules'):
                n.pop('rules', None)
            if not n:
                cfg.pop('nat', None)

        def nat_source(a):
            try:
                rule = nat.parse_source(a[0].split(), resolve_nat_iface)
            except nat.NatError as e:
                nat_error(e)
                return

            def change(cfg):
                rules = cfg.setdefault('nat', {}).setdefault('rules', [])
                rules[:] = [r for r in rules if nat.rule_key(r) != nat.rule_key(rule)] + [rule]

            cli.modify(change)

        def nat_source_del(a):
            try:
                rule = nat.parse_source(a[0].split(), resolve_nat_iface)
            except nat.NatError as e:
                nat_error(e)
                return

            def change(cfg):
                rules = cfg.get('nat', {}).get('rules', [])
                rules[:] = [r for r in rules if nat.rule_key(r) != nat.rule_key(rule)]
                prune_nat(cfg)

            cli.modify(change)

        def show_nat_translations(_a):
            print(nat.show_translations(cli.cfg().get('nat', {}), self.conntrack_text()))

        def show_nat_statistics(_a):
            inside, outside = self.nat_roles(cli.cfg())
            print(nat.show_statistics(cli.cfg().get('nat', {}), {self.nat_iface_name(d) for d in inside}, {self.nat_iface_name(d) for d in outside}, self.conntrack_text()))

        def clear_nat(_a):
            sw.sh('conntrack', '-F')

        nat_shows = [(['show', 'ip', 'nat', 'translations'], show_nat_translations, 'Translation Entries'),
                     (['show', 'ip', 'nat', 'statistics'], show_nat_statistics, 'Translation statistics')]
        nat_clear = [(['clear', 'ip', 'nat', 'translation', '*'], clear_nat, 'Delete all dynamic translations'),
                     (['clear', 'ip', 'nat', 'translation', 'forced'], clear_nat, 'Delete all dynamic translations')]
        nat_entries = [
            (['ip', 'nat', 'pool', '<word>', '<line>'], nat_pool, 'Define pool of addresses'),
            (['no', 'ip', 'nat', 'pool', '<word>'], nat_pool_del, 'Delete a pool of addresses'),
            (['ip', 'nat', 'inside', 'source', '<line>'], nat_source, 'Source address translation'),
            (['no', 'ip', 'nat', 'inside', 'source', '<line>'], nat_source_del, 'Source address translation'),
        ]

        def show_access_lists(a):
            print(self.show_acls(cli.cfg(), a[0] if a else None))

        def show_ipv6_access_lists(a):
            print(self.show_acls6(cli.cfg(), a[0] if a else None))

        acl_shows = [(['show', 'ipv6', 'access-list'], show_ipv6_access_lists, 'List IPv6 access lists'),
                     (['show', 'ipv6', 'access-list', '<word>'], show_ipv6_access_lists, 'List IPv6 access lists'),
                     (['show', 'access-lists'], show_access_lists, 'List access lists'),
                     (['show', 'access-lists', '<word>'], show_access_lists, 'List access lists'),
                     (['show', 'ip', 'access-lists'], show_access_lists, 'List IP access lists'),
                     (['show', 'ip', 'access-lists', '<word>'], show_access_lists, 'List IP access lists')]
        acl_entries = [
            (['ip', 'access-list', 'standard', '<word>'], enter_acl('standard'), 'Standard Access List'),
            (['ip', 'access-list', 'extended', '<word>'], enter_acl('extended'), 'Extended Access List'),
            (['ipv6', 'access-list', '<word>'], enter_acl6, 'Configure an IPv6 access list'),
            (['no', 'ipv6', 'access-list', '<word>'], delete_acl6, 'Delete an IPv6 access list'),
            (['no', 'ip', 'access-list', '<word>', '<word>'], lambda a: delete_acl(a[1]), 'Delete an access list'),
            (['access-list', '<word>', '<line>'], numbered_acl, 'Add an access list entry'),
            (['no', 'access-list', '<word>'], lambda a: delete_acl(a[0]), 'Delete an access list'),
        ]
        acl_mode_entries = [
            (['end'], cli.do_end, 'Exit from configure mode'),
            (['exit'], cli.do_exit, 'Exit from the current mode'),
            (['do', '<line>'], cli.do_do, 'To run exec commands in config mode'),
            (['<line>'], acl_line, 'Access list entry'),
        ]
        # ---- DHCP サーバー（ip dhcp pool、dhcp.py。dnsmasq。ルーターと共通） ----
        def dhcp_error(e):
            text = str(e)
            print(text if text.startswith('%') or text.startswith('Incomplete') or text.startswith('Invalid') else '% ' + text)

        def prune_dhcp(cfg):
            d = cfg.get('dhcp', {})
            for k in ('pools', 'excluded'):
                if k in d and not d[k]:
                    d.pop(k)
            if 'dhcp' in cfg and not cfg['dhcp']:
                cfg.pop('dhcp')

        def dhcp_excluded(a):
            try:
                r = dhcp.parse_excluded(a[0].split())
            except dhcp.DhcpError as e:
                dhcp_error(e)
                return

            def change(cfg):
                ex = cfg.setdefault('dhcp', {}).setdefault('excluded', [])
                if r not in ex:
                    ex.append(r)

            cli.modify(change)

        def dhcp_excluded_del(a):
            try:
                r = dhcp.parse_excluded(a[0].split())
            except dhcp.DhcpError as e:
                dhcp_error(e)
                return

            def change(cfg):
                ex = cfg.get('dhcp', {}).get('excluded', [])
                if r in ex:
                    ex.remove(r)
                prune_dhcp(cfg)

            cli.modify(change)

        def dhcp_pool(a):
            if not re.fullmatch(r'[\w.-]{1,32}', a[0]):
                print("% Invalid input detected at '^' marker.")
                return
            cli.modify(lambda cfg: cfg.setdefault('dhcp', {}).setdefault('pools', {}).setdefault(a[0], {}))
            cli.mode = 'dhcp'
            cli.dhcp_pool = a[0]

        def dhcp_pool_del(a):
            def change(cfg):
                cfg.get('dhcp', {}).get('pools', {}).pop(a[0], None)
                prune_dhcp(cfg)

            cli.modify(change)

        def dhcp_line_of(word):
            return lambda a: dhcp_line([f'{word} {a[0]}'])

        def dhcp_line(a):
            tokens = a[0].split()
            if config_fallthrough(tokens):
                return
            negate = tokens[0].lower() == 'no'
            words = tokens[1:] if negate else tokens
            word = next((w for w in dhcp.POOL_COMMANDS if words and w.startswith(words[0].lower()) and len(words[0]) >= 2), None)
            if word is None:
                print("% Invalid input detected at '^' marker.")
                return
            name = cli.dhcp_pool
            try:
                dhcp.apply_pool_command({}, word, words[1:], negate)   # 先に検査する
            except dhcp.DhcpError as e:
                dhcp_error(e)
                return
            cli.modify(lambda cfg: dhcp.apply_pool_command(cfg['dhcp']['pools'][name], word, words[1:], negate))

        def leases_text():
            try:
                with open(DHCP_LEASES) as f:
                    return f.read()
            except OSError:
                return ''

        def show_dhcp_binding(_a):
            print(dhcp.show_binding(leases_text(), time.time()))

        def show_dhcp_pool(a):
            print(dhcp.show_pool(cli.cfg().get('dhcp', {}), leases_text(), a[0] if a else None))

        def clear_dhcp_binding(_a):
            sw.sh('pkill', '-x', 'dnsmasq')
            try:
                open(DHCP_LEASES, 'w').close()
            except OSError:
                pass

        # ---- DHCPv6（ipv6 dhcp pool、dhcp.py の *6。dnsmasq） ----
        def prune_dhcp6(cfg):
            d = cfg.get('dhcp6')
            if d is not None and not d.get('pools'):
                d.pop('pools', None)
            if d is not None and not d:
                cfg.pop('dhcp6')

        def dhcp6_pool(a):
            if not re.fullmatch(r'[\w.-]{1,32}', a[0]):
                print("% Invalid input detected at '^' marker.")
                return
            cli.modify(lambda cfg: cfg.setdefault('dhcp6', {}).setdefault('pools', {}).setdefault(a[0], {}))
            cli.mode = 'dhcp6'
            cli.dhcp_pool = a[0]

        def dhcp6_pool_del(a):
            def change(cfg):
                cfg.get('dhcp6', {}).get('pools', {}).pop(a[0], None)
                prune_dhcp6(cfg)

            cli.modify(change)

        def dhcp6_line_of(word):
            return lambda a: dhcp6_line([f'{word} {a[0]}'])

        def dhcp6_line(a):
            tokens = a[0].split()
            if config_fallthrough(tokens):
                return
            negate = tokens[0].lower() == 'no'
            words = tokens[1:] if negate else tokens
            word = next((w for w in dhcp.POOL6_COMMANDS if words and w.startswith(words[0].lower()) and len(words[0]) >= 2), None)
            if word is None:
                print("% Invalid input detected at '^' marker.")
                return
            name = cli.dhcp_pool
            locals_ = set(cli.cfg().get('dhcp6', {}).get('local_pools', {}))
            try:
                dhcp.apply_pool6_command({}, word, words[1:], negate, locals_)
            except dhcp.DhcpError as e:
                dhcp_error(e)
                return
            cli.modify(lambda cfg: dhcp.apply_pool6_command(cfg['dhcp6']['pools'][name], word, words[1:], negate, locals_))

        def dhcp6_server(a):
            name = a[0]

            def change(cfg):
                holder = helper_holder(cfg)
                if holder is not None:
                    holder['dhcp6_server'] = name

            cli.modify(change)

        def dhcp6_server_del(_a):
            def change(cfg):
                holder = helper_holder(cfg)
                if holder is not None:
                    holder.pop('dhcp6_server', None)

            cli.modify(change)

        def leases6_text():
            try:
                with open(KEA6_LEASES) as f:
                    return f.read()
            except OSError:
                return ''

        def show_dhcp6_binding(_a):
            print(dhcp.show_binding6(leases6_text()))

        def show_dhcp6_pool(a):
            print(dhcp.show_pool6(cli.cfg().get('dhcp6', {}), self.dhcp6_bindings(cli.cfg()), leases6_text(), a[0] if a else None))

        def show_local_pool(a):
            print(dhcp.show_local_pool(cli.cfg().get('dhcp6', {}), leases6_text(), a[0] if a else None))

        def local_pool(a):
            if not re.fullmatch(r'[\w.-]{1,32}', a[0]):
                print("% Invalid input detected at '^' marker.")
                return
            try:
                pool = dhcp.parse_local_pool(a[1].split())
            except dhcp.DhcpError as e:
                dhcp_error(e)
                return
            cli.modify(lambda cfg: cfg.setdefault('dhcp6', {}).setdefault('local_pools', {}).__setitem__(a[0], pool))

        def local_pool_del(a):
            def change(cfg):
                d = cfg.get('dhcp6', {})
                d.get('local_pools', {}).pop(a[0], None)
                if not d.get('local_pools'):
                    d.pop('local_pools', None)
                for p in d.get('pools', {}).values():
                    if p.get('pd_pool') == a[0]:
                        p.pop('pd_pool')
                if not d:
                    cfg.pop('dhcp6', None)

            cli.modify(change)

        def dhcp6_relay(negate):
            def fn(a):
                tokens = a[0].split() if a else []
                if not tokens or tokens[0].lower() != 'destination' or len(tokens) < 2:
                    print("% Invalid input detected at '^' marker." if tokens else '% Incomplete command.')
                    return
                dest = tokens[1]
                try:
                    ipaddress.IPv6Address(dest)
                except ValueError:
                    print("% Invalid input detected at '^' marker.")
                    return
                dev = None
                if len(tokens) > 2:
                    dev = ''.join(join_vlan_names(tokens[2:])).lower()
                entry = f'{ipaddress.IPv6Address(dest).compressed}' + (f'%{dev}' if dev else '')
                if ipaddress.IPv6Address(dest).is_link_local and not dev or ipaddress.IPv6Address(dest).is_multicast and not dev:
                    print('% A link-local or multicast destination needs an outgoing interface')
                    return

                def change(cfg):
                    holder = helper_holder(cfg)
                    if holder is None:
                        return
                    lst = [x for x in holder.get('dhcp6_relay', []) if x != entry]
                    if not negate:
                        lst.append(entry)
                    if lst:
                        holder['dhcp6_relay'] = lst
                    else:
                        holder.pop('dhcp6_relay', None)

                cli.modify(change)

            return fn

        dhcp6_shows = [(['show', 'ipv6', 'local', 'pool'], show_local_pool, 'IPv6 local pools'),
                       (['show', 'ipv6', 'local', 'pool', '<word>'], show_local_pool, 'One IPv6 local pool'),
                       (['show', 'ipv6', 'dhcp', 'binding'], show_dhcp6_binding, 'DHCPv6 bindings'),
                       (['show', 'ipv6', 'dhcp', 'pool'], show_dhcp6_pool, 'DHCPv6 pools'),
                       (['show', 'ipv6', 'dhcp', 'pool', '<word>'], show_dhcp6_pool, 'One DHCPv6 pool')]
        dhcp6_entries = [
            (['ipv6', 'dhcp', 'pool', '<word>'], dhcp6_pool, 'Configure DHCPv6 configuration information pool'),
            (['no', 'ipv6', 'dhcp', 'pool', '<word>'], dhcp6_pool_del, 'Delete a DHCPv6 pool'),
            (['ipv6', 'local', 'pool', '<word>', '<line>'], local_pool, 'IPv6 local prefix pool (for prefix delegation)'),
            (['no', 'ipv6', 'local', 'pool', '<word>'], local_pool_del, 'Delete an IPv6 local pool'),
        ]
        dhcp6_iface_entries = [
            (['ipv6', 'dhcp', 'server', '<word>'], dhcp6_server, 'Enable DHCPv6 server on this interface'),
            (['ipv6', 'dhcp', 'server', '<word>', '<line>'], dhcp6_server, 'Enable DHCPv6 server on this interface'),
            (['no', 'ipv6', 'dhcp', 'server'], dhcp6_server_del, 'Disable the DHCPv6 server'),
            (['no', 'ipv6', 'dhcp', 'server', '<line>'], dhcp6_server_del, 'Disable the DHCPv6 server'),
            (['ipv6', 'dhcp', 'relay', '<line>'], dhcp6_relay(False), 'Relay DHCPv6 requests to a server (destination X:X::X [interface])'),
            (['no', 'ipv6', 'dhcp', 'relay', '<line>'], dhcp6_relay(True), 'Remove a DHCPv6 relay destination'),
        ]
        dhcp6_mode_entries = [
            (['end'], cli.do_end, 'Exit from configure mode'),
            (['exit'], cli.do_exit, 'Exit from DHCPv6 pool configuration mode'),
            (['do', '<line>'], cli.do_do, 'To run exec commands in config mode'),
            (['address', '<line>'], dhcp6_line_of('address'), dhcp.POOL6_COMMANDS['address'][0]),
            (['prefix-delegation', '<line>'], dhcp6_line_of('prefix-delegation'), dhcp.POOL6_COMMANDS['prefix-delegation'][0]),
            (['dns-server', '<line>'], dhcp6_line_of('dns-server'), dhcp.POOL6_COMMANDS['dns-server'][0]),
            (['domain-name', '<line>'], dhcp6_line_of('domain-name'), dhcp.POOL6_COMMANDS['domain-name'][0]),
            (['<line>'], dhcp6_line, 'DHCPv6 pool command'),
        ]
        dhcp_shows = [(['show', 'ip', 'dhcp', 'binding'], show_dhcp_binding, 'DHCP address bindings'),
                      (['show', 'ip', 'dhcp', 'pool'], show_dhcp_pool, 'DHCP pools'),
                      (['show', 'ip', 'dhcp', 'pool', '<word>'], show_dhcp_pool, 'One DHCP pool')]
        dhcp_clear = [(['clear', 'ip', 'dhcp', 'binding', '*'], clear_dhcp_binding, 'Delete all DHCP bindings')]
        dhcp_entries = [
            (['ip', 'dhcp', 'excluded-address', '<line>'], dhcp_excluded, 'Prevent DHCP from assigning certain addresses'),
            (['no', 'ip', 'dhcp', 'excluded-address', '<line>'], dhcp_excluded_del, 'Prevent DHCP from assigning certain addresses'),
            *dhcp6_entries,
            (['ip', 'dhcp', 'pool', '<word>'], dhcp_pool, 'Configure DHCP address pools'),
            (['no', 'ip', 'dhcp', 'pool', '<word>'], dhcp_pool_del, 'Delete a DHCP pool'),
        ]
        dhcp_mode_entries = [
            (['end'], cli.do_end, 'Exit from configure mode'),
            (['exit'], cli.do_exit, 'Exit from DHCP pool configuration mode'),
            (['do', '<line>'], cli.do_do, 'To run exec commands in config mode'),
            (['network', '<line>'], dhcp_line_of('network'), dhcp.POOL_COMMANDS['network'][0]),
            (['default-router', '<line>'], dhcp_line_of('default-router'), dhcp.POOL_COMMANDS['default-router'][0]),
            (['dns-server', '<line>'], dhcp_line_of('dns-server'), dhcp.POOL_COMMANDS['dns-server'][0]),
            (['domain-name', '<line>'], dhcp_line_of('domain-name'), dhcp.POOL_COMMANDS['domain-name'][0]),
            (['lease', '<line>'], dhcp_line_of('lease'), dhcp.POOL_COMMANDS['lease'][0]),
            (['<line>'], dhcp_line, 'DHCP pool command'),
        ]
        # ---- IPsec（crypto isakmp / ipsec / map、interface Tunnel。ipsec.py。strongSwan） ----
        def ipsec_do(fn):
            """cfg['ipsec'] を変える。誤りは表示して、保存しない"""
            def change(cfg):
                ip = cfg.setdefault('ipsec', {})
                try:
                    fn(ip)
                finally:
                    ipsec.prune(ip)
                    if not ip:
                        cfg.pop('ipsec', None)

            try:
                cli.modify(change)
                return True
            except ipsec.IpsecError as e:
                text = str(e)
                print(text if text.startswith(('%', 'Incomplete', 'Invalid')) else '% ' + text)
                return False

        def match_path(paths, tokens):
            """略した語（se pe）も通す。(完全な語の並び, 残りの語)。合わなければ None"""
            best = None
            for path in paths:
                if len(tokens) >= len(path) and all(w.startswith(t.lower()) for t, w in zip(tokens, path)):
                    if best is None or len(path) > len(best[0]):
                        best = (path, tokens[len(path):])
            return best

        def enter_policy(a):
            def f(ip):
                cli.ipsec_prio = ipsec.policy_new(ip, a[0])
            if ipsec_do(f):
                cli.mode = 'isakmp'

        def isakmp_line(a):
            tokens = a[0].split()
            if config_fallthrough(tokens):
                return
            negate = tokens[0].lower() == 'no'
            words = tokens[1:] if negate else tokens
            word = next((w for w in ipsec.POLICY_WORDS if words and w.startswith(words[0].lower())), None)
            if word is None:
                print("% Invalid input detected at '^' marker.")
                return
            ipsec_do(lambda ip: ipsec.policy_set(ip, cli.ipsec_prio, word, words[1:], negate))

        def enter_transform(a):
            words = a[1].split() if len(a) > 1 else []

            def f(ip):
                ipsec.transform_new(ip, a[0], words)
                cli.ipsec_name = a[0]
            if ipsec_do(f):
                cli.mode = 'transform'

        def transform_line(a):
            tokens = a[0].split()
            if config_fallthrough(tokens):
                return
            if tokens[0].lower() == 'mode' and len(tokens) == 2:
                ipsec_do(lambda ip: ipsec.transform_mode(ip, cli.ipsec_name, tokens[1].lower()))
            else:
                print("% Invalid input detected at '^' marker.")

        def enter_cmap(a):
            if a[2].lower() != 'ipsec-isakmp':
                print("% Invalid input detected at '^' marker.")
                return

            def f(ip):
                cli.ipsec_seq = ipsec.map_new(ip, a[0], a[1])
                cli.ipsec_name = a[0]
            if ipsec_do(f):
                cli.mode = 'cmap'

        def cmap_line(a):
            tokens = a[0].split()
            if config_fallthrough(tokens):
                return
            negate = tokens[0].lower() == 'no'
            m = match_path(ipsec.MAP_PATHS, tokens[1:] if negate else tokens)
            if m is None:
                print("% Invalid input detected at '^' marker.")
                return
            ipsec_do(lambda ip: ipsec.map_cmd(ip, cli.ipsec_name, cli.ipsec_seq, m[0], m[1], negate))

        def enter_profile(a):
            def f(ip):
                ipsec.profile_new(ip, a[0])
                cli.ipsec_name = a[0]
            if ipsec_do(f):
                cli.mode = 'ipprofile'

        def profile_line(a):
            tokens = a[0].split()
            if config_fallthrough(tokens):
                return
            negate = tokens[0].lower() == 'no'
            m = match_path(ipsec.PROFILE_PATHS, tokens[1:] if negate else tokens)
            if m is None:
                print("% Invalid input detected at '^' marker.")
                return
            ipsec_do(lambda ip: ipsec.profile_cmd(ip, cli.ipsec_name, m[0], m[1], negate))

        def crypto_map_apply(negate):
            def fn(a):
                def change(cfg):
                    holder = helper_holder(cfg)
                    if holder is not None:
                        if negate:
                            holder.pop('crypto_map', None)
                        else:
                            holder['crypto_map'] = a[0]
                cli.modify(change)

            return fn

        def enter_tunnel(a):
            if not a[0].isdigit() or int(a[0]) > 9999:
                print("% Invalid input detected at '^' marker.")
                return
            cli.modify(lambda cfg: cfg.setdefault('tunnels', {}).setdefault(str(int(a[0])), {}))
            cli.tunnel_id = int(a[0])
            cli.mode = 'tunnel'

        def delete_tunnel(a):
            def change(cfg):
                cfg.get('tunnels', {}).pop(str(int(a[0])), None)
                if not cfg.get('tunnels'):
                    cfg.pop('tunnels', None)
            if a[0].isdigit():
                cli.modify(change)

        def tunnel_change(fn):
            def change(cfg):
                fn(cfg['tunnels'].setdefault(str(cli.tunnel_id), {}))
            cli.modify(change)

        def tunnel_cmd(negate):
            def fn(a):
                words = a[0].split()

                def f(t):
                    tt = t.setdefault('tunnel', {})
                    try:
                        ipsec.tunnel_set(tt, words, negate)
                    finally:
                        if not tt:
                            t.pop('tunnel', None)
                try:
                    tunnel_change(f)
                except ipsec.IpsecError as e:
                    text = str(e)
                    print(text if text.startswith(('%', 'Incomplete', 'Invalid')) else '% ' + text)

            return fn

        def tunnel_address(a):
            cidr = sw.addr_args_to_cidr(a)
            if cidr is None or int(cidr.split('/')[1]) > 30:
                print("% Invalid input detected at '^' marker.")
                return
            tunnel_change(lambda t: t.__setitem__('address', cidr))

        def tunnel_no_address(_a):
            tunnel_change(lambda t: t.pop('address', None))

        def tunnel_shutdown(on):
            return lambda _a: tunnel_change(lambda t: t.__setitem__('shutdown', True) if on else t.pop('shutdown', None))

        def ipsec_applied(cfg):
            return self.ipsec_applied(cfg)

        # IKEv2・攻撃モードの peer のブロック（ipsec.BLOCKS を種類ごとに）
        def enter_block(kind):
            def fn(a):
                got = {}
                if ipsec_do(lambda ip: got.update(ipsec.block_enter(ip, kind, a[0]))):
                    cli.ipsec_ctx = got
                    cli.mode = kind
            return fn

        def block_line(kind):
            def fn(a):
                tokens = a[0].split()
                if config_fallthrough(tokens):
                    return
                negate = tokens[0].lower() == 'no'
                m = match_path([list(p) for p in ipsec.BLOCKS[kind]['paths']], tokens[1:] if negate else tokens)
                if m is None:
                    print("% Invalid input detected at '^' marker.")
                    return
                path, rest = m
                if kind == 'ikev2-keyring' and path == ['peer'] and not negate:
                    if len(rest) != 1:
                        print('% Incomplete command.' if not rest else "% Invalid input detected at '^' marker.")
                        return
                    got = {}
                    if ipsec_do(lambda ip: got.update(ipsec.block_enter(ip, 'ikev2-peer', rest[0], parent=cli.ipsec_ctx['name']))):
                        cli.ipsec_ctx = got
                        cli.mode = 'ikev2-peer'
                    return
                ipsec_do(lambda ip: ipsec.block_cmd(ip, kind, cli.ipsec_ctx, path, rest, negate))
            return fn

        def peer_exit(_a):
            cli.mode = 'ikev2-keyring'
            cli.ipsec_ctx = {'name': cli.ipsec_ctx['name']}

        def show_ikev2_sa(_a):
            print(ipsec.show_ikev2_sa(ipsec.parse_sas(self.swanctl_sas())))

        def show_isakmp_sa(_a):
            print(ipsec.show_isakmp_sa(ipsec.parse_sas(self.swanctl_sas())))

        def show_isakmp_policy(_a):
            print(ipsec.show_isakmp_policy(cli.cfg().get('ipsec', {})))

        def show_transform_sets(_a):
            print(ipsec.show_transform_sets(cli.cfg().get('ipsec', {})))

        def show_profiles(_a):
            print(ipsec.show_profiles(cli.cfg().get('ipsec', {})))

        def show_cmap(_a):
            cfg = cli.cfg()
            print(ipsec.show_map(cfg.get('ipsec', {}), ipsec_applied(cfg)))

        def show_ipsec_sa(_a):
            cfg = cli.cfg()
            applied = ipsec_applied(cfg)
            tunnels = ipsec.tunnel_specs(self.tunnel_view(cfg), self.addr_of, self.addr6_of)
            entries = ipsec.active_entries(cfg.get('ipsec', {}), applied, cfg.get('acls', {})) + ipsec.tunnel_entries(cfg.get('ipsec', {}), tunnels)
            print(ipsec.show_ipsec_sa(cfg.get('ipsec', {}), ipsec.parse_sas(self.swanctl_sas()), applied, entries))

        def clear_crypto(_a):
            for sa in ipsec.parse_sas(self.swanctl_sas()):
                sw.sh('swanctl', '--terminate', '--ike', sa['name'], timeout=15)

        def show_pki(fn):
            return lambda _a: print(fn(cli.cfg().get('ipsec', {})))

        def pki_say(fn):
            return lambda a: ipsec_do(lambda ip: print(fn(ip, *a[0].split())))

        pki_cmds = [(['crypto', 'key', 'generate', '<line>'], lambda a: ipsec_do(lambda ip: print(ipsec.key_generate(ip, a[0].split()))), 'Generate new keys'),
                    (['crypto', 'key', 'zeroize', '<line>'], lambda a: ipsec_do(lambda ip: ipsec.key_zeroize(ip, a[0].split())), 'Remove keys'),
                    (['crypto', 'pki', 'authenticate', '<word>'], pki_say(lambda ip, name: ipsec.pki_authenticate(ip, name)), 'Get the CA certificate'),
                    (['crypto', 'pki', 'enroll', '<word>'], pki_say(lambda ip, name: ipsec.pki_enroll(ip, name)), 'Request a certificate from the CA')]
        pki_shows = [(['show', 'crypto', 'pki', 'trustpoints'], show_pki(ipsec.show_pki_trustpoints), 'Trustpoints'),
                     (['show', 'crypto', 'pki', 'certificates'], show_pki(ipsec.show_pki_certificates), 'Certificates'),
                     (['show', 'crypto', 'pki', 'server'], show_pki(ipsec.show_pki_server), 'Certificate server'),
                     (['show', 'crypto', 'key', 'mypubkey', 'rsa'], show_pki(ipsec.show_mypubkey), 'Public parts of my RSA keys')]
        ipsec_shows = [(['show', 'crypto', 'isakmp', 'sa'], show_isakmp_sa, 'IKE Security Associations'),
                       (['show', 'crypto', 'isakmp', 'policy'], show_isakmp_policy, 'Show ISAKMP protection suite policy'),
                       (['show', 'crypto', 'ipsec', 'sa'], show_ipsec_sa, 'IPsec Security Associations'),
                       (['show', 'crypto', 'ipsec', 'transform-set'], show_transform_sets, 'Crypto transform sets'),
                       (['show', 'crypto', 'ipsec', 'profile'], show_profiles, 'IPsec profiles'),
                       (['show', 'crypto', 'map'], show_cmap, 'Crypto maps')]
        ipsec_shows.append((['show', 'crypto', 'ikev2', 'sa'], show_ikev2_sa, 'IKEv2 Security Associations'))
        ipsec_clear = [(['clear', 'crypto', 'sa'], clear_crypto, 'Clear IPsec security associations'),
                       (['clear', 'crypto', 'isakmp'], clear_crypto, 'Clear IKE security associations')]
        ipsec_entries = [
            (['crypto', 'isakmp', 'policy', '<word>'], enter_policy, 'Set policy for an ISAKMP protection suite'),
            (['no', 'crypto', 'isakmp', 'policy', '<word>'], lambda a: ipsec_do(lambda ip: ipsec.policy_del(ip, a[0])), 'Delete an ISAKMP policy'),
            (['crypto', 'isakmp', 'key', '<line>'], lambda a: ipsec_do(lambda ip: ipsec.key_set(ip, a[0].split())), 'Set pre-shared key for remote peer'),
            (['no', 'crypto', 'isakmp', 'key', '<line>'], lambda a: ipsec_do(lambda ip: ipsec.key_del(ip, a[0].split())), 'Delete a pre-shared key'),
            (['crypto', 'ipsec', 'transform-set', '<word>', '<line>'], enter_transform, 'Define transform and settings'),
            (['no', 'crypto', 'ipsec', 'transform-set', '<word>'], lambda a: ipsec_do(lambda ip: ipsec.transform_del(ip, a[0])), 'Delete a transform set'),
            (['crypto', 'ipsec', 'profile', '<word>'], enter_profile, 'Define an IPsec profile'),
            (['no', 'crypto', 'ipsec', 'profile', '<word>'], lambda a: ipsec_do(lambda ip: ipsec.profile_del(ip, a[0])), 'Delete an IPsec profile'),
            (['crypto', 'map', '<word>', '<word>', '<word>'], enter_cmap, 'Enter a crypto map'),
            (['no', 'crypto', 'map', '<word>'], lambda a: ipsec_do(lambda ip: ipsec.map_del(ip, a[0])), 'Delete a crypto map'),
            (['no', 'crypto', 'map', '<word>', '<word>'], lambda a: ipsec_do(lambda ip: ipsec.map_del(ip, a[0], a[1])), 'Delete a crypto map entry'),
            (['interface', 'tunnel', '<word>'], enter_tunnel, 'Tunnel interface'),
            (['no', 'interface', 'tunnel', '<word>'], delete_tunnel, 'Delete a tunnel interface'),
        ]
        for _kind, _b in ipsec.BLOCKS.items():
            if _b['enter']:
                ipsec_entries += [(_b['enter'] + ['<word>'], enter_block(_kind), 'Enter ' + _b['prompt']),
                                  (['no'] + _b['enter'] + ['<word>'], (lambda k: lambda a: ipsec_do(lambda ip: ipsec.block_del(ip, k, a[0])))(_kind), 'Delete it')]
        crypto_if_entries = [
            (['crypto', 'map', '<word>'], crypto_map_apply(False), 'Assign a crypto map to the interface'),
            (['no', 'crypto', 'map'], crypto_map_apply(True), 'Remove the crypto map from the interface'),
            (['no', 'crypto', 'map', '<word>'], crypto_map_apply(True), 'Remove the crypto map from the interface'),
        ]

        def own_mode(line_handler, exit_help):
            return [
                (['end'], cli.do_end, 'Exit from configure mode'),
                (['exit'], cli.do_exit, exit_help),
                (['do', '<line>'], cli.do_do, 'To run exec commands in config mode'),
                (['<line>'], line_handler, 'Command of this mode'),
            ]

        block_modes = {}
        for _kind, _b in ipsec.BLOCKS.items():
            block_modes[_kind] = own_mode(block_line(_kind), 'Exit from the current mode')
        block_modes['ikev2-peer'] = [(['exit'], peer_exit, 'Exit to the keyring')] + [e for e in block_modes['ikev2-peer'] if e[0] != ['exit']]
        tunnel_mode_entries = [
            (['end'], cli.do_end, 'Exit from configure mode'),
            (['exit'], cli.do_exit, 'Exit from the current mode'),
            (['do', '<line>'], cli.do_do, 'To run exec commands in config mode'),
            (['ip', 'address', '<ip>', '<mask>'], tunnel_address, 'Set the IP address of the tunnel'),
            (['ip', 'address', '<ipprefix>'], tunnel_address, 'Set the IP address of the tunnel'),
            (['no', 'ip', 'address'], tunnel_no_address, 'Remove the IP address'),
            (['ipv6', 'address', '<line>'], ip6_address, 'Configure IPv6 address on interface'),
            (['no', 'ipv6', 'address'], no_ip6_address, 'Remove the IPv6 addresses'),
            (['no', 'ipv6', 'address', '<line>'], no_ip6_address, 'Remove an IPv6 address'),
            (['ipv6', 'enable'], ip6_enable(True), 'Enable IPv6 on interface (link-local)'),
            (['no', 'ipv6', 'enable'], ip6_enable(False), 'Disable IPv6 on interface'),
            (['ipv6', 'ospf', '<line>'], iface6_frr('ospf', False), 'OSPFv3 interface commands'),
            (['no', 'ipv6', 'ospf', '<line>'], iface6_frr('ospf', True), 'OSPFv3 interface commands'),
            (['tunnel', '<line>'], tunnel_cmd(False), 'protocol-over-protocol tunneling (source, destination, mode, protection)'),
            (['no', 'tunnel', '<line>'], tunnel_cmd(True), 'Remove a tunnel setting'),
            (['ip', 'ospf', '<line>'], iface_ospf(False), 'OSPF interface commands'),
            (['no', 'ip', 'ospf', '<line>'], iface_ospf(True), 'OSPF interface commands'),
            (['shutdown'], tunnel_shutdown(True), 'Shutdown the selected interface'),
            (['no', 'shutdown'], tunnel_shutdown(False), 'Restart the selected interface'),
        ]
        iface_entries = [
            (['ip', 'ospf', '<line>'], iface_ospf(False), 'OSPF interface commands'),
            (['no', 'ip', 'ospf', '<line>'], iface_ospf(True), 'OSPF interface commands'),
            (['ipv6', 'address', '<line>'], ip6_address, 'Configure IPv6 address on interface'),
            (['no', 'ipv6', 'address'], no_ip6_address, 'Remove the IPv6 addresses'),
            (['no', 'ipv6', 'address', '<line>'], no_ip6_address, 'Remove an IPv6 address'),
            (['ipv6', 'enable'], ip6_enable(True), 'Enable IPv6 on interface (link-local)'),
            (['no', 'ipv6', 'enable'], ip6_enable(False), 'Disable IPv6 on interface'),
            (['ipv6', 'ospf', '<line>'], iface6_frr('ospf', False), 'OSPFv3 interface commands'),
            (['no', 'ipv6', 'ospf', '<line>'], iface6_frr('ospf', True), 'OSPFv3 interface commands'),
            (['ipv6', 'rip', '<line>'], ripng_enable(False), 'Configure RIP routing protocol'),
            (['no', 'ipv6', 'rip', '<line>'], ripng_enable(True), 'Configure RIP routing protocol'),
            (['ipv6', 'nd', '<line>'], iface6_frr('nd', False), 'IPv6 interface Neighbor Discovery subcommands'),
            (['no', 'ipv6', 'nd', '<line>'], iface6_frr('nd', True), 'IPv6 interface Neighbor Discovery subcommands'),
            (['vrrp', '<line>'], iface_vrrp(False), 'VRRP Interface configuration commands'),
            (['no', 'vrrp', '<line>'], iface_vrrp(True), 'VRRP Interface configuration commands'),
            (['ip', 'helper-address', '<ip>'], helper_add, 'Specify a destination address for UDP broadcasts (DHCP relay)'),
            (['no', 'ip', 'helper-address'], helper_del, 'Remove all helper addresses'),
            (['no', 'ip', 'helper-address', '<ip>'], helper_del, 'Remove a helper address'),
            (['ip', 'nat', 'inside'], set_nat_role('inside'), 'Inside interface for address translation'),
            (['ip', 'nat', 'outside'], set_nat_role('outside'), 'Outside interface for address translation'),
            (['no', 'ip', 'nat', 'inside'], set_nat_role(None), 'Remove the NAT role'),
            (['no', 'ip', 'nat', 'outside'], set_nat_role(None), 'Remove the NAT role'),
            *dhcp6_iface_entries,
            (['ipv6', 'traffic-filter', '<word>', '<word>'], set_traffic_filter, 'Filter IPv6 traffic (in|out)'),
            (['no', 'ipv6', 'traffic-filter', '<word>'], unset_traffic_filter, 'Remove the IPv6 traffic filter (in|out)'),
            (['no', 'ipv6', 'traffic-filter', '<word>', '<word>'], unset_traffic_filter, 'Remove the IPv6 traffic filter'),
            (['ip', 'access-group', '<word>', '<word>'], set_access_group, 'Specify access control for packets (in|out)'),
            (['no', 'ip', 'access-group', '<word>'], unset_access_group, 'Remove the access group (in|out)'),
            (['no', 'ip', 'access-group', '<word>', '<word>'], unset_access_group, 'Remove the access group'),
        ]
        router_entries = [(['router', 'ospf'], enter_router('ospf'), 'Open Shortest Path First (OSPF)'),
                          (['router', 'ospf', '<word>'], enter_router('ospf'), 'Open Shortest Path First (OSPF)'),
                          (['no', 'router', 'ospf'], leave_router('ospf'), 'Remove OSPF'),
                          (['no', 'router', 'ospf', '<word>'], leave_router('ospf'), 'Remove OSPF'),
                          (['ipv6', 'router', 'ospf'], enter_router('ospf6'), 'Open Shortest Path First (OSPFv3)'),
                          (['ipv6', 'router', 'ospf', '<word>'], enter_router('ospf6'), 'Open Shortest Path First (OSPFv3)'),
                          (['no', 'ipv6', 'router', 'ospf'], leave_router('ospf6'), 'Remove OSPFv3'),
                          (['no', 'ipv6', 'router', 'ospf', '<word>'], leave_router('ospf6'), 'Remove OSPFv3'),
                          (['ipv6', 'router', 'rip', '<word>'], enter_router('ripng', name=True), 'IPv6 Routing Information Protocol (RIPng)'),
                          (['no', 'ipv6', 'router', 'rip', '<word>'], leave_router('ripng'), 'Remove RIPng'),
                          (['router', 'bgp', '<word>'], enter_router('bgp'), 'Border Gateway Protocol (BGP)'),
                          (['no', 'router', 'bgp', '<word>'], leave_router('bgp'), 'Remove BGP'),
                          (['router', 'rip'], enter_router('rip'), 'Routing Information Protocol (RIP)'),
                          (['no', 'router', 'rip'], leave_router('rip'), 'Remove RIP')]
        policy_entries = [
            (['route-map', '<word>', '<rmaction>'], enter_route_map, 'Create route-map or enter route-map command mode'),
            (['route-map', '<word>', '<rmaction>', '<word>'], enter_route_map, 'Sequence to insert to/delete from existing route-map entry'),
            (['no', 'route-map', '<line>'], frr_global('route-map', True), 'Delete route-map'),
            (['ip', 'prefix-list', '<line>'], frr_global('ip prefix-list'), 'Build a prefix list'),
            (['no', 'ip', 'prefix-list', '<line>'], frr_global('ip prefix-list', True), 'Delete a prefix list'),
            (['ip', 'as-path', '<line>'], frr_global('ip as-path'), 'BGP autonomous system path filter'),
            (['no', 'ip', 'as-path', '<line>'], frr_global('ip as-path', True), 'BGP autonomous system path filter'),
            (['ip', 'community-list', '<line>'], frr_global('ip community-list'), 'Add a community list entry'),
            (['no', 'ip', 'community-list', '<line>'], frr_global('ip community-list', True), 'Add a community list entry'),
        ]
        return {
            'exec': [show_route] + shows + acl_shows + nat_shows + nat_clear + dhcp_shows + dhcp6_shows + dhcp_clear + ipsec_shows + ipsec_clear + pki_shows + pki_cmds,
            'user': [show_route] + shows + acl_shows + nat_shows + dhcp_shows + dhcp6_shows,
            'acl-std': acl_mode_entries,
            'acl-ext': acl_mode_entries,
            'acl6': [
                (['end'], cli.do_end, 'Exit from configure mode'),
                (['exit'], cli.do_exit, 'Exit from the current mode'),
                (['do', '<line>'], cli.do_do, 'To run exec commands in config mode'),
                (['<line>'], acl6_line, 'IPv6 access list entry'),
            ],
            'route-map': [
                (['end'], cli.do_end, 'Exit from configure mode'),
                (['exit'], cli.do_exit, 'Exit from the current mode'),
                (['do', '<line>'], cli.do_do, 'To run exec commands in config mode'),
                (['<line>'], router_line, 'Route-map command'),
            ],
            'router': [
                (['end'], cli.do_end, 'Exit from configure mode'),
                (['exit'], router_exit, 'Exit from the current mode'),
                (['exit-address-family'], lambda a: setattr(cli, 'frr_af', None), 'Exit from Address Family configuration mode'),
                (['do', '<line>'], cli.do_do, 'To run exec commands in config mode'),
                # router ospf/bgp/rip でよく使う語を ? とTab補完に出す（実体は router_line。ここに無い語も <line> で router_line に渡る）。
                # OSPF・BGP・RIP をまとめた広めの一覧（モードごとに出し分けないが、使える語はそのまま通る）
                # network は実行時は <line> でまとめて router_line に渡す（OSPF/BGP/RIP の翻訳はそこで行う）。
                # <ip>・<ipprefix> は ? とTab補完に A.B.C.D / A.B.C.D/M を出すためだけに置く（実行時は <line> が先に拾う）
                (['network', '<ip>'], router_kw('network'), 'Enable routing on an IP network'),
                (['network', '<ipprefix>'], router_kw('network'), 'Enable routing on an IP network'),
                (['network', '<line>'], router_kw('network'), 'Enable routing on an IP network'),
                (['area', '<line>'], router_kw('area'), 'OSPF area parameters'),
                (['passive-interface', '<line>'], router_kw('passive-interface'), 'Suppress routing updates on an interface'),
                (['default-information', '<line>'], router_kw('default-information'), 'Control distribution of default information'),
                (['redistribute', '<line>'], router_kw('redistribute'), 'Redistribute information from another routing protocol'),
                (['router-id', '<line>'], router_kw('router-id'), 'Set the router identifier'),
                (['neighbor', '<line>'], router_kw('neighbor'), 'Specify a neighbor router (BGP/RIP)'),
                (['address-family', '<line>'], router_kw('address-family'), 'Enter address family configuration mode (BGP)'),
                (['version', '<line>'], router_kw('version'), 'Set routing protocol version (RIP)'),
                (['default-metric', '<line>'], router_kw('default-metric'), 'Set metric of redistributed routes'),
                (['maximum-paths', '<line>'], router_kw('maximum-paths'), 'Forward packets over multiple paths'),
                (['<line>'], router_line, 'Routing protocol command'),
            ],
            'svi': iface_entries + crypto_if_entries,
            'dhcp': dhcp_mode_entries,
            'dhcp6': dhcp6_mode_entries,
            'isakmp': own_mode(isakmp_line, 'Exit from ISAKMP policy configuration mode'),
            'transform': own_mode(transform_line, 'Exit from crypto transform configuration mode'),
            'cmap': own_mode(cmap_line, 'Exit from crypto map configuration mode'),
            'ipprofile': own_mode(profile_line, 'Exit from IPsec profile configuration mode'),
            'tunnel': tunnel_mode_entries,
            **block_modes,
            'config': router_entries + policy_entries + acl_entries + nat_entries + dhcp_entries + ipsec_entries + pki_cmds + [
                (['track', '<word>', 'interface', '<line>'], set_track(['interface']), 'Track an interface (line-protocol)'),
                (['track', '<word>', 'ip', 'route', '<line>'], set_track(['ip', 'route']), 'Track a route (reachability)'),
                (['no', 'track', '<word>'], del_track, 'Remove a tracked object'),
                (['ipv6', 'unicast-routing'], set_routing6(True), 'Enable unicast routing'),
                (['no', 'ipv6', 'unicast-routing'], set_routing6(False), 'Disable unicast routing'),
                (['ipv6', 'route', '<line>'], add_route6, 'Configure static IPv6 routes'),
                (['no', 'ipv6', 'route', '<line>'], del_route6, 'Remove static IPv6 routes'),
                (['ip', 'routing'], set_routing(True), 'Enable IP routing'),
                (['no', 'ip', 'routing'], set_routing(False), 'Disable IP routing'),
                (['ip', 'route', '<ip>', '<mask>', '<ip>'], add_route, 'Establish static routes'),
                (['ip', 'route', '<ipprefix>', '<ip>'], add_route_p, 'Establish static routes'),
                (['no', 'ip', 'route', '<ip>', '<mask>'], del_route, 'Remove static routes'),
                (['no', 'ip', 'route', '<ip>', '<mask>', '<ip>'], del_route, 'Remove a static route'),
                (['no', 'ip', 'route', '<ipprefix>'], del_route_p, 'Remove static routes'),
                (['no', 'ip', 'route', '<ipprefix>', '<ip>'], del_route_p, 'Remove a static route'),
            ],
            'interface': iface_entries + crypto_if_entries + [
                (['no', 'switchport'], no_switchport, 'Make the interface a routed port'),
                (['switchport'], switchport, 'Set the interface to switchport (Layer 2) mode'),
                (['ip', 'address', '<ip>', '<mask>'], ip_address, 'Set the IP address of a routed port'),
                (['ip', 'address', '<ipprefix>'], ip_address, 'Set the IP address of a routed port'),
                (['no', 'ip', 'address'], no_ip_address, 'Remove the IP address'),
            ],
        }

    def track_summary(self, cfg):
        """show vrrp の後ろに添える、track中のインスタンスの優先度"""
        states = self.track_states(cfg)
        want = self.track_priorities(cfg, states)
        out = []
        for dev, groups in sorted(cfg.get('vrrp_tracks', {}).items()):
            for vrid, ent in sorted(groups.items(), key=lambda kv: int(kv[0])):
                prio = want[(dev, int(vrid))]
                base = ent.get('base') or DEFAULT_VRRP_PRIORITY
                down = [f'track {t}' for t in sorted(ent['tracks'], key=int) if not states.get(int(t), True)]
                out.append(f'Tracking: {dev} VRID {vrid}: priority {prio} (configured {base})' + (f', {", ".join(down)} down' if down else ''))
        return '\n'.join(out)

    def show_tracks(self, cfg, only=None):
        tracks = cfg.get('tracks', {})
        states = self.track_states(cfg)
        out = []
        for tid in sorted(tracks, key=int):
            if only is not None and int(tid) != only:
                continue
            out += [f'Track {tid}', f'  {describe_track(tracks[tid])}', f'  {"Line protocol" if tracks[tid]["type"] == "interface" else "Reachability"} is {"Up" if states[int(tid)] else "Down"}']
            users = [f'    VRRP {dev} {vrid} decrement {ent["tracks"][tid]}' for dev, groups in sorted(cfg.get('vrrp_tracks', {}).items())
                     for vrid, ent in sorted(groups.items(), key=lambda kv: int(kv[0])) if tid in ent['tracks']]
            if users:
                out += ['  Tracked by:'] + users
        return '\n'.join(out)

    def show_ip_route(self, cfg):
        if not self.routing(cfg):
            return NOT_ENABLED
        out = self.sw.sh('vtysh', '-c', 'show ip route', timeout=5)
        if out.returncode != 0:
            return '% Routing is starting. Try again in a few seconds.'
        return routeview.hide_mgmt_routes(out.stdout).rstrip()

    def show_ipv6_interface_brief(self, cfg):
        """Cisco の show ipv6 interface brief：インターフェースごとに [状態]、続けてアドレス（リンクローカル、グローバル）"""
        sw = self.sw
        devs = {}
        for vid in sw.svi_ids(cfg):
            devs[f'vlan{vid}'] = f'Vlan{vid}'
        for name in sorted(self.routed_ports(cfg)):
            devs[name] = name
        out = []
        for dev, label in devs.items():
            flags, addrs = [], []
            try:
                for e in json.loads(sw.sh('ip', '-j', '-6', 'addr', 'show', 'dev', dev).stdout or '[]'):
                    flags = e.get('flags', [])
                    for a in e.get('addr_info', []):
                        addrs.append((a['scope'], a['local'], bool(a.get('tentative'))))
            except (ValueError, KeyError, IndexError):
                pass
            if 'UP' in flags:
                state = '[up/up]' if 'LOWER_UP' in flags else '[up/down]'
            else:
                state = '[administratively down/down]'
            out.append(f'{label:<23}{state}')
            for scope, addr, tentative in sorted(addrs, key=lambda t: (t[0] != 'link', t[1])):
                out.append(f'    {ipaddress.IPv6Address(addr).compressed.upper()}' + (' [TEN]' if tentative else ''))
        return '\n'.join(out)

    def show_ipv6_interface(self, cfg, name):
        """Cisco の show ipv6 interface [名前]（カーネルと設定から）"""
        sw = self.sw
        devs = {f'vlan{vid}': f'Vlan{vid}' for vid in sw.svi_ids(cfg)}
        devs.update({n: n for n in sorted(self.routed_ports(cfg))})
        devs.update({f'tunnel{n}': f'Tunnel{n}' for n in cfg.get('tunnels', {})})
        if name is not None:
            want = ''.join(join_vlan_names(name.split())).lower()
            want = re.sub(r'^tunnel\s*', 'tunnel', want)
            found = [d for d in devs if d.lower() == want]
            if not found:
                return "% Invalid input detected at '^' marker."
            devs = {found[0]: devs[found[0]]}
        out = []
        for dev, label in devs.items():
            flags, addrs = [], []
            mtu = ''
            try:
                for e in json.loads(sw.sh('ip', '-j', '-6', 'addr', 'show', 'dev', dev).stdout or '[]'):
                    flags, mtu = e.get('flags', []), e.get('mtu', '')
                    for a in e.get('addr_info', []):
                        addrs.append((a['scope'], a['local'], a['prefixlen'], bool(a.get('tentative'))))
            except (ValueError, KeyError, IndexError):
                pass
            up = 'UP' in flags
            line = 'up' if up and 'LOWER_UP' in flags else 'down'
            out.append(f'{label} is {"up" if up else "administratively down"}, line protocol is {line}')
            ll = [a for a in addrs if a[0] == 'link']
            if not addrs:
                out.append('  IPv6 is disabled, link-local address unassigned' if not self.holder_of(cfg, dev).get('ipv6_enable') else '  IPv6 is enabled, link-local address is not yet assigned')
                continue
            out.append('  IPv6 is enabled, link-local address is ' + (ipaddress.IPv6Address(ll[0][1]).compressed.upper() if ll else 'unassigned') + (' [TEN]' if ll and ll[0][3] else ''))
            out.append('  No Virtual link-local address(es):')
            glob = [a for a in addrs if a[0] == 'global']
            out.append('  Global unicast address(es):' if glob else '  No global unicast address is configured')
            for _, addr, plen, ten in glob:
                net = ipaddress.IPv6Network(f'{addr}/{plen}', strict=False)
                out.append(f'    {ipaddress.IPv6Address(addr).compressed.upper()}, subnet is {str(net).upper()}' + (' [TEN]' if ten else ''))
            groups = []
            try:
                text = sw.sh('ip', '-6', 'maddr', 'show', 'dev', dev).stdout
                groups = [m.group(1).upper() for m in re.finditer(r'inet6 (ff\S+)', text)]
            except Exception:
                pass
            out.append('  Joined group address(es):')
            out += [f'    {g}' for g in sorted(set(ipaddress.IPv6Address(x).compressed.upper() for x in groups))]
            out.append(f'  MTU is {mtu} bytes')
            out.append('  ICMP error messages limited to one every 100 milliseconds')
            out.append('  ICMP redirects are enabled')
            out.append('  ICMP unreachables are enabled')
            out.append('  ND DAD is enabled, number of DAD attempts: 1')
            out.append('  ND reachable time is 30000 milliseconds')
            sends = self.routing6(cfg) and not dev.startswith('tunnel') and not self.holder_of(cfg, dev).get('ra_suppress') and bool(glob)
            if sends:
                out.append('  ND router advertisements are sent every 200 seconds')
                out.append('  ND router advertisements live for 1800 seconds')
                out.append('  Hosts use stateless autoconfig for addresses.')
            else:
                out.append('  ND router advertisements are not sent')
        return '\n'.join(out)

    def show_ipv6_neighbors(self, cfg):
        """Cisco の show ipv6 neighbors（ip -6 neigh の写し）"""
        states = {'REACHABLE': 'REACH', 'STALE': 'STALE', 'DELAY': 'DELAY', 'PROBE': 'PROBE', 'INCOMPLETE': 'INCMP', 'FAILED': 'INCMP', 'PERMANENT': 'REACH'}
        rows = []
        try:
            entries = json.loads(self.sw.sh('ip', '-j', '-6', 'neigh', 'show').stdout or '[]')
        except ValueError:
            entries = []
        for e in entries:
            dev = e.get('dev', '')
            if dev == 'eth0' or not e.get('lladdr'):
                continue
            m = re.fullmatch(r'vlan(\d+)', dev)
            label = f'Vl{m.group(1)}' if m else dev
            mac = e['lladdr'].replace(':', '')
            mac = f'{mac[0:4]}.{mac[4:8]}.{mac[8:12]}'
            rows.append((e['dst'], mac, states.get((e.get('state') or ['STALE'])[0], 'STALE'), label))
        out = [f'{"IPv6 Address":<40}{"Age":>4} {"Link-layer Addr":<15} {"State":<6}Interface']
        for dst, mac, state, label in sorted(rows):
            out.append(f'{ipaddress.IPv6Address(dst).compressed.upper():<40}{"-":>4} {mac:<15} {state:<6}{label}')
        return '\n'.join(out)

    # ---- FRRへの受け渡し（OSPF・BGP・RIP） ----
    def frr_ready(self, cli):
        """FRRにコマンドを渡せる状態か。渡せなければ理由を出す"""
        if not self.any_routing(cli.cfg()):
            print('% IP routing not enabled. Use "ip routing" first.')
            return False
        # ip routing の直後は、エージェントがFRRを起動し終えるまで数秒かかる。打ってすぐ失敗しないよう、最大10秒待つ
        deadline = time.time() + FRR_WAIT_SEC
        while not self.frr_ready_now():
            if time.time() > deadline:
                print('% Routing is starting. Try again in a few seconds.')
                return False
            time.sleep(0.5)
        return True

    def frr_ready_now(self):
        return self.frr_running() and self.sw.sh('vtysh', '-c', 'show version', timeout=5).returncode == 0

    def run_show(self, cli, command):
        if not self.frr_ready(cli):
            return
        out = self.sw.sh('vtysh', '-c', command, timeout=10)
        text = (out.stdout + out.stderr).rstrip()
        if routeview.is_route_command(command):
            text = routeview.hide_mgmt_routes(text).rstrip()   # 管理用の eth0 の経路は見せない
        if text:
            print(text)

    def run_config(self, cli, contexts, command):
        """vtyshの設定モードで contexts に入ってから command を渡す。成功したら設定を保存用に写す。成功したか"""
        if not self.frr_ready(cli):
            return False
        args = ['vtysh', '-c', 'configure terminal']
        for c in contexts:
            args += ['-c', c]
        args += ['-c', command]
        out = self.sw.sh(*args, timeout=10)
        text = (out.stdout + out.stderr).strip()
        for _ in range(8):   # エージェント（RA・静的経路の反映）が同時に設定を書いていると、vtysh が「could not lock」で断る。少し待って、やり直す
            if 'could not lock' not in text:
                break
            time.sleep(0.5)
            out = self.sw.sh(*args, timeout=10)
            text = (out.stdout + out.stderr).strip()
        if text:
            print(text)
        self.store_frr(cli)
        return out.returncode == 0 and '%' not in text

    def store_frr(self, cli):
        """FRRの設定を、swcliの設定（frrキー）に写す。write memoryで startup.json に入り、FRRの起動のたびに書き戻される"""
        out = self.sw.sh('vtysh', '-c', 'show running-config', timeout=10)
        if out.returncode != 0:
            return
        lines = parse_frr_config(out.stdout)
        bases = {(dev, int(vrid)): ent.get('base') for dev, groups in cli.cfg().get('vrrp_tracks', {}).items() for vrid, ent in groups.items()}
        if bases:
            lines = normalize_priority_lines(lines, bases)

        def change(cfg):
            if lines:
                cfg['frr'] = lines
            else:
                cfg.pop('frr', None)

        cli.modify(change)

    # ---- エージェント（1秒ごと） ----
    def tick(self, cfg):
        routing = self.routing(cfg)
        routed = self.routed_ports(cfg)
        self.sync_routed_ports(cfg, routed)
        self.sync_addr6(cfg, routed)
        self.sync_forwarding(routing, routed, self.routing6(cfg))
        self.sync_frr(cfg, self.any_routing(cfg))
        self.sync_vrrp(cfg, routing)
        self.sync_vrrp_track(cfg, routing)
        self.sync_dhcp_helper(cfg)
        self.sync_acl(cfg)
        self.sync_acl6(cfg)
        self.sync_nat(cfg)
        self.sync_dhcp_server(cfg)
        self.sync_dhcp6_server(cfg)
        self.sync_dhcp6_relay(cfg)
        self.sync_ipsec(cfg)

    @staticmethod
    def ripng_devices(cfg):
        """RIPng を有効にしたインターフェース（FRR の router ripng の network <デバイス>）"""
        out = set()
        for stanza in split_stanzas(cfg.get('frr', [])):
            if stanza[0] == 'router ripng':
                out |= {x.split(None, 1)[1].strip() for x in stanza[1:] if x.strip().startswith('network ')}
        return out

    def l3_devices(self, cfg, routed):
        """IPv6 のアドレスを持てるデバイス：{デバイス名: その設定の辞書}"""
        out = {f'vlan{vid}': cfg.get('svi', {}).get(str(vid), {}) for vid in self.sw.svi_ids(cfg)}
        for name in routed:
            out[name] = cfg['interfaces'][name]
        for n, t in cfg.get('tunnels', {}).items():
            out[f'tunnel{n}'] = t
        return out

    def sync_addr6(self, cfg, routed):
        """SVI・ルーテッドポートの IPv6 アドレスを、設定にそろえる。自動のリンクローカル（MAC から作ったもの）は残す。
        IPv4 のアドレスは、swcli と sync_routed_ports が持つ（`-4` で触る）"""
        sw = self.sw
        for dev, holder in self.l3_devices(cfg, routed).items():
            if not os.path.exists(f'/sys/class/net/{dev}'):
                continue
            try:
                with open(f'/sys/class/net/{dev}/address') as f:
                    mac = f.read().strip()
            except OSError:
                continue
            want = set()
            for entry in holder.get('addr6', []):
                addr = resolve_addr6(entry, mac)
                if addr:
                    want.add(addr)
            have = set()
            try:
                for e in json.loads(sw.sh('ip', '-j', '-6', 'addr', 'show', 'dev', dev).stdout or '[]'):
                    for a in e.get('addr_info', []):
                        if a.get('dynamic'):
                            continue   # RA（SLAAC）で付いたもの
                        have.add(f'{a["local"]}/{a["prefixlen"]}')
            except (ValueError, KeyError, IndexError):
                continue
            mine = self.ll_added.setdefault(dev, set())
            for addr in sorted(have - want):
                # 自動のリンクローカルは消さない（ブリッジの MAC が変わっても、カーネルは作り直さない。無いと RA も ND も出せない）。
                # リンクローカルは、こちらが付けたものだけを消す
                if ipaddress.IPv6Address(addr.split('/')[0]) in LINK_LOCAL_NET and addr not in mine:
                    continue
                sw.sh('ip', '-6', 'addr', 'del', addr, 'dev', dev)
                mine.discard(addr)
            for addr in sorted(want - have):
                sw.sh('ip', '-6', 'addr', 'add', addr, 'dev', dev)
                if ipaddress.IPv6Address(addr.split('/')[0]) in LINK_LOCAL_NET:
                    mine.add(addr)
        # SVI・ルーテッドポートでなくなったデバイスの、設定したアドレスは、デバイスごと消えるので扱わない

    def sync_ra(self, cfg, running):
        """Cisco と同じく、ipv6 unicast-routing の間、グローバルアドレスのあるインターフェースは RA（ルーター広告）を出す。
        FRR の既定は出さない（suppress-ra）ので、`no ipv6 nd suppress-ra` を付ける。ipv6 nd ra suppress は、付けない"""
        want = set()
        if self.routing6(cfg):
            for dev, holder in self.l3_devices(cfg, self.routed_ports(cfg)).items():
                if holder.get('ra_suppress') or dev.startswith('tunnel'):
                    continue
                if any(not e.endswith(' link-local') for e in holder.get('addr6', [])):
                    want.add(dev)
        have = set()
        cur = None
        for line in running.splitlines():
            if not line.startswith(' '):
                m = re.fullmatch(r'interface (\S+)', line.strip())
                cur = m.group(1) if m else None
            elif cur and line.strip() == 'no ipv6 nd suppress-ra':
                have.add(cur)
        if have == want:
            return
        cmds = ['-c', 'configure terminal']
        for dev in sorted(have - want):
            cmds += ['-c', f'interface {dev}', '-c', 'ipv6 nd suppress-ra']
        for dev in sorted(want - have):
            cmds += ['-c', f'interface {dev}', '-c', 'no ipv6 nd suppress-ra']
        result = self.sw.sh('vtysh', *cmds, timeout=10)
        if result.returncode != 0:
            print(f'l3: RAの設定を入れられません: {(result.stderr or result.stdout).strip()}', flush=True)

    def sync_routed_ports(self, cfg, routed):
        sw = self.sw
        for name in routed:
            if not os.path.exists(f'/sys/class/net/{name}'):
                continue
            if os.path.exists(f'/sys/class/net/{name}/master'):
                sw.sh('ip', 'link', 'set', name, 'nomaster')
            want = cfg['interfaces'][name].get('address')
            have = [line.split()[3] for line in sw.sh('ip', '-4', '-o', 'addr', 'show', 'dev', name).stdout.splitlines() if len(line.split()) > 3]
            if have != ([want] if want else []):
                sw.sh('ip', '-4', 'addr', 'flush', 'dev', name)
                if want:
                    sw.sh('ip', 'addr', 'add', want, 'dev', name)
        # スイッチポートに戻したポートは、アドレスを消す（ブリッジへは sync_ports が入れ直す）
        for name in self.routed_prev - routed:
            if os.path.exists(f'/sys/class/net/{name}'):
                sw.sh('ip', '-4', 'addr', 'flush', 'dev', name)
        self.routed_prev = set(routed)

    @staticmethod
    def vrrp_instances(cfg):
        """FRRの設定にある VRRP のインスタンス {(デバイス, VRID): [仮想アドレス…]}。interface <dev> の下の `vrrp N …` から取る"""
        found = {}
        for stanza in split_stanzas(cfg.get('frr', [])):
            if not stanza[0].startswith('interface '):
                continue
            dev = stanza[0].split(None, 1)[1]
            for line in stanza[1:]:
                m = re.match(r'\s*vrrp (\d+)\b(?: ip (\d+\.\d+\.\d+\.\d+))?', line)
                if m:
                    ips = found.setdefault((dev, int(m.group(1))), [])
                    if m.group(2):
                        ips.append(m.group(2))
        return found

    @staticmethod
    def interface_address(cfg, dev):
        """SVI・ルーテッドポートの 'ip/プレフィックス'（仮想アドレスのプレフィックス長に使う）"""
        m = re.fullmatch(r'vlan(\d+)', dev)
        holder = cfg.get('svi', {}).get(m.group(1), {}) if m else cfg.get('interfaces', {}).get(dev, {})
        return holder.get('address')

    def sync_vrrp(self, cfg, routing):
        """FRRのvrrpdは、VRRPの仮想ルーター用のmacvlan（vrrp4-<ifindex>-<VRID>）を作ってくれない。
        設定に合わせてここで作り、要らなくなったものは消す（仮想アドレスはvrrpdがMasterの時だけ付ける）"""
        sw = self.sw
        want = {}
        if routing:
            for (dev, vrid), ips in self.vrrp_instances(cfg).items():
                try:
                    with open(f'/sys/class/net/{dev}/ifindex') as f:
                        want[f'vrrp4-{int(f.read())}-{vrid}'] = (dev, vrid, ips)
                except (OSError, ValueError):
                    continue  # まだデバイスが無い（SVIの作成待ち）
        have = [n for n in os.listdir('/sys/class/net') if re.fullmatch(r'vrrp4-\d+-\d+', n)]
        for name, (dev, vrid, ips) in want.items():
            if name not in have:
                sw.sh('ip', 'link', 'add', name, 'link', dev, 'addr', f'00:00:5e:00:01:{vrid:02x}', 'type', 'macvlan', 'mode', 'bridge')
            # 仮想アドレスはmacvlanに付けておく。Backupの間はvrrpdがmacvlanをprotodownにして無効にする
            base = self.interface_address(cfg, dev)
            prefix = base.split('/')[1] if base else '24'
            wanted = [f'{ip}/{prefix}' for ip in ips]
            current = [line.split()[3] for line in sw.sh('ip', '-4', '-o', 'addr', 'show', 'dev', name).stdout.splitlines() if len(line.split()) > 3]
            if sorted(current) != sorted(wanted):
                sw.sh('ip', '-4', 'addr', 'flush', 'dev', name)
                for addr in wanted:
                    sw.sh('ip', 'addr', 'add', addr, 'dev', name)
            if name not in have or not is_up(name):
                sw.sh('ip', 'link', 'set', name, 'up')
        for name in have:
            if name not in want:
                sw.sh('ip', 'link', 'del', name)

    def track_is_up(self, obj):
        if obj.get('type') == 'interface':
            try:
                with open(f'/sys/class/net/{obj["dev"]}/operstate') as f:
                    return f.read().strip() in ('up', 'unknown')
            except OSError:
                return False
        return bool(self.sw.sh('ip', '-4', 'route', 'show', 'exact', obj['net']).stdout.strip())

    def track_states(self, cfg):
        """{track番号(int): 上がっているか}"""
        return {int(tid): self.track_is_up(obj) for tid, obj in cfg.get('tracks', {}).items()}

    @staticmethod
    def track_priorities(cfg, states):
        """track中のVRRPインスタンスの、今あるべき優先度 {(デバイス, VRID): 値}。存在しない対象は上がっているものとみなす"""
        want = {}
        for dev, groups in cfg.get('vrrp_tracks', {}).items():
            for vrid, ent in groups.items():
                decs = {int(t): d for t, d in ent.get('tracks', {}).items()}
                down = {t for t in decs if not states.get(t, True)}
                want[(dev, int(vrid))] = effective_priority(ent.get('base') or DEFAULT_VRRP_PRIORITY, decs, down)
        return want

    def sync_vrrp_track(self, cfg, routing):
        """track中のVRRPの優先度を、対象の状態に合わせてFRRに入れる（1秒ごと）。保存する設定には、設定した値のまま残す"""
        if not routing or not cfg.get('vrrp_tracks') or not self.frr_running():
            return
        want = self.track_priorities(cfg, self.track_states(cfg))
        out = self.sw.sh('vtysh', '-c', 'show running-config', timeout=5)
        if out.returncode != 0:
            return
        live = live_vrrp_priorities(out.stdout)
        cmds = []
        for (dev, vrid), prio in sorted(want.items()):
            if (dev, vrid) in live and live[(dev, vrid)] != prio:
                cmds += ['-c', f'interface {dev}', '-c', f'vrrp {vrid} priority {prio}']
        if cmds:
            result = self.sw.sh('vtysh', '-c', 'configure terminal', *cmds, timeout=10)
            if result.returncode != 0:
                print(f'l3: VRRPの優先度を変えられません: {(result.stderr or result.stdout).strip()}', flush=True)

    @staticmethod
    def nat_iface_name(dev):
        m = re.fullmatch(r'vlan(\d+)', dev)
        return f'Vlan{m.group(1)}' if m else dev

    def nat_roles(self, cfg):
        """ip nat inside / outside を付けたデバイス。(inside, outside)"""
        inside, outside = set(), set()
        for vid, v in cfg.get('svi', {}).items():
            if v.get('nat'):
                (inside if v['nat'] == 'inside' else outside).add(f'vlan{vid}')
        for name in self.routed_ports(cfg):
            role = cfg['interfaces'][name].get('nat')
            if role:
                (inside if role == 'inside' else outside).add(name)
        return inside, outside

    def sync_nat(self, cfg):
        """NATをnftablesの表(ip fnl_nat)にし、外側に見せるアドレスにARPで答えられるよう lo に持たせる。設定が変わった時だけ作り直す"""
        inside, outside = self.nat_roles(cfg)
        n = cfg.get('nat', {})
        try:
            script = nat.compile_nft(n, cfg.get('acls', {}), inside, outside)
        except (nat.NatError, acl.AclError) as e:
            print(f'l3: NATを変換できません: {e}', flush=True)
            return
        if script != self.nat_state:
            self.sw.sh('nft', 'delete', 'table', 'ip', 'fnl_nat')
            if script:
                result = self._nft(script)
                if result is not None and result.returncode != 0:
                    print(f'l3: nftables(NAT): {result.stderr.strip()}', flush=True)
            self.nat_state = script
        wanted = nat.global_addresses(n) if script else set()
        for ip in sorted(wanted - self.nat_aliases):
            self.sw.sh('ip', 'addr', 'add', f'{ip}/32', 'dev', 'lo')
        for ip in sorted(self.nat_aliases - wanted):
            self.sw.sh('ip', 'addr', 'del', f'{ip}/32', 'dev', 'lo')
        self.nat_aliases = wanted

    def conntrack_text(self):
        """変換中の接続（コンテナには /proc/net/nf_conntrack が無いので、conntrack コマンドで読む）"""
        out = self.sw.sh('conntrack', '-L', '-o', 'extended', timeout=5)
        return out.stdout if out.returncode == 0 else ''

    def acl6_applications(self, cfg):
        apps = []
        for vid, v in cfg.get('svi', {}).items():
            for direction in ('in', 'out'):
                if v.get('acl6_' + direction):
                    apps.append((f'vlan{vid}', direction, v['acl6_' + direction]))
        for name in self.routed_ports(cfg):
            for direction in ('in', 'out'):
                if cfg['interfaces'][name].get('acl6_' + direction):
                    apps.append((name, direction, cfg['interfaces'][name]['acl6_' + direction]))
        return apps

    def sync_acl6(self, cfg):
        """IPv6 の ACL を、nftables の表（ip6 fnl_acl6）にする。IPv4 の ACL（sync_acl）と同じ作り"""
        try:
            script = acl.compile_nft6(cfg.get('acls6', {}), self.acl6_applications(cfg))
        except acl.AclError as e:
            print(f'l3: IPv6 の ACL を変換できません: {e}', flush=True)
            return
        if script == self.acl6_state:
            return
        self.sw.sh('nft', 'delete', 'table', 'ip6', 'fnl_acl6')
        if script:
            result = self._nft(script)
            if result is not None and result.returncode != 0:
                print(f'l3: nftables(IPv6 の ACL): {result.stderr.strip()}', flush=True)
        self.acl6_state = script

    def acl_applications(self, cfg):
        apps = []
        for vid, v in cfg.get('svi', {}).items():
            for direction in ('in', 'out'):
                if v.get('acl_' + direction):
                    apps.append((f'vlan{vid}', direction, v['acl_' + direction]))
        for name in self.routed_ports(cfg):
            for direction in ('in', 'out'):
                if cfg['interfaces'][name].get('acl_' + direction):
                    apps.append((name, direction, cfg['interfaces'][name]['acl_' + direction]))
        return apps

    def dhcp6_bindings(self, cfg):
        """ipv6 dhcp server を付けたインターフェース [(デバイス, プール名)]"""
        out = []
        for dev, holder in self.l3_devices(cfg, self.routed_ports(cfg)).items():
            if holder.get('dhcp6_server') and not dev.startswith('tunnel'):
                out.append((dev, holder['dhcp6_server']))
        return out

    def dhcp6_iface_prefixes(self, cfg):
        """ステートレスのプールのサブネットにする、インターフェースのプレフィックス {デバイス: 'X::/長さ'}（設定したグローバルアドレスから）"""
        out = {}
        for dev, holder in self.l3_devices(cfg, self.routed_ports(cfg)).items():
            for e in holder.get('addr6', []):
                if e.endswith(' link-local'):
                    continue
                try:
                    out[dev] = str(ipaddress.IPv6Network(e.split()[0], strict=False))
                except ValueError:
                    continue
                break
        return out

    def dhcp6_global_addrs(self, cfg):
        """ipv6 dhcp server を付けたインターフェースの、いま付いているグローバルな IPv6 アドレス {デバイス: [アドレス]}"""
        out = {}
        for dev, _ in self.dhcp6_bindings(cfg):
            try:
                for e in json.loads(self.sw.sh('ip', '-j', '-6', 'addr', 'show', 'dev', dev, 'scope', 'global').stdout or '[]'):
                    out.setdefault(dev, []).extend(a['local'] for a in e.get('addr_info', []) if not a.get('tentative'))
            except (ValueError, KeyError):
                pass
        return out

    def sync_dhcp6_server(self, cfg):
        """ipv6 dhcp pool を kea-dhcp6 にする。設定が変わった時か、止まっていた時（5 秒おき）だけ起動し直す"""
        sw = self.sw
        conf = dhcp.render_kea6(cfg.get('dhcp6', {}), self.dhcp6_bindings(cfg), self.dhcp6_iface_prefixes(cfg), KEA6_LEASES, self.dhcp6_global_addrs(cfg))
        running = sw.sh('pidof', 'kea-dhcp6').returncode == 0
        if conf == self.kea6_conf and (running or not conf or time.time() - self.kea6_started < 5):
            return
        sw.sh('pkill', '-x', 'kea-dhcp6')
        self.kea6_conf = conf
        if not conf:
            return
        self.kea6_started = time.time()
        try:
            os.makedirs('/run/kea', exist_ok=True)
            with open(KEA6_CONF, 'w') as f:
                f.write(conf)
            subprocess.Popen(['kea-dhcp6', '-c', KEA6_CONF], stdout=subprocess.DEVNULL, stderr=open('/run/fnl-kea6.log', 'a'),
                             stdin=subprocess.DEVNULL, start_new_session=True,
                             env=dict(os.environ, KEA_PIDFILE_DIR='/run/kea', KEA_LOCKFILE_DIR='/run/kea'))
        except OSError:
            print('l3: kea-dhcp6を起動できません', flush=True)

    def sync_dhcp6_relay(self, cfg):
        """ipv6 dhcp relay destination を、リレー（fnl-dhcp6-relay）にする。設定が変わった時か、止まっていた時だけ起動し直す"""
        sw = self.sw
        mapping = {}
        for dev, holder in self.l3_devices(cfg, self.routed_ports(cfg)).items():
            if holder.get('dhcp6_relay') and os.path.exists(f'/sys/class/net/{dev}'):
                mapping[dev] = list(holder['dhcp6_relay'])
        want = json.dumps(mapping, sort_keys=True) if mapping else ''
        running = sw.sh('pgrep', '-f', 'fnl-dhcp6-relay').returncode == 0
        if want == self.relay6_state and (running or not want):
            return
        sw.sh('pkill', '-f', 'fnl-dhcp6-relay')
        self.relay6_state = want
        if not want:
            return
        try:
            subprocess.Popen(['python3', '/usr/local/bin/fnl-dhcp6-relay', want], stdout=subprocess.DEVNULL, stderr=open('/run/fnl-dhcp6-relay.log', 'a'),
                             stdin=subprocess.DEVNULL, start_new_session=True)
        except OSError:
            print('l3: fnl-dhcp6-relayを起動できません', flush=True)

    def sync_dhcp_server(self, cfg):
        """ip dhcp pool を dnsmasq（DHCP だけ）にする。設定が変わった時か、止まっていた時だけ起動し直す"""
        sw = self.sw
        own = []
        for line in sw.sh('ip', '-4', '-o', 'addr', 'show').stdout.splitlines():
            w = line.split()
            if len(w) >= 4 and w[1] not in ('lo', 'eth0'):
                own.append(str(ipaddress.ip_interface(w[3]).ip))
        conf = dhcp.render_dnsmasq(cfg.get('dhcp', {}), own, DHCP_LEASES)
        running = sw.sh('pidof', 'dnsmasq').returncode == 0
        if conf == self.dnsmasq_conf and (running or not conf):
            return
        sw.sh('pkill', '-x', 'dnsmasq')
        self.dnsmasq_conf = conf
        if not conf:
            return
        try:
            with open(DHCP_CONF, 'w') as f:
                f.write(conf)
            if not os.path.exists(DHCP_LEASES):
                open(DHCP_LEASES, 'w').close()
            subprocess.Popen(['dnsmasq', f'--conf-file={DHCP_CONF}'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             stdin=subprocess.DEVNULL, start_new_session=True)
        except OSError:
            print('l3: dnsmasqを起動できません', flush=True)

    # ---- IPsec ----
    def addr_of(self, name):
        """アドレスならそのまま、デバイス名（vlan10・eth2 など。大文字小文字は問わない）ならそのアドレス。無ければ None"""
        if not name:
            return None
        if name[0].isdigit():
            return name
        out = self.sw.sh('ip', '-4', '-o', 'addr', 'show', 'dev', name.lower()).stdout.split()
        return out[3].split('/')[0] if len(out) >= 4 else None

    def addr6_of(self, name):
        """IPv6 のトンネルの送信元：アドレスならそのまま、デバイス名ならそのグローバルアドレス。無ければ None"""
        if not name:
            return None
        if ':' in name:
            return name
        try:
            for e in json.loads(self.sw.sh('ip', '-j', '-6', 'addr', 'show', 'dev', name.lower(), 'scope', 'global').stdout or '[]'):
                for a in e.get('addr_info', []):
                    if not a.get('tentative'):
                        return a['local']
        except (ValueError, KeyError):
            pass
        return None

    def dev_of(self, addr):
        for line in self.sw.sh('ip', '-4', '-o', 'addr', 'show').stdout.splitlines():
            w = line.split()
            if len(w) >= 4 and w[3].split('/')[0] == addr:
                return w[1]
        return 'lo'

    def ipsec_applied(self, cfg):
        """crypto map を付けたインターフェース（SVI・ルーテッドポート）：{map名: (デバイス, ローカルのアドレス)}"""
        out = {}
        devs = [(f'vlan{v}', cfg['svi'].get(str(v), {})) for v in self.sw.svi_ids(cfg)] + [(n, cfg['interfaces'][n]) for n in sorted(self.routed_ports(cfg))]
        for dev, holder in devs:
            name = holder.get('crypto_map')
            if name and (name not in out or not out[name][1]):
                out[name] = (dev, self.addr_of(dev))
        return out

    def swanctl_sas(self):
        out = self.sw.sh('swanctl', '--list-sas', timeout=10)
        return out.stdout if out.returncode == 0 else ''

    def sync_ipsec(self, cfg):
        """interface Tunnel のデバイス（GRE・VTI）とそのアドレス、crypto map・tunnel protection を swanctl.conf にして、charon に読ませる（設定が無い間は charon も動かさない）"""
        sw = self.sw
        tunnels = ipsec.tunnel_specs(self.tunnel_view(cfg), self.addr_of, self.addr6_of)
        made = ipsec.sync_tunnel_devices(sw.sh, self.tunnel_devs, tunnels, self.dev_of)
        for n, t in cfg.get('tunnels', {}).items():
            dev = f'tunnel{n}'
            if dev not in made:
                continue
            have = [x.split()[3] for x in sw.sh('ip', '-4', '-o', 'addr', 'show', 'dev', dev).stdout.splitlines() if len(x.split()) > 3]
            want = [t['address']] if t.get('address') else []
            if have != want:
                sw.sh('ip', 'addr', 'flush', 'dev', dev)
                for a in want:
                    sw.sh('ip', 'addr', 'add', a, 'dev', dev)
            sw.sh('ip', 'link', 'set', dev, 'down' if t.get('shutdown') else 'up')
        try:
            conf = ipsec.swanctl_conf(cfg.get('ipsec', {}), self.ipsec_applied(cfg), cfg.get('acls', {}), tunnels)
        except Exception as e:
            print(f'l3: IPsec: {e}', flush=True)
            conf = ''
        try:
            files = ipsec.credential_files(cfg.get('ipsec', {})) if conf else {}
        except Exception as e:
            print(f'l3: IPsec credentials: {e}', flush=True)
            files = {}
        self.charon.apply(conf, sw.sh, files)
        self.pki_server.apply(cfg.get('ipsec', {}))

    def sync_acl(self, cfg):
        """ACLをnftablesの表(ip fnl_acl)にする。設定が変わった時だけ作り直す。存在しないACLを指す ip access-group は無視（Ciscoと同じく全部通す）"""
        try:
            script = acl.compile_nft(cfg.get('acls', {}), self.acl_applications(cfg))
        except acl.AclError as e:
            print(f'l3: ACLを変換できません: {e}', flush=True)
            return
        if script == self.acl_state:
            return
        self.sw.sh('nft', 'delete', 'table', 'ip', 'fnl_acl')
        if script:
            result = self._nft(script)
            if result is not None and result.returncode != 0:
                print(f'l3: nftables(ACL): {result.stderr.strip()}', flush=True)
        self.acl_state = script

    def sync_dhcp_helper(self, cfg):
        """ip helper-address のあるSVI・ルーテッドポートで受けたDHCP要求を、サーバーへ中継する（dhcp-helper）。
        サーバーは全インターフェースのものをまとめる（インターフェースごとに変える使い方は今は無い）"""
        sw = self.sw
        servers, ifaces = set(), set()
        for vid in sw.svi_ids(cfg):
            hs = self.helpers_of(cfg, f'vlan{vid}')
            if hs and os.path.exists(f'/sys/class/net/vlan{vid}'):
                servers |= set(hs)
                ifaces.add(f'vlan{vid}')
        for name in self.routed_ports(cfg):
            hs = self.helpers_of(cfg, name)
            if hs and os.path.exists(f'/sys/class/net/{name}'):
                servers |= set(hs)
                ifaces.add(name)
        want = (tuple(sorted(servers)), tuple(sorted(ifaces)))
        running = sw.sh('pidof', 'dhcp-helper').returncode == 0
        if want == self.dhcp_state and (running or not servers):
            return
        sw.sh('pkill', '-x', 'dhcp-helper')
        self.dhcp_state = want
        if not servers:
            return
        args = ['dhcp-helper']
        for server in want[0]:
            args += ['-s', server]
        for iface in want[1]:
            args += ['-i', iface]
        # デーモンが出力の口を握ったままになるので、パイプで待たない（run_initと同じ事情）
        try:
            code = subprocess.run(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL, timeout=10, start_new_session=True).returncode
        except (OSError, subprocess.TimeoutExpired):
            code = 124
        if code != 0:
            print('l3: dhcp-helperを起動できません', flush=True)

    def sync_forwarding(self, routing, routed, routing6=False):
        """no ip routing の間は、SVI・ルーテッドポートから入るパケットの転送を止める（コンテナの ip_forward は
        コンテナからは切り替えられないので、nftablesで止める）。ブリッジの中のL2転送には触れない"""
        state = (routing, tuple(sorted(routed)), routing6)
        if state == self.forward_state:
            return
        sw = self.sw
        sw.sh('nft', 'delete', 'table', 'inet', NFT_TABLE)
        if not routing or not routing6:
            rules = []
            for family, on in (('ipv4', routing), ('ipv6', routing6)):
                if on:
                    continue
                rules.append(f'meta nfproto {family} iifname "vlan*" drop')
                if routed:
                    rules.append(f'meta nfproto {family} iifname {{ ' + ', '.join(f'"{n}"' for n in sorted(routed)) + ' } drop')
            body = '\n'.join(f'    {r}' for r in rules)
            script = (
                f'table inet {NFT_TABLE} {{\n  chain forward {{\n    type filter hook forward priority -10; policy accept;\n{body}\n  }}\n}}\n'
            )
            result = self._nft(script)
            if result is not None and result.returncode != 0:
                print(f'l3: nftables: {result.stderr.strip()}', flush=True)
        self.forward_state = state

    @staticmethod
    def _nft(script):
        try:
            return subprocess.run(['nft', '-f', '-'], input=script, capture_output=True, text=True, timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            return None

    @staticmethod
    def run_init(action):
        """frrinit.sh を動かす。起動したデーモンが出力の口を握ったままになるので、出力はファイルに逃がして待たない
        （パイプで受けると、デーモンが閉じるまで30秒ほど固まる）"""
        try:
            with open(FRR_LOG, 'a') as log:
                return subprocess.run([FRR_INIT, action], stdout=log, stderr=log, stdin=subprocess.DEVNULL, timeout=30, start_new_session=True).returncode
        except (OSError, subprocess.TimeoutExpired):
            return 124

    def frr_running(self):
        return self.sw.sh('pidof', 'zebra').returncode == 0

    def start_frr(self, cfg):
        sw = self.sw
        self.frr_started = time.time()
        # デーモンの一覧は既定のまま（zebra・staticdは常に起動）。設定ファイルは起動のたびに作り直す
        # track中のVRRPは、下げた後の優先度で始める（起動の直後に付け替えると、まれにvrrpdが広告を受け取れなくなる：実測）
        lines = cfg.get('frr', [])
        if cfg.get('vrrp_tracks'):
            lines = normalize_priority_lines(lines, self.track_priorities(cfg, self.track_states(cfg)))
        with open(FRR_CONF, 'w') as f:
            f.write(render_frr_conf(cfg.get('hostname', 'switch'), lines))
        if not os.path.exists(FRR_VTYSH_CONF):
            open(FRR_VTYSH_CONF, 'w').close()
        sw.sh('chown', 'frr:frr', FRR_CONF)
        sw.sh('chown', 'frr:frrvty', FRR_VTYSH_CONF)
        sw.sh('chmod', '640', FRR_CONF)
        if self.run_init('start') != 0:
            print(f'l3: FRRを起動できません（{FRR_LOG}）', flush=True)
        self.last_route_check = 0.0

    def stop_frr(self):
        sw = self.sw
        self.run_init('stop')
        # zebraが入れた経路はカーネルに残る。FRRが入れた経路（static=196、zebra=11）を消す
        for proto in ('196', '11'):
            sw.sh('ip', 'route', 'flush', 'proto', proto)
            sw.sh('ip', '-6', 'route', 'flush', 'proto', proto)

    def sync_frr(self, cfg, routing):
        running = self.frr_running()
        if not routing:
            if running:
                self.stop_frr()
            return
        if not running:
            # 起動に失敗し続けても、毎秒やり直さない（権限が足りない等）。やり直す前に、残ったwatchfrrを止める
            if time.time() - self.frr_started >= FRR_RETRY_SEC:
                if self.frr_started:
                    self.run_init('stop')
                self.start_frr(cfg)
            return
        if time.time() - self.last_route_check < ROUTE_CHECK_SEC:
            return
        self.last_route_check = time.time()
        self.sync_routes(cfg)

    def sync_frr_acls(self, cfg, running):
        """標準ACLを、FRRの access-list にも入れる（route-map の match ip address N や distribute-list で使うため）。
        FRRの設定（frrキー）には写さない。ここが持ち主"""
        want = set()
        for name, rows in acl.frr_access_list_lines(cfg.get('acls', {})).items():
            for seq, action, target in rows:
                want.add((name, seq, action, target))
        have = set()
        for line in running.splitlines():
            m = re.fullmatch(r'access-list (\S+) seq (\d+) (permit|deny) (\S+)', line.strip())
            if m:
                have.add((m.group(1), int(m.group(2)), m.group(3), m.group(4)))
        if have == want:
            return
        cmds = ['-c', 'configure terminal']
        for name, seq, action, target in sorted(have - want):
            cmds += ['-c', f'no access-list {name} seq {seq} {action} {target}']
        for name, seq, action, target in sorted(want - have):
            cmds += ['-c', f'access-list {name} seq {seq} {action} {target}']
        result = self.sw.sh('vtysh', *cmds, timeout=10)
        if result.returncode != 0:
            print(f'l3: FRRのaccess-listを入れられません: {(result.stderr or result.stdout).strip()}', flush=True)

    def sync_routes6(self, cfg, running):
        """FRRの IPv6 の静的経路を、設定（routes6）にそろえる"""
        have = set()
        for line in running.splitlines():
            m = re.fullmatch(r'ipv6 route (\S+) (\S+)((?: \S+)*)', line.strip())
            if m:
                rest = m.group(3).split()
                dev = next((x for x in rest if not x.isdigit()), None)
                ad = next((int(x) for x in rest if x.isdigit()), None)
                have.add((m.group(1), m.group(2), dev, ad))
        want = {(r['net'], r['nh'], r.get('if'), r.get('ad') or None) for r in self.routes6(cfg)}
        if have == want:
            return
        fmt = lambda t: f'{t[0]} {t[1]}' + (f' {t[2]}' if t[2] else '') + (f' {t[3]}' if t[3] else '')
        cmds = ['-c', 'configure terminal']
        for t in sorted(have - want, key=str):
            cmds += ['-c', f'no ipv6 route {fmt(t)}']
        for t in sorted(want - have, key=str):
            cmds += ['-c', f'ipv6 route {fmt(t)}']
        result = self.sw.sh('vtysh', *cmds, timeout=10)
        if result.returncode != 0:
            print(f'l3: IPv6 の静的経路を入れられません: {result.stderr.strip() or result.stdout.strip()}', flush=True)

    def sync_routes(self, cfg):
        """FRRの静的経路を、設定（routes）にそろえる（FRRが再起動して経路を失っていても戻る）"""
        sw = self.sw
        out = sw.sh('vtysh', '-c', 'show running-config', timeout=5)
        if out.returncode != 0:
            return
        have = set()
        for line in out.stdout.splitlines():
            m = re.fullmatch(r'ip route (\S+) (\S+)', line.strip())
            if m:
                have.add((m.group(1), m.group(2)))
        self.sync_frr_acls(cfg, out.stdout)
        self.sync_routes6(cfg, out.stdout)
        self.sync_ra(cfg, out.stdout)
        want = {(r['net'], r['nh']) for r in self.routes(cfg)}
        if have == want:
            return
        cmds = ['-c', 'configure terminal']
        for net, nh in sorted(have - want):
            cmds += ['-c', f'no ip route {net} {nh}']
        for net, nh in sorted(want - have):
            cmds += ['-c', f'ip route {net} {nh}']
        result = sw.sh('vtysh', *cmds, timeout=10)
        if result.returncode != 0:
            print(f'l3: 静的経路を入れられません: {result.stderr.strip() or result.stdout.strip()}', flush=True)
