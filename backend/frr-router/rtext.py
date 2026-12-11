"""ルーターに、FRR に無い IOS 風の機能（NAT・DHCP サーバー）を足す部分（2026-12-08〜）

vtysh の前に置く包み（fnl-vtysh）と、設定を反映するエージェント（fnl-rt-agent）が使う。コンテナの外でもテストできる。

  ・設定（下の default_cfg）は /run/fnl-rt/running.json に置く。無ければ /etc/frr/frr.conf から取り出す（起動のたびに作り直す）
  ・frr.conf には、FRR の設定と同じ場所に書く（interface の中の ip nat inside、最後に ip nat … / ip dhcp …）。
    FRR が読み込む時（vtysh -b）は、包みがこの行を抜いてから渡す。write memory（watchfrr が vtysh -w を呼ぶ）の後に、包みが書き足す
  ・NAT の list が使う ACL は、FRR の access-list（show running-config）から読む

NAT・DHCP の解釈と変換は、L3 スイッチと共通（backend/l2switch/nat.py・dhcp.py）。
"""
import fcntl
import json
import os
import re

import acl
import dhcp
import ipsec
import nat
import routeview

RUN_DIR = os.environ.get('FNL_RT_RUN', '/run/fnl-rt')
RUNNING = os.path.join(RUN_DIR, 'running.json')
FRR_CONF = os.environ.get('FNL_RT_FRR_CONF', '/etc/frr/frr.conf')
LEASES = os.path.join(RUN_DIR, 'dnsmasq.leases')
KEA6_LEASES = os.environ.get('FNL_RT_KEA6_LEASES', '/var/lib/kea/fnl-dhcp6.leases')


def default_cfg():
    return {'interfaces': {}, 'nat': {}, 'dhcp': {}, 'ipsec': {}, 'acls6': {}, 'dhcp6': {}}


# ---- frr.conf / show running-config の行 ----

