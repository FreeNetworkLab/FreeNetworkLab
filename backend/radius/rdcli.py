#!/usr/bin/env python3
"""RADIUS サーバーのノード（fnl/radius）の CLI とエージェント。FreeRADIUS を Cisco 風のコマンドで設定する。

  rdcli            コンソール（Cisco 風。? でヘルプ、Tab で補完）
  rdcli --agent    running-config を FreeRADIUS の設定ファイル・IP アドレスに反映し続ける（fnl-radius-start が動かす）
  rdcli --apply    1回だけ反映する（テスト・調査用）

設定は running-config（RUN_DIR/running.json）に持ち、`write memory` で startup-config（/etc/fnl-radius/startup.json。
ホストにマウントされていれば、ラボを作り直しても残る）に保存する。起動のたびに startup から running を作り直す（スイッチの swcli と同じ）。
"""
import hashlib
import hmac
import ipaddress
import json
import os
import re
import signal
import socket
import subprocess
import sys
import time

try:
    from clikit import CliBase
except ImportError:   # リポジトリの中で直接動かす・テストのとき（イメージの中では、同じディレクトリに置く）
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'cli-common'))
    from clikit import CliBase

RUN_DIR = os.environ.get('FNL_RADIUS_RUN', '/run/fnl-radius')
STARTUP_DIR = os.environ.get('FNL_RADIUS_STARTUP', '/etc/fnl-radius')
RADDB = os.environ.get('FNL_RADIUS_RADDB', '/etc/raddb')
RUNNING = os.path.join(RUN_DIR, 'running.json')
STARTUP = os.path.join(STARTUP_DIR, 'startup.json')
RADIUS_LOG = os.environ.get('FNL_RADIUS_LOG', '/var/log/radius/radius.log')
AUTHORIZE = os.path.join(RADDB, 'mods-config/files/authorize')
CLIENTS = os.path.join(RADDB, 'clients.conf')
CA_PEM = os.path.join(RADDB, 'certs/ca.pem')

NAME_RE = re.compile(r'^[A-Za-z0-9._@-]{1,32}$')
SECRET_RE = re.compile(r'^[\x21\x23-\x5b\x5d-\x7e]{1,63}$')  # 空白・「"」・「\」を除く、表示できる文字


def default_cfg():
    return {'hostname': 'radius-1', 'users': {}, 'clients': {}, 'interfaces': {}, 'gateway': None}


def load(path):
    try:
        with open(path) as f:
            cfg = json.load(f)
    except (OSError, ValueError):
        return default_cfg()
    base = default_cfg()
    base.update(cfg)
    return base


def save(path, cfg):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + '.tmp'
    with open(tmp, 'w') as f:
        json.dump(cfg, f, indent=1, sort_keys=True)
    os.replace(tmp, path)


# ---- 検証 ----
def valid_name(s):
    return bool(NAME_RE.match(s))


def valid_secret(s):
    return bool(SECRET_RE.match(s))


def norm_client(s):
    """クライアント（スイッチ）の指定：IPアドレスまたはネットワーク（10.0.0.0/24）。正規化した文字列、不正なら None"""
    try:
        net = ipaddress.ip_network(s, strict=False)
    except ValueError:
        return None
    if net.version != 4:
        return None
    return str(net.network_address) if net.prefixlen == 32 else str(net)


def valid_ifaddr(s):
    try:
        i = ipaddress.ip_interface(s)
    except ValueError:
        return False
    return i.version == 4 and '/' in s and i.network.prefixlen < 32 and not i.ip.is_multicast and not i.ip.is_loopback


def valid_iface(s):
    return bool(re.match(r'^eth[1-9]\d*$', s))


# ---- 設定ファイルの生成（FreeRADIUS） ----
def render_authorize(cfg):
    lines = ['# fnl-radius が生成する。手で編集しない（rdcli の username コマンドで設定する）']
    for name, pw in sorted(cfg['users'].items()):
        lines.append(f'{name} Cleartext-Password := "{pw}"')
    return '\n'.join(lines) + '\n'


# `test aaa` 用：このノードの中（127.0.0.1）からだけ使う、内部の client。スイッチの client とは別（show にも出さない）
SELF_KEY = 'fnl-test-aaa'


