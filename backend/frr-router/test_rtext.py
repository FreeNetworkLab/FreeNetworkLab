"""rtext（ルーターの NAT・DHCP）と dhcp.py のテスト。実行：
  cd backend/frr-router && PYTHONPATH=../l2switch python3 -m unittest test_rtext
"""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'l2switch'))
_tmp = tempfile.mkdtemp()
os.environ['FNL_RT_RUN'] = _tmp
os.environ['FNL_RT_FRR_CONF'] = os.path.join(_tmp, 'frr.conf')

import dhcp  # noqa: E402
import rtext  # noqa: E402

FRR = """frr version 10.2.1_git
frr defaults traditional
hostname R1
service integrated-vtysh-config
!
access-list 1 seq 5 permit 10.0.10.0 0.0.0.255
access-list NATLIST seq 5 permit 10.0.20.0/24
!
interface eth1
 ip address 10.0.10.1/24
exit
!
interface eth2
 ip address 203.0.113.1/24
exit
!
router ospf
 network 10.0.10.0/24 area 0
exit
!
"""


class FakeSys:
    def __init__(self):
        self.running = 'Building configuration...\n\nCurrent configuration:\n!\n' + FRR + 'end\n'
        self.cleared = []

    def frr_running(self):
        return self.running

    def conntrack(self):
        return ''

    def clear_conntrack(self):
        self.cleared.append('nat')

    def leases(self):
        return '1765190000 02:42:ac:11:00:02 10.0.10.100 pc1 *\n'

    def clear_leases(self):
        self.cleared.append('dhcp')


def run(ext, ctx, *lines):
    outs = []
    for line in lines:
        out, ctx = ext.execute(ctx, line)
        outs.append(out)
    return outs, ctx


