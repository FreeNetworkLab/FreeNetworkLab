#!/usr/bin/env python3
"""L2スイッチのCisco風CLIと、その設定をLinuxブリッジに反映するエージェント（2026-10-14）。

  swcli           対話CLI（コンソールで起動される。ルーターのvtyshと同じく終了しても再起動される）
  swcli --agent   設定（running-config）をbr0のVLAN設定に反映し続ける常駐プロセス（コンテナのメイン）

設定はJSONで持つ。
  running-config : /run/fnl-switch/running.json（起動時にstartup-configから作る。再起動で消える）
  startup-config : /etc/fnl-switch/startup.json（write memoryで保存。コンテナを作り直すと消える）

VLANの意味はCiscoに合わせる：
  - 何も設定していないポートは access VLAN 1
  - access：指定VLANのタグなしポート
  - trunk：allowed vlan（既定は全VLAN）をタグ付きで通し、native vlan（既定1）だけタグなしで通す

STP（2026-10-14）：mstpd（RSTP/MSTPのデーモン、mstpd/fnl.patchでコンテナ向けに改修）で
STP（802.1D）/ RSTP（802.1w）/ MSTP（802.1s）を動かす。モードは spanning-tree mode stp | rapid-stp | mstp
（Ciscoのpvst/rapid-pvstは独自方式でLinuxでは動かないため、名前も標準規格に合わせた）。
既定は rapid-stp で有効（最近の機種はRSTP系が既定：Juniper EXはRSTP、AristaはMSTP、Nexusはrapid-pvst）。
コンテナではカーネルのユーザーSTPモードが使えないため、カーネルのSTPは切り（stp_state 0）、
mstpdが決めたポート状態をカーネルのMST（mst_enabled）のポート状態として設定する。
カーネルのMSTI 0は設定できないので、CISTはカーネルのMSTI 4094に対応させる（利用者のMSTIは1-4093）。
BPDUは各ポートの入口（tc）で捨ててブリッジに転送させず、mstpdはその手前でタップして受け取る。
"""
import ipaddress
import json
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time

RUN_DIR = '/run/fnl-switch'
RUNNING = f'{RUN_DIR}/running.json'
STARTUP_DIR = '/etc/fnl-switch'
STARTUP = f'{STARTUP_DIR}/startup.json'
BRIDGE = 'br0'
ALL_VLANS = list(range(1, 4095))


# ---------------------------------------------------------------------------
# 設定の読み書き
# ---------------------------------------------------------------------------

PLUGINS = []  # 機能の追加（l3.py）。下のmainの手前で読み込む


def default_config():
    return {'hostname': socket.gethostname(), 'vlans': {'1': 'default'}, 'interfaces': {}}


def load(path):
    try:
        with open(path) as f:
            cfg = json.load(f)
        cfg.setdefault('hostname', socket.gethostname())
        cfg.setdefault('vlans', {'1': 'default'})
        cfg.setdefault('interfaces', {})
        return cfg
    except (OSError, ValueError):
        return default_config()


def save(path, cfg):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f'{path}.tmp'
    with open(tmp, 'w') as f:
        json.dump(cfg, f, indent=1, sort_keys=True)
    os.replace(tmp, path)


def port_cfg(cfg, name):
    return cfg['interfaces'].setdefault(name, {})


def port_view(cfg, name):
    """既定値を埋めたポート設定"""
    p = cfg['interfaces'].get(name, {})
    return {
        'mode': p.get('mode', 'access'),
        'access_vlan': p.get('access_vlan', 1),
        'allowed': p.get('allowed', 'all'),
        'native': p.get('native', 1),
        'shutdown': p.get('shutdown', False),
        'description': p.get('description', ''),
        'stp_cost': p.get('stp_cost'),  # None＝既定（stp/rapid-stpは短いコスト、mstpは長いコスト）
        'stp_port_priority': p.get('stp_port_priority', 128),
        'portfast': p.get('portfast'),  # None＝portfast defaultに従う、True/False＝明示
        'bpduguard': p.get('bpduguard'),  # None＝portfast bpduguard defaultに従う、True/False＝明示
        'bpdufilter': p.get('bpdufilter', False),
        'guard_root': p.get('guard_root', False),
        'psec': psec_view(p.get('psec')),
        'lldp_tx': p.get('lldp_tx', True),
        'lldp_rx': p.get('lldp_rx', True),
        'cdp': p.get('cdp', True),
    }


def psec_view(ps):
    ps = ps or {}
    return {'enabled': ps.get('enabled', False), 'max': ps.get('max', 1), 'violation': ps.get('violation', 'shutdown'),
            'sticky': ps.get('sticky', False), 'macs': ps.get('macs', [])}


STP_MODES = ('stp', 'rapid-stp', 'mstp')
STP_DEFAULTS = {'enabled': True, 'mode': 'rapid-stp', 'priority': 32768, 'hello': 2, 'forward': 15, 'max_age': 20,
                'portfast_default': False, 'bpduguard_default': False}
CIST_KMSTI = 4094  # CISTを対応させるカーネルのMSTI（mstpd/fnl.patchと揃える）
MAX_MSTI = 4093


def stp_view(cfg):
    """既定値を埋めたSTP設定"""
    return {**STP_DEFAULTS, **cfg.get('stp', {})}


def mst_view(cfg):
    """MSTの設定。instances：{'1': [10, 20]}、priority：{'1': 4096}"""
    m = cfg.get('mst', {})
    return {'name': m.get('name', ''), 'revision': m.get('revision', 0),
            'instances': m.get('instances', {}), 'priority': m.get('priority', {})}


def oper_edge(st, p):
    """portfast（エッジポート）として扱うか"""
    if p['portfast'] is not None:
        return p['portfast']
    return st['portfast_default'] and p['mode'] == 'access'


def oper_bpduguard(st, p):
    if p['bpduguard'] is not None:
        return p['bpduguard']
    return st['bpduguard_default'] and oper_edge(st, p)


def iface_key(name):
    """並べ順：eth1, eth2, ... → po1, po2, ..."""
    m = re.match(r'(eth|po)(\d+)$', name)
    return (0 if m.group(1) == 'eth' else 1, int(m.group(2))) if m else (2, 0)


def system_ports():
    try:
        names = os.listdir('/sys/class/net')
    except OSError:
        return []
    return sorted((n for n in names if re.fullmatch(r'eth[1-9]\d*', n)), key=iface_key)


def all_ports(cfg):
    pos = {f'po{n}' for n in channel_groups(cfg)}
    return sorted(set(system_ports()) | set(cfg['interfaces']) | pos, key=iface_key)


# ---- EtherChannel（2026-10-14〜）。eth に channel-group N mode active|passive|on を入れると、
# Linuxのbond（poN）にまとめる（active/passive＝LACP（802.3ad）、on＝LACPなしの固定）。VLAN・STP等の設定は
# interface port-channel N（poN）に入れたものが効く（メンバーのethの設定は使わない。Ciscoと同じ）

def channel_groups(cfg):
    """{N: {'mode': 'active', 'members': ['eth1', 'eth2']}}"""
    groups = {}
    for name, p in cfg['interfaces'].items():
        cg = p.get('channel_group')
        if cg and name.startswith('eth'):
            g = groups.setdefault(int(cg['id']), {'mode': cg['mode'], 'members': []})
            g['members'].append(name)
    for g in groups.values():
        g['members'].sort(key=iface_key)
    return groups


def member_of(cfg, name):
    cg = cfg['interfaces'].get(name, {}).get('channel_group')
    return int(cg['id']) if cg else None


def bridge_ports(cfg):
    """ブリッジに入るポート（channel-groupに入っていないeth＋port-channel）。VLAN・STPの対象"""
    members = {m for g in channel_groups(cfg).values() for m in g['members']}
    for plugin in PLUGINS:
        members |= plugin.routed_ports(cfg)  # ルーテッドポート（no switchport）はブリッジに入れない
    pos = [f'po{n}' for n in channel_groups(cfg)]
    return sorted([n for n in system_ports() if n not in members] + pos, key=iface_key)


# ---------------------------------------------------------------------------
# VLANリストの表記（Cisco風：1,10-20）
# ---------------------------------------------------------------------------

def parse_vlan_list(text):
    vlans = set()
    for part in text.split(','):
        part = part.strip()
        if not part:
            continue
        m = re.fullmatch(r'(\d+)(?:-(\d+))?', part)
        if not m:
            return None
        a = int(m.group(1))
        b = int(m.group(2) or a)
        if not (1 <= a <= b <= 4094):
            return None
        vlans.update(range(a, b + 1))
    return sorted(vlans) if vlans else None


def format_vlan_list(vlans):
    if vlans == 'all':
        return 'ALL'
    vlans = sorted(vlans)
    if not vlans:
        return 'none'
    out = []
    start = prev = vlans[0]
    for v in vlans[1:] + [None]:
        if v is not None and v == prev + 1:
            prev = v
            continue
        out.append(str(start) if start == prev else f'{start}-{prev}')
        if v is not None:
            start = prev = v
    return ','.join(out)


# ---------------------------------------------------------------------------
# エージェント：running-config → br0
# ---------------------------------------------------------------------------

def sh(*args, timeout=None):
    try:
        return subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:  # 相手が固まっても待ち続けない
        return subprocess.CompletedProcess(args, 124, '', 'timeout')


def iface_index(name):
    try:
        with open(f'/sys/class/net/{name}/ifindex') as f:
            return f.read().strip()
    except OSError:
        return None


def desired_vlans(p):
    """ポートの (vid, pvid/untagged) の集合"""
    if p['mode'] == 'blocked':  # 802.1X で、認証前（guest VLAN なし）・force-unauthorized
        return set()
    if p['mode'] == 'trunk':
        allowed = ALL_VLANS if p['allowed'] == 'all' else p['allowed']
        return {(v, v == p['native']) for v in allowed}
    return {(p['access_vlan'], True)}


def current_vlans():
    r = sh('bridge', '-j', 'vlan', 'show')
    result = {}
    try:
        for entry in json.loads(r.stdout or '[]'):
            vids = set()
            for v in entry.get('vlans', []):
                flags = v.get('flags', [])
                untagged = 'PVID' in flags and 'Egress Untagged' in flags
                end = v.get('vlanEnd', v['vlan'])
                for vid in range(v['vlan'], end + 1):
                    vids.add((vid, untagged))
            result[entry['ifname']] = vids
    except (ValueError, KeyError):
        pass
    return result


def apply_port(name, p):
    want = desired_vlans(p)
    sh('bridge', 'vlan', 'del', 'dev', name, 'vid', '1-4094')
    tagged = sorted(v for v, untagged in want if not untagged)
    for v, untagged in want:
        if untagged:
            sh('bridge', 'vlan', 'add', 'dev', name, 'vid', str(v), 'pvid', 'untagged')
    # 連続範囲はまとめて追加する（全VLAN許可のトランクで4094回コマンドを打たないため）
    if tagged:
        for rng in format_vlan_list(tagged).split(','):
            sh('bridge', 'vlan', 'add', 'dev', name, 'vid', rng)


def read_sys(path, default=None):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return default


_speed_cache = {}


def port_speed(name):
    """ポートの速度（Mbps）。GUIのリンクの品質（netem）で帯域を絞っていればその値（既定100Mbps）、
    無ければvethの報告する値（10000）。STPのコストと show interfaces のBWに使う（2026-10-14〜）。
    tcを毎秒呼ばないよう10秒覚えておく"""
    now = time.time()
    cached = _speed_cache.get(name)
    if cached and now - cached[0] < 10:
        return cached[1]
    if name.startswith('po'):  # port-channelはメンバーの合計
        slaves = (read_sys(f'/sys/class/net/{name}/bonding/slaves', '') or '').split()
        speed = sum(port_speed(m) for m in slaves if carrier(m)) or 10000
        _speed_cache[name] = (now, speed)
        return speed
    speed = None
    try:
        for q in json.loads(sh('tc', '-j', 'qdisc', 'show', 'dev', name).stdout or '[]'):
            rate = (q.get('options') or {}).get('rate', {}).get('rate') if q.get('kind') == 'netem' else None
            if rate:
                speed = max(1, round(rate * 8 / 1_000_000))
    except (ValueError, AttributeError):
        pass
    if speed is None:
        try:
            speed = int(read_sys(f'/sys/class/net/{name}/speed', '10000'))
        except ValueError:
            speed = 10000
        if speed <= 0:
            speed = 10000
    _speed_cache[name] = (now, speed)
    return speed


def short_path_cost(speed):
    """Ciscoのstp/rapid-stp（pathcost method short）の既定コスト：10G=2, 1G=4, 100M=19, 10M=100"""
    for limit, cost in ((10000, 2), (1000, 4), (100, 19)):
        if speed >= limit:
            return cost
    return 100


def mstpctl(*args, as_json=False):
    r = sh('mstpctl', *(['-f', 'json'] if as_json else []), *args)
    if not as_json:
        return r
    try:
        return json.loads(r.stdout) if r.returncode == 0 else None
    except ValueError:
        return None


def vlan_to_msti(cfg):
    """VLAN→MSTI（mstpモードの時だけ。それ以外は全部CIST＝0）"""
    if stp_view(cfg)['mode'] != 'mstp':
        return {}
    return {v: int(i) for i, vlans in mst_view(cfg)['instances'].items() for v in vlans}


STATE_TO_KERNEL = {'forwarding': 3, 'learning': 2, 'listening': 1, 'discarding': 4, 'blocking': 4, 'disabled': 0}
ERRDISABLED = f'{RUN_DIR}/errdisabled.json'
RECOVERING = f'{RUN_DIR}/recovering'  # CLIがshutdownでerr-disabledを解除したポート（エージェントが読んで消す）


def load_errdisabled():
    """err-disabledのポート → 理由（bpduguard / psecure-violation）"""
    try:
        with open(ERRDISABLED) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    if isinstance(data, list):  # 2026-10-14の:3/:4はポート名の一覧だった
        return {n: 'bpduguard' for n in data}
    return data if isinstance(data, dict) else {}


def save_errdisabled(reasons):
    save(ERRDISABLED, reasons)


# GUIの「ケーブルを抜く」（2026-10-14〜）。抜かれたポート名を1行ずつ書いたファイルで、GUIがexecで書き換える。
# vethはどちらかの端をdownにすると相手側がNO-CARRIERになるので、ここに書かれたポートはdownのままにする
# （エージェントは普段shutdownしていないポートを上げ直すため、別に覚えておく必要がある）。
# 表示はshutdown（disabled）ではなく、ケーブルが抜けた時と同じnotconnectにする
UNPLUGGED = f'{RUN_DIR}/unplugged'


def load_unplugged():
    try:
        with open(UNPLUGGED) as f:
            return set(f.read().split())
    except OSError:
        return set()


# ---------------------------------------------------------------------------
# ログ（Cisco風のsyslogメッセージ、2026-10-14〜）。エージェントとCLIが追記し、CLIはコンソールに流す
# （logging console）。show loggingで見られる。大きくなったらlog.1に回す
# ---------------------------------------------------------------------------

LOG_FILE = f'{RUN_DIR}/log'
LOG_OLD = f'{RUN_DIR}/log.1'
LOG_ROTATE_BYTES = 64 * 1024


def log_event(msg):
    now = time.time()
    stamp = time.strftime('%b %d %H:%M:%S', time.localtime(now)) + f'.{int(now % 1 * 1000):03d}'
    try:
        os.makedirs(RUN_DIR, exist_ok=True)
        with open(LOG_FILE, 'a') as f:
            f.write(f'*{stamp}: {msg}\n')
    except OSError:
        pass


def rotate_log():
    try:
        if os.path.getsize(LOG_FILE) > LOG_ROTATE_BYTES:
            os.replace(LOG_FILE, LOG_OLD)
    except OSError:
        pass


def read_log_lines():
    lines = []
    for path in (LOG_OLD, LOG_FILE):
        try:
            with open(path) as f:
                lines += f.read().splitlines()
        except OSError:
            pass
    return lines


# ---- syslogサーバーへの送信（logging host、2026-12-02〜） ----
SYSLOG_FACILITIES = ['kern', 'user', 'mail', 'daemon', 'auth', 'syslog', 'lpr', 'news', 'uucp', 'cron', 'authpriv',
                     'ftp', 'ntp', 'security', 'console', 'solaris-cron', 'local0', 'local1', 'local2', 'local3',
                     'local4', 'local5', 'local6', 'local7']
SYSLOG_LEVELS = ['emergencies', 'alerts', 'critical', 'errors', 'warnings', 'notifications', 'informational', 'debugging']
TRAP_DEFAULT = 6   # Ciscoのlogging trapの既定：informational
FACILITY_DEFAULT = 'local7'
SYSLOG_PORT = 514


def parse_level(text):
    """`errors`・`3` → 3（不正ならNone）。Ciscoの短い名前（error・warning・notice）も受け付ける"""
    t = text.lower()
    if t.isdigit():
        return int(t) if int(t) <= 7 else None
    short = {'error': 3, 'warning': 4, 'notice': 5, 'info': 6, 'debug': 7, 'alert': 1, 'emergency': 0}
    if t in short:
        return short[t]
    return SYSLOG_LEVELS.index(t) if t in SYSLOG_LEVELS else None


def log_severity(line):
    """`*Dec  2 12:00:00.123: %LINK-3-UPDOWN: …` の `-3-` を取り出す。%の無い行は None"""
    m = re.search(r'%[A-Z0-9_]+-(\d)-[A-Z0-9_]+', line)
    return int(m.group(1)) if m else None


def syslog_packet(line, seq, facility):
    """Ciscoの形：`<PRI>連番: *時刻: %…`（PRI＝facility×8＋severity）。送らない行は (None, severity)"""
    sev = log_severity(line)
    if sev is None or facility not in SYSLOG_FACILITIES:
        return None, sev
    return f'<{SYSLOG_FACILITIES.index(facility) * 8 + sev}>{seq}: {line}'.encode(), sev


class LogForwarder:
    """ログファイルに足された行を、logging hostのサーバーへUDP 514で送る（エージェントの別スレッドが0.5秒ごとに呼ぶ）"""

    def __init__(self):
        self.ino, self.pos, self.seq = None, None, 0
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setblocking(False)

    def run(self):
        while True:
            try:
                self.tick(load(RUNNING))
            except Exception as e:
                print(f'log forwarder: {e}', file=sys.stderr)
            time.sleep(0.5)

    def tick(self, cfg):
        try:
            st = os.stat(LOG_FILE)
        except OSError:
            self.ino, self.pos = None, None
            return
        if self.pos is None:   # 起動直後は、これまでの行を送らない
            self.ino, self.pos = st.st_ino, st.st_size
            return
        if st.st_ino != self.ino or st.st_size < self.pos:
            self.ino, self.pos = st.st_ino, 0
        if st.st_size == self.pos:
            return
        try:
            with open(LOG_FILE) as f:
                f.seek(self.pos)
                data = f.read()
                self.pos = f.tell()
        except OSError:
            return
        lg = cfg.get('logging', {})
        hosts = lg.get('hosts', [])
        if not hosts:
            return
        trap, facility = lg.get('trap', TRAP_DEFAULT), lg.get('facility', FACILITY_DEFAULT)
        for line in data.splitlines():
            self.seq += 1
            pkt, sev = syslog_packet(line, self.seq, facility)
            if pkt is None or sev > trap:
                continue
            for h in hosts:
                try:
                    self.sock.sendto(pkt, (h, SYSLOG_PORT))
                except OSError:
                    pass


def disp(name):
    """表示用のインターフェース名（po1 → Po1、vlan10 → Vlan10）"""
    for prefix, label in (('po', 'Po'), ('vlan', 'Vlan')):
        if name.startswith(prefix) and name[len(prefix):].isdigit():
            return label + name[len(prefix):]
    return name


def log_link_change(name, before, after):
    """ポートの状態（connected/notconnect/disabled/err-disabled）が変わった時のメッセージ"""
    n = disp(name)
    if after == 'connected':
        log_event(f'%LINK-3-UPDOWN: Interface {n}, changed state to up')
        log_event(f'%LINEPROTO-5-UPDOWN: Line protocol on Interface {n}, changed state to up')
        return
    if before == 'connected':
        log_event(f'%LINEPROTO-5-UPDOWN: Line protocol on Interface {n}, changed state to down')
    if after == 'disabled':
        log_event(f'%LINK-5-CHANGED: Interface {n}, changed state to administratively down')
    elif before in ('connected', 'disabled'):
        log_event(f'%LINK-3-UPDOWN: Interface {n}, changed state to down')