def render_clients(cfg):
    out = ['# fnl-radius が生成する。手で編集しない（rdcli の client コマンドで設定する）',
           f'client fnl-self {{\n  ipaddr = 127.0.0.1\n  secret = "{SELF_KEY}"\n}}']
    for i, (addr, key) in enumerate(sorted(cfg['clients'].items())):
        out.append(f'client c{i} {{\n  ipaddr = {addr}\n  secret = "{key}"\n}}')
    return '\n'.join(out) + '\n'


def render_running(cfg):
    o = ['!', f'hostname {cfg["hostname"]}', '!']
    for name, pw in sorted(cfg['users'].items()):
        o.append(f'username {name} password {pw}')
    if cfg['users']:
        o.append('!')
    for addr, key in sorted(cfg['clients'].items()):
        o.append(f'client {addr} key {key}')
    if cfg['clients']:
        o.append('!')
    for name in sorted(cfg['interfaces']):
        o.append(f'interface {name}')
        if cfg['interfaces'][name].get('ip'):
            o.append(f' ip address {cfg["interfaces"][name]["ip"]}')
        o.append('!')
    if cfg['gateway']:
        o += [f'ip default-gateway {cfg["gateway"]}', '!']
    o.append('end')
    return '\n'.join(o)


# ---- 反映（エージェント） ----
def sh(*args):
    return subprocess.run(args, capture_output=True, text=True)


def write_if_changed(path, text):
    try:
        with open(path) as f:
            if f.read() == text:
                return False
    except OSError:
        pass
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w') as f:
        f.write(text)
    return True


def apply_addresses(cfg):
    """設定したインターフェースのIPv4アドレスを、設定に合わせる（設定に無いアドレスは消す）。eth0（管理）には触らない"""
    for name in sorted(set(cfg['interfaces']) | {n for n in current_ifaces() if n != 'eth0'}):
        want = cfg['interfaces'].get(name, {}).get('ip')
        out = sh('ip', '-4', '-o', 'addr', 'show', 'dev', name).stdout
        have = re.findall(r'inet (\S+)', out)
        for a in have:
            if a != want:
                sh('ip', 'addr', 'del', a, 'dev', name)
        if want and want not in have:
            sh('ip', 'addr', 'add', want, 'dev', name)
    gw = cfg['gateway']
    cur = sh('ip', '-4', 'route', 'show', 'default').stdout
    if gw and f'via {gw}' not in cur:
        sh('ip', 'route', 'replace', 'default', 'via', gw)
    elif not gw and 'via' in cur and not any(n == 'eth0' for n in re.findall(r'dev (\S+)', cur)):
        sh('ip', 'route', 'del', 'default')


def current_ifaces():
    out = sh('ip', '-o', 'link', 'show').stdout
    return [m.split('@')[0] for m in re.findall(r'^\d+: (\S+):', out, re.M) if m.split('@')[0].startswith('eth')]


def apply_once(cfg, reload=True):
    users_changed = write_if_changed(AUTHORIZE, render_authorize(cfg))
    clients_changed = write_if_changed(CLIENTS, render_clients(cfg))
    changed = users_changed or clients_changed
    if reload:
        if clients_changed:
            sh('pkill', 'radiusd')  # clients.conf は HUP では読み直されない。止めると、fnl-radius-start のループが再起動する
        elif users_changed:
            sh('pkill', '-HUP', 'radiusd')  # ユーザー（authorize）は HUP で読み直される
    apply_addresses(cfg)
    return changed


def agent():
    last = None
    tick = 0
    while True:
        try:
            text = open(RUNNING).read() if os.path.exists(RUNNING) else ''
        except OSError:
            text = ''
        if text != last:
            apply_once(load(RUNNING))
            last = text
        elif tick % 5 == 0:
            apply_addresses(load(RUNNING))   # 配線がコンテナの起動より後でも（インターフェースが後から現れても）、アドレスを付ける
        tick += 1
        time.sleep(1)