class TestRtext(unittest.TestCase):
    def setUp(self):
        for f in ('running.json',):
            p = os.path.join(_tmp, f)
            if os.path.exists(p):
                os.remove(p)
        with open(os.environ['FNL_RT_FRR_CONF'], 'w') as f:
            f.write(FRR)
        self.ext = rtext.Ext(FakeSys())
        self.conf = {'mode': 'config', 'iface': None, 'pool': None}

    def configure(self):
        outs, ctx = run(self.ext, self.conf,
                        'ip nat pool P 203.0.113.50 203.0.113.60 netmask 255.255.255.0',
                        'ip nat inside source list 1 pool P overload',
                        'ip nat inside source static 10.0.10.10 203.0.113.100',
                        'ip dhcp excluded-address 10.0.10.1 10.0.10.9',
                        'ip dhcp pool LAN',
                        ' network 10.0.10.0 255.255.255.0',
                        ' default-router 10.0.10.1',
                        ' dns-server 8.8.8.8',
                        ' lease 0 12',
                        ' exit')
        self.assertEqual([o for o in outs if o], [])
        self.assertEqual(ctx['mode'], 'config')
        run(self.ext, {'mode': 'config-if', 'iface': 'eth1', 'pool': None}, 'ip nat inside')
        run(self.ext, {'mode': 'config-if', 'iface': 'eth2', 'pool': None}, 'ip na outside')
        run(self.ext, {'mode': 'config-if', 'iface': 'eth3', 'pool': None}, 'ip nat inside')

    def test_classify(self):
        self.assertEqual(rtext.classify(self.conf, 'ip nat inside source static 1.1.1.1 2.2.2.2'), 'ours')
        self.assertEqual(rtext.classify(self.conf, 'ip route 0.0.0.0/0 10.0.0.1'), None)
        self.assertEqual(rtext.classify(self.conf, 'ip n inside source static 1.1.1.1 2.2.2.2'), None)   # ip n… は FRR に任せる
        self.assertEqual(rtext.classify({'mode': 'exec'}, 'sh run'), 'show-run')
        self.assertEqual(rtext.classify({'mode': 'exec'}, 'show running-config | include nat'), 'show-run')
        self.assertEqual(rtext.classify(self.conf, 'do sh run'), 'show-run')
        self.assertEqual(rtext.classify({'mode': 'exec'}, 'show running-config ospfd'), None)
        self.assertEqual(rtext.classify({'mode': 'exec'}, 'sh ip na tr'), 'ours')
        self.assertEqual(rtext.classify({'mode': 'config-if', 'iface': 'eth1'}, 'ip nat inside'), 'ours')
        self.assertEqual(rtext.classify({'mode': 'config-if', 'iface': 'eth1'}, 'ip ospf cost 10'), None)
        self.assertEqual(rtext.classify({'mode': 'dhcp', 'pool': 'A'}, 'netw 10.0.0.0 255.255.255.0'), 'ours')
        self.assertEqual(rtext.classify({'mode': 'dhcp', 'pool': 'A'}, 'router ospf'), None)   # Cisco と同じく、プールを抜けて FRR へ
        self.assertEqual(rtext.classify({'mode': 'dhcp', 'pool': 'A'}, 'end'), None)
        self.assertEqual(rtext.classify({'mode': 'config-router'}, 'ip nat inside source static 1.1.1.1 2.2.2.2'), None)

    def test_running_config(self):
        self.configure()
        out, _ = self.ext.execute({'mode': 'exec'}, 'show running-config')
        lines = out.splitlines()
        i = lines.index('interface eth1')
        self.assertEqual(lines[i + 1:i + 4], [' ip address 10.0.10.1/24', ' ip nat inside', 'exit'])
        self.assertIn('interface eth3', lines)
        self.assertLess(lines.index('interface eth3'), lines.index('router ospf'))
        self.assertEqual(lines[-1], 'end')
        for want in ('ip nat pool P 203.0.113.50 203.0.113.60 netmask 255.255.255.0', 'ip nat inside source list 1 pool P overload',
                     'ip nat inside source static 10.0.10.10 203.0.113.100', 'ip dhcp excluded-address 10.0.10.1 10.0.10.9',
                     'ip dhcp pool LAN', ' network 10.0.10.0 255.255.255.0', ' default-router 10.0.10.1', ' lease 0 12'):
            self.assertIn(want, lines)
        out, _ = self.ext.execute({'mode': 'exec'}, 'sh run | include ^ip nat')
        self.assertEqual(len(out.splitlines()), 3)

    def test_roundtrip_frr_conf(self):
        """write memory の後に書き足した frr.conf を、起動時に取り出すと、同じ設定に戻る（FRR に渡す文には残らない）"""
        self.configure()
        cfg = rtext.load()
        merged = rtext.merge_config(FRR, cfg)
        rest, got = rtext.split_config(merged)
        self.assertEqual(got, cfg)
        self.assertNotIn('ip nat', rest)
        self.assertNotIn('ip dhcp', rest)
        self.assertNotIn(' network 10.0.10.0 255.255.255.0', rest)
        self.assertIn(' network 10.0.10.0/24 area 0', rest)
        self.assertEqual(rtext.merge_config(merged, cfg), merged)   # 2回足しても、同じ

    def test_no_and_errors(self):
        self.configure()
        out, _ = self.ext.execute(self.conf, 'ip nat inside source list 1 pool NOPE')
        self.assertIn('not found', out)
        out, _ = self.ext.execute(self.conf, 'ip nat pool Q 1.1.1.9 1.1.1.1 netmask 255.255.255.0')
        self.assertTrue(out.startswith('%'))
        run(self.ext, self.conf, 'no ip nat inside source static 10.0.10.10 203.0.113.100', 'no ip dhcp pool LAN')
        run(self.ext, {'mode': 'config-if', 'iface': 'eth1', 'pool': None}, 'no ip nat inside')
        cfg = rtext.load()
        self.assertEqual([r['kind'] for r in cfg['nat']['rules']], ['list'])
        self.assertNotIn('pools', cfg['dhcp'])
        self.assertNotIn('eth1', cfg['interfaces'])
        out, _ = self.ext.execute({'mode': 'exec'}, 'clear ip nat translation *')
        self.assertEqual(self.ext.sys.cleared, ['nat'])

    def test_do_and_show(self):
        self.configure()
        out, ctx = self.ext.execute({'mode': 'dhcp', 'pool': 'LAN', 'iface': None}, 'do show ip dhcp pool LAN')
        self.assertIn('Leased addresses               : 1', out)
        self.assertEqual(ctx['mode'], 'dhcp')
        out, ctx = self.ext.execute(self.conf, 'do sh ip dhcp binding')
        self.assertIn('10.0.10.100', out)
        self.assertIn('0102.42ac.1100.02'.replace('.', ''), out.replace('.', ''))
        self.assertEqual(ctx, self.conf)

    def test_help_and_completion(self):
        rows, anchored = rtext.help_rows(self.conf, 'ip ')
        self.assertEqual([w for w, _ in rows], ['dhcp', 'nat'])
        self.assertFalse(anchored)   # FRR の ip … の一覧に足す
        rows, anchored = rtext.help_rows(self.conf, 'ip nat ')
        self.assertEqual([w for w, _ in rows], ['inside', 'pool'])
        self.assertTrue(anchored)
        self.assertIsNone(rtext.help_rows(self.conf, 'router '))
        self.assertEqual(rtext.completion(self.conf, 'ip na'), ('t ', ['nat']))
        self.assertEqual(rtext.completion(self.conf, 'ip nat ins'), ('ide ', ['inside']))
        self.assertIsNone(rtext.completion(self.conf, 'ip n'))   # 1文字は FRR に任せる
        rows, _ = rtext.help_rows({'mode': 'dhcp', 'pool': 'A'}, '')
        self.assertIn('network', [w for w, _ in rows])

    def test_acls_from_frr(self):
        acls = rtext.acls_from_frr(FRR + 'access-list 1 seq 10 deny 10.0.10.5\naccess-list 100 seq 5 permit ip 10.0.0.0 0.0.255.255 any\n')
        self.assertEqual(acls['1']['entries'][0]['text'], 'permit 10.0.10.0 0.0.0.255')
        self.assertEqual(acls['1']['entries'][1]['text'], 'deny host 10.0.10.5')
        self.assertEqual(acls['NATLIST']['entries'][0]['text'], 'permit 10.0.20.0 0.0.0.255')
        self.assertEqual(acls['100']['type'], 'extended')


