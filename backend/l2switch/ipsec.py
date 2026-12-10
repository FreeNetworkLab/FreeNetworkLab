"""IPsec（Cisco 風の crypto isakmp / crypto ipsec / crypto map）の解釈と、strongSwan（swanctl.conf）への変換（2026-12-08〜。ルーター・L3 スイッチで共通に使う）

コンテナの外でもテストできる純粋な関数だけを置く。設計と実測：docs/ipsec-spike.md

設定（cfg['ipsec']）：
  {'policies': {'10': {'encryption': 'aes', 'bits': 256, 'hash': 'sha256', 'group': 2, 'lifetime': 3600}},   ← 既定と同じ値は持たない
   'keys': {'198.18.1.2': 'SECRET'},
   'transform_sets': {'TS': {'words': ['esp-aes', '256', 'esp-sha-hmac'], 'mode': 'tunnel'}},
   'maps': {'CM': {'10': {'peer': ip, 'transform_sets': ['TS'], 'acl': '100', 'pfs': 2, 'lifetime': 3600}}}}
インターフェース側：cfg['interfaces'][dev]['crypto_map'] = 'CM'

IKE は IKEv1（Cisco の crypto isakmp）。開始は、通信が来たら（start_action = trap。Cisco と同じ）。
"""
import ipaddress
import re

import acl

ISAKMP_DEFAULTS = {'encryption': 'des', 'bits': None, 'hash': 'sha', 'group': 1, 'lifetime': 86400, 'authentication': 'pre-share'}
HASHES = {'md5': 'md5', 'sha': 'sha1', 'sha256': 'sha256', 'sha384': 'sha384', 'sha512': 'sha512'}
GROUPS = {1: 'modp768', 2: 'modp1024', 5: 'modp1536', 14: 'modp2048', 15: 'modp3072', 16: 'modp4096', 19: 'ecp256', 20: 'ecp384'}
GROUP_BITS = {1: 768, 2: 1024, 5: 1536, 14: 2048, 15: 3072, 16: 4096, 19: 256, 20: 384}
ESP_AUTH = {'esp-sha-hmac': 'sha1', 'esp-sha256-hmac': 'sha256', 'esp-sha384-hmac': 'sha384', 'esp-sha512-hmac': 'sha512', 'esp-md5-hmac': 'md5'}
ESP_ENC = ('esp-aes', 'esp-3des', 'esp-des')
POLICY_WORDS = {
    'encryption': ('Set encryption algorithm for protection suite', 'des | 3des | aes [128|192|256]'),
    'hash': ('Set hash algorithm for protection suite', 'md5 | sha | sha256 | sha384 | sha512'),
    'authentication': ('Set authentication method for protection suite', 'pre-share | rsa-sig'),
    'group': ('Set the Diffie-Hellman group', '1 | 2 | 5 | 14 | 15 | 16 | 19 | 20'),
    'lifetime': ('Set lifetime for ISAKMP security association', '<60-86400> seconds'),
}
MAP_PATHS = (['set', 'peer'], ['set', 'transform-set'], ['set', 'pfs'], ['set', 'security-association', 'lifetime', 'seconds'], ['match', 'address'], ['set', 'ikev2-profile'])
MAP_HELP = {'ikev2-profile': 'Specify the IKEv2 profile (use IKEv2 instead of IKEv1)', 'set': 'Set values for encryption/decryption', 'match': 'Match values', 'peer': 'Allowed encryption/decryption peer address',
            'transform-set': 'Specify list of transform sets in priority order', 'pfs': 'Specify pfs settings',
            'security-association': 'Security association parameters', 'lifetime': 'Specify security association lifetime',
            'seconds': 'Specify lifetime in seconds', 'address': 'Match address of packets to encrypt'}
CHILD_LIFETIME_DEFAULT = 3600
BAD = "% Invalid input detected at '^' marker."


class IpsecError(Exception):
    pass


def _ip6(text):
    try:
        return str(ipaddress.IPv6Address(text))
    except ValueError:
        raise IpsecError(BAD)


def _ip(text):
    try:
        if not re.fullmatch(r'\d+\.\d+\.\d+\.\d+', text):
            raise ValueError
        return str(ipaddress.IPv4Address(text))
    except ValueError:
        raise IpsecError(BAD)


def _int(text, lo, hi):
    if not text.isdigit() or not lo <= int(text) <= hi:
        raise IpsecError(BAD)
    return int(text)


def default_cfg():
    return {}


def prune(ip):
    v2 = ip.get('ikev2', {})
    for k in list(v2):
        if not v2[k]:
            v2.pop(k)
    if 'ikev2' in ip and not ip['ikev2']:
        ip.pop('ikev2')
    pk = ip.get('pki', {})
    for k in list(pk):
        if not pk[k]:
            pk.pop(k)
    if 'pki' in ip and not ip['pki']:
        ip.pop('pki')
    if 'peers' in ip and not ip['peers']:
        ip.pop('peers')
    for k in ('policies', 'keys', 'transform_sets', 'profiles', 'maps'):
        if k in ip and not ip[k]:
            ip.pop(k)
    for name in list(ip.get('maps', {})):
        if not ip['maps'][name]:
            ip['maps'].pop(name)
    if 'maps' in ip and not ip['maps']:
        ip.pop('maps')


# ---- crypto isakmp policy ----

def policy_new(ip, prio):
    n = _int(prio, 1, 10000)
    ip.setdefault('policies', {}).setdefault(str(n), {})
    return str(n)


def policy_del(ip, prio):
    ip.get('policies', {}).pop(str(prio), None)
    prune(ip)


def policy_set(ip, prio, word, args, negate=False):
    """プールのモードの1行。word は完全な名前"""
    p = ip.setdefault('policies', {}).setdefault(str(prio), {})
    if negate:
        if word == 'encryption':
            p.pop('encryption', None), p.pop('bits', None)
        else:
            p.pop(word, None)
        return
    if word == 'encryption':
        if not args or args[0].lower() not in ('des', '3des', 'aes') or (args[0].lower() != 'aes' and len(args) > 1) or len(args) > 2:
            raise IpsecError(BAD if args else '% Incomplete command.')
        p['encryption'] = args[0].lower()
        p.pop('bits', None)
        if p['encryption'] == 'aes':
            p['bits'] = _int(args[1], 128, 256) if len(args) == 2 else 128
            if p['bits'] not in (128, 192, 256):
                raise IpsecError(BAD)
    elif word == 'hash':
        if len(args) != 1 or args[0].lower() not in HASHES:
            raise IpsecError(BAD if args else '% Incomplete command.')
        p['hash'] = args[0].lower()
    elif word == 'authentication':
        if args not in (['pre-share'], ['rsa-sig']):
            raise IpsecError(BAD if args else '% Incomplete command.')
        if args == ['pre-share']:
            p.pop('authentication', None)   # 既定（pre-share）は値を持たない
        else:
            p['authentication'] = 'rsa-sig'
    elif word == 'group':
        if len(args) != 1 or not args[0].isdigit() or int(args[0]) not in GROUPS:
            raise IpsecError(BAD if args else '% Incomplete command.')
        p['group'] = int(args[0])
    elif word == 'lifetime':
        if len(args) != 1:
            raise IpsecError(BAD if args else '% Incomplete command.')
        p['lifetime'] = _int(args[0], 60, 86400)
    else:
        raise IpsecError(BAD)


def policy_full(p):
    q = dict(ISAKMP_DEFAULTS)
    q.update(p)
    if q['encryption'] == 'aes' and not q.get('bits'):
        q['bits'] = 128
    return q


def policy_lines(prio, p):
    out = [f'crypto isakmp policy {prio}']
    if p.get('encryption', 'des') != 'des':
        out.append(f' encryption {p["encryption"]}' + (f' {p["bits"]}' if p['encryption'] == 'aes' and p.get('bits', 128) != 128 else ''))
    if p.get('hash', 'sha') != 'sha':
        out.append(f' hash {p["hash"]}')
    out.append(f' authentication {p.get("authentication", "pre-share")}')
    if p.get('group', 1) != 1:
        out.append(f' group {p["group"]}')
    if p.get('lifetime', 86400) != 86400:
        out.append(f' lifetime {p["lifetime"]}')
    return out


def ike_proposal(p):
    q = policy_full(p)
    enc = q['encryption'] + (str(q['bits']) if q['encryption'] == 'aes' else '')
    return f'{enc}-{HASHES[q["hash"]]}-{GROUPS[q["group"]]}'


# ---- crypto isakmp key ----

def key_set(ip, args):
    """crypto isakmp key KEY address A.B.C.D [255.255.255.255]。address 0.0.0.0 0.0.0.0 は、どの相手にも使う鍵（NAT の背後の相手用）"""
    if len(args) < 3 or args[1].lower() != 'address':
        raise IpsecError('% Incomplete command.' if len(args) < 3 else BAD)
    wild = args[2] == '0.0.0.0'
    if wild and len(args) != 4:
        raise IpsecError('% Incomplete command.')
    if len(args) == 4 and args[3] != ('0.0.0.0' if wild else '255.255.255.255'):
        raise IpsecError('% Only a host address (mask 255.255.255.255) or 0.0.0.0 0.0.0.0 is supported')
    if len(args) > 4 or not re.fullmatch(r'[^\s"\\;{}]{1,128}', args[0]):
        raise IpsecError(BAD)
    ip.setdefault('keys', {})[_ip(args[2])] = args[0]


def key_del(ip, args):
    if len(args) < 3 or args[1].lower() != 'address':
        raise IpsecError('% Incomplete command.' if len(args) < 3 else BAD)
    ip.get('keys', {}).pop(_ip(args[2]), None)
    prune(ip)


# ---- crypto ipsec transform-set ----

def parse_transform(words):
    """esp-aes [128|192|256] esp-sha-hmac など。正規化した語の並びと (enc, auth)"""
    w = [x.lower() for x in words]
    if not w:
        raise IpsecError('% Incomplete command.')
    if w[0] not in ESP_ENC:
        raise IpsecError(BAD)
    norm, i = [w[0]], 1
    enc = {'esp-aes': 'aes128', 'esp-3des': '3des', 'esp-des': 'des'}[w[0]]
    if w[0] == 'esp-aes' and i < len(w) and w[i] in ('128', '192', '256'):
        enc = f'aes{w[i]}'
        norm.append(w[i])
        i += 1
    if i >= len(w):
        raise IpsecError('% Incomplete command.  (add an authentication transform, e.g. esp-sha-hmac)')
    if w[i] not in ESP_AUTH or i + 1 != len(w):
        raise IpsecError(BAD)
    norm.append(w[i])
    return norm, (enc, ESP_AUTH[w[i]])