class StpAgent:
    """running-configのSTP設定をmstpdとカーネルに反映する（swcli --agentから毎秒呼ぶ）"""

    def __init__(self):
        self.bridge_key = None  # 最後にmstpdへ入れたブリッジ全体の設定
        self.port_keys = {}  # ポートごとの同上
        self.disabled_applied = False
        self.last_sync = 0.0
        self.msti_key = None  # 最後にVLAN→MSTIを確かめた時の設定
        self.last_msti_check = 0.0

    def tick(self, cfg, ports, changed):
        st = stp_view(cfg)
        # VLAN→MSTIの確認は重い（全VLAN許可のトランクだと4094個）ので、VLANや設定が変わった時と10秒ごとだけ
        msti_key = json.dumps(vlan_to_msti(cfg), sort_keys=True)
        if changed or msti_key != self.msti_key or time.time() - self.last_msti_check > 10:
            changed = self.sync_vlan_msti(cfg) or changed
            self.msti_key, self.last_msti_check = msti_key, time.time()
        # mstpdは監視しているだけのブリッジにもshowbridgeで答えるので、登録済み（stp-enabled）かで見る
        info = mstpctl('showbridge', BRIDGE, as_json=True)
        present = bool(info) and info[0].get('stp-enabled') == 'yes'
        if not st['enabled']:
            if present:
                mstpctl('delbridge', BRIDGE)
            if not self.disabled_applied or changed:
                # STPなし：全ポート・全ツリーを転送にする（ループを組むとストームになる。Ciscoのno spanning-treeと同じ）
                self.set_kernel_states({(n, k): 3 for n in ports for k in self.kernel_mstis(cfg)})
                self.disabled_applied = True
            self.bridge_key, self.port_keys = None, {}
            return
        self.disabled_applied = False
        if not present:
            mstpctl('addbridge', BRIDGE)
            self.bridge_key, self.port_keys = None, {}
        key = json.dumps([st, mst_view(cfg)], sort_keys=True)
        if key != self.bridge_key:
            self.apply_bridge(cfg, st)
            self.bridge_key = key
            changed = True
        for name in list(self.port_keys):
            if name not in ports:  # bridgeから外れた（channel-groupに入れた等）。戻ってきたら入れ直す
                self.port_keys.pop(name)
        for name in ports:
            p = port_view(cfg, name)
            # ifindexも含める：bondの作り直し等でデバイスが新しくなったら入れ直す
            pkey = json.dumps([p, st['mode'], oper_edge(st, p), oper_bpduguard(st, p), port_speed(name), iface_index(name)], sort_keys=True)
            if self.port_keys.get(name) != pkey and self.apply_port(name, p, st):
                self.port_keys[name] = pkey
                changed = True
        if changed or time.time() - self.last_sync > 5:
            self.sync_states(cfg, ports)
            self.last_sync = time.time()

    def kernel_mstis(self, cfg):
        return {CIST_KMSTI} | set(vlan_to_msti(cfg).values())

    def sync_vlan_msti(self, cfg):
        """ブリッジにあるVLANを、設定どおりのカーネルのMSTIに割り当てる。変えたらTrue。
        MSTI 0のままのVLANはポートの状態（STP無効なので常に転送）で流れてループになるので、必ずどこかに割り当てる"""
        want = vlan_to_msti(cfg)
        r = sh('bridge', '-j', 'vlan', 'global', 'show', 'dev', BRIDGE)
        try:
            entries = json.loads(r.stdout or '[]')
        except ValueError:
            return False
        wrong = []  # (vid, 割り当てるべきMSTI)
        for entry in entries:
            # 同じ設定のVLANは vlan〜vlanEnd の範囲にまとめて返ってくる
            for v in entry.get('vlans', []):
                for vid in range(v['vlan'], v.get('vlanEnd', v['vlan']) + 1):
                    kmsti = want.get(vid, CIST_KMSTI)
                    if v.get('msti') != kmsti:
                        wrong.append((vid, kmsti))
        # 連続していて同じMSTIのものは範囲でまとめて設定する（全VLAN許可のトランクだと4094個あるため）
        start = None
        for idx, (vid, kmsti) in enumerate(wrong):
            if start is None:
                start = (vid, kmsti)
            nxt = wrong[idx + 1] if idx + 1 < len(wrong) else None
            if nxt is None or nxt != (vid + 1, kmsti):
                rng = str(start[0]) if start[0] == vid else f'{start[0]}-{vid}'
                sh('bridge', 'vlan', 'global', 'set', 'vid', rng, 'dev', BRIDGE, 'msti', str(kmsti))
                start = None
        return bool(wrong)

    def apply_bridge(self, cfg, st):
        mstpctl('setforcevers', BRIDGE, {'stp': 'stp', 'rapid-stp': 'rstp', 'mstp': 'mstp'}[st['mode']])
        # タイマーには相互の制約（max-age <= 2*(forward-1) 等）があるので、順番を変えて2回入れる
        for _ in range(2):
            mstpctl('setfdelay', BRIDGE, str(st['forward']))
            mstpctl('setmaxage', BRIDGE, str(st['max_age']))
            mstpctl('sethello', BRIDGE, str(st['hello']))
        mstpctl('settreeprio', BRIDGE, '0', str(st['priority'] // 4096))
        mst = mst_view(cfg)
        want = {int(i) for i in mst['instances']} if st['mode'] == 'mstp' else set()
        have = {int(i) for i in ((mstpctl('showmstilist', BRIDGE, as_json=True) or {}).get('mstids') or [])} - {0}
        for i in have - want:
            mstpctl('deletetree', BRIDGE, str(i))
        for i in want - have:
            mstpctl('createtree', BRIDGE, str(i))
        # 同じリージョンにするため、名前の既定は全スイッチ共通の値にする（mstpdの既定はMACアドレスでスイッチごとに違う）
        mstpctl('setmstconfid', BRIDGE, str(mst['revision']), mst['name'] or 'default')
        mapped = vlan_to_msti(cfg)
        fids = [f'0:{format_vlan_list([v for v in ALL_VLANS if v not in mapped])}']
        fids += [f'{i}:{format_vlan_list(sorted(v for v, m in mapped.items() if m == i))}' for i in sorted(want)]
        mstpctl('setvid2fid', BRIDGE, *fids)
        mstpctl('setfid2mstid', BRIDGE, '0:0', *[f'{i}:{i}' for i in sorted(want)])
        for i in sorted(want):
            mstpctl('settreeprio', BRIDGE, str(i), str(int(mst['priority'].get(str(i), 32768)) // 4096))

    def apply_port(self, name, p, st):
        """mstpdにまだポートが無い（ブリッジに入れた直後）と失敗するので、その時はFalseで次回やり直す"""
        cost = p['stp_cost'] or (0 if st['mode'] == 'mstp' else short_path_cost(port_speed(name)))  # 0＝mstpdの自動（長いコスト）
        yes = lambda b: 'yes' if b else 'no'  # noqa: E731
        results = [
            mstpctl('setportpathcost', BRIDGE, name, str(cost)),
            mstpctl('settreeportprio', BRIDGE, name, '0', str(p['stp_port_priority'] // 16)),
            # Ciscoと同じく、portfastでないポートは自動でエッジにしない
            mstpctl('setportautoedge', BRIDGE, name, 'no'),
            mstpctl('setportadminedge', BRIDGE, name, yes(oper_edge(st, p))),
            mstpctl('setbpduguard', BRIDGE, name, yes(oper_bpduguard(st, p))),
            mstpctl('setportbpdufilter', BRIDGE, name, yes(p['bpdufilter'])),
            mstpctl('setportrestrrole', BRIDGE, name, yes(p['guard_root'])),
        ]
        return all(r.returncode == 0 for r in results)

    def sync_states(self, cfg, ports):
        """mstpdのポート状態をカーネルに合わせ直す（VLANを足した直後などにずれるため）"""
        want = {}
        for d in mstpctl('showportdetail', BRIDGE, as_json=True) or []:
            want[(d['port'], CIST_KMSTI)] = STATE_TO_KERNEL.get(d.get('state'), 4)
        for i in sorted(set(vlan_to_msti(cfg).values())):
            for name in ports:
                d = mstpctl('showtreeport', BRIDGE, name, str(i), as_json=True)
                if d:
                    want[(name, i)] = STATE_TO_KERNEL.get(d.get('state'), 4)
        self.set_kernel_states(want)

    def set_kernel_states(self, want):
        current = {}
        try:
            for entry in json.loads(sh('bridge', '-j', 'mst', 'show').stdout or '[]'):
                for m in entry.get('mst', []):
                    current[(entry['ifname'], m['msti'])] = m['state']
        except ValueError:
            pass
        names = {v: k for k, v in STATE_TO_KERNEL.items() if k not in ('discarding',)}
        for (name, kmsti), state in want.items():
            if current.get((name, kmsti)) != names.get(state):
                sh('bridge', 'mst', 'set', 'dev', name, 'msti', str(kmsti), 'state', str(state))


def bpdu_guard_error(name):
    d = mstpctl('showportdetail', BRIDGE, name, as_json=True)
    return bool(d) and d[0].get('bpdu-guard-error') == 'yes'


BPDU_MAC = '01:80:c2:00:00:00'
LLDP_MAC = '01:80:c2:00:00:0e'
CDP_MAC = '01:00:0c:cc:cc:cc'


def prepare_port(name):
    """ブリッジに入れる前に、入口でBPDUを捨てるフィルタを付ける（mstpdはその手前のタップで受け取る）。
    CDPもスイッチが受け取って終わりにする（ブリッジはCDPの宛先MACを転送してしまうため。lldpdはタップで受け取る）"""
    sh('tc', 'qdisc', 'add', 'dev', name, 'clsact')
    sh('tc', 'filter', 'add', 'dev', name, 'ingress', 'protocol', 'all', 'pref', '1',
       'flower', 'dst_mac', BPDU_MAC, 'action', 'drop')
    sh('tc', 'filter', 'add', 'dev', name, 'ingress', 'protocol', 'all', 'pref', '2',
       'flower', 'dst_mac', CDP_MAC, 'action', 'drop')


def is_up_flag(name):
    try:
        return bool(int(read_sys(f'/sys/class/net/{name}/flags', '0x0'), 16) & 1)
    except ValueError:
        return False


def carrier(name):
    return read_sys(f'/sys/class/net/{name}/carrier') == '1'


STATS_KEYS = ('rx_packets', 'rx_bytes', 'rx_dropped', 'rx_errors', 'rx_crc_errors', 'multicast',
              'tx_packets', 'tx_bytes', 'tx_dropped', 'tx_errors', 'collisions')
RATES = f'{RUN_DIR}/rates.json'
COUNTERS_BASE = f'{RUN_DIR}/counters.json'


def read_stats(name):
    out = {}
    for k in STATS_KEYS:
        try:
            out[k] = int(read_sys(f'/sys/class/net/{name}/statistics/{k}', '0'))
        except ValueError:
            out[k] = 0
    return out


# ---- LLDP / CDP（2026-10-14〜） ----
# lldpdを動かし、LLDPとCDPv2の両方を送受信する。Ciscoと同じく既定はCDPだけ有効（cdp run）、
# LLDPは lldp run で有効にする。止める時はlldpdはそのままで、送信はポートの出口（tc）でフレームを捨て、
# 受信は表示しないことで実現する（lldpdはプロトコルごとに止められないため）

LLDP_PLATFORM = 'FNL-L2SW'


def discovery_view(cfg):
    d = cfg.get('discovery', {})
    return {'lldp': d.get('lldp', False), 'cdp': d.get('cdp', True)}


class LldpAgent:
    # lldpdは30秒ごとに送る。これだけ送信数が増えなければ止まっているとみなす
    STALL_SEC = 75

    def __init__(self):
        self.proc = None
        self.hostname = None
        self.filters = {}  # ポート → (ifindex, LLDPを止めるか, CDPを止めるか)
        self.last_check = 0
        self.last_tx = None
        self.tx_at = 0

    def tick(self, cfg, ports):
        if self.proc is None or self.proc.poll() is not None:
            # -ccc：CDPv2を常に送る、-l：LLDPを常に送る、-H 0：同じ相手からのLLDPとCDPを両方残す
            self.proc = subprocess.Popen(
                ['lldpd', '-d', '-ccc', '-l', '-H', '0', '-k', '-I', 'eth*,!eth0', '-P', LLDP_PLATFORM,
                 '-S', f'FreeNetworkLab {"L3" if PLUGINS else "L2"} switch'],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
            self.hostname = None
            self.last_tx, self.tx_at = None, time.time()
            return
        if self.stalled(ports):
            # lldpdは監視役と本体の2つのプロセスなので、まとめて止める
            for sig, wait in ((signal.SIGTERM, 5), (signal.SIGKILL, None)):
                try:
                    os.killpg(self.proc.pid, sig)
                    self.proc.wait(wait)
                except (OSError, subprocess.TimeoutExpired):
                    pass
            self.proc = None
            return
        if self.hostname != cfg['hostname']:
            r = sh('lldpcli', 'configure', 'system', 'hostname', cfg['hostname'], timeout=5)
            if r.returncode == 0:
                sh('lldpcli', 'configure', 'lldp', 'portidsubtype', 'ifname', timeout=5)
                sh('lldpcli', 'configure', 'system', 'capabilities', 'enabled', 'bridge', timeout=5)
                sh('lldpcli', 'configure', 'system', 'ip', 'management', 'pattern', 'vlan*', timeout=5)
                self.hostname = cfg['hostname']
        g = discovery_view(cfg)
        for name in ports:
            p = port_view(cfg, name)
            want = (read_sys(f'/sys/class/net/{name}/ifindex'), not (g['lldp'] and p['lldp_tx']), not (g['cdp'] and p['cdp']))
            if self.filters.get(name) == want:
                continue
            sh('tc', 'qdisc', 'add', 'dev', name, 'clsact')
            for pref, mac, drop in (('3', LLDP_MAC, want[1]), ('4', CDP_MAC, want[2])):
                sh('tc', 'filter', 'del', 'dev', name, 'egress', 'pref', pref)
                if drop:
                    sh('tc', 'filter', 'add', 'dev', name, 'egress', 'protocol', 'all', 'pref', pref,
                       'flower', 'dst_mac', mac, 'action', 'drop')
            self.filters[name] = want

    def stalled(self, ports):
        """lldpdが送らなくなっていないか（30秒ごとに確かめる）。ラボの起動直後、ポートが組み上がる途中で
        lldpdが立ち上がると、送信も受信もしないまま止まることがあった（2026-10-15、本番のラボで確認。
        lldpd側の原因は未特定で、起動し直すと直る）。つながっているポートがない時は送らないので見ない"""
        now = time.time()
        if now - self.last_check < 30:
            return False
        self.last_check = now
        if not any(carrier(n) for n in ports):
            self.last_tx, self.tx_at = None, now
            return False
        try:
            # lldpd自体が固まっていても待ち続けないよう、時間を区切る
            r = subprocess.run(['lldpcli', '-f', 'json0', 'show', 'statistics', 'summary'],
                               capture_output=True, text=True, timeout=5)
            tx = int(json.loads(r.stdout)['lldp'][0]['summary'][0]['tx'][0]['tx'])
        except (subprocess.TimeoutExpired, ValueError, KeyError, IndexError, TypeError):
            tx = None
        if tx is not None and tx != self.last_tx:
            self.last_tx, self.tx_at = tx, now
            return False
        return now - self.tx_at > self.STALL_SEC


def parse_age(text):
    m = re.match(r'(\d+) days?, (\d+):(\d+):(\d+)', text or '')
    if not m:
        return 0
    d, h, mi, se = (int(x) for x in m.groups())
    return ((d * 24 + h) * 60 + mi) * 60 + se


def neighbors(cfg, protocol):
    """lldpdの近隣情報のうち、protocol（'LLDP' / 'CDP'）で受け取ったもの"""
    r = sh('lldpcli', '-f', 'json0', 'show', 'neighbors', 'details')
    try:
        ifaces = json.loads(r.stdout)['lldp'][0].get('interface', [])
    except (ValueError, KeyError, IndexError):
        return []
    v0 = lambda lst, key='value', default='': (lst or [{}])[0].get(key, default)  # noqa: E731
    out = []
    for i in ifaces:
        if not i.get('via', '').startswith(protocol):
            continue
        p = port_view(cfg, i['name'])
        if (protocol == 'LLDP' and not p['lldp_rx']) or (protocol == 'CDP' and not p['cdp']):
            continue
        ch = (i.get('chassis') or [{}])[0]
        po = (i.get('port') or [{}])[0]
        descr = v0(ch.get('descr'))
        ttl = int(v0(po.get('ttl'), default='120') or 120)
        out.append({
            'local': i['name'], 'name': v0(ch.get('name')) or v0(ch.get('id')), 'chassis_id': v0(ch.get('id')),
            'port': v0(po.get('id')), 'port_descr': v0(po.get('descr')), 'descr': descr,
            'platform': descr.split(' running on')[0] if ' running on' in descr else '',
            'hold': max(0, ttl - parse_age(i.get('age'))),
            'caps': [c['type'] for c in ch.get('capability', [])],
            'enabled': [c['type'] for c in ch.get('capability', []) if c.get('enabled')],
            'mgmt': [m.get('value') for m in ch.get('mgmt-ip', []) if ':' not in m.get('value', '')],
        })
    return sorted(out, key=lambda n: (iface_key(n['local']), n['name']))


LLDP_CAP = {'Router': 'R', 'Bridge': 'B', 'Telephone': 'T', 'Docsis': 'C', 'Wlan': 'W', 'Repeater': 'P', 'Station': 'S', 'Other': 'O'}
CDP_CAP = {'Router': 'R', 'Bridge': 'S', 'Telephone': 'P', 'Repeater': 'r', 'Station': 'H'}


def show_lldp_neighbors(cfg, detail=False):
    if not discovery_view(cfg)['lldp']:
        return '% LLDP is not enabled'
    ns = neighbors(cfg, 'LLDP')
    if detail:
        out = []
        for n in ns:
            out += ['------------------------------------------------', f'Local Intf: {n["local"]}',
                    f'Chassis id: {cisco_mac(n["chassis_id"])}', f'Port id: {n["port"]}',
                    f'Port Description: {n["port_descr"]}', f'System Name: {n["name"]}', '', 'System Description:',
                    n['descr'], '', f'Time remaining: {n["hold"]} seconds',
                    'System Capabilities: ' + ','.join(LLDP_CAP.get(c, 'O') for c in n['caps']),
                    'Enabled Capabilities: ' + ','.join(LLDP_CAP.get(c, 'O') for c in n['enabled']),
                    'Management Addresses:'] + ([f'    IP: {ip}' for ip in n['mgmt']] or ['    - not advertised']) + ['']
        return '\n'.join(out + [f'Total entries displayed: {len(ns)}'])
    out = ['Capability codes:', '    (R) Router, (B) Bridge, (T) Telephone, (C) DOCSIS Cable Device',
           '    (W) WLAN Access Point, (P) Repeater, (S) Station, (O) Other', '',
           f'{"Device ID":<21}{"Local Intf":<15}{"Hold-time":<11}{"Capability":<16}Port ID']
    out += [f'{n["name"][:20]:<21}{n["local"]:<15}{n["hold"]:<11}{",".join(LLDP_CAP.get(c, "O") for c in n["enabled"]):<16}{n["port"]}'
            for n in ns]
    return '\n'.join(out + ['', f'Total entries displayed: {len(ns)}'])


def show_cdp_neighbors(cfg, detail=False):
    if not discovery_view(cfg)['cdp']:
        return '% CDP is not enabled'
    ns = neighbors(cfg, 'CDP')
    if detail:
        out = []
        for n in ns:
            caps = ' '.join({'Router': 'Router', 'Bridge': 'Switch', 'Station': 'Host'}.get(c, c) for c in n['enabled'])
            out += ['-------------------------', f'Device ID: {n["name"]}', 'Entry address(es): ']
            out += [f'  IP address: {ip}' for ip in n['mgmt']]
            out += [f'Platform: {n["platform"] or "unknown"},  Capabilities: {caps}',
                    f'Interface: {n["local"]},  Port ID (outgoing port): {n["port"]}', f'Holdtime : {n["hold"]} sec', '',
                    'Version :', n['descr'].split('running on')[-1].strip(), '']
        return '\n'.join(out + [f'Total cdp entries displayed : {len(ns)}'])
    out = ['Capability Codes: R - Router, T - Trans Bridge, B - Source Route Bridge',
           '                  S - Switch, H - Host, I - IGMP, r - Repeater, P - Phone', '',
           f'{"Device ID":<17}{"Local Intrfce":<18}{"Holdtme":<11}{"Capability":<12}{"Platform":<10}Port ID']
    out += [f'{n["name"][:16]:<17}{n["local"]:<18}{n["hold"]:<11}{" ".join(CDP_CAP.get(c, "") for c in n["enabled"]):<12}'
            f'{(n["platform"] or "")[:9]:<10}{n["port"]}' for n in ns]
    return '\n'.join(out + ['', f'Total cdp entries displayed : {len(ns)}'])


def show_lldp(cfg):
    if not discovery_view(cfg)['lldp']:
        return '% LLDP is not enabled'
    return '\n'.join(['', 'Global LLDP Information:', '    Status: ACTIVE', '    LLDP advertisements are sent every 30 seconds',
                      '    LLDP hold time advertised is 120 seconds', '    LLDP interface reinitialisation delay is 2 seconds'])


def show_cdp(cfg):
    if not discovery_view(cfg)['cdp']:
        return '% CDP is not enabled'
    return '\n'.join(['Global CDP information:', '        Sending CDP packets every 30 seconds',
                      '        Sending a holdtime value of 120 seconds', '        Sending CDPv2 advertisements is  enabled'])


# ---- ポートセキュリティ（2026-10-14〜） ----
# ブリッジのポートを locked（知らない送信元MACのフレームを捨てる）＋ mab（その時に「locked」のエントリを
# 作って知らせる）にし、エージェントがそのエントリを見て、上限以内なら固定のエントリ（static）にして通す。
# 上限を超えたら違反（protect：捨てるだけ、restrict：捨てて数える・ログ、shutdown：err-disabled）

PSEC_STATE = f'{RUN_DIR}/psec.json'


def psec_state():
    return read_json(PSEC_STATE, {})


class PsecAgent:
    def __init__(self):
        self.flags = {}  # ポート → locked/mabを入れたか
        self.applied = {}  # ポート → 入れた固定エントリ {(mac, vlan)}
        self.last_seen = {}  # (ポート, mac) → 最後に違反として数えた時刻

    def tick(self, cfg, errdisabled):
        state = psec_state()
        before = json.dumps(state, sort_keys=True)
        locked = {}
        need_fdb = any(port_view(cfg, n)['psec']['enabled'] for n in system_ports())
        if need_fdb or self.applied:
            try:
                for e in json.loads(sh('bridge', '-j', 'fdb', 'show', 'br', BRIDGE).stdout or '[]'):
                    if 'locked' in e.get('flags', []):
                        locked.setdefault(e.get('ifname'), []).append((e.get('mac'), e.get('vlan', 1)))
            except ValueError:
                pass
        sticky_add = {}
        for name in system_ports():
            p = port_view(cfg, name)
            ps = p['psec']
            on = ps['enabled'] and p['mode'] == 'access' and not member_of(cfg, name)
            if self.flags.get(name) != on:
                sh('bridge', 'link', 'set', 'dev', name, 'locked', 'on' if on else 'off', 'mab', 'on' if on else 'off')
                self.flags[name] = on
            st = state.setdefault(name, {'dynamic': [], 'violations': 0, 'last': ''})
            vlan = p['access_vlan']
            if not on:
                st['dynamic'] = []
                self.reconcile(name, set())
                if not st['violations'] and not st['last']:
                    state.pop(name)
                continue
            # リンクが落ちたら学習済み（dynamic）の安全なMACは消える（Ciscoと同じ。stickyと固定は残る）
            if link_status(name, p) != 'connected':
                st['dynamic'] = []
            secure = {(parse_mac(m['mac']), vlan) for m in ps['macs']} | {(m, vlan) for m in st['dynamic']}
            dels = []
            for mac, v in locked.get(name, [])[:100]:  # MACを大量に流されても1周期で処理する数を絞る
                dels.append(f'fdb del {mac} dev {name} master vlan {v}')
                if (mac, v) in secure:
                    continue
                if v == vlan and len(secure) < ps['max']:
                    secure.add((mac, v))
                    st['last'] = f'{mac}:{v}'
                    if ps['sticky']:
                        sticky_add.setdefault(name, []).append(mac)
                    else:
                        st['dynamic'].append(mac)
                    continue
                # 違反
                if ps['violation'] == 'protect':
                    continue
                now = time.time()
                if now - self.last_seen.get((name, mac), 0) < 1:
                    continue
                self.last_seen[(name, mac)] = now
                st['violations'] += 1
                st['last'] = f'{mac}:{v}'
                log_event(f'%PORT_SECURITY-2-PSECURE_VIOLATION: Security violation occurred, caused by MAC address '
                          f'{cisco_mac(mac)} on port {name}.')
                if ps['violation'] == 'shutdown' and name not in errdisabled:
                    errdisabled[name] = 'psecure-violation'
                    save_errdisabled(errdisabled)
                    sh('ip', 'link', 'set', name, 'down')
                    log_event(f'%PM-4-ERR_DISABLE: psecure-violation error detected on {name}, putting {name} in err-disable state')
                    st['dynamic'] = []
                    secure = {(parse_mac(m['mac']), vlan) for m in ps['macs']}
                    break
            if dels:  # lockedエントリはまとめて1回で消す（1件ごとにプロセスを起動しない）
                try:
                    subprocess.run(['bridge', '-force', '-batch', '-'], input='\n'.join(dels) + '\n',
                                   capture_output=True, text=True, timeout=10)
                except subprocess.TimeoutExpired:
                    pass
            self.reconcile(name, secure)
        for key in [k for k, t in self.last_seen.items() if time.time() - t > 60]:
            del self.last_seen[key]  # 違反の記録が増え続けないよう古いものを捨てる
        if sticky_add:
            # stickyで覚えたMACはrunning-configに入る（write memoryすれば残る。Ciscoと同じ）
            run = load(RUNNING)
            for name, macs in sticky_add.items():
                ps = port_cfg(run, name).setdefault('psec', {})
                lst = ps.setdefault('macs', [])
                for mac in macs:
                    if not any(parse_mac(m['mac']) == mac for m in lst):
                        lst.append({'mac': mac, 'sticky': True})
            save(RUNNING, run)
        if json.dumps(state, sort_keys=True) != before:
            save(PSEC_STATE, state)

    def reconcile(self, name, want):
        have = self.applied.get(name, set())
        for mac, v in have - want:
            sh('bridge', 'fdb', 'del', mac, 'dev', name, 'master', 'vlan', str(v))
        done = have & want
        for mac, v in want - have:
            if sh('bridge', 'fdb', 'replace', mac, 'dev', name, 'master', 'static', 'vlan', str(v)).returncode == 0:
                done.add((mac, v))
        if done:
            self.applied[name] = done
        else:
            self.applied.pop(name, None)


def bond_info(po):
    """bondの設定（mode・lacp_active）。無ければNone"""
    if not os.path.exists(f'/sys/class/net/{po}'):
        return None
    # sysfsの値は「802.3ad 4」「on 1」の形
    return {'mode': (read_sys(f'/sys/class/net/{po}/bonding/mode', '') or '').split(' ')[0],
            'lacp_active': (read_sys(f'/sys/class/net/{po}/bonding/lacp_active', '') or '').split(' ')[0]}


def read_bonding(po):
    """/proc/net/bonding/poN を読む。{'active_agg': 1, 'slaves': {'eth1': {...}}}"""
    try:
        with open(f'/proc/net/bonding/{po}') as f:
            text = f.read()
    except OSError:
        return {'active_agg': None, 'slaves': {}}
    result = {'active_agg': None, 'slaves': {}}
    m = re.search(r'Active Aggregator Info:\s*\n\s*Aggregator ID: (\d+)', text)
    if m:
        result['active_agg'] = int(m.group(1))
    for block in text.split('Slave Interface: ')[1:]:
        name = block.split('\n', 1)[0].strip()
        sl = {'mii': re.search(r'MII Status: (\w+)', block).group(1) if re.search(r'MII Status: (\w+)', block) else 'down'}
        m = re.search(r'Aggregator ID: (\d+)', block)
        sl['agg'] = int(m.group(1)) if m else None
        for side in ('actor', 'partner'):
            part = block.split(f'details {side} lacp pdu:')[-1] if f'details {side} lacp pdu:' in block else ''
            get = lambda key: (re.search(key + r': ([^\n]+)', part) or [None, None])[1]  # noqa: E731
            sl[side] = {'mac': (get('system mac address') or '').strip(), 'key': (get('oper key') or '').strip(),
                        'prio': (get('port priority') or '').strip(), 'port': (get('port number') or '').strip(),
                        'state': int((get('port state') or '0').strip() or 0)}
        result['slaves'][name] = sl
    return result


def lacp_member_state(cfg, po, member, bonding=None):
    """メンバーの状態（show etherchannel summaryの記号）：P＝まとまっている、D＝リンクダウン、
    I＝相手がLACPを話さず単独、s＝まとまれない（別の集約に入った）"""
    groups = channel_groups(cfg)
    n = int(po[2:])
    if n not in groups or not os.path.exists(f'/sys/class/net/{member}'):
        return 'D'
    if not carrier(member) or link_status(member, port_view(cfg, member)) != 'connected':
        return 'D'
    b = bonding or read_bonding(po)
    sl = b['slaves'].get(member)
    if not sl or sl['mii'] != 'up':
        return 'D'
    if groups[n]['mode'] == 'on':
        return 'P'
    if sl['partner']['mac'] in ('', '00:00:00:00:00:00'):
        return 'I'
    if sl['agg'] != b['active_agg']:
        return 's'
    return 'P' if sl['actor']['state'] & 0x3c == 0x3c else 'w'


class Agent:
    """running-configをbr0とカーネルに反映し続ける（swcli --agent、コンテナのメイン）"""

    def __init__(self):
        self.stp = StpAgent()
        # err-disabledからshutdownで戻したポート。mstpdのBPDU Guardのエラーはポートが上がるまで残るので、
        # 次にno shutdownで上げる時はそれを見ずに上げる（上がるとmstpdがエラーを消す）
        self.recovering = set()
        # ポートのVLANの確認（bridge vlan show）は全VLAN許可のトランクがあると重いので、設定が変わった時・
        # ポートが増えた時と10秒ごとだけ行う（毎秒やるとスイッチ1台でCPUを数%使っていた）
        self.last_vlan_check, self.last_mtime, self.last_ports = 0.0, None, None
        self.current = {}
        self.status = {}  # ポート → 前回の状態（ログを出すため）
        self.applied_aging = None
        self.applied_static = set()  # (mac, vlan, port)
        self.bond_warned = set()
        self.bond_tried = {}  # (メンバー, po) → 最後にbondへ入れ直そうとした時刻（失敗し続けてもリンクを揺らし続けない）
        self.last_rate = 0.0
        self.prev_stats = {}
        self.last_rotate = 0.0
        self.svi_status = {}
        self.lldp = LldpAgent()
        self.psec = PsecAgent()
        threading.Thread(target=LogForwarder().run, daemon=True).start()   # step()が重い時もあるので、別のスレッドで
        self.dot1x = Dot1xAgent()
        self.dot1x_was_open = False
        self.last_route_check = 0.0
        self.bridge_proto = None  # ブリッジに設定済みのVLANのプロトコル（802.1Q／802.1ad）
        self.svi_proto = {}       # SVIごとの、作ったときのプロトコル

    def run(self):
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
        os.makedirs(RUN_DIR, exist_ok=True)
        if not os.path.exists(RUNNING):
            save(RUNNING, load(STARTUP) if os.path.exists(STARTUP) else default_config())
        while True:
            try:
                self.step()
            except Exception as e:  # 1回の失敗で止まらないように
                print(f'agent: {e}', file=sys.stderr)
            time.sleep(1)

    def step(self):
        if not os.path.exists(f'/sys/class/net/{BRIDGE}'):
            # カーネルのSTPは使わず（stp_state 0）、mstpdの決めた状態をMSTのポート状態として入れる
            sh('ip', 'link', 'add', BRIDGE, 'type', 'bridge', 'stp_state', '0', 'vlan_filtering', '1', 'mst_enabled', '1')
            self.bridge_proto = None
        if not is_up_flag(BRIDGE):
            sh('ip', 'link', 'set', BRIDGE, 'up')
        cfg = load(RUNNING)
        mtime = os.path.getmtime(RUNNING) if os.path.exists(RUNNING) else None
        self.sync_bonds(cfg)
        ports = bridge_ports(cfg)  # ブリッジに入るポート（channel-groupのメンバーの代わりにpoN）
        self.sync_vlan_protocol(cfg, ports)
        dot1x_changed = self.dot1x.tick(cfg, cfg.get('hostname') or 'switch')
        check_vlans = (mtime != self.last_mtime or ports != self.last_ports or time.time() - self.last_vlan_check > 10
                       or dot1x_changed)
        if check_vlans:
            self.current = current_vlans()
            self.last_vlan_check, self.last_mtime, self.last_ports = time.time(), mtime, ports
        changed = self.sync_ports(cfg, ports, check_vlans)
        self.stp.tick(cfg, ports, changed)
        self.sync_mac(cfg)
        self.sync_svi(cfg)
        for plugin in PLUGINS:
            plugin.tick(cfg)
        self.lldp.tick(cfg, system_ports())
        self.psec.tick(cfg, load_errdisabled())
        self.sample_rates(system_ports() + [n for n in ports if n.startswith('po')])
        if time.time() - self.last_rotate > 30:
            rotate_log()
            self.last_rotate = time.time()

    def sync_ports(self, cfg, ports, check_vlans):
        """ethの上げ下げ（shutdown・ケーブルを抜く・err-disabled）と、ブリッジのポート（ports）のVLAN"""
        try:
            with open(RECOVERING) as f:
                self.recovering |= set(f.read().split())
            os.remove(RECOVERING)
        except OSError:
            pass
        errdisabled = load_errdisabled()
        before = dict(errdisabled)
        unplugged = load_unplugged()
        changed = False
        for name in ports:
            if not os.path.exists(f'/sys/class/net/{name}'):
                continue
            if not os.path.exists(f'/sys/class/net/{name}/master'):
                prepare_port(name)
                sh('ip', 'link', 'set', name, 'master', BRIDGE)
                if check_vlans:
                    self.current[name] = set()
            if name.startswith('po'):
                p = port_view(cfg, name)
                if is_up_flag(name) == p['shutdown']:
                    sh('ip', 'link', 'set', name, 'down' if p['shutdown'] else 'up')
            vp = dot1x_effective_view(cfg, name, port_view(cfg, name), name in self.dot1x.open)
            if check_vlans and self.current.get(name, set()) != desired_vlans(vp):
                apply_port(name, vp)
                changed = True
        for name in system_ports():
            p = port_view(cfg, name)
            if member_of(cfg, name) and not os.path.exists(f'/sys/class/net/{name}/master'):
                continue  # これからbondに入れる（sync_bonds）
            is_up = is_up_flag(name)
            if p['shutdown']:
                if name in errdisabled:  # Ciscoと同じく shutdown → no shutdown でerr-disabledから戻す
                    errdisabled.pop(name)
                    self.recovering.add(name)
                if is_up:
                    sh('ip', 'link', 'set', name, 'down')
            elif name in unplugged:
                if is_up:
                    sh('ip', 'link', 'set', name, 'down')
            elif name in errdisabled:
                if is_up:
                    sh('ip', 'link', 'set', name, 'down')
            elif not is_up:
                # BPDU Guardで止められたポート（mstpdがdownにする）は、err-disabledとして落としたままにする
                if name not in self.recovering and bpdu_guard_error(name):
                    errdisabled[name] = 'bpduguard'
                    log_event(f'%SPANTREE-2-BLOCK_BPDUGUARD: Received BPDU on port {name} with BPDU Guard enabled. Disabling port.')
                    log_event(f'%PM-4-ERR_DISABLE: bpduguard error detected on {name}, putting {name} in err-disable state')
                else:
                    sh('ip', 'link', 'set', name, 'up')
                    self.recovering.discard(name)
        if errdisabled != before:
            save_errdisabled(errdisabled)
        self.log_status_changes(cfg, sorted(set(system_ports()) | set(ports), key=iface_key), errdisabled, unplugged)
        return changed

    def sync_bonds(self, cfg):
        """channel-groupをbond（poN）に反映する"""
        groups = channel_groups(cfg)
        for n, g in groups.items():
            po = f'po{n}'
            kind = 'balance-xor' if g['mode'] == 'on' else '802.3ad'
            lacp_active = 'off' if g['mode'] == 'passive' else 'on'
            info = bond_info(po)
            if info is not None and (info.get('mode') != kind or (kind == '802.3ad' and info.get('lacp_active') != lacp_active)):
                sh('ip', 'link', 'del', po)  # モードはメンバーがいると変えられないので作り直す
                info = None
            if info is None:
                args = ['ip', 'link', 'add', po, 'type', 'bond', 'mode', kind, 'miimon', '100', 'xmit_hash_policy', 'layer2+3']
                if kind == '802.3ad':
                    args += ['lacp_active', lacp_active]
                sh(*args)
                self.last_vlan_check = 0.0
            for m in g['members']:
                if not os.path.exists(f'/sys/class/net/{m}'):
                    continue
                if os.path.basename(os.path.realpath(f'/sys/class/net/{m}/master')) != po:
                    if time.time() - self.bond_tried.get((m, po), 0) < 10:
                        continue
                    self.bond_tried[(m, po)] = time.time()
                    up = is_up_flag(m)
                    sh('ip', 'link', 'set', m, 'down')
                    sh('ip', 'link', 'set', m, 'nomaster')
                    # BPDUはbondに届けてから捨てる（mstpdはpoNで受け取る）。メンバーの入口では捨てない
                    sh('tc', 'filter', 'del', 'dev', m, 'ingress', 'pref', '1')
                    r = sh('ip', 'link', 'set', m, 'master', po)
                    if r.returncode != 0 and (m, po) not in self.bond_warned:
                        self.bond_warned.add((m, po))  # 失敗が続いても警告は1回だけ（ログを溢れさせない）
                        log_event(f'%EC-5-ERRPROT: Failed to add {m} to {po}: {r.stderr.strip()}')
                    if r.returncode != 0:
                        self.bond_tried[(m, po)] = time.time() + 290  # 失敗し続けるなら5分は触らない（リンクを揺らさない）
                    else:
                        self.bond_warned.discard((m, po))
                    if up:
                        sh('ip', 'link', 'set', m, 'up')
        members = {m for g in groups.values() for m in g['members']}
        for name in system_ports():
            master = os.path.basename(os.path.realpath(f'/sys/class/net/{name}/master')) if os.path.exists(f'/sys/class/net/{name}/master') else None
            if master and master.startswith('po') and name not in members:
                sh('ip', 'link', 'set', name, 'nomaster')  # channel-groupから外した。次のsync_portsでブリッジに戻す
        for name in os.listdir('/sys/class/net'):
            m = re.fullmatch(r'po(\d+)', name)
            if m and int(m.group(1)) not in groups:
                sh('ip', 'link', 'del', name)
        self.log_bundles(cfg, groups)

    def log_bundles(self, cfg, groups):
        now = set()
        for n, g in groups.items():
            for m in g['members']:
                if lacp_member_state(cfg, f'po{n}', m) == 'P':
                    now.add((m, n))
        before = getattr(self, 'bundled', None)
        if before is not None:
            for m, n in sorted(now - before):
                log_event(f'%EC-5-BUNDLE: Interface {m} joined port-channel Po{n}')
            for m, n in sorted(before - now):
                log_event(f'%EC-5-UNBUNDLE: Interface {m} left the port-channel Po{n}')
        self.bundled = now

    def log_status_changes(self, cfg, ports, errdisabled, unplugged):
        for name in ports:
            now = port_status(name, port_view(cfg, name), errdisabled, unplugged)
            before = self.status.get(name)
            if before is not None and before != now:
                log_link_change(name, before, now)
            self.status[name] = now
        for name in list(self.status):
            if name not in ports:
                self.status.pop(name)

    def sync_mac(self, cfg):
        m = mac_view(cfg)
        if m['aging'] != self.applied_aging:
            sh('ip', 'link', 'set', BRIDGE, 'type', 'bridge', 'ageing_time', str(m['aging'] * 100))
            self.applied_aging = m['aging']
        want = {(e['mac'], e['vlan'], e['iface']) for e in m['static'] if os.path.exists(f'/sys/class/net/{e["iface"]}')}
        for mac, vlan, port in self.applied_static - want:
            sh('bridge', 'fdb', 'del', mac, 'dev', port, 'master', 'vlan', str(vlan))
        done = self.applied_static & want
        for mac, vlan, port in want - self.applied_static:
            # 失敗（VLANがまだ無い等）したら記録しない。次の周期で入れ直す
            if sh('bridge', 'fdb', 'replace', mac, 'dev', port, 'master', 'static', 'vlan', str(vlan)).returncode == 0:
                done.add((mac, vlan, port))
        self.applied_static = done

    def sync_vlan_protocol(self, cfg, ports):
        """dot1q-tunnelのポートの有無で、ブリッジのVLANのプロトコルを802.1Q／802.1adに切り替える（SVIはsync_sviが作り直す）"""
        want = bridge_vlan_protocol(cfg, ports)
        if want == self.bridge_proto:
            return
        cur = link_vlan_protocol(BRIDGE)
        if (cur or '').lower() != want.lower():
            sh('ip', 'link', 'set', BRIDGE, 'type', 'bridge', 'vlan_protocol', want)
        self.bridge_proto = want
        self.last_vlan_check = 0.0

    def sync_svi(self, cfg):
        """interface vlan N（vlanNデバイス）とip default-gatewayを反映する"""
        want = set(svi_ids(cfg))
        self_vlans = {v for v, _ in self.current.get(BRIDGE, set())} if self.current else set()
        self_untagged = {v for v, u in self.current.get(BRIDGE, set()) if u} if self.current else set()
        for vid in want:
            dev = f'vlan{vid}'
            v = svi_view(cfg, vid)
            proto = self.bridge_proto or '802.1Q'
            if os.path.exists(f'/sys/class/net/{dev}'):
                # SVIは、ブリッジと同じプロトコルでないと通信できない（Q-in-Qの切り替え時に作り直す）
                cur = self.svi_proto.get(vid) or link_vlan_protocol(dev)
                if (cur or '').lower() != proto.lower():
                    sh('ip', 'link', 'del', 'dev', dev)
            if not os.path.exists(f'/sys/class/net/{dev}'):
                sh('ip', 'link', 'add', 'link', BRIDGE, 'name', dev, 'type', 'vlan', 'protocol', proto, 'id', str(vid))
                self.svi_proto[vid] = proto
            # ブリッジ自身にVLAN vidをタグ付きで通す（タグなし（PVID）だとvlanNデバイスに届かない）
            if vid not in self_vlans or vid in self_untagged:
                sh('bridge', 'vlan', 'del', 'dev', BRIDGE, 'vid', str(vid), 'self')
                sh('bridge', 'vlan', 'add', 'dev', BRIDGE, 'vid', str(vid), 'self')
                self.last_vlan_check = 0.0
            have = []
            try:
                for e in json.loads(sh('ip', '-j', '-4', 'addr', 'show', 'dev', dev).stdout or '[]'):
                    have += [f'{a["local"]}/{a["prefixlen"]}' for a in e.get('addr_info', [])]
            except (ValueError, KeyError):
                pass
            if have != ([v['address']] if v['address'] else []):
                sh('ip', '-4', 'addr', 'flush', 'dev', dev)
                if v['address']:
                    sh('ip', 'addr', 'add', v['address'], 'dev', dev)
            if is_up_flag(dev) == v['shutdown']:
                sh('ip', 'link', 'set', dev, 'down' if v['shutdown'] else 'up')
            now = svi_status(cfg, vid)
            before = self.svi_status.get(vid)
            if before is not None and before != now:
                log_link_change(dev, before, now)
            self.svi_status[vid] = now
        for name in os.listdir('/sys/class/net'):
            m = re.fullmatch(r'vlan(\d+)', name)
            if m and int(m.group(1)) not in want:
                sh('ip', 'link', 'del', name)
                self.svi_status.pop(int(m.group(1)), None)
        # スイッチはラボ内の機器なので、containerlabが付ける管理ネットワーク（eth0）経由のデフォルトルートは
        # 消し、ip default-gatewayの設定だけにする（PCと同じ扱い）。経路の確認は5秒ごと
        if time.time() - self.last_route_check < 5:
            return
        self.last_route_check = time.time()
        try:
            routes = json.loads(sh('ip', '-j', '-4', 'route', 'show', 'default').stdout or '[]')
        except ValueError:
            routes = []
        gw = cfg.get('default_gateway')
        for r in routes:
            if r.get('dev') == 'eth0' or r.get('gateway') != gw:
                sh('ip', 'route', 'del', 'default', 'via', r.get('gateway', ''), 'dev', r.get('dev', ''))
        if gw and not any(r.get('gateway') == gw and r.get('dev') != 'eth0' for r in routes):
            sh('ip', 'route', 'replace', 'default', 'via', gw)

    def sample_rates(self, ports):
        """show interfaces の「5 second input/output rate」用に、5秒ごとの送受信量を残す"""
        now = time.time()
        if now - self.last_rate < 5:
            return
        rates = {}
        for name in ports:
            st = read_stats(name)
            prev = self.prev_stats.get(name)
            if prev:
                dt = max(now - prev[0], 0.001)
                d = {k: max(0, st[k] - prev[1][k]) for k in ('rx_bytes', 'rx_packets', 'tx_bytes', 'tx_packets')}
                rates[name] = [round(d['rx_bytes'] * 8 / dt), round(d['rx_packets'] / dt),
                               round(d['tx_bytes'] * 8 / dt), round(d['tx_packets'] / dt)]
            self.prev_stats[name] = (now, st)
        self.last_rate = now
        save(RATES, rates)


def agent():
    Agent().run()


# ---------------------------------------------------------------------------
# show系
# ---------------------------------------------------------------------------

def port_status(name, p, errdisabled, unplugged):
    if p['shutdown']:
        return 'disabled'
    if name in errdisabled:
        return 'err-disabled'
    if name in unplugged:
        return 'notconnect'
    return 'connected' if carrier(name) else 'notconnect'


def link_status(name, p):
    return port_status(name, p, load_errdisabled(), load_unplugged())


def cisco_mac(mac):
    m = mac.replace(':', '').replace('.', '').replace('-', '').lower()
    return '.'.join(m[i:i + 4] for i in range(0, 12, 4)) if len(m) == 12 else mac


def parse_mac(text):
    """aabb.ccdd.eeff / aa:bb:cc:dd:ee:ff → aa:bb:cc:dd:ee:ff（不正ならNone）"""
    m = re.sub(r'[.:-]', '', text.lower())
    if not re.fullmatch(r'[0-9a-f]{12}', m):
        return None
    return ':'.join(m[i:i + 2] for i in range(0, 12, 2))


# ---- show interfaces ----

def read_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def counters(name):
    """clear counters からの値（コンテナの起動からの値から、clear countersした時の値を引く）"""
    now = read_stats(name)
    base = read_json(COUNTERS_BASE, {}).get(name, {})
    if any(now[k] < base.get(k, 0) for k in now):  # I/Fが作り直された
        base = {}
    return {k: now[k] - base.get(k, 0) for k in now}


def show_interface_detail(cfg, name):
    p = port_view(cfg, name)
    status = link_status(name, p)
    head = {'connected': 'is up, line protocol is up (connected)',
            'disabled': 'is administratively down, line protocol is down (disabled)',
            'err-disabled': 'is down, line protocol is down (err-disabled)'}.get(
        status, 'is down, line protocol is down (notconnect)')
    mac = cisco_mac(read_sys(f'/sys/class/net/{name}/address', '') or '')
    speed = port_speed(name)
    c = counters(name)
    rate = read_json(RATES, {}).get(name, [0, 0, 0, 0])
    speed_text = f'{speed // 1000}Gb/s' if speed >= 1000 and speed % 1000 == 0 else f'{speed}Mb/s'
    out = [f'{disp(name)} {head}', f'  Hardware is Ethernet, address is {mac} (bia {mac})']
    if p['description']:
        out.append(f'  Description: {p["description"]}')
    out += [f'  MTU {read_sys(f"/sys/class/net/{name}/mtu", "1500")} bytes, BW {speed * 1000} Kbit/sec, DLY 100 usec,',
            '  Encapsulation ARPA, loopback not set',
            f'  Full-duplex, {speed_text}, media type is veth',
            f'  5 second input rate {rate[0]} bits/sec, {rate[1]} packets/sec',
            f'  5 second output rate {rate[2]} bits/sec, {rate[3]} packets/sec',
            f'     {c["rx_packets"]} packets input, {c["rx_bytes"]} bytes, 0 no buffer',
            f'     Received {c["multicast"]} multicasts',
            f'     {c["rx_errors"]} input errors, {c["rx_crc_errors"]} CRC, 0 frame, 0 overrun, {c["rx_dropped"]} ignored',
            f'     {c["tx_packets"]} packets output, {c["tx_bytes"]} bytes, 0 underruns',
            f'     {c["tx_errors"]} output errors, {c["collisions"]} collisions, 0 interface resets',
            f'     {c["tx_dropped"]} output buffer failures, 0 output buffers swapped out']
    return '\n'.join(out)


def show_interfaces_all(cfg):
    return '\n'.join(show_interface_detail(cfg, n) for n in all_ports(cfg) if os.path.exists(f'/sys/class/net/{n}'))


def show_interfaces_counters(cfg):
    names = [n for n in all_ports(cfg) if os.path.exists(f'/sys/class/net/{n}')]
    rows = {n: counters(n) for n in names}
    out = [f'{"Port":<10}{"InOctets":>16}{"InPkts":>14}{"InMcastPkts":>14}{"InDiscards":>12}']
    out += [f'{disp(n):<10}{c["rx_bytes"]:>16}{c["rx_packets"]:>14}{c["multicast"]:>14}{c["rx_dropped"]:>12}' for n, c in rows.items()]
    out += ['', f'{"Port":<10}{"OutOctets":>16}{"OutPkts":>14}{"OutDiscards":>14}{"OutErrors":>12}']
    out += [f'{disp(n):<10}{c["tx_bytes"]:>16}{c["tx_packets"]:>14}{c["tx_dropped"]:>14}{c["tx_errors"]:>12}' for n, c in rows.items()]
    return '\n'.join(out)


def clear_counters(names):
    base = read_json(COUNTERS_BASE, {})
    for n in names:
        if os.path.exists(f'/sys/class/net/{n}'):
            base[n] = read_stats(n)
    save(COUNTERS_BASE, base)


# ---- 管理用のVLANインターフェース（SVI）・デフォルトゲートウェイ（2026-10-14〜） ----
# interface vlan N に ip address を付けると、ブリッジにVLAN Nのデバイス（vlanN）を作ってアドレスを付ける。
# Ciscoと同じく作った直後はshutdown。スイッチ自身へのping・スイッチからのpingに使う

def svi_view(cfg, vid):
    v = cfg.get('svi', {}).get(str(vid), {})
    return {'address': v.get('address'), 'shutdown': v.get('shutdown', True), 'description': v.get('description', '')}


def svi_ids(cfg):
    return sorted((int(k) for k in cfg.get('svi', {})), key=int)


def vlan_has_up_port(cfg, vid):
    """VLAN vidを通すポートのうち、つながっているものがあるか（SVIのline protocolの判定。Ciscoと同じ）"""
    for name in bridge_ports(cfg):  # channel-groupのメンバーは見ず、port-channelで見る
        p = port_view(cfg, name)
        if any(v == vid for v, _ in desired_vlans(p)) and link_status(name, p) == 'connected':
            return True
    return False


def svi_status(cfg, vid):
    v = svi_view(cfg, vid)
    if v['shutdown']:
        return 'disabled'
    return 'connected' if str(vid) in cfg['vlans'] and vlan_has_up_port(cfg, vid) else 'notconnect'


def mask_to_prefix(mask):
    if not mask.isascii():  # 全角数字をintが通してしまう
        return None
    try:
        bits = ''.join(f'{int(o):08b}' for o in mask.split('.'))
    except ValueError:
        return None
    if len(bits) != 32 or '01' in bits:
        return None
    return bits.count('1')


def prefix_to_mask(prefix):
    n = (0xffffffff << (32 - prefix)) & 0xffffffff if prefix else 0
    return '.'.join(str((n >> s) & 255) for s in (24, 16, 8, 0))


def is_ipv6(text):
    if '/' in text or '%' in text or ':' not in text:
        return False
    try:
        ipaddress.IPv6Address(text)
    except ValueError:
        return False
    return True


def is_ipv4(text):
    parts = text.split('.')
    return len(parts) == 4 and all(p.isascii() and p.isdigit() and 0 <= int(p) <= 255 for p in parts)


def is_ipv4_prefix(text):
    """A.B.C.D/M の形か（ip address の /プレフィックス長 の入力用）"""
    ip, slash, p = text.partition('/')
    return bool(slash) and is_ipv4(ip) and p.isascii() and p.isdigit() and 0 <= int(p) <= 32


def addr_args_to_cidr(a):
    """ip address の引数を 'A.B.C.D/M' にする。[A.B.C.D, M.M.M.M]（マスク形式）も [A.B.C.D/M]（プレフィックス長）も受ける。不正なら None"""
    if len(a) == 1 and is_ipv4_prefix(a[0]):
        ip, _, p = a[0].partition('/')
        return f'{ip}/{int(p)}'
    if len(a) >= 2 and is_ipv4(a[0]):
        prefix = mask_to_prefix(a[1])
        if prefix is not None:
            return f'{a[0]}/{prefix}'
    return None


# ---- パスワード（enable secret / enable password / line console）（2026-10-14〜） ----
# enable secretはCiscoのtype 9と同じくscryptでハッシュにして持つ。enable password・コンソールの
# パスワードは平文で持ち、service password-encryptionの時だけtype 7（Ciscoの可逆の簡易暗号）で表示する

CISCO_B64 = './0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz'
STD_B64 = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/'


def type9_hash(password, salt=None):
    import base64
    import hashlib
    import secrets
    salt = salt or ''.join(secrets.choice(CISCO_B64) for _ in range(14))
    raw = hashlib.scrypt(password.encode(), salt=salt.encode(), n=16384, r=1, p=1, dklen=32)
    enc = base64.b64encode(raw).decode().rstrip('=').translate(str.maketrans(STD_B64, CISCO_B64))
    return f'$9${salt}${enc}'


def type9_check(password, hashed):
    try:
        salt = hashed.split('$')[2]
    except IndexError:
        return False
    return type9_hash(password, salt) == hashed


TYPE7_KEY = 'dsfd;kfoA,.iyewrkldJKDHSUBsgvca69834ncxv9873254k;fg87'


def type7_encode(text):
    import random
    seed = random.randrange(16)
    return f'{seed:02d}' + ''.join(f'{ord(c) ^ ord(TYPE7_KEY[(seed + i) % len(TYPE7_KEY)]):02X}' for i, c in enumerate(text))


def type7_decode(text):
    try:
        seed = int(text[:2])
        return ''.join(chr(int(text[i:i + 2], 16) ^ ord(TYPE7_KEY[(seed + (i - 2) // 2) % len(TYPE7_KEY)]))
                       for i in range(2, len(text), 2))
    except (ValueError, IndexError):
        return None


def auth_view(cfg):
    a = cfg.get('auth', {})
    return {'enable_secret': a.get('enable_secret'), 'enable_password': a.get('enable_password'),
            'console_password': a.get('console_password'), 'console_login': a.get('console_login', False),
            'encryption': a.get('encryption', False), 'logging_sync': a.get('logging_sync', False)}


def show_password(cfg, plain):
    return f'7 {type7_encode(plain)}' if auth_view(cfg)['encryption'] else plain


# ---- MACアドレステーブル ----

MAC_AGING_DEFAULT = 300


def mac_view(cfg):
    m = cfg.get('mac', {})
    return {'aging': m.get('aging', MAC_AGING_DEFAULT), 'static': m.get('static', [])}


def fdb_entries():
    """学習済み（DYNAMIC）・固定（STATIC）のエントリ。ブリッジ自身のMAC・ポートのMAC・
    ポートセキュリティで止めている（locked）ものは出さない"""
    rows = []
    try:
        for e in json.loads(sh('bridge', '-j', 'fdb', 'show', 'br', BRIDGE).stdout or '[]'):
            flags = e.get('flags', [])
            state = e.get('state', '')
            if 'self' in flags or state == 'permanent' or e.get('ifname') == BRIDGE or 'locked' in flags:
                continue
            rows.append({'vlan': e.get('vlan', 1), 'mac': e.get('mac', ''), 'port': e.get('ifname', ''),
                         'type': 'STATIC' if state == 'static' else 'DYNAMIC'})
    except ValueError:
        pass
    return sorted(rows, key=lambda r: (r['vlan'], r['mac']))


def show_mac(cfg, kind=None, address=None, iface=None, vlan=None, count=False):
    rows = fdb_entries()
    if kind:
        rows = [r for r in rows if r['type'] == kind]
    if address:
        rows = [r for r in rows if r['mac'] == address]
    if iface:
        rows = [r for r in rows if r['port'] == iface]
    if vlan:
        rows = [r for r in rows if r['vlan'] == vlan]
    if count:
        dyn = sum(1 for r in rows if r['type'] == 'DYNAMIC')
        return '\n'.join(['Mac Entries for all vlans :', '---------------------------',
                          f'Dynamic Address Count  : {dyn}', f'Static  Address Count  : {len(rows) - dyn}',
                          f'Total Mac Addresses    : {len(rows)}'])
    out = ['          Mac Address Table', '-------------------------------------------', '',
           f'{"Vlan":<8}{"Mac Address":<20}{"Type":<12}Ports', '----    -----------         --------    -----']
    out += [f'{r["vlan"]:<8}{cisco_mac(r["mac"]):<20}{r["type"]:<12}{disp(r["port"])}' for r in rows]
    out.append(f'Total Mac Addresses for this criterion: {len(rows)}')
    return '\n'.join(out)


def clear_mac(address=None, iface=None, vlan=None):
    for r in fdb_entries():
        if r['type'] != 'DYNAMIC':
            continue
        if (address and r['mac'] != address) or (iface and r['port'] != iface) or (vlan and r['vlan'] != vlan):
            continue
        sh('bridge', 'fdb', 'del', r['mac'], 'dev', r['port'], 'master', 'vlan', str(r['vlan']))


def show_ip_interface_brief(cfg):
    out = [f'{"Interface":<23}{"IP-Address":<16}{"OK?":<4}{"Method":<7}{"Status":<22}Protocol']
    for vid in svi_ids(cfg):
        v = svi_view(cfg, vid)
        st = svi_status(cfg, vid)
        addr = v['address'].split('/')[0] if v['address'] else 'unassigned'
        status = 'administratively down' if st == 'disabled' else ('up' if st == 'connected' else 'down')
        out.append(f'{"Vlan" + str(vid):<23}{addr:<16}{"YES":<4}{"manual" if v["address"] else "unset":<7}{status:<22}'
                   f'{"up" if st == "connected" else "down"}')
    for name in all_ports(cfg):
        st = link_status(name, port_view(cfg, name))
        status = 'administratively down' if st == 'disabled' else ('up' if st == 'connected' else 'down')
        routed = cfg.get('interfaces', {}).get(name, {})
        addr = routed['address'].split('/')[0] if routed.get('routed') and routed.get('address') else 'unassigned'   # ルーテッドポート（no switchport）のアドレス
        out.append(f'{disp(name):<23}{addr:<16}{"YES":<4}{"manual" if addr != "unassigned" else "unset":<7}{status:<22}{"up" if st == "connected" else "down"}')
    for n in sorted(cfg.get('tunnels', {}), key=int):   # interface Tunnel N（L3 スイッチ）
        t = cfg['tunnels'][n]
        dev = f'tunnel{n}'
        up = bool(t) and not t.get('shutdown') and os.path.exists(f'/sys/class/net/{dev}')
        addr = t['address'].split('/')[0] if t.get('address') else 'unassigned'
        out.append(f'{"Tunnel" + n:<23}{addr:<16}{"YES":<4}{"manual" if t.get("address") else "unset":<7}{"up" if up else ("administratively down" if t.get("shutdown") else "down"):<22}{"up" if up else "down"}')
    return '\n'.join(out)


def show_svi_detail(cfg, vid):
    v = svi_view(cfg, vid)
    st = svi_status(cfg, vid)
    head = {'connected': 'is up, line protocol is up', 'disabled': 'is administratively down, line protocol is down'}.get(
        st, 'is up, line protocol is down')
    mac = cisco_mac(read_sys(f'/sys/class/net/{BRIDGE}/address', '') or '')
    out = [f'Vlan{vid} {head}', f'  Hardware is EtherSVI, address is {mac} (bia {mac})']
    if v['description']:
        out.append(f'  Description: {v["description"]}')
    if v['address']:
        ip, prefix = v['address'].split('/')
        out.append(f'  Internet address is {ip}/{prefix}')
    out.append('  MTU 1500 bytes, BW 1000000 Kbit/sec, DLY 10 usec,')
    return '\n'.join(out)


def show_etherchannel_summary(cfg):
    groups = channel_groups(cfg)
    out = ['Flags:  D - down        P - bundled in port-channel', '        I - stand-alone s - suspended',
           '        H - Hot-standby (LACP only)', '        R - Layer3      S - Layer2',
           '        U - in use      f - failed to allocate aggregator', '',
           '        M - not in use, minimum links not met', '        u - unsuitable for bundling',
           '        w - waiting to be aggregated', '        d - default port', '',
           f'Number of channel-groups in use: {len(groups)}', f'Number of aggregators:           {len(groups)}', '',
           'Group  Port-channel  Protocol    Ports', '------+-------------+-----------+-----------------------------------------------']
    for n, g in sorted(groups.items()):
        po = f'po{n}'
        b = read_bonding(po)
        states = [(m, lacp_member_state(cfg, po, m, b)) for m in g['members']]
        flag = 'SU' if any(st == 'P' for _, st in states) else 'SD'
        proto = 'LACP' if g['mode'] in ('active', 'passive') else '-'
        ports = ''.join(f'{m}({st})'.ljust(12) for m, st in states)
        out.append(f'{n:<7}{f"Po{n}({flag})":<16}{proto:<10}{ports.rstrip()}')
    return '\n'.join(out)


def show_lacp_neighbor(cfg):
    out = ['Flags:  S - Device is requesting Slow LACPDUs', '        F - Device is requesting Fast LACPDUs',
           '        A - Device is in Active mode       P - Device is in Passive mode']
    for n, g in sorted(channel_groups(cfg).items()):
        if g['mode'] == 'on':
            continue
        b = read_bonding(f'po{n}')
        out += ['', f'Channel group {n} neighbors', '', f'{"":18}{"LACP port":<18}{"":15}{"Admin":<7}{"Oper":<7}{"Port":<8}Port',
                f'{"Port":<10}{"Flags":<8}{"Priority":<10}{"Dev ID":<16}{"Age":<7}{"key":<7}{"Key":<7}{"Number":<8}State']
        for m in g['members']:
            pt = b['slaves'].get(m, {}).get('partner')
            if not pt or pt['mac'] in ('', '00:00:00:00:00:00'):
                continue
            flags = ('F' if pt['state'] & 0x2 else 'S') + ('A' if pt['state'] & 0x1 else 'P')
            key = int(pt['key'] or 0)
            key_hex, port_hex = f'0x{key:X}', f'0x{int(pt["port"] or 0):X}'
            out.append(f'{m:<10}{flags:<8}{pt["prio"]:<10}{cisco_mac(pt["mac"]):<16}{"-":<7}{"0x0":<7}{key_hex:<7}'
                       f'{port_hex:<8}0x{pt["state"]:X}')
    return '\n'.join(out)


def psec_entries(cfg, name):
    """ポートの安全なMAC：[(mac, vlan, 'SecureConfigured' / 'SecureSticky' / 'SecureDynamic')]"""
    p = port_view(cfg, name)
    vlan = p['access_vlan']
    out = [(parse_mac(m['mac']), vlan, 'SecureSticky' if m.get('sticky') else 'SecureConfigured') for m in p['psec']['macs']]
    out += [(m, vlan, 'SecureDynamic') for m in psec_state().get(name, {}).get('dynamic', [])]
    return out


def psec_ports(cfg):
    return [n for n in all_ports(cfg) if n.startswith('eth') and port_view(cfg, n)['psec']['enabled']]


def show_port_security(cfg):
    out = ['Secure Port  MaxSecureAddr  CurrentAddr  SecurityViolation  Security Action',
           '                (Count)       (Count)          (Count)',
           '---------------------------------------------------------------------------']
    state = psec_state()
    for n in psec_ports(cfg):
        ps = port_view(cfg, n)['psec']
        out.append(f'{n:>11}{ps["max"]:>15}{len(psec_entries(cfg, n)):>13}{state.get(n, {}).get("violations", 0):>19}'
                   f'{ps["violation"].capitalize():>17}')
    total = sum(len(psec_entries(cfg, n)) for n in psec_ports(cfg))
    out += ['---------------------------------------------------------------------------',
            f'Total Addresses in System (excluding one mac per port)     : {max(0, total - len(psec_ports(cfg)))}',
            'Max Addresses limit in System (excluding one mac per port) : 4096']
    return '\n'.join(out)


def show_port_security_interface(cfg, name):
    p = port_view(cfg, name)
    ps = p['psec']
    st = psec_state().get(name, {})
    entries = psec_entries(cfg, name)
    status = link_status(name, p)
    port_status_text = ('Secure-shutdown' if status == 'err-disabled' else 'Secure-up' if status == 'connected' else 'Secure-down') \
        if ps['enabled'] else 'Secure-down'
    last = st.get('last', '')
    last_text = f'{cisco_mac(last.rsplit(":", 1)[0])}:{last.rsplit(":", 1)[1]}' if last else '0000.0000.0000:0'
    return '\n'.join([
        f'Port Security              : {"Enabled" if ps["enabled"] else "Disabled"}',
        f'Port Status                : {port_status_text}',
        f'Violation Mode             : {ps["violation"].capitalize()}',
        'Aging Time                 : 0 mins', 'Aging Type                 : Absolute',
        'SecureStatic Address Aging : Disabled',
        f'Maximum MAC Addresses      : {ps["max"]}',
        f'Total MAC Addresses        : {len(entries)}',
        f'Configured MAC Addresses   : {sum(1 for e in entries if e[2] == "SecureConfigured")}',
        f'Sticky MAC Addresses       : {sum(1 for e in entries if e[2] == "SecureSticky")}',
        f'Last Source Address:Vlan   : {last_text}',
        f'Security Violation Count   : {st.get("violations", 0)}'])


def show_port_security_address(cfg):
    out = ['               Secure Mac Address Table', '-' * 77,
           f'{"Vlan":<8}{"Mac Address":<18}{"Type":<30}{"Ports":<8}Remaining Age', f'{"":64}(mins)',
           f'{"----":<8}{"-----------":<18}{"----":<30}{"-----":<8}-------------']
    total = 0
    for n in psec_ports(cfg):
        for mac, vlan, kind in psec_entries(cfg, n):
            out.append(f'{vlan:>4}    {cisco_mac(mac):<18}{kind:<30}{n:<8}    -')
            total += 1
    out += ['-' * 77, f'Total Addresses in System (excluding one mac per port)     : {max(0, total - len(psec_ports(cfg)))}',
            'Max Addresses limit in System (excluding one mac per port) : 4096']
    return '\n'.join(out)


def show_logging(cfg):
    lines = read_log_lines()
    console = cfg.get('logging', {}).get('console', True)
    lg = cfg.get('logging', {})
    head = ['Syslog logging: enabled', f'    Console logging: {"level debugging" if console else "disabled"}',
            f'    Buffer logging:  level debugging, {len(lines)} messages logged']
    hosts = lg.get('hosts', [])
    trap = lg.get('trap', TRAP_DEFAULT)
    head.append(f'    Trap logging: level {SYSLOG_LEVELS[trap]}, facility {lg.get("facility", FACILITY_DEFAULT)}, '
                f'{len(hosts)} host{"" if len(hosts) == 1 else "s"} configured')
    head += [f'        Logging to {h}  (udp port 514)' for h in hosts]
    head += ['', 'Log Buffer:']
    return '\n'.join(head + lines[-200:])


def show_running(cfg):
    lines = ['Building configuration...', '', 'Current configuration:', '!', f'hostname {cfg["hostname"]}', '!']
    lines += running_auth_lines(cfg)
    lines += running_radius_lines(cfg)
    lines += running_dot1x_lines(cfg)
    for vid in sorted(cfg['vlans'], key=int):
        if vid == '1':
            continue
        lines.append(f'vlan {vid}')
        name = cfg['vlans'][vid]
        if name and name != f'VLAN{int(vid):04d}':
            lines.append(f' name {name}')
        lines.append('!')
    lines += running_stp_lines(cfg)
    lines += running_global_lines(cfg)
    for plugin in PLUGINS:
        lines += plugin.global_lines(cfg)  # ip routing
    for name in all_ports(cfg):
        p = port_view(cfg, name)
        routed = [x for plugin in PLUGINS for x in [plugin.routed_interface_lines(cfg, name)] if x is not None]
        if routed:  # ルーテッドポートは、スイッチポートの設定を持たない
            lines += [f'interface {name}'] + routed[0] + ['!']
            continue
        lines.append(f'interface {"Port-channel" + name[2:] if name.startswith("po") else name}')
        cg = cfg['interfaces'].get(name, {}).get('channel_group')
        if p['description']:
            lines.append(f' description {p["description"]}')
        if p['mode'] == 'trunk':
            lines.append(' switchport mode trunk')
            if p['native'] != 1:
                lines.append(f' switchport trunk native vlan {p["native"]}')
            if p['allowed'] != 'all':
                lines.append(f' switchport trunk allowed vlan {format_vlan_list(p["allowed"])}')
        else:
            lines.append(' switchport mode dot1q-tunnel' if p['mode'] == 'dot1q-tunnel' else ' switchport mode access')
            if p['access_vlan'] != 1:
                lines.append(f' switchport access vlan {p["access_vlan"]}')
        if p['portfast'] is not None:
            lines.append(' spanning-tree portfast' + ('' if p['portfast'] else ' disable'))
        if p['bpduguard'] is not None:
            lines.append(' spanning-tree bpduguard ' + ('enable' if p['bpduguard'] else 'disable'))
        if p['bpdufilter']:
            lines.append(' spanning-tree bpdufilter enable')
        if p['guard_root']:
            lines.append(' spanning-tree guard root')
        if p['stp_cost'] is not None:
            lines.append(f' spanning-tree cost {p["stp_cost"]}')
        if p['stp_port_priority'] != 128:
            lines.append(f' spanning-tree port-priority {p["stp_port_priority"]}')
        ps = p['psec']
        if ps['enabled']:
            lines.append(' switchport port-security')
        if ps['max'] != 1:
            lines.append(f' switchport port-security maximum {ps["max"]}')
        if ps['violation'] != 'shutdown':
            lines.append(f' switchport port-security violation {ps["violation"]}')
        if ps['sticky']:
            lines.append(' switchport port-security mac-address sticky')
        for m in ps['macs']:
            lines.append(f' switchport port-security mac-address {"sticky " if m.get("sticky") else ""}{cisco_mac(m["mac"])}')
        lines += running_dot1x_port_lines(cfg, name)
        if not p['lldp_tx']:
            lines.append(' no lldp transmit')
        if not p['lldp_rx']:
            lines.append(' no lldp receive')
        if not p['cdp']:
            lines.append(' no cdp enable')
        if cg:
            lines.append(f' channel-group {cg["id"]} mode {cg["mode"]}')
        if p['shutdown']:
            lines.append(' shutdown')
        lines.append('!')
    lines += running_svi_lines(cfg)
    for plugin in PLUGINS:
        lines += plugin.route_lines(cfg)  # ip route …
    lines += running_line_lines(cfg)
    lines.append('end')
    return '\n'.join(lines)


def running_auth_lines(cfg):
    a = auth_view(cfg)
    lines = []
    if a['encryption']:
        lines.append('service password-encryption')
    if a['enable_secret']:
        lines.append(f'enable secret 9 {a["enable_secret"]}')
    if a['enable_password']:
        lines.append(f'enable password {show_password(cfg, a["enable_password"])}')
    return lines + ['!'] if lines else []


def running_line_lines(cfg):
    a = auth_view(cfg)
    lines = ['line con 0']
    if a['console_password']:
        lines.append(f' password {show_password(cfg, a["console_password"])}')
    if a['logging_sync']:
        lines.append(' logging synchronous')
    if a['console_login']:
        lines.append(' login')
    return lines + ['!'] if len(lines) > 1 else []


def running_svi_lines(cfg):
    lines = []
    for vid in svi_ids(cfg):
        v = svi_view(cfg, vid)
        lines.append(f'interface Vlan{vid}')
        if v['description']:
            lines.append(f' description {v["description"]}')
        if v['address']:
            lines.append(f' ip address {v["address"]}')
        else:
            lines.append(' no ip address')
        for plugin in PLUGINS:
            lines += plugin.interface_extra_lines(cfg, f'vlan{vid}')  # ip ospf cost 等（FRRの設定）
        if v['shutdown']:
            lines.append(' shutdown')
        lines.append('!')
    if cfg.get('default_gateway'):
        lines += [f'ip default-gateway {cfg["default_gateway"]}', '!']
    return lines


def running_global_lines(cfg):
    """MACテーブル・ログ等のグローバル設定（2026-10-14〜）"""
    lines = []
    m = mac_view(cfg)
    if m['aging'] != MAC_AGING_DEFAULT:
        lines.append(f'mac address-table aging-time {m["aging"]}')
    for e in m['static']:
        lines.append(f'mac address-table static {cisco_mac(e["mac"])} vlan {e["vlan"]} interface {e["iface"]}')
    if not cfg.get('logging', {}).get('console', True):
        lines.append('no logging console')
    lg = cfg.get('logging', {})
    if 'facility' in lg:
        lines.append(f'logging facility {lg["facility"]}')
    if 'trap' in lg:
        lines.append(f'logging trap {SYSLOG_LEVELS[lg["trap"]]}')
    for h in lg.get('hosts', []):
        lines.append(f'logging host {h}')
    g = discovery_view(cfg)
    if not g['cdp']:
        lines.append('no cdp run')
    if g['lldp']:
        lines.append('lldp run')
    if lines:
        lines.append('!')
    return lines


def running_stp_lines(cfg):
    st = stp_view(cfg)
    mst = mst_view(cfg)
    mstp = st['mode'] == 'mstp'
    lines = []
    if st['mode'] != STP_DEFAULTS['mode']:
        lines.append(f'spanning-tree mode {st["mode"]}')
    if st['portfast_default']:
        lines.append('spanning-tree portfast default')
    if st['bpduguard_default']:
        lines.append('spanning-tree portfast bpduguard default')
    if not st['enabled']:
        lines.append('no spanning-tree vlan 1-4094')
    # stp/rapid-stpはCiscoのPVSTと同じ書き方、mstpはMSTの書き方で出す（中身は同じCISTの設定）
    prefix = 'spanning-tree mst' if mstp else 'spanning-tree vlan 1-4094'
    if st['priority'] != STP_DEFAULTS['priority']:
        lines.append(f'{"spanning-tree mst 0" if mstp else prefix} priority {st["priority"]}')
    for key, word in (('hello', 'hello-time'), ('forward', 'forward-time'), ('max_age', 'max-age')):
        if st[key] != STP_DEFAULTS[key]:
            lines.append(f'{prefix} {word} {st[key]}')
    if mst['name'] or mst['revision'] or mst['instances']:
        lines.append('spanning-tree mst configuration')
        if mst['name']:
            lines.append(f' name {mst["name"]}')
        if mst['revision']:
            lines.append(f' revision {mst["revision"]}')
        for i in sorted(mst['instances'], key=int):
            lines.append(f' instance {i} vlan {format_vlan_list(mst["instances"][i])}')
    for i in sorted(mst['priority'], key=int):
        lines.append(f'spanning-tree mst {i} priority {mst["priority"][i]}')
    if lines:
        lines.append('!')
    return lines


def cisco_bridge_id(text):
    """mstpdの「8.000.AA:C1:AB:16:07:FA」→（優先度, 'aac1.ab16.07fa'）。先頭は優先度/4096、次がsys-id-ext"""
    try:
        prio, ext, mac = text.split('.', 2)
        mac = mac.replace(':', '').lower()
        return int(prio, 16) * 4096 + int(ext, 16), '.'.join(mac[i:i + 4] for i in range(0, 12, 4))
    except ValueError:
        return 0, text


ROLE_SHORT = {'Root': 'Root', 'Designated': 'Desg', 'Alternate': 'Altn', 'Backup': 'Back', 'Master': 'Mstr'}
STATE_SHORT = {'forwarding': 'FWD', 'learning': 'LRN', 'discarding': 'BLK', 'listening': 'LIS', 'blocking': 'BLK'}
PROTOCOL = {'stp': 'ieee', 'rapid-stp': 'rstp', 'mstp': 'mstp'}


def port_rows(cfg, details):
    """Interface Role Sts Cost Prio.Nbr Type の行。detailsはポート名→mstpdの情報（CISTはshowportdetail）"""
    out = [f'{"Interface":<20}{"Role":<5}{"Sts":<4}{"Cost":<10}{"Prio.Nbr":<9}Type',
           '------------------- ---- --- --------- -------- --------------------------------']
    st = stp_view(cfg)
    for name in sorted(details, key=iface_key):
        d = details[name]
        role = ROLE_SHORT.get(d.get('role'))
        if not role:  # Disabled（リンクが落ちている）ポートはCiscoと同じく出さない
            continue
        prio, _, nbr = d.get('port-id', '8.000').partition('.')
        cost = d.get('internal-port-cost') if 'mstid' in d else d.get('external-port-cost')  # MSTIの行は内部コスト
        types = ['P2p']
        if d.get('oper-edge-port') == 'yes':
            types.append('Edge')
        if d.get('received-stp') == 'yes' and st['mode'] != 'stp':
            types.append('Peer(STP)')
        if d.get('restricted-role') == 'yes' and role == 'Altn':
            types.append('*ROOT_Inc')
        out.append(f'{disp(name):<20}{role:<5}{STATE_SHORT.get(d.get("state"), "BLK"):<4}{str(cost):<10}'
                   f'{f"{int(prio, 16) * 16}.{int(nbr, 16)}":<9}{" ".join(types)}')
    return out


def show_spanning_tree(cfg, only_msti=None):
    st = stp_view(cfg)
    br = mstpctl('showbridge', BRIDGE, as_json=True)
    if not st['enabled'] or not br:
        return 'No spanning tree instance exists.'
    br = br[0]
    ports = {d['port']: d for d in (mstpctl('showportdetail', BRIDGE, as_json=True) or [])}
    timers = (f'Hello Time  {int(br["hello-time"]):>2} sec  Max Age {int(br["max-age"]):>2} sec  '
              f'Forward Delay {int(br["forward-delay"]):>2} sec')
    out = []
    if only_msti in (None, 0):
        rprio, rmac = cisco_bridge_id(br['designated-root'])
        bprio, bmac = cisco_bridge_id(br['bridge-id'])
        out += ['', 'MST0' if st['mode'] == 'mstp' else 'CST (all VLANs)',
                f'  Spanning tree enabled protocol {PROTOCOL[st["mode"]]}',
                f'  Root ID    Priority    {rprio}', f'             Address     {rmac}']
        if br['designated-root'] == br['bridge-id']:
            out.append('             This bridge is the root')
        else:
            root_port = (br.get('root-port') or '?').split()[0]  # 「eth1 (#1)」の形で返ってくる
            pid = ports.get(root_port, {}).get('port-id', '8.000').partition('.')[2]
            out += [f'             Cost        {br["path-cost"]}', f'             Port        {int(pid, 16)} ({root_port})']
        out += [f'             {timers}', '',
                f'  Bridge ID  Priority    {bprio}  (priority {bprio - bprio % 4096} sys-id-ext {bprio % 4096})',
                f'             Address     {bmac}',
                f'             Hello Time  {st["hello"]:>2} sec  Max Age {st["max_age"]:>2} sec  Forward Delay {st["forward"]:>2} sec',
                '']
        out += port_rows(cfg, ports)
    if st['mode'] == 'mstp':
        mst = mst_view(cfg)
        for i in sorted(mst['instances'], key=int):
            if only_msti not in (None, int(i)):
                continue
            tree = mstpctl('showtree', BRIDGE, i, as_json=True)
            if not tree:
                continue
            rprio, rmac = cisco_bridge_id(tree['regional-root'])
            bprio, bmac = cisco_bridge_id(tree['bridge-id'])
            out += ['', f'MST{i}', '  Spanning tree enabled protocol mstp',
                    f'  Vlans mapped: {format_vlan_list(mst["instances"][i])}',
                    f'  Root ID    Priority    {rprio}', f'             Address     {rmac}']
            if tree['regional-root'] == tree['bridge-id']:
                out.append('             This bridge is the root')
            else:
                out.append(f'             Port        {(tree.get("root-port") or "?").split()[0]}')
            out += [f'  Bridge ID  Priority    {bprio}  (priority {bprio - bprio % 4096} sys-id-ext {bprio % 4096})',
                    f'             Address     {bmac}', '']
            tports = {}
            for name in ports:
                d = mstpctl('showtreeport', BRIDGE, name, i, as_json=True)
                if d:
                    d['oper-edge-port'] = ports[name].get('oper-edge-port')
                    tports[name] = d
            out += port_rows(cfg, tports)
    if only_msti is not None and not out:
        return f'% MST instance {only_msti} does not exist'
    return '\n'.join(out)


def show_mst_configuration(cfg):
    mst = mst_view(cfg)
    out = [f'Name      [{mst["name"]}]', f'Revision  {mst["revision"]}     Instances configured {len(mst["instances"]) + 1}', '',
           'Instance  Vlans mapped', '--------  ---------------------------------------------------------------------']
    mapped = {v for vlans in mst['instances'].values() for v in vlans}
    out.append(f'{0:<10}{format_vlan_list([v for v in ALL_VLANS if v not in mapped])}')
    for i in sorted(mst['instances'], key=int):
        out.append(f'{i:<10}{format_vlan_list(mst["instances"][i])}')
    out.append('-' * 79)
    if stp_view(cfg)['mode'] != 'mstp':
        out.append('% Note: spanning-tree mode is not mstp; this configuration is not in use.')
    return '\n'.join(out)


# ---- 802.1X（ポート認証。2026-11-26〜、設計：docs/dot1x-design.md） ----
# 設定は Cisco の書式に揃える（dot1x system-auth-control / dot1x port-control auto / dot1x guest-vlan …）。
# ユーザーの台帳（dot1x user）だけは、FNL 独自（実機は RADIUS サーバーに問い合わせる）。
# 認証の動作（hostapd の起動、ポートの VLAN の切り替え）はエージェント（段階3）が行う。ここは設定と表示。

DOT1X_REAUTH_DEFAULT = 3600
DOT1X_CONTROLS = ('auto', 'force-authorized', 'force-unauthorized')
DOT1X_USER_RE = re.compile(r'^[A-Za-z0-9._@-]{1,32}$')
DOT1X_PASSWORD_RE = re.compile(r'^[\x21\x23-\x5b\x5d-\x7e]{1,64}$')   # 空白・引用符・バックスラッシュ以外の、表示できる文字


def dot1x_view(cfg):
    d = cfg.get('dot1x', {})
    return {'enabled': d.get('enabled', False), 'users': d.get('users', {})}


# ---- RADIUS（外部の認証サーバー。2026-11-30〜）。Cisco の書式：aaa new-model / aaa authentication dot1x default group radius /
# radius server NAME（address ipv4 … auth-port … acct-port … / key …）。台帳（dot1x user）の代わりに、RADIUS ノード（fnl/radius）に問い合わせる
# 2026-12-01：aaa new-model は不要にした（Cisco の「謎コマンド」。実機の設定をそのまま貼っても通るように、入力は受け付けるが、何もしない）

RADIUS_AUTH_PORT = 1812
RADIUS_ACCT_PORT = 1813


def aaa_view(cfg):
    a = cfg.get('aaa', {})
    return {'dot1x_radius': a.get('dot1x_radius', False)}


def radius_servers(cfg):
    out = {}
    for name, v in cfg.get('radius_servers', {}).items():
        out[name] = {'address': v.get('address'), 'auth_port': v.get('auth_port', RADIUS_AUTH_PORT),
                     'acct_port': v.get('acct_port', RADIUS_ACCT_PORT), 'key': v.get('key')}
    return out


def dot1x_radius_list(cfg):
    """802.1X の認証に使う RADIUS サーバー（aaa authentication dot1x default group radius のとき。アドレスと鍵が揃っているもの、名前順）。
    台帳（dot1x user）を使うときは空"""
    a = aaa_view(cfg)
    if not a['dot1x_radius']:
        return []
    return [dict(v, name=n) for n, v in sorted(radius_servers(cfg).items()) if v['address'] and v['key']]


def running_radius_lines(cfg):
    a = aaa_view(cfg)
    lines = []
    if a['dot1x_radius']:
        lines.append('aaa authentication dot1x default group radius')
    for name, v in sorted(radius_servers(cfg).items()):
        lines.append(f'radius server {name}')
        if v['address']:
            lines.append(f' address ipv4 {v["address"]} auth-port {v["auth_port"]} acct-port {v["acct_port"]}')
        if v['key']:
            lines.append(f' key {show_password(cfg, v["key"])}')
        lines.append('!')
    return lines + ['!'] if lines and lines[-1] != '!' else lines


def dot1x_method_text(cfg):
    servers = dot1x_radius_list(cfg)
    if servers:
        return 'RADIUS (' + ', '.join(f'{v["name"]} {v["address"]}:{v["auth_port"]}' for v in servers) + ')'
    if aaa_view(cfg)['dot1x_radius']:
        return 'RADIUS (no complete "radius server": it needs an address and a key)'
    return 'LOCAL (dot1x user)'


def dot1x_port_view(cfg, name):
    d = cfg['interfaces'].get(name, {}).get('dot1x', {})
    return {'control': d.get('control', 'force-authorized'), 'guest_vlan': d.get('guest_vlan'),
            'reauth': d.get('reauth', False), 'reauth_period': d.get('reauth_period', DOT1X_REAUTH_DEFAULT)}


def dot1x_auto_ports(cfg):
    """dot1x port-control auto のポート（ブリッジに入っているもの）"""
    return [n for n in bridge_ports(cfg) if dot1x_port_view(cfg, n)['control'] == 'auto']


def dot1x_state_dir():
    return os.path.join(RUN_DIR, 'dot1x-state')


def dot1x_state_path(name):
    return os.path.join(dot1x_state_dir(), f'{name}.json')


def load_dot1x_state():
    """認証済みのポート：{ポート: {'mac': …, 'user': …, 'since': …}}。hostapd のフック（fnl-dot1x-hook）が、
    ポートごとのファイルに書く（認証に成功したら作り、切断されたら消す）"""
    state = {}
    try:
        names = os.listdir(dot1x_state_dir())
    except OSError:
        return state
    for fn in names:
        if fn.endswith('.json'):
            try:
                with open(os.path.join(dot1x_state_dir(), fn)) as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    state[fn[:-5]] = data
            except (OSError, ValueError):
                pass
    return state


DOT1X_HELP = {'auto': 'Require authentication', 'force-authorized': 'Always authorized (no authentication; the default)',
              'force-unauthorized': 'Always unauthorized (the port stays closed)'}

DOT1X_GLOBAL_WARNING = ('% 802.1X is not enabled globally. Port settings have no effect until you enter '
                        '"dot1x system-auth-control".')


def show_dot1x_port(cfg, name, state):
    v = dot1x_port_view(cfg, name)
    st = state.get(name)
    if v['control'] == 'force-authorized' or not dot1x_view(cfg)['enabled']:
        status = 'AUTHORIZED'   # 認証を求めない（全体が無効なときは、ポートの設定は効かない）
    elif v['control'] == 'force-unauthorized':
        status = 'UNAUTHORIZED'
    else:
        status = 'AUTHORIZED' if st else 'UNAUTHORIZED'
    out = [f'Dot1x Info for {disp(name)}', '-' * 35,
           'PAE                       = AUTHENTICATOR',
           f'PortControl               = {v["control"].upper().replace("-", "_")}',
           'HostMode                  = SINGLE_HOST',
           f'ReAuthentication          = {"Enabled" if v["reauth"] else "Disabled"}',
           f'ReAuthPeriod              = {v["reauth_period"]}',
           f'GuestVlan                 = {v["guest_vlan"] if v["guest_vlan"] else "none"}',
           f'Port Status               = {status}']
    if v['control'] == 'auto' and dot1x_view(cfg)['enabled'] and st:
        out.append(f'Supplicant MAC            = {cisco_mac(st["mac"]) if st.get("mac") else "unknown"}')
        if st.get('user'):
            out.append(f'User                      = {st["user"]}')
    if v['control'] == 'auto' and dot1x_view(cfg)['enabled'] and not st:
        why = dot1x_last_failure(cfg, name)
        if why:
            out.append(f'Last failure              = {why}')
    return '\n'.join(out)


def show_dot1x_all(cfg):
    d = dot1x_view(cfg)
    out = []
    ports = [n for n in all_ports(cfg) if dot1x_port_view(cfg, n)['control'] != 'force-authorized']
    if not d['enabled'] and ports:
        out += [DOT1X_GLOBAL_WARNING, '']
    out += [f'Sysauthcontrol              {"Enabled" if d["enabled"] else "Disabled"}', 'Dot1x Protocol Version      3',
            f'Authentication method      {dot1x_method_text(cfg)}']
    if not ports:
        out += ['', 'No interfaces are configured for 802.1X (use "dot1x port-control auto" on an access port)']
    state = load_dot1x_state()
    for n in ports:
        out += ['', show_dot1x_port(cfg, n, state)]
    return '\n'.join(out)


def show_dot1x_interface(cfg, name):
    out = [] if dot1x_view(cfg)['enabled'] or dot1x_port_view(cfg, name)['control'] == 'force-authorized' else [DOT1X_GLOBAL_WARNING, '']
    return '\n'.join(out + [show_dot1x_port(cfg, name, load_dot1x_state())])


def running_dot1x_lines(cfg):
    d = dot1x_view(cfg)
    lines = ['dot1x system-auth-control'] if d['enabled'] else []
    lines += [f'dot1x user {n} password {show_password(cfg, pw)}' for n, pw in sorted(d['users'].items())]
    return lines + ['!'] if lines else []


def running_dot1x_port_lines(cfg, name):
    """インターフェースの下の dot1x の行（既定の値は出さない）"""
    v = dot1x_port_view(cfg, name)
    lines = []
    if v['control'] != 'force-authorized':
        lines.append(f' dot1x port-control {v["control"]}')
    if v['guest_vlan']:
        lines.append(f' dot1x guest-vlan {v["guest_vlan"]}')
    if v['reauth']:
        lines.append(' dot1x reauthentication')
    if v['reauth_period'] != DOT1X_REAUTH_DEFAULT:
        lines.append(f' dot1x timeout reauth-period {v["reauth_period"]}')
    return lines


def dot1x_effective_view(cfg, name, p, authorized):
    """802.1X が動いているポートの、いま通す VLAN。認証済み＝access の VLAN、認証前＝guest VLAN（無ければ何も通さない）。
    802.1X が動いていないポート（全体が無効、port-control が force-authorized）は、そのまま"""
    if not dot1x_view(cfg)['enabled']:
        return p
    control = dot1x_port_view(cfg, name)['control']
    if control == 'force-authorized' or (control == 'auto' and authorized):
        return p
    guest = dot1x_port_view(cfg, name)['guest_vlan'] if control == 'auto' else None
    q = dict(p)
    if guest:
        q.update(mode='access', access_vlan=guest)
    else:
        q['mode'] = 'blocked'
    return q


HOSTAPD = 'hostapd'
HOSTAPD_CLI = 'hostapd_cli'
DOT1X_HOOK = '/usr/local/bin/fnl-dot1x-hook'


def dot1x_pki_dir():
    return os.path.join(STARTUP_DIR, 'dot1x')   # ホストの switch-config/<ノード> に残る（ラボを作り直しても、同じ CA）


def dot1x_run_dir():
    return os.path.join(RUN_DIR, 'dot1x')


# ---- 認証に失敗した理由（2026-12-02〜）。hostapd のログ・フックのイベントから、考えられる理由を出す ----
FAIL_RADIUS_REJECT = ('Rejected by the RADIUS server (wrong user name or password, or the user is not defined there; '
                      'see "show radius log" on the RADIUS node)')
FAIL_LOCAL_REJECT = ('Rejected (the user is not in "dot1x user", the password differs from the one on the PC, '
                     'or the PC does not trust the CA: see "show dot1x ca")')
FAIL_NO_RESPONSE = 'No response from the RADIUS server {addr} (is the node running, and does "ping" reach it from the switch?)'
FAIL_UNREACHABLE = 'The RADIUS server {addr} is unreachable from the switch (no route: check the SVI / ip default-gateway)'


def dot1x_fail_path(name):
    return os.path.join(dot1x_state_dir(), f'{name}.fail')


def dot1x_last_failure(cfg, name, now=None):
    """そのポートの、いちばん新しい認証の失敗の理由（無ければ None）。
    拒否された：フックが書いた記録。応答が無い：hostapd のログで、認証の開始のあとに成功も失敗も無く、5秒以上たっている"""
    now = time.time() if now is None else now
    pending = None
    log = os.path.join(dot1x_run_dir(), f'{name}.log')
    try:
        with open(log, errors='replace') as f:
            lines = f.read().splitlines()[-400:]
        age = now - os.path.getmtime(log)
    except OSError:
        lines, age = [], 0
    last_start = max((i for i, ln in enumerate(lines) if 'CTRL-EVENT-EAP-STARTED' in ln), default=-1)
    done = any(('EAP-SUCCESS' in ln or 'EAP-FAILURE' in ln or 'AP-STA-CONNECTED' in ln) for ln in lines[last_start + 1:])
    servers = dot1x_radius_list(cfg)
    if last_start >= 0 and not done and age > 5 and servers:
        addr = f'{servers[0]["address"]}:{servers[0]["auth_port"]}'
        unreachable = any('Network unreachable' in ln for ln in lines[last_start:])   # 開始より前の行（起動時の古いもの）は見ない
        pending = (FAIL_UNREACHABLE if unreachable else FAIL_NO_RESPONSE).format(addr=addr)
    rec = read_json(dot1x_fail_path(name), None)
    if pending:
        # 拒否の記録より、あとの出来事（応答が無い）を優先する。記録の時刻より、ログの更新が新しい時だけ
        if not rec or os.path.exists(log) and os.path.getmtime(log) > rec.get('time', 0) + 1:
            return pending
    if rec and rec.get('reason'):
        return rec['reason']
    return pending


def dot1x_pki_files():
    d = dot1x_pki_dir()
    return {k: os.path.join(d, k) for k in ('ca.pem', 'ca.key', 'server.pem', 'server.key')}


def _openssl(*args):
    return sh('openssl', *args, timeout=60).returncode == 0


def _sign(csr, out, ext_text, days):
    """CA で署名する（extfile に、用途などを書く）"""
    f = dot1x_pki_files()
    ext = out + '.ext'
    with open(ext, 'w') as fh:
        fh.write(ext_text)
    try:
        return _openssl('x509', '-req', '-in', csr, '-CA', f['ca.pem'], '-CAkey', f['ca.key'], '-CAcreateserial',
                        '-out', out, '-days', str(days), '-extfile', ext)
    finally:
        for path in (ext, f['ca.pem'][:-4] + '.srl'):
            try:
                os.remove(path)
            except OSError:
                pass


def ensure_dot1x_pki(hostname):
    """認証局（CA）とサーバー証明書を、無ければ作る。成功すれば True"""
    f = dot1x_pki_files()
    if all(os.path.exists(x) for x in f.values()):
        return True
    d = dot1x_pki_dir()
    try:
        os.makedirs(d, exist_ok=True)
        os.chmod(d, 0o700)
    except OSError:
        return False
    csr = os.path.join(d, 'server.csr')
    ok = (_openssl('req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-keyout', f['ca.key'], '-out', f['ca.pem'],
                   '-days', '3650', '-subj', f'/CN=FNL 802.1X CA ({hostname})')
          and _openssl('req', '-newkey', 'rsa:2048', '-nodes', '-keyout', f['server.key'], '-out', csr, '-subj', f'/CN={hostname}')
          and _sign(csr, f['server.pem'], f'extendedKeyUsage=serverAuth\nsubjectAltName=DNS:{hostname}\n', 3650))
    try:
        os.remove(csr)
    except OSError:
        pass
    if not ok:
        for x in f.values():  # 作りかけは残さない（次に、最初から作り直す）
            try:
                os.remove(x)
            except OSError:
                pass
        return False
    for x in (f['ca.key'], f['server.key']):
        os.chmod(x, 0o600)
    return True


def issue_dot1x_client_cert(name, hostname):
    """EAP-TLS 用のクライアント証明書と鍵を作る。(証明書のPEM, 鍵のPEM) か None"""
    if not ensure_dot1x_pki(hostname):
        return None
    import tempfile
    with tempfile.TemporaryDirectory(dir=dot1x_pki_dir()) as tmp:
        key, csr, crt = (os.path.join(tmp, x) for x in ('c.key', 'c.csr', 'c.pem'))
        if not (_openssl('req', '-newkey', 'rsa:2048', '-nodes', '-keyout', key, '-out', csr, '-subj', f'/CN={name}')
                and _sign(csr, crt, 'extendedKeyUsage=clientAuth\n', 825)):
            return None
        with open(crt) as a, open(key) as b:
            return a.read(), b.read()


def dot1x_eap_user_text(cfg):
    """hostapd の eap_user ファイル：PEAP（MSCHAPv2）は、台帳のユーザー。EAP-TLS は、CA が署名した証明書なら誰でも"""
    users = dot1x_view(cfg)['users']
    # 方式は、1行にまとめる（別の行に分けると、hostapd は、最初に一致した行の方式しか許さず、EAP-TLS が拒否される）
    lines = ['* PEAP,TLS' if users else '* TLS']
    lines += [f'"{n}" MSCHAPV2 "{pw}" [2]' for n, pw in sorted(users.items())]
    return '\n'.join(lines) + '\n'


def dot1x_hostapd_conf(cfg, name):
    v = dot1x_port_view(cfg, name)
    head = [f'interface={name}', 'driver=wired', 'ieee8021x=1', f'eap_reauth_period={v["reauth_period"] if v["reauth"] else 0}']
    tail = [f'ctrl_interface={os.path.join(dot1x_run_dir(), "ctrl")}', '']
    servers = dot1x_radius_list(cfg)
    if servers:   # 外部の RADIUS に問い合わせる（hostapd は、先頭のサーバーから使い、応答がなければ次へ）
        mid = ['eap_server=0', f'nas_identifier={cfg["hostname"]}']
        for sv in servers:
            mid += [f'auth_server_addr={sv["address"]}', f'auth_server_port={sv["auth_port"]}', f'auth_server_shared_secret={sv["key"]}']
        return '\n'.join(head + mid + tail)
    f = dot1x_pki_files()
    return '\n'.join(head + [
        'eap_server=1', f'eap_user_file={os.path.join(dot1x_run_dir(), "eap_user")}',
        f'server_cert={f["server.pem"]}', f'private_key={f["server.key"]}', f'ca_cert={f["ca.pem"]}'] + tail)


def dot1x_session_user(name, mac):
    """認証したユーザー名（hostapd の dot1xAuthSessionUserName）。RADIUS のときは取れる。取れなければ None"""
    try:
        out = sh(HOSTAPD_CLI, '-i', name, '-p', os.path.join(dot1x_run_dir(), 'ctrl'), 'sta', mac, timeout=3).stdout
    except OSError:
        return None
    m = re.search(r'^dot1xAuthSessionUserName=(\S+)', out or '', re.M)
    return m.group(1) if m else None


def dot1x_hook(args):
    """hostapd_cli -a から呼ばれる（fnl-dot1x-hook）：認証の成功・失敗・切断を、状態ファイルとログに残す"""
    if len(args) < 2 or not re.match(r'^eth\d+$', args[0]):
        return
    name, event = args[0], args[1]
    mac = parse_mac(args[2]) if len(args) > 2 else None
    path = dot1x_state_path(name)
    if event == 'AP-STA-CONNECTED' and mac:
        os.makedirs(dot1x_state_dir(), exist_ok=True)
        with open(path + '.tmp', 'w') as f:
            json.dump({'mac': mac, 'user': dot1x_session_user(name, mac), 'since': time.time()}, f)
        os.replace(path + '.tmp', path)
        try:
            os.remove(dot1x_fail_path(name))
        except OSError:
            pass
        log_event(f'%DOT1X-5-SUCCESS: Authentication successful for client ({cisco_mac(mac)}) on Interface {name}')
    elif event == 'AP-STA-DISCONNECTED':
        try:
            os.remove(path)
        except OSError:
            pass
        log_event(f'%DOT1X-5-LOGOFF: Client{f" ({cisco_mac(mac)})" if mac else ""} disconnected from Interface {name}')
    elif event in ('CTRL-EVENT-EAP-FAILURE', 'CTRL-EVENT-EAP-FAILURE2') and mac:   # 末尾に 2 が付くのは、RADIUS に問い合わせたとき
        radius = event.endswith('2')
        reason = FAIL_RADIUS_REJECT if radius else FAIL_LOCAL_REJECT
        os.makedirs(dot1x_state_dir(), exist_ok=True)
        with open(dot1x_fail_path(name) + '.tmp', 'w') as f:
            json.dump({'mac': mac, 'reason': reason, 'time': time.time()}, f)
        os.replace(dot1x_fail_path(name) + '.tmp', dot1x_fail_path(name))
        log_event(f'%DOT1X-5-FAIL: Authentication failed for client ({cisco_mac(mac)}) on Interface {name}'
                  f' (reason: {"rejected by RADIUS server" if radius else "rejected by local user list"})')


class Dot1xAgent:
    """802.1X（認証する側）。port-control auto のポートごとに hostapd を1つ動かす。
    認証の成功・切断は、フック（dot1x_hook）が状態ファイルに残す。ポートの VLAN は、その状態を見て Agent が決める
    （dot1x_effective_view）。hostapd は、リンクダウンを見ないので、ここで見て、端末を切断する"""

    def __init__(self):
        self.procs = {}      # ポート → {'sig': 設定の指紋, 'hostapd': Popen, 'cli': Popen}
        self.carrier = {}    # ポート → 前回のリンク
        self.open = set()    # 認証済みのポート
        self.pki_failed = False

    def wanted(self, cfg):
        if not dot1x_view(cfg)['enabled']:
            return []
        return [n for n in dot1x_auto_ports(cfg) if not port_view(cfg, n)['shutdown'] and os.path.exists(f'/sys/class/net/{n}')]

    def stop(self, name):
        pr = self.procs.pop(name, None)
        for key in ('cli', 'hostapd'):
            if pr and pr.get(key):
                try:
                    pr[key].terminate()
                    pr[key].wait(timeout=3)
                except Exception:
                    try:
                        pr[key].kill()
                    except Exception:
                        pass
        if pr and pr.get('log'):
            pr['log'].close()
        try:
            os.remove(dot1x_state_path(name))
        except OSError:
            pass
        self.carrier.pop(name, None)

    def start(self, cfg, name, sig):
        run = dot1x_run_dir()
        os.makedirs(os.path.join(run, 'ctrl'), exist_ok=True)
        conf = os.path.join(run, f'{name}.conf')
        with open(conf, 'w') as f:
            f.write(dot1x_hostapd_conf(cfg, name))
        try:
            os.remove(dot1x_state_path(name))   # 作り直したら、認証は、最初から
        except OSError:
            pass
        log = open(os.path.join(run, f'{name}.log'), 'w')
        hostapd = subprocess.Popen([HOSTAPD, conf], stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        # hostapd_cli は、hostapd が制御用のソケットを作ってから起動する（先に起動すると、つなげず、すぐ終わる）。start_cli が行う
        self.procs[name] = {'sig': sig, 'hostapd': hostapd, 'cli': None, 'log': log}
        self.carrier[name] = carrier(name)

    def start_cli(self, name):
        pr = self.procs[name]
        run = dot1x_run_dir()
        if os.path.exists(os.path.join(run, 'ctrl', name)):
            pr['cli'] = subprocess.Popen([HOSTAPD_CLI, '-i', name, '-p', os.path.join(run, 'ctrl'), '-a', DOT1X_HOOK],
                                         stdout=pr['log'], stderr=subprocess.STDOUT, start_new_session=True)

    def deauthenticate(self, name, mac):
        sh(HOSTAPD_CLI, '-i', name, '-p', os.path.join(dot1x_run_dir(), 'ctrl'), 'deauthenticate', mac, timeout=5)

    def tick(self, cfg, hostname='switch'):
        """毎秒。認証済みのポートの集合が変わったら True（VLAN を入れ直す）"""
        want = self.wanted(cfg)
        for name in [n for n in self.procs if n not in want]:
            self.stop(name)
        radius = bool(dot1x_radius_list(cfg))   # RADIUS に問い合わせるときは、スイッチの証明書は要らない
        if want and not radius and not self.pki_failed and not ensure_dot1x_pki(hostname):
            self.pki_failed = True
            log_event('%DOT1X-3-PKI: Could not create the 802.1X certificates (openssl failed). Ports stay unauthorized.')
        if want and (radius or not self.pki_failed):
            run = dot1x_run_dir()
            os.makedirs(run, exist_ok=True)
            eap = dot1x_eap_user_text(cfg)
            with open(os.path.join(run, 'eap_user'), 'w') as f:
                f.write(eap)
            for name in want:
                sig = (dot1x_hostapd_conf(cfg, name), eap)
                pr = self.procs.get(name)
                if pr and (pr['sig'] != sig or pr['hostapd'].poll() is not None):
                    self.stop(name)
                    pr = None
                if not pr:
                    self.start(cfg, name, sig)
                    continue
                if pr['cli'] is None or pr['cli'].poll() is not None:
                    self.start_cli(name)   # ソケットができるまでは、次の tick で、もう一度
                now = carrier(name)
                if self.carrier.get(name) and not now:   # ケーブルが抜かれた：端末を切断し、未認証に戻す
                    st = load_dot1x_state().get(name)
                    if st and st.get('mac'):
                        self.deauthenticate(name, st['mac'])
                    try:
                        os.remove(dot1x_state_path(name))
                    except OSError:
                        pass
                self.carrier[name] = now
        else:
            for name in list(self.procs):
                self.stop(name)
        opened = set(load_dot1x_state()) & set(want)
        changed = opened != self.open
        self.open = opened
        return changed


def bridge_vlan_protocol(cfg, ports):
    """ブリッジのVLANのプロトコル。dot1q-tunnelのポートが1つでもあれば802.1ad（Q-in-Q。2026-11-26〜）。
    Linuxのブリッジは、プロトコルがブリッジ全体で1つなので、トランクの外側のタグも0x88a8（S-tag）になる"""
    return '802.1ad' if any(port_view(cfg, n)['mode'] == 'dot1q-tunnel' for n in ports) else '802.1Q'


def link_vlan_protocol(dev):
    """デバイス（ブリッジ・VLANデバイス）が使っているVLANのプロトコル。取れなければNone"""
    try:
        info = json.loads(sh('ip', '-j', '-d', 'link', 'show', 'dev', dev).stdout or '[]')[0]['linkinfo']['info_data']
        return info.get('vlan_protocol') or info.get('protocol')
    except (ValueError, KeyError, IndexError):
        return None


def show_dot1q_tunnel(cfg):
    ports = [n for n in bridge_ports(cfg) if port_view(cfg, n)['mode'] == 'dot1q-tunnel']
    if not ports:
        return 'No dot1q-tunnel interfaces'
    out = ['dot1q-tunnel mode LAN Port(s)', '-----------------------------']
    out += [f'{disp(n)}  (S-VLAN {port_view(cfg, n)["access_vlan"]})' for n in ports]
    return '\n'.join(out)


def show_vlan_brief(cfg):
    out = [f'{"VLAN":<5}{"Name":<33}{"Status":<10}Ports', '---- ' + '-' * 32 + ' --------- ' + '-' * 30]
    for vid in sorted(cfg['vlans'], key=int):
        ports = [disp(n) for n in bridge_ports(cfg) if port_view(cfg, n)['mode'] in ('access', 'dot1q-tunnel') and port_view(cfg, n)['access_vlan'] == int(vid)]
        out.append(f'{vid:<5}{cfg["vlans"][vid]:<33}{"active":<10}{", ".join(ports)}')
    return '\n'.join(out)


def show_interfaces_status(cfg):
    out = [f'{"Port":<9}{"Name":<19}{"Status":<13}Vlan']
    for name in all_ports(cfg):
        p = port_view(cfg, name)
        vlan = 'trunk' if p['mode'] == 'trunk' else str(p['access_vlan'])
        if member_of(cfg, name):
            vlan = 'trunk' if port_view(cfg, f'po{member_of(cfg, name)}')['mode'] == 'trunk' else str(port_view(cfg, f'po{member_of(cfg, name)}')['access_vlan'])
        out.append(f'{disp(name):<9}{p["description"][:18]:<19}{link_status(name, p):<13}{vlan}')
    return '\n'.join(out)


def show_interfaces_trunk(cfg):
    trunks = [n for n in bridge_ports(cfg) if port_view(cfg, n)['mode'] == 'trunk']
    if not trunks:
        return ''
    out = [f'{"Port":<9}{"Mode":<13}{"Status":<13}Native vlan']
    for n in trunks:
        p = port_view(cfg, n)
        out.append(f'{disp(n):<9}{"on":<13}{"trunking" if link_status(n, p) == "connected" else link_status(n, p):<13}{p["native"]}')
    out += ['', f'{"Port":<9}Vlans allowed on trunk']
    for n in trunks:
        p = port_view(cfg, n)
        out.append(f'{disp(n):<9}{"1-4094" if p["allowed"] == "all" else format_vlan_list(p["allowed"])}')
    return '\n'.join(out)


# ---------------------------------------------------------------------------
# コマンドの文法（Cisco風）。表示メッセージは英語（2026-10-14：端末で日本語が文字化けしたため）
# ---------------------------------------------------------------------------
# 文法は「キーワード／引数」の木。各キーワードは一意に決まる範囲で省略でき（conf t、int e1、sw mo acc）、
# 完全一致のキーワードは前方一致より優先する。キーワードに一致しない時だけ引数として解釈する。
#   <vlan>  1-4094   <vlans> VLANリスト(1,10-20)   <iface> eth1（e1 / eth 1 / Ethernet1も可）
#   <ifaces> eth1-3,eth5   <word> 1語   <line> 行の残り全部

IFACE_WORD = re.compile(r'e(t(h(e(r(n(e(t)?)?)?)?)?)?)?', re.I)


PO_WORD = re.compile(r'po(r(t(-(c(h(a(n(n(e(l)?)?)?)?)?)?)?)?)?)?', re.I)


def norm_iface(tok):
    m = re.fullmatch(r'e(?:t(?:h(?:e(?:r(?:n(?:e(?:t)?)?)?)?)?)?)?(\d+)', tok, re.I)
    if m and int(m.group(1)) >= 1:
        return f'eth{int(m.group(1))}'
    m = re.fullmatch(r'po(?:r(?:t(?:-(?:c(?:h(?:a(?:n(?:n(?:e(?:l)?)?)?)?)?)?)?)?)?)?(\d+)', tok, re.I)
    if m and 1 <= int(m.group(1)) <= 64:
        return f'po{int(m.group(1))}'
    return None


def norm_iface_range(tok):
    names = []
    for part in tok.split(','):
        m = re.fullmatch(r'(?:e(?:t(?:h(?:e(?:r(?:n(?:e(?:t)?)?)?)?)?)?)?)?(\d+)(?:-(?:e(?:t(?:h)?)?)?(\d+))?', part, re.I)
        if not m:
            return None
        a, b = int(m.group(1)), int(m.group(2) or m.group(1))
        if not (1 <= a <= b <= 64):
            return None
        names += [f'eth{i}' for i in range(a, b + 1)]
    return names or None


def tokenize(line):
    """空白で分け、`eth 1` / `ethernet 1-3` のように名前と番号が離れていたら1語にまとめる"""
    # Ciscoと同じ `interface range eth1 - 3 , eth5` も通す（rangeの行でだけ-と,の前後の空白を詰める。
    # descriptionの「a - b」等は変えない）
    m = re.match(r'(\s*int\S*\s+ran\S*\s+)(.*)$', line, re.I)
    if m:
        line = m.group(1) + re.sub(r'([a-z])\s+(\d)', r'\1\2', re.sub(r'\s*([-,])\s*', r'\1', m.group(2)), flags=re.I)
    raw = line.split()
    tokens = []
    i = 0
    while i < len(raw):
        tok = raw[i]
        if (IFACE_WORD.fullmatch(tok) or PO_WORD.fullmatch(tok)) and i + 1 < len(raw) and re.match(r'\d', raw[i + 1]):
            tok += raw[i + 1]
            i += 1
        m = re.fullmatch(r'(vlan)(\d+)', tok, re.I)
        if m and tokens and tokens[-1].lower().startswith('int'):  # int vlan10 → int vlan 10
            tokens += [m.group(1), m.group(2)]
            i += 1
            continue
        tokens.append(tok)
        i += 1
    return tokens


ARG_CHECK = {
    '<vlan>': lambda t: t.isdigit() and 1 <= int(t) <= 4094,
    '<vlans>': lambda t: parse_vlan_list(t) is not None,
    '<iface>': lambda t: norm_iface(t) is not None,
    '<ifaces>': lambda t: norm_iface_range(t) is not None,
    '<word>': lambda t: True,
    '<loglevel>': lambda t: parse_level(t) is not None,
    '<facility>': lambda t: t.lower() in SYSLOG_FACILITIES,
    '<rmaction>': lambda t: t.lower() in ('permit', 'deny'),
    '<line>': lambda t: True,
    '<bridge-prio>': lambda t: t.isdigit() and int(t) <= 61440 and int(t) % 4096 == 0,
    '<port-prio>': lambda t: t.isdigit() and int(t) <= 240 and int(t) % 16 == 0,
    '<cost>': lambda t: t.isdigit() and 1 <= int(t) <= 200000000,
    '<msti>': lambda t: t.isdigit() and 1 <= int(t) <= MAX_MSTI,
    '<msti0>': lambda t: t.isdigit() and 0 <= int(t) <= MAX_MSTI,
    '<revision>': lambda t: t.isdigit() and int(t) <= 65535,
    '<hello>': lambda t: t.isdigit() and 1 <= int(t) <= 10,
    '<fwd>': lambda t: t.isdigit() and 4 <= int(t) <= 30,
    '<maxage>': lambda t: t.isdigit() and 6 <= int(t) <= 40,
    '<mac>': lambda t: parse_mac(t) is not None,
    '<ip>': is_ipv4,
    '<ipprefix>': is_ipv4_prefix,
    '<ip6>': lambda t: is_ipv6(t),
    '<mask>': lambda t: mask_to_prefix(t) is not None,
    '<count>': lambda t: t.isdigit() and 1 <= int(t) <= 2147483647,
    '<port>': lambda t: t.isdigit() and 1 <= int(t) <= 65535,
    '<size>': lambda t: t.isdigit() and 36 <= int(t) <= 18024,
    '<pw>': lambda t: True,
    '<line0>': lambda t: t == '0',
    '<group>': lambda t: t.isdigit() and 1 <= int(t) <= 64,
    '<psmax>': lambda t: t.isdigit() and 1 <= int(t) <= 8192,
    '<aging>': lambda t: t.isdigit() and 10 <= int(t) <= 1000000,
    '<reauth>': lambda t: t.isdigit() and 1 <= int(t) <= 65535,
}
ARG_HELP = {
    '<vlan>': ('<1-4094>', 'VLAN ID'),
    '<vlans>': ('WORD', 'VLAN IDs of the allowed VLANs (e.g. 10,20,30-40)'),
    '<iface>': ('ethN', 'Interface (e.g. eth1)'),
    '<ifaces>': ('WORD', 'Interface range (e.g. eth1-3,eth5)'),
    '<word>': ('WORD', ''),
    '<loglevel>': ('<0-7>', 'Logging severity level (emergencies … debugging)'),
    '<facility>': ('WORD', 'Facility parameter for syslog messages (kern … local7)'),
    '<rmaction>': ('permit|deny', 'Route map denies or permits set operations'),
    '<line>': ('LINE', ''),
    '<bridge-prio>': ('<0-61440>', 'bridge priority in increments of 4096'),
    '<port-prio>': ('<0-240>', 'port priority in increments of 16'),
    '<cost>': ('<1-200000000>', 'port path cost'),
    '<msti>': (f'<1-{MAX_MSTI}>', 'MST instance id'),
    '<msti0>': (f'<0-{MAX_MSTI}>', 'MST instance id (0 = CIST)'),
    '<revision>': ('<0-65535>', 'Configuration revision number'),
    '<hello>': ('<1-10>', 'number of seconds between generation of config BPDUs'),
    '<fwd>': ('<4-30>', 'number of seconds for the forward delay timer'),
    '<maxage>': ('<6-40>', 'maximum number of seconds the information in a BPDU is valid'),
    '<mac>': ('H.H.H', '48 bit mac address'),
    '<ip>': ('A.B.C.D', 'IP address'),
    '<ipprefix>': ('A.B.C.D/M', 'IP address and prefix length (e.g. 10.0.0.1/24)'),
    '<ip6>': ('X:X:X:X::X', 'IPv6 address'),
    '<mask>': ('A.B.C.D', 'IP subnet mask'),
    '<count>': ('<1-2147483647>', 'Number of pings'),
    '<port>': ('<1-65535>', 'UDP port number'),
    '<size>': ('<36-18024>', 'Datagram size'),
    '<pw>': ('LINE', 'The password'),
    '<line0>': ('<0-0>', 'First Line number'),
    '<group>': ('<1-64>', 'Channel group number'),
    '<psmax>': ('<1-8192>', 'Maximum addresses'),
    '<aging>': ('<10-1000000>', 'Aging time in seconds'),
    '<reauth>': ('<1-65535>', 'Seconds between re-authentications'),
}
KEYWORD_HELP = {
    'aaa': 'Authentication, Authorization and Accounting', 'radius': 'RADIUS server configuration', 'server': 'Server',
    'ipv4': 'IPv4 address', 'key': 'The RADIUS shared secret', 'auth-port': 'UDP port for RADIUS authentication server (default is 1812)',
    'acct-port': 'UDP port for RADIUS accounting server (default is 1813)', 'group': 'Use Server-group', 'new-model': 'Accepted for compatibility (not needed in FNL)',
    'authentication': 'Authentication configurations parameters',
    'configure': 'Enter configuration mode', 'terminal': 'Configure from the terminal',
    'copy': 'Copy from one file to another', 'show': 'Show running system information',
    'write': 'Write running configuration to memory', 'memory': 'Write to NV memory',
    'enable': 'Turn on privileged commands', 'interfaces': 'Interface status and configuration',
    'mac': 'MAC configuration', 'address-table': 'MAC forwarding table', 'mac-address-table': 'MAC forwarding table',
    'vlan': 'VLAN commands', 'interface': 'Select an interface to configure', 'range': 'Interface range command',
    'switchport': 'Set switching mode characteristics', 'mode': 'Set trunking mode of the interface',
    'access': 'Set access mode characteristics of the interface', 'trunk': 'Set trunking characteristics of the interface',
    'dot1q-tunnel': 'Set trunking mode to TUNNEL unconditionally (802.1ad Q-in-Q)',
    'user': 'Local 802.1X user (FNL: replaces the RADIUS server)', 'timeout': 'Set 802.1X timers',
    'client-cert': 'Issue a client certificate for EAP-TLS (FNL)',
    'dot1x': 'IEEE 802.1X port-based authentication', 'system-auth-control': 'Enable 802.1X on this switch (required for the port settings to work)',
    'port-control': 'Set the port authorization state',
    'force-authorized': 'Always authorized, no authentication (default)', 'force-unauthorized': 'Always unauthorized, the port stays closed',
    'guest-vlan': 'VLAN used before authentication (the port is in this VLAN until a supplicant logs in)',
    'reauthentication': 'Re-authenticate the supplicant periodically', 'reauth-period': 'Seconds between re-authentications (default 3600)',
    'allowed': 'Set allowed VLAN characteristics when interface is in trunking mode',
    'native': 'Set trunking native characteristics when interface is in trunking mode',
    'no': 'Negate a command or set its defaults', 'do': 'To run exec commands in config mode',
    'hostname': 'Set system\'s network name', 'name': 'Ascii name of the VLAN', 'description': 'Interface specific description',
    'shutdown': 'Shutdown the selected interface', 'end': 'Exit from configure mode',
    'exit': 'Exit from the current mode', 'quit': 'Exit from the EXEC', 'running-config': 'Current operating configuration',
    'startup-config': 'Contents of startup configuration', 'status': 'Show interface line status',
    'brief': 'VTP all VLAN status in brief', 'add': 'add VLANs to the current list',
    'remove': 'remove VLANs from the current list', 'all': 'all VLANs', 'none': 'no VLANs',
    'spanning-tree': 'Spanning Tree Subsystem', 'priority': 'Set the bridge priority for the spanning tree',
    'root': 'Configure switch as root', 'primary': 'Configure this switch as primary root for this spanning tree',
    'secondary': 'Configure switch as secondary root', 'hello-time': 'Set the hello interval for the spanning tree',
    'forward-time': 'Set the forward delay for the spanning tree', 'max-age': 'Set the max age interval for the spanning tree',
    'cost': 'Change an interface\'s spanning tree port path cost',
    'port-priority': 'Change an interface\'s spanning tree port priority',
    'portfast': 'Spanning tree portfast options', 'mst': 'Multiple spanning tree configuration',
    'configuration': 'Enter MST configuration submode', 'instance': 'Map vlans to an MST instance',
    'revision': 'Set configuration revision number', 'bpduguard': 'Don\'t accept BPDUs on this interface',
    'bpdufilter': 'Don\'t send or receive BPDUs on this interface', 'guard': 'Change an interface\'s spanning tree guard mode',
    'default': 'Enable by default on all access ports', 'stp': 'IEEE 802.1D spanning tree',
    'rapid-stp': 'IEEE 802.1w rapid spanning tree', 'mstp': 'IEEE 802.1s multiple spanning tree',
    'counters': 'Show interface counters', 'clear': 'Reset functions', 'dynamic': 'dynamic entry type',
    'static': 'static keyword', 'address': 'address keyword', 'count': 'Count of MAC addresses',
    'aging-time': 'Set MAC address table entry maximum age', 'logging': 'Modify message logging facilities',
    'console': 'Set console logging parameters', 'ip': 'Global IP configuration subcommands',
    'default-gateway': 'Specify default gateway (if not routing IP)', 'ping': 'Send echo messages', 'traceroute': 'Trace route to destination',
    'repeat': 'specify repeat count', 'size': 'specify datagram size', 'secret': 'Assign the privileged level secret',
    'password': 'Assign the privileged level password', 'line': 'Configure a terminal line', 'con': 'Primary terminal line',
    'login': 'Enable password checking', 'service': 'Modify use of network based services',
    'password-encryption': 'Encrypt system passwords', 'disable': 'Turn off privileged commands',
    'synchronous': 'Synchronized message output',
    'lldp': 'Global LLDP configuration subcommands', 'cdp': 'Global CDP configuration subcommands',
    'run': 'Enable protocol', 'neighbors': 'neighbor entries', 'detail': 'Show detailed information',
    'transmit': 'Enable LLDP transmission on interface', 'receive': 'Enable LLDP reception on interface',
    'etherchannel': 'EtherChannel information', 'summary': 'One-line summary per channel-group',
    'lacp': 'LACP information', 'neighbor': 'LACP neighbor information', 'channel-group': 'Etherchannel / port bundling configuration',
    'active': 'Enable LACP unconditionally', 'passive': 'Enable LACP only if a LACP device is detected',
    'on': 'Enable Etherchannel only', 'desirable': 'Enable PAgP unconditionally', 'auto': 'Enable PAgP only if a PAgP device is detected',
    'port-security': 'Security related command', 'maximum': 'Max secure addresses', 'violation': 'Security violation mode',
    'protect': 'Security violation protect mode', 'restrict': 'Security violation restrict mode',
    'mac-address': 'Secure mac address', 'sticky': 'Configure dynamic secure addresses as sticky',
    'nat': 'NAT (address translation) information and settings', 'pool': 'Define pool of addresses', 'inside': 'Inside address translation',
    'outside': 'Outside address translation', 'source': 'Source address translation', 'translations': 'Translation Entries',
    'translation': 'Translation Entries', 'statistics': 'Translation statistics', 'overload': 'Overload an address translation',
    'dhcp': 'Configure DHCP server and relay parameters', 'excluded-address': 'Prevent DHCP from assigning certain addresses', 'binding': 'DHCP address bindings',
    'crypto': 'Encryption module', 'isakmp': 'IPsec ISAKMP', 'ipsec': 'Configure IPsec policy', 'map': 'Enter a crypto map', 'policy': 'Set policy for an ISAKMP protection suite',
    'transform-set': 'Define transform and settings', 'profile': 'Define an IPsec profile', 'sa': 'Security association',
    'tunnel': 'Tunnel interface / protocol-over-protocol tunneling', 'protection': 'Tunnel protection', 'destination': 'destination of tunnel',
    'ikev2': 'IKEv2 configuration', 'proposal': 'IKEv2 proposal', 'keyring': 'IKEv2 keyring', 'peer': 'Specify a peer', 'pre-shared-key': 'Specify the pre-shared key',
    'pki': 'Public Key components', 'trustpoint': 'Define a trustpoint (CA and certificate)', 'authenticate': 'Get the CA certificate',
    'enroll': 'Request a certificate from the CA', 'generate': 'Generate new keys', 'zeroize': 'Remove keys', 'rsa': 'Generate RSA keys',
    'label': 'Name of the key pair', 'modulus': 'Key size in bits', 'trustpoints': 'Trustpoints', 'certificates': 'Certificates',
    'mypubkey': 'Show the public part of my keys', 'enrollment': 'Enrollment parameters', 'url': 'URL of the CA (http://A.B.C.D)',
    'subject-name': 'Subject name of the certificate', 'rsakeypair': 'RSA key pair to use', 'revocation-check': 'Revocation checking',
    'issuer-name': 'CA issuer name', 'grant': 'Grant requests', 'certificate': 'Certificates',
    'rsa-sig': 'Rivest-Shamir-Adleman Signature',
    'integrity': 'Integrity hash algorithm', 'aggressive-mode': 'Aggressive mode settings', 'match': 'Match values', 'identity': 'Identity',
    'default-router': 'Default routers', 'dns-server': 'DNS servers', 'domain-name': 'Domain name', 'lease': 'Address lease time', 'network': 'Network number and mask',
    # router ospf/bgp/rip の中の語（? とTab補完に出す。l3.py の router モード）
    'area': 'OSPF area parameters', 'passive-interface': 'Suppress routing updates on an interface',
    'default-information': 'Control distribution of default information', 'redistribute': 'Redistribute information from another routing protocol',
    'router-id': 'Set the router identifier', 'address-family': 'Enter address family configuration mode (BGP)',
    'version': 'Set routing protocol version (RIP)', 'default-metric': 'Set metric of redistributed routes',
    'maximum-paths': 'Forward packets over multiple paths',
}


class Node:
    """文法の木の1要素。children：キーワード/引数 → Node、func：ここで終わるコマンドの処理"""
    def __init__(self):
        self.children = {}
        self.func = None
        self.help = ''


def build_tree(entries):
    root = Node()
    for pattern, func, help_ in entries:
        node = root
        for elem in pattern:
            node = node.children.setdefault(elem, Node())
        node.func = func
        node.help = help_
    return root


class ParseError(Exception):
    def __init__(self, message, pos=None):
        super().__init__(message)
        self.pos = pos  # 何語目でエラーになったか（^の位置）


def match_children(node, tok):
    """tokに一致する子。キーワードの完全一致 > キーワードの前方一致（一意なら）> 引数"""
    low = tok.lower()
    keywords = [k for k in node.children if not k.startswith('<')]
    if low in keywords:
        return [(low, node.children[low])]
    prefixed = [k for k in keywords if k.startswith(low)]
    if prefixed:
        return [(k, node.children[k]) for k in prefixed]
    return [(k, c) for k, c in node.children.items() if k.startswith('<') and ARG_CHECK[k](tok)]


def walk(root, tokens):
    """tokensを木に沿って辿る。(最後のNode, 引数のリスト)。曖昧・不正ならParseError"""
    node = root
    args = []
    for i, tok in enumerate(tokens):
        if '<line>' in node.children and not any(k for k, _ in match_children(node, tok) if not k.startswith('<')):
            args.append(' '.join(tokens[i:]))
            return node.children['<line>'], args
        found = match_children(node, tok)
        if not found:
            raise ParseError('% Invalid input detected at \'^\' marker.', i)
        if len(found) > 1:
            raise ParseError(f'% Ambiguous command:  "{" ".join(tokens[: i + 1])}"')
        key, node = found[0]
        if key.startswith('<'):
            args.append(tok)
    return node, args


SUB_MODES = ('interface', 'vlan', 'mst', 'svi', 'line', 'router', 'route-map', 'acl-std', 'acl-ext', 'acl6', 'dhcp6', 'radius-server', 'dhcp', 'isakmp', 'transform', 'cmap', 'ipprofile', 'tunnel', 'ikev2-proposal', 'ikev2-policy', 'ikev2-keyring', 'ikev2-peer', 'ikev2-profile', 'isakmp-peer', 'pki-trustpoint', 'pki-server')  # router＝router ospf等（プラグイン l3.py、FRRに渡す）


def filter_output(lines, kind, pattern):
    if kind == 'include':
        return [x for x in lines if pattern.search(x)]
    if kind == 'exclude':
        return [x for x in lines if not pattern.search(x)]
    if kind == 'begin':
        for i, x in enumerate(lines):
            if pattern.search(x):
                return lines[i:]
        return []
    # section：一致した行と、その下の字下げされた行
    out, inside = [], False
    for x in lines:
        if x and not x[0].isspace():
            inside = bool(pattern.search(x))
        if inside or (x and not x[0].isspace() and pattern.search(x)):
            out.append(x)
    return out


def merge_changes(d, changes, unset=lambda k, v: v is None):
    """設定の辞書に変更を入れる。値がNone（unset）のキーは消す"""
    for k, v in changes.items():
        if unset(k, v):
            d.pop(k, None)
        else:
            d[k] = v


class Cli:
    def __init__(self):
        self.mode = 'exec'
        self.waiting_input = False
        self.ifaces = []  # interfaceモードの対象
        self.radius_name = None  # radius-serverモードの対象
        self.vlan = None  # vlanモードの対象
        self.svi = None  # interface vlan N のN
        self.trees = {mode: build_tree(entries) for mode, entries in self.build_grammar().items()}

    # ---- 文法 ----
    def build_grammar(self):
        p = lambda f: (lambda a: print(f(self.cfg())))  # noqa: E731
        show = [
            (['show', 'running-config'], p(show_running), 'Current operating configuration'),
            (['show', 'startup-config'], self.show_startup, 'Contents of startup configuration'),
            (['show', 'vlan'], p(show_vlan_brief), 'VTP VLAN status'),
            (['show', 'vlan', 'brief'], p(show_vlan_brief), 'VTP all VLAN status in brief'),
            (['show', 'interfaces'], p(show_interfaces_all), 'Interface status and configuration'),
            (['show', 'interfaces', '<iface>'], lambda a: print(show_interface_detail(self.cfg(), norm_iface(a[0]))), 'Interface'),
            (['show', 'interfaces', 'counters'], p(show_interfaces_counters), 'Show interface counters'),
            (['show', 'logging'], p(show_logging), 'Show the contents of logging buffers'),
            (['show', 'ip', 'interface', 'brief'], p(show_ip_interface_brief), 'Brief summary of IP status and configuration'),
            (['show', 'etherchannel', 'summary'], p(show_etherchannel_summary), 'One-line summary per channel-group'),
            (['show', 'dot1x'], p(show_dot1x_all), 'Show 802.1X information'),
            (['show', 'dot1x', 'all'], p(show_dot1x_all), 'Show 802.1X information for all interfaces'),
            (['show', 'dot1x', 'ca'], lambda a: self.do_show_dot1x_ca(), 'Show the CA certificate (PEM) that signs the server and client certificates'),
            (['show', 'dot1x', 'interface', '<iface>'], lambda a: print(show_dot1x_interface(self.cfg(), norm_iface(a[0]))), 'Show 802.1X information for one interface'),
            (['show', 'port-security'], p(show_port_security), 'Show secure port information'),
            (['show', 'port-security', 'interface', '<iface>'], lambda a: print(show_port_security_interface(self.cfg(), norm_iface(a[0]))), 'Show secure interface'),
            (['show', 'port-security', 'address'], p(show_port_security_address), 'Show secure address'),
            (['show', 'lacp', 'neighbor'], p(show_lacp_neighbor), 'LACP neighbor information'),
            (['show', 'lldp'], p(show_lldp), 'LLDP information'),
            (['show', 'lldp', 'neighbors'], p(show_lldp_neighbors), 'LLDP neighbor entries'),
            (['show', 'lldp', 'neighbors', 'detail'], lambda a: print(show_lldp_neighbors(self.cfg(), True)), 'Show detailed information'),
            (['show', 'cdp'], p(show_cdp), 'CDP information'),
            (['show', 'cdp', 'neighbors'], p(show_cdp_neighbors), 'CDP neighbor entries'),
            (['show', 'cdp', 'neighbors', 'detail'], lambda a: print(show_cdp_neighbors(self.cfg(), True)), 'Show detailed information'),
            (['show', 'interfaces', 'vlan', '<vlan>'], lambda a: print(show_svi_detail(self.cfg(), int(a[0]))), 'VLAN interface'),
            (['show', 'interfaces', 'status'], p(show_interfaces_status), 'Show interface line status'),
            (['show', 'interfaces', 'trunk'], p(show_interfaces_trunk), 'Show interface trunk information'),
            (['show', 'dot1q-tunnel'], p(show_dot1q_tunnel), 'Show dot1q-tunnel (Q-in-Q) ports'),
            *self.mac_show_entries(),
            (['show', 'spanning-tree'], p(show_spanning_tree), 'Spanning tree topology'),
            (['show', 'spanning-tree', 'mst'], lambda a: print(show_spanning_tree(self.cfg(), None)), 'Multiple spanning trees'),
            (['show', 'spanning-tree', 'mst', '<msti0>'], lambda a: print(show_spanning_tree(self.cfg(), int(a[0]))), 'MST instance'),
            (['show', 'spanning-tree', 'mst', 'configuration'], p(show_mst_configuration), 'MST current region configuration'),
        ]
        stp_vlan = ['spanning-tree', 'vlan', '<vlans>']
        common_cfg = [
            (['end'], self.do_end, 'Exit from configure mode'),
            (['exit'], self.do_exit, 'Exit from the current mode'),
            (['do', '<line>'], self.do_do, 'To run exec commands in config mode'),
        ]
        grammar = {
            'exec': show + [
                (['configure'], self.do_conf, 'Enter configuration mode'),
                (['configure', 'terminal'], self.do_conf, 'Configure from the terminal'),
                (['enable'], lambda a: None, 'Turn on privileged commands'),
                (['write'], self.do_write, 'Write running configuration to memory'),
                (['write', 'memory'], self.do_write, 'Write to NV memory'),
                (['copy', 'running-config', 'startup-config'], self.do_write, 'Copy to startup configuration'),
                (['dot1x', 'client-cert', '<word>'], lambda a: self.do_dot1x_client_cert(a[0]), 'Issue a client certificate for EAP-TLS (FNL)'),
                (['ping', '<ip>'], self.do_ping, 'Send echo messages'),
                (['ping', '<ip6>'], self.do_ping, 'Send echo messages'),
                (['ping', 'ipv6', '<ip6>'], self.do_ping, 'IPv6 echo'),
                (['ping', 'ipv6', '<ip6>', 'repeat', '<count>'], self.do_ping, 'specify repeat count'),
                (['ping', '<ip6>', 'repeat', '<count>'], self.do_ping, 'specify repeat count'),
                (['ping', '<ip>', 'repeat', '<count>'], self.do_ping, 'specify repeat count'),
                (['traceroute', '<ip>'], self.do_traceroute, 'Trace route to destination'),
                (['traceroute', '<ip6>'], self.do_traceroute, 'Trace route to destination'),
                (['traceroute', 'ipv6', '<ip6>'], self.do_traceroute, 'Trace route to IPv6 destination'),
                (['ping', '<ip>', 'size', '<size>'], lambda a: self.do_ping([a[0]], size=int(a[1])), 'specify datagram size'),
                (['disable'], self.do_disable, 'Turn off privileged commands'),
                (['clear', 'counters'], self.do_clear_counters, 'Clear counters on all interfaces'),
                (['clear', 'counters', '<iface>'], self.do_clear_counters, 'Clear counters on one interface'),
                (['clear', 'mac', 'address-table', 'dynamic'], lambda a: clear_mac(), 'Clear all dynamic entries'),
                (['clear', 'mac', 'address-table', 'dynamic', 'address', '<mac>'], lambda a: clear_mac(address=parse_mac(a[0])), '48 bit mac address'),
                (['clear', 'mac', 'address-table', 'dynamic', 'interface', '<iface>'], lambda a: clear_mac(iface=norm_iface(a[0])), 'interface'),
                (['clear', 'mac', 'address-table', 'dynamic', 'vlan', '<vlan>'], lambda a: clear_mac(vlan=int(a[0])), 'VLAN'),
                (['clear', 'logging'], self.do_clear_logging, 'Clear logging buffer'),
                (['clear', 'port-security', 'all'], lambda a: self.do_clear_psec(('dynamic', 'sticky', 'configured')), 'Clear all secure addresses'),
                (['clear', 'port-security', 'dynamic'], lambda a: self.do_clear_psec(('dynamic',)), 'Clear secure dynamic addresses'),
                (['clear', 'port-security', 'sticky'], lambda a: self.do_clear_psec(('sticky',)), 'Clear secure sticky addresses'),
                (['clear', 'port-security', 'dynamic', 'interface', '<iface>'], lambda a: self.do_clear_psec(('dynamic',), norm_iface(a[0])), 'interface'),
                (['clear', 'port-security', 'sticky', 'interface', '<iface>'], lambda a: self.do_clear_psec(('sticky',), norm_iface(a[0])), 'interface'),
                (['exit'], self.do_logout, 'Exit from the EXEC'),
                (['quit'], self.do_logout, 'Exit from the EXEC'),
            ],
            'user': [e for e in show if e[0][1] not in ('running-config', 'startup-config')] + [
                (['enable'], self.do_enable, 'Turn on privileged commands'),
                (['ping', '<ip>'], self.do_ping, 'Send echo messages'),
                (['ping', '<ip6>'], self.do_ping, 'Send echo messages'),
                (['ping', 'ipv6', '<ip6>'], self.do_ping, 'IPv6 echo'),
                (['traceroute', '<ip>'], self.do_traceroute, 'Trace route to destination'),
                (['traceroute', '<ip6>'], self.do_traceroute, 'Trace route to destination'),
                (['traceroute', 'ipv6', '<ip6>'], self.do_traceroute, 'Trace route to IPv6 destination'),
                (['exit'], self.do_logout, 'Exit from the EXEC'),
                (['quit'], self.do_logout, 'Exit from the EXEC'),
                (['logout'], self.do_logout, 'Exit from the EXEC'),
            ],
            'svi': common_cfg + [
                (['ip', 'address', '<ip>', '<mask>'], self.do_svi_address, 'Set the IP address of an interface'),
                (['ip', 'address', '<ipprefix>'], self.do_svi_address, 'Set the IP address of an interface'),
                (['no', 'ip', 'address'], lambda a: self.set_svi(address=None), 'Remove the IP address'),
                (['shutdown'], lambda a: self.set_svi(shutdown=None), 'Shutdown the selected interface'),
                (['no', 'shutdown'], lambda a: self.set_svi(shutdown=False), 'Enable the selected interface'),
                (['description', '<line>'], lambda a: self.set_svi(description=a[0]), 'Interface specific description'),
                (['no', 'description'], lambda a: self.set_svi(description=None), 'Remove the description'),
            ],
            'line': common_cfg + [
                (['password', '<pw>'], lambda a: self.set_auth(console_password=a[0]), 'Set a password'),
                (['password', '0', '<pw>'], lambda a: self.set_auth(console_password=a[0]), 'Specifies an UNENCRYPTED password will follow'),
                (['password', '7', '<pw>'], self.do_line_password7, 'Specifies a HIDDEN password will follow'),
                (['no', 'password'], lambda a: self.set_auth(console_password=None), 'Remove the password'),
                (['login'], lambda a: self.set_auth(console_login=True), 'Enable password checking'),
                (['no', 'login'], lambda a: self.set_auth(console_login=None), 'Disable password checking'),
                (['logging', 'synchronous'], lambda a: self.set_auth(logging_sync=True), 'Synchronized message output'),
                (['no', 'logging', 'synchronous'], lambda a: self.set_auth(logging_sync=None), 'Disable synchronized message output'),
            ],
            'config': common_cfg + [
                (['hostname', '<word>'], self.do_hostname, "Set system's network name"),
                (['dot1x', 'system-auth-control'], lambda a: self.do_dot1x_global(True), 'Enable 802.1X on this switch'),
                (['no', 'dot1x', 'system-auth-control'], lambda a: self.do_dot1x_global(False), 'Disable 802.1X on this switch'),
                (['dot1x', 'user', '<word>', 'password', '<pw>'], lambda a: self.do_dot1x_user(a[0], a[1]), 'Add or change a local 802.1X user (FNL: replaces the RADIUS server)'),
                (['dot1x', 'user', '<word>', 'password', '0', '<pw>'], lambda a: self.do_dot1x_user(a[0], a[1]), 'Specifies an UNENCRYPTED password will follow'),
                (['dot1x', 'user', '<word>', 'password', '7', '<pw>'], self.do_dot1x_user7, 'Specifies a HIDDEN password will follow'),
                (['no', 'dot1x', 'user', '<word>'], lambda a: self.do_dot1x_user_del(a[0]), 'Delete a local 802.1X user'),
                (['aaa', 'new-model'], lambda a: self.do_aaa_new_model(True), 'Accepted for compatibility (not needed in FNL)'),
                (['no', 'aaa', 'new-model'], lambda a: self.do_aaa_new_model(False), 'Accepted for compatibility (not needed in FNL)'),
                (['aaa', 'authentication', 'dot1x', 'default', 'group', 'radius'], lambda a: self.do_aaa_dot1x(True), 'Authenticate 802.1X users with the RADIUS servers'),
                (['no', 'aaa', 'authentication', 'dot1x', 'default'], lambda a: self.do_aaa_dot1x(False), 'Go back to the local 802.1X users (dot1x user)'),
                (['radius', 'server', '<word>'], self.do_radius_server, 'Specify a RADIUS server'),
                (['no', 'radius', 'server', '<word>'], self.do_radius_server_del, 'Delete a RADIUS server'),
                (['interface', 'vlan', '<vlan>'], self.do_interface_vlan, 'Catalyst Vlans'),
                (['lldp', 'run'], lambda a: self.set_discovery(lldp=True), 'Enable LLDP'),
                (['no', 'lldp', 'run'], lambda a: self.set_discovery(lldp=None), 'Disable LLDP'),
                (['cdp', 'run'], lambda a: self.set_discovery(cdp=None), 'Enable CDP'),
                (['no', 'cdp', 'run'], lambda a: self.set_discovery(cdp=False), 'Disable CDP'),
                (['no', 'interface', 'vlan', '<vlan>'], self.do_no_interface_vlan, 'Delete a VLAN interface'),
                (['ip', 'default-gateway', '<ip>'], lambda a: self.modify(lambda c: c.__setitem__('default_gateway', a[0])),
                 'Specify default gateway (if not routing IP)'),
                (['no', 'ip', 'default-gateway'], lambda a: self.modify(lambda c: c.pop('default_gateway', None)), 'Remove the default gateway'),
                (['enable', 'secret', '<pw>'], lambda a: self.set_auth(enable_secret=type9_hash(a[0])), 'Assign the privileged level secret'),
                (['enable', 'secret', '0', '<pw>'], lambda a: self.set_auth(enable_secret=type9_hash(a[0])), 'Specifies an UNENCRYPTED secret will follow'),
                (['enable', 'secret', '9', '<pw>'], self.do_enable_secret9, 'Specifies a SCRYPT hashed secret will follow'),
                (['no', 'enable', 'secret'], lambda a: self.set_auth(enable_secret=None), 'Remove the enable secret'),
                (['enable', 'password', '<pw>'], lambda a: self.set_auth(enable_password=a[0]), 'Assign the privileged level password'),
                (['enable', 'password', '7', '<pw>'], self.do_enable_password7, 'Specifies a HIDDEN password will follow'),
                (['no', 'enable', 'password'], lambda a: self.set_auth(enable_password=None), 'Remove the enable password'),
                (['service', 'password-encryption'], lambda a: self.set_auth(encryption=True), 'Encrypt system passwords'),
                (['no', 'service', 'password-encryption'], lambda a: self.set_auth(encryption=None), 'Do not encrypt system passwords'),
                (['line', 'con', '<line0>'], lambda a: self.enter_mode('line'), 'Primary terminal line'),
                (['line', 'console', '<line0>'], lambda a: self.enter_mode('line'), 'Primary terminal line'),
                (['mac', 'address-table', 'aging-time', '<aging>'], lambda a: self.set_mac(aging=int(a[0])), 'Set MAC address table entry maximum age'),
                (['no', 'mac', 'address-table', 'aging-time'], lambda a: self.set_mac(aging=None), 'Reset the aging time to 300 seconds'),
                (['mac', 'address-table', 'static', '<mac>', 'vlan', '<vlan>', 'interface', '<iface>'], self.do_mac_static, 'Configure a static MAC address'),
                (['no', 'mac', 'address-table', 'static', '<mac>', 'vlan', '<vlan>'], self.do_no_mac_static, 'Remove a static MAC address'),
                (['no', 'mac', 'address-table', 'static', '<mac>', 'vlan', '<vlan>', 'interface', '<iface>'], self.do_no_mac_static, 'Remove a static MAC address'),
                (['logging', 'console'], lambda a: self.set_logging(console=None), 'Set console logging parameters'),
                (['no', 'logging', 'console'], lambda a: self.set_logging(console=False), 'Disable console logging'),
                (['logging', 'host', '<ip>'], lambda a: self.logging_host(a[0], True), 'Log to a host address (syslog server)'),
                (['no', 'logging', 'host', '<ip>'], lambda a: self.logging_host(a[0], False), 'Stop logging to the host'),
                (['logging', 'trap', '<loglevel>'], lambda a: self.set_logging(trap=parse_level(a[0])), 'Set syslog server logging level'),
                (['no', 'logging', 'trap'], lambda a: self.set_logging(trap=None), 'Reset the syslog server logging level (informational)'),
                (['logging', 'facility', '<facility>'], lambda a: self.set_logging(facility=a[0].lower()), 'Facility parameter for syslog messages'),
                (['no', 'logging', 'facility'], lambda a: self.set_logging(facility=None), 'Reset the facility (local7)'),
                (['interface', '<iface>'], self.do_interface, 'Select an interface to configure'),
                (['interface', 'range', '<ifaces>'], self.do_interface_range, 'Interface range command'),
                (['vlan', '<vlans>'], self.do_vlan, 'Vlan commands'),
                (['no', 'vlan', '<vlans>'], self.do_no_vlan, 'Delete VLANs'),
                (stp_vlan, lambda a: self.set_stp(a, enabled=None), 'Enable spanning tree'),
                (['no'] + stp_vlan, lambda a: self.set_stp(a, enabled=False), 'Disable spanning tree'),
                (stp_vlan + ['priority', '<bridge-prio>'], lambda a: self.set_stp(a, priority=int(a[1])), 'Set the bridge priority'),
                (stp_vlan + ['root', 'primary'], lambda a: self.set_stp(a, priority=24576), 'Configure this switch as primary root'),
                (stp_vlan + ['root', 'secondary'], lambda a: self.set_stp(a, priority=28672), 'Configure switch as secondary root'),
                (stp_vlan + ['hello-time', '<hello>'], lambda a: self.set_stp(a, hello=int(a[1])), 'Set the hello interval'),
                (stp_vlan + ['forward-time', '<fwd>'], lambda a: self.set_stp(a, forward=int(a[1])), 'Set the forward delay'),
                (stp_vlan + ['max-age', '<maxage>'], lambda a: self.set_stp(a, max_age=int(a[1])), 'Set the max age interval'),
                (['no'] + stp_vlan + ['priority'], lambda a: self.set_stp(a, priority=None), 'Reset the bridge priority'),
                (['no'] + stp_vlan + ['root'], lambda a: self.set_stp(a, priority=None), 'Reset the bridge priority'),
                (['no'] + stp_vlan + ['hello-time'], lambda a: self.set_stp(a, hello=None), 'Reset the hello interval'),
                (['no'] + stp_vlan + ['forward-time'], lambda a: self.set_stp(a, forward=None), 'Reset the forward delay'),
                (['no'] + stp_vlan + ['max-age'], lambda a: self.set_stp(a, max_age=None), 'Reset the max age interval'),
                (['spanning-tree', 'mode', 'stp'], lambda a: self.set_stp_global(mode='stp'), 'IEEE 802.1D spanning tree'),
                (['spanning-tree', 'mode', 'rapid-stp'], lambda a: self.set_stp_global(mode='rapid-stp'), 'IEEE 802.1w rapid spanning tree'),
                (['spanning-tree', 'mode', 'mstp'], lambda a: self.set_stp_global(mode='mstp'), 'IEEE 802.1s multiple spanning tree'),
                (['no', 'spanning-tree', 'mode'], lambda a: self.set_stp_global(mode=None), 'Reset the mode to rapid-stp'),
                (['spanning-tree', 'portfast', 'default'], lambda a: self.set_stp_global(portfast_default=True), 'Enable portfast by default on all access ports'),
                (['no', 'spanning-tree', 'portfast', 'default'], lambda a: self.set_stp_global(portfast_default=None), 'Disable portfast by default'),
                (['spanning-tree', 'portfast', 'bpduguard', 'default'], lambda a: self.set_stp_global(bpduguard_default=True),
                 'Enable bpdu guard by default on all portfast ports'),
                (['no', 'spanning-tree', 'portfast', 'bpduguard', 'default'], lambda a: self.set_stp_global(bpduguard_default=None),
                 'Disable bpdu guard by default'),
                (['spanning-tree', 'mst', 'configuration'], self.do_mst_configuration, 'Enter MST configuration submode'),
                (['spanning-tree', 'mst', '<msti0>', 'priority', '<bridge-prio>'], lambda a: self.set_mst_priority(a[0], int(a[1])), 'Set the bridge priority'),
                (['spanning-tree', 'mst', '<msti0>', 'root', 'primary'], lambda a: self.set_mst_priority(a[0], 24576), 'Configure as primary root'),
                (['spanning-tree', 'mst', '<msti0>', 'root', 'secondary'], lambda a: self.set_mst_priority(a[0], 28672), 'Configure as secondary root'),
                (['no', 'spanning-tree', 'mst', '<msti0>', 'priority'], lambda a: self.set_mst_priority(a[0], None), 'Reset the bridge priority'),
                (['no', 'spanning-tree', 'mst', '<msti0>', 'root'], lambda a: self.set_mst_priority(a[0], None), 'Reset the bridge priority'),
                (['spanning-tree', 'mst', 'hello-time', '<hello>'], lambda a: self.set_stp_global(hello=int(a[0])), 'Set the hello interval'),
                (['spanning-tree', 'mst', 'forward-time', '<fwd>'], lambda a: self.set_stp_global(forward=int(a[0])), 'Set the forward delay'),
                (['spanning-tree', 'mst', 'max-age', '<maxage>'], lambda a: self.set_stp_global(max_age=int(a[0])), 'Set the max age interval'),
            ],
            'radius-server': common_cfg + [
                (['address', 'ipv4', '<ip>'], lambda a: self.set_radius(address=a[0]), 'IPv4 address of the RADIUS server'),
                (['address', 'ipv4', '<ip>', 'auth-port', '<port>'], lambda a: self.set_radius(address=a[0], auth_port=int(a[1])), 'UDP port for RADIUS authentication server (default is 1812)'),
                (['address', 'ipv4', '<ip>', 'auth-port', '<port>', 'acct-port', '<port>'], lambda a: self.set_radius(address=a[0], auth_port=int(a[1]), acct_port=int(a[2])), 'UDP port for RADIUS accounting server (default is 1813)'),
                (['address', 'ipv4', '<ip>', 'acct-port', '<port>'], lambda a: self.set_radius(address=a[0], acct_port=int(a[1])), 'UDP port for RADIUS accounting server (default is 1813)'),
                (['no', 'address'], lambda a: self.set_radius(address=None), 'Remove the address'),
                (['key', '<pw>'], lambda a: self.do_radius_key(a[0]), 'The RADIUS shared secret'),
                (['key', '0', '<pw>'], lambda a: self.do_radius_key(a[0]), 'Specifies an UNENCRYPTED key will follow'),
                (['key', '7', '<pw>'], self.do_radius_key7, 'Specifies a HIDDEN key will follow'),
                (['no', 'key'], lambda a: self.set_radius(key=None), 'Remove the key'),
            ],
            'mst': common_cfg + [
                (['name', '<word>'], lambda a: self.set_mst(name=a[0]), 'Set configuration name'),
                (['no', 'name'], lambda a: self.set_mst(name=None), 'Reset the configuration name'),
                (['revision', '<revision>'], lambda a: self.set_mst(revision=None if int(a[0]) == 0 else int(a[0])), 'Set configuration revision number'),
                (['no', 'revision'], lambda a: self.set_mst(revision=None), 'Reset the revision number'),
                (['instance', '<msti>', 'vlan', '<vlans>'], self.do_mst_instance, 'Map vlans to an MST instance'),
                (['no', 'instance', '<msti>'], self.do_no_mst_instance, 'Unmap all vlans from an MST instance'),
                (['no', 'instance', '<msti>', 'vlan', '<vlans>'], self.do_no_mst_instance, 'Unmap vlans from an MST instance'),
                (['show'], lambda a: print(show_mst_configuration(self.cfg())), 'Display MST configuration'),
                (['show', 'current'], lambda a: print(show_mst_configuration(self.cfg())), 'Display MST configuration currently used'),
            ],
            'vlan': common_cfg + [
                (['name', '<word>'], self.do_vlan_name, 'Ascii name of the VLAN'),
                (['no', 'name'], self.do_vlan_no_name, 'Reset the VLAN name'),
            ],
            'interface': common_cfg + [
                (['switchport', 'mode', 'access'], lambda a: self.set_port(mode='access'), 'Set trunking mode to ACCESS unconditionally'),
                (['switchport', 'mode', 'trunk'], lambda a: self.do_switchport_mode('trunk'), 'Set trunking mode to TRUNK unconditionally'),
                (['switchport', 'mode', 'dot1q-tunnel'], lambda a: self.do_switchport_mode('dot1q-tunnel'), 'Set trunking mode to TUNNEL unconditionally (802.1ad Q-in-Q)'),
                (['switchport', 'access', 'vlan', '<vlan>'], self.do_access_vlan, 'Set VLAN when interface is in access mode'),
                (['switchport', 'trunk', 'allowed', 'vlan', '<vlans>'], self.do_allowed, 'Set allowed VLANs'),
                (['switchport', 'trunk', 'allowed', 'vlan', 'add', '<vlans>'], self.do_allowed_add, 'add VLANs to the current list'),
                (['switchport', 'trunk', 'allowed', 'vlan', 'remove', '<vlans>'], self.do_allowed_remove, 'remove VLANs from the current list'),
                (['switchport', 'trunk', 'allowed', 'vlan', 'all'], lambda a: self.set_port(allowed=None), 'all VLANs'),
                (['switchport', 'trunk', 'allowed', 'vlan', 'none'], lambda a: self.set_port(allowed=[]), 'no VLANs'),
                (['switchport', 'trunk', 'native', 'vlan', '<vlan>'], self.do_native, 'Set native VLAN when interface is in trunking mode'),
                (['no', 'switchport', 'mode'], lambda a: self.set_port(mode=None), 'Reset the mode to access'),
                (['no', 'switchport', 'access', 'vlan'], lambda a: self.set_port(access_vlan=None), 'Reset the access VLAN to 1'),
                (['no', 'switchport', 'trunk', 'allowed', 'vlan'], lambda a: self.set_port(allowed=None), 'Allow all VLANs'),
                (['no', 'switchport', 'trunk', 'native', 'vlan'], lambda a: self.set_port(native=None), 'Reset the native VLAN to 1'),
                (['dot1x', 'port-control', 'auto'], lambda a: self.do_dot1x_port_control('auto'), DOT1X_HELP['auto']),
                (['dot1x', 'port-control', 'force-authorized'], lambda a: self.do_dot1x_port_control('force-authorized'), DOT1X_HELP['force-authorized']),
                (['dot1x', 'port-control', 'force-unauthorized'], lambda a: self.do_dot1x_port_control('force-unauthorized'), DOT1X_HELP['force-unauthorized']),
                (['no', 'dot1x', 'port-control'], lambda a: self.do_dot1x_port_control('force-authorized'), 'Reset to force-authorized (no authentication)'),
                (['dot1x', 'guest-vlan', '<vlan>'], lambda a: self.set_dot1x(guest_vlan=int(a[0])), 'VLAN used before authentication'),
                (['no', 'dot1x', 'guest-vlan'], lambda a: self.set_dot1x(guest_vlan=None), 'Remove the guest VLAN (nothing passes before authentication)'),
                (['dot1x', 'reauthentication'], lambda a: self.set_dot1x(reauth=True), 'Re-authenticate periodically'),
                (['no', 'dot1x', 'reauthentication'], lambda a: self.set_dot1x(reauth=None), 'Do not re-authenticate'),
                (['dot1x', 'timeout', 'reauth-period', '<reauth>'], lambda a: self.set_dot1x(reauth_period=None if int(a[0]) == DOT1X_REAUTH_DEFAULT else int(a[0])), 'Seconds between re-authentications'),
                (['no', 'dot1x', 'timeout', 'reauth-period'], lambda a: self.set_dot1x(reauth_period=None), 'Reset the period to 3600 seconds'),
                (['shutdown'], lambda a: self.set_port(shutdown=True), 'Shutdown the selected interface'),
                (['no', 'shutdown'], lambda a: self.set_port(shutdown=None), 'Enable the selected interface'),
                (['description', '<line>'], self.do_description, 'Interface specific description'),
                (['no', 'description'], lambda a: self.set_port(description=None), 'Remove the description'),
                (['spanning-tree', 'cost', '<cost>'], lambda a: self.set_port(stp_cost=int(a[0])), 'Change the port path cost'),
                (['no', 'spanning-tree', 'cost'], lambda a: self.set_port(stp_cost=None), 'Reset the port path cost'),
                (['spanning-tree', 'port-priority', '<port-prio>'],
                 lambda a: self.set_port(stp_port_priority=None if int(a[0]) == 128 else int(a[0])), 'Change the port priority'),
                (['no', 'spanning-tree', 'port-priority'], lambda a: self.set_port(stp_port_priority=None), 'Reset the port priority'),
                (['spanning-tree', 'portfast'], lambda a: self.set_port(portfast=True), 'Enable an interface to move directly to forwarding on link up'),
                (['spanning-tree', 'portfast', 'disable'], lambda a: self.set_port(portfast=False), 'Disable portfast for this interface'),
                (['no', 'spanning-tree', 'portfast'], lambda a: self.set_port(portfast=None), 'Use the global portfast default'),
                (['spanning-tree', 'bpduguard', 'enable'], lambda a: self.set_port(bpduguard=True), 'Enable BPDU guard for this interface'),
                (['spanning-tree', 'bpduguard', 'disable'], lambda a: self.set_port(bpduguard=False), 'Disable BPDU guard for this interface'),
                (['no', 'spanning-tree', 'bpduguard'], lambda a: self.set_port(bpduguard=None), 'Use the global bpduguard default'),
                (['spanning-tree', 'bpdufilter', 'enable'], lambda a: self.set_port(bpdufilter=True), 'Enable BPDU filtering for this interface'),
                (['spanning-tree', 'bpdufilter', 'disable'], lambda a: self.set_port(bpdufilter=None), 'Disable BPDU filtering for this interface'),
                (['no', 'spanning-tree', 'bpdufilter'], lambda a: self.set_port(bpdufilter=None), 'Disable BPDU filtering for this interface'),
                (['switchport', 'port-security'], lambda a: self.set_psec(enabled=True), 'Security related command'),
                (['no', 'switchport', 'port-security'], lambda a: self.set_psec(enabled=None), 'Disable port security'),
                (['switchport', 'port-security', 'maximum', '<psmax>'], lambda a: self.set_psec(max=None if int(a[0]) == 1 else int(a[0])), 'Max secure addresses'),
                (['no', 'switchport', 'port-security', 'maximum'], lambda a: self.set_psec(max=None), 'Reset the maximum to 1'),
                (['switchport', 'port-security', 'violation', 'protect'], lambda a: self.set_psec(violation='protect'), 'Security violation protect mode'),
                (['switchport', 'port-security', 'violation', 'restrict'], lambda a: self.set_psec(violation='restrict'), 'Security violation restrict mode'),
                (['switchport', 'port-security', 'violation', 'shutdown'], lambda a: self.set_psec(violation=None), 'Security violation shutdown mode'),
                (['no', 'switchport', 'port-security', 'violation'], lambda a: self.set_psec(violation=None), 'Reset the violation mode to shutdown'),
                (['switchport', 'port-security', 'mac-address', 'sticky'], lambda a: self.set_psec(sticky=True), 'Configure dynamic secure addresses as sticky'),
                (['no', 'switchport', 'port-security', 'mac-address', 'sticky'], self.do_no_psec_sticky, 'Disable sticky learning'),
                (['switchport', 'port-security', 'mac-address', '<mac>'], lambda a: self.do_psec_mac(a[0], False), '48 bit mac address'),
                (['switchport', 'port-security', 'mac-address', 'sticky', '<mac>'], lambda a: self.do_psec_mac(a[0], True), '48 bit mac address'),
                (['no', 'switchport', 'port-security', 'mac-address', '<mac>'], lambda a: self.do_no_psec_mac(a[0]), 'Remove a secure address'),
                (['no', 'switchport', 'port-security', 'mac-address', 'sticky', '<mac>'], lambda a: self.do_no_psec_mac(a[0]), 'Remove a secure address'),
                (['channel-group', '<group>', 'mode', 'active'], lambda a: self.do_channel_group(a[0], 'active'), 'Enable LACP unconditionally'),
                (['channel-group', '<group>', 'mode', 'passive'], lambda a: self.do_channel_group(a[0], 'passive'), 'Enable LACP only if a LACP device is detected'),
                (['channel-group', '<group>', 'mode', 'on'], lambda a: self.do_channel_group(a[0], 'on'), 'Enable Etherchannel only'),
                (['channel-group', '<group>', 'mode', 'desirable'], lambda a: self.do_channel_group(a[0], 'desirable'), 'Enable PAgP unconditionally'),
                (['channel-group', '<group>', 'mode', 'auto'], lambda a: self.do_channel_group(a[0], 'auto'), 'Enable PAgP only if a PAgP device is detected'),
                (['no', 'channel-group'], lambda a: self.set_port(channel_group=None), 'Remove the interface from its channel group'),
                (['lldp', 'transmit'], lambda a: self.set_port(lldp_tx=None), 'Enable LLDP transmission on interface'),
                (['no', 'lldp', 'transmit'], lambda a: self.set_port(lldp_tx=False), 'Disable LLDP transmission on interface'),
                (['lldp', 'receive'], lambda a: self.set_port(lldp_rx=None), 'Enable LLDP reception on interface'),
                (['no', 'lldp', 'receive'], lambda a: self.set_port(lldp_rx=False), 'Disable LLDP reception on interface'),
                (['cdp', 'enable'], lambda a: self.set_port(cdp=None), 'Enable CDP on interface'),
                (['no', 'cdp', 'enable'], lambda a: self.set_port(cdp=False), 'Disable CDP on interface'),
                (['spanning-tree', 'guard', 'root'], lambda a: self.set_port(guard_root=True), 'Set guard mode to root guard on interface'),
                (['spanning-tree', 'guard', 'none'], lambda a: self.set_port(guard_root=None), 'Set guard mode to none'),
                (['no', 'spanning-tree', 'guard'], lambda a: self.set_port(guard_root=None), 'Set guard mode to none'),
            ],
        }
        for plugin in PLUGINS:  # L3スイッチのコマンド（l3.py）を足す。L2スイッチのイメージにはプラグインが無い
            for mode, entries in plugin.grammar(self).items():
                grammar[mode] = grammar.get(mode, []) + entries
        return grammar

    def parse(self, tokens):
        """今のモードで解釈する。interface/vlanモードで通らなければ、Ciscoと同じく設定モードの
        コマンド（別のinterfaceへの移動等）として解釈し直す。(モード, Node, 引数)"""
        try:
            node, args = walk(self.trees[self.mode], tokens)
            return self.mode, node, args
        except ParseError:
            if self.mode not in SUB_MODES:
                raise
            try:
                node, args = walk(self.trees['config'], tokens)
                return 'config', node, args
            except ParseError:
                pass
            raise

    # ---- ? ヘルプ ----
    def help(self, line):
        tokens = tokenize(line)
        partial = bool(tokens) and not line.endswith(' ')
        prefix = tokens[:-1] if partial else tokens
        try:
            _, node, _ = self.parse(prefix)
        except ParseError as e:
            print(e)
            return
        rows = []
        for key, child in node.children.items():
            if key == '<line>' and node.func is None and not partial:
                rows.append(ARG_HELP[key])
                continue
            if partial:
                tok = tokens[-1]
                if key.startswith('<'):
                    if not ARG_CHECK[key](tok):
                        continue
                elif not key.startswith(tok.lower()):
                    continue
            if key.startswith('<'):
                rows.append(ARG_HELP[key])
            else:
                rows.append((key, child.help if child.func and not child.children else KEYWORD_HELP.get(key, child.help)))
        if partial:
            # 「conf?」のように語の途中で?を打った時は、一致するキーワード名だけを並べる（Ciscoと同じ）
            names = [label for label, _ in rows]
            print('  '.join(names) if names else '% Unrecognized command')
            return
        if node.func is not None and node is not self.trees[self.mode]:
            rows.append(('<cr>', ''))
        if not rows:
            print('% Unrecognized command')
        width = max([18] + [len(label) + 2 for label, _ in rows])  # 名前が長いコマンド（force-unauthorized など）でも、説明とくっつかない
        for label, desc in sorted(rows, key=lambda r: (r[0].startswith('<') and r[0] != '<cr>', r[0] == '<cr>', r[0])):
            print(f'  {label:<{width}}{desc}')

    # ---- Tab補完 ----
    def complete(self, text, state):
        import readline
        if state == 0:
            line = readline.get_line_buffer()[: readline.get_begidx()]
            self._matches = []
            try:
                _, node, _ = self.parse(tokenize(line))
            except ParseError:
                return None
            opts = [k for k in node.children if not k.startswith('<') and k.startswith(text.lower())]
            # インターフェース名も補完する（int e<Tab> → eth、eth<Tab> → eth1 eth2 ...）
            if '<iface>' in node.children or '<ifaces>' in node.children:
                ports = all_ports(self.cfg())
                opts += [p for p in ports if p.startswith(text.lower())]
            # 一意に決まる時だけ補完し、空白を足す（Ciscoと同じく、曖昧なら2回目のTabで候補一覧）
            self._matches = sorted(set(opts))
        if state < len(self._matches):
            m = self._matches[state]
            return m + ' ' if len(self._matches) == 1 else m
        return None

    # ---- 設定の操作 ----
    def cfg(self):
        return load(RUNNING)

    def modify(self, fn):
        cfg = self.cfg()
        fn(cfg)
        save(RUNNING, cfg)

    def set_port(self, **changes):
        if changes.get('shutdown'):
            # err-disabledのポートは shutdown で戻す（Ciscoと同じ）。shutdown → no shutdown を続けて打つと
            # エージェントがshutdownの状態を見る前に戻るので、ここで解除して、エージェントに知らせる
            errdisabled = load_errdisabled()
            cleared = [n for n in self.ifaces if n in errdisabled]
            if cleared:
                for n in cleared:
                    errdisabled.pop(n)
                save_errdisabled(errdisabled)
                with open(RECOVERING, 'a') as f:
                    f.write(''.join(f'{n}\n' for n in cleared))

        def fn(cfg):
            for name in self.ifaces:
                p = port_cfg(cfg, name)
                for k, v in changes.items():
                    if v is None:
                        p.pop(k, None)
                    else:
                        p[k] = v
                if not p:
                    cfg['interfaces'].pop(name, None)
        self.modify(fn)

    # ---- SVI・パスワード・ping（2026-10-14〜） ----
    def enter_mode(self, mode):
        self.mode = mode

    def do_interface_vlan(self, a):
        vid = int(a[0])
        self.svi = vid
        self.modify(lambda cfg: cfg.setdefault('svi', {}).setdefault(str(vid), {}))
        self.mode = 'svi'

    def do_no_interface_vlan(self, a):
        def fn(cfg):
            cfg.get('svi', {}).pop(str(int(a[0])), None)
            if not cfg.get('svi'):
                cfg.pop('svi', None)
        self.modify(fn)

    def set_svi(self, **changes):
        def fn(cfg):
            merge_changes(cfg.setdefault('svi', {}).setdefault(str(self.svi), {}), changes)
        self.modify(fn)

    def do_svi_address(self, a):
        cidr = addr_args_to_cidr(a)
        if cidr is None:
            print("% Invalid input detected at '^' marker.")
            return
        ip, prefix = cidr.split('/')
        if int(prefix) > 30:
            print('% Bad mask /' + prefix + ' for address ' + ip)
            return
        self.set_svi(address=cidr)

    def set_auth(self, **changes):
        def fn(cfg):
            au = cfg.setdefault('auth', {})
            merge_changes(au, changes)
            if not au:
                cfg.pop('auth')
        self.modify(fn)

    def do_enable_secret9(self, a):
        if not re.fullmatch(r'\$9\$[./0-9A-Za-z]{14}\$[./0-9A-Za-z]{43}', a[0]):
            print('% Invalid encrypted secret')
            return
        self.set_auth(enable_secret=a[0])

    def do_enable_password7(self, a):
        plain = type7_decode(a[0])
        if plain is None:
            print('% Invalid encrypted password')
            return
        self.set_auth(enable_password=plain)

    def do_line_password7(self, a):
        plain = type7_decode(a[0])
        if plain is None:
            print('% Invalid encrypted password')
            return
        self.set_auth(console_password=plain)

    def check_password(self, prompt, ok, fail_message):
        """Ciscoと同じく3回まで聞く"""
        import getpass
        for _ in range(3):
            try:
                if ok(getpass.getpass(prompt)):
                    return True
            except (EOFError, KeyboardInterrupt):
                print()
                return False
        print(fail_message)
        return False

    def do_enable(self, a):
        au = auth_view(self.cfg())
        if au['enable_secret']:
            ok = lambda pw: type9_check(pw, au['enable_secret'])  # noqa: E731
        elif au['enable_password']:
            ok = lambda pw: pw == au['enable_password']  # noqa: E731
        else:
            self.mode = 'exec'
            return
        if self.check_password('Password: ', ok, '% Bad secrets'):
            self.mode = 'exec'

    def do_disable(self, a):
        self.mode = 'user'

    def login(self):
        """line con 0 の login と password があれば、最初にパスワードを聞く。enable secret/passwordがあれば
        ユーザーモード（>）から始める（無ければ特権モードから。演習で毎回enableを打たなくて済むように）"""
        au = auth_view(self.cfg())
        if au['console_login']:
            if not au['console_password']:
                # 入れなくなると復旧できない（設定はホスト側に残る）ので、パスワード未設定の間は通す
                print('% Password required, but none set (login skipped)')
            else:
                print('\nUser Access Verification\n')
                if not self.check_password('Password: ', lambda pw: pw == au['console_password'], '% Bad passwords'):
                    time.sleep(1)
                    raise EOFError
        self.mode = 'user' if au['enable_secret'] or au['enable_password'] else 'exec'

    def do_ping(self, a, size=100):
        """Ciscoと同じ見た目のping（1回ずつbusyboxのpingを打つ）。管理ネットワーク（eth0）宛ては通さない"""
        target = a[0]
        count = int(a[1]) if len(a) > 1 else 5
        print('Type escape sequence to abort.')
        print(f'Sending {count}, {size}-byte ICMP Echos to {target}, timeout is 2 seconds:')
        v6 = ':' in target
        route = sh('ip', '-j', *(['-6'] if v6 else []), 'route', 'get', target)
        try:
            dev = (json.loads(route.stdout or '[]') or [{}])[0].get('dev')
        except ValueError:
            dev = None
        times = []
        sent = 0
        try:
            for i in range(count):
                if dev is None or dev == 'eth0':
                    ok = False
                    time.sleep(0.2)
                else:
                    r = sh('ping', *(['-6'] if v6 else []), '-c', '1', '-W', '2', '-s', str(max(size - (48 if v6 else 28), 8)), target)
                    m = re.search(r'time=([\d.]+) ms', r.stdout)
                    ok = r.returncode == 0 and m is not None
                    if ok:
                        times.append(float(m.group(1)))
                sys.stdout.write('!' if ok else '.')
                if (i + 1) % 70 == 0:
                    sys.stdout.write('\n')
                sys.stdout.flush()
                sent = i + 1
        except KeyboardInterrupt:  # Ctrl+C：途中までの結果を出して終わる（swcli自体は落とさない）
            pass
        print()
        count = max(sent, len(times))
        if count == 0:
            return
        line = f'Success rate is {len(times) * 100 // count} percent ({len(times)}/{count})'
        if times:
            ms = [max(1, round(t)) for t in times]
            line += f', round-trip min/avg/max = {min(ms)}/{round(sum(ms) / len(ms))}/{max(ms)} ms'
        print(line)

    def do_traceroute(self, a):
        """Ciscoの見た目の traceroute（busyboxの traceroute を流す）。管理ネットワーク（eth0）宛ては通さない"""
        target = a[-1]
        v6 = ':' in target
        route = sh('ip', '-j', *(['-6'] if v6 else []), 'route', 'get', target)
        try:
            dev = (json.loads(route.stdout or '[]') or [{}])[0].get('dev')
        except ValueError:
            dev = None
        print('Type escape sequence to abort.')
        print(f'Tracing the route to {target}')
        print()
        if dev is None or dev == 'eth0':
            print('% Network is unreachable')
            return
        proc = subprocess.Popen(['traceroute', *(['-6'] if v6 else []), '-n', '-q', '3', '-w', '2', '-m', '30', target],
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        try:
            for line in proc.stdout:
                m = re.match(r'\s*(\d+)\s+(.*)', line)
                if not m:
                    continue
                parts, out, shown = m.group(2).split(), [], None
                i = 0
                while i < len(parts):
                    tok = parts[i]
                    if tok == '*':
                        out.append('*')
                    elif tok == 'ms':
                        pass
                    elif re.fullmatch(r'[\d.]+', tok) and i + 1 < len(parts) and parts[i + 1] == 'ms':
                        out.append(f'{max(1, round(float(tok)))} msec')
                    elif ':' in tok or re.fullmatch(r'\d+\.\d+\.\d+\.\d+', tok):
                        if tok != shown:
                            out.append(tok.upper() if ':' in tok else tok)
                            shown = tok
                    elif tok.startswith('!'):
                        out.append(tok)
                    i += 1
                print(f'{int(m.group(1)):>3} ' + ' '.join(out))
                sys.stdout.flush()
        except KeyboardInterrupt:
            proc.kill()
        finally:
            proc.stdout.close()
            proc.wait()

    def mac_show_entries(self):
        """show mac address-table [dynamic|static] [address M | interface X | vlan N] / count / aging-time"""
        entries = []
        for base in (['show', 'mac', 'address-table'], ['show', 'mac-address-table']):
            for kind in (None, 'dynamic', 'static'):
                head = base + ([kind] if kind else [])
                k = kind.upper() if kind else None
                entries += [
                    (head, lambda a, k=k: print(show_mac(self.cfg(), kind=k)), 'MAC forwarding table'),
                    (head + ['address', '<mac>'], lambda a, k=k: print(show_mac(self.cfg(), kind=k, address=parse_mac(a[0]))), 'address'),
                    (head + ['interface', '<iface>'], lambda a, k=k: print(show_mac(self.cfg(), kind=k, iface=norm_iface(a[0]))), 'interface'),
                    (head + ['vlan', '<vlan>'], lambda a, k=k: print(show_mac(self.cfg(), kind=k, vlan=int(a[0]))), 'VLAN'),
                ]
            entries += [
                (base + ['count'], lambda a: print(show_mac(self.cfg(), count=True)), 'Count of MAC addresses'),
                (base + ['aging-time'], lambda a: print(f'Global Aging Time: {mac_view(self.cfg())["aging"]:>4}'), 'aging time'),
            ]
        return entries

    def do_clear_counters(self, a):
        names = [norm_iface(a[0])] if a else all_ports(self.cfg())
        clear_counters(names)
        log_event('%CLEAR-5-COUNTERS: Clear counter on ' + (f'interface {disp(names[0])}' if a else 'all interfaces') + ' by console')

    def do_clear_logging(self, a):
        for path in (LOG_FILE, LOG_OLD):
            try:
                os.remove(path)
            except OSError:
                pass

    def set_mac(self, **changes):
        def fn(cfg):
            m = cfg.setdefault('mac', {})
            merge_changes(m, changes, lambda k, v: v is None or (k == 'aging' and v == MAC_AGING_DEFAULT))
            if not m:
                cfg.pop('mac')
        self.modify(fn)

    def do_mac_static(self, a):
        mac, vlan, iface = parse_mac(a[0]), int(a[1]), norm_iface(a[2])
        static = [e for e in mac_view(self.cfg())['static'] if not (e['mac'] == mac and e['vlan'] == vlan)]
        self.set_mac(static=static + [{'mac': mac, 'vlan': vlan, 'iface': iface}])

    def do_no_mac_static(self, a):
        mac, vlan = parse_mac(a[0]), int(a[1])
        static = [e for e in mac_view(self.cfg())['static'] if not (e['mac'] == mac and e['vlan'] == vlan)]
        self.set_mac(static=static or None)

    # ---- 802.1X ----
    def do_switchport_mode(self, mode):
        """trunk・dot1q-tunnel に変える。802.1X（port-control auto）のポートは、access のままでなければならない"""
        cfg = self.cfg()
        for name in self.ifaces:
            if dot1x_port_view(cfg, name)['control'] == 'auto':
                print(f'Command rejected: {disp(name)} uses 802.1X (dot1x port-control auto). Remove it first with "no dot1x port-control".')
                return
        self.set_port(mode=mode)

    def do_show_dot1x_ca(self):
        cfg = self.cfg()
        if not ensure_dot1x_pki(cfg['hostname']):
            print('% Could not create the 802.1X certificates (openssl failed).')
            return
        with open(dot1x_pki_files()['ca.pem']) as f:
            print(f.read().rstrip())

    def do_dot1x_client_cert(self, name):
        if not DOT1X_USER_RE.match(name):
            print('% Invalid name. Use 1-32 letters, digits, ".", "_", "@" or "-".')
            return
        print('% Creating a client certificate (this takes a few seconds)...')
        res = issue_dot1x_client_cert(name, self.cfg()['hostname'])
        if not res:
            print('% Could not create the certificate (openssl failed).')
            return
        crt, key = res
        print(f'Client certificate for "{name}", signed by this switch\'s 802.1X CA.')
        print('Save each part on the PC (e.g. /etc/client.pem, /etc/client.key, /etc/ca.pem) and use them with EAP-TLS.')
        print('The CA certificate is shown by "show dot1x ca".')
        print(f'\n--- client.pem ---\n{crt.rstrip()}\n\n--- client.key (keep it secret) ---\n{key.rstrip()}')

    def do_dot1x_global(self, on):
        def fn(cfg):
            d = cfg.setdefault('dot1x', {})
            if on:
                d['enabled'] = True
            else:
                d.pop('enabled', None)
            if not d:
                cfg.pop('dot1x')
        self.modify(fn)

    def set_dot1x(self, **changes):
        def fn(cfg):
            for name in self.ifaces:
                d = port_cfg(cfg, name).setdefault('dot1x', {})
                merge_changes(d, changes)
                if not d:
                    port_cfg(cfg, name).pop('dot1x')
                if not port_cfg(cfg, name):
                    cfg['interfaces'].pop(name, None)
        self.modify(fn)

    def do_dot1x_port_control(self, control):
        cfg = self.cfg()
        if control == 'auto':
            for name in self.ifaces:
                if not name.startswith('eth') or port_view(cfg, name)['mode'] != 'access':
                    print(f'Command rejected: {disp(name)} is not an access port. (use switchport mode access)')
                    return
                if member_of(cfg, name):
                    print(f'Command rejected: {disp(name)} is a member of a port-channel.')
                    return
                if port_view(cfg, name)['psec']['enabled']:
                    print(f'Command rejected: {disp(name)} has port-security enabled. 802.1X and port-security cannot be used together.')
                    return
        self.set_dot1x(control=None if control == 'force-authorized' else control)
        if control == 'auto' and not dot1x_view(cfg)['enabled']:
            print(DOT1X_GLOBAL_WARNING)

    def do_dot1x_user(self, name, password):
        if not DOT1X_USER_RE.match(name):
            print('% Invalid user name. Use 1-32 letters, digits, ".", "_", "@" or "-".')
            return
        if not DOT1X_PASSWORD_RE.match(password):
            print('% Invalid password. Use 1-64 printable characters without spaces, quotes or backslashes.')
            return
        self.modify(lambda cfg: cfg.setdefault('dot1x', {}).setdefault('users', {}).__setitem__(name, password))

    def do_dot1x_user7(self, a):
        plain = type7_decode(a[1])
        if plain is None:
            print('% Invalid type 7 password.')
            return
        self.do_dot1x_user(a[0], plain)

    # ---- RADIUS（aaa・radius server） ----
    def do_aaa_new_model(self, on):
        # 受け付けるだけ（実機の設定をそのまま貼れるように）。保存も表示もしない。aaa authentication は、これが無くても使える
        if on:
            return
        # 古い設定（new_model を持つ）が残っていても、動きには関係しない。消すだけ
        def fn(cfg):
            a = cfg.get('aaa', {})
            a.pop('new_model', None)
            if not a:
                cfg.pop('aaa', None)
        self.modify(fn)

    def do_aaa_dot1x(self, on):
        def fn(cfg):
            a = cfg.setdefault('aaa', {})
            if on:
                a['dot1x_radius'] = True
            else:
                a.pop('dot1x_radius', None)
            if not a:
                cfg.pop('aaa')
        self.modify(fn)
        if on and not dot1x_radius_list(self.cfg()):
            print('% No complete RADIUS server yet. Configure one with "radius server NAME" (address ipv4 … / key …).')

    def do_radius_server(self, a):
        name = a[0]
        if not DOT1X_USER_RE.match(name):
            print('% Invalid name. Use 1-32 letters, digits, ".", "_", "@" or "-".')
            return
        self.radius_name = name
        self.modify(lambda cfg: cfg.setdefault('radius_servers', {}).setdefault(name, {}))
        self.mode = 'radius-server'

    def do_radius_server_del(self, a):
        def fn(cfg):
            if a[0] not in cfg.get('radius_servers', {}):
                print(f'% RADIUS server {a[0]} does not exist.')
                return
            cfg['radius_servers'].pop(a[0])
            if not cfg['radius_servers']:
                cfg.pop('radius_servers')
        self.modify(fn)

    def set_radius(self, **changes):
        def fn(cfg):
            sv = cfg.setdefault('radius_servers', {}).setdefault(self.radius_name, {})
            for k, v in changes.items():
                if v is None or (k == 'auth_port' and v == RADIUS_AUTH_PORT) or (k == 'acct_port' and v == RADIUS_ACCT_PORT):
                    sv.pop(k, None)
                else:
                    sv[k] = v
            if 'address' in changes and changes['address'] is not None:   # address ipv4 を打ち直したら、書かなかったポートは既定に戻す（Ciscoと同じ）
                for k, default in (('auth_port', RADIUS_AUTH_PORT), ('acct_port', RADIUS_ACCT_PORT)):
                    if k not in changes:
                        sv.pop(k, None)
        self.modify(fn)

    def do_radius_key(self, key):
        if not DOT1X_PASSWORD_RE.match(key):
            print('% Invalid key. Use 1-64 printable characters without spaces, quotes or backslashes.')
            return
        self.set_radius(key=key)

    def do_radius_key7(self, a):
        plain = type7_decode(a[0])
        if plain is None:
            print('% Invalid type 7 key.')
            return
        self.do_radius_key(plain)

    def do_dot1x_user_del(self, name):
        def fn(cfg):
            d = cfg.get('dot1x', {})
            if name not in d.get('users', {}):
                print(f'% User {name} does not exist.')
                return
            d['users'].pop(name)
            if not d['users']:
                d.pop('users')
            if not d:
                cfg.pop('dot1x')
        self.modify(fn)

    # ---- ポートセキュリティ ----
    def psec_check(self):
        cfg = self.cfg()
        for name in self.ifaces:
            if not name.startswith('eth') or port_view(cfg, name)['mode'] != 'access':
                print(f'Command rejected: {disp(name)} is not an access port. (use switchport mode access)')
                return False
            if dot1x_port_view(cfg, name)['control'] == 'auto':
                print(f'Command rejected: {disp(name)} uses 802.1X (dot1x port-control auto). 802.1X and port-security cannot be used together.')
                return False
        return True

    def set_psec(self, **changes):
        if changes.get('enabled') and not self.psec_check():
            return

        def fn(cfg):
            for name in self.ifaces:
                ps = port_cfg(cfg, name).setdefault('psec', {})
                merge_changes(ps, changes)
                if not ps:
                    port_cfg(cfg, name).pop('psec')
        self.modify(fn)

    def do_psec_mac(self, mac_text, sticky):
        mac = parse_mac(mac_text)

        def fn(cfg):
            for name in self.ifaces:
                ps = port_cfg(cfg, name).setdefault('psec', {})
                lst = [m for m in ps.get('macs', []) if parse_mac(m['mac']) != mac]
                if len(lst) >= psec_view(ps)['max']:
                    print(f'Total secure mac-addresses on interface {name} has reached maximum limit.')
                    if not ps:
                        port_cfg(cfg, name).pop('psec')
                    continue
                ps['macs'] = lst + [{'mac': mac, 'sticky': True} if sticky else {'mac': mac}]
        self.modify(fn)

    def do_no_psec_mac(self, mac_text):
        mac = parse_mac(mac_text)

        def fn(cfg):
            for name in self.ifaces:
                ps = port_cfg(cfg, name).get('psec', {})
                ps['macs'] = [m for m in ps.get('macs', []) if parse_mac(m['mac']) != mac]
                if not ps['macs']:
                    ps.pop('macs')
                if not ps:
                    port_cfg(cfg, name).pop('psec', None)
        self.modify(fn)

    def do_no_psec_sticky(self, a):
        """stickyをやめると、stickyで覚えたMACは消える（Ciscoでは動的な安全なMACになるが、ここでは消す）"""
        def fn(cfg):
            for name in self.ifaces:
                ps = port_cfg(cfg, name).get('psec', {})
                ps.pop('sticky', None)
                ps['macs'] = [m for m in ps.get('macs', []) if not m.get('sticky')]
                if not ps['macs']:
                    ps.pop('macs')
                if not ps:
                    port_cfg(cfg, name).pop('psec', None)
        self.modify(fn)

    def do_clear_psec(self, kinds, iface=None):
        cfg = self.cfg()
        targets = [iface] if iface else psec_ports(cfg)
        if 'dynamic' in kinds:
            state = psec_state()
            for n in targets:
                if n in state:
                    state[n]['dynamic'] = []
            save(PSEC_STATE, state)
        if 'sticky' in kinds or 'configured' in kinds:
            def fn(cfg):
                for n in targets:
                    ps = cfg['interfaces'].get(n, {}).get('psec')
                    if not ps:
                        continue
                    ps['macs'] = [m for m in ps.get('macs', []) if not (('sticky' in kinds and m.get('sticky')) or
                                                                         ('configured' in kinds and not m.get('sticky')))]
                    if not ps['macs']:
                        ps.pop('macs')
            self.modify(fn)

    def do_channel_group(self, group, mode):
        if mode in ('desirable', 'auto'):
            print('% PAgP (desirable/auto) is Cisco proprietary and not supported. Use LACP (active/passive) or on.')
            return
        if any(not n.startswith('eth') for n in self.ifaces):
            print('% channel-group can only be configured on physical interfaces (ethN)')
            return
        n = int(group)
        cfg = self.cfg()
        g = channel_groups(cfg).get(n)
        if g and any(m not in self.ifaces for m in g['members']) and (g['mode'] == 'on') != (mode == 'on'):
            print(f'Command rejected (Port-channel{n}, {self.ifaces[0]}): Invalid etherchnl mode')
            return

        def fn(cfg):
            po = cfg['interfaces'].setdefault(f'po{n}', {})
            if not po:
                # Ciscoと同じく、最初のメンバーのVLAN設定を引き継いでport-channelを作る
                src = cfg['interfaces'].get(self.ifaces[0], {})
                po.update({k: src[k] for k in ('mode', 'access_vlan', 'allowed', 'native') if k in src})
                if not po:
                    po['mode'] = 'access'
            for name in self.ifaces:
                port_cfg(cfg, name)['channel_group'] = {'id': n, 'mode': mode}
        if not g:
            print(f'Creating a port-channel interface Port-channel {n}')
        self.modify(fn)

    def set_discovery(self, **changes):
        def fn(cfg):
            d = cfg.setdefault('discovery', {})
            merge_changes(d, changes)
            if not d:
                cfg.pop('discovery')
        self.modify(fn)

    def logging_host(self, ip, add):
        def fn(cfg):
            lg = cfg.setdefault('logging', {})
            hosts = [h for h in lg.get('hosts', []) if h != ip]
            if add:
                hosts.append(ip)
            if hosts:
                lg['hosts'] = hosts
            else:
                lg.pop('hosts', None)
            if not lg:
                cfg.pop('logging')
        self.modify(fn)

    def set_logging(self, **changes):
        def fn(cfg):
            lg = cfg.setdefault('logging', {})
            merge_changes(lg, changes)
            if not lg:
                cfg.pop('logging')
        self.modify(fn)

    def show_startup(self, a):
        if not os.path.exists(STARTUP):
            print('startup-config is not present')
        else:
            print(show_running(load(STARTUP)))

    def do_conf(self, a):
        print('Enter configuration commands, one per line.  End with CNTL/Z.')
        self.mode = 'config'

    def do_write(self, a):
        print('Building configuration...')
        save(STARTUP, self.cfg())
        print('[OK]')

    def do_logout(self, a):
        raise EOFError

    def do_end(self, a):
        self.mode = 'exec'

    def do_exit(self, a):
        self.mode = 'config' if self.mode in SUB_MODES else 'exec'

    def do_do(self, a):
        saved = self.mode
        self.mode = 'exec'
        try:
            self.execute(a[0])
        finally:
            if self.mode == 'exec':
                self.mode = saved

    def do_hostname(self, a):
        self.modify(lambda cfg: cfg.__setitem__('hostname', a[0]))

    def do_interface(self, a):
        self.ifaces = [norm_iface(a[0])]
        self.mode = 'interface'

    def do_interface_range(self, a):
        self.ifaces = norm_iface_range(a[0])
        self.mode = 'interface'

    def do_vlan(self, a):
        vlans = parse_vlan_list(a[0])
        self.modify(lambda cfg: [cfg['vlans'].setdefault(str(v), 'default' if v == 1 else f'VLAN{v:04d}') for v in vlans])
        self.vlan = vlans
        self.mode = 'vlan'

    def do_no_vlan(self, a):
        vlans = parse_vlan_list(a[0])
        if 1 in vlans:
            print('% Default VLAN 1 may not be deleted.')
            return
        self.modify(lambda cfg: [cfg['vlans'].pop(str(v), None) for v in vlans])

    def do_vlan_name(self, a):
        self.modify(lambda cfg: [cfg['vlans'].__setitem__(str(v), a[0]) for v in self.vlan])

    def do_vlan_no_name(self, a):
        self.modify(lambda cfg: [cfg['vlans'].__setitem__(str(v), 'default' if v == 1 else f'VLAN{v:04d}') for v in self.vlan])

    def do_access_vlan(self, a):
        v = int(a[0])
        if str(v) not in self.cfg()['vlans']:
            print(f'% Access VLAN does not exist. Creating vlan {v}')
        self.set_port(access_vlan=None if v == 1 else v)
        self.modify(lambda cfg: cfg['vlans'].setdefault(str(v), f'VLAN{v:04d}'))

    def current_allowed(self, cfg, name):
        allowed = port_view(cfg, name)['allowed']
        return set(ALL_VLANS) if allowed == 'all' else set(allowed)

    def do_allowed(self, a):
        self.set_port(allowed=parse_vlan_list(a[0]))

    def do_allowed_add(self, a):
        add = set(parse_vlan_list(a[0]))

        def fn(cfg):
            for name in self.ifaces:
                v = sorted(self.current_allowed(cfg, name) | add)
                port_cfg(cfg, name)['allowed'] = v
                if v == ALL_VLANS:
                    port_cfg(cfg, name).pop('allowed')
        self.modify(fn)

    def do_allowed_remove(self, a):
        rem = set(parse_vlan_list(a[0]))
        self.modify(lambda cfg: [port_cfg(cfg, n).__setitem__('allowed', sorted(self.current_allowed(cfg, n) - rem)) for n in self.ifaces])

    def do_native(self, a):
        v = int(a[0])
        self.set_port(native=None if v == 1 else v)

    def set_stp(self, a, **changes):
        """spanning-tree vlan <list> ...。stp/rapid-stpは全VLANで1つのツリーなので、指定したVLANに関わらず全VLANに効く"""
        if parse_vlan_list(a[0]) != ALL_VLANS:
            print('% Note: stp/rapid-stp run a single spanning tree for all VLANs (PVST is not supported).')
            print('%       The setting is applied to all VLANs. Use "spanning-tree mode mstp" for per-VLAN trees.')
        self.set_stp_global(**changes)

    def set_stp_global(self, **changes):
        def fn(cfg):
            st = cfg.setdefault('stp', {})
            for k, v in changes.items():
                if v is None or v == STP_DEFAULTS[k]:
                    st.pop(k, None)
                else:
                    st[k] = v
            if not st:
                cfg.pop('stp')
        self.modify(fn)

    def set_mst(self, **changes):
        def fn(cfg):
            m = cfg.setdefault('mst', {})
            for k, v in changes.items():
                if v is None:
                    m.pop(k, None)
                else:
                    m[k] = v
            if not m:
                cfg.pop('mst')
        self.modify(fn)

    def set_mst_priority(self, msti, prio):
        if int(msti) == 0:  # MST0＝CIST。stp/rapid-stpのブリッジ優先度と同じ設定
            self.set_stp_global(priority=prio)
            return

        def fn(cfg):
            m = cfg.setdefault('mst', {})
            pr = m.setdefault('priority', {})
            if prio is None or prio == 32768:
                pr.pop(str(int(msti)), None)
            else:
                pr[str(int(msti))] = prio
            if not pr:
                m.pop('priority')
            if not m:
                cfg.pop('mst')
        self.modify(fn)

    def do_mst_configuration(self, a):
        self.mode = 'mst'

    def do_mst_instance(self, a):
        msti, vlans = str(int(a[0])), parse_vlan_list(a[1])

        def fn(cfg):
            inst = cfg.setdefault('mst', {}).setdefault('instances', {})
            for k in list(inst):  # 1つのVLANは1つのインスタンスにしか入らない（Ciscoと同じく前の割り当てから移す）
                inst[k] = [v for v in inst[k] if v not in vlans]
                if not inst[k]:
                    inst.pop(k)
            inst[msti] = sorted(set(inst.get(msti, [])) | set(vlans))
        self.modify(fn)

    def do_no_mst_instance(self, a):
        msti = str(int(a[0]))
        vlans = set(parse_vlan_list(a[1])) if len(a) > 1 else None

        def fn(cfg):
            m = cfg.setdefault('mst', {})
            inst = m.setdefault('instances', {})
            if msti in inst:
                inst[msti] = [] if vlans is None else [v for v in inst[msti] if v not in vlans]
                if not inst[msti]:
                    inst.pop(msti)
            if not inst:
                m.pop('instances')
            if not m:
                cfg.pop('mst')
        self.modify(fn)

    def do_description(self, a):
        self.set_port(description=a[0])

    # ---- 実行ループ ----
    def prompt(self):
        host = self.cfg()['hostname']
        return {'exec': f'{host}#', 'config': f'{host}(config)#', 'interface': f'{host}(config-if)#',
                'vlan': f'{host}(config-vlan)#', 'mst': f'{host}(config-mst)#', 'svi': f'{host}(config-if)#',
                'line': f'{host}(config-line)#', 'router': f'{host}(config-router)#', 'route-map': f'{host}(config-route-map)#', 'acl-std': f'{host}(config-std-nacl)#', 'acl-ext': f'{host}(config-ext-nacl)#', 'acl6': f'{host}(config-ipv6-acl)#', 'dhcp6': f'{host}(config-dhcpv6)#', 'radius-server': f'{host}(config-radius-server)#', 'dhcp': f'{host}(dhcp-config)#', 'isakmp': f'{host}(config-isakmp)#', 'transform': f'{host}(cfg-crypto-trans)#', 'cmap': f'{host}(config-crypto-map)#', 'ipprofile': f'{host}(ipsec-profile)#', 'tunnel': f'{host}(config-if)#', 'ikev2-proposal': f'{host}(config-ikev2-proposal)#', 'ikev2-policy': f'{host}(config-ikev2-policy)#',
                'ikev2-keyring': f'{host}(config-ikev2-keyring)#', 'ikev2-peer': f'{host}(config-ikev2-keyring-peer)#', 'ikev2-profile': f'{host}(config-ikev2-profile)#',
                'isakmp-peer': f'{host}(config-isakmp-peer)#', 'pki-trustpoint': f'{host}(ca-trustpoint)#', 'pki-server': f'{host}(cs-server)#', 'user': f'{host}>'}[self.mode]

    def execute(self, line):
        # Ciscoと同じく「show ... | include 正規表現」等で出力を絞る（include / exclude / begin / section）
        m = re.match(r'(.*?)\s+\|\s*(\S+)\s*(.*)$', line)
        # 出力を絞れるのはshow/ping等だけ。`description uplink | core`のような設定の文字は分けない
        if m and not any(len(w) >= 2 and k.startswith(w) for w in m.group(1).split()[:1] for k in ('show', 'ping', 'traceroute', 'do', 'more')):
            m = None
        if m:
            kind = next((k for k in ('include', 'exclude', 'begin', 'section') if k.startswith(m.group(2).lower())), None)
            if kind is None or not m.group(3):
                print('% Invalid input detected at \'^\' marker. (use | include / exclude / begin / section)')
                return
            try:
                pattern = re.compile(m.group(3))
            except re.error:
                print('% Invalid regular expression')
                return
            import contextlib
            import io
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                self.execute(m.group(1))
            print('\n'.join(filter_output(buf.getvalue().splitlines(), kind, pattern)))
            return
        tokens = tokenize(line)
        if not tokens:
            return
        try:
            mode, node, args = self.parse(tokens)
        except ParseError as e:
            if e.pos is not None:
                # Ciscoと同じく、どこで間違えたかを^で示す
                offset = len(self.prompt()) + len(' '.join(tokens[: e.pos])) + (1 if e.pos else 0)
                print(' ' * offset + '^')
            print(e)
            return
        if node.func is None:
            print('% Incomplete command.')
            return
        self.mode = mode
        node.func(args)

    def run(self):
        import readline
        import termios
        readline.set_completer(self.complete)
        readline.set_completer_delims(' ')
        readline.parse_and_bind('tab: complete')
        readline.parse_and_bind('set show-all-if-ambiguous on')  # 候補が複数ならすぐ一覧を出す
        # ? は打った瞬間にヘルプを出す（Ciscoと同じ。入力中の行はそのまま残す）
        readline.parse_and_bind('"?": "\\C-v?\\n"')
        # Ctrl+Z：入力中の行を実行してから特権モードに戻る（Ciscoと同じ）。端末のサスペンド（SIGTSTP）を
        # 止めてreadlineに届くようにし、行末に「^Z」を付けて確定させる
        readline.parse_and_bind('"\\C-z": "\\C-e ^Z\\n"')
        saved_tty = None
        try:
            fd = sys.stdin.fileno()
            saved_tty = termios.tcgetattr(fd)
            attrs = termios.tcgetattr(fd)
            attrs[6][termios.VSUSP] = 0
            termios.tcsetattr(fd, termios.TCSANOW, attrs)
        except (termios.error, OSError, ValueError):
            saved_tty = None
        signal.signal(signal.SIGTSTP, signal.SIG_IGN)
        print(f'\nFreeNetworkLab {"L3" if PLUGINS else "L2"} switch  (type ? for help, Tab to complete)\n')
        try:
            self.login()
        except EOFError:
            return
        self.start_log_monitor()
        pending = ''
        try:
            while True:
                was = self.mode
                try:
                    line = self.input_with(pending)
                except KeyboardInterrupt:
                    # Ctrl+C：入力を捨てる。設定モードなら特権モードに戻る（Ciscoと同じ）
                    print()
                    if self.mode != 'user':
                        self.mode = 'exec'
                    self.note_config_exit(was)
                    pending = ''
                    continue
                except EOFError:
                    print()
                    if self.mode in ('exec', 'user'):
                        return
                    self.mode = 'exec'
                    self.note_config_exit(was)
                    pending = ''
                    continue
                pending = ''
                ctrl_z = line.endswith('^Z')
                if ctrl_z:
                    line = line[:-2]
                if line.endswith('?') and not ctrl_z:
                    pending = line[:-1]
                    self.help(pending)
                    continue
                try:
                    self.execute(line)
                except EOFError:
                    return
                except KeyboardInterrupt:  # 実行中のCtrl+Cでswcliを落とさない
                    print()
                except Exception as e:
                    print(f'% Error: {e}')
                if ctrl_z and self.mode != 'user':  # ユーザーモードでCtrl+Zを押しても特権モードには上がらない
                    self.mode = 'exec'
                self.note_config_exit(was)
        finally:
            if saved_tty is not None:
                termios.tcsetattr(sys.stdin.fileno(), termios.TCSANOW, saved_tty)

    def note_config_exit(self, was):
        """設定モードから抜けた時のメッセージ（Ciscoの%SYS-5-CONFIG_I）"""
        if was not in ('exec', 'user') and self.mode in ('exec', 'user'):
            log_event('%SYS-5-CONFIG_I: Configured from console by console')

    def start_log_monitor(self):
        """ログに追記されたメッセージを、入力中の行を壊さずにコンソールへ流す（Ciscoのlogging console）。
        入力中の行はreadlineに描き直してもらう"""
        if not sys.stdin.isatty():
            return
        try:
            import ctypes
            redraw = ctypes.CDLL('libreadline.so.8').rl_forced_update_display
        except (OSError, AttributeError):
            redraw = None

        out = sys.stdout  # 本物の標準出力。`| include`中のredirect_stdoutのバッファには書かない

        def run():
            ino, pos = None, 0
            try:
                st = os.stat(LOG_FILE)
                ino, pos = st.st_ino, st.st_size
            except OSError:
                pass
            while True:
                time.sleep(0.5)
                if not self.waiting_input:
                    continue  # コマンド実行中やパスワード入力中は流さない（出力や入力行を壊すため）。プロンプトに戻ったら流す
                try:
                    st = os.stat(LOG_FILE)
                except OSError:
                    ino, pos = None, 0
                    continue
                if st.st_ino != ino:
                    ino, pos = st.st_ino, 0
                if st.st_size < pos:
                    pos = 0
                if st.st_size == pos:
                    continue
                try:
                    with open(LOG_FILE) as f:
                        f.seek(pos)
                        data = f.read()
                        pos = f.tell()
                except OSError:
                    continue
                if not data.strip() or not self.cfg().get('logging', {}).get('console', True):
                    continue
                out.write('\r\x1b[K' + data)
                out.flush()
                if redraw and self.waiting_input:
                    redraw()
        threading.Thread(target=run, daemon=True).start()

    def input_with(self, text):
        import readline
        readline.set_startup_hook(lambda: readline.insert_text(text))
        self.waiting_input = True
        try:
            return input(self.prompt())
        finally:
            self.waiting_input = False
            readline.set_startup_hook()


class _Self:
    """swcli自身の名前空間（プラグインから関数を呼ぶ。テストで差し替えた値にも追随する）"""

    def __getattr__(self, name):
        try:
            return globals()[name]
        except KeyError:
            raise AttributeError(name) from None


# L3スイッチの機能（l3.py、fnl/l3switchのイメージにだけ入る）。無ければL2スイッチのまま動く
try:
    import l3

    PLUGINS.append(l3.L3Plugin(_Self()))
except ImportError:
    pass


def main():
    if len(sys.argv) > 1 and sys.argv[1] == '--agent':
        agent()
    elif len(sys.argv) > 1 and sys.argv[1] == '--dot1x-hook':
        dot1x_hook(sys.argv[2:])
    else:
        Cli().run()


if __name__ == '__main__':
    main()
