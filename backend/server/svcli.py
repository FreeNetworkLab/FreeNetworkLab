#!/usr/bin/env python3
"""サーバーのノード（fnl/server）の CLI とエージェント。DHCP・DNS・Web・syslog 受信・NTP・TFTP を、Cisco 風のコマンドとメニューで設定する。

  svcli            コンソール（初期設定 → 番号のメニュー → Cisco 風のコマンド。? でヘルプ、Tab で補完）
  svcli --agent    running-config を、dnsmasq・httpd などの設定とプロセス・IP アドレスに反映し続ける（fnl-server-start が動かす）
  svcli --apply    設定ファイルだけ1回書く（テスト・調査用）
  svcli --service syslog|tftp    小さなサービスを前面で動かす（エージェントが起動する。svsvc.py）

設定は running-config（RUN_DIR/running.json）に持ち、`write memory` で startup-config（/etc/fnl-server/startup.json。
ホストにマウントされていれば、ラボを作り直しても残る）に保存する。起動のたびに startup から running を作り直す（rdcli・swcli と同じ）。
サービスは、設定で選ぶ：DHCP は `ip dhcp pool` を作ると、DNS は `ip host` を入れると効く。Web・syslog・NTP・TFTP は、それぞれ明示して有効にする。
"""
import html
import ipaddress
import json
import os
import re
import signal
import subprocess
import sys
import time

try:
    from clikit import CliBase
except ImportError:   # リポジトリの中で直接動かす・テストのとき（イメージの中では、同じディレクトリに置く）
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'cli-common'))
    from clikit import CliBase
import svsvc

RUN_DIR = os.environ.get('FNL_SERVER_RUN', '/run/fnl-server')
STARTUP_DIR = os.environ.get('FNL_SERVER_STARTUP', '/etc/fnl-server')
RUNNING = os.path.join(RUN_DIR, 'running.json')
STARTUP = os.path.join(STARTUP_DIR, 'startup.json')
DNSMASQ_CONF = os.path.join(RUN_DIR, 'dnsmasq.conf')
LEASES = os.environ.get('FNL_SERVER_LEASES', '/var/lib/misc/dnsmasq.leases')
WWW = os.environ.get('FNL_SERVER_WWW', '/var/www/fnl')
SYSLOG_FILE = os.environ.get('FNL_SERVER_SYSLOG', '/var/log/fnl/syslog.log')
TFTP_ROOT = os.environ.get('FNL_SERVER_TFTP', os.path.join(STARTUP_DIR, 'tftp'))

NAME_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,62}$')
SERVICES = ('http', 'syslog', 'ntp', 'tftp')


def default_cfg():
    return {'hostname': 'server-1', 'interfaces': {}, 'gateway': None,
            'pools': {}, 'excluded': [], 'hosts': {}, 'nameservers': [],
            'page': None, 'services': {s: False for s in SERVICES}}


def load(path):
    try:
        with open(path) as f:
            cfg = json.load(f)
    except (OSError, ValueError):
        return default_cfg()
    base = default_cfg()
    base.update(cfg)
    base['services'] = {**default_cfg()['services'], **cfg.get('services', {})}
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


def valid_ip(s):
    try:
        a = ipaddress.ip_address(s)
    except ValueError:
        return False
    return a.version == 4 and not a.is_multicast and not a.is_loopback and not a.is_unspecified


def valid_ifaddr(s):
    try:
        i = ipaddress.ip_interface(s)
    except ValueError:
        return False
    return i.version == 4 and '/' in s and i.network.prefixlen < 32 and not i.ip.is_multicast and not i.ip.is_loopback


def valid_iface(s):
    return bool(re.match(r'^eth[1-9]\d*$', s))


def mask_to_prefix(mask):
    """255.255.255.0 → 24。つながっていない・範囲外は None"""
    try:
        m = int(ipaddress.IPv4Address(mask))
    except ValueError:
        return None
    bits = bin(m)[2:].zfill(32)
    if '01' in bits or not 1 <= bits.count('1') <= 30:
        return None
    return bits.count('1')


def norm_network(addr, mask=None):
    """`10.0.10.0 255.255.255.0` または `10.0.10.0/24`。正規化した `10.0.10.0/24`、不正なら None"""
    try:
        if mask is not None:
            p = mask_to_prefix(mask)
            if p is None:
                return None
            net = ipaddress.ip_network(f'{addr}/{p}', strict=True)
        else:
            net = ipaddress.ip_network(addr, strict=True)
    except ValueError:
        return None
    return str(net) if net.version == 4 and 8 <= net.prefixlen <= 30 else None


def valid_text(s):
    return 1 <= len(s) <= 200 and s.isprintable()


# ---- 設定ファイルの生成 ----
def free_ranges(net, excluded):
    """ネットワークのホストアドレスの範囲から、除外を引いた、つながった範囲の一覧 [(先頭, 末尾)]（整数）"""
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