def transform_new(ip, name, words):
    if not re.fullmatch(r'[\w.-]{1,32}', name):
        raise IpsecError(BAD)
    norm, _ = parse_transform(words)
    old = ip.setdefault('transform_sets', {}).get(name, {})
    ip['transform_sets'][name] = {'words': norm, 'mode': old.get('mode', 'tunnel')}


def transform_mode(ip, name, mode):
    if mode not in ('tunnel', 'transport'):
        raise IpsecError(BAD)
    ip['transform_sets'][name]['mode'] = mode


def transform_del(ip, name):
    ip.get('transform_sets', {}).pop(name, None)
    prune(ip)


def esp_proposal(ts, pfs=None):
    _, (enc, auth) = parse_transform(ts['words'])
    return f'{enc}-{auth}' + (f'-{GROUPS[pfs]}' if pfs else '')


def transform_lines(name, ts):
    out = ['crypto ipsec transform-set ' + name + ' ' + ' '.join(ts['words'])]
    if ts.get('mode', 'tunnel') != 'tunnel':
        out.append(f' mode {ts["mode"]}')
    return out


# ---- crypto map ----

def map_new(ip, name, seq):
    if not re.fullmatch(r'[\w.-]{1,32}', name):
        raise IpsecError(BAD)
    ip.setdefault('maps', {}).setdefault(name, {}).setdefault(str(_int(seq, 1, 65535)), {})
    return str(int(seq))


def map_del(ip, name, seq=None):
    if seq is None:
        ip.get('maps', {}).pop(name, None)
    else:
        ip.get('maps', {}).get(name, {}).pop(str(int(seq)), None)
    prune(ip)


def _common_cmd(ip, e, path, args, negate):
    """crypto map と crypto ipsec profile に共通の set 行。扱ったら True"""
    if path == ['set', 'transform-set']:
        if negate:
            e.pop('transform_sets', None)
        else:
            if not args or len(args) > 6:
                raise IpsecError('% Incomplete command.' if not args else BAD)
            for t in args:
                if t not in ip.get('transform_sets', {}):
                    raise IpsecError(f'% Transform set {t} not found')
            e['transform_sets'] = list(args)
    elif path == ['set', 'pfs']:
        if negate:
            e.pop('pfs', None)
        else:
            m = re.fullmatch(r'group(\d+)', args[0].lower()) if len(args) == 1 else None
            if not m or int(m.group(1)) not in GROUPS:
                raise IpsecError(BAD if args else '% Incomplete command.')
            e['pfs'] = int(m.group(1))
    elif path == ['set', 'ikev2-profile']:
        if negate:
            e.pop('ikev2_profile', None)
        else:
            if len(args) != 1:
                raise IpsecError('% Incomplete command.' if not args else BAD)
            e['ikev2_profile'] = args[0]
    elif path[:2] == ['set', 'security-association']:
        if negate:
            e.pop('lifetime', None)
        else:
            if len(args) != 1:
                raise IpsecError('% Incomplete command.' if not args else BAD)
            e['lifetime'] = _int(args[0], 120, 86400)
    else:
        return False
    return True


def map_cmd(ip, name, seq, path, args, negate=False):
    """path：['set','peer'] など。args：残りの語"""
    e = ip['maps'][name][str(seq)]
    if _common_cmd(ip, e, path, args, negate):
        return
    if path == ['set', 'peer']:
        if negate:
            e.pop('peer', None)
        else:
            if len(args) != 1:
                raise IpsecError('% Incomplete command.' if not args else BAD)
            e['peer'] = _ip(args[0])
    elif path == ['match', 'address']:
        if negate:
            e.pop('acl', None)
        else:
            if len(args) != 1:
                raise IpsecError('% Incomplete command.' if not args else BAD)
            e['acl'] = args[0]
    else:
        raise IpsecError(BAD)


# ---- crypto ipsec profile（tunnel protection で使う） ----

PROFILE_PATHS = (['set', 'transform-set'], ['set', 'pfs'], ['set', 'security-association', 'lifetime', 'seconds'], ['set', 'ikev2-profile'])


def profile_new(ip, name):
    if not re.fullmatch(r'[\w.-]{1,32}', name):
        raise IpsecError(BAD)
    ip.setdefault('profiles', {}).setdefault(name, {})


def profile_del(ip, name):
    ip.get('profiles', {}).pop(name, None)
    prune(ip)


def profile_cmd(ip, name, path, args, negate=False):
    if not _common_cmd(ip, ip['profiles'][name], path, args, negate):
        raise IpsecError(BAD)


def profile_lines(name, e):
    out = [f'crypto ipsec profile {name}']
    if e.get('transform_sets'):
        out.append(' set transform-set ' + ' '.join(e['transform_sets']))
    if e.get('pfs'):
        out.append(f' set pfs group{e["pfs"]}')
    if e.get('lifetime'):
        out.append(f' set security-association lifetime seconds {e["lifetime"]}')
    if e.get('ikev2_profile'):
        out.append(f' set ikev2-profile {e["ikev2_profile"]}')
    return out


# ---- interface Tunnel（tunnel source / destination / mode / protection） ----

def tunnel_set(t, words, negate=False):
    """interface の中の `tunnel …` の、tunnel の後ろの語。t：cfg['interfaces'][dev]['tunnel']"""
    if not words:
        raise IpsecError('% Incomplete command.')
    w = [x.lower() if i < 3 else x for i, x in enumerate(words)]
    if w[0] == 'source':
        if negate:
            t.pop('source', None)
        else:
            if len(words) != 2 or not (re.fullmatch(r'\d+\.\d+\.\d+\.\d+', words[1]) or ':' in words[1] or re.fullmatch(r'[A-Za-z][\w./-]{0,14}', words[1])):
                raise IpsecError('% Incomplete command.' if len(words) < 2 else BAD)
            t['source'] = _ip6(words[1]) if ':' in words[1] else (_ip(words[1]) if words[1][0].isdigit() else words[1])
    elif w[0] == 'destination':
        if negate:
            t.pop('destination', None)
        else:
            if len(words) != 2:
                raise IpsecError('% Incomplete command.' if len(words) < 2 else BAD)
            t['destination'] = _ip6(words[1]) if ':' in words[1] else _ip(words[1])
    elif w[0] == 'mode':
        if negate:
            t.pop('mode', None)
            t.pop('ipv6', None)
        elif w[1:] == ['gre', 'ip']:
            t.pop('mode', None)
            t.pop('ipv6', None)
        elif w[1:] == ['gre', 'ipv6']:
            t.pop('mode', None)
            t['ipv6'] = True   # GRE を IPv6 で運ぶ（外側が IPv6）
        elif w[1:] == ['ipsec', 'ipv4']:
            t['mode'] = 'ipsec'
        else:
            raise IpsecError(BAD if len(words) > 1 else '% Incomplete command.')
    elif w[0] == 'protection':
        if w[1:3] != ['ipsec', 'profile'] or (not negate and len(words) != 4):
            raise IpsecError(BAD)
        if negate:
            t.pop('profile', None)
        else:
            t['profile'] = words[3]
    else:
        raise IpsecError(BAD)


def tunnel_lines(t):
    out = []
    if t.get('source'):
        out.append(f' tunnel source {t["source"]}')
    if t.get('destination'):
        out.append(f' tunnel destination {t["destination"]}')
    if t.get('mode') == 'ipsec':
        out.append(' tunnel mode ipsec ipv4')
    elif t.get('ipv6') or ':' in (t.get('source') or '') or ':' in (t.get('destination') or ''):
        out.append(' tunnel mode gre ipv6')
    if t.get('profile'):
        out.append(f' tunnel protection ipsec profile {t["profile"]}')
    return out


def tunnel_specs(interfaces, addr_of, addr6_of=None):
    """cfg['interfaces'] の tunnel から、動かすトンネル {デバイス: {'local','destination','mode','profile','ipv6'}}。
    addr_of(source)：tunnel source（アドレスかインターフェース名）の IPv4 アドレス。引けないものは入れない。
    addr6_of(source)：IPv6 のトンネル（外側が IPv6）の送信元のアドレス。IPv6 のトンネルは、IPsec の保護（profile）・VTI には使えない"""
    out = {}
    for dev in sorted(interfaces):
        t = interfaces[dev].get('tunnel')
        if not t or not t.get('destination'):
            continue
        v6 = bool(t.get('ipv6')) or ':' in t['destination'] or ':' in (t.get('source') or '')
        if v6:
            local = (addr6_of or (lambda name: None))(t.get('source'))
            if not local or ':' not in t['destination']:
                continue
            out[dev] = {'local': local, 'destination': t['destination'], 'mode': None, 'profile': None, 'ipv6': True}
            continue
        local = addr_of(t.get('source'))
        if not local or ':' in t['destination']:
            continue
        out[dev] = {'local': local, 'destination': t['destination'], 'mode': t.get('mode'), 'profile': t.get('profile'), 'ipv6': False}
    return out


def tunnel_if_id(dev):
    """VTI（xfrm インターフェース）の if_id。名前から決める（0 は使えない）"""
    import zlib
    return (zlib.crc32(dev.encode()) & 0x3fffffff) or 1


def map_lines(name, seq, e):
    out = [f'crypto map {name} {seq} ipsec-isakmp']
    if e.get('peer'):
        out.append(f' set peer {e["peer"]}')
    if e.get('transform_sets'):
        out.append(' set transform-set ' + ' '.join(e['transform_sets']))
    if e.get('pfs'):
        out.append(f' set pfs group{e["pfs"]}')
    if e.get('lifetime'):
        out.append(f' set security-association lifetime seconds {e["lifetime"]}')
    if e.get('ikev2_profile'):
        out.append(f' set ikev2-profile {e["ikev2_profile"]}')
    if e.get('acl'):
        out.append(f' match address {e["acl"]}')
    return out