class TestDhcp(unittest.TestCase):
    def test_render(self):
        d = {'excluded': [['10.0.10.1', '10.0.10.9']],
             'pools': {'LAN': {'network': '10.0.10.0/24', 'router': '10.0.10.1', 'dns': ['8.8.8.8'], 'lease_hours': 12}, 'EMPTY': {}}}
        conf = dhcp.render_dnsmasq(d, ['10.0.10.254'], '/tmp/l')
        self.assertIn('port=0', conf)
        self.assertIn('dhcp-range=set:LAN,10.0.10.10,10.0.10.253,255.255.255.0,12h', conf)
        self.assertIn('dhcp-option=tag:LAN,option:router,10.0.10.1', conf)
        self.assertIn('dhcp-option=tag:LAN,option:dns-server,8.8.8.8', conf)
        self.assertNotIn('EMPTY', conf)
        self.assertEqual(dhcp.render_dnsmasq({'pools': {'E': {}}}, [], '/tmp/l'), '')

    def test_pool_commands(self):
        p = {}
        dhcp.apply_pool_command(p, 'network', ['10.0.10.0/24'])
        dhcp.apply_pool_command(p, 'lease', ['2'])
        self.assertEqual(dhcp.pool_lines('X', p), ['ip dhcp pool X', ' network 10.0.10.0 255.255.255.0', ' lease 2'])
        with self.assertRaises(dhcp.DhcpError):
            dhcp.apply_pool_command(p, 'network', ['10.0.10.0', '255.0.255.0'])
        with self.assertRaises(dhcp.DhcpError):
            dhcp.apply_pool_command(p, 'lease', ['0', '0'])


