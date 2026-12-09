"""NAT（nat.py）のテスト（2026-12-07追加）。

    python3 -m unittest -v test_nat    （backend/l2switch/で）
"""
import unittest

import acl
import nat


def resolve(tokens):
    m = tokens[0].lower()
    if m.startswith('vlan') and m[4:].isdigit():
        return m, 1
    return None


def src(line):
    return nat.parse_source(line.split(), resolve)


ACLS = {'1': {'type': 'standard', 'entries': [{'seq': 10, 'text': 'deny host 10.0.0.9'}, {'seq': 20, 'text': 'permit 10.0.0.0 0.0.0.255'}]}}


class ParseTest(unittest.TestCase):
    def test_pool(self):
        self.assertEqual(nat.parse_pool('P1 203.0.113.10 203.0.113.20 netmask 255.255.255.0'.split()),
                         ('P1', {'start': '203.0.113.10', 'end': '203.0.113.20', 'mask': '255.255.255.0'}))
        self.assertEqual(nat.parse_pool('P1 203.0.113.10 203.0.113.20 prefix-length 24'.split())[1]['mask'], '255.255.255.0')
        for bad in ('P1 203.0.113.20 203.0.113.10 netmask 255.255.255.0', 'P1 1.1.1.1 2.2.2.2', 'P1 x 2.2.2.2 netmask 255.0.0.0', 'P1 1.1.1.1 2.2.2.2 netmask 255.0.0.0 x'):
            with self.assertRaises(nat.NatError):
                nat.parse_pool(bad.split())

    def test_static(self):
        self.assertEqual(src('static 10.0.0.5 203.0.113.5'), {'kind': 'static', 'proto': None, 'local': '10.0.0.5', 'lport': None, 'glob': '203.0.113.5', 'gport': None})
        r = src('static tcp 10.0.0.5 www 203.0.113.5 8080')
        self.assertEqual((r['proto'], r['lport'], r['gport']), ('tcp', 80, 8080))
        for bad in ('static 10.0.0.5', 'static tcp 10.0.0.5 80 203.0.113.5', 'static 10.0.0.5 203.0.113.5 x', 'static tcp 10.0.0.5 99999 1.1.1.1 80', 'nosuch'):
            with self.assertRaises(nat.NatError):
                src(bad)

    def test_list(self):
        self.assertEqual(src('list 1 pool P1 overload'), {'kind': 'list', 'acl': '1', 'pool': 'P1', 'iface': None, 'overload': True})
        self.assertEqual(src('list 1 interface vlan100 overload')['iface'], 'vlan100')
        self.assertFalse(src('list 1 pool P1')['overload'])
        for bad in ('list 1', 'list 1 pool P1 extra', 'list 1 interface nosuch', 'list 1 pool'):
            with self.assertRaises(nat.NatError):
                src(bad)

    def test_format_roundtrip(self):
        for line in ('static 10.0.0.5 203.0.113.5', 'static tcp 10.0.0.5 80 203.0.113.5 8080', 'list 1 pool P1 overload', 'list 1 interface vlan100 overload'):
            self.assertEqual(nat.format_rule(src(line)), 'ip nat inside source ' + line)


NAT = {'pools': {'P1': {'start': '203.0.113.10', 'end': '203.0.113.20', 'mask': '255.255.255.0'}},
       'rules': [src('static 10.0.0.5 203.0.113.5'), src('static tcp 10.0.0.6 80 203.0.113.6 8080'), src('list 1 pool P1 overload')]}


class CompileTest(unittest.TestCase):
    def test_nothing_without_roles(self):
        self.assertEqual(nat.compile_nft(NAT, ACLS, set(), {'vlan100'}), '')
        self.assertEqual(nat.compile_nft(NAT, ACLS, {'vlan10'}, set()), '')
        self.assertEqual(nat.compile_nft({}, ACLS, {'vlan10'}, {'vlan100'}), '')

    def test_script(self):
        s = nat.compile_nft(NAT, ACLS, {'vlan10'}, {'vlan100'})
        self.assertIn('iifname { "vlan100" } ip daddr 203.0.113.5 dnat to 10.0.0.5', s)
        self.assertIn('ip saddr 10.0.0.5 snat to 203.0.113.5', s)
        self.assertIn('tcp dport 8080 dnat to 10.0.0.6:80', s)
        self.assertIn('tcp sport 80 snat to 203.0.113.6:8080', s)
        self.assertIn('snat to 203.0.113.10-203.0.113.20', s)
        self.assertIn('ip saddr 10.0.0.9 return', s)  # deny は、その規則では変換しない
        self.assertIn('jump nat_rule_1', s)

    def test_interface_uses_masquerade_and_missing_acl_is_ignored(self):
        n = {'pools': {}, 'rules': [src('list 1 interface vlan100 overload'), src('list 99 interface vlan100 overload')]}
        s = nat.compile_nft(n, ACLS, {'vlan10'}, {'vlan100'})
        self.assertIn('masquerade', s)
        self.assertNotIn('nat_rule_2', s)

    def test_global_addresses(self):
        g = nat.global_addresses(NAT)
        self.assertIn('203.0.113.5', g)
        self.assertIn('203.0.113.15', g)
        self.assertEqual(len(g), 2 + 11)  # 静的2つ＋プール11個


CT = '''ipv4     2 tcp      6 431990 ESTABLISHED src=10.0.0.5 dst=198.51.100.1 sport=40000 dport=80 src=198.51.100.1 dst=203.0.113.10 sport=80 dport=40000 [ASSURED] mark=0 use=1
ipv4     2 icmp     1 29 src=10.0.0.5 dst=198.51.100.1 type=8 code=0 id=77 src=198.51.100.1 dst=203.0.113.10 type=0 code=0 id=77 mark=0 use=1
ipv4     2 tcp      6 100 ESTABLISHED src=198.51.100.1 dst=203.0.113.6 sport=5555 dport=8080 src=10.0.0.6 dst=198.51.100.1 sport=80 dport=5555 mark=0 use=1
ipv4     2 udp      17 20 src=10.0.0.7 dst=10.0.1.7 sport=1 dport=2 src=10.0.1.7 dst=10.0.0.7 sport=2 dport=1 mark=0 use=1
'''


class ShowTest(unittest.TestCase):
    def test_parse_conntrack(self):
        rows = nat.parse_conntrack(CT)
        self.assertEqual(len(rows), 3)  # 変換されていない接続は出さない
        self.assertEqual(rows[0], {'proto': 'tcp', 'inside_global': '203.0.113.10:40000', 'inside_local': '10.0.0.5:40000',
                                   'outside_local': '198.51.100.1:80', 'outside_global': '198.51.100.1:80'})
        self.assertEqual(rows[1]['inside_local'], '10.0.0.5:77')
        self.assertEqual((rows[2]['inside_global'], rows[2]['inside_local']), ('203.0.113.6:8080', '10.0.0.6:80'))

    def test_show(self):
        text = nat.show_translations(NAT, CT)
        self.assertIn('Inside global', text)
        self.assertIn('--- ', text.splitlines()[1])
        self.assertIn('203.0.113.10:40000', text)
        self.assertIn('Total active translations: 5 (2 static, 3 dynamic', nat.show_statistics(NAT, {'vlan10'}, {'vlan100'}, CT))


if __name__ == '__main__':
    unittest.main()