def own_addresses(cfg):
    out = []
    for i in cfg['interfaces'].values():
        if i.get('ip'):
            out.append(str(ipaddress.ip_interface(i['ip']).ip))
    return out


def render_dnsmasq(cfg):
    o = ['# fnl-server が生成する。手で編集しない（svcli の ip dhcp pool・ip host などで設定する）',
         'keep-in-foreground', 'bind-dynamic', 'except-interface=lo', 'except-interface=eth0',
         'no-hosts', 'dhcp-authoritative', f'dhcp-leasefile={LEASES}']
    if cfg['nameservers']:
        o += [f'server={s}' for s in cfg['nameservers']]
    else:
        o.append('no-resolv')
    for name, ip in sorted(cfg['hosts'].items()):
        o.append(f'address=/{name}/{ip}')
        # AAAA（IPv6）の問い合わせを外へ回さず、空の答えにする。無いと、上流が無いとき REFUSED になり、
        # musl の名前解決（busybox の wget など）が、A が引けていても失敗する
        o.append(f'local=/{name}/')
    own = own_addresses(cfg)
    for name, p in sorted(cfg['pools'].items()):
        if not p.get('network'):
            continue   # network をまだ決めていないプールは、反映しない
        net = ipaddress.ip_network(p['network'])
        ex = [(int(ipaddress.ip_address(a)), int(ipaddress.ip_address(b))) for a, b in cfg['excluded']]
        ex += [(int(ipaddress.ip_address(x)),) * 2 for x in own + ([p['router']] if p.get('router') else [])]
        lease = f'{int(p.get("lease_hours", 24))}h'
        for s, e in free_ranges(net, ex):
            o.append(f'dhcp-range=set:{name},{ipaddress.ip_address(s)},{ipaddress.ip_address(e)},{net.netmask},{lease}')
        # 設定していない項目は、送らない（dnsmasq の既定は、自分を送る）
        o.append(f'dhcp-option=tag:{name},option:router' + (f',{p["router"]}' if p.get('router') else ''))
        o.append(f'dhcp-option=tag:{name},option:dns-server' + (',' + ','.join(p['dns']) if p.get('dns') else ''))
        if p.get('domain'):
            o.append(f'dhcp-option=tag:{name},option:domain-name,{p["domain"]}')
    return '\n'.join(o) + '\n'


def render_page(cfg):
    text = cfg['page'] or f'Welcome to FreeNetworkLab server {cfg["hostname"]}'
    return ('<!doctype html>\n<html><head><meta charset="utf-8"><title>' + html.escape(cfg['hostname']) + '</title></head>\n'
            '<body><h1>' + html.escape(text) + '</h1></body></html>\n')


def render_running(cfg):
    o = ['!', f'hostname {cfg["hostname"]}', '!']
    for name in sorted(cfg['interfaces']):
        o.append(f'interface {name}')
        if cfg['interfaces'][name].get('ip'):
            o.append(f' ip address {cfg["interfaces"][name]["ip"]}')
        o.append('!')
    if cfg['gateway']:
        o += [f'ip default-gateway {cfg["gateway"]}', '!']
    for name, ip in sorted(cfg['hosts'].items()):
        o.append(f'ip host {name} {ip}')
    if cfg['nameservers']:
        o.append('ip name-server ' + ' '.join(cfg['nameservers']))
    if cfg['hosts'] or cfg['nameservers']:
        o.append('!')
    for a, b in cfg['excluded']:
        o.append(f'ip dhcp excluded-address {a}' + (f' {b}' if b != a else ''))
    for name, p in sorted(cfg['pools'].items()):
        o.append(f'ip dhcp pool {name}')
        if p.get('network'):
            net = ipaddress.ip_network(p['network'])
            o.append(f' network {net.network_address} {net.netmask}')
        if p.get('router'):
            o.append(f' default-router {p["router"]}')
        if p.get('dns'):
            o.append(' dns-server ' + ' '.join(p['dns']))
        if p.get('domain'):
            o.append(f' domain-name {p["domain"]}')
        if p.get('lease_hours', 24) != 24:
            h = int(p['lease_hours'])
            o.append(f' lease {h // 24} {h % 24}' if h % 24 else f' lease {h // 24}')
        o.append('!')
    if cfg['services']['http']:
        o.append('ip http server')
        if cfg['page']:
            o.append(f'ip http page {cfg["page"]}')
    if cfg['services']['ntp']:
        o.append('ntp master')
    if cfg['services']['syslog']:
        o.append('service syslog')
    if cfg['services']['tftp']:
        o.append('service tftp')
    o += ['!', 'end']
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


def current_ifaces():
    out = sh('ip', '-o', 'link', 'show').stdout
    return [m.split('@')[0] for m in re.findall(r'^\d+: (\S+):', out, re.M) if m.split('@')[0].startswith('eth')]