if __name__ == '__main__':
    unittest.main()


class AliasInterfaceTest(unittest.TestCase):
    def have(self, *names):
        return lambda n: n in names

    def test_aliases_are_turned_into_linux_names(self):
        ex = self.have('eth1', 'eth2', 'lo')
        # Ethernet の省略形（e・et・eth・ethernet）だけを eth に直す
        for line, want in (('interface e1', 'interface eth1'), ('int Ethernet 1', 'int eth1'), ('interface et2', 'interface eth2'),
                           ('interface e1.10', 'interface eth1.10'), ('no interface e2', 'no interface eth2'),
                           ('interface ethernet2', 'interface eth2')):
            self.assertEqual(rtext.alias_interface_line(line, ex), want, line)

    def test_other_lines_are_left_alone(self):
        ex = self.have('eth1', 'eth2', 'lo')
        for line in ('interface eth1', 'interface lo', 'interface e9', 'interface vlan10', 'ip address 10.0.0.1/24', 'router ospf', 'description interface e1',
                     'interface e0', 'show interface e1'):
            self.assertIsNone(rtext.alias_interface_line(line, ex), line)

    def test_show_ip_interface_brief(self):
        ex = self.have('eth1')
        for line in ('show ip interface brief', 'sh ip int br', '  show ip interface brief  '):
            self.assertEqual(rtext.alias_line(line, ex).strip(), 'show interface brief', line)
        self.assertIsNone(rtext.alias_line('show ip route', ex))
        self.assertEqual(rtext.alias_line('interface e1', ex), 'interface eth1')

    def test_unknown_interface_names_are_rejected(self):
        # FRR は無い名前の interface も黙って作るので、実在しない名前は弾く（t1・s1・ppp0 など）
        ex = self.have('eth0', 'eth1', 'eth2', 'lo', 'tunnel0')
        # 実在しない名前・このルーターに無い種類（gi・fa・ge）は弾く
        for line in ('int t1', 'int s1', 'int a1', 'interface ppp0', 'interface e9', 'interface eth5', 'no interface t1',
                     'interface gi0/1', 'interface gig1', 'interface fa1', 'interface ge1'):
            self.assertIsNotNone(rtext.interface_reject(line, ex), line)
        # Ethernet の省略形・そのサブインターフェース・tunnel・interface 以外の行は弾かない
        for line in ('interface eth1', 'int e1', 'int et2', 'int e1.10', 'interface eth1.10',
                     'interface tunnel0', 'int tunnel 1', 'no interface tunnel0',
                     'ip address 10.0.0.1/24', 'router ospf'):
            self.assertIsNone(rtext.interface_reject(line, ex), line)

    def test_router_ospf_instance_number_is_dropped(self):
        # FRR は router ospf N（インスタンス番号）を普通のモードでは受け付けないので、番号を落とす
        ex = self.have('eth1')
        for line, want in (('router ospf 1', 'router ospf'), ('  router ospf 100  ', '  router ospf'),
                           ('no router ospf 1', 'no router ospf'), ('router ospf 1 vrf red', 'router ospf vrf red')):
            self.assertEqual(rtext.alias_line(line, ex), want, line)
        # 番号の無い router ospf、ospf6（番号は付かない）、別のコマンドは触らない
        for line in ('router ospf', 'router ospf6', 'router bgp 65000', 'router rip'):
            self.assertIsNone(rtext.alias_line(line, ex), line)

    def test_ip_address_netmask_is_turned_into_cidr(self):
        # FRR はマスク形式（ip address A.B.C.D M.M.M.M）を受け付けないので、CIDR に直す
        ex = self.have('eth1')
        for line, want in (('ip address 192.168.1.254 255.255.255.0', 'ip address 192.168.1.254/24'),
                           ('  ip address 10.0.0.1 255.255.255.252', '  ip address 10.0.0.1/30'),
                           ('ip addr 172.16.0.1 255.255.0.0', 'ip address 172.16.0.1/16'),
                           ('no ip address 192.168.1.254 255.255.255.0', 'no ip address 192.168.1.254/24')):
            self.assertEqual(rtext.alias_line(line, ex), want, line)
        # すでに CIDR、連続していないマスク、マスクでない語は触らない
        for line in ('ip address 10.0.0.1/24', 'ip address 10.0.0.1 255.0.255.0', 'ip address dhcp'):
            self.assertIsNone(rtext.alias_line(line, ex), line)

    def test_ospf_network_wildcard_or_mask_is_turned_into_cidr(self):
        # FRR の ospfd は network A.B.C.D/M area N しか受けない。Cisco 風のワイルドカードも
        # サブネットマスクも /長さ に直す（area があるので OSPF の network と分かる）
        ex = self.have('eth1')
        for line, want in (('network 192.168.1.0 0.0.0.255 area 0', 'network 192.168.1.0/24 area 0'),
                           ('network 192.168.1.0 255.255.255.0 area 0', 'network 192.168.1.0/24 area 0'),
                           ('network 10.0.0.0 0.0.0.3 area 1', 'network 10.0.0.0/30 area 1'),
                           ('no network 172.16.0.0 0.0.255.255 area 2', 'no network 172.16.0.0/16 area 2')):
            self.assertEqual(rtext.alias_line(line, ex), want, line)
        # すでに CIDR、BGP の network（mask キーワード・area 無し）は触らない（FRR がそのまま受ける）
        for line in ('network 192.168.1.0/24 area 0', 'network 172.20.0.0 mask 255.255.255.0'):
            self.assertIsNone(rtext.alias_line(line, ex), line)


