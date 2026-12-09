"""ipsec.py（crypto isakmp / ipsec / map の解釈と swanctl.conf への変換）のテスト"""
import unittest

import acl
import ipsec

SAS = """c-1: #2, ESTABLISHED, IKEv1, 515da5d8f3987973_i* f2a45c08de5aa765_r
  local  '198.18.77.11' @ 198.18.77.11[500]
  remote '198.18.77.12' @ 198.18.77.12[500]
  AES_CBC-128/HMAC_SHA1_96/PRF_HMAC_SHA1/MODP_1024
  established 5s ago, rekeying in 14175s
  c-1_1: #2, reqid 1, INSTALLED, TUNNEL, ESP:AES_CBC-128/HMAC_SHA1_96
    installed 5s ago, rekeying in 3262s, expires in 3956s
    in  ce784cec,    420 bytes,     5 packets,     1s ago
    out c47141f3,    336 bytes,     4 packets,     1s ago
    local  10.1.0.0/24
    remote 10.2.0.0/24
"""


def build():
    ip = {}
    ip_ = ip
    pol = ipsec.policy_new(ip_, '10')
    ipsec.policy_set(ip_, pol, 'encryption', ['aes', '256'])
    ipsec.policy_set(ip_, pol, 'hash', ['sha256'])
    ipsec.policy_set(ip_, pol, 'group', ['14'])
    ipsec.policy_set(ip_, pol, 'lifetime', ['7200'])
    ipsec.policy_new(ip_, '20')
    ipsec.key_set(ip_, ['SECRET', 'address', '198.18.1.2'])
    ipsec.transform_new(ip_, 'TS', ['esp-aes', '256', 'esp-sha-hmac'])
    ipsec.map_new(ip_, 'CM', '10')
    ipsec.map_cmd(ip_, 'CM', '10', ['set', 'peer'], ['198.18.1.2'])
    ipsec.map_cmd(ip_, 'CM', '10', ['set', 'transform-set'], ['TS'])
    ipsec.map_cmd(ip_, 'CM', '10', ['match', 'address'], ['100'])
    ipsec.map_cmd(ip_, 'CM', '10', ['set', 'pfs'], ['group2'])
    return ip_


ACLS = {'100': {'type': 'extended', 'entries': [{'seq': 10, 'text': 'permit ip 10.1.0.0 0.0.0.255 10.2.0.0 0.0.0.255'},
                                                 {'seq': 20, 'text': 'deny ip any any'}, {'seq': 30, 'text': 'permit tcp any any eq 80'}]}}