def config_lines(ip):
    """running-config のグローバルな行"""
    out = []
    for prio in sorted(ip.get('policies', {}), key=int):
        out += policy_lines(prio, ip['policies'][prio]) + ['!']
    for addr in sorted(ip.get('keys', {}), key=lambda a: int(ipaddress.IPv4Address(a))):
        out.append(f'crypto isakmp key {ip["keys"][addr]} address {addr}' + (' 0.0.0.0' if addr == '0.0.0.0' else ''))
    if ip.get('keys'):
        out.append('!')
    out += pki_global_lines(ip)
    for name in sorted(ip.get('transform_sets', {})):
        out += transform_lines(name, ip['transform_sets'][name]) + ['!']
    out += block_lines(ip)
    for name in sorted(ip.get('profiles', {})):
        out += profile_lines(name, ip['profiles'][name]) + ['!']
    for name in sorted(ip.get('maps', {})):
        for seq in sorted(ip['maps'][name], key=int):
            out += map_lines(name, seq, ip['maps'][name][seq]) + ['!']
    return out


class ConfigReader:
    """running-config（frr.conf）の crypto の行を読み戻す。feed(行) は、読んだら True。インデントの行は in_block の間だけ"""

    def __init__(self, ip):
        self.ip = ip
        self.block = None   # ('policy', prio) | ('transform', name) | ('map', name, seq) | ('blocks',)
        self.blocks = BlockReader(ip)

    @property
    def in_block(self):
        return self.block is not None

    def end(self):
        self.block = None
        self.blocks.kind = None

    def feed(self, line):
        s = line.rstrip()
        try:
            if s.startswith(' '):
                if self.block == ('blocks',):
                    return self.blocks.feed_inner(s)
                return self._inner(s.split())
            self.block = None
            self.blocks.kind = None
            w = s.split()
            if w[:1] == ['crypto'] and self.blocks.feed_top(w):
                self.block = ('blocks',)
            elif s.startswith('crypto isakmp policy ') and len(w) == 4:
                self.block = ('policy', policy_new(self.ip, w[3]))
            elif s.startswith('crypto isakmp key '):
                key_set(self.ip, w[3:])
            elif pki_read_global(self.ip, w):
                pass
            elif s.startswith('crypto ipsec transform-set ') and len(w) >= 4:
                transform_new(self.ip, w[3], w[4:])
                self.block = ('transform', w[3])
            elif s.startswith('crypto ipsec profile ') and len(w) == 4:
                profile_new(self.ip, w[3])
                self.block = ('profile', w[3])
            elif s.startswith('crypto map ') and len(w) == 5 and w[4] == 'ipsec-isakmp':
                self.block = ('map', w[2], map_new(self.ip, w[2], w[3]))
            else:
                return False
        except IpsecError:
            self.block = None
        return True

    def _inner(self, w):
        if not self.block or not w:
            return False
        try:
            if self.block[0] == 'policy':
                policy_set(self.ip, self.block[1], w[0], w[1:])
            elif self.block[0] == 'transform' and w[0] == 'mode' and len(w) == 2:
                transform_mode(self.ip, self.block[1], w[1])
            elif self.block[0] == 'profile':
                path = next((p for p in PROFILE_PATHS if w[:len(p)] == p), None)
                if path:
                    profile_cmd(self.ip, self.block[1], path, w[len(path):])
            elif self.block[0] == 'map':
                path = next((p for p in MAP_PATHS if w[:len(p)] == p), None)
                if path:
                    map_cmd(self.ip, self.block[1], self.block[2], path, w[len(path):])
        except IpsecError:
            pass
        return True


# ---- IKEv2（crypto ikev2 proposal / policy / keyring / profile）と、IKEv1 の攻撃モード（crypto isakmp peer） ----
# 設定（cfg['ipsec']）：
#   'ikev2': {'proposals': {名前: {'encryption': 'aes-cbc-256', 'integrity': 'sha256', 'group': 14}}, 'policies': {名前: {'proposals': [名前, …]}},
#             'keyrings': {名前: {'peers': {名前: {'address': ip, 'key': 文字列}}}}, 'profiles': {名前: {'match': ip, 'local_id': ip, 'keyring': 名前, 'auth_local': True, 'auth_remote': True}}}
#   'peers': {アドレス: {'aggressive': True, 'password': 文字列, 'client_endpoint': ip}}      ← crypto isakmp peer address A
# crypto map のエントリ・crypto ipsec profile の 'ikev2_profile': 名前（set ikev2-profile）
IKEV2_ENC = {'aes-cbc-128': 'aes128', 'aes-cbc-192': 'aes192', 'aes-cbc-256': 'aes256', '3des': '3des'}
IKEV2_INTEG = {'md5': 'md5', 'sha1': 'sha1', 'sha256': 'sha256', 'sha384': 'sha384', 'sha512': 'sha512'}
IKEV2_DEFAULT_PROPOSALS = ['aes256-sha256-modp2048', 'aes128-sha1-modp1024']

# 種類 → 入る行（enter）、プロンプトの名前、そのモードの中の行（path と help）、親のモード
BLOCKS = {
    'ikev2-proposal': {'enter': ['crypto', 'ikev2', 'proposal'], 'prompt': 'config-ikev2-proposal',
                       'paths': {('encryption',): 'Set encryption algorithm(s) for proposal', ('integrity',): 'Set integrity hash algorithm(s) for proposal',
                                 ('group',): 'Set the Diffie-Hellman group(s)'}},
    'ikev2-policy': {'enter': ['crypto', 'ikev2', 'policy'], 'prompt': 'config-ikev2-policy', 'paths': {('proposal',): 'Specify proposal(s)'}},
    'ikev2-keyring': {'enter': ['crypto', 'ikev2', 'keyring'], 'prompt': 'config-ikev2-keyring', 'paths': {('peer',): 'Specify a peer (enters its configuration)'}},
    'ikev2-peer': {'enter': None, 'prompt': 'config-ikev2-keyring-peer', 'paths': {('address',): 'Specify the peer IP address', ('pre-shared-key',): 'Specify the pre-shared key'}},
    'ikev2-profile': {'enter': ['crypto', 'ikev2', 'profile'], 'prompt': 'config-ikev2-profile',
                      'paths': {('match', 'identity', 'remote', 'address'): 'Match the remote peer by its address',
                                ('identity', 'local', 'address'): 'Use this address as the local IKE identity',
                                ('authentication', 'local', 'pre-share'): 'Authenticate ourselves with the pre-shared key',
                                ('authentication', 'remote', 'pre-share'): 'Expect the peer to authenticate with the pre-shared key',
                                ('authentication', 'local', 'rsa-sig'): 'Authenticate ourselves with a certificate',
                                ('authentication', 'remote', 'rsa-sig'): 'Expect the peer to authenticate with a certificate',
                                ('pki', 'trustpoint'): 'Use this trustpoint (certificate and key) for rsa-sig',
                                ('keyring', 'local'): 'Use this keyring for the pre-shared keys'}},
    'pki-trustpoint': {'enter': ['crypto', 'pki', 'trustpoint'], 'prompt': 'ca-trustpoint',
                       'paths': {('enrollment', 'url'): 'Enrollment URL of the CA (http://A.B.C.D)', ('subject-name',): 'Subject name for the certificate (CN=…)',
                                 ('rsakeypair',): 'Name of the RSA key pair to use', ('revocation-check',): 'Revocation checking (only none)'}},
    'pki-server': {'enter': ['crypto', 'pki', 'server'], 'prompt': 'cs-server',
                   'paths': {('issuer-name',): 'CA issuer name (CN=…)', ('grant', 'auto'): 'Grant every certificate request automatically',
                             ('lifetime', 'certificate'): 'Lifetime of issued certificates (days)', ('shutdown',): 'Disable the CA server (no shutdown creates the CA and starts it)'}},
    'isakmp-peer': {'enter': ['crypto', 'isakmp', 'peer', 'address'], 'prompt': 'config-isakmp-peer',
                    'paths': {('set', 'aggressive-mode', 'password'): 'Password (pre-shared key) for aggressive mode',
                              ('set', 'aggressive-mode', 'client-endpoint', 'ipv4-address'): 'Use this address as the aggressive-mode identity'}},
}
BLOCK_STORE = {'ikev2-proposal': ('ikev2', 'proposals'), 'ikev2-policy': ('ikev2', 'policies'), 'ikev2-keyring': ('ikev2', 'keyrings'),
               'ikev2-profile': ('ikev2', 'profiles'), 'pki-trustpoint': ('pki', 'trustpoints'), 'pki-server': ('pki', 'servers')}


def _ikev2(ip):
    return ip.setdefault('ikev2', {})


def block_enter(ip, kind, name, parent=None):
    """ブロックを作る（あれば開く）。返すのは、そのモードの状況（名前など）。parent：keyring の中の peer の時の keyring 名"""
    if kind == 'isakmp-peer':
        name = _ip(name)
        ip.setdefault('peers', {}).setdefault(name, {})
        return {'name': name}
    if kind == 'ikev2-peer':
        if not re.fullmatch(r'[\w.-]{1,32}', name):
            raise IpsecError(BAD)
        _ikev2(ip)['keyrings'][parent].setdefault('peers', {}).setdefault(name, {})
        return {'name': parent, 'peer': name}
    if not re.fullmatch(r'[\w.-]{1,32}', name):
        raise IpsecError(BAD)
    top, key = BLOCK_STORE[kind]
    ip.setdefault(top, {}).setdefault(key, {}).setdefault(name, {})
    if kind == 'pki-server':
        ip['pki']['servers'][name].setdefault('enabled', False)
    return {'name': name}


def block_del(ip, kind, name):
    if kind == 'isakmp-peer':
        ip.get('peers', {}).pop(name, None)
    else:
        top, key = BLOCK_STORE[kind]
        ip.get(top, {}).get(key, {}).pop(name, None)
    prune(ip)