def split_config(text):
    """FRR の設定の文から、こちらの行を抜く。(残りの文, cfg)"""
    cfg = default_cfg()
    out = []
    lines = text.splitlines()
    iface = None
    pool = None
    blk6 = None   # ('acl6'|'dhcp6', 名前)：ipv6 access-list・ipv6 dhcp pool の中
    reader = ipsec.ConfigReader(cfg['ipsec'])
    for line in lines:
        s = line.rstrip()
        if reader.in_block:
            if s.startswith(' ') and s.strip():
                reader.feed(s)
                continue
            reader.end()
        if blk6 is not None:
            if s.startswith(' ') and s.strip():
                words = s.split()
                try:
                    if blk6[0] == 'acl6':
                        text_, seq = acl.entry_text6(words[:-2] if len(words) > 2 and words[-2] == 'sequence' else words)
                        seq = int(words[-1]) if len(words) > 2 and words[-2] == 'sequence' and words[-1].isdigit() else seq
                        ents = cfg['acls6'][blk6[1]]['entries']
                        ents.append({'seq': seq or (max((e['seq'] for e in ents), default=0) // acl.SEQ_STEP + 1) * acl.SEQ_STEP, 'text': text_})
                    elif words[0] in dhcp.POOL6_COMMANDS:
                        dhcp.apply_pool6_command(cfg['dhcp6']['pools'][blk6[1]], words[0], words[1:])
                except (acl.AclError, dhcp.DhcpError):
                    pass
                continue
            blk6 = None
        if pool is not None:
            if s.startswith(' ') and s.strip():
                words = s.split()
                if words[0] in dhcp.POOL_COMMANDS:
                    try:
                        dhcp.apply_pool_command(cfg['dhcp']['pools'][pool], words[0], words[1:])
                    except dhcp.DhcpError:
                        pass
                continue
            pool = None
        m = re.match(r'^interface (\S+)', s)
        if m:
            iface = m.group(1)
            out.append(line)
            continue
        if iface is not None:
            if s in ('exit', '!') or (s and not s.startswith(' ')):
                iface = None
            else:
                m = re.match(r'^ ip nat (inside|outside)$', s)
                if m:
                    cfg['interfaces'].setdefault(iface, {})['nat'] = m.group(1)
                    continue
                m = re.match(r'^ tunnel (\S.*)$', s)
                if m:
                    t = cfg['interfaces'].setdefault(iface, {}).setdefault('tunnel', {})
                    try:
                        ipsec.tunnel_set(t, m.group(1).split())
                    except ipsec.IpsecError:
                        pass
                    continue
                m = re.match(r'^ crypto map (\S+)$', s)
                if m:
                    cfg['interfaces'].setdefault(iface, {})['crypto_map'] = m.group(1)
                    continue
                m = re.match(r'^ ipv6 traffic-filter (\S+) (in|out)$', s)
                if m:
                    cfg['interfaces'].setdefault(iface, {})['acl6_' + m.group(2)] = m.group(1)
                    continue
                m = re.match(r'^ ipv6 dhcp server (\S+)$', s)
                if m:
                    cfg['interfaces'].setdefault(iface, {})['dhcp6_server'] = m.group(1)
                    continue
                m = re.match(r'^ ipv6 dhcp relay destination (\S+?)(?: (\S+))?$', s)
                if m:
                    cfg['interfaces'].setdefault(iface, {}).setdefault('dhcp6_relay', []).append(m.group(1) + (f'%{m.group(2)}' if m.group(2) else ''))
                    continue
                out.append(line)
                continue
        words = s.split()
        m = re.match(r'^ipv6 access-list (\S+)$', s)
        if m:
            blk6 = ('acl6', m.group(1))
            cfg['acls6'].setdefault(m.group(1), {'entries': []})
            continue
        m = re.match(r'^ipv6 dhcp pool (\S+)$', s)
        if m:
            blk6 = ('dhcp6', m.group(1))
            cfg['dhcp6'].setdefault('pools', {}).setdefault(m.group(1), {})
            continue
        if s.startswith('ipv6 local pool '):
            try:
                cfg['dhcp6'].setdefault('local_pools', {})[words[3]] = dhcp.parse_local_pool(words[4:])
            except (dhcp.DhcpError, IndexError):
                pass
            continue
        if s.startswith('ip nat pool '):
            try:
                name, p = nat.parse_pool(words[3:])
                cfg['nat'].setdefault('pools', {})[name] = p
            except nat.NatError:
                pass
            continue
        if s.startswith('ip nat inside source '):
            try:
                rule = nat.parse_source(words[4:], resolve_iface)
                rules = cfg['nat'].setdefault('rules', [])
                rules[:] = [r for r in rules if nat.rule_key(r) != nat.rule_key(rule)] + [rule]
            except nat.NatError:
                pass
            continue
        if s.startswith('ip dhcp excluded-address '):
            try:
                cfg['dhcp'].setdefault('excluded', []).append(dhcp.parse_excluded(words[3:]))
            except dhcp.DhcpError:
                pass
            continue
        m = re.match(r'^ip dhcp pool (\S+)$', s)
        if m:
            pool = m.group(1)
            cfg['dhcp'].setdefault('pools', {}).setdefault(pool, {})
            continue
        if reader.feed(s):
            continue
        out.append(line)
    # こちらの行を抜いた跡に残る、続きの「!」をまとめる
    tidy = []
    for line in out:
        if line.strip() == '!' and tidy and tidy[-1].strip() == '!':
            continue
        tidy.append(line)
    return '\n'.join(tidy) + ('\n' if text.endswith('\n') else ''), cfg


def acl6_lines(acls6):
    out = []
    for name in sorted(acls6):
        out.append(f'ipv6 access-list {name}')
        out += [f' {e["text"]} sequence {e["seq"]}' for e in sorted(acls6[name]['entries'], key=lambda e: e['seq'])]
        out.append('!')
    return out


def global_lines(cfg):
    return (dhcp.config_lines(cfg.get('dhcp', {})) + dhcp.config_lines6(cfg.get('dhcp6', {})) + acl6_lines(cfg.get('acls6', {}))
            + nat.config_lines(cfg.get('nat', {})) + ipsec.config_lines(cfg.get('ipsec', {})))


def merge_config(text, cfg):
    """FRR の設定の文（show running-config か frr.conf）に、こちらの行を足す"""
    text, _ = split_config(text)   # 古いこちらの行が残っていれば、先に抜く
    lines = text.splitlines()
    want = {n: iface_lines(v) for n, v in cfg.get('interfaces', {}).items() if iface_lines(v)}
    out = []
    iface = None
    last_iface_end = None
    for line in lines:
        m = re.match(r'^interface (\S+)', line)
        if m:
            iface = m.group(1)
            out.append(line)
            continue
        if iface is not None and (line in ('exit', '!') or (line and not line.startswith(' '))):
            if iface in want:
                out += want.pop(iface)
            iface = None
            out.append(line)
            if line == 'exit':
                last_iface_end = len(out)
            continue
        out.append(line)
    if iface is not None and iface in want:
        out += want.pop(iface)
        out.append('exit')
        last_iface_end = len(out)
    new_blocks = []
    for name in sorted(want, key=iface_sort_key):
        new_blocks += [f'interface {name}'] + want[name] + ['exit', '!']
    glob = global_lines(cfg)
    if last_iface_end is None:
        glob, new_blocks = new_blocks + glob, []
    # 後ろから差し込む（グローバルな行は最後の end の前、新しい interface は最後の interface の後）
    end_at = len(out) - (1 if out and out[-1] == 'end' else 0)
    if glob:
        out[end_at:end_at] = (['!'] if end_at > 0 and out[end_at - 1] != '!' else []) + glob
    if new_blocks:
        pos = last_iface_end + (1 if last_iface_end < len(out) and out[last_iface_end] == '!' else 0)
        out[pos:pos] = (['!'] if out[pos - 1] != '!' else []) + new_blocks
    return '\n'.join(out) + '\n'


def iface_lines(v):
    """interface の中に、こちらが足す行"""
    out = []
    if v.get('nat'):
        out.append(f' ip nat {v["nat"]}')
    if v.get('crypto_map'):
        out.append(f' crypto map {v["crypto_map"]}')
    for d in ('in', 'out'):
        if v.get('acl6_' + d):
            out.append(f' ipv6 traffic-filter {v["acl6_" + d]} {d}')
    for dest in v.get('dhcp6_relay', []):
        out.append(f' ipv6 dhcp relay destination {dest.replace("%", " ")}')
    if v.get('dhcp6_server'):
        out.append(f' ipv6 dhcp server {v["dhcp6_server"]}')
    out += ipsec.tunnel_lines(v.get('tunnel', {}))
    return out


def iface_sort_key(name):
    return [int(x) if x.isdigit() else x for x in re.split(r'(\d+)', name)]


# Ethernet の省略形（e1・et1・eth1・ethernet1）だけを eth に直す。gi・fa・ge のような
# 別のインターフェースの種類は、このルーターには無いので受け付けない（2026-12-11）
IFACE_ALIAS = re.compile(r'(?:e|et|eth|ethernet)\s*(\d+)((?:\.\d+)?)', re.I)
TUNNEL_NAME = re.compile(r'(?:tunnel|tun)\s*\d+', re.I)


def split_interface_line(line):
    """`interface X`・`int X`・`no interface X` を (前置き, X) に分ける。interface コマンドでなければ None"""
    m = re.match(r'^(\s*(?:no\s+)?int\w*\s+)(\S.*?)\s*$', line, re.I)
    if not m or not m.group(1).strip().lower().replace('no', '', 1).strip().startswith('int'):
        return None
    return m.group(1), m.group(2)


def resolve_iface_name(name, exists):
    """interface に使える正規化名を返す。使えない名前なら None。
    受け付けるもの：実在するデバイス（eth0・eth1 …）、その VLAN サブインターフェース（ethN.M、親の eth が実在）、
    Cisco 風の別名（e1・gi0/1・fa1 … → ethN。対応する eth が実在するときだけ）、Tunnel（tunnelN／tun N。デバイスは後から作るので名前の形だけで許す）。
    exists(名前)：その名前のデバイスが /sys/class/net にあるか"""
    if exists(name):
        return name   # eth0・eth1・eth1.10 など、すでにあるもの
    if TUNNEL_NAME.fullmatch(name):
        return name   # tunnel は作る前はまだ無いので、名前の形だけで許す（名前は変えずに通す）
    s = re.fullmatch(r'(eth\d+)\.\d+', name)
    if s and exists(s.group(1)):
        return name   # eth のサブインターフェース（親の eth が実在）
    a = IFACE_ALIAS.fullmatch(name)
    if a and int(a.group(1)) >= 1:
        cand = f'eth{int(a.group(1))}{a.group(2)}'
        if exists(cand.split('.')[0]):
            return cand   # Cisco 風の別名 → ethN[.M]
    return None


def alias_interface_line(line, exists):
    """`interface e1`・`int Ethernet 1`・`interface gi0/1` のように、Linux の名前（eth1）ではない書き方を、eth1 に直した行にする。
    直す必要が無ければ None（無効な名前を弾くのは interface_reject の役目）"""
    got = split_interface_line(line)
    if not got:
        return None
    prefix, name = got
    canon = resolve_iface_name(name, exists)
    if canon is None or canon == name:
        return None
    return prefix + canon


def interface_reject(line, exists):
    """interface コマンドで、実在しない名前（t1・s1・ppp0 など）なら、エラー文を返す。
    使える名前（eth・そのサブインターフェース・Cisco 風の別名・tunnel）や、interface 以外の行なら None。
    FRR は無い名前の interface も黙って作ってしまうので、その前にここで弾く"""
    got = split_interface_line(line)
    if not got:
        return None
    name = got[1]
    if resolve_iface_name(name, exists) is None:
        return f'% No such interface: {name}'
    return None


def mask_to_prefix(mask):
    """255.255.255.0 → 24。連続していないマスクや、マスクでない文字列なら None"""
    import ipaddress
    try:
        return ipaddress.ip_network(f'0.0.0.0/{mask}').prefixlen
    except ValueError:
        return None


def ospf_mask_to_prefix(m):
    """OSPF の network のマスク部を /プレフィックス長 にする。Cisco 正式のワイルドカード（0.0.0.255）を
    優先し、だめなら親切のためサブネットマスク（255.255.255.0）としても受ける。どちらでもなければ None"""
    try:
        inv = '.'.join(str(255 - int(x)) for x in m.split('.'))
    except ValueError:
        inv = None
    if inv is not None:
        p = mask_to_prefix(inv)
        if p is not None:
            return p
    return mask_to_prefix(m)


def alias_line(line, exists):
    """FRR には無い、Cisco の書き方を、FRR の書き方に直した行にする（直す必要が無ければ None）：
    interface e1 → interface eth1、show ip interface brief → show interface brief、
    router ospf 1 → router ospf（FRR はインスタンス番号を別扱いにするので落とす）、
    ip address 192.168.1.254 255.255.255.0 → ip address 192.168.1.254/24"""
    m = re.match(r'^(\s*)sh(?:o(?:w)?)?\s+ip\s+int(?:e(?:r(?:f(?:a(?:c(?:e)?)?)?)?)?)?\s+br(?:i(?:e(?:f)?)?)?\s*$', line, re.I)
    if m:
        return f'{m.group(1)}show interface brief'
    # router ospf 1 → router ospf（Cisco のプロセス番号は、FRR では ospfd をインスタンスモードで起動した時だけ使える。
    # このルーターは普通のモードなので、番号を落とす。vrf などの後ろの語は残す）。ospf6 には番号が付かないので当たらない
    m = re.match(r'^(\s*(?:no\s+)?)router\s+ospf\s+\d+\b(.*)$', line, re.I)
    if m:
        rest = m.group(2).rstrip()
        return f'{m.group(1)}router ospf' + rest
    # ip address A.B.C.D M.M.M.M → ip address A.B.C.D/プレフィックス（FRR はマスク形式を受け付けない）
    m = re.match(r'^(\s*)(no\s+)?ip\s+add(?:r(?:e(?:s(?:s)?)?)?)?\s+(\d+\.\d+\.\d+\.\d+)\s+(\d+\.\d+\.\d+\.\d+)\b(.*)$', line, re.I)
    if m:
        prefix = mask_to_prefix(m.group(4))
        if prefix is not None:
            return f'{m.group(1)}{m.group(2) or ""}ip address {m.group(3)}/{prefix}' + m.group(5).rstrip()
    # network A.B.C.D <ワイルドカード|サブネットマスク> area N → network A.B.C.D/プレフィックス area N
    # （FRR の ospfd は /長さ 形しか受けない。Cisco 風のワイルドカードもサブネットマスクも通す。area があるので OSPF の network と分かる）
    m = re.match(r'^(\s*(?:no\s+)?)network\s+(\d+\.\d+\.\d+\.\d+)\s+(\d+\.\d+\.\d+\.\d+)\s+area\s+(\S+)\s*$', line, re.I)
    if m:
        prefix = ospf_mask_to_prefix(m.group(3))
        if prefix is not None:
            return f'{m.group(1)}network {m.group(2)}/{prefix} area {m.group(4)}'
    return alias_interface_line(line, exists)


def resolve_iface(tokens):
    """ip nat inside source list … interface IF の IF（ルーターは Linux の名前そのまま）"""
    if tokens and re.fullmatch(r'[A-Za-z][\w.-]{0,14}', tokens[0]):
        return tokens[0], 1
    return None


def acls_from_frr(text):
    """FRR の show running-config の access-list から、acl.py の形の ACL（NAT の list が使う）を作る"""
    acls = {}
    for line in text.splitlines():
        m = re.match(r'^access-list (\S+) seq (\d+) (permit|deny) (.+)$', line.strip())
        if not m:
            continue
        name, seq, action, rest = m.group(1), int(m.group(2)), m.group(3), m.group(4).split()
        kind = acl.acl_kind_of_number(name) or 'standard'
        if kind == 'standard':
            rest = [w for w in rest if w != 'exact-match']
            if len(rest) == 1 and '/' in rest[0]:
                try:
                    import ipaddress
                    net = ipaddress.ip_network(rest[0], strict=False)
                    rest = [str(net.network_address), str(net.hostmask)]
                except ValueError:
                    continue
        text_ = ' '.join([action] + rest)
        try:
            entry = acl.entry_text(kind, text_.split())
        except acl.AclError:
            continue
        acls.setdefault(name, {'type': kind, 'entries': []})['entries'].append({'seq': seq, 'text': entry})
    return acls


# ---- 設定の読み書き（/run/fnl-rt/running.json）----

def load():
    try:
        with open(RUNNING) as f:
            cfg = json.load(f)
        for k, v in default_cfg().items():
            cfg.setdefault(k, v)
        return cfg
    except (OSError, ValueError):
        pass
    try:
        with open(FRR_CONF) as f:
            _, cfg = split_config(f.read())
    except OSError:
        cfg = default_cfg()
    save(cfg)
    return cfg


def save(cfg):
    os.makedirs(RUN_DIR, exist_ok=True)
    tmp = RUNNING + f'.{os.getpid()}.tmp'
    with open(tmp, 'w') as f:
        json.dump(cfg, f, indent=1, sort_keys=True)
    os.replace(tmp, RUNNING)


def modify(func):
    """設定を読み、func(cfg) で変えて、保存する（同時に書かれても壊れないよう、ロックする）"""
    os.makedirs(RUN_DIR, exist_ok=True)
    with open(os.path.join(RUN_DIR, 'lock'), 'w') as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        cfg = load()
        result = func(cfg)
        save(cfg)
        return result


# ---- コマンド ----
# 状況（ctx）：{'mode': 'exec'|'config'|'config-if'|'dhcp'|その他のvtyshのモード, 'iface': 名前, 'pool': 名前}

# 本物の vtysh に無いモード（プロンプトの名前）。Cisco と同じ名前
OWN_PROMPT = {'dhcp': 'dhcp-config', 'acl6': 'config-ipv6-acl', 'dhcp6': 'config-dhcpv6', 'isakmp': 'config-isakmp', 'transform': 'cfg-crypto-trans', 'cmap': 'config-crypto-map', 'ipprofile': 'ipsec-profile'}
OWN_PROMPT.update({k: b['prompt'] for k, b in ipsec.BLOCKS.items()})
BLOCK_BY_ENTER = {tuple(b['enter']): k for k, b in ipsec.BLOCKS.items() if b['enter']}

KEYWORD_MIN = {'nat': 2, 'dhcp': 2, 'ipv6': 4}   # ip n… は FRR の ip nht などと紛れるので、2文字から

HELP = {
    'nat': 'NAT configuration commands', 'dhcp': 'Configure DHCP server and relay parameters',
    'pool': 'Define pool of addresses', 'inside': 'Inside address translation', 'outside': 'Outside address translation',
    'source': 'Source address translation', 'excluded-address': 'Prevent DHCP from assigning certain addresses',
    'translations': 'Translation entries', 'statistics': 'Translation statistics', 'translation': 'Clear dynamic translation',
    'binding': 'DHCP address bindings', 'running-config': 'Current operating configuration',
    'exit': 'Exit from DHCP pool configuration mode', 'end': 'End configuration mode',
    'no': 'Negate a command or set its defaults', 'show': 'Show running system information', 'clear': 'Reset functions',
    'ip': 'IP information', 'crypto': 'Encryption module', 'isakmp': 'IPsec ISAKMP', 'ipsec': 'Configure IPsec policy', 'map': 'Enter a crypto map',
    'policy': 'Set policy for an ISAKMP protection suite', 'key': 'Set pre-shared key for remote peer', 'transform-set': 'Define transform and settings',
    'profile': 'Set policy for an ISAKMP protection suite', 'tunnel': 'protocol-over-protocol tunneling',
    'destination': 'destination of tunnel', 'protection': 'Tunnel protection', 'sa': 'Security association', 'mode': 'encapsulation mode (transport/tunnel)',
}
HELP.update(ipsec.MAP_HELP)
HELP.update({'ikev2': 'IKEv2 configuration', 'proposal': 'IKEv2 proposal', 'keyring': 'IKEv2 keyring', 'peer': 'Specify a peer', 'address': 'Specify an IP address',
             'pre-shared-key': 'Specify the pre-shared key', 'integrity': 'Integrity hash algorithm', 'authentication': 'Authentication method',
             'identity': 'Identity', 'match': 'Match values', 'aggressive-mode': 'Aggressive mode settings', 'password': 'Password', 'ikev2-profile': 'Specify the IKEv2 profile'})
HELP.update({'ipv6': 'IPv6 configuration commands', 'access-list': 'Configure an IPv6 access list', 'traffic-filter': 'Filter IPv6 traffic',
             'local': 'IPv6 local pool', 'server': 'Enable DHCPv6 server on this interface', 'relay': 'Relay DHCPv6 requests to a server',
             'prefix-delegation': 'IPv6 prefix delegation', 'permit': 'Specify packets to forward', 'deny': 'Specify packets to reject'})
HELP['transform-set'] = 'Define transform and settings'
HELP['policy'] = 'Set policy for an ISAKMP protection suite'
HELP['profile'] = 'Show IPSEC profiles / define an IPsec profile'
HELP['mode'] = 'encapsulation mode (transport/tunnel) / tunnel encapsulation mode'
HELP['source'] = 'source of tunnel packets / source of packets'
HELP.update({'pki': 'Public Key components', 'trustpoint': 'Define a trustpoint (CA and certificate)', 'authenticate': 'Get the CA certificate',
             'enroll': 'Request a certificate from the CA', 'generate': 'Generate new keys', 'zeroize': 'Remove keys', 'rsa': 'Generate RSA keys',
             'label': 'Name of the key pair', 'modulus': 'Key size in bits', 'trustpoints': 'Trustpoints', 'certificates': 'Certificates',
             'mypubkey': 'Show the public part of my keys', 'enrollment': 'Enrollment parameters', 'url': 'URL of the CA (http://A.B.C.D)',
             'subject-name': 'Subject name of the certificate', 'rsakeypair': 'RSA key pair to use', 'revocation-check': 'Revocation checking',
             'issuer-name': 'CA issuer name', 'grant': 'Grant requests', 'auto': 'Grant every request', 'lifetime': 'Lifetime', 'certificate': 'Certificates',
             'shutdown': 'Shut down the CA server', 'server': 'Certificate server', 'rsa-sig': 'Rivest-Shamir-Adleman Signature'})
for _k, (_h, _a) in ipsec.POLICY_WORDS.items():
    HELP[_k] = _h
for _k, (_h, _a) in dhcp.POOL_COMMANDS.items():
    HELP[_k] = _h


def _entries():
    E = []
    for m in ('exec', 'config'):     # config からは do で
        E += [((m,), ['show', 'ip', 'nat', 'translations'], 'show_nat'),
              ((m,), ['show', 'ip', 'nat', 'statistics'], 'show_nat_stats'),
              ((m,), ['clear', 'ip', 'nat', 'translation'], 'clear_nat'),
              ((m,), ['show', 'ip', 'dhcp', 'binding'], 'show_binding'),
              ((m,), ['show', 'ip', 'dhcp', 'pool'], 'show_pool'),
              ((m,), ['clear', 'ip', 'dhcp', 'binding'], 'clear_binding')]
    glob = ('config', 'config-if')
    E += [(glob, ['ip', 'nat', 'pool'], 'nat_pool'),
          (glob, ['no', 'ip', 'nat', 'pool'], 'no_nat_pool'),
          (glob, ['ip', 'nat', 'inside', 'source'], 'nat_source'),
          (glob, ['no', 'ip', 'nat', 'inside', 'source'], 'no_nat_source'),
          (glob, ['ip', 'dhcp', 'excluded-address'], 'dhcp_excluded'),
          (glob, ['no', 'ip', 'dhcp', 'excluded-address'], 'no_dhcp_excluded'),
          (glob, ['ip', 'dhcp', 'pool'], 'dhcp_pool'),
          (glob, ['no', 'ip', 'dhcp', 'pool'], 'no_dhcp_pool'),
          (('config-if',), ['ip', 'nat', 'inside'], 'if_inside'),
          (('config-if',), ['ip', 'nat', 'outside'], 'if_outside'),
          (('config-if',), ['no', 'ip', 'nat', 'inside'], 'if_no_nat'),
          (('config-if',), ['no', 'ip', 'nat', 'outside'], 'if_no_nat')]
    for w in dhcp.POOL_COMMANDS:
        E += [(('dhcp',), [w], 'pool_cmd'), (('dhcp',), ['no', w], 'pool_no_cmd')]
    for m in ('exec', 'config'):
        E += [((m,), ['show', 'crypto', 'isakmp', 'sa'], 'show_isakmp_sa'),
              ((m,), ['show', 'crypto', 'isakmp', 'policy'], 'show_isakmp_policy'),
              ((m,), ['show', 'crypto', 'ipsec', 'sa'], 'show_ipsec_sa'),
              ((m,), ['show', 'crypto', 'ipsec', 'transform-set'], 'show_transform_sets'),
              ((m,), ['show', 'crypto', 'map'], 'show_cmap'),
              ((m,), ['show', 'crypto', 'ipsec', 'profile'], 'show_profiles'),
              ((m,), ['clear', 'crypto', 'sa'], 'clear_crypto'),
              ((m,), ['clear', 'crypto', 'isakmp'], 'clear_crypto')]
    E += [(glob, ['crypto', 'isakmp', 'policy'], 'ik_policy'),
          (glob, ['no', 'crypto', 'isakmp', 'policy'], 'no_ik_policy'),
          (glob, ['crypto', 'isakmp', 'key'], 'ik_key'),
          (glob, ['no', 'crypto', 'isakmp', 'key'], 'no_ik_key'),
          (glob, ['crypto', 'ipsec', 'transform-set'], 'ts_new'),
          (glob, ['no', 'crypto', 'ipsec', 'transform-set'], 'ts_del'),
          (glob, ['crypto', 'map'], 'cm_cmd'),
          (glob, ['no', 'crypto', 'map'], 'no_cm_cmd'),
          (glob, ['crypto', 'ipsec', 'profile'], 'prof_new'),
          (glob, ['no', 'crypto', 'ipsec', 'profile'], 'prof_del'),
          (('config-if',), ['tunnel', 'source'], 'tun_cmd'),
          (('config-if',), ['tunnel', 'destination'], 'tun_cmd'),
          (('config-if',), ['tunnel', 'mode'], 'tun_cmd'),
          (('config-if',), ['tunnel', 'protection', 'ipsec', 'profile'], 'tun_cmd'),
          (('config-if',), ['no', 'tunnel', 'source'], 'tun_no'),
          (('config-if',), ['no', 'tunnel', 'destination'], 'tun_no'),
          (('config-if',), ['no', 'tunnel', 'mode'], 'tun_no'),
          (('config-if',), ['no', 'tunnel', 'protection', 'ipsec', 'profile'], 'tun_no')]
    for path in ipsec.PROFILE_PATHS:
        E += [(('ipprofile',), path, 'prof_set'), (('ipprofile',), ['no'] + path, 'prof_no')]
    for w in ipsec.POLICY_WORDS:
        E += [(('isakmp',), [w], 'ik_cmd'), (('isakmp',), ['no', w], 'ik_no')]
    E += [(('transform',), ['mode'], 'ts_mode')]
    for path in ipsec.MAP_PATHS:
        E += [(('cmap',), path, 'cm_set'), (('cmap',), ['no'] + path, 'cm_no')]
    for kind, b in ipsec.BLOCKS.items():
        if b['enter']:
            E += [(glob, b['enter'], 'blk_enter'), (glob, ['no'] + b['enter'], 'blk_del')]
        for path in b['paths']:
            if (kind, path) == ('ikev2-keyring', ('peer',)):
                E += [((kind,), list(path), 'blk_peer'), ((kind,), ['no'] + list(path), 'blk_no')]
            else:
                E += [((kind,), list(path), 'blk_cmd'), ((kind,), ['no'] + list(path), 'blk_no')]
        E += [((kind,), ['exit'], 'blk_exit' if kind == 'ikev2-peer' else 'pool_exit')]
    E += [(('exec', 'config'), ['show', 'crypto', 'ikev2', 'sa'], 'show_ikev2_sa')]
    E += [(('exec', 'config'), ['show', 'crypto', 'pki', 'trustpoints'], 'show_pki_tp'),
          (('exec', 'config'), ['show', 'crypto', 'pki', 'certificates'], 'show_pki_cert'),
          (('exec', 'config'), ['show', 'crypto', 'pki', 'server'], 'show_pki_server'),
          (('exec', 'config'), ['show', 'crypto', 'key', 'mypubkey', 'rsa'], 'show_mypubkey'),
          (glob, ['crypto', 'key', 'generate'], 'key_gen'),
          (glob, ['crypto', 'key', 'zeroize'], 'key_zero'),
          (('exec', 'config'), ['crypto', 'pki', 'authenticate'], 'pki_auth'),
          (('exec', 'config'), ['crypto', 'pki', 'enroll'], 'pki_enroll')]
    for m in ('dhcp', 'dhcp6', 'acl6', 'isakmp', 'transform', 'cmap', 'ipprofile'):
        E += [((m,), ['exit'], 'pool_exit')]
    # ---- IPv6 の ACL・DHCPv6（2026-12-10〜。L3 スイッチと同じ書き方）----
    for m in ('exec', 'config'):
        E += [((m,), ['show', 'ip', 'route'], 'show_route'),
              ((m,), ['show', 'ipv6', 'route'], 'show_route'),
              ((m,), ['show', 'ipv6', 'access-list'], 'show_acl6'),
              ((m,), ['show', 'ipv6', 'dhcp', 'binding'], 'show_binding6'),
              ((m,), ['show', 'ipv6', 'dhcp', 'pool'], 'show_pool6'),
              ((m,), ['show', 'ipv6', 'local', 'pool'], 'show_local_pool')]
    E += [(glob, ['ipv6', 'access-list'], 'acl6_enter'),
          (glob, ['no', 'ipv6', 'access-list'], 'acl6_del'),
          (glob, ['ipv6', 'local', 'pool'], 'local_pool'),
          (glob, ['no', 'ipv6', 'local', 'pool'], 'local_pool_del'),
          (glob, ['ipv6', 'dhcp', 'pool'], 'dhcp6_pool'),
          (glob, ['no', 'ipv6', 'dhcp', 'pool'], 'dhcp6_pool_del'),
          (('acl6',), ['permit'], 'acl6_line'), (('acl6',), ['deny'], 'acl6_line'), (('acl6',), ['no'], 'acl6_no'),
          (('config-if',), ['ipv6', 'traffic-filter'], 'if_tf'),
          (('config-if',), ['no', 'ipv6', 'traffic-filter'], 'if_no_tf'),
          (('config-if',), ['ipv6', 'dhcp', 'server'], 'if_d6server'),
          (('config-if',), ['no', 'ipv6', 'dhcp', 'server'], 'if_no_d6server'),
          (('config-if',), ['ipv6', 'dhcp', 'relay', 'destination'], 'if_d6relay'),
          (('config-if',), ['no', 'ipv6', 'dhcp', 'relay', 'destination'], 'if_no_d6relay')]
    for w in dhcp.POOL6_COMMANDS:
        E += [(('dhcp6',), [w], 'pool6_cmd'), (('dhcp6',), ['no', w], 'pool6_no_cmd')]
    return E


ENTRIES = _entries()


def _word_match(tok, word):
    return len(tok) >= KEYWORD_MIN.get(word, 1) and word.startswith(tok.lower())


def _exact_path(words, entry_words):
    return len(words) >= len(entry_words) and all(_word_match(t, w) for t, w in zip(words, entry_words))


def match(ctx, words):
    """こちらのコマンドなら (手続きの名前, 完全な単語, 残りの語)。そうでなければ None。最も長く合うものを選ぶ"""
    best = None
    for modes, ew, name in ENTRIES:
        # 独自のモード（ip dhcp pool・crypto isakmp policy など）の中でも、Cisco と同じく、設定モードのコマンドは通す
        if ctx['mode'] not in modes and not (ctx['mode'] in OWN_PROMPT and 'config' in modes):
            continue
        if _exact_path(words, ew):
            # 同じ長さで、両方に合う（ip nat inside と ip nat inside source）なら、長いほう
            if best is None or len(ew) > len(best[1]) or (len(ew) == len(best[1]) and ctx['mode'] in modes):
                best = (name, ew, words[len(ew):])
    if best and best[0] in ('if_inside', 'if_outside', 'if_no_nat') and best[2]:
        return None   # ip nat inside の後ろに何か付くなら、source …（グローバル）の書きかけ
    if best and best[0] in ('acl6_enter', 'acl6_del') and len(best[2]) != 1:
        return None   # ipv6 access-list NAME seq … permit …：FRR の、経路用の ACL
    return best


def split_pipe(line):
    cmd, bar, flt = line.partition('|')
    return cmd, (flt.strip() if bar else None)


def is_show_running(words):
    return (len(words) >= 2 and _word_match(words[0], 'show') and len(words[1]) >= 3 and 'running-config'.startswith(words[1].lower())
            and len(words) == 2) or (len(words) == 2 and _word_match(words[0], 'write') and _word_match(words[1], 'terminal'))


def strip_do(ctx, words):
    """設定モードの do …：(実行のモードの状況, 語)。do でなければ (ctx, words)"""
    if words and words[0].lower() == 'do' and ctx['mode'] != 'exec':
        return dict(ctx, mode='exec'), words[1:]
    return ctx, words


def classify(ctx, line):
    """'ours'（こちらで実行）・'show-run'（FRR の設定にこちらを足して見せる）・None（vtysh に任せる）"""
    cmd, _ = split_pipe(line)
    words = cmd.split()
    if not words:
        return None
    if ctx['mode'] in OWN_PROMPT:
        if words[0].lower() in ('end',) or (words[0].lower() == 'do'):
            return None if words[0].lower() == 'end' else ('show-run' if is_show_running(words[1:]) else ('ours' if match(dict(ctx, mode='exec'), words[1:]) else None))
        return 'ours' if match(ctx, words) else None
    c2, w2 = strip_do(ctx, words)
    if c2['mode'] == 'exec' and is_show_running(w2):
        return 'show-run'
    return 'ours' if match(c2, w2) else None


def filter_output(text, flt):
    """| include|exclude|begin 正規表現"""
    if not flt:
        return text
    parts = flt.split(None, 1)
    if len(parts) != 2:
        return text
    how, pattern = parts[0].lower(), parts[1]
    try:
        rx = re.compile(pattern)
    except re.error:
        return '% Invalid regular expression.'
    lines = text.splitlines()
    if 'include'.startswith(how):
        lines = [x for x in lines if rx.search(x)]
    elif 'exclude'.startswith(how):
        lines = [x for x in lines if not rx.search(x)]
    elif 'begin'.startswith(how):
        idx = next((i for i, x in enumerate(lines) if rx.search(x)), None)
        lines = [] if idx is None else lines[idx:]
    return '\n'.join(lines)


class Ext:
    """こちらのコマンドを実行する。sys（conntrack・dnsmasq の止め方など、コンテナに触る部分）は差し替えられる"""

    def __init__(self, sys_=None):
        self.sys = sys_ or System()

    def execute(self, ctx, line):
        """(出力, 新しい状況)"""
        cmd, flt = split_pipe(line)
        words = cmd.split()
        if ctx['mode'] in OWN_PROMPT and words and words[0].lower() == 'do':
            out, _ = self.execute(dict(ctx, mode='exec'), ' '.join(words[1:]) + (f' | {flt}' if flt else ''))
            return out, ctx
        c2, w2 = (ctx, words) if ctx['mode'] in OWN_PROMPT else strip_do(ctx, words)
        if c2['mode'] == 'exec' and is_show_running(w2):
            return filter_output(self.show_running(), flt), ctx
        m = match(c2, w2)
        if m is None:
            return '% Unknown command: ' + line, ctx
        name, ew, rest = m
        try:
            out, new = getattr(self, 'do_' + name)(c2, ew, rest)
        except (nat.NatError, dhcp.DhcpError, ipsec.IpsecError, acl.AclError) as e:
            msg = str(e)
            return (msg if msg.startswith('%') else '% ' + msg), ctx
        if c2 is not ctx and new is c2:
            new = ctx   # do … の後は、元の設定モードに戻る
        return filter_output(out, flt) if flt else out, new

    # ---- 表示 ----
    def show_running(self):
        return merge_config(self.sys.frr_running(), load())

    def do_show_nat(self, ctx, ew, rest):
        return nat.show_translations(load().get('nat', {}), self.sys.conntrack()), ctx

    def do_show_nat_stats(self, ctx, ew, rest):
        cfg = load()
        inside, outside = roles(cfg)
        return nat.show_statistics(cfg.get('nat', {}), inside, outside, self.sys.conntrack()), ctx

    def do_clear_nat(self, ctx, ew, rest):
        if rest not in (['*'], ['forced']):
            raise nat.NatError('% Incomplete command.' if not rest else "% Invalid input detected at '^' marker.")
        self.sys.clear_conntrack()
        return '', ctx

    def do_show_binding(self, ctx, ew, rest):
        import time
        return dhcp.show_binding(self.sys.leases(), time.time()), ctx

    def do_show_pool(self, ctx, ew, rest):
        return dhcp.show_pool(load().get('dhcp', {}), self.sys.leases(), rest[0] if rest else None), ctx

    def do_clear_binding(self, ctx, ew, rest):
        if rest != ['*']:
            raise dhcp.DhcpError('% Incomplete command.' if not rest else "% Invalid input detected at '^' marker.")
        self.sys.clear_leases()
        return '', ctx

    # ---- NAT ----
    def do_nat_pool(self, ctx, ew, rest):
        name, pool = nat.parse_pool(rest)
        modify(lambda cfg: cfg['nat'].setdefault('pools', {}).__setitem__(name, pool))
        return '', ctx

    def do_no_nat_pool(self, ctx, ew, rest):
        if not rest:
            raise nat.NatError('% Incomplete command.')

        def f(cfg):
            if rest[0] not in cfg['nat'].get('pools', {}):
                return f'%Pool {rest[0]} not found'
            cfg['nat']['pools'].pop(rest[0])
            prune(cfg)
            return ''
        return modify(f), ctx

    def do_nat_source(self, ctx, ew, rest):
        rule = nat.parse_source(rest, resolve_iface)

        def f(cfg):
            if rule['kind'] == 'list' and rule['pool'] and rule['pool'] not in cfg['nat'].get('pools', {}):
                return f'%Pool {rule["pool"]} not found'
            rules = cfg['nat'].setdefault('rules', [])
            rules[:] = [r for r in rules if nat.rule_key(r) != nat.rule_key(rule)] + [rule]
            return ''
        return modify(f), ctx

    def do_no_nat_source(self, ctx, ew, rest):
        rule = nat.parse_source(rest, resolve_iface)

        def f(cfg):
            rules = cfg['nat'].get('rules', [])
            rules[:] = [r for r in rules if nat.rule_key(r) != nat.rule_key(rule)]
            prune(cfg)
        modify(f)
        return '', ctx

    def do_if_inside(self, ctx, ew, rest):
        return self._role(ctx, 'inside')

    def do_if_outside(self, ctx, ew, rest):
        return self._role(ctx, 'outside')

    def do_if_no_nat(self, ctx, ew, rest):
        return self._role(ctx, None)

    def _role(self, ctx, role):
        iface = ctx.get('iface')
        if not iface:
            return '% Interface is not known (enter it again with: interface NAME)', ctx

        def f(cfg):
            v = cfg['interfaces'].setdefault(iface, {})
            if role:
                v['nat'] = role
            else:
                v.pop('nat', None)
            if not v:
                cfg['interfaces'].pop(iface)
        modify(f)
        return '', ctx

    # ---- DHCP ----
    def do_dhcp_excluded(self, ctx, ew, rest):
        r = dhcp.parse_excluded(rest)

        def f(cfg):
            ex = cfg['dhcp'].setdefault('excluded', [])
            if r not in ex:
                ex.append(r)
        modify(f)
        return '', ctx

    def do_no_dhcp_excluded(self, ctx, ew, rest):
        r = dhcp.parse_excluded(rest)

        def f(cfg):
            ex = cfg['dhcp'].get('excluded', [])
            if r in ex:
                ex.remove(r)
            prune(cfg)
        modify(f)
        return '', ctx

    def do_dhcp_pool(self, ctx, ew, rest):
        if len(rest) != 1 or not re.fullmatch(r'[\w.-]{1,32}', rest[0]):
            raise dhcp.DhcpError('% Incomplete command.' if not rest else "% Invalid input detected at '^' marker.")
        modify(lambda cfg: cfg['dhcp'].setdefault('pools', {}).setdefault(rest[0], {}))
        return '', {'mode': 'dhcp', 'pool': rest[0], 'iface': None, 'parent': ctx['mode']}

    def do_no_dhcp_pool(self, ctx, ew, rest):
        if len(rest) != 1:
            raise dhcp.DhcpError('% Incomplete command.')

        def f(cfg):
            if rest[0] not in cfg['dhcp'].get('pools', {}):
                return f'%Pool {rest[0]} not found'
            cfg['dhcp']['pools'].pop(rest[0])
            prune(cfg)
            return ''
        return modify(f), ctx

    def do_pool_cmd(self, ctx, ew, rest):
        def f(cfg):
            p = cfg['dhcp'].setdefault('pools', {}).setdefault(ctx['pool'], {})
            dhcp.apply_pool_command(p, ew[0], rest)
        modify(f)
        return '', ctx

    def do_pool_no_cmd(self, ctx, ew, rest):
        def f(cfg):
            p = cfg['dhcp'].setdefault('pools', {}).setdefault(ctx['pool'], {})
            dhcp.apply_pool_command(p, ew[1], rest, negate=True)
        modify(f)
        return '', ctx

    def do_pool_exit(self, ctx, ew, rest):
        return '', {'mode': 'config', 'iface': None, 'pool': None}

    # ---- 経路表（管理用の eth0 の行を隠す） ----
    def do_show_route(self, ctx, ew, rest):
        return routeview.hide_mgmt_routes(self.sys.real_show(' '.join(ew + rest))), ctx

    # ---- IPv6 の ACL・DHCPv6 ----
    def do_show_acl6(self, ctx, ew, rest):
        out = []
        counters = acl.parse_counters(self.sys.nft_list('ip6', 'fnl_acl6'))
        for name in sorted(load().get('acls6', {})):
            if rest and name != rest[0]:
                continue
            out.append(f'IPv6 access list {name}')
            for e in sorted(load()['acls6'][name]['entries'], key=lambda e: e['seq']):
                hits = counters.get((name, e['seq']), 0)
                out.append(f'    {e["text"]} sequence {e["seq"]}' + (f' ({hits} matches)' if hits else ''))
        return '\n'.join(out), ctx

    def do_show_binding6(self, ctx, ew, rest):
        return dhcp.show_binding6(self.sys.leases6()), ctx

    def do_show_pool6(self, ctx, ew, rest):
        cfg = load()
        return dhcp.show_pool6(cfg.get('dhcp6', {}), dhcp6_bindings(cfg), self.sys.leases6(), rest[0] if rest else None), ctx

    def do_show_local_pool(self, ctx, ew, rest):
        return dhcp.show_local_pool(load().get('dhcp6', {}), self.sys.leases6(), rest[0] if rest else None), ctx

    def do_acl6_enter(self, ctx, ew, rest):
        modify(lambda cfg: cfg['acls6'].setdefault(rest[0], {'entries': []}))
        return '', self._own('acl6', pool=rest[0])

    def do_acl6_del(self, ctx, ew, rest):
        def f(cfg):
            cfg['acls6'].pop(rest[0], None)
        modify(f)
        return '', ctx

    def do_acl6_line(self, ctx, ew, rest):
        tokens = [ew[0]] + rest
        text_, seq = acl.entry_text6(tokens)

        def f(cfg):
            ents = cfg['acls6'].setdefault(ctx['pool'], {'entries': []})['entries']
            if seq is None and any(e['text'] == text_ for e in ents):
                return '% Duplicate sequence number'
            if seq is not None and any(e['seq'] == seq for e in ents):
                return '% Duplicate sequence number'
            n = seq or (max((e['seq'] for e in ents), default=0) // acl.SEQ_STEP + 1) * acl.SEQ_STEP
            ents.append({'seq': n, 'text': text_})
            ents.sort(key=lambda e: e['seq'])
            return ''
        return modify(f), ctx

    def do_acl6_no(self, ctx, ew, rest):
        if not rest:
            raise acl.AclError('Incomplete command.')
        if len(rest) == 1 and rest[0].isdigit():
            match_ = lambda e: e['seq'] == int(rest[0])  # noqa: E731
        else:
            text_, seq = acl.entry_text6(rest)
            match_ = lambda e: (seq is not None and e['seq'] == seq) or (seq is None and e['text'] == text_)  # noqa: E731

        def f(cfg):
            ents = cfg['acls6'].get(ctx['pool'], {}).get('entries', [])
            ents[:] = [e for e in ents if not match_(e)]
        modify(f)
        return '', ctx

    def do_local_pool(self, ctx, ew, rest):
        if not rest or not re.fullmatch(r'[\w.-]{1,32}', rest[0]):
            raise dhcp.DhcpError('% Incomplete command.' if not rest else "% Invalid input detected at '^' marker.")
        pool = dhcp.parse_local_pool(rest[1:])
        modify(lambda cfg: cfg['dhcp6'].setdefault('local_pools', {}).__setitem__(rest[0], pool))
        return '', ctx

    def do_local_pool_del(self, ctx, ew, rest):
        def f(cfg):
            d = cfg['dhcp6']
            d.get('local_pools', {}).pop(rest[0] if rest else '', None)
            for p in d.get('pools', {}).values():
                if p.get('pd_pool') == (rest[0] if rest else ''):
                    p.pop('pd_pool')
            prune6(cfg)
        modify(f)
        return '', ctx

    def do_dhcp6_pool(self, ctx, ew, rest):
        if len(rest) != 1 or not re.fullmatch(r'[\w.-]{1,32}', rest[0]):
            raise dhcp.DhcpError('% Incomplete command.' if not rest else "% Invalid input detected at '^' marker.")
        modify(lambda cfg: cfg['dhcp6'].setdefault('pools', {}).setdefault(rest[0], {}))
        return '', self._own('dhcp6', pool=rest[0])

    def do_dhcp6_pool_del(self, ctx, ew, rest):
        def f(cfg):
            cfg['dhcp6'].get('pools', {}).pop(rest[0] if rest else '', None)
            prune6(cfg)
        modify(f)
        return '', ctx

    def do_pool6_cmd(self, ctx, ew, rest):
        def f(cfg):
            p = cfg['dhcp6'].setdefault('pools', {}).setdefault(ctx['pool'], {})
            dhcp.apply_pool6_command(p, ew[0], rest, local_pools=set(cfg['dhcp6'].get('local_pools', {})))
        modify(f)
        return '', ctx

    def do_pool6_no_cmd(self, ctx, ew, rest):
        def f(cfg):
            p = cfg['dhcp6'].setdefault('pools', {}).setdefault(ctx['pool'], {})
            dhcp.apply_pool6_command(p, ew[1], rest, negate=True)
        modify(f)
        return '', ctx

    def _if_set(self, ctx, key, value):
        def f(cfg):
            v = cfg['interfaces'].setdefault(ctx['iface'], {})
            if value is None:
                v.pop(key, None)
            else:
                v[key] = value
        modify(f)
        return '', ctx

    def do_if_tf(self, ctx, ew, rest):
        if len(rest) != 2 or rest[1].lower() not in ('in', 'out'):
            raise acl.AclError('Incomplete command.' if len(rest) < 2 else "Invalid input detected at '^' marker.")
        return self._if_set(ctx, 'acl6_' + rest[1].lower(), rest[0])

    def do_if_no_tf(self, ctx, ew, rest):
        if not rest or rest[-1].lower() not in ('in', 'out'):
            raise acl.AclError('Incomplete command.' if not rest else "Invalid input detected at '^' marker.")
        return self._if_set(ctx, 'acl6_' + rest[-1].lower(), None)

    def do_if_d6server(self, ctx, ew, rest):
        if not rest:
            raise dhcp.DhcpError('% Incomplete command.')
        return self._if_set(ctx, 'dhcp6_server', rest[0])

    def do_if_no_d6server(self, ctx, ew, rest):
        return self._if_set(ctx, 'dhcp6_server', None)

    def _relay_entry(self, rest):
        import ipaddress
        if not rest:
            raise dhcp.DhcpError('% Incomplete command.')
        try:
            addr = ipaddress.IPv6Address(rest[0])
        except ValueError:
            raise dhcp.DhcpError("% Invalid input detected at '^' marker.")
        dev = rest[1] if len(rest) > 1 else None
        if (addr.is_link_local or addr.is_multicast) and not dev:
            raise dhcp.DhcpError('% A link-local or multicast destination needs an outgoing interface')
        return addr.compressed + (f'%{dev}' if dev else '')

    def do_if_d6relay(self, ctx, ew, rest):
        entry = self._relay_entry(rest)

        def f(cfg):
            lst = cfg['interfaces'].setdefault(ctx['iface'], {}).setdefault('dhcp6_relay', [])
            if entry not in lst:
                lst.append(entry)
        modify(f)
        return '', ctx

    def do_if_no_d6relay(self, ctx, ew, rest):
        entry = self._relay_entry(rest)

        def f(cfg):
            v = cfg['interfaces'].setdefault(ctx['iface'], {})
            v['dhcp6_relay'] = [x for x in v.get('dhcp6_relay', []) if x != entry]
            if not v['dhcp6_relay']:
                v.pop('dhcp6_relay')
        modify(f)
        return '', ctx

    # ---- IPsec（crypto isakmp / ipsec / map） ----
    def _own(self, mode, **kw):
        return dict({'mode': mode, 'iface': None, 'pool': None}, **kw)

    def do_ik_policy(self, ctx, ew, rest):
        if len(rest) != 1:
            raise ipsec.IpsecError('% Incomplete command.' if not rest else ipsec.BAD)
        prio = modify(lambda cfg: ipsec.policy_new(cfg['ipsec'], rest[0]))
        return '', self._own('isakmp', prio=prio)

    def do_no_ik_policy(self, ctx, ew, rest):
        if len(rest) != 1:
            raise ipsec.IpsecError('% Incomplete command.' if not rest else ipsec.BAD)
        modify(lambda cfg: ipsec.policy_del(cfg['ipsec'], rest[0]))
        return '', ctx

    def do_ik_cmd(self, ctx, ew, rest):
        modify(lambda cfg: ipsec.policy_set(cfg['ipsec'], ctx['prio'], ew[0], rest))
        return '', ctx

    def do_ik_no(self, ctx, ew, rest):
        modify(lambda cfg: ipsec.policy_set(cfg['ipsec'], ctx['prio'], ew[1], rest, negate=True))
        return '', ctx

    def do_ik_key(self, ctx, ew, rest):
        modify(lambda cfg: ipsec.key_set(cfg['ipsec'], rest))
        return '', ctx

    def do_no_ik_key(self, ctx, ew, rest):
        modify(lambda cfg: ipsec.key_del(cfg['ipsec'], rest))
        return '', ctx

    def do_ts_new(self, ctx, ew, rest):
        if not rest:
            raise ipsec.IpsecError('% Incomplete command.')
        modify(lambda cfg: ipsec.transform_new(cfg['ipsec'], rest[0], rest[1:]))
        return '', self._own('transform', name=rest[0])

    def do_ts_del(self, ctx, ew, rest):
        if len(rest) != 1:
            raise ipsec.IpsecError('% Incomplete command.' if not rest else ipsec.BAD)
        modify(lambda cfg: ipsec.transform_del(cfg['ipsec'], rest[0]))
        return '', ctx

    def do_ts_mode(self, ctx, ew, rest):
        if len(rest) != 1:
            raise ipsec.IpsecError('% Incomplete command.' if not rest else ipsec.BAD)
        modify(lambda cfg: ipsec.transform_mode(cfg['ipsec'], ctx['name'], rest[0].lower()))
        return '', ctx

    def do_cm_cmd(self, ctx, ew, rest):
        """crypto map NAME SEQ ipsec-isakmp（グローバル：エントリを作ってモードへ）／ crypto map NAME（interface の中：適用）"""
        if ctx['mode'] == 'config-if' and len(rest) == 1:
            return self._apply_map(ctx, rest[0])
        if len(rest) < 2:
            raise ipsec.IpsecError('% Incomplete command.')
        if len(rest) != 3 or rest[2].lower() != 'ipsec-isakmp':
            raise ipsec.IpsecError(ipsec.BAD)
        seq = modify(lambda cfg: ipsec.map_new(cfg['ipsec'], rest[0], rest[1]))
        return '', self._own('cmap', map=rest[0], seq=seq)

    def do_no_cm_cmd(self, ctx, ew, rest):
        if ctx['mode'] == 'config-if' and len(rest) == 1:
            return self._apply_map(ctx, None)
        if not 1 <= len(rest) <= 2:
            raise ipsec.IpsecError('% Incomplete command.' if not rest else ipsec.BAD)
        modify(lambda cfg: ipsec.map_del(cfg['ipsec'], rest[0], rest[1] if len(rest) == 2 else None))
        return '', ctx

    def _apply_map(self, ctx, name):
        iface = ctx.get('iface')
        if not iface:
            return '% Interface is not known (enter it again with: interface NAME)', ctx

        def f(cfg):
            v = cfg['interfaces'].setdefault(iface, {})
            if name:
                v['crypto_map'] = name
            else:
                v.pop('crypto_map', None)
            if not v:
                cfg['interfaces'].pop(iface)
        modify(f)
        return '', ctx

    def do_blk_enter(self, ctx, ew, rest):
        kind = BLOCK_BY_ENTER[tuple(ew)]
        if len(rest) != 1:
            raise ipsec.IpsecError('% Incomplete command.' if not rest else ipsec.BAD)
        got = {}
        modify(lambda cfg: got.update(ipsec.block_enter(cfg['ipsec'], kind, rest[0])))
        return '', self._own(kind, **got)

    def do_blk_del(self, ctx, ew, rest):
        kind = BLOCK_BY_ENTER[tuple(ew[1:])]
        if len(rest) != 1:
            raise ipsec.IpsecError('% Incomplete command.' if not rest else ipsec.BAD)
        modify(lambda cfg: ipsec.block_del(cfg['ipsec'], kind, rest[0]))
        return '', ctx

    def do_blk_cmd(self, ctx, ew, rest):
        modify(lambda cfg: ipsec.block_cmd(cfg['ipsec'], ctx['mode'], ctx, ew, rest))
        return '', ctx

    def do_blk_no(self, ctx, ew, rest):
        modify(lambda cfg: ipsec.block_cmd(cfg['ipsec'], ctx['mode'], ctx, ew[1:], rest, negate=True))
        return '', ctx

    def do_blk_peer(self, ctx, ew, rest):
        if len(rest) != 1:
            raise ipsec.IpsecError('% Incomplete command.' if not rest else ipsec.BAD)
        got = {}
        modify(lambda cfg: got.update(ipsec.block_enter(cfg['ipsec'], 'ikev2-peer', rest[0], parent=ctx['name'])))
        return '', self._own('ikev2-peer', **got)

    def do_blk_exit(self, ctx, ew, rest):
        return '', self._own('ikev2-keyring', name=ctx['name'])

    def do_show_ikev2_sa(self, ctx, ew, rest):
        return ipsec.show_ikev2_sa(ipsec.parse_sas(self.sys.swanctl_sas())), ctx

    def do_prof_new(self, ctx, ew, rest):
        if len(rest) != 1:
            raise ipsec.IpsecError('% Incomplete command.' if not rest else ipsec.BAD)
        modify(lambda cfg: ipsec.profile_new(cfg['ipsec'], rest[0]))
        return '', self._own('ipprofile', name=rest[0])

    def do_prof_del(self, ctx, ew, rest):
        if len(rest) != 1:
            raise ipsec.IpsecError('% Incomplete command.' if not rest else ipsec.BAD)
        modify(lambda cfg: ipsec.profile_del(cfg['ipsec'], rest[0]))
        return '', ctx

    def do_prof_set(self, ctx, ew, rest):
        modify(lambda cfg: ipsec.profile_cmd(cfg['ipsec'], ctx['name'], ew, rest))
        return '', ctx

    def do_prof_no(self, ctx, ew, rest):
        modify(lambda cfg: ipsec.profile_cmd(cfg['ipsec'], ctx['name'], ew[1:], rest, negate=True))
        return '', ctx

    def do_show_profiles(self, ctx, ew, rest):
        return ipsec.show_profiles(load().get('ipsec', {})), ctx

    def do_tun_cmd(self, ctx, ew, rest):
        return self._tunnel(ctx, ew[1:] + rest, False)

    def do_tun_no(self, ctx, ew, rest):
        return self._tunnel(ctx, ew[2:] + rest, True)

    def _tunnel(self, ctx, words, negate):
        iface = ctx.get('iface')
        if not iface:
            return '% Interface is not known (enter it again with: interface NAME)', ctx

        def f(cfg):
            v = cfg['interfaces'].setdefault(iface, {})
            t = v.setdefault('tunnel', {})
            try:
                ipsec.tunnel_set(t, words, negate)
            finally:
                if not t:
                    v.pop('tunnel', None)
                if not v:
                    cfg['interfaces'].pop(iface, None)
        modify(f)
        return '', ctx

    def do_cm_set(self, ctx, ew, rest):
        modify(lambda cfg: ipsec.map_cmd(cfg['ipsec'], ctx['map'], ctx['seq'], ew, rest))
        return '', ctx

    def do_cm_no(self, ctx, ew, rest):
        modify(lambda cfg: ipsec.map_cmd(cfg['ipsec'], ctx['map'], ctx['seq'], ew[1:], rest, negate=True))
        return '', ctx

    def _applied(self, cfg):
        """crypto map を付けたインターフェース：{map名: (デバイス, ローカルのアドレス)}（同じ map が複数なら、アドレスのある最初の）"""
        out = {}
        for dev in sorted(cfg.get('interfaces', {}), key=iface_sort_key):
            name = cfg['interfaces'][dev].get('crypto_map')
            if name and (name not in out or not out[name][1]):
                out[name] = (dev, self.sys.iface_addr(dev))
        return out

    def do_show_isakmp_sa(self, ctx, ew, rest):
        return ipsec.show_isakmp_sa(ipsec.parse_sas(self.sys.swanctl_sas())), ctx

    def do_show_isakmp_policy(self, ctx, ew, rest):
        return ipsec.show_isakmp_policy(load().get('ipsec', {})), ctx

    def do_show_transform_sets(self, ctx, ew, rest):
        return ipsec.show_transform_sets(load().get('ipsec', {})), ctx

    def do_show_cmap(self, ctx, ew, rest):
        cfg = load()
        return ipsec.show_map(cfg.get('ipsec', {}), self._applied(cfg)), ctx

    def do_show_ipsec_sa(self, ctx, ew, rest):
        cfg = load()
        applied = self._applied(cfg)
        acls = acls_from_frr(self.sys.frr_running())
        tunnels = ipsec.tunnel_specs(cfg.get('interfaces', {}), lambda src: (src if src and src[0].isdigit() else self.sys.iface_addr(src)) if src else None)
        entries = ipsec.active_entries(cfg.get('ipsec', {}), applied, acls) + ipsec.tunnel_entries(cfg.get('ipsec', {}), tunnels)
        return ipsec.show_ipsec_sa(cfg.get('ipsec', {}), ipsec.parse_sas(self.sys.swanctl_sas()), applied, entries), ctx

    def do_show_pki_tp(self, ctx, ew, rest):
        return ipsec.show_pki_trustpoints(load().get('ipsec', {})), ctx

    def do_show_pki_cert(self, ctx, ew, rest):
        return ipsec.show_pki_certificates(load().get('ipsec', {})), ctx

    def do_show_pki_server(self, ctx, ew, rest):
        return ipsec.show_pki_server(load().get('ipsec', {})), ctx

    def do_show_mypubkey(self, ctx, ew, rest):
        return ipsec.show_mypubkey(load().get('ipsec', {})), ctx

    def do_key_gen(self, ctx, ew, rest):
        got = []
        modify(lambda cfg: got.append(ipsec.key_generate(cfg['ipsec'], rest)))
        return got[0], ctx

    def do_key_zero(self, ctx, ew, rest):
        modify(lambda cfg: ipsec.key_zeroize(cfg['ipsec'], rest))
        return '', ctx

    def do_pki_auth(self, ctx, ew, rest):
        if len(rest) != 1:
            raise ipsec.IpsecError('% Incomplete command.' if not rest else ipsec.BAD)
        got = []
        modify(lambda cfg: got.append(ipsec.pki_authenticate(cfg['ipsec'], rest[0])))
        return got[0], ctx

    def do_pki_enroll(self, ctx, ew, rest):
        if len(rest) != 1:
            raise ipsec.IpsecError('% Incomplete command.' if not rest else ipsec.BAD)
        got = []
        modify(lambda cfg: got.append(ipsec.pki_enroll(cfg['ipsec'], rest[0])))
        return got[0], ctx

    def do_clear_crypto(self, ctx, ew, rest):
        self.sys.clear_sas()
        return '', ctx


def prune(cfg):
    n = cfg.get('nat', {})
    for k in ('pools', 'rules'):
        if k in n and not n[k]:
            n.pop(k)
    d = cfg.get('dhcp', {})
    for k in ('pools', 'excluded'):
        if k in d and not d[k]:
            d.pop(k)


def prune6(cfg):
    d = cfg.get('dhcp6', {})
    if 'pools' in d and not d['pools']:
        d.pop('pools')
    if 'local_pools' in d and not d['local_pools']:
        d.pop('local_pools')


def dhcp6_bindings(cfg):
    """ipv6 dhcp server を付けたインターフェース [(デバイス, プール名)]"""
    return [(n, v['dhcp6_server']) for n, v in sorted(cfg.get('interfaces', {}).items()) if v.get('dhcp6_server')]


def acl6_applications(cfg):
    return [(n, d, v['acl6_' + d]) for n, v in sorted(cfg.get('interfaces', {}).items()) for d in ('in', 'out') if v.get('acl6_' + d)]


def roles(cfg):
    inside = {n for n, v in cfg.get('interfaces', {}).items() if v.get('nat') == 'inside'}
    outside = {n for n, v in cfg.get('interfaces', {}).items() if v.get('nat') == 'outside'}
    return inside, outside


# ---- ? と Tab ----

def help_rows(ctx, line):
    """? を押した時の、こちらの候補。(行の一覧 [(語, 説明)], こちらだけで答えるか)。こちらに関係なければ None"""
    words = line.split()
    partial = bool(words) and not line.endswith(' ')
    prefix, tok = (words[:-1], words[-1]) if partial else (words, '')
    c2, p2 = (ctx, prefix) if ctx['mode'] in OWN_PROMPT else strip_do(ctx, prefix)
    if ctx['mode'] in OWN_PROMPT and prefix and prefix[0].lower() == 'do':
        c2, p2 = dict(ctx, mode='exec'), prefix[1:]
    rows = {}
    complete = False
    ours_anchor = False
    for modes, ew, name in ENTRIES:
        if c2['mode'] not in modes and not (c2['mode'] in OWN_PROMPT and 'config' in modes):
            continue
        if len(p2) < len(ew) and all(_word_match(t, w) for t, w in zip(p2, ew)):
            nxt = ew[len(p2)]
            if not partial or nxt.startswith(tok.lower()):
                rows[nxt] = HELP.get(nxt, '')
            if any(w in ('nat', 'dhcp', 'crypto') for w in ew[:len(p2)]):
                ours_anchor = True
        elif _exact_path(p2, ew) and not partial:
            complete = True
            ours_anchor = True
    if ctx['mode'] in OWN_PROMPT:
        ours_anchor = True
    if not rows and not complete:
        return None
    out = sorted(rows.items())
    if complete and not rows:
        out = [('LINE', 'Arguments'), ('<cr>', '')]
    return out, ours_anchor


def completion(ctx, line):
    """Tab：(足す文字, 候補の一覧)。こちらに関係なければ None"""
    if line.endswith(' ') or not line.strip():
        return None
    got = help_rows(ctx, line)
    if not got:
        return None
    rows, anchored = got
    words = line.split()
    tok = words[-1]
    cands = [w for w, _ in rows if not w.startswith('<') and w != 'LINE']
    if not cands:
        return None
    if not anchored and not any(len(tok) >= KEYWORD_MIN.get(c, 1) for c in cands):
        return None
    if len(cands) == 1:
        return cands[0][len(tok):] + ' ', cands
    common = os.path.commonprefix(cands)
    return common[len(tok):], cands


class System:
    """コンテナに触る部分（テストでは差し替える）"""
    REAL_VTYSH = '/usr/bin/vtysh.real'

    def frr_running(self):
        import subprocess
        r = subprocess.run([self.REAL_VTYSH, '-c', 'show running-config'], capture_output=True, text=True, timeout=15)
        lines = r.stdout.splitlines()
        # 先頭の「Building configuration...」などは残す（vtysh と同じ見た目）
        return '\n'.join(x for x in lines if not x.startswith('% Can\'t open configuration file') and 'processing failure' not in x) + '\n'

    def real_show(self, command):
        import subprocess
        r = subprocess.run([self.REAL_VTYSH, '-c', command], capture_output=True, text=True, timeout=15)
        return (r.stdout + r.stderr).rstrip('\n') + '\n'

    def conntrack(self):
        import subprocess
        try:
            return subprocess.run(['conntrack', '-L', '-o', 'extended'], capture_output=True, text=True, timeout=10).stdout
        except (OSError, subprocess.SubprocessError):
            return ''

    def clear_conntrack(self):
        import subprocess
        subprocess.run(['conntrack', '-F'], capture_output=True, timeout=10)

    def leases(self):
        try:
            with open(LEASES) as f:
                return f.read()
        except OSError:
            return ''

    def swanctl_sas(self):
        import subprocess
        try:
            return subprocess.run(['swanctl', '--list-sas'], capture_output=True, text=True, timeout=10).stdout
        except (OSError, subprocess.SubprocessError):
            return ''

    def clear_sas(self):
        import subprocess
        for sa in ipsec.parse_sas(self.swanctl_sas()):
            subprocess.run(['swanctl', '--terminate', '--ike', sa['name']], capture_output=True, timeout=15)

    def iface_addr(self, dev):
        import subprocess
        try:
            out = subprocess.run(['ip', '-4', '-o', 'addr', 'show', 'dev', dev], capture_output=True, text=True, timeout=5).stdout
        except (OSError, subprocess.SubprocessError):
            return None
        w = out.split()
        return w[3].split('/')[0] if len(w) >= 4 else None

    def leases6(self):
        try:
            with open(KEA6_LEASES) as f:
                return f.read()
        except OSError:
            return ''

    def nft_list(self, family, table):
        import subprocess
        try:
            return subprocess.run(['nft', 'list', 'table', family, table], capture_output=True, text=True, timeout=10).stdout
        except (OSError, subprocess.SubprocessError):
            return ''

    def clear_leases(self):
        import subprocess
        subprocess.run(['pkill', '-x', 'dnsmasq'], capture_output=True)
        try:
            open(LEASES, 'w').close()
        except OSError:
            pass