class TestIpv6Router(unittest.TestCase):
    """ルーターの IPv6 の ACL・DHCPv6（2026-12-10）"""

    def setUp(self):
        p = os.path.join(_tmp, 'running.json')
        if os.path.exists(p):
            os.remove(p)
        with open(os.environ['FNL_RT_FRR_CONF'], 'w') as f:
            f.write(FRR)
        self.ext = rtext.Ext(FakeSys())
        self.conf = {'mode': 'config', 'iface': None, 'pool': None}

    def configure(self):
        outs, ctx = run(self.ext, self.conf,
                        'ipv6 access-list WEB', ' permit tcp any any eq www', ' deny icmp any any echo-request sequence 5', ' permit ipv6 any any', ' exit',
                        'ipv6 local pool PDP 2001:db8:100::/40 56',
                        'ipv6 dhcp pool P1', ' address prefix 2001:db8:1::/64', ' prefix-delegation pool PDP', ' dns-server 2001:db8::53', ' domain-name lab.local', ' exit')
        self.assertEqual([o for o in outs if o], [])
        self.assertEqual(ctx['mode'], 'config')
        for line in ('ipv6 traffic-filter WEB in', 'ipv6 dhcp server P1', 'ipv6 dhcp relay destination 2001:db8:12::2'):
            self.assertEqual(run(self.ext, {'mode': 'config-if', 'iface': 'eth1', 'pool': None}, line)[0], [''])

    def test_classify(self):
        self.assertEqual(rtext.classify(self.conf, 'ipv6 access-list WEB'), 'ours')
        self.assertIsNone(rtext.classify(self.conf, 'ipv6 access-list WEB seq 5 permit 2001:db8::/32'))   # FRR の、経路用の ACL
        self.assertIsNone(rtext.classify(self.conf, 'ipv6 route 2001:db8::/32 2001:db8:12::2'))
        self.assertIsNone(rtext.classify(self.conf, 'ip route 10.0.0.0/8 10.0.0.1'))
        self.assertEqual(rtext.classify(self.conf, 'ipv6 dhcp pool P'), 'ours')
        self.assertEqual(rtext.classify(self.conf, 'ipv6 local pool L 2001:db8::/32 48'), 'ours')
        self.assertEqual(rtext.classify({'mode': 'acl6', 'pool': 'A'}, 'permit ipv6 any any'), 'ours')
        self.assertIsNone(rtext.classify({'mode': 'acl6', 'pool': 'A'}, 'router ospf'))
        self.assertEqual(rtext.classify({'mode': 'dhcp6', 'pool': 'A'}, 'dns-server 2001:db8::1'), 'ours')
        self.assertEqual(rtext.classify({'mode': 'config-if', 'iface': 'eth1'}, 'ipv6 traffic-filter A in'), 'ours')
        self.assertIsNone(rtext.classify({'mode': 'config-if', 'iface': 'eth1'}, 'ipv6 nd prefix 2001:db8::/64'))
        self.assertEqual(rtext.classify({'mode': 'exec'}, 'show ipv6 access-list'), 'ours')
        self.assertIsNone(rtext.classify({'mode': 'exec'}, 'show ipv6 ospf6 neighbor'))
        self.assertEqual(rtext.classify({'mode': 'exec'}, 'show ip route'), 'ours')
        self.assertEqual(rtext.classify({'mode': 'exec'}, 'show ipv6 route'), 'ours')

    def test_running_config_and_roundtrip(self):
        self.configure()
        out, _ = self.ext.execute({'mode': 'exec'}, 'show running-config')
        lines = out.splitlines()
        for want in ('ipv6 access-list WEB', ' deny icmp any any echo-request sequence 5', ' permit tcp any any eq 80 sequence 10', ' permit ipv6 any any sequence 20',
                     'ipv6 local pool PDP 2001:db8:100::/40 56', 'ipv6 dhcp pool P1', ' address prefix 2001:db8:1::/64', ' prefix-delegation pool PDP',
                     ' dns-server 2001:db8::53', ' domain-name lab.local', ' ipv6 traffic-filter WEB in', ' ipv6 dhcp server P1', ' ipv6 dhcp relay destination 2001:db8:12::2'):
            self.assertIn(want, lines)
        cfg = rtext.load()
        rest, got = rtext.split_config(rtext.merge_config(FRR, cfg))
        self.assertEqual(got['acls6'], cfg['acls6'])
        self.assertEqual(got['dhcp6'], cfg['dhcp6'])
        self.assertEqual(got['interfaces']['eth1'], cfg['interfaces']['eth1'])
        self.assertNotIn('ipv6 access-list', rest)
        self.assertNotIn('ipv6 dhcp', rest)

    def test_mistakes_and_removal(self):
        self.configure()
        outs, _ = run(self.ext, {'mode': 'acl6', 'pool': 'WEB', 'iface': None}, 'permit ip any any', 'permit tcp any')
        self.assertTrue(all(o.startswith('%') or 'Invalid' in o or 'Incomplete' in o for o in outs), outs)
        outs, _ = run(self.ext, {'mode': 'dhcp6', 'pool': 'P1', 'iface': None}, 'prefix-delegation pool NOPE')
        self.assertIn('not defined', outs[0])
        run(self.ext, {'mode': 'config-if', 'iface': 'eth1', 'pool': None}, 'no ipv6 traffic-filter WEB in', 'no ipv6 dhcp server', 'no ipv6 dhcp relay destination 2001:db8:12::2')
        self.assertEqual(rtext.load()['interfaces'].get('eth1', {}).get('acl6_in'), None)
        self.assertNotIn('dhcp6_server', rtext.load()['interfaces'].get('eth1', {}))
        self.assertNotIn('dhcp6_relay', rtext.load()['interfaces'].get('eth1', {}))
        run(self.ext, self.conf, 'no ipv6 local pool PDP', 'no ipv6 access-list WEB', 'no ipv6 dhcp pool P1')
        cfg = rtext.load()
        self.assertEqual(cfg['acls6'], {})
        self.assertEqual(cfg['dhcp6'], {})