def block_cmd(ip, kind, ctx, path, args, negate=False):
    """ブロックの中の1行。path：BLOCKS[kind]['paths'] の合った path（タプルを list にしたもの）"""
    path = tuple(path)
    if kind == 'ikev2-proposal':
        e = _ikev2(ip)['proposals'][ctx['name']]
        key = path[0]
        if negate:
            e.pop(key, None)
        elif key == 'encryption':
            if not args or any(a not in IKEV2_ENC for a in args):
                raise IpsecError(BAD if args else '% Incomplete command.')
            e[key] = list(args)
        elif key == 'integrity':
            if not args or any(a not in IKEV2_INTEG for a in args):
                raise IpsecError(BAD if args else '% Incomplete command.')
            e[key] = list(args)
        elif key == 'group':
            if not args or any(not a.isdigit() or int(a) not in GROUPS for a in args):
                raise IpsecError(BAD if args else '% Incomplete command.')
            e[key] = [int(a) for a in args]
    elif kind == 'ikev2-policy':
        e = _ikev2(ip)['policies'][ctx['name']]
        if negate:
            e.pop('proposals', None)
        else:
            if not args:
                raise IpsecError('% Incomplete command.')
            for a in args:
                if a not in _ikev2(ip).get('proposals', {}):
                    raise IpsecError(f'% IKEv2 proposal {a} not found')
            e['proposals'] = list(args)
    elif kind == 'ikev2-keyring':
        if path == ('peer',):
            if negate:
                _ikev2(ip)['keyrings'][ctx['name']].get('peers', {}).pop(args[0] if args else '', None)
            else:
                raise IpsecError('% Use "peer NAME" to enter the peer')   # 入るのは、モードの側が block_enter を呼ぶ
    elif kind == 'ikev2-peer':
        e = _ikev2(ip)['keyrings'][ctx['name']]['peers'][ctx['peer']]
        if path == ('address',):
            if negate:
                e.pop('address', None)
            else:
                if len(args) != 1:
                    raise IpsecError('% Incomplete command.' if not args else BAD)
                e['address'] = _ip(args[0])
        else:
            if negate:
                e.pop('key', None)
            else:
                if len(args) != 1 or not re.fullmatch(r'[^\s"\;{}]{1,128}', args[0]):
                    raise IpsecError('% Incomplete command.' if not args else BAD)
                e['key'] = args[0]
    elif kind == 'pki-trustpoint':
        e = ip['pki']['trustpoints'][ctx['name']]
        if path[0] == 'enrollment':
            if negate:
                e.pop('url', None)
            else:
                if len(args) != 1 or not re.fullmatch(r'http://[\w.-]+(:\d{1,5})?', args[0]):
                    raise IpsecError('% Incomplete command.' if not args else '% Only an http://A.B.C.D URL is supported')
                e['url'] = args[0]
        elif path[0] == 'subject-name':
            if negate:
                e.pop('subject', None)
            else:
                text = ' '.join(args)
                if not text or not re.fullmatch(r'[\w=,. @/-]{1,200}', text):
                    raise IpsecError('% Incomplete command.' if not args else BAD)
                e['subject'] = text
        elif path[0] == 'rsakeypair':
            if negate:
                e.pop('key', None)
            else:
                if len(args) != 1 or not re.fullmatch(r'[\w.-]{1,32}', args[0]):
                    raise IpsecError('% Incomplete command.' if not args else BAD)
                e['key'] = args[0]
        elif path[0] == 'revocation-check':
            if not negate and args != ['none']:
                raise IpsecError('% Only "revocation-check none" is supported')
    elif kind == 'pki-server':
        e = ip['pki']['servers'][ctx['name']]
        if path[0] == 'issuer-name':
            if negate:
                e.pop('issuer', None)
            else:
                text = ' '.join(args)
                if not text or not re.fullmatch(r'[\w=,. @/-]{1,200}', text):
                    raise IpsecError('% Incomplete command.' if not args else BAD)
                e['issuer'] = text
        elif path[0] == 'grant':
            pass   # auto だけ。何もしない（既定）
        elif path[0] == 'lifetime':
            if negate:
                e.pop('lifetime', None)
            else:
                if len(args) != 1:
                    raise IpsecError('% Incomplete command.' if not args else BAD)
                e['lifetime'] = _int(args[0], 1, 3650)
        elif path[0] == 'shutdown':
            if negate:
                ca_enable(ip, ctx['name'])
            else:
                e['enabled'] = False
    elif kind == 'ikev2-profile':
        e = _ikev2(ip)['profiles'][ctx['name']]
        if path[0] == 'pki':
            if negate:
                e.pop('trustpoint', None)
            else:
                if len(args) != 1:
                    raise IpsecError('% Incomplete command.' if not args else BAD)
                e['trustpoint'] = args[0]
        elif path[0] == 'match':
            if negate:
                e.pop('match', None)
            else:
                if not args or len(args) > 2 or (len(args) == 2 and args[1] != '255.255.255.255'):
                    raise IpsecError('% Incomplete command.' if not args else '% Only a host address (mask 255.255.255.255) is supported')
                e['match'] = _ip(args[0])
        elif path[0] == 'identity':
            if negate:
                e.pop('local_id', None)
            else:
                if len(args) != 1:
                    raise IpsecError('% Incomplete command.' if not args else BAD)
                e['local_id'] = _ip(args[0])
        elif path[0] == 'authentication':
            if args:
                raise IpsecError(BAD)
            if negate:
                e.pop('auth_' + path[1], None)
            else:
                e['auth_' + path[1]] = path[2]
        elif path[0] == 'keyring':
            if negate:
                e.pop('keyring', None)
            else:
                if len(args) != 1:
                    raise IpsecError('% Incomplete command.' if not args else BAD)
                e['keyring'] = args[0]
    elif kind == 'isakmp-peer':
        e = ip['peers'][ctx['name']]
        if path[2] == 'password':
            if negate:
                e.pop('password', None)
                e.pop('aggressive', None) if not e.get('client_endpoint') else None
            else:
                if len(args) != 1 or not re.fullmatch(r'[^\s"\;{}]{1,128}', args[0]):
                    raise IpsecError('% Incomplete command.' if not args else BAD)
                e['password'] = args[0]
                e['aggressive'] = True
        else:
            if negate:
                e.pop('client_endpoint', None)
                e.pop('aggressive', None) if not e.get('password') else None
            else:
                if len(args) != 1:
                    raise IpsecError('% Incomplete command.' if not args else BAD)
                e['client_endpoint'] = _ip(args[0])
                e['aggressive'] = True
    else:
        raise IpsecError(BAD)


def ikev2_proposal_strings(ip, profile_names=None):
    """IKEv2 の提案（swanctl の proposals 用）。policy の proposal の、暗号×ハッシュ×group の組み合わせ。無ければ既定"""
    v2 = ip.get('ikev2', {})
    out = []
    for pol in sorted(v2.get('policies', {})):
        for pname in v2['policies'][pol].get('proposals', []):
            p = v2.get('proposals', {}).get(pname, {})
            encs = [IKEV2_ENC[x] for x in p.get('encryption', ['aes-cbc-256']) if x in IKEV2_ENC]
            ints = [IKEV2_INTEG[x] for x in p.get('integrity', ['sha256'])]
            grps = [GROUPS[x] for x in p.get('group', [14]) if x in GROUPS]
            for e in encs:
                for i in ints:
                    for g in grps:
                        if f'{e}-{i}-{g}' not in out:
                            out.append(f'{e}-{i}-{g}')
    return out or list(IKEV2_DEFAULT_PROPOSALS)


def ikev2_for(ip, profile):
    """ikev2 profile の中身を、接続に使う形にする。{'match', 'local_id', 'key'(相手の PSK), 'keyring'}。使えない（認証・keyring が無い）なら None"""
    v2 = ip.get('ikev2', {})
    e = v2.get('profiles', {}).get(profile or '')
    if not e or not e.get('auth_local') or not e.get('auth_remote') or not e.get('match'):
        return None
    if e['auth_local'] == 'rsa-sig' or e['auth_remote'] == 'rsa-sig':
        if e['auth_local'] != e['auth_remote'] or not trustpoint_ready(ip, e.get('trustpoint')):
            return None   # 証明書は、両方向とも rsa-sig で、証明書と鍵と CA の証明書がそろった trustpoint が要る
        return {'match': e['match'], 'local_id': None, 'key': None, 'trustpoint': e['trustpoint']}
    ring = v2.get('keyrings', {}).get(e.get('keyring', ''), {})
    key = next((p.get('key') for p in ring.get('peers', {}).values() if p.get('address') == e['match'] and p.get('key')), None)
    if not key:
        return None
    return {'match': e['match'], 'local_id': e.get('local_id'), 'key': key}


def block_lines(ip):
    out = []
    v2 = ip.get('ikev2', {})
    for name in sorted(v2.get('proposals', {})):
        e = v2['proposals'][name]
        out.append(f'crypto ikev2 proposal {name}')
        for k in ('encryption', 'integrity'):
            if e.get(k):
                out.append(f' {k} ' + ' '.join(e[k]))
        if e.get('group'):
            out.append(' group ' + ' '.join(str(x) for x in e['group']))
        out.append('!')
    for name in sorted(v2.get('policies', {})):
        out.append(f'crypto ikev2 policy {name}')
        if v2['policies'][name].get('proposals'):
            out.append(' proposal ' + ' '.join(v2['policies'][name]['proposals']))
        out.append('!')
    for name in sorted(v2.get('keyrings', {})):
        out.append(f'crypto ikev2 keyring {name}')
        for pn in sorted(v2['keyrings'][name].get('peers', {})):
            pe = v2['keyrings'][name]['peers'][pn]
            out.append(f' peer {pn}')
            if pe.get('address'):
                out.append(f'  address {pe["address"]}')
            if pe.get('key'):
                out.append(f'  pre-shared-key {pe["key"]}')
        out.append('!')
    for name in sorted(v2.get('profiles', {})):
        e = v2['profiles'][name]
        out.append(f'crypto ikev2 profile {name}')
        if e.get('match'):
            out.append(f' match identity remote address {e["match"]} 255.255.255.255')
        if e.get('local_id'):
            out.append(f' identity local address {e["local_id"]}')
        if e.get('auth_remote'):
            out.append(f' authentication remote {e["auth_remote"] if isinstance(e["auth_remote"], str) else "pre-share"}')
        if e.get('auth_local'):
            out.append(f' authentication local {e["auth_local"] if isinstance(e["auth_local"], str) else "pre-share"}')
        if e.get('trustpoint'):
            out.append(f' pki trustpoint {e["trustpoint"]}')
        if e.get('keyring'):
            out.append(f' keyring local {e["keyring"]}')
        out.append('!')
    pk = ip.get('pki', {})
    for name in sorted(pk.get('trustpoints', {})):
        e = pk['trustpoints'][name]
        out.append(f'crypto pki trustpoint {name}')
        if e.get('url'):
            out.append(f' enrollment url {e["url"]}')
        if e.get('subject'):
            out.append(f' subject-name {e["subject"]}')
        if e.get('key'):
            out.append(f' rsakeypair {e["key"]}')
        out.append(' revocation-check none')
        out.append('!')
    for name in sorted(pk.get('servers', {})):
        e = pk['servers'][name]
        out.append(f'crypto pki server {name}')
        if e.get('issuer'):
            out.append(f' issuer-name {e["issuer"]}')
        out.append(' grant auto')
        if e.get('lifetime'):
            out.append(f' lifetime certificate {e["lifetime"]}')
        out.append(' no shutdown' if e.get('enabled') else ' shutdown')
        out.append('!')
    for addr in sorted(ip.get('peers', {}), key=lambda a: int(ipaddress.IPv4Address(a))):
        e = ip['peers'][addr]
        out.append(f'crypto isakmp peer address {addr}')
        if e.get('password'):
            out.append(f' set aggressive-mode password {e["password"]}')
        if e.get('client_endpoint'):
            out.append(f' set aggressive-mode client-endpoint ipv4-address {e["client_endpoint"]}')
        out.append('!')
    return out