class IpsecTest(unittest.TestCase):
    def test_policy_defaults_and_proposals(self):
        ip = {}
        ipsec.policy_new(ip, '5')
        self.assertEqual(ipsec.ike_proposal(ip['policies']['5']), 'des-sha1-modp768')   # Cisco の既定
        ipsec.policy_set(ip, '5', 'encryption', ['aes'])
        self.assertEqual(ipsec.ike_proposal(ip['policies']['5']), 'aes128-sha1-modp768')
        ipsec.policy_set(ip, '5', 'encryption', [], negate=True)
        self.assertNotIn('encryption', ip['policies']['5'])
        for bad in (('encryption', ['rc4']), ('encryption', ['des', '56']), ('hash', ['crc']), ('group', ['3']), ('lifetime', ['5']), ('authentication', ['rsa-encr'])):
            with self.assertRaises(ipsec.IpsecError):
                ipsec.policy_set(ip, '5', bad[0], bad[1])

    def test_running_config_lines_omit_defaults_and_round_trip(self):
        ip = build()
        lines = ipsec.config_lines(ip)
        text = '\n'.join(lines)
        self.assertIn('crypto isakmp policy 10\n encryption aes 256\n hash sha256\n authentication pre-share\n group 14\n lifetime 7200', text)
        self.assertIn('crypto isakmp policy 20\n authentication pre-share\n!', text)
        self.assertIn('crypto isakmp key SECRET address 198.18.1.2', text)
        self.assertIn('crypto ipsec transform-set TS esp-aes 256 esp-sha-hmac', text)
        self.assertIn('crypto map CM 10 ipsec-isakmp\n set peer 198.18.1.2\n set transform-set TS\n set pfs group2\n match address 100', text)
        again = {}
        reader = ipsec.ConfigReader(again)
        for line in lines:
            if line != '!':
                self.assertTrue(reader.feed(line), line)
        self.assertEqual(again, ip)
        self.assertEqual(ipsec.config_lines(again), lines)

    def test_transform_set(self):
        self.assertEqual(ipsec.parse_transform(['esp-aes', 'esp-sha256-hmac'])[1], ('aes128', 'sha256'))
        self.assertEqual(ipsec.parse_transform(['ESP-3DES', 'esp-md5-hmac'])[1], ('3des', 'md5'))
        for bad in ([], ['esp-aes'], ['esp-aes', '512', 'esp-sha-hmac'], ['ah-sha-hmac'], ['esp-aes', 'esp-sha-hmac', 'esp-md5-hmac']):
            with self.assertRaises(ipsec.IpsecError):
                ipsec.parse_transform(bad)
        ip = {}
        ipsec.transform_new(ip, 'T', ['esp-des', 'esp-sha-hmac'])
        ipsec.transform_mode(ip, 'T', 'transport')
        self.assertEqual(ipsec.transform_lines('T', ip['transform_sets']['T']), ['crypto ipsec transform-set T esp-des esp-sha-hmac', ' mode transport'])
        self.assertEqual(ipsec.esp_proposal(ip['transform_sets']['T'], 2), 'des-sha1-modp1024')

    def test_key_and_map_errors(self):
        ip = build()
        for bad in (['K'], ['K', 'hostname', 'x'], ['K', 'address', '1.1.1'], ['K', 'address', '1.1.1.1', '255.255.255.0'], ['a"b', 'address', '1.1.1.1']):
            with self.assertRaises(ipsec.IpsecError):
                ipsec.key_set(ip, bad)
        with self.assertRaises(ipsec.IpsecError):
            ipsec.map_cmd(ip, 'CM', '10', ['set', 'transform-set'], ['NOPE'])
        with self.assertRaises(ipsec.IpsecError):
            ipsec.map_cmd(ip, 'CM', '10', ['set', 'pfs'], ['group3'])
        ipsec.map_cmd(ip, 'CM', '10', ['set', 'pfs'], [], negate=True)
        self.assertNotIn('pfs', ip['maps']['CM']['10'])
        ipsec.map_del(ip, 'CM', '10')
        self.assertNotIn('maps', ip)

    def test_swanctl_conf(self):
        ip = build()
        conf = ipsec.swanctl_conf(ip, {'CM': ('eth2', '198.18.1.1')}, ACLS)
        self.assertIn('version = 1', conf)
        self.assertIn('proposals = aes256-sha256-modp2048,des-sha1-modp768', conf)
        self.assertIn('local_addrs = 198.18.1.1', conf)
        self.assertIn('remote_addrs = 198.18.1.2', conf)
        self.assertIn('local_ts = 10.1.0.0/24', conf)
        self.assertIn('remote_ts = 10.2.0.0/24', conf)
        self.assertEqual(conf.count('local_ts ='), 1, 'deny と ip 以外の行は、IPsec にしない')
        self.assertIn('esp_proposals = aes256-sha1-modp1024', conf)
        self.assertIn('start_action = trap', conf)
        self.assertIn('close_action = trap', conf)   # 相手に閉じられても、通信が来たらまた張る（片側だけ平文になるのを防ぐ）
        self.assertIn('rekey_time = 7200', conf)
        self.assertIn('secret = "SECRET"', conf)
        self.assertEqual(ipsec.swanctl_conf(ip, {}, ACLS), '')                                   # インターフェースに適用していない
        self.assertEqual(ipsec.swanctl_conf(ip, {'CM': ('eth2', None)}, ACLS), '')               # アドレスが無い
        self.assertEqual(ipsec.swanctl_conf(ip, {'CM': ('eth2', '198.18.1.1')}, {}), '')         # ACL が無い
        ip['maps']['CM']['10'].pop('peer')
        self.assertEqual(ipsec.swanctl_conf(ip, {'CM': ('eth2', '198.18.1.1')}, ACLS), '')

    def test_wildcard_key_for_peer_behind_nat(self):
        ip = build()
        ip['keys'].pop('198.18.1.2')
        ipsec.key_set(ip, ['ANYKEY', 'address', '0.0.0.0', '0.0.0.0'])
        self.assertIn('crypto isakmp key ANYKEY address 0.0.0.0 0.0.0.0', ipsec.config_lines(ip))
        conf = ipsec.swanctl_conf(ip, {'CM': ('eth2', '198.18.1.1')}, ACLS)
        self.assertIn('id = %any', conf)                      # 相手の ID は、NAT の外側のアドレスと違うので、何でも受ける
        self.assertIn('secret = "ANYKEY"', conf)
        self.assertNotIn('    id = 198.18.1.2\n    secret', conf)
        with self.assertRaises(ipsec.IpsecError):
            ipsec.key_set(ip, ['X', 'address', '0.0.0.0'])      # マスクが無い
        with self.assertRaises(ipsec.IpsecError):
            ipsec.key_set(ip, ['X', 'address', '10.0.0.0', '0.0.0.0'])

    def test_selectors(self):
        acls = {'110': {'type': 'extended', 'entries': [{'seq': 10, 'text': 'permit ip host 1.1.1.1 any'}, {'seq': 20, 'text': 'permit ip 10.0.0.0 0.255.255.255 192.168.1.0 0.0.0.255'}]}}
        self.assertEqual(ipsec.acl_selectors(acls, '110'), [('1.1.1.1/32', '0.0.0.0/0'), ('10.0.0.0/8', '192.168.1.0/24')])
        self.assertEqual(ipsec.acl_selectors(acls, 'nope'), [])

    def test_parse_sas_and_shows(self):
        sas = ipsec.parse_sas(SAS)
        self.assertEqual(len(sas), 1)
        c = sas[0]['children'][0]
        self.assertEqual((sas[0]['local'], sas[0]['peer'], sas[0]['version']), ('198.18.77.11', '198.18.77.12', 1))
        self.assertEqual((c['spi_in'], c['spi_out'], c['pkts_in'], c['pkts_out'], c['local_ts'], c['remote_ts']), ('ce784cec', 'c47141f3', 5, 4, ['10.1.0.0/24'], ['10.2.0.0/24']))
        out = ipsec.show_isakmp_sa(sas)
        self.assertIn('198.18.77.12', out)
        self.assertIn('QM_IDLE', out)
        ip = build()
        entries = ipsec.active_entries(ip, {'CM': ('eth2', '198.18.1.1')}, ACLS)
        sas[0]['name'] = entries[0]['conn']
        text = ipsec.show_ipsec_sa(ip, sas, {'CM': ('eth2', '198.18.1.1')}, entries)
        self.assertIn('interface: eth2', text)
        self.assertIn('Crypto map tag: CM, local addr 198.18.77.11', text)
        self.assertIn('local  ident (addr/mask/prot/port): (10.1.0.0/255.255.255.0/0/0)', text)
        self.assertIn('#pkts encaps: 4', text)
        self.assertIn('#pkts decaps: 5', text)
        self.assertIn('spi: 0xCE784CEC', text)
        self.assertEqual(ipsec.show_ipsec_sa(ip, [], {}, []), '')

    def test_show_policy_and_map(self):
        ip = build()
        text = ipsec.show_isakmp_policy(ip)
        self.assertIn('Protection suite of priority 10', text)
        self.assertIn('AES - Advanced Encryption Standard (256 bit keys).', text)
        self.assertIn('Diffie-Hellman group:   #14 (2048 bit)', text)
        self.assertIn('Default protection suite', text)
        m = ipsec.show_map(ip, {'CM': ('eth2', '198.18.1.1')})
        self.assertIn('Crypto Map "CM" 10 ipsec-isakmp', m)
        self.assertIn('Peer = 198.18.1.2', m)
        self.assertIn('eth2', m)
        self.assertIn('Transform set TS', ipsec.show_transform_sets(ip))