# ---- test aaa：RADIUS の Access-Request（PAP）を、このノードの FreeRADIUS に送る（RFC 2865） ----
def radius_test(user, password, host='127.0.0.1', port=1812, secret=SELF_KEY, timeout=3.0):
    """('accept'|'reject'|'timeout', 応答の Reply-Message) を返す"""
    key = secret.encode()
    auth = os.urandom(16)
    pw = password.encode()
    pw += b'\x00' * (-len(pw) % 16 or (16 if not pw else 0))
    enc, prev = b'', auth
    for i in range(0, len(pw), 16):
        enc_block = bytes(a ^ b for a, b in zip(pw[i:i + 16], hashlib.md5(key + prev).digest()))
        enc += enc_block
        prev = enc_block
    uname = user.encode()
    attrs = bytes([1, 2 + len(uname)]) + uname + bytes([2, 2 + len(enc)]) + enc
    ident = os.urandom(1)[0]
    ma_at = len(attrs) + 20
    # Message-Authenticator（18バイト）：先に0で入れて、全体の HMAC-MD5 で置き換える
    attrs += bytes([80, 18]) + b'\x00' * 16
    pkt = bytes([1, ident]) + (20 + len(attrs)).to_bytes(2, 'big') + auth + attrs
    mac = hmac.new(key, pkt, hashlib.md5).digest()
    pkt = pkt[:ma_at + 2] + mac + pkt[ma_at + 18:]
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.settimeout(timeout)
    try:
        sock.sendto(pkt, (host, port))
        data, _ = sock.recvfrom(4096)
    except OSError:
        return 'timeout', ''
    finally:
        sock.close()
    if len(data) < 20 or data[1] != ident:
        return 'timeout', ''
    # 応答の認証子の確認：MD5(Code+ID+Length+要求の認証子+属性+secret)
    if hashlib.md5(data[:4] + auth + data[20:] + key).digest() != data[4:20]:
        return 'timeout', ''
    msg, i = '', 20
    while i + 2 <= len(data):
        t, ln = data[i], data[i + 1]
        if ln < 2:
            break
        if t == 18:
            msg = data[i + 2:i + ln].decode(errors='replace')
        i += ln
    return {2: 'accept', 3: 'reject'}.get(data[0], 'timeout'), msg


# ---- CLI ----
ARG_CHECK = {
    '<name>': valid_name,
    '<secret>': valid_secret,
    '<client>': lambda s: norm_client(s) is not None,
    '<ifaddr>': valid_ifaddr,
    '<ip>': lambda s: norm_client(s) is not None and '/' not in s,
    '<iface>': valid_iface,
    '<host>': valid_name,
    '<n>': lambda s: s.isdigit() and 1 <= int(s) <= 500,
}
ARG_HELP = {
    '<name>': ('WORD', 'User name'),
    '<secret>': ('WORD', 'Password / shared secret (no spaces)'),
    '<client>': ('A.B.C.D[/M]', 'RADIUS client (switch) address or network'),
    '<ifaddr>': ('A.B.C.D/M', 'IP address with prefix length'),
    '<ip>': ('A.B.C.D', 'IP address'),
    '<iface>': ('WORD', 'Interface (eth1, eth2, ...)'),
    '<host>': ('WORD', 'This node name'),
    '<n>': ('<1-500>', 'Number of lines'),
}