class BlockReader:
    """running-config の IKEv2・isakmp peer のブロックを読み戻す（ConfigReader から呼ぶ）"""

    def __init__(self, ip):
        self.ip = ip
        self.kind = None
        self.ctx = None

    def feed_top(self, w):
        for kind, b in BLOCKS.items():
            h = b['enter']
            if h and w[:len(h)] == h and len(w) == len(h) + 1:
                self.kind, self.ctx = kind, block_enter(self.ip, kind, w[len(h)])
                return True
        return False

    def feed_inner(self, line):
        w = line.split()
        if not self.kind or not w:
            return False
        indent = len(line) - len(line.lstrip())
        try:
            if self.kind == 'ikev2-keyring' and w[0] == 'peer' and len(w) == 2 and indent == 1:
                self.ctx = block_enter(self.ip, 'ikev2-peer', w[1], parent=self.ctx['name'])
                self.kind = 'ikev2-peer'
                return True
            if self.kind == 'ikev2-peer' and indent == 1 and w[0] == 'peer' and len(w) == 2:
                self.ctx = block_enter(self.ip, 'ikev2-peer', w[1], parent=self.ctx['name'])
                return True
            neg = w[0] == 'no'
            if neg:
                w = w[1:]
            for path in BLOCKS[self.kind]['paths']:
                if tuple(w[:len(path)]) == path:
                    block_cmd(self.ip, self.kind, self.ctx, path, w[len(path):], negate=neg)
                    break
        except (IpsecError, KeyError):
            pass
        return True


# ---- 証明書（crypto key / crypto pki）。認証は rsa-sig。CA は FNL のルーター・L3 スイッチが務められる（crypto pki server） ----
# 設定（cfg['ipsec']['pki']）：
#   'keys': {ラベル: base64(PEM の秘密鍵)}                          ← crypto key generate rsa label L
#   'trustpoints': {名前: {'url': 'http://A', 'subject': 'CN=r1', 'key': ラベル, 'ca': base64(PEM), 'cert': base64(PEM)}}
#   'servers': {名前: {'issuer': 'CN=…', 'lifetime': 日, 'enabled': bool, 'key': base64(PEM), 'ca': base64(PEM)}}
# 実機とは違い、秘密鍵と証明書も、設定（running-config・frr.conf）に持つ（ラボの保存・スナップショットで残すため）
import base64