def build_v2():
    ip = build()
    ip['transform_sets']['TS']['mode'] = 'tunnel'
    ipsec.block_enter(ip, 'ikev2-proposal', 'P1')
    for path, args in ((('encryption',), ['aes-cbc-256', 'aes-cbc-128']), (('integrity',), ['sha256']), (('group',), ['14', '5'])):
        ipsec.block_cmd(ip, 'ikev2-proposal', {'name': 'P1'}, path, args)
    ipsec.block_enter(ip, 'ikev2-policy', 'POL')
    ipsec.block_cmd(ip, 'ikev2-policy', {'name': 'POL'}, ('proposal',), ['P1'])
    ipsec.block_enter(ip, 'ikev2-keyring', 'KR')
    ctx = ipsec.block_enter(ip, 'ikev2-peer', 'R2', parent='KR')
    ipsec.block_cmd(ip, 'ikev2-peer', ctx, ('address',), ['198.18.1.2'])
    ipsec.block_cmd(ip, 'ikev2-peer', ctx, ('pre-shared-key',), ['V2SECRET'])
    ipsec.block_enter(ip, 'ikev2-profile', 'PF')
    c = {'name': 'PF'}
    ipsec.block_cmd(ip, 'ikev2-profile', c, ('match', 'identity', 'remote', 'address'), ['198.18.1.2', '255.255.255.255'])
    ipsec.block_cmd(ip, 'ikev2-profile', c, ('authentication', 'local', 'pre-share'), [])
    ipsec.block_cmd(ip, 'ikev2-profile', c, ('authentication', 'remote', 'pre-share'), [])
    ipsec.block_cmd(ip, 'ikev2-profile', c, ('keyring', 'local'), ['KR'])
    ipsec.map_cmd(ip, 'CM', '10', ['set', 'ikev2-profile'], ['PF'])
    return ip