def apply_addresses(cfg):
    """設定したインターフェースの IPv4 アドレスを、設定に合わせる（設定に無いアドレスは消す）。eth0（管理）には触らない"""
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


def write_configs(cfg):
    """設定ファイル（dnsmasq・Web のページ）を書く。変わった名前の一覧を返す"""
    changed = set()
    if write_if_changed(DNSMASQ_CONF, render_dnsmasq(cfg)):
        changed.add('dnsmasq')
    if cfg['services']['http'] and write_if_changed(os.path.join(WWW, 'index.html'), render_page(cfg)):
        changed.add('http')
    return changed


def wanted_processes(cfg):
    """動かすプロセス：{名前: コマンド}"""
    me = [sys.executable, os.path.abspath(__file__)]
    want = {}
    if any(i.get('ip') for i in cfg['interfaces'].values()):
        want['dnsmasq'] = ['dnsmasq', f'--conf-file={DNSMASQ_CONF}']
    if cfg['services']['http']:
        want['http'] = ['httpd', '-f', '-p', '80', '-h', WWW]
    if cfg['services']['syslog']:
        want['syslog'] = me + ['--service', 'syslog']
    if cfg['services']['tftp']:
        want['tftp'] = me + ['--service', 'tftp']
    if cfg['services']['ntp']:
        want['ntp'] = ['ntpd', '-n', '-l', '-w']
    return want


class Supervisor:
    """プロセスを、設定に合わせて起動・停止・再起動する（落ちたものは、次の周期で起こし直す）"""

    def __init__(self):
        self.procs = {}
        self.cmds = {}

    def reconcile(self, want, restart=()):
        for name in list(self.procs):
            p = self.procs[name]
            if name not in want or name in restart or p.poll() is not None or self.cmds.get(name) != want[name]:
                if p.poll() is None:
                    p.terminate()
                    try:
                        p.wait(3)
                    except subprocess.TimeoutExpired:
                        p.kill()
                del self.procs[name]
        for name, cmd in want.items():
            if name not in self.procs:
                self.procs[name] = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                self.cmds[name] = cmd

    def stop(self):
        self.reconcile({})


def apply_once(cfg):
    changed = write_configs(cfg)
    apply_addresses(cfg)
    return changed


def agent():
    sup = Supervisor()
    signal.signal(signal.SIGTERM, lambda *_: (sup.stop(), sys.exit(0)))
    last = None
    tick = 0
    while True:
        try:
            text = open(RUNNING).read() if os.path.exists(RUNNING) else ''
        except OSError:
            text = ''
        if text != last:
            cfg = load(RUNNING)
            changed = apply_once(cfg)
            sup.reconcile(wanted_processes(cfg), restart=changed & {'dnsmasq'})
            last = text
        else:
            cfg = load(RUNNING)
            sup.reconcile(wanted_processes(cfg))   # 落ちたものを起こす
            if tick % 5 == 0:
                apply_addresses(cfg)   # 配線がコンテナの起動より後でも（インターフェースが後から現れても）、アドレスを付ける
        tick += 1
        time.sleep(1)


# ---- CLI ----
ARG_CHECK = {
    '<name>': valid_name,
    '<ifaddr>': valid_ifaddr,
    '<ip>': valid_ip,
    '<mask>': lambda s: mask_to_prefix(s) is not None,
    '<iface>': valid_iface,
    '<host>': valid_name,
    '<n>': lambda s: s.isdigit() and 1 <= int(s) <= 500,
    '<days>': lambda s: s.isdigit() and 0 <= int(s) <= 365,
    '<hours>': lambda s: s.isdigit() and 0 <= int(s) <= 23,
    '<netprefix>': lambda s: '/' in s and norm_network(s) is not None,
}
ARG_HELP = {
    '<name>': ('WORD', 'Name'),
    '<ifaddr>': ('A.B.C.D/M', 'IP address with prefix length'),
    '<ip>': ('A.B.C.D', 'IP address'),
    '<mask>': ('A.B.C.D', 'Subnet mask'),
    '<iface>': ('WORD', 'Interface (eth1, eth2, ...)'),
    '<host>': ('WORD', 'Host name'),
    '<n>': ('<1-500>', 'Number of lines'),
    '<days>': ('<0-365>', 'Days'),
    '<hours>': ('<0-23>', 'Hours'),
    '<netprefix>': ('A.B.C.D/M', 'Network address with prefix length'),
}