class Cli(CliBase):
    ARG_CHECK = ARG_CHECK
    ARG_HELP = ARG_HELP
    BANNER = '\nFreeNetworkLab RADIUS server\nCommand line: type ? for help.  To open the menu again, type \'enable\' then \'menu\'.\n'

    def __init__(self):
        self.iface = None
        super().__init__()

    def hostname(self):
        return self.cfg()['hostname']

    def cfg(self):
        return load(RUNNING)

    def modify(self, fn):
        cfg = self.cfg()
        fn(cfg)
        save(RUNNING, cfg)

    def build_grammar(self):
        show = [
            (['show', 'running-config'], lambda a: print('Building configuration...\n\nCurrent configuration:\n' + render_running(self.cfg())), 'Current operating configuration'),
            (['show', 'startup-config'], self.do_show_startup, 'Contents of startup configuration'),
            (['show', 'radius', 'clients'], self.do_show_clients, 'RADIUS clients (switches that may ask this server)'),
            (['show', 'radius', 'users'], self.do_show_users, 'Local users'),
            (['show', 'radius', 'ca'], self.do_show_ca, 'CA certificate (copy it to the supplicant PC)'),
            (['show', 'radius', 'log'], lambda a: self.do_show_log(30), 'Recent authentication results'),
            (['show', 'radius', 'log', '<n>'], lambda a: self.do_show_log(int(a[0])), 'Show the last N lines'),
            (['show', 'ip', 'interface', 'brief'], self.do_show_ip_brief, 'Brief summary of IP status'),
        ]
        user = show + [
            (['enable'], lambda a: self.go('exec'), 'Turn on privileged commands'),
            (['exit'], lambda a: sys.exit(0), 'Exit from the CLI'),
        ]
        execm = show + [
            (['configure', 'terminal'], lambda a: self.go('config', 'Enter configuration commands, one per line.  End with CNTL/Z.'), 'Configure from the terminal'),
            (['write', 'memory'], self.do_write, 'Write running configuration to memory'),
            (['write'], self.do_write, 'Write running configuration to memory'),
            (['copy', 'running-config', 'startup-config'], self.do_write, 'Copy to startup configuration'),
            (['test', 'aaa', 'group', 'radius', '<name>', '<secret>', 'new-code'], lambda a: self.do_test_aaa(a[0], a[1]), 'Try a user name and password on this RADIUS server'),
            (['test', 'aaa', 'user', '<name>', 'password', '<secret>'], lambda a: self.do_test_aaa(a[0], a[1]), 'Try a user name and password on this RADIUS server'),
            (['enable'], lambda a: None, 'Turn on privileged commands (already on)'),
            (['disable'], lambda a: self.go('user'), 'Turn off privileged commands'),
            (['exit'], lambda a: sys.exit(0), 'Exit from the CLI'),
            (['menu'], self.do_menu, 'Open the configuration menu (guided setup)'),
        ]
        cfgm = [
            (['hostname', '<host>'], lambda a: self.modify(lambda c: c.update(hostname=a[0])), 'Set system hostname'),
            (['username', '<name>', 'password', '<secret>'], self.do_username, 'Add or change a local user'),
            (['no', 'username', '<name>'], self.do_no_username, 'Remove a local user'),
            (['client', '<client>', 'key', '<secret>'], self.do_client, 'Allow a switch to use this RADIUS server'),
            (['no', 'client', '<client>'], self.do_no_client, 'Remove a RADIUS client'),
            (['interface', '<iface>'], self.do_interface, 'Select an interface to configure'),
            (['ip', 'default-gateway', '<ip>'], lambda a: self.modify(lambda c: c.update(gateway=a[0])), 'Set the default gateway'),
            (['no', 'ip', 'default-gateway'], lambda a: self.modify(lambda c: c.update(gateway=None)), 'Remove the default gateway'),
            (['do'], None, 'To run exec commands in config mode'),
            (['end'], lambda a: self.go('exec'), 'Exit from configure mode'),
            (['exit'], lambda a: self.go('exec'), 'Exit from configure mode'),
        ] + [(['do'] + p[0], p[1], p[2]) for p in show + execm[2:5]]
        ifm = [
            (['ip', 'address', '<ifaddr>'], self.do_ip_address, 'Set the IP address of this interface'),
            (['no', 'ip', 'address'], self.do_no_ip_address, 'Remove the IP address'),
            (['no', 'shutdown'], lambda a: None, 'Enable the interface'),
            (['exit'], lambda a: self.go('config'), 'Exit from interface configuration mode'),
            (['end'], lambda a: self.go('exec'), 'Exit from configure mode'),
        ]
        return {'user': user, 'exec': execm, 'config': cfgm, 'interface': ifm}

    # ---- コマンド ----
    def do_username(self, a):
        def fn(c):
            c['users'][a[0]] = a[1]
        self.modify(fn)

    def do_no_username(self, a):
        def fn(c):
            c['users'].pop(a[0], None)
        self.modify(fn)

    def do_client(self, a):
        key = norm_client(a[0])

        def fn(c):
            c['clients'][key] = a[1]
        self.modify(fn)

    def do_no_client(self, a):
        key = norm_client(a[0])

        def fn(c):
            c['clients'].pop(key, None)
        self.modify(fn)

    def do_interface(self, a):
        self.iface = a[0]
        self.go('interface')

    def do_ip_address(self, a):
        def fn(c):
            c['interfaces'].setdefault(self.iface, {})['ip'] = str(ipaddress.ip_interface(a[0]))
        self.modify(fn)

    def do_no_ip_address(self, a):
        def fn(c):
            c['interfaces'].pop(self.iface, None)
        self.modify(fn)

    def do_test_aaa(self, user, password):
        if user not in self.cfg()['users']:
            print(f'% User "{user}" is not defined on this server (show radius users)')
        result, msg = radius_test(user, password)
        if result == 'accept':
            print('User was successfully authenticated.')
        elif result == 'reject':
            print('User authentication request was rejected by server.' + (f' ({msg})' if msg else ''))
            if user in self.cfg()['users']:
                print('% The password does not match.')
        else:
            print('No response from the RADIUS server (is radiusd running? try again in a few seconds; see show radius log).')

    def do_write(self, a):
        print('Building configuration...')
        try:
            save(STARTUP, self.cfg())
            print('[OK]')
        except OSError as e:
            print(f'% Cannot write the startup configuration: {e}')

    def do_show_startup(self, a):
        if not os.path.exists(STARTUP):
            print('startup-config is not present')
            return
        print('Using startup configuration:\n' + render_running(load(STARTUP)))

    def do_show_clients(self, a):
        cfg = self.cfg()
        if not cfg['clients']:
            print('No RADIUS clients. Add the switch with:  client <switch-ip> key <secret>')
            return
        print(f'{"Client":<22}Key')
        for addr, key in sorted(cfg['clients'].items()):
            print(f'{addr:<22}{key}')

    def do_show_users(self, a):
        cfg = self.cfg()
        if not cfg['users']:
            print('No users. Add one with:  username <name> password <password>')
            return
        for name in sorted(cfg['users']):
            print(name)

    def do_show_ca(self, a):
        try:
            with open(CA_PEM) as f:
                print(f.read().rstrip())
        except OSError:
            print('% The CA certificate is not ready yet (it is made when the node starts; wait a few seconds)')

    def do_show_log(self, n):
        try:
            with open(RADIUS_LOG, errors='replace') as f:
                lines = [x.rstrip() for x in f if 'Auth:' in x]
        except OSError:
            lines = []
        if not lines:
            print('No authentication results yet.')
        for x in lines[-n:]:
            print(x)

    def do_show_ip_brief(self, a):
        cfg = self.cfg()
        print(f'{"Interface":<12}{"IP-Address":<20}Status')
        for name in current_ifaces():
            out = sh('ip', '-4', '-o', 'addr', 'show', 'dev', name).stdout
            ips = re.findall(r'inet (\S+)', out)
            st = 'up' if 'state UP' in sh('ip', 'link', 'show', name).stdout else 'down'
            print(f'{name:<12}{(ips[0] if ips else "unassigned"):<20}{st}')
        del cfg

    # ---- 設定メニュー（menu） ----
    # 番号で選び、質問に答えるだけで設定できる。やったことと同じ意味のコマンドを毎回表示する（コマンドを覚えるため）。
    # 空の入力は「やめる」。Ctrl-C でもメニューに戻る。入力は self.read（テストでは差し替える）。
    # 画面の文字化けを避けるため、表示は英語にする。コンソール起動時は、このメニューが最初に開く（0 でコマンド入力へ）。
    def menu_ip(self, required=False):
        ifaces = [n for n in current_ifaces() if n != 'eth0'] or ['eth1']
        cfg = self.cfg()
        items = [f'{n}  ({cfg["interfaces"].get(n, {}).get("ip", "not set")})' for n in ifaces]
        if len(items) == 1 and required:
            got = items[0]  # つなぐ口が1つなら、聞かない
        else:
            print('  Which interface? (the one connected to the switch)')
            got = self.pick('Number', items, required)
        if got is None:
            return
        name = got.split()[0]
        print(f'  Interface {name}')
        addr = self.ask('IP address/prefix (e.g. 10.0.0.10/24)', valid_ifaddr, 'Example: 10.0.0.10/24', required=required)
        if addr is None:
            return
        a = str(ipaddress.ip_interface(addr))

        def fn(c):
            c['interfaces'].setdefault(name, {})['ip'] = a
        self.modify(fn)
        self.same_as(f'interface {name}  then  ip address {a}')

    def menu_client_add(self, required=False):
        print('  Register a switch that may send requests to this RADIUS server.')
        addr = self.ask('Switch IP address (e.g. 10.0.0.1, or a network such as 10.0.0.0/24)', lambda x: norm_client(x) is not None, 'Example: 10.0.0.1', required=required)
        if addr is None:
            return
        key = self.ask('Shared key (same as the key of the radius server on the switch; no spaces)', valid_secret, 'Spaces, " and \\ are not allowed.', required=required)
        if key is None:
            return
        norm = norm_client(addr)

        def fn(c):
            c['clients'][norm] = key
        self.modify(fn)
        self.same_as(f'client {norm} key {key}')

    def menu_client_del(self):
        got = self.pick('Number of the switch to remove', sorted(self.cfg()['clients']))
        if got is None:
            return

        def fn(c):
            c['clients'].pop(got, None)
        self.modify(fn)
        self.same_as(f'no client {got}')

    def menu_user_add(self, required=False):
        print('  Register a user for authentication (an existing name gets a new password).')
        name = self.ask('User name', valid_name, 'Up to 32 characters: letters, digits and . _ @ -', required=required)
        if name is None:
            return
        pw = self.ask('Password (no spaces)', valid_secret, 'Spaces, " and \\ are not allowed.', required=required)
        if pw is None:
            return

        def fn(c):
            c['users'][name] = pw
        self.modify(fn)
        self.same_as(f'username {name} password {pw}')

    def menu_user_del(self):
        got = self.pick('Number of the user to remove', sorted(self.cfg()['users']))
        if got is None:
            return

        def fn(c):
            c['users'].pop(got, None)
        self.modify(fn)
        self.same_as(f'no username {got}')

    def menu_show(self):
        print('\n[IP addresses]')
        self.do_show_ip_brief(None)
        print('\n[RADIUS clients (switches)]')
        self.do_show_clients(None)
        print('\n[Users]')
        self.do_show_users(None)
        print('\n[Saved?]  ', end='')
        if not os.path.exists(STARTUP):
            print('not saved yet (menu 8)')
        elif load(STARTUP) == self.cfg():
            print('saved')
        else:
            print('differs from the saved one (save with menu 8)')

    def menu_log(self):
        self.do_show_log(30)

    def missing_setup(self):
        """まだ決まっていない必須の設定：IP アドレス・スイッチ（クライアント）・ユーザー"""
        c = self.cfg()
        miss = []
        if not any(i.get('ip') for i in c['interfaces'].values()):
            miss.append('ip')
        if not c['clients']:
            miss.append('client')
        if not c['users']:
            miss.append('user')
        return miss

    def initial_setup(self):
        """コンソールを開いたとき、必須の設定が足りなければ、メニューの前に順に尋ねる（空では進めない）。Ctrl-C で飛ばせる"""
        steps = {'ip': ('Step: IP address of this server', self.menu_ip),
                 'client': ('Step: the switch that uses this server', self.menu_client_add),
                 'user': ('Step: a user to authenticate', self.menu_user_add)}
        self.run_setup([steps[m] for m in self.missing_setup()], done=lambda: self.do_write(None))

    def do_menu(self, a):
        self.run_menu('FreeNetworkLab RADIUS menu', [
            ('1', 'Set the IP address', self.menu_ip),
            ('2', 'Register a switch (RADIUS client + shared key)', self.menu_client_add),
            ('3', 'Remove a switch', self.menu_client_del),
            ('4', 'Add a user / change a password', self.menu_user_add),
            ('5', 'Remove a user', self.menu_user_del),
            ('6', 'Show the current settings', self.menu_show),
            ('7', 'Show authentication results (log)', self.menu_log),
            ('8', 'Save the settings (write memory; unsaved settings are lost when the lab is recreated)', lambda: self.do_write(None)),
        ])

    def on_start(self):
        self.mode = 'exec'
        self.initial_setup()
        self.do_menu(None)


def main():
    if '--agent' in sys.argv:
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
        agent()
    elif '--apply' in sys.argv:
        apply_once(load(RUNNING))
    else:
        Cli().run()


if __name__ == '__main__':
    main()