class Ikev2Test(unittest.TestCase):
    def test_round_trip(self):
        ip = build_v2()
        lines = ipsec.config_lines(ip)
        text = '\n'.join(lines)
        self.assertIn('crypto ikev2 proposal P1\n encryption aes-cbc-256 aes-cbc-128\n integrity sha256\n group 14 5\n!', text)
        self.assertIn('crypto ikev2 policy POL\n proposal P1\n!', text)
        self.assertIn('crypto ikev2 keyring KR\n peer R2\n  address 198.18.1.2\n  pre-shared-key V2SECRET\n!', text)
        self.assertIn('crypto ikev2 profile PF\n match identity remote address 198.18.1.2 255.255.255.255\n authentication remote pre-share\n authentication local pre-share\n keyring local KR\n!', text)
        self.assertIn(' set ikev2-profile PF', text)
        again = {}
        rd = ipsec.ConfigReader(again)
        for line in lines:
            if line != '!':
                self.assertTrue(rd.feed(line), line)
        self.assertEqual(again, ip)

    def test_ikev2_connection(self):
        ip = build_v2()
        conf = ipsec.swanctl_conf(ip, {'CM': ('eth2', '198.18.1.1')}, ACLS)
        self.assertIn('version = 2', conf)
        self.assertIn('proposals = aes256-sha256-modp2048,aes256-sha256-modp1536,aes128-sha256-modp2048,aes128-sha256-modp1536', conf)
        self.assertNotIn('aggressive', conf)
        self.assertIn('secret = "V2SECRET"', conf)
        self.assertNotIn('SECRET"\n', conf.replace('V2SECRET', ''))   # IKEv1 の key は使わない

    def test_unusable_ikev2_profile_is_not_run(self):
        ip = build_v2()
        ip['ikev2']['profiles']['PF'].pop('auth_local')
        self.assertEqual(ipsec.swanctl_conf(ip, {'CM': ('eth2', '198.18.1.1')}, ACLS), '')
        ip = build_v2()
        ip['ikev2']['profiles']['PF']['match'] = '9.9.9.9'
        self.assertEqual(ipsec.swanctl_conf(ip, {'CM': ('eth2', '198.18.1.1')}, ACLS), '')

    def test_default_ikev2_proposals(self):
        ip = build_v2()
        ip['ikev2'].pop('policies')
        self.assertIn('proposals = aes256-sha256-modp2048,aes128-sha1-modp1024', ipsec.swanctl_conf(ip, {'CM': ('eth2', '198.18.1.1')}, ACLS))

    def test_errors(self):
        ip = build_v2()
        for kind, ctx, path, args in (('ikev2-proposal', {'name': 'P1'}, ('encryption',), ['rc4']), ('ikev2-proposal', {'name': 'P1'}, ('group',), ['3']),
                                      ('ikev2-policy', {'name': 'POL'}, ('proposal',), ['NOPE']), ('ikev2-profile', {'name': 'PF'}, ('match', 'identity', 'remote', 'address'), ['1.1.1.1', '255.255.255.0'])):
            with self.assertRaises(ipsec.IpsecError):
                ipsec.block_cmd(ip, kind, ctx, path, args)

    def test_aggressive_peer(self):
        ip = build()
        ctx = ipsec.block_enter(ip, 'isakmp-peer', '198.18.1.2')
        ipsec.block_cmd(ip, 'isakmp-peer', ctx, ('set', 'aggressive-mode', 'password'), ['AGGRPW'])
        ipsec.block_cmd(ip, 'isakmp-peer', ctx, ('set', 'aggressive-mode', 'client-endpoint', 'ipv4-address'), ['198.18.1.1'])
        self.assertEqual(ip['peers']['198.18.1.2'], {'aggressive': True, 'password': 'AGGRPW', 'client_endpoint': '198.18.1.1'})
        text = '\n'.join(ipsec.config_lines(ip))
        self.assertIn('crypto isakmp peer address 198.18.1.2\n set aggressive-mode password AGGRPW\n set aggressive-mode client-endpoint ipv4-address 198.18.1.1\n!', text)
        conf = ipsec.swanctl_conf(ip, {'CM': ('eth2', '198.18.1.1')}, ACLS)
        self.assertIn('aggressive = yes', conf)
        self.assertIn('secret = "AGGRPW"', conf)
        again = {}
        rd = ipsec.ConfigReader(again)
        for line in ipsec.config_lines(ip):
            if line != '!':
                rd.feed(line)
        self.assertEqual(again['peers'], ip['peers'])
        ipsec.block_del(ip, 'isakmp-peer', '198.18.1.2')
        self.assertNotIn('peers', ip)
        self.assertNotIn('aggressive', ipsec.swanctl_conf(ip, {'CM': ('eth2', '198.18.1.1')}, ACLS))