class Cli(CliBase):
    ARG_CHECK = ARG_CHECK
    ARG_HELP = ARG_HELP
    PROMPT_SUFFIX = {'user': '>', 'exec': '#', 'config': '(config)#', 'interface': '(config-if)#', 'dhcp': '(dhcp-config)#'}
    CONFIG_MODES = ('config', 'interface', 'dhcp')
    BANNER = '\nFreeNetworkLab server (DHCP / DNS / Web / syslog / NTP / TFTP)\nCommand line: type ? for help.  To open the menu again, type \'enable\' then \'menu\'.\n'

    def __init__(self):
        self.iface = None
        self.pool = None
        super().__init__()

    def hostname(self):
        return self.cfg()['hostname']

    def cfg(self):
        return load(RUNNING)

    def modify(self, fn):
        cfg = self.cfg()
        fn(cfg)
        save(RUNNING, cfg)

    def execute(self, line):
        # `ip http page 好きな文字列`：空白を含む1つの文字列。解釈の前に取り出す
        m = re.match(r'^\s*ip\s+http\s+page\s+(\S.*)$', line, re.I)
        if m and self.mode == 'config':
            text = m.group(1).strip()
            if not valid_text(text):
                print('% Invalid input. Use up to 200 printable characters.')
                return
            self.modify(lambda c: c.update(page=text))
            return
        super().execute(line)

    def build_grammar(self):
        show = [
            (['show', 'running-config'], lambda a: print('Building configuration...\n\nCurrent configuration:\n' + render_running(self.cfg())), 'Current operating configuration'),
            (['show', 'startup-config'], self.do_show_startup, 'Contents of startup configuration'),
            (['show', 'ip', 'dhcp', 'pool'], lambda a: self.do_show_pools(None), 'DHCP pools'),
            (['show', 'ip', 'dhcp', 'pool', '<name>'], lambda a: self.do_show_pools(a[0]), 'One DHCP pool'),
            (['show', 'ip', 'dhcp', 'binding'], self.do_show_binding, 'DHCP address bindings (leases)'),
            (['show', 'hosts'], self.do_show_hosts, 'DNS host names'),
            (['show', 'logging'], lambda a: self.do_show_log(50), 'Received syslog messages'),
            (['show', 'logging', '<n>'], lambda a: self.do_show_log(int(a[0])), 'Show the last N lines'),
            (['show', 'ntp', 'status'], self.do_show_ntp, 'NTP server status'),
            (['show', 'tftp'], self.do_show_tftp, 'Files on the TFTP server'),
            (['show', 'services'], self.do_show_services, 'Which services are on'),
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
            (['clear', 'logging'], self.do_clear_log, 'Clear the received syslog messages'),
            (['enable'], lambda a: None, 'Turn on privileged commands (already on)'),
            (['disable'], lambda a: self.go('user'), 'Turn off privileged commands'),
            (['exit'], lambda a: sys.exit(0), 'Exit from the CLI'),
            (['menu'], self.do_menu, 'Open the configuration menu (guided setup)'),
        ]
        svc = lambda key: (lambda a: self.set_service(key, True))      # noqa: E731
        nosvc = lambda key: (lambda a: self.set_service(key, False))   # noqa: E731
        cfgm = [
            (['hostname', '<host>'], lambda a: self.modify(lambda c: c.update(hostname=a[0])), 'Set system hostname'),
            (['interface', '<iface>'], self.do_interface, 'Select an interface to configure'),
            (['ip', 'default-gateway', '<ip>'], lambda a: self.modify(lambda c: c.update(gateway=a[0])), 'Set the default gateway'),
            (['no', 'ip', 'default-gateway'], lambda a: self.modify(lambda c: c.update(gateway=None)), 'Remove the default gateway'),
            (['ip', 'dhcp', 'pool', '<name>'], self.do_pool, 'Configure a DHCP address pool'),
            (['no', 'ip', 'dhcp', 'pool', '<name>'], self.do_no_pool, 'Remove a DHCP address pool'),
            (['ip', 'dhcp', 'excluded-address', '<ip>'], lambda a: self.do_excluded(a[0], a[0]), 'Prevent DHCP from assigning an address'),
            (['ip', 'dhcp', 'excluded-address', '<ip>', '<ip>'], lambda a: self.do_excluded(a[0], a[1]), 'Prevent DHCP from assigning a range'),
            (['no', 'ip', 'dhcp', 'excluded-address', '<ip>'], lambda a: self.do_no_excluded(a[0], a[0]), 'Allow assigning the address again'),
            (['no', 'ip', 'dhcp', 'excluded-address', '<ip>', '<ip>'], lambda a: self.do_no_excluded(a[0], a[1]), 'Allow assigning the range again'),
            (['ip', 'host', '<host>', '<ip>'], self.do_host, 'Define a DNS host name'),
            (['no', 'ip', 'host', '<host>'], self.do_no_host, 'Remove a DNS host name'),
            (['ip', 'name-server', '<ip>'], lambda a: self.do_nameserver(a), 'Forward other names to a DNS server'),
            (['ip', 'name-server', '<ip>', '<ip>'], lambda a: self.do_nameserver(a), 'Forward other names to DNS servers'),
            (['no', 'ip', 'name-server'], lambda a: self.modify(lambda c: c.update(nameservers=[])), 'Remove the DNS forwarders'),
            (['ip', 'http', 'server'], svc('http'), 'Enable the Web server (port 80)'),
            (['no', 'ip', 'http', 'server'], nosvc('http'), 'Disable the Web server'),
            (['ip', 'http', 'page'], None, 'Text of the Web page (ip http page <text>)'),
            (['no', 'ip', 'http', 'page'], lambda a: self.modify(lambda c: c.update(page=None)), 'Back to the default page'),
            (['ntp', 'master'], svc('ntp'), 'Act as an NTP server (UDP 123)'),
            (['no', 'ntp', 'master'], nosvc('ntp'), 'Stop the NTP server'),
            (['service', 'syslog'], svc('syslog'), 'Receive syslog messages (UDP 514)'),
            (['no', 'service', 'syslog'], nosvc('syslog'), 'Stop receiving syslog messages'),
            (['service', 'tftp'], svc('tftp'), 'Enable the TFTP server (UDP 69)'),
            (['no', 'service', 'tftp'], nosvc('tftp'), 'Disable the TFTP server'),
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
        poolm = [
            (['network', '<ip>', '<mask>'], lambda a: self.do_network(a[0], a[1]), 'Network number and mask of the pool'),
            (['network', '<netprefix>'], lambda a: self.do_network(a[0], None), 'Network number and prefix length of the pool'),
            (['default-router', '<ip>'], lambda a: self.pool_set('router', a[0]), 'Default router (gateway) for the clients'),
            (['no', 'default-router'], lambda a: self.pool_set('router', None), 'Do not send a default router'),
            (['dns-server', '<ip>'], lambda a: self.pool_set('dns', list(a)), 'DNS server for the clients'),
            (['dns-server', '<ip>', '<ip>'], lambda a: self.pool_set('dns', list(a)), 'DNS servers for the clients'),
            (['no', 'dns-server'], lambda a: self.pool_set('dns', []), 'Do not send DNS servers'),
            (['domain-name', '<host>'], lambda a: self.pool_set('domain', a[0]), 'Domain name for the clients'),
            (['no', 'domain-name'], lambda a: self.pool_set('domain', None), 'Do not send a domain name'),
            (['lease', '<days>'], lambda a: self.pool_set('lease_hours', max(1, int(a[0]) * 24)), 'Lease time in days'),
            (['lease', '<days>', '<hours>'], lambda a: self.pool_set('lease_hours', max(1, int(a[0]) * 24 + int(a[1]))), 'Lease time in days and hours'),
            (['no', 'lease'], lambda a: self.pool_set('lease_hours', 24), 'Back to the default lease (1 day)'),
            (['exit'], lambda a: self.go('config'), 'Exit from DHCP pool configuration mode'),
            (['end'], lambda a: self.go('exec'), 'Exit from configure mode'),
        ]
        return {'user': user, 'exec': execm, 'config': cfgm, 'interface': ifm, 'dhcp': poolm}

    # ---- コマンド ----
    def set_service(self, key, on):
        def fn(c):
            c['services'][key] = on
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

    def do_pool(self, a):
        name = a[0]

        def fn(c):
            c['pools'].setdefault(name, {'network': None, 'router': None, 'dns': [], 'domain': None, 'lease_hours': 24})
        self.modify(fn)
        self.pool = name
        self.go('dhcp')

    def do_no_pool(self, a):
        def fn(c):
            c['pools'].pop(a[0], None)
        self.modify(fn)

    def pool_set(self, key, value):
        def fn(c):
            if self.pool in c['pools']:
                c['pools'][self.pool][key] = value
        self.modify(fn)

    def do_network(self, addr, mask):
        net = norm_network(addr, mask)
        if net is None:
            print('% Invalid network. The address must be the network number (e.g. 10.0.10.0 255.255.255.0); prefix length 8-30.')
            return
        self.pool_set('network', net)

    def do_excluded(self, a, b):
        lo, hi = sorted([a, b], key=lambda x: int(ipaddress.ip_address(x)))

        def fn(c):
            if [lo, hi] not in c['excluded']:
                c['excluded'].append([lo, hi])
        self.modify(fn)

    def do_no_excluded(self, a, b):
        lo, hi = sorted([a, b], key=lambda x: int(ipaddress.ip_address(x)))

        def fn(c):
            c['excluded'] = [e for e in c['excluded'] if e != [lo, hi]]
        self.modify(fn)

    def do_host(self, a):
        def fn(c):
            c['hosts'][a[0].lower()] = a[1]
        self.modify(fn)

    def do_no_host(self, a):
        def fn(c):
            c['hosts'].pop(a[0].lower(), None)
        self.modify(fn)

    def do_nameserver(self, a):
        self.modify(lambda c: c.update(nameservers=list(a)))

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

    def do_show_pools(self, name):
        pools = self.cfg()['pools']
        if name is not None:
            pools = {k: v for k, v in pools.items() if k == name}
        if not pools:
            print('No DHCP pools. Add one with:  ip dhcp pool <name>' if name is None else f'% No such pool: {name}')
            return
        for n, p in sorted(pools.items()):
            print(f'Pool {n}:')
            print(f'  Network         : {p["network"] or "not set"}')
            print(f'  Default router  : {p.get("router") or "not set"}')
            print(f'  DNS servers     : {" ".join(p.get("dns") or []) or "not set"}')
            print(f'  Domain name     : {p.get("domain") or "not set"}')
            print(f'  Lease           : {p.get("lease_hours", 24)} hours')

    def leases(self):
        """リース表：[(IP, MAC, 期限〔時刻の文字列〕, ホスト名)]"""
        rows = []
        try:
            with open(LEASES) as f:
                for ln in f:
                    p = ln.split()
                    if len(p) >= 4:
                        exp = 'infinite' if p[0] == '0' else time.strftime('%b %d %H:%M:%S', time.localtime(int(p[0])))
                        rows.append((p[2], p[1], exp, '' if p[3] == '*' else p[3]))
        except (OSError, ValueError):
            pass
        return sorted(rows, key=lambda r: tuple(int(x) for x in r[0].split('.')))

    def do_show_binding(self, a):
        rows = self.leases()
        if not rows:
            print('No DHCP bindings yet.')
            return
        print(f'{"IP address":<17}{"Hardware address":<20}{"Lease expiration":<17}Hostname')
        for ip, mac, exp, host in rows:
            print(f'{ip:<17}{mac:<20}{exp:<17}{host}')

    def do_show_hosts(self, a):
        cfg = self.cfg()
        if not cfg['hosts']:
            print('No DNS host names. Add one with:  ip host <name> <address>')
        else:
            print(f'{"Host":<30}Address')
            for name, ip in sorted(cfg['hosts'].items()):
                print(f'{name:<30}{ip}')
        if cfg['nameservers']:
            print('Other names are forwarded to: ' + ' '.join(cfg['nameservers']))

    def do_show_log(self, n):
        try:
            with open(SYSLOG_FILE, errors='replace') as f:
                lines = [x.rstrip() for x in f]
        except OSError:
            lines = []
        if not self.cfg()['services']['syslog']:
            print('Syslog reception is off. Turn it on with:  service syslog')
        if not lines:
            print('No syslog messages yet.')
        for x in lines[-n:]:
            print(x)

    def do_clear_log(self, a):
        try:
            open(SYSLOG_FILE, 'w').close()
        except OSError:
            pass

    def do_show_ntp(self, a):
        if self.cfg()['services']['ntp']:
            print('NTP server is on: UDP port 123, serving this node\'s clock (stratum 1, like Cisco "ntp master").')
        else:
            print('NTP server is off. Turn it on with:  ntp master')

    def do_show_tftp(self, a):
        if not self.cfg()['services']['tftp']:
            print('TFTP server is off. Turn it on with:  service tftp')
        try:
            names = sorted(os.listdir(TFTP_ROOT))
        except OSError:
            names = []
        if not names:
            print(f'No files in {TFTP_ROOT}.')
        for n in names:
            try:
                print(f'{os.path.getsize(os.path.join(TFTP_ROOT, n)):>10}  {n}')
            except OSError:
                pass

    def do_show_services(self, a):
        s = self.cfg()['services']
        c = self.cfg()
        print(f'DHCP    {"on" if c["pools"] else "off"}  ({len(c["pools"])} pool(s))')
        print(f'DNS     {"on" if c["hosts"] or c["nameservers"] else "off"}  ({len(c["hosts"])} host name(s))')
        print(f'Web     {"on" if s["http"] else "off"}')
        print(f'syslog  {"on" if s["syslog"] else "off"}')
        print(f'NTP     {"on" if s["ntp"] else "off"}')
        print(f'TFTP    {"on" if s["tftp"] else "off"}')

    def do_show_ip_brief(self, a):
        print(f'{"Interface":<12}{"IP-Address":<20}Status')
        for name in current_ifaces():
            out = sh('ip', '-4', '-o', 'addr', 'show', 'dev', name).stdout
            ips = re.findall(r'inet (\S+)', out)
            st = 'up' if 'state UP' in sh('ip', 'link', 'show', name).stdout else 'down'
            print(f'{name:<12}{(ips[0] if ips else "unassigned"):<20}{st}')

    # ---- 設定メニュー（menu） ----
    # 番号で選び、質問に答えるだけで設定できる。やったことと同じ意味のコマンドを毎回表示する（コマンドを覚えるため）。
    # 空の入力は「やめる」。Ctrl-C でもメニューに戻る。入力は self.read（テストでは差し替える）。表示は英語（文字化け対策）。
    def menu_ip(self, required=False):
        ifaces = [n for n in current_ifaces() if n != 'eth0'] or ['eth1']
        cfg = self.cfg()
        items = [f'{n}  ({cfg["interfaces"].get(n, {}).get("ip", "not set")})' for n in ifaces]
        if len(items) == 1 and required:
            got = items[0]
        else:
            print('  Which interface? (the one connected to the switch)')
            got = self.pick('Number', items, required)
        if got is None:
            return
        name = got.split()[0]
        print(f'  Interface {name}')
        addr = self.ask('IP address/prefix (e.g. 10.0.20.10/24)', valid_ifaddr, 'Example: 10.0.20.10/24', required=required)
        if addr is None:
            return
        a = str(ipaddress.ip_interface(addr))

        def fn(c):
            c['interfaces'].setdefault(name, {})['ip'] = a
        self.modify(fn)
        self.same_as(f'interface {name}  then  ip address {a}')
        if not required:
            return
        gw = self.ask('Default gateway (e.g. 10.0.20.1; empty to skip)', valid_ip, 'Example: 10.0.20.1')
        if gw:
            self.modify(lambda c: c.update(gateway=gw))
            self.same_as(f'ip default-gateway {gw}')

    def menu_gateway(self):
        gw = self.ask('Default gateway (empty keeps the current one)', valid_ip, 'Example: 10.0.20.1')
        if gw:
            self.modify(lambda c: c.update(gateway=gw))
            self.same_as(f'ip default-gateway {gw}')

    def menu_pool_add(self):
        print('  Add a DHCP pool (for the subnet the clients are in; a switch relay is fine too).')
        name = self.ask('Pool name', valid_name, 'Letters, digits and . _ -')
        if name is None:
            return
        net = self.ask('Network with prefix length (e.g. 10.0.10.0/24)', lambda x: '/' in x and norm_network(x) is not None, 'Example: 10.0.10.0/24')
        if net is None:
            return
        net = norm_network(net)
        n = ipaddress.ip_network(net)
        router = self.ask(f'Default router (e.g. {n.network_address + 1}; empty to skip)', valid_ip, 'Example: 10.0.10.1')
        dns = self.ask('DNS server (e.g. this server\'s address; empty to skip)', valid_ip, 'Example: 10.0.20.10')
        lease = self.ask('Lease in days', lambda x: x.isdigit() and 0 < int(x) <= 365, 'Enter 1-365', default='1')

        def fn(c):
            c['pools'][name] = {'network': net, 'router': router, 'dns': [dns] if dns else [], 'domain': None, 'lease_hours': int(lease) * 24}
        self.modify(fn)
        d = ipaddress.ip_network(net)
        cmds = f'ip dhcp pool {name}  /  network {d.network_address} {d.netmask}'
        if router:
            cmds += f'  /  default-router {router}'
        if dns:
            cmds += f'  /  dns-server {dns}'
        self.same_as(cmds)
        print('  (Addresses of this server and of the default router are not handed out.)')

    def menu_pool_del(self):
        got = self.pick('Number of the pool to remove', sorted(self.cfg()['pools']))
        if got is None:
            return
        self.modify(lambda c: c['pools'].pop(got, None))
        self.same_as(f'no ip dhcp pool {got}')

    def menu_excluded_add(self):
        print('  Addresses the DHCP server must not hand out (e.g. routers, printers, fixed servers).')
        first = self.ask('First address (e.g. 10.0.10.1)', valid_ip, 'Example: 10.0.10.1', required=True)
        if first is None:
            return
        last = self.ask('Last address (empty = only the first one)', valid_ip, 'Example: 10.0.10.9')
        if last == '' or last is None:
            last = first
        self.do_excluded(first, last)
        self.same_as(f'ip dhcp excluded-address {first}' + (f' {last}' if last != first else ''))

    def menu_excluded_del(self):
        items = [a if a == b else f'{a} - {b}' for a, b in self.cfg()['excluded']]
        got = self.pick('Number of the exclusion to remove', items)
        if got is None:
            return
        a, _, b = got.partition(' - ')
        self.do_no_excluded(a, b or a)
        self.same_as(f'no ip dhcp excluded-address {a}' + (f' {b}' if b else ''))

    def menu_binding(self):
        self.do_show_binding(None)

    def menu_host_add(self):
        print('  Add a DNS host name (name -> address).')
        name = self.ask('Host name (e.g. web.lab)', valid_name, 'Letters, digits and . _ -')
        if name is None:
            return
        ip = self.ask('IP address', valid_ip, 'Example: 10.0.20.10')
        if ip is None:
            return
        self.modify(lambda c: c['hosts'].__setitem__(name.lower(), ip))
        self.same_as(f'ip host {name.lower()} {ip}')

    def menu_host_del(self):
        got = self.pick('Number of the host name to remove', sorted(self.cfg()['hosts']))
        if got is None:
            return
        self.modify(lambda c: c['hosts'].pop(got, None))
        self.same_as(f'no ip host {got}')

    SERVICE_LABEL = {'http': ('Web (HTTP, port 80)', 'ip http server'), 'syslog': ('syslog receiver (UDP 514)', 'service syslog'),
                     'ntp': ('NTP server (UDP 123)', 'ntp master'), 'tftp': ('TFTP server (UDP 69)', 'service tftp')}

    def menu_services(self):
        """サービスの入り切り。メニューを出入りせずに、まとめて切り替えられる：`1 3 4`（それぞれを反転）・`all`（全部 on）・`none`（全部 off）。空の入力で戻る"""
        def parse(text):
            toks = text.replace(',', ' ').split()
            return bool(toks) and all(t.lower() in ('all', 'none') or (t.isdigit() and 1 <= int(t) <= len(SERVICES)) for t in toks)

        while True:
            s = self.cfg()['services']
            print('  Services (a number turns it on/off):')
            for n, k in enumerate(SERVICES, 1):
                print(f'   {n}) {self.SERVICE_LABEL[k][0]}: {"on" if s[k] else "off"}')
            text = self.ask('Numbers to switch (e.g. 1 3 4;  all = turn all on;  none = turn all off;  empty = back)', parse,
                            'Example: 1 3 4   or   all')
            if text is None:
                return
            for tok in text.replace(',', ' ').split():
                s = self.cfg()['services']
                if tok.lower() in ('all', 'none'):
                    wanted = {k: tok.lower() == 'all' for k in SERVICES}
                else:
                    k = SERVICES[int(tok) - 1]
                    wanted = {k: not s[k]}
                for k, on in wanted.items():
                    if s[k] != on:
                        self.set_service(k, on)
                        cmd = self.SERVICE_LABEL[k][1]
                        self.same_as(cmd if on else 'no ' + cmd)

    def menu_page(self):
        text = self.ask('Text of the Web page (empty = keep)', valid_text, 'Up to 200 printable characters.')
        if text is None:
            return
        self.modify(lambda c: c.update(page=text))
        self.same_as(f'ip http page {text}')
        if not self.cfg()['services']['http']:
            print('  The Web server is off. Turn it on in the menu (Services).')

    def menu_log(self):
        self.do_show_log(30)

    def menu_show(self):
        print('\n[IP addresses]')
        self.do_show_ip_brief(None)
        print('\n[Services]')
        self.do_show_services(None)
        print('\n[DHCP pools]')
        self.do_show_pools(None)
        print('\n[DNS host names]')
        self.do_show_hosts(None)
        print('\n[Saved?]  ', end='')
        if not os.path.exists(STARTUP):
            print('not saved yet (menu 12)')
        elif load(STARTUP) == self.cfg():
            print('saved')
        else:
            print('differs from the saved one (save with menu 12)')

    def missing_setup(self):
        """まだ決まっていない必須の設定：IP アドレスだけ"""
        return [] if any(i.get('ip') for i in self.cfg()['interfaces'].values()) else ['ip']

    def initial_setup(self):
        """コンソールを開いたとき、IP アドレスが無ければ、メニューの前に尋ねる（空では進めない）。Ctrl-C で飛ばせる"""
        steps = {'ip': ('Step: IP address of this server', self.menu_ip)}
        self.run_setup([steps[m] for m in self.missing_setup()], done=lambda: self.do_write(None))

    def do_menu(self, a):
        self.run_menu('FreeNetworkLab server menu', [
            ('1', 'Set the IP address', self.menu_ip),
            ('2', 'Set the default gateway', self.menu_gateway),
            ('3', 'DHCP: add a pool', self.menu_pool_add),
            ('4', 'DHCP: remove a pool', self.menu_pool_del),
            ('5', 'DHCP: exclude addresses (never handed out)', self.menu_excluded_add),
            ('6', 'DHCP: remove an excluded address', self.menu_excluded_del),
            ('7', 'DHCP: show the leases (bindings)', self.menu_binding),
            ('8', 'DNS: add a host name', self.menu_host_add),
            ('9', 'DNS: remove a host name', self.menu_host_del),
            ('10', 'Services: turn Web / syslog / NTP / TFTP on or off (several at once)', self.menu_services),
            ('11', 'Web: set the page text', self.menu_page),
            ('12', 'Show syslog messages received', self.menu_log),
            ('13', 'Show the current settings', self.menu_show),
            ('14', 'Save the settings (write memory; unsaved settings are lost when the lab is recreated)', lambda: self.do_write(None)),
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
    elif '--service' in sys.argv:
        which = sys.argv[sys.argv.index('--service') + 1]
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
        if which == 'syslog':
            svsvc.syslog_receiver(SYSLOG_FILE)
        elif which == 'tftp':
            svsvc.tftp_server(TFTP_ROOT)
    else:
        Cli().run()


if __name__ == '__main__':
    main()