def _pki_run(args, files=None):
    """pki（strongSwan の道具）を動かして、標準出力を返す。args の {d} は、files を置いた一時ディレクトリ"""
    import os
    import subprocess
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        for name, text in (files or {}).items():
            path = os.path.join(d, name)
            with open(path, 'w') as f:
                f.write(text)
            os.chmod(path, 0o600)
        r = subprocess.run(['pki'] + [a.replace('{d}', d) for a in args], capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        raise IpsecError('% ' + ((r.stderr or r.stdout).strip().splitlines() or ['pki failed'])[-1])
    return r.stdout


PKI = _pki_run   # テストでは差し替える
HTTP = None      # テストでは差し替える。HTTP(method, url, body) → 本文


def _b64(text):
    return base64.b64encode(text.encode()).decode()


def _unb64(text):
    return base64.b64decode(text.encode()).decode()


def _label(text):
    if not re.fullmatch(r'[\w.-]{1,32}', text):
        raise IpsecError(BAD)
    return text


def _http(method, url, body=None):
    if HTTP:
        return HTTP(method, url, body)
    import urllib.request
    req = urllib.request.Request(url, data=body.encode() if body is not None else None, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.read().decode()
    except Exception as e:
        raise IpsecError(f'% Could not reach the CA: {e}')


def key_generate(ip, args):
    """crypto key generate rsa [label L] [modulus N]"""
    if not args or args[0].lower() != 'rsa':
        raise IpsecError('% Incomplete command.' if not args else BAD)
    label, bits, i = 'fnl', 2048, 1
    while i < len(args):
        if args[i] == 'label' and i + 1 < len(args):
            label, i = _label(args[i + 1]), i + 2
        elif args[i] == 'modulus' and i + 1 < len(args):
            bits, i = _int(args[i + 1], 1024, 4096), i + 2
        else:
            raise IpsecError(BAD)
    pem = PKI(['--gen', '--type', 'rsa', '--size', str(bits), '--outform', 'pem'])
    ip.setdefault('pki', {}).setdefault('keys', {})[label] = _b64(pem)
    return f'% Generating {bits} bit RSA keys, keys will be non-exportable...\n[OK] (key name: {label})'


def key_zeroize(ip, args):
    """crypto key zeroize rsa [label L]"""
    if not args or args[0].lower() != 'rsa':
        raise IpsecError('% Incomplete command.' if not args else BAD)
    keys = ip.get('pki', {}).get('keys', {})
    if len(args) == 3 and args[1] == 'label':
        if args[2] not in keys:
            raise IpsecError(f'% Key pair {args[2]} not found')
        keys.pop(args[2])
    elif len(args) == 1:
        keys.clear()
    else:
        raise IpsecError(BAD)
    prune(ip)


def pki_global_lines(ip):
    """running-config のグローバルな行（鍵と証明書。FNL は、これらも設定に持つ）"""
    out = []
    pk = ip.get('pki', {})
    for label in sorted(pk.get('keys', {})):
        out.append(f'crypto key rsa {label} {pk["keys"][label]}')
    for name in sorted(pk.get('trustpoints', {})):
        e = pk['trustpoints'][name]
        for k, word in (('ca', 'ca'), ('cert', 'certificate')):
            if e.get(k):
                out.append(f'crypto pki certificate {name} {word} {e[k]}')
    for name in sorted(pk.get('servers', {})):
        e = pk['servers'][name]
        for k in ('key', 'ca'):
            if e.get(k):
                out.append(f'crypto pki server {name} {k} {e[k]}')
    if out:
        out.append('!')
    return out


def pki_read_global(ip, w):
    """crypto key rsa L B64 / crypto pki certificate TP ca|certificate B64 / crypto pki server N key|ca B64 を読み戻す。読めたら True"""
    if len(w) == 5 and w[:3] == ['crypto', 'key', 'rsa']:
        ip.setdefault('pki', {}).setdefault('keys', {})[w[3]] = w[4]
        return True
    if len(w) == 6 and w[:3] == ['crypto', 'pki', 'certificate'] and w[4] in ('ca', 'certificate'):
        ip.setdefault('pki', {}).setdefault('trustpoints', {}).setdefault(w[3], {})['ca' if w[4] == 'ca' else 'cert'] = w[5]
        return True
    if len(w) == 6 and w[:3] == ['crypto', 'pki', 'server'] and w[4] in ('key', 'ca'):
        e = ip.setdefault('pki', {}).setdefault('servers', {}).setdefault(w[3], {'enabled': False})
        e[w[4]] = w[5]
        return True
    return False


def trustpoint_ready(ip, name):
    """証明書認証に使える trustpoint か（鍵・自分の証明書・CA の証明書がそろっている）"""
    pk = ip.get('pki', {})
    e = pk.get('trustpoints', {}).get(name or '')
    return bool(e and e.get('key') in pk.get('keys', {}) and e.get('cert') and e.get('ca'))


def default_trustpoint(ip):
    """IKEv1 の rsa-sig に使う trustpoint（そろっているものの先頭）"""
    return next((n for n in sorted(ip.get('pki', {}).get('trustpoints', {})) if trustpoint_ready(ip, n)), None)


def ca_enable(ip, name):
    """crypto pki server の no shutdown：CA の鍵と自己署名の証明書を、なければ作って、動かす"""
    e = ip['pki']['servers'][name]
    if not e.get('key') or not e.get('ca'):
        key = PKI(['--gen', '--type', 'rsa', '--size', '2048', '--outform', 'pem'])
        dn = e.get('issuer') or f'CN={name}'
        ca = PKI(['--self', '--ca', '--type', 'rsa', '--in', '{d}/ca.key', '--dn', dn, '--lifetime', '3650', '--outform', 'pem'], {'ca.key': key})
        e['key'], e['ca'] = _b64(key), _b64(ca)
    e['enabled'] = True


def ca_sign(ip, name, csr):
    """証明書の要求（PEM）に署名して、証明書（PEM）を返す"""
    e = ip.get('pki', {}).get('servers', {}).get(name)
    if not e or not e.get('enabled') or not e.get('key') or not e.get('ca'):
        raise IpsecError('% The CA server is not running')
    return PKI(['--issue', '--cacert', '{d}/ca.pem', '--cakey', '{d}/ca.key', '--type', 'pkcs10', '--in', '{d}/req.pem',
                '--lifetime', str(e.get('lifetime', 365)), '--outform', 'pem'], {'ca.pem': _unb64(e['ca']), 'ca.key': _unb64(e['key']), 'req.pem': csr})


def _tp(ip, name):
    e = ip.get('pki', {}).get('trustpoints', {}).get(name)
    if not e:
        raise IpsecError(f'% Trustpoint {name} not found')
    return e


def pki_authenticate(ip, name):
    """crypto pki authenticate TP：CA の証明書を、enrollment url から取る"""
    e = _tp(ip, name)
    if not e.get('url'):
        raise IpsecError('% Set "enrollment url http://A.B.C.D" in the trustpoint first')
    pem = _http('GET', e['url'] + '/ca.pem')
    info = PKI(['--print', '--in', '{d}/ca.pem'], {'ca.pem': pem})
    e['ca'] = _b64(pem)
    subject = next((x.split('"')[1] for x in info.splitlines() if x.strip().startswith('subject:') and '"' in x), '')
    return f'Certificate has the following attributes:\n   Subject: {subject}\n% Certificate accepted.'


def pki_enroll(ip, name):
    """crypto pki enroll TP：要求を作って CA に送り、証明書を受け取る"""
    e = _tp(ip, name)
    if not e.get('url'):
        raise IpsecError('% Set "enrollment url http://A.B.C.D" in the trustpoint first')
    if not e.get('ca'):
        raise IpsecError('% Authenticate the CA first (crypto pki authenticate)')
    if not e.get('key') or e['key'] not in ip.get('pki', {}).get('keys', {}):
        raise IpsecError('% Generate the RSA key pair first (crypto key generate rsa label …) and set "rsakeypair" in the trustpoint')
    if not e.get('subject'):
        raise IpsecError('% Set "subject-name CN=…" in the trustpoint first')
    key = _unb64(ip['pki']['keys'][e['key']])
    csr = PKI(['--req', '--type', 'rsa', '--in', '{d}/key.pem', '--dn', e['subject'], '--outform', 'pem'], {'key.pem': key})
    cert = _http('POST', e['url'] + '/enroll', csr)
    PKI(['--verify', '--in', '{d}/cert.pem', '--cacert', '{d}/ca.pem'], {'cert.pem': cert, 'ca.pem': _unb64(e['ca'])})
    e['cert'] = _b64(cert)
    return '% Start certificate enrollment ..\n% The certificate request was sent to the CA.\n% The certificate has been granted by the CA.'


def _cert_info(pem):
    info = PKI(['--print', '--in', '{d}/c.pem'], {'c.pem': pem})
    pick = lambda key: next((x.split('"')[1] for x in info.splitlines() if x.strip().startswith(key + ':') and '"' in x), '')
    serial = next((x.split(':', 1)[1].strip() for x in info.splitlines() if x.strip().startswith('serial:')), '')
    after = next((x.strip().replace('not after', '').strip().split(', ')[0] for x in info.splitlines() if 'not after' in x), '')
    return {'subject': pick('subject'), 'issuer': pick('issuer'), 'serial': serial, 'after': after}


def show_pki_trustpoints(ip):
    pk = ip.get('pki', {})
    out = []
    for name in sorted(pk.get('trustpoints', {})):
        e = pk['trustpoints'][name]
        out += [f'Trustpoint {name}:', f'    Subject Name: {e.get("subject", "(not set)")}', f'    Enrollment URL: {e.get("url", "(not set)")}',
                f'    RSA key pair: {e.get("key", "(not set)")}', f'    CA certificate: {"installed" if e.get("ca") else "not installed"}',
                f'    Router certificate: {"installed" if e.get("cert") else "not installed"}', '']
    return '\n'.join(out).rstrip('\n')


def show_pki_certificates(ip):
    pk = ip.get('pki', {})
    out = []
    for name in sorted(pk.get('trustpoints', {})):
        e = pk['trustpoints'][name]
        for k, title in (('cert', 'Certificate'), ('ca', 'CA Certificate')):
            if not e.get(k):
                continue
            try:
                c = _cert_info(_unb64(e[k]))
            except IpsecError:
                continue
            out += [title, '  Status: Available', f'  Certificate Serial Number: {c["serial"]}', f'  Subject: {c["subject"]}', f'  Issuer: {c["issuer"]}',
                    f'  Valid until: {c["after"]}', f'  Associated Trustpoints: {name}', '']
    return '\n'.join(out).rstrip('\n')


def show_mypubkey(ip):
    pk = ip.get('pki', {})
    out = []
    for label in sorted(pk.get('keys', {})):
        try:
            pub = PKI(['--pub', '--in', '{d}/key.pem', '--outform', 'pem'], {'key.pem': _unb64(pk['keys'][label])})
        except IpsecError:
            continue
        body = [x for x in pub.splitlines() if not x.startswith('-----')]
        out += [f'Key name: {label}', ' Key type: RSA KEYS', ' Storage Device: private-config', ' Usage: General Purpose Key', ' Key is not exportable.', ' Key Data:'] + ['  ' + x for x in body] + ['']
    return '\n'.join(out).rstrip('\n')


def show_pki_server(ip):
    pk = ip.get('pki', {})
    out = []
    for name in sorted(pk.get('servers', {})):
        e = pk['servers'][name]
        out += [f'Certificate Server {name}:', f'    Status: {"enabled" if e.get("enabled") else "disabled"}', f'    Issuer name: {e.get("issuer") or "CN=" + name}',
                '    Granting mode is: auto', f'    Certificate lifetime: {e.get("lifetime", 365)} days']
        if e.get('ca'):
            try:
                c = _cert_info(_unb64(e['ca']))
                out.append(f'    CA certificate expiration timer: {c["after"]}')
            except IpsecError:
                pass
        out.append('')
    return '\n'.join(out).rstrip('\n')


def credential_files(ip):
    """charon に読ませる鍵・証明書のファイル {パス: 内容}（swanctl --load-all が読む）"""
    out = {}
    pk = ip.get('pki', {})
    for name, e in pk.get('trustpoints', {}).items():
        if e.get('ca'):
            out[f'/etc/swanctl/x509ca/{name}.pem'] = _unb64(e['ca'])
        if e.get('cert'):
            out[f'/etc/swanctl/x509/{name}.pem'] = _unb64(e['cert'])
    for label, key in pk.get('keys', {}).items():
        out[f'/etc/swanctl/private/{label}.pem'] = _unb64(key)
    return out


class PkiServer:
    """crypto pki server の CA を、HTTP（80 番）で動かす。GET /ca.pem は CA の証明書、POST /enroll は、要求（PEM）に署名した証明書を返す"""

    def __init__(self, port=80):
        self.port = port
        self.httpd = None
        self.thread = None
        self.ip = {}
        self.name = None

    def apply(self, ip):
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        self.ip = ip
        servers = ip.get('pki', {}).get('servers', {})
        self.name = next((n for n in sorted(servers) if servers[n].get('enabled') and servers[n].get('key') and servers[n].get('ca')), None)
        if not self.name:
            if self.httpd:
                self.httpd.shutdown()
                self.httpd.server_close()
                self.httpd = None
            return
        if self.httpd:
            return
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, text):
                body = text.encode()
                self.send_response(code)
                self.send_header('Content-Type', 'text/plain')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                e = outer.ip.get('pki', {}).get('servers', {}).get(outer.name, {})
                if self.path == '/ca.pem' and e.get('ca'):
                    self._send(200, _unb64(e['ca']))
                else:
                    self._send(404, 'not found')

            def do_POST(self):
                if self.path != '/enroll':
                    return self._send(404, 'not found')
                body = self.rfile.read(int(self.headers.get('Content-Length', 0))).decode()
                try:
                    self._send(200, ca_sign(outer.ip, outer.name, body))
                except IpsecError as e:
                    self._send(400, str(e))

        try:
            self.httpd = ThreadingHTTPServer(('0.0.0.0', self.port), Handler)
        except OSError as e:
            print(f'ipsec: pki server: {e}', flush=True)
            return
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()


# ---- strongSwan（swanctl.conf） ----

def conn_name(name, seq):
    return re.sub(r'[^A-Za-z0-9_-]', '_', f'{name}-{seq}')


def acl_selectors(acls, acl_name):
    """ACL の permit ip 行 → [(自分側 ts, 相手側 ts)]。ACL が無い・使える行が無ければ []。deny・ip 以外は、IPsec では表せないので無視する"""
    a = acls.get(acl_name)
    if not a:
        return []
    out = []
    for entry in sorted(a['entries'], key=lambda e: e['seq']):
        try:
            e = acl.entry_from_text(a['type'], entry['text'])
        except acl.AclError:
            continue
        if e['action'] != 'permit' or e['proto'] != 'ip' or e.get('sport') or e.get('dport'):
            continue
        out.append((_ts(e['src']), _ts(e['dst'])))
    return out


def _ts(spec):
    if spec[0] == 'any':
        return '0.0.0.0/0'
    if spec[0] == 'host':
        return f'{spec[1]}/32'
    prefix = acl.wildcard_prefix(spec[2])
    if prefix is None:
        raise IpsecError('% Non-contiguous wildcard mask is not supported for IPsec')
    return str(ipaddress.ip_network(f'{spec[1]}/{prefix}', strict=False))


def active_entries(ip, applied, acls):
    """動かすエントリ。applied：{map名: (デバイス, ローカルのアドレス)}。
    [{'conn', 'map', 'seq', 'dev', 'local', 'peer', 'ts': [(l, r)], 'esp': [...], 'mode', 'lifetime'}]"""
    out = []
    for name in sorted(ip.get('maps', {})):
        if name not in applied or not applied[name][1]:
            continue
        dev, local = applied[name]
        for seq in sorted(ip['maps'][name], key=int):
            e = ip['maps'][name][seq]
            sets = [ip.get('transform_sets', {}).get(t) for t in e.get('transform_sets', [])]
            sets = [s for s in sets if s]
            try:
                ts = acl_selectors(acls, e.get('acl', ''))
            except IpsecError:
                ts = []
            if not e.get('peer') or not sets or not ts:
                continue
            out.append({'conn': conn_name(name, seq), 'map': name, 'seq': seq, 'dev': dev, 'local': local, 'peer': e['peer'], 'ts': ts,
                        'esp': [esp_proposal(s, e.get('pfs')) for s in sets], 'mode': sets[0].get('mode', 'tunnel'),
                        'lifetime': e.get('lifetime', CHILD_LIFETIME_DEFAULT), 'ikev2': e.get('ikev2_profile')})
    return out


def tunnel_entries(ip, tunnels):
    """tunnel protection ipsec profile を付けたトンネル。tunnels：{デバイス: {'local': 送信元のアドレス, 'destination', 'mode': 'ipsec'|なし, 'profile'}}"""
    out = []
    for dev in sorted(tunnels):
        t = tunnels[dev]
        prof = ip.get('profiles', {}).get(t.get('profile') or '')
        sets = [ip.get('transform_sets', {}).get(x) for x in (prof or {}).get('transform_sets', [])]
        sets = [x for x in sets if x]
        if not prof or not sets or not t.get('local') or not t.get('destination'):
            continue
        vti = t.get('mode') == 'ipsec'
        out.append({'conn': conn_name('tun', dev), 'map': f'{dev}-head-0', 'seq': '0', 'dev': dev, 'local': t['local'], 'peer': t['destination'],
                    'ts': [('0.0.0.0/0', '0.0.0.0/0')] if vti else [(f'{t["local"]}/32', f'{t["destination"]}/32')],
                    'esp': [esp_proposal(x, prof.get('pfs')) for x in sets],
                    'mode': 'tunnel' if vti else sets[0].get('mode', 'tunnel'), 'lifetime': prof.get('lifetime', CHILD_LIFETIME_DEFAULT),
                    'if_id': tunnel_if_id(dev) if vti else None, 'ikev2': prof.get('ikev2_profile')})
    return out


def swanctl_conf(ip, applied, acls, tunnels=None):
    """swanctl.conf の全文。何も動かすものが無ければ ''"""
    entries = active_entries(ip, applied, acls) + tunnel_entries(ip, tunnels or {})
    if not entries:
        return ''
    policies = [ike_proposal(ip['policies'][p]) for p in sorted(ip.get('policies', {}), key=int)] or [ike_proposal({})]
    ike_life = policy_full(ip['policies'][sorted(ip['policies'], key=int)[0]])['lifetime'] if ip.get('policies') else ISAKMP_DEFAULTS['lifetime']
    v2_props = ikev2_proposal_strings(ip)
    o = ['# FNL が生成する。手で編集しない（crypto isakmp / crypto ikev2 / crypto ipsec / crypto map で設定する）', 'connections {']
    secrets = {}   # 相手のアドレス → PSK
    used = []
    wild_used = False
    for e in entries:
        v2 = None
        pubkey = None
        remote_any = False
        if e.get('ikev2'):
            v2 = ikev2_for(ip, e['ikev2'])
            if not v2 or v2['match'] != e['peer']:
                continue   # IKEv2 の profile が使えない（認証・keyring・match が足りない）エントリは、動かさない
            if v2.get('trustpoint'):
                pubkey = v2['trustpoint']
            else:
                secrets[e['peer']] = v2['key']
            version, props, local_id, aggressive = 2, ','.join(v2_props), v2.get('local_id') or e['local'], 'no'
        else:
            peer = ip.get('peers', {}).get(e['peer'], {})
            aggressive = 'yes' if peer.get('aggressive') else 'no'
            if ip.get('policies') and ip['policies'][sorted(ip['policies'], key=int)[0]].get('authentication') == 'rsa-sig':
                pubkey = default_trustpoint(ip)
                if not pubkey:
                    continue   # 証明書認証にする設定なのに、使える証明書がまだ無い
                aggressive = 'no'
            key = peer.get('password') or ip.get('keys', {}).get(e['peer'])
            if pubkey:
                pass
            elif key:
                secrets[e['peer']] = key
            elif ip.get('keys', {}).get('0.0.0.0'):
                remote_any = wild_used = True   # 相手が NAT の背後にいると、IKE の ID が、見えるアドレスと違う。どの ID でも、全員用の鍵で受ける
            version, props, local_id = 1, ','.join(policies), peer.get('client_endpoint') or e['local']
        used.append(e)
        o += [f'  {e["conn"]} {{', f'    version = {version}', f'    local_addrs = {e["local"]}', f'    remote_addrs = {e["peer"]}',
              f'    proposals = {props}'] + (['    aggressive = yes'] if aggressive == 'yes' else []) + [f'    rekey_time = {ike_life}',
              ] + (['    local {', '      auth = pubkey', f'      certs = {pubkey}.pem', '    }', '    remote {', '      auth = pubkey', f'      cacerts = {pubkey}.pem', '    }']
                   if pubkey else ['    local {', '      auth = psk', f'      id = {local_id}', '    }',
                                   '    remote {', '      auth = psk', f'      id = {"%any" if remote_any else e["peer"]}', '    }']) + ['    children {']
        for i, (lts, rts) in enumerate(e['ts'], 1):
            o += [f'      {e["conn"]}_{i} {{', f'        local_ts = {lts}', f'        remote_ts = {rts}', f'        esp_proposals = {",".join(e["esp"])}',
                  f'        mode = {e["mode"]}', f'        rekey_time = {e["lifetime"]}'] + ([f'        if_id_in = {e["if_id"]}', f'        if_id_out = {e["if_id"]}'] if e.get('if_id') else []) + ['        start_action = trap', '        close_action = trap', '        dpd_action = trap', '      }']
        o += ['    }', '  }']
    if not used:
        return ''
    o.append('}')
    o.append('secrets {')
    for i, addr in enumerate(sorted(secrets), 1):
        o += [f'  ike-{i} {{', f'    id = {addr}', f'    secret = "{secrets[addr]}"', '  }']
    if wild_used:
        o += ['  ike-any {', f'    secret = "{ip["keys"]["0.0.0.0"]}"', '  }']
    o.append('}')
    return '\n'.join(o) + '\n'


# ---- swanctl --list-sas の読み取りと表示 ----

def parse_sas(text):
    """swanctl --list-sas の出力。[{'name', 'state', 'version', 'local', 'peer', 'children': [{'name','state','mode','spi_in','spi_out','pkts_in','pkts_out','bytes_in','bytes_out','local_ts','remote_ts','esp'}]}]"""
    sas, ike, child = [], None, None
    for raw in text.splitlines():
        line = raw.rstrip()
        m = re.match(r'^(\S+): #(\d+), (\w+), IKEv(\d)', line)
        if m:
            ike = {'name': m.group(1), 'id': int(m.group(2)), 'state': m.group(3), 'version': int(m.group(4)), 'local': None, 'peer': None, 'children': []}
            sas.append(ike)
            child = None
            continue
        if ike is None:
            continue
        m = re.match(r"^\s+local\s+'[^']*' @ ([\d.]+)\[(\d+)\]", line)
        if m and child is None:
            ike['local'] = m.group(1)
            continue
        m = re.match(r"^\s+remote\s+'[^']*' @ ([\d.]+)\[(\d+)\]", line)
        if m and child is None:
            ike['peer'], ike['port'] = m.group(1), int(m.group(2))
            continue
        m = re.match(r'^\s+(\S+): #(\d+), reqid \d+, (\w+), (\S+), ESP[^:]*:(\S+)', line)
        if m:
            child = {'name': m.group(1), 'state': m.group(3), 'mode': m.group(4), 'esp': m.group(5), 'spi_in': None, 'spi_out': None,
                     'pkts_in': 0, 'pkts_out': 0, 'bytes_in': 0, 'bytes_out': 0, 'local_ts': [], 'remote_ts': []}
            ike['children'].append(child)
            continue
        if child is None:
            continue
        m = re.match(r'^\s+(in|out)\s+([0-9a-f]+)[^,]*,\s+(\d+) bytes,\s+(\d+) packets', line)
        if m:
            d = m.group(1)
            child['spi_' + d], child['bytes_' + d], child['pkts_' + d] = m.group(2), int(m.group(3)), int(m.group(4))
            continue
        m = re.match(r'^\s+(local|remote)\s+(\S.*)$', line)
        if m:
            child[m.group(1) + '_ts'] = [x.strip() for x in m.group(2).split()]
    return sas


def _mask(ts):
    n = ipaddress.ip_network(ts, strict=False)
    return f'{n.network_address}/{n.netmask}'


def show_isakmp_sa(sas):
    out = ['IPv4 Crypto ISAKMP SA', f'{"dst":<16}{"src":<16}{"state":<15}{"conn-id":>7} status']
    for n, s in enumerate(sas, 1001):
        if s['peer'] and s['version'] == 1:
            state = 'QM_IDLE' if s['state'] == 'ESTABLISHED' else 'MM_NO_STATE'
            out.append(f'{s["peer"]:<16}{s["local"]:<16}{state:<15}{n:>7} ACTIVE')
    if len(out) == 2:
        out.append('')
    out.append('')
    out.append('IPv6 Crypto ISAKMP SA')
    return '\n'.join(out)


def show_ikev2_sa(sas):
    out = [' IPv4 Crypto IKEv2  SA', '', f'{"Tunnel-id":<10}{"Local":<22}{"Remote":<22}{"fvrf/ivrf":<21}Status']
    for n, s in enumerate((x for x in sas if x['version'] == 2 and x['peer']), 1):
        out.append(f'{n:<10}{s["local"] + "/500":<22}{s["peer"] + "/" + str(s.get("port", 500)):<22}{"none/none":<21}' + ('READY' if s['state'] == 'ESTABLISHED' else 'IN-NEG'))
    return '\n'.join(out) + '\n'


def show_isakmp_policy(ip):
    pols = ip.get('policies', {})
    out = []
    for prio in sorted(pols, key=int):
        q = policy_full(pols[prio])
        enc = {'des': 'DES - Data Encryption Standard (56 bit keys).', '3des': 'Three key triple DES',
               'aes': f'AES - Advanced Encryption Standard ({q["bits"]} bit keys).'}[q['encryption']]
        hsh = {'md5': 'Message Digest 5', 'sha': 'Secure Hash Standard', 'sha256': 'Secure Hash Standard 2 (256 bit)',
               'sha384': 'Secure Hash Standard 2 (384 bit)', 'sha512': 'Secure Hash Standard 2 (512 bit)'}[q['hash']]
        out += [f'Protection suite of priority {prio}', f'        encryption algorithm:   {enc}', f'        hash algorithm:         {hsh}',
                '        authentication method:  ' + ('Rivest-Shamir-Adleman Signature' if q['authentication'] == 'rsa-sig' else 'Pre-Shared Key'), f'        Diffie-Hellman group:   #{q["group"]} ({GROUP_BITS[q["group"]]} bit)',
                f'        lifetime:               {q["lifetime"]} seconds, no volume limit']
    d = ISAKMP_DEFAULTS
    out += ['Default protection suite', '        encryption algorithm:   DES - Data Encryption Standard (56 bit keys).',
            '        hash algorithm:         Secure Hash Standard', '        authentication method:  Pre-Shared Key',
            f'        Diffie-Hellman group:   #{d["group"]} (768 bit)', f'        lifetime:               {d["lifetime"]} seconds, no volume limit']
    return 'Global IKE policy\n' + '\n'.join(out)


def show_transform_sets(ip):
    sets = ip.get('transform_sets', {})
    if not sets:
        return ''
    out = []
    for name in sorted(sets):
        s = sets[name]
        out += [f'Transform set {name}: {{ {" ".join(s["words"])}  }}', f'   will negotiate = {{ {s.get("mode", "tunnel").capitalize()},  }},', '']
    return '\n'.join(out)


def show_map(ip, applied):
    out = []
    for name in sorted(ip.get('maps', {})):
        for seq in sorted(ip['maps'][name], key=int):
            e = ip['maps'][name][seq]
            out += [f'Crypto Map "{name}" {seq} ipsec-isakmp', f'        Peer = {e.get("peer", "(none)")}',
                    f'        Extended IP access list {e.get("acl", "(none)")}',
                    f'        Current peer: {e.get("peer", "(none)")}', f'        Security association lifetime: {e.get("lifetime", CHILD_LIFETIME_DEFAULT)} seconds',
                    f'        PFS (Y/N): {"Y" if e.get("pfs") else "N"}' + (f'  group{e["pfs"]}' if e.get('pfs') else ''),
                    '        Transform sets={ ' + ', '.join(e.get('transform_sets', [])) + ' },']
        ifs = sorted(dev for n, (dev, _) in applied.items() if n == name)
        out.append('        Interfaces using crypto map ' + name + ':' + ''.join(f'\n                {d}' for d in ifs))
    return '\n'.join(out)


def show_profiles(ip):
    out = []
    for name in sorted(ip.get('profiles', {})):
        e = ip['profiles'][name]
        out += [f'IPSEC profile {name}', '        Security association lifetime: ' + f'{e.get("lifetime", CHILD_LIFETIME_DEFAULT)} seconds',
                '        PFS (Y/N): ' + (f'Y  group{e["pfs"]}' if e.get('pfs') else 'N'), '        Transform sets={ ' + ', '.join(e.get('transform_sets', [])) + ' },', '']
    return '\n'.join(out)


def show_ipsec_sa(ip, sas, applied, entries):
    """show crypto ipsec sa。entries：active_entries の結果（SA の名前から、ACL の行・インターフェースを引く）"""
    by_conn = {e['conn']: e for e in entries}
    out = []
    for s in sas:
        e = by_conn.get(s['name'])
        for c in s['children']:
            if c['state'] != 'INSTALLED':
                continue
            dev = e['dev'] if e else '(unknown)'
            mp = e['map'] if e else '(unknown)'
            lts = c['local_ts'][0] if c['local_ts'] else '0.0.0.0/0'
            rts = c['remote_ts'][0] if c['remote_ts'] else '0.0.0.0/0'
            mode = 'Tunnel' if c['mode'] == 'TUNNEL' or c['mode'].startswith('TUNNEL') else 'Transport'
            out += [f'interface: {dev}', f'    Crypto map tag: {mp}, local addr {s["local"]}', '',
                    '   protected vrf: (none)',
                    f'   local  ident (addr/mask/prot/port): ({_mask(lts)}/0/0)',
                    f'   remote ident (addr/mask/prot/port): ({_mask(rts)}/0/0)',
                    f'   current_peer {s["peer"]} port {s.get("port", 500)}', '     PERMIT, flags={origin_is_acl,}',
                    f'    #pkts encaps: {c["pkts_out"]}, #pkts encrypt: {c["pkts_out"]}, #pkts digest: {c["pkts_out"]}',
                    f'    #pkts decaps: {c["pkts_in"]}, #pkts decrypt: {c["pkts_in"]}, #pkts verify: {c["pkts_in"]}',
                    f'     local crypto endpt.: {s["local"]}, remote crypto endpt.: {s["peer"]}',
                    '     inbound esp sas:', f'      spi: 0x{(c["spi_in"] or "0").upper()}', f'        transform: {c["esp"]} ,',
                    f'        in use settings ={{{mode}, }}', '     outbound esp sas:', f'      spi: 0x{(c["spi_out"] or "0").upper()}',
                    f'        transform: {c["esp"]} ,', f'        in use settings ={{{mode}, }}', '']
    return '\n'.join(out) if out else ''


# ---- 実際に動かす部分（ルーターのエージェントと L3 スイッチのプラグインで共通。sh(*引数) は returncode・stdout を持つ結果を返す） ----

def sync_tunnel_devices(sh, state, tunnels, dev_of=lambda addr: 'lo', exists=None):
    """トンネルのデバイス（GRE・VTI の xfrm）を作り・消す。state：呼び出し側が持つ辞書（デバイス → 作った時の指定）。
    tunnels：tunnel_specs の結果。作ったデバイスの名前の集まり（動かしているもの）を返す"""
    import os
    exists = exists or (lambda dev: os.path.exists(f'/sys/class/net/{dev}'))
    want = {}
    for dev, t in tunnels.items():
        vti = t['mode'] == 'ipsec'
        if vti and not t['profile']:
            continue   # VTI は、保護（profile）が無いと意味が無い
        kind = 'gre6' if t.get('ipv6') else ('xfrm' if vti else 'gre')
        want[dev] = (kind, t['local'], t['destination'], tunnel_if_id(dev) if vti else 0, bool(t['profile']))
    for dev in sorted(set(state) - set(want)) + [d for d in want if d in state and state[d] != want[d]]:
        sh('ip', 'link', 'del', dev)
        state.pop(dev, None)
    for dev, (kind, local, dest, if_id, protected) in want.items():
        if state.get(dev) == want[dev] and exists(dev):
            continue
        if exists(dev):
            sh('ip', 'link', 'del', dev)
        if kind == 'gre':
            args = ['ip', 'link', 'add', dev, 'type', 'gre', 'local', local, 'remote', dest, 'ttl', '255']
        elif kind == 'gre6':
            args = ['ip', 'link', 'add', dev, 'type', 'ip6gre', 'local', local, 'remote', dest, 'hoplimit', '255']
        else:
            args = ['ip', 'link', 'add', dev, 'type', 'xfrm', 'dev', dev_of(local), 'if_id', str(if_id)]
        if sh(*args).returncode != 0:
            continue
        sh('ip', 'link', 'set', dev, 'multicast', 'on', *(['mtu', '1400'] if protected else []))
        state[dev] = want[dev]
    return set(state)


class Charon:
    """strongSwan（charon）を、設定がある時だけ動かす。apply(conf, sh) を、1 秒ごとなどに呼ぶ"""
    BINARY = '/usr/lib/strongswan/charon'
    CONF = '/etc/swanctl/swanctl.conf'
    AGGR_CONF = '/etc/strongswan.d/fnl-aggressive.conf'

    def __init__(self):
        self.proc = None
        self.conf = None
        self.aggr = False

    def alive(self):
        return self.proc is not None and self.proc.poll() is None

    CRED_DIRS = ('/etc/swanctl/x509', '/etc/swanctl/x509ca', '/etc/swanctl/private')

    def write_credentials(self, files):
        """鍵と証明書のファイルを置き、無くなったものは消す。変わったら True"""
        import os
        files = files or {}
        changed = False
        for d in self.CRED_DIRS:
            os.makedirs(d, exist_ok=True)
            for name in os.listdir(d):
                path = os.path.join(d, name)
                if name.endswith('.pem') and path not in files:
                    os.remove(path)
                    changed = True
        for path, text in files.items():
            old = None
            if os.path.exists(path):
                with open(path) as f:
                    old = f.read()
            if old != text:
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(fd, 'w') as f:
                    f.write(text)
                changed = True
        return changed

    def apply(self, conf, sh, files=None):
        import os
        import subprocess
        import time
        # 攻撃モード＋PSK は、strongSwan が既定で拒否する。攻撃モードを書いた時だけ許す（charon の起動時に読むので、変わったら起動し直す）
        aggr = bool(conf) and 'aggressive = yes' in conf
        if aggr != self.aggr:
            os.makedirs(os.path.dirname(self.AGGR_CONF), exist_ok=True)
            if aggr:
                with open(self.AGGR_CONF, 'w') as f:
                    f.write('charon {\n  i_dont_care_about_security_and_use_aggressive_mode_psk = yes\n}\n')
            elif os.path.exists(self.AGGR_CONF):
                os.remove(self.AGGR_CONF)
            if self.alive():
                self.proc.terminate()
                try:
                    self.proc.wait(10)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                self.proc = None
            self.aggr = aggr
        if not conf:
            if self.alive():
                self.proc.terminate()
                try:
                    self.proc.wait(10)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
            self.proc = None
            self.conf = None
            return
        fresh = False
        if not self.alive():
            sh('pkill', '-x', 'charon')
            try:
                self.proc = subprocess.Popen([self.BINARY], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL)
            except OSError as e:
                print(f'ipsec: charon: {e}', flush=True)
                return
            fresh = True
        creds = self.write_credentials(files)
        if conf != self.conf or fresh or creds:
            os.makedirs(os.path.dirname(self.CONF), exist_ok=True)
            with open(self.CONF, 'w') as f:
                f.write(conf)
            for _ in range(20):   # charon の vici が使えるまで待つ
                if sh('swanctl', '--load-all').returncode == 0:
                    self.conf = conf
                    return
                time.sleep(0.5)