class TunnelTest(unittest.TestCase):
    def setUp(self):
        self.ip = {}
        ipsec.transform_new(self.ip, 'TS', ['esp-aes', 'esp-sha-hmac'])
        ipsec.transform_mode(self.ip, 'TS', 'transport')
        ipsec.profile_new(self.ip, 'PROF')
        ipsec.profile_cmd(self.ip, 'PROF', ['set', 'transform-set'], ['TS'])
        ipsec.key_set(self.ip, ['K', 'address', '198.18.1.2'])

    def test_profile_round_trip(self):
        ipsec.profile_cmd(self.ip, 'PROF', ['set', 'pfs'], ['group14'])
        lines = ipsec.config_lines(self.ip)
        self.assertIn('crypto ipsec profile PROF\n set transform-set TS\n set pfs group14', '\n'.join(lines))
        again = {}
        rd = ipsec.ConfigReader(again)
        for line in lines:
            if line != '!':
                self.assertTrue(rd.feed(line), line)
        self.assertEqual(again, self.ip)
        with self.assertRaises(ipsec.IpsecError):
            ipsec.profile_cmd(self.ip, 'PROF', ['set', 'transform-set'], ['NOPE'])

    def test_tunnel_commands(self):
        t = {}
        for w in (['source', 'eth2'], ['destination', '198.18.1.2'], ['mode', 'gre', 'ip'], ['protection', 'ipsec', 'profile', 'PROF']):
            ipsec.tunnel_set(t, w)
        self.assertEqual(ipsec.tunnel_lines(t), [' tunnel source eth2', ' tunnel destination 198.18.1.2', ' tunnel protection ipsec profile PROF'])
        ipsec.tunnel_set(t, ['mode', 'ipsec', 'ipv4'])
        self.assertIn(' tunnel mode ipsec ipv4', ipsec.tunnel_lines(t))
        ipsec.tunnel_set(t, ['protection', 'ipsec', 'profile'], negate=True)
        ipsec.tunnel_set(t, ['source'], negate=True)
        self.assertEqual(ipsec.tunnel_lines(t), [' tunnel destination 198.18.1.2', ' tunnel mode ipsec ipv4'])
        for bad in ([], ['source'], ['destination', 'x'], ['mode', 'gre'], ['mode', 'ipip'], ['protection', 'ipsec', 'profile'], ['bogus']):
            with self.assertRaises(ipsec.IpsecError):
                ipsec.tunnel_set({}, bad)

    def test_gre_over_ipsec_uses_transport_and_host_selectors(self):
        conf = ipsec.swanctl_conf(self.ip, {}, {}, {'tunnel0': {'local': '198.18.1.1', 'destination': '198.18.1.2', 'profile': 'PROF'}})
        self.assertIn('mode = transport', conf)
        self.assertIn('local_ts = 198.18.1.1/32', conf)
        self.assertIn('remote_ts = 198.18.1.2/32', conf)
        self.assertNotIn('if_id', conf)
        self.assertIn('start_action = trap', conf)

    def test_vti_uses_tunnel_mode_and_if_id(self):
        conf = ipsec.swanctl_conf(self.ip, {}, {}, {'tunnel1': {'local': '198.18.1.1', 'destination': '198.18.1.2', 'mode': 'ipsec', 'profile': 'PROF'}})
        self.assertIn('mode = tunnel', conf)
        self.assertIn('local_ts = 0.0.0.0/0', conf)
        n = ipsec.tunnel_if_id('tunnel1')
        self.assertTrue(1 <= n < 2 ** 30)
        self.assertIn(f'if_id_in = {n}', conf)
        self.assertNotEqual(ipsec.tunnel_if_id('tunnel1'), ipsec.tunnel_if_id('tunnel2'))

    def test_unprotected_or_incomplete_tunnels_are_ignored(self):
        for t in ({'local': '1.1.1.1', 'destination': '2.2.2.2'}, {'local': '1.1.1.1', 'destination': '2.2.2.2', 'profile': 'NOPE'},
                  {'local': None, 'destination': '2.2.2.2', 'profile': 'PROF'}, {'local': '1.1.1.1', 'profile': 'PROF'}):
            self.assertEqual(ipsec.swanctl_conf(self.ip, {}, {}, {'t0': t}), '')
        self.assertIn('Tunnel0-head-0'.lower(), ipsec.tunnel_entries(self.ip, {'tunnel0': {'local': '1.1.1.1', 'destination': '2.2.2.2', 'profile': 'PROF'}})[0]['map'].lower())


if __name__ == '__main__':
    unittest.main()


class PkiTest(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.old = (ipsec.PKI, ipsec.HTTP)

        def fake_pki(args, files=None):
            self.calls.append(args[0])
            if args[0] == '--gen':
                return '-----BEGIN RSA PRIVATE KEY-----\nKEY\n-----END RSA PRIVATE KEY-----\n'
            if args[0] in ('--self', '--issue'):
                return '-----BEGIN CERTIFICATE-----\nCERT\n-----END CERTIFICATE-----\n'
            if args[0] == '--req':
                return '-----BEGIN CERTIFICATE REQUEST-----\nCSR\n-----END CERTIFICATE REQUEST-----\n'
            if args[0] == '--print':
                return '  subject:  "CN=FNL CA"\n  issuer:   "CN=FNL CA"\n  serial:    01\n             not after  Dec 06 02:55:19 2036, ok\n'
            return ''
        ipsec.PKI = fake_pki
        ipsec.HTTP = lambda method, url, body: ('-----BEGIN CERTIFICATE-----\nCERT\n-----END CERTIFICATE-----\n')

    def tearDown(self):
        ipsec.PKI, ipsec.HTTP = self.old

    def enrolled(self):
        ip = {}
        ipsec.key_generate(ip, ['rsa', 'label', 'K1', 'modulus', '2048'])
        ipsec.block_enter(ip, 'pki-trustpoint', 'TP')
        for path, args in ((('enrollment', 'url'), ['http://10.0.0.1']), (('subject-name',), ['CN=r1']), (('rsakeypair',), ['K1'])):
            ipsec.block_cmd(ip, 'pki-trustpoint', {'name': 'TP'}, path, args)
        ipsec.pki_authenticate(ip, 'TP')
        ipsec.pki_enroll(ip, 'TP')
        return ip

    def test_enrollment_flow(self):
        ip = self.enrolled()
        self.assertTrue(ipsec.trustpoint_ready(ip, 'TP'))
        self.assertEqual(ipsec.default_trustpoint(ip), 'TP')
        self.assertIn('--req', self.calls)
        self.assertIn('--verify', self.calls)

    def test_enroll_needs_steps_in_order(self):
        ip = {}
        ipsec.block_enter(ip, 'pki-trustpoint', 'TP')
        with self.assertRaises(ipsec.IpsecError):
            ipsec.pki_enroll(ip, 'TP')           # url が無い
        ipsec.block_cmd(ip, 'pki-trustpoint', {'name': 'TP'}, ('enrollment', 'url'), ['http://10.0.0.1'])
        with self.assertRaises(ipsec.IpsecError):
            ipsec.pki_enroll(ip, 'TP')           # CA を認証していない
        with self.assertRaises(ipsec.IpsecError):
            ipsec.pki_authenticate(ip, 'NOPE')
        with self.assertRaises(ipsec.IpsecError):
            ipsec.block_cmd(ip, 'pki-trustpoint', {'name': 'TP'}, ('enrollment', 'url'), ['ftp://x'])

    def test_config_round_trip(self):
        ip = self.enrolled()
        ipsec.block_enter(ip, 'pki-server', 'CA1')
        ipsec.block_cmd(ip, 'pki-server', {'name': 'CA1'}, ('issuer-name',), ['CN=FNL', 'CA'])
        ipsec.block_cmd(ip, 'pki-server', {'name': 'CA1'}, ('shutdown',), [], negate=True)
        self.assertTrue(ip['pki']['servers']['CA1']['enabled'])
        lines = ipsec.config_lines(ip)
        text = '\n'.join(lines)
        self.assertIn('crypto pki trustpoint TP', text)
        self.assertIn(' enrollment url http://10.0.0.1', text)
        self.assertIn(' no shutdown', text)
        again = {}
        r = ipsec.ConfigReader(again)
        for line in lines:
            r.feed(line)
        self.assertEqual(again.get('pki'), ip['pki'])

    def test_swanctl_uses_certificates_for_rsa_sig(self):
        ip = self.enrolled()
        ip.update(build())
        ip['pki'] = self.enrolled()['pki']
        ipsec.policy_set(ip, '10', 'authentication', ['rsa-sig'])
        conf = ipsec.swanctl_conf(ip, {'CM': ('eth2', '198.18.1.1')}, ACLS)
        self.assertIn('auth = pubkey', conf)
        self.assertIn('certs = TP.pem', conf)
        self.assertIn('cacerts = TP.pem', conf)
        self.assertNotIn('auth = psk', conf)
        self.assertNotIn('secrets {\n  ike-1', conf)
        files = ipsec.credential_files(ip)
        self.assertEqual(set(files), {'/etc/swanctl/x509/TP.pem', '/etc/swanctl/x509ca/TP.pem', '/etc/swanctl/private/K1.pem'})
        # 証明書が無ければ、動かさない
        ip['pki']['trustpoints']['TP'].pop('cert')
        self.assertEqual(ipsec.swanctl_conf(ip, {'CM': ('eth2', '198.18.1.1')}, ACLS), '')

    def test_ikev2_profile_with_rsa_sig(self):
        ip = self.enrolled()
        for kind, name in (('ikev2-profile', 'PF'),):
            ipsec.block_enter(ip, kind, name)
        ctx = {'name': 'PF'}
        ipsec.block_cmd(ip, 'ikev2-profile', ctx, ('match', 'identity', 'remote', 'address'), ['198.18.1.2', '255.255.255.255'])
        ipsec.block_cmd(ip, 'ikev2-profile', ctx, ('authentication', 'local', 'rsa-sig'), [])
        self.assertIsNone(ipsec.ikev2_for(ip, 'PF'))   # 片方向だけでは使えない
        ipsec.block_cmd(ip, 'ikev2-profile', ctx, ('authentication', 'remote', 'rsa-sig'), [])
        self.assertIsNone(ipsec.ikev2_for(ip, 'PF'))   # trustpoint が無い
        ipsec.block_cmd(ip, 'ikev2-profile', ctx, ('pki', 'trustpoint'), ['TP'])
        self.assertEqual(ipsec.ikev2_for(ip, 'PF')['trustpoint'], 'TP')
        text = '\n'.join(ipsec.config_lines(ip))
        self.assertIn(' authentication local rsa-sig', text)
        self.assertIn(' pki trustpoint TP', text)

    def test_key_commands(self):
        ip = {}
        with self.assertRaises(ipsec.IpsecError):
            ipsec.key_generate(ip, ['dsa'])
        with self.assertRaises(ipsec.IpsecError):
            ipsec.key_generate(ip, ['rsa', 'modulus', '100'])
        ipsec.key_generate(ip, ['rsa'])
        self.assertIn('fnl', ip['pki']['keys'])
        ipsec.key_zeroize(ip, ['rsa', 'label', 'fnl'])
        self.assertNotIn('pki', ip)
        with self.assertRaises(ipsec.IpsecError):
            ipsec.key_zeroize(ip, ['rsa', 'label', 'fnl'])

    def test_ca_sign_needs_running_server(self):
        ip = {}
        ipsec.block_enter(ip, 'pki-server', 'CA1')
        with self.assertRaises(ipsec.IpsecError):
            ipsec.ca_sign(ip, 'CA1', 'csr')
        ipsec.ca_enable(ip, 'CA1')
        self.assertIn('CERTIFICATE', ipsec.ca_sign(ip, 'CA1', 'csr'))
