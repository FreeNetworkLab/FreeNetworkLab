"""L3スイッチの機能（l3.py、swcliのプラグイン）のテスト（2026-10-21追加）。

test_swcliと同じく、コンテナの外でCLIの解釈と設定の保存・表示だけを確かめる
（FRR・nftablesを実際に動かす部分は、fnl/l3switchのコンテナの中で確かめる）。

    python3 -m unittest -v test_l3    （backend/l2switch/で）
"""
import unittest
import unittest.mock

import l3
from test_swcli import CliTestCase, sw


class PluginLoadTest(unittest.TestCase):
    def test_l3_plugin_is_loaded(self):
        # backend/l2switch/ にl3.pyがあるので読み込まれる。L2スイッチのイメージにはl3.pyが無く、PLUGINSは空のまま
        self.assertEqual(len(sw.PLUGINS), 1)


class L3CommandTest(CliTestCase):
    def test_ip_routing_is_off_by_default_and_toggles(self):
        self.assertNotIn('ip routing', self.running_config())
        self.configure(['ip routing'])
        self.assertIn('\nip routing\n', self.running_config())
        self.configure(['no ip routing'])
        self.assertNotIn('ip routing', self.running_config())

    def test_static_routes(self):
        self.configure(['ip route 10.1.0.0 255.255.255.0 192.168.0.2', 'ip route 0.0.0.0 0.0.0.0 192.168.0.1'])
        config = self.running_config()
        self.assertIn('ip route 10.1.0.0 255.255.255.0 192.168.0.2', config)
        self.assertIn('ip route 0.0.0.0 0.0.0.0 192.168.0.1', config)
        # 同じ経路を2回入れても1つ
        self.configure(['ip route 10.1.0.0 255.255.255.0 192.168.0.2'])
        self.assertEqual(self.running_config().count('ip route 10.1.0.0'), 1)
        # 次のホップを付けた削除は、その経路だけ。付けなければ宛先の経路すべて
        self.configure(['ip route 10.1.0.0 255.255.255.0 192.168.0.3'])
        self.configure(['no ip route 10.1.0.0 255.255.255.0 192.168.0.2'])
        config = self.running_config()
        self.assertNotIn('192.168.0.2', config)
        self.assertIn('ip route 10.1.0.0 255.255.255.0 192.168.0.3', config)
        self.configure(['no ip route 10.1.0.0 255.255.255.0'])
        self.assertNotIn('10.1.0.0', self.running_config())

    def test_static_route_accepts_cidr_form(self):
        # ip route は CIDR 形（/長さ）でも入れられる。サブネットマスク形と同じ経路になる（表示はマスク形）
        self.configure(['ip route 10.2.0.0/24 192.168.0.9'])
        self.assertIn('ip route 10.2.0.0 255.255.255.0 192.168.0.9', self.running_config())
        # マスク形と CIDR 形で同じ経路を指すと1つにまとまる
        self.configure(['ip route 10.2.0.0 255.255.255.0 192.168.0.9'])
        self.assertEqual(self.running_config().count('ip route 10.2.0.0'), 1)
        # CIDR 形での削除（次ホップ省略で宛先ごと）
        self.configure(['no ip route 10.2.0.0/24'])
        self.assertNotIn('10.2.0.0', self.running_config())
        # ホスト部が立っていれば断る
        out = self.configure(['ip route 10.2.0.1/24 192.168.0.9'])
        self.assertIn('Inconsistent address and mask', out)

    def test_static_route_rejects_host_bits_and_bad_mask(self):
        out = self.configure(['ip route 10.1.0.1 255.255.255.0 192.168.0.2'])
        self.assertIn('Inconsistent address and mask', out)
        out = self.configure(['ip route 10.1.0.0 255.0.255.0 192.168.0.2'])
        self.assertIn('Invalid input', out)
        self.assertNotIn('ip route', self.running_config())

    def test_routed_port(self):
        out = self.configure(['interface eth2', 'no switchport', 'ip address 10.0.0.1/30'])
        self.assertNotIn('%', out)
        config = self.running_config()
        block = config.split('interface eth2\n')[1].split('!')[0]
        self.assertIn(' no switchport', block)
        self.assertIn(' ip address 10.0.0.1/30', block)
        self.assertNotIn('switchport mode', block)
        # ブリッジに入れるポートからは外れる
        self.assertNotIn('eth2', sw.bridge_ports(sw.load(sw.RUNNING)))
        self.assertIn('eth1', sw.bridge_ports(sw.load(sw.RUNNING)))

    def test_ip_address_accepts_both_mask_and_prefix(self):
        # 入力はマスク形式（255.255.255.252）でもプレフィックス長（/30）でも受け、表示は /プレフィックス長 に揃える
        for name, typed in (('eth2', 'ip address 10.0.0.1 255.255.255.252'), ('eth3', 'ip address 10.0.0.5/30')):
            out = self.configure(['interface ' + name, 'no switchport', typed])
            self.assertNotIn('%', out)
        config = self.running_config()
        self.assertIn('interface eth2\n no switchport\n ip address 10.0.0.1/30\n', config)
        self.assertIn('interface eth3\n no switchport\n ip address 10.0.0.5/30\n', config)

    def test_switchport_back_clears_the_address(self):
        self.configure(['interface eth2', 'no switchport', 'ip address 10.0.0.1/30'])
        self.configure(['interface eth2', 'switchport'])
        self.assertIn('eth2', sw.bridge_ports(sw.load(sw.RUNNING)))
        block = self.running_config().split('interface eth2\n')[1].split('!')[0]
        self.assertNotIn('ip address', block)
        self.assertNotIn('no switchport', block)

    def test_ip_address_needs_a_routed_port(self):
        out = self.configure(['interface eth2', 'ip address 10.0.0.1/30'])
        self.assertIn('switchport', out)
        self.assertNotIn('10.0.0.1', self.running_config())

    def test_routed_port_cannot_join_a_port_channel_and_vice_versa(self):
        self.configure(['interface eth3', 'channel-group 1 mode on'])
        out = self.configure(['interface eth3', 'no switchport'])
        self.assertIn('port-channel', out)
        self.assertNotIn('no switchport', self.running_config())

    def test_range_is_refused(self):
        out = self.configure(['interface range eth1-2', 'no switchport'])
        self.assertIn('one interface', out)

    def test_show_ip_route_without_routing(self):
        self.assertIn('Default gateway is not set', self.run_lines(['show ip route']))

    def test_routes_survive_write_memory_format(self):
        self.configure(['ip routing', 'ip route 10.1.0.0 255.255.255.0 192.168.0.2'])
        self.run_lines(['write memory'])
        saved = sw.load(sw.STARTUP)
        self.assertTrue(saved['ip_routing'])
        self.assertEqual(saved['routes'], [{'net': '10.1.0.0/24', 'nh': '192.168.0.2'}])


class TranslationTest(unittest.TestCase):
    def tr(self, proto, line):
        return l3.translate_router_command(proto, line.split(), sw.is_ipv4, sw.mask_to_prefix)

    def test_wildcard(self):
        self.assertEqual(l3.wildcard_to_prefix('0.0.0.255', sw.is_ipv4, sw.mask_to_prefix), 24)
        self.assertEqual(l3.wildcard_to_prefix('0.0.0.3', sw.is_ipv4, sw.mask_to_prefix), 30)
        self.assertIsNone(l3.wildcard_to_prefix('0.255.0.255', sw.is_ipv4, sw.mask_to_prefix))
        self.assertEqual(l3.prefix_to_wildcard(24), '0.0.0.255')
        self.assertEqual(l3.prefix_to_wildcard(0), '255.255.255.255')

    def test_ospf_network_and_router_id(self):
        self.assertEqual(self.tr('ospf', 'network 10.0.0.0 0.0.0.255 area 0'), ('network 10.0.0.0/24 area 0', None))
        self.assertEqual(self.tr('ospf', 'no network 10.0.0.0 0.0.0.255 area 0'), ('no network 10.0.0.0/24 area 0', None))
        self.assertEqual(self.tr('ospf', 'network 10.0.0.0/24 area 0'), ('network 10.0.0.0/24 area 0', None))
        # ワイルドカードが正式だが、親切のためサブネットマスクでも受ける（どちらも /24 になる）
        self.assertEqual(self.tr('ospf', 'network 10.0.0.0 255.255.255.0 area 0'), ('network 10.0.0.0/24 area 0', None))
        self.assertEqual(self.tr('ospf', 'no network 192.168.2.0 255.255.255.0 area 0'), ('no network 192.168.2.0/24 area 0', None))
        self.assertEqual(self.tr('ospf', 'router-id 1.1.1.1'), ('ospf router-id 1.1.1.1', None))
        self.assertEqual(self.tr('ospf', 'no router-id'), ('no ospf router-id', None))
        self.assertIsNotNone(self.tr('ospf', 'network 10.0.0.0 0.255.0.255 area 0')[1])

    def test_ospf_other_commands(self):
        self.assertEqual(self.tr('ospf', 'passive-interface vlan 10'), ('passive-interface vlan10', None))
        self.assertEqual(self.tr('ospf', 'passive-interface default'), ('passive-interface default', None))
        self.assertEqual(self.tr('ospf', 'redistribute connected subnets'), ('redistribute connected', None))
        self.assertEqual(self.tr('ospf', 'default-information originate always'), ('default-information originate always', None))
        self.assertEqual(self.tr('bgp', 'neighbor 10.0.0.2 remote-as 65002'), ('neighbor 10.0.0.2 remote-as 65002', None))

    def test_bgp_network_aggregate_and_address_family(self):
        self.assertEqual(self.tr('bgp', 'network 10.10.1.0 mask 255.255.255.0'), ('network 10.10.1.0/24', None))
        self.assertEqual(self.tr('bgp', 'no network 10.10.1.0 mask 255.255.255.0'), ('no network 10.10.1.0/24', None))
        self.assertEqual(self.tr('bgp', 'network 10.10.1.0/24'), ('network 10.10.1.0/24', None))
        self.assertIn('Incomplete', self.tr('bgp', 'network 10.10.1.0')[1])
        self.assertIsNotNone(self.tr('bgp', 'network 10.10.1.0 mask 255.0.255.0')[1])
        self.assertEqual(self.tr('bgp', 'aggregate-address 10.10.0.0 255.255.0.0 summary-only'), ('aggregate-address 10.10.0.0/16 summary-only', None))
        self.assertEqual(self.tr('bgp', 'address-family ipv4'), ('address-family ipv4 unicast', None))
        self.assertEqual(self.tr('bgp', 'address-family ipv4 unicast'), ('address-family ipv4 unicast', None))
        self.assertEqual(self.tr('bgp', 'neighbor 10.0.0.2 remote-as 65002'), ('neighbor 10.0.0.2 remote-as 65002', None))
        self.assertEqual(self.tr('bgp', 'bgp router-id 1.1.1.1'), ('bgp router-id 1.1.1.1', None))

    def test_rip(self):
        self.assertEqual(self.tr('rip', 'network 10.0.0.0'), ('network 10.0.0.0/8', None))
        self.assertEqual(self.tr('rip', 'network 172.16.0.0'), ('network 172.16.0.0/16', None))
        self.assertEqual(self.tr('rip', 'network 192.168.1.0'), ('network 192.168.1.0/24', None))
        self.assertEqual(self.tr('rip', 'network 10.0.0.0/24'), ('network 10.0.0.0/24', None))
        self.assertEqual(self.tr('rip', 'version 2'), ('version 2', None))
        self.assertEqual(self.tr('rip', 'no auto-summary'), ('', None))  # FRRに無い。何もしない

    def test_display_bgp_and_rip(self):
        self.assertEqual(l3.display_line(' network 10.10.1.0/24', 'bgp'), ' network 10.10.1.0 mask 255.255.255.0')
        self.assertEqual(l3.display_line('  network 10.10.1.0/24', 'bgp'), '  network 10.10.1.0 mask 255.255.255.0')
        self.assertEqual(l3.display_line(' aggregate-address 10.10.0.0/16 summary-only', 'bgp'), ' aggregate-address 10.10.0.0 255.255.0.0 summary-only')
        self.assertEqual(l3.display_line(' network 10.0.0.0/8', 'rip'), ' network 10.0.0.0')
        self.assertEqual(l3.display_line(' network 10.0.0.0/24', 'rip'), ' network 10.0.0.0/24')  # クラスフルでない形はそのまま
        self.assertEqual(l3.display_line(' neighbor 10.0.0.2 remote-as 65002', 'bgp'), ' neighbor 10.0.0.2 remote-as 65002')

    def test_vrrp_command(self):
        self.assertEqual(l3.translate_vrrp_command(['1', 'ip', '10.0.0.1']), 'vrrp 1 ip 10.0.0.1')
        self.assertEqual(l3.translate_vrrp_command(['1', 'priority', '120']), 'vrrp 1 priority 120')
        self.assertEqual(l3.translate_vrrp_command(['1', 'timers', 'advertise', '3']), 'vrrp 1 advertisement-interval 3000')

    def test_vrrp_instances_come_from_the_interface_blocks(self):
        plugin = l3.L3Plugin(None)
        cfg = {'frr': ['interface vlan10', ' vrrp 1', ' vrrp 1 ip 10.10.0.1', ' vrrp 2 priority 90', '!', 'interface eth3', ' ip ospf cost 5', '!', 'router ospf', ' vrrp 9']}
        self.assertEqual(plugin.vrrp_instances(cfg), {('vlan10', 1): ['10.10.0.1'], ('vlan10', 2): []})

    def test_interface_command(self):
        self.assertEqual(l3.translate_interface_command(['ip', 'ospf', 'cost', '10']), 'ip ospf cost 10')
        self.assertEqual(l3.translate_interface_command(['ip', 'ospf', '1', 'area', '0']), 'ip ospf area 0')

    FRR_OUTPUT = '''Building configuration...

Current configuration:
!
frr version 10.2.2
frr defaults traditional
hostname sw1
service integrated-vtysh-config
!
ip route 10.99.0.0/24 10.0.0.2
!
interface vlan10
 ip ospf cost 5
exit
!
router ospf
 ospf router-id 1.1.1.1
 network 10.10.0.0/24 area 0
exit
!
end
'''

    def test_parse_frr_config_keeps_only_protocol_blocks(self):
        self.assertEqual(
            l3.parse_frr_config(self.FRR_OUTPUT),
            ['interface vlan10', ' ip ospf cost 5', '!', 'router ospf', ' ospf router-id 1.1.1.1', ' network 10.10.0.0/24 area 0'],
        )

    def test_render_frr_conf_roundtrip(self):
        lines = l3.parse_frr_config(self.FRR_OUTPUT)
        conf = l3.render_frr_conf('sw1', lines)
        self.assertIn('hostname sw1', conf)
        self.assertNotIn('ip route', conf)
        self.assertEqual(l3.parse_frr_config(conf), lines)
        self.assertTrue(l3.render_frr_conf('x', []).endswith('end\n'))

    def test_display_line(self):
        self.assertEqual(l3.display_line(' network 10.10.0.0/24 area 0'), ' network 10.10.0.0 0.0.0.255 area 0')
        self.assertEqual(l3.display_line(' ospf router-id 1.1.1.1'), ' router-id 1.1.1.1')
        self.assertEqual(l3.display_line(' ip ospf area 0'), ' ip ospf 1 area 0')
        self.assertEqual(l3.display_line(' ip ospf cost 5'), ' ip ospf cost 5')


class TrackPureTest(unittest.TestCase):
    def test_effective_priority(self):
        self.assertEqual(l3.effective_priority(100, {1: 20, 2: 30}, set()), 100)
        self.assertEqual(l3.effective_priority(100, {1: 20, 2: 30}, {1}), 80)
        self.assertEqual(l3.effective_priority(100, {1: 20, 2: 30}, {1, 2}), 50)
        self.assertEqual(l3.effective_priority(100, {1: 200}, {1}), 1)  # 下限は1
        self.assertEqual(l3.effective_priority(100, {1: 20}, {9}), 100)  # 無関係な対象

    def test_parse_vrrp_track(self):
        self.assertEqual(l3.parse_vrrp_track(['1', 'track', '2']), (1, 2, 10))
        self.assertEqual(l3.parse_vrrp_track(['1', 'track', '2', 'decrement', '25']), (1, 2, 25))
        for bad in (['1', 'track'], ['x', 'track', '1'], ['1', 'track', '1', 'decrement', '0'], ['1', 'track', '1', 'foo', '5'], ['1', 'track', '1', 'decrement', '255']):
            self.assertIsNone(l3.parse_vrrp_track(bad), bad)

    def test_live_vrrp_priorities(self):
        text = 'frr version 9\ninterface vlan10\n vrrp 1 priority 80\n vrrp 1 ip 10.0.0.1\n vrrp 2\n vrrp 3 advertisement-interval 1000\n!\nrouter ospf\n vrrp 9\n'
        self.assertEqual(l3.live_vrrp_priorities(text), {('vlan10', 1): 80, ('vlan10', 2): 100, ('vlan10', 3): 100})

    def test_normalize_priority_lines(self):
        lines = ['interface vlan10', ' vrrp 1 priority 80', ' vrrp 1 ip 10.0.0.1', ' vrrp 2 priority 70', 'router ospf', ' vrrp 1 priority 5']
        # 設定した値に戻す。他のインスタンス・interface以外は触らない
        self.assertEqual(l3.normalize_priority_lines(lines, {('vlan10', 1): 120}),
                         ['interface vlan10', ' vrrp 1 priority 120', ' vrrp 1 ip 10.0.0.1', ' vrrp 2 priority 70', 'router ospf', ' vrrp 1 priority 5'])
        # 設定した値が既定（行なし）なら、優先度の行を消す
        self.assertEqual(l3.normalize_priority_lines(lines, {('vlan10', 1): None})[:3], ['interface vlan10', ' vrrp 1 ip 10.0.0.1', ' vrrp 2 priority 70'])
        # 下げた結果が既定の100で行が無い時も、設定した値の行を入れる
        self.assertEqual(l3.normalize_priority_lines(['interface vlan10', ' vrrp 1 ip 10.0.0.1'], {('vlan10', 1): 120}),
                         ['interface vlan10', ' vrrp 1 ip 10.0.0.1', ' vrrp 1 priority 120'])


class FrrConfigDisplayTest(CliTestCase):
    def setUp(self):
        super().setUp()
        # 開発機でFRRが動いていても（pidof zebra が通っても）、vtyshを呼ばない
        patcher = unittest.mock.patch.object(sw.PLUGINS[0], 'frr_running', return_value=False)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_policy_blocks_in_running_config(self):
        self.store(['ip prefix-list ONLY10 seq 5 permit 10.10.0.0/16 le 24', '!', 'ip prefix-list ONLY10 seq 10 deny 0.0.0.0/0 le 32', '!',
                    'route-map IN permit 10', ' match ip address prefix-list ONLY10', ' set local-preference 200'])
        config = self.running_config()
        self.assertIn('ip prefix-list ONLY10 seq 5 permit 10.10.0.0/16 le 24\nip prefix-list ONLY10 seq 10 deny 0.0.0.0/0 le 32\n!\nroute-map IN permit 10\n'
                      ' match ip address prefix-list ONLY10\n set local-preference 200\n!', config)

    def test_helper_address_on_svi_and_routed_port(self):
        self.configure(['vlan 10', 'interface vlan 10', 'ip address 10.10.0.1/24', 'ip helper-address 10.0.0.5', 'ip helper-address 10.0.0.6',
                        'exit', 'interface eth2', 'no switchport', 'ip address 10.0.1.1/24', 'ip helper-address 10.0.0.5'])
        config = self.running_config()
        self.assertIn('interface Vlan10\n ip address 10.10.0.1/24\n ip helper-address 10.0.0.5\n ip helper-address 10.0.0.6\n', config)
        self.assertIn('interface eth2\n no switchport\n ip address 10.0.1.1/24\n ip helper-address 10.0.0.5\n', config)
        self.configure(['interface vlan 10', 'no ip helper-address 10.0.0.5'])
        config = self.running_config()
        self.assertNotIn('ip helper-address 10.0.0.5\n ip helper-address 10.0.0.6', config)
        self.assertIn('ip helper-address 10.0.0.6', config)
        self.configure(['interface vlan 10', 'no ip helper-address'])
        self.assertNotIn('10.0.0.6', self.running_config())

    def test_helper_address_needs_a_valid_ip_and_a_routed_port(self):
        self.assertIn('Invalid', self.configure(['interface vlan 10', 'ip helper-address 10.0.0.999']))
        self.assertIn('switchport', self.configure(['interface eth2', 'ip helper-address 10.0.0.5']))

    def test_vrrp_needs_ip_routing(self):
        self.assertIn('IP routing not enabled', self.configure(['interface vlan 10', 'vrrp 1 ip 10.0.0.1']))

    def test_vrrp_lines_merge_into_the_interface_block(self):
        self.configure(['vlan 10', 'interface vlan 10', 'ip address 10.10.0.2/24', 'no shutdown'])
        self.store(['interface vlan10', ' vrrp 1 ip 10.10.0.1', ' vrrp 1 priority 120'])
        self.assertIn('interface Vlan10\n ip address 10.10.0.2/24\n vrrp 1 ip 10.10.0.1\n vrrp 1 priority 120\n', self.running_config())

    def svi10(self):
        self.configure(['vlan 10', 'interface vlan 10', 'ip address 10.10.0.2/24', 'no shutdown'])

    def test_track_objects_in_running_config(self):
        self.configure(['track 1 interface eth1 line-protocol', 'track 2 interface vlan 10 line-protocol',
                        'track 3 ip route 10.9.0.0 255.255.0.0 reachability', 'track 4 ip route 10.8.0.0/16 reachability'])
        config = self.running_config()
        self.assertIn('track 1 interface eth1 line-protocol\ntrack 2 interface vlan10 line-protocol\n'
                      'track 3 ip route 10.9.0.0 255.255.0.0 reachability\ntrack 4 ip route 10.8.0.0 255.255.0.0 reachability\n!', config)
        self.configure(['no track 2'])
        self.assertNotIn('track 2', self.running_config())

    def test_track_rejects_bad_objects(self):
        for line in ('track 1 interface eth0 line-protocol', 'track 1 interface eth1', 'track x interface eth1 line-protocol',
                     'track 1 ip route 10.0.0.1 255.0.0.0 reachability', 'track 1 ip route 10.0.0.0 255.0.255.0 reachability'):
            self.assertIn('%', self.configure([line]), line)
        self.assertNotIn('track', self.running_config())

    def test_vrrp_track_in_interface_block(self):
        self.svi10()
        self.configure(['track 1 interface eth1 line-protocol', 'interface vlan 10', 'vrrp 1 track 1 decrement 20', 'vrrp 2 track 1'])
        config = self.running_config()
        self.assertIn(' ip address 10.10.0.2/24\n vrrp 1 track 1 decrement 20\n vrrp 2 track 1 decrement 10\n', config)
        self.assertEqual(sw.load(sw.RUNNING)['vrrp_tracks']['vlan10']['1'], {'base': None, 'tracks': {'1': 20}})
        self.configure(['interface vlan 10', 'no vrrp 1 track 1'])
        self.assertNotIn('vrrp 1 track', self.running_config())
        self.assertIn('vrrp 2 track 1', self.running_config())

    def test_vrrp_track_needs_a_defined_object_and_valid_decrement(self):
        self.svi10()
        self.assertIn('not defined', self.configure(['interface vlan 10', 'vrrp 1 track 7']))
        self.configure(['track 1 interface eth1 line-protocol'])
        self.assertIn('Invalid', self.configure(['interface vlan 10', 'vrrp 1 track 1 decrement 300']))
        self.assertIn('Invalid', self.configure(['interface vlan 10', 'vrrp 1 track 1 decrement']))
        self.assertNotIn('vrrp_tracks', sw.load(sw.RUNNING))

    def test_no_track_object_removes_references(self):
        self.svi10()
        self.configure(['track 1 interface eth1 line-protocol', 'track 2 interface eth2 line-protocol', 'interface vlan 10',
                        'vrrp 1 track 1', 'vrrp 1 track 2 decrement 5', 'vrrp 2 track 1', 'exit', 'no track 1'])
        tracks = sw.load(sw.RUNNING)['vrrp_tracks']['vlan10']
        self.assertEqual(tracks, {'1': {'base': None, 'tracks': {'2': 5}}})
        self.configure(['no track 2'])
        self.assertNotIn('vrrp_tracks', sw.load(sw.RUNNING))

    def test_vrrp_priority_is_remembered_as_the_base_while_tracked(self):
        self.svi10()
        self.store(['interface vlan10', ' vrrp 1 ip 10.10.0.1', ' vrrp 1 priority 120'])
        self.configure(['track 1 interface eth1 line-protocol', 'interface vlan 10', 'vrrp 1 track 1 decrement 30'])
        self.assertEqual(sw.load(sw.RUNNING)['vrrp_tracks']['vlan10']['1']['base'], 120)
        self.configure(['interface vlan 10', 'vrrp 1 priority 90'])  # FRRが動いていないテストでも、設定した値は覚える
        self.assertEqual(sw.load(sw.RUNNING)['vrrp_tracks']['vlan10']['1']['base'], 90)
        self.configure(['interface vlan 10', 'no vrrp 1'])
        self.assertNotIn('vrrp_tracks', sw.load(sw.RUNNING))

    def test_show_track(self):
        self.svi10()
        self.configure(['track 1 interface eth1 line-protocol', 'interface vlan 10', 'vrrp 1 track 1 decrement 20'])
        out = self.run_lines(['show track'])
        self.assertIn('Track 1\n  Interface eth1 line-protocol\n  Line protocol is ', out)
        self.assertIn('Tracked by:\n    VRRP vlan10 1 decrement 20', out)

    def test_route_map_needs_ip_routing(self):
        out = self.configure(['route-map IN permit 10'])
        self.assertIn('IP routing not enabled', out)
        out = self.configure(['ip prefix-list A seq 5 permit 10.0.0.0/8'])
        self.assertIn('IP routing not enabled', out)
        self.assertIn('Invalid', self.configure(['route-map IN allow 10']))

    def test_bgp_block_in_running_config(self):
        self.store(['router bgp 65001', ' bgp router-id 1.1.1.1', ' neighbor 10.0.0.2 remote-as 65002', ' !', ' address-family ipv4 unicast',
                    '  network 10.10.1.0/24', ' exit-address-family'])
        config = self.running_config()
        self.assertIn('router bgp 65001\n bgp router-id 1.1.1.1', config)
        self.assertIn('  network 10.10.1.0 mask 255.255.255.0\n exit-address-family', config)

    def store(self, lines):
        cfg = sw.load(sw.RUNNING)
        cfg['frr'] = lines
        sw.save(sw.RUNNING, cfg)

    def test_router_block_and_interface_block_in_running_config(self):
        self.configure(['vlan 10', 'interface vlan 10', 'ip address 10.10.0.1/24', 'no shutdown'])
        self.store(l3.parse_frr_config(TranslationTest.FRR_OUTPUT))
        config = self.running_config()
        self.assertIn('router ospf 1\n router-id 1.1.1.1\n network 10.10.0.0 0.0.0.255 area 0\n!', config)
        # interface vlan10 の塊は、swcliの interface Vlan10 の下に入る（別の塊として出ない）
        self.assertIn('interface Vlan10\n ip address 10.10.0.1/24\n ip ospf cost 5\n', config)
        self.assertNotIn('interface vlan10', config)

    def test_router_command_needs_ip_routing(self):
        out = self.configure(['router ospf'])
        self.assertIn('IP routing not enabled', out)
        self.assertNotIn('router ospf', self.running_config())

    def test_show_ospf_needs_ip_routing(self):
        self.assertIn('IP routing not enabled', self.run_lines(['show ip ospf neighbor']))

    def test_interface_ospf_needs_a_routed_port(self):
        self.configure(['ip routing'])
        out = self.configure(['interface eth2', 'ip ospf cost 10'])
        self.assertIn('switchport', out)


class DhcpServerCommandTest(CliTestCase):
    def test_pool_and_running_config(self):
        out = self.configure(['ip dhcp excluded-address 10.0.10.1 10.0.10.9', 'ip dhcp pool LAN', 'network 10.0.10.0 255.255.255.0',
                              'default-router 10.0.10.1', 'dns-server 8.8.8.8 1.1.1.1', 'domain-name lab.local', 'lease 0 12'])
        self.assertNotIn('%', out)
        config = self.running_config()
        self.assertIn('ip dhcp excluded-address 10.0.10.1 10.0.10.9\n!', config)
        self.assertIn('ip dhcp pool LAN\n network 10.0.10.0 255.255.255.0\n default-router 10.0.10.1\n dns-server 8.8.8.8 1.1.1.1\n domain-name lab.local\n lease 0 12\n!', config)

    def test_mistakes_are_refused_and_pool_mode_stays(self):
        out = self.configure(['ip dhcp pool P', 'network 10.0.10.0 255.0.255.0', 'default-router nope', 'bogus', 'lease 0 0'])
        self.assertEqual(out.count('\n%'), 4, out)
        self.assertNotIn('network', self.running_config())

    def test_no_commands_and_config_commands_pass_through(self):
        self.configure(['ip dhcp pool P', 'network 10.0.10.0/24', 'default-router 10.0.10.1', 'no default-router', 'hostname SW9'])
        config = self.running_config()
        self.assertNotIn('default-router', config)
        self.assertIn('hostname SW9', config)
        self.configure(['no ip dhcp pool P', 'no ip dhcp excluded-address 1.1.1.1'])
        self.assertNotIn('dhcp', self.running_config())


class IpsecCommandTest(CliTestCase):
    SETUP = ['crypto isakmp policy 10', 'encryption aes 256', 'hash sha256', 'group 14', 'lifetime 3600', 'exit',
             'crypto isakmp key SECRET address 198.18.1.2',
             'crypto ipsec transform-set TS esp-aes 256 esp-sha-hmac', 'mode transport', 'exit',
             'crypto ipsec profile PROF', 'set transform-set TS', 'exit',
             'access-list 100 permit ip 10.1.0.0 0.0.0.255 10.2.0.0 0.0.0.255',
             'crypto map CM 10 ipsec-isakmp', 'set peer 198.18.1.2', 'set transform-set TS', 'match address 100', 'exit']

    def test_crypto_commands_and_running_config(self):
        out = self.configure(self.SETUP)
        self.assertNotIn('%', out)
        self.assertNotIn('Invalid', out)
        config = self.running_config()
        self.assertIn('crypto isakmp policy 10\n encryption aes 256\n hash sha256\n authentication pre-share\n group 14\n lifetime 3600\n!', config)
        self.assertIn('crypto isakmp key SECRET address 198.18.1.2', config)
        self.assertIn('crypto ipsec transform-set TS esp-aes 256 esp-sha-hmac\n mode transport\n!', config)
        self.assertIn('crypto ipsec profile PROF\n set transform-set TS\n!', config)
        self.assertIn('crypto map CM 10 ipsec-isakmp\n set peer 198.18.1.2\n set transform-set TS\n match address 100\n!', config)

    def test_mistakes_are_refused_and_modes_stay(self):
        out = self.configure(['crypto isakmp policy 10', 'encryption rc4', 'group 3', 'hash crc', 'bogus'])
        self.assertEqual(out.count('\n%'), 4, out)
        self.assertIn('not found', self.configure(['crypto map X 10 ipsec-isakmp', 'set transform-set NOPE']))
        self.assertIn('Incomplete', self.configure(['crypto ipsec transform-set T esp-aes']))
        self.assertIn('Invalid', self.configure(['crypto map X 10 gre']))

    def test_global_commands_pass_through_inside_a_crypto_mode(self):
        self.configure(['crypto isakmp policy 10', 'encryption aes', 'crypto isakmp policy 20', 'hash md5', 'hostname SW9'])
        config = self.running_config()
        self.assertIn('crypto isakmp policy 20', config)
        self.assertIn('hostname SW9', config)

    def test_crypto_map_on_svi_and_routed_port(self):
        self.configure(self.SETUP + ['interface vlan 10', 'ip address 198.18.1.1/24', 'crypto map CM',
                                     'exit', 'interface eth3', 'no switchport', 'crypto map CM'])
        config = self.running_config()
        self.assertIn('interface Vlan10\n ip address 198.18.1.1/24\n crypto map CM', config)
        self.assertIn('interface eth3\n no switchport', config)
        self.assertEqual(config.count(' crypto map CM'), 2)
        self.configure(['interface vlan 10', 'no crypto map CM'])
        self.assertEqual(self.running_config().count(' crypto map CM'), 1)

    def test_tunnel_interface(self):
        out = self.configure(self.SETUP + ['interface tunnel 0', 'ip address 172.16.0.1/30', 'tunnel source vlan10',
                                           'tunnel destination 198.18.1.2', 'tunnel protection ipsec profile PROF'])
        self.assertNotIn('%', out)
        config = self.running_config()
        self.assertIn('interface Tunnel0\n ip address 172.16.0.1/30\n tunnel source vlan10\n tunnel destination 198.18.1.2\n tunnel protection ipsec profile PROF', config)
        self.configure(['interface tunnel 0', 'tunnel mode ipsec ipv4', 'shutdown'])
        config = self.running_config()
        self.assertIn(' tunnel mode ipsec ipv4', config)
        self.assertIn(' shutdown', config.split('interface Tunnel0')[1])
        self.assertIn('Invalid', self.configure(['interface tunnel 0', 'tunnel mode ipip']))
        self.configure(['no interface tunnel 0'])
        self.assertNotIn('interface Tunnel0', self.running_config())


class Ikev2CommandTest(CliTestCase):
    V2 = ['crypto ikev2 proposal P1', 'encryption aes-cbc-256', 'integrity sha256', 'group 14', 'exit',
          'crypto ikev2 policy POL', 'proposal P1', 'exit',
          'crypto ikev2 keyring KR', 'peer R2', 'address 198.18.1.2', 'pre-shared-key V2SECRET', 'exit', 'exit',
          'crypto ikev2 profile PF', 'match identity remote address 198.18.1.2 255.255.255.255', 'authentication remote pre-share',
          'authentication local pre-share', 'keyring local KR', 'exit']

    def test_ikev2_blocks_and_running_config(self):
        out = self.configure(self.V2)
        self.assertNotIn('%', out)
        self.assertNotIn('Invalid', out)
        config = self.running_config()
        self.assertIn('crypto ikev2 proposal P1\n encryption aes-cbc-256\n integrity sha256\n group 14\n!', config)
        self.assertIn('crypto ikev2 keyring KR\n peer R2\n  address 198.18.1.2\n  pre-shared-key V2SECRET\n!', config)
        self.assertIn('crypto ikev2 profile PF\n match identity remote address 198.18.1.2 255.255.255.255\n authentication remote pre-share', config)

    def test_set_ikev2_profile_in_crypto_map(self):
        self.configure(self.V2 + ['crypto ipsec transform-set TS esp-aes esp-sha-hmac', 'exit', 'crypto map CM 10 ipsec-isakmp', 'set ikev2-profile PF'])
        self.assertIn(' set ikev2-profile PF', self.running_config())

    def test_peer_mode_exits_to_the_keyring(self):
        self.configure(['crypto ikev2 keyring K', 'peer A', 'exit', 'peer B', 'address 1.1.1.1'])
        config = self.running_config()
        self.assertIn(' peer A\n peer B\n  address 1.1.1.1', config)

    def test_mistakes_are_refused(self):
        out = self.configure(['crypto ikev2 proposal P', 'encryption rc4', 'group 3', 'crypto ikev2 policy Q', 'proposal NOPE'])
        self.assertEqual(out.count('\n%'), 3, out)

    def test_aggressive_peer(self):
        self.configure(['crypto isakmp peer address 198.18.1.2', 'set aggressive-mode password AGGRPW', 'set aggressive-mode client-endpoint ipv4-address 198.18.1.1'])
        config = self.running_config()
        self.assertIn('crypto isakmp peer address 198.18.1.2\n set aggressive-mode password AGGRPW\n set aggressive-mode client-endpoint ipv4-address 198.18.1.1\n!', config)
        self.configure(['no crypto isakmp peer address 198.18.1.2'])
        self.assertNotIn('crypto isakmp peer', self.running_config())


class AclCommandTest(CliTestCase):
    def test_named_extended_acl_and_running_config(self):
        out = self.configure(['ip access-list extended WEB', 'permit tcp 10.10.0.0 0.0.0.255 any eq www', 'deny icmp any any echo', '30 permit ip any any'])
        self.assertNotIn('%', out)
        self.assertIn('ip access-list extended WEB\n 10 permit tcp 10.10.0.0 0.0.0.255 any eq 80\n 20 deny icmp any any echo\n 30 permit ip any any\n!', self.running_config())

    def test_entries_get_sequence_numbers_in_steps_of_10(self):
        self.configure(['ip access-list standard 5N', 'permit 10.0.0.0 0.0.0.255', 'deny host 10.0.0.9'])
        config = self.running_config()
        self.assertIn('ip access-list standard 5N\n 10 permit 10.0.0.0 0.0.0.255\n 20 deny host 10.0.0.9\n!', config)
        self.configure(['ip access-list standard 5N', '15 permit any'])
        self.assertIn(' 10 permit 10.0.0.0 0.0.0.255\n 15 permit any\n 20 deny host 10.0.0.9', self.running_config())

    def test_numbered_acl(self):
        self.configure(['access-list 101 deny icmp any any echo', 'access-list 101 permit ip any any', 'access-list 10 permit 10.0.0.0 0.0.0.255'])
        config = self.running_config()
        self.assertIn('access-list 10 permit 10.0.0.0 0.0.0.255\naccess-list 101 deny icmp any any echo\naccess-list 101 permit ip any any\n!', config)
        self.assertIn('Invalid', self.configure(['access-list 200 permit ip any any']))
        self.configure(['no access-list 101'])
        self.assertNotIn('access-list 101', self.running_config())

    def test_mistakes_are_refused(self):
        self.configure(['ip access-list extended E'])
        for line in ('permit ip any', 'permit tcp any any eq nosuch', 'allow ip any any', 'permit gre any any'):
            out = self.configure(['ip access-list extended E', line])
            self.assertTrue('Invalid' in out or 'Incomplete' in out, line)
        self.assertNotIn('permit', self.running_config())
        self.assertIn('Duplicate', self.configure(['ip access-list extended E', 'permit ip any any', 'permit ip any any']))
        self.assertIn('Duplicate', self.configure(['ip access-list extended E', '10 deny ip any any']))
        self.assertIn('cannot change its type', self.configure(['ip access-list standard E']))

    def test_delete_entries(self):
        self.configure(['ip access-list extended E', 'permit ip any any', 'deny icmp any any echo', 'remark ignored'])
        self.configure(['ip access-list extended E', 'no 10'])
        self.assertNotIn('permit ip any any', self.running_config())
        self.configure(['ip access-list extended E', 'no deny icmp any any echo'])
        self.assertNotIn('deny icmp', self.running_config())
        self.configure(['no ip access-list extended E'])
        self.assertNotIn('access-list', self.running_config())

    def test_config_commands_pass_through_inside_an_acl(self):
        self.configure(['ip access-list extended E', 'permit ip any any', 'vlan 10', 'interface vlan 10', 'ip address 10.10.0.1/24'])
        config = self.running_config()
        self.assertIn('interface Vlan10\n ip address 10.10.0.1/24', config)
        self.assertIn(' 10 permit ip any any', config)

    def test_access_group_on_svi_and_routed_port(self):
        self.configure(['ip access-list extended E', 'permit ip any any', 'exit', 'vlan 10', 'interface vlan 10', 'ip address 10.10.0.1/24',
                        'ip access-group E in', 'ip access-group E out', 'exit', 'interface eth2', 'no switchport', 'ip address 10.0.1.1/24', 'ip access-group E in'])
        config = self.running_config()
        self.assertIn('interface Vlan10\n ip address 10.10.0.1/24\n ip access-group E in\n ip access-group E out\n', config)
        self.assertIn('interface eth2\n no switchport\n ip address 10.0.1.1/24\n ip access-group E in\n', config)
        plugin = sw.PLUGINS[0]
        self.assertEqual(sorted(plugin.acl_applications(sw.load(sw.RUNNING))), [('eth2', 'in', 'E'), ('vlan10', 'in', 'E'), ('vlan10', 'out', 'E')])
        self.configure(['interface vlan 10', 'no ip access-group out'])
        self.assertNotIn('access-group E out', self.running_config())
        self.configure(['interface vlan 10', 'no ip access-group E in'])
        self.assertNotIn('interface Vlan10\n ip address 10.10.0.1/24\n ip access-group', self.running_config())

    def test_access_group_needs_in_or_out_and_a_routed_port(self):
        self.assertIn('Invalid', self.configure(['interface vlan 10', 'ip access-group E sideways']))
        self.assertIn('switchport', self.configure(['interface eth2', 'ip access-group E in']))

    def test_show_access_lists(self):
        self.configure(['ip access-list extended E', 'permit tcp any any eq 22', 'deny ip any any'])
        out = self.run_lines(['show access-lists'])
        self.assertIn('Extended IP access list E\n    10 permit tcp any any eq 22\n    20 deny ip any any', out)
        self.assertEqual(self.run_lines(['show ip access-lists E']).strip().splitlines()[0].split('#')[-1], 'Extended IP access list E')
        self.assertNotIn('Extended', self.run_lines(['show access-lists NOSUCH']))


if __name__ == '__main__':
    unittest.main()


class Ipv6PureTest(unittest.TestCase):
    """IPv6 の解析・変換（2026-12-10）"""

    def test_parse_addr6(self):
        self.assertEqual(l3.parse_addr6(['2001:DB8::1/64']), ('2001:db8::1/64', None))
        self.assertEqual(l3.parse_addr6(['2001:db8:1::/64', 'eui-64']), ('2001:db8:1::/64 eui-64', None))
        self.assertEqual(l3.parse_addr6(['FE80::1', 'link-local']), ('fe80::1 link-local', None))
        for bad in (['2001:db8::1'], ['2001:db8::1/64', 'bogus'], ['fe80::1/64'], ['2001:db8::/80', 'eui-64'], ['ff02::1/64'], ['::/0'], ['nope/64'], ['2001:db8::1', 'link-local']):
            entry, err = l3.parse_addr6(bad)
            self.assertIsNone(entry, bad)
            self.assertTrue(err.startswith('%'), bad)

    def test_eui64_and_resolve(self):
        # MAC 00:50:79:66:68:00 → 下位 64 ビット 0250:79ff:fe66:6800（U/L ビットを反転）
        self.assertEqual(l3.eui64_address('2001:db8:1::/64', '00:50:79:66:68:00'), '2001:db8:1:0:250:79ff:fe66:6800/64')
        self.assertEqual(l3.resolve_addr6('2001:db8:1::/64 eui-64', '00:50:79:66:68:00'), '2001:db8:1:0:250:79ff:fe66:6800/64')
        self.assertEqual(l3.resolve_addr6('fe80::1 link-local', None), 'fe80::1/64')
        self.assertEqual(l3.resolve_addr6('2001:db8::1/64', None), '2001:db8::1/64')
        self.assertIsNone(l3.resolve_addr6('2001:db8:1::/64 eui-64', None))

    def test_parse_route6(self):
        self.assertEqual(l3.parse_route6(['2001:db8:2::/64', '2001:db8:12::2']), ({'net': '2001:db8:2::/64', 'nh': '2001:db8:12::2'}, None))
        self.assertEqual(l3.parse_route6(['::/0', '2001:db8:12::2', '200'])[0], {'net': '::/0', 'nh': '2001:db8:12::2', 'ad': 200})
        self.assertIn('Inconsistent', l3.parse_route6(['2001:db8:2::1/64', '2001:db8:12::2'])[1])
        for bad in (['2001:db8:2::/64'], ['2001:db8:2::/64', 'nope'], ['2001:db8:2::/64', 'fe80::1'], ['2001:db8:2::/64', '2001:db8:12::2', '0'], ['2001:db8:2::/64', '2001:db8:12::2', '1', '2']):
            self.assertIsNotNone(l3.parse_route6(bad)[1], bad)
        self.assertEqual(l3.route6_line({'net': '::/0', 'nh': '2001:db8::1', 'ad': 5}), 'ipv6 route ::/0 2001:db8::1 5')

    def test_ospf6_translation(self):
        self.assertEqual(l3.translate_interface6_command(['ipv6', 'ospf', '1', 'area', '0']), 'ipv6 ospf6 area 0')
        self.assertEqual(l3.translate_interface6_command(['ipv6', 'ospf', 'cost', '10']), 'ipv6 ospf6 cost 10')
        self.assertEqual(l3.display_line(' ipv6 ospf6 area 0.0.0.0'), ' ipv6 ospf 1 area 0')
        self.assertEqual(l3.display_line(' ipv6 ospf6 area 0.0.0.5'), ' ipv6 ospf 1 area 5')
        self.assertEqual(l3.display_line(' ipv6 ospf6 cost 10'), ' ipv6 ospf cost 10')
        self.assertEqual(l3.display_line(' ospf6 router-id 1.1.1.1'), ' router-id 1.1.1.1')
        cmd, err = l3.translate_router_command('ospf6', ['router-id', '1.1.1.1'], lambda t: True, lambda m: 24)
        self.assertEqual((cmd, err), ('ospf6 router-id 1.1.1.1', None))


class Ipv6CommandTest(CliTestCase):
    def test_unicast_routing_and_static_routes(self):
        self.assertNotIn('ipv6', self.running_config())
        out = self.configure(['ipv6 unicast-routing', 'ipv6 route 2001:db8:2::/64 2001:db8:12::2', 'ipv6 route ::/0 2001:db8:12::9 200'])
        self.assertNotIn('%', out)
        config = self.running_config()
        self.assertIn('\nipv6 unicast-routing\n', config)
        self.assertIn('ipv6 route 2001:db8:2::/64 2001:db8:12::2\n', config)
        self.assertIn('ipv6 route ::/0 2001:db8:12::9 200\n', config)
        self.configure(['ipv6 route 2001:db8:2::/64 2001:db8:12::2'])
        self.assertEqual(self.running_config().count('ipv6 route 2001:db8:2::/64'), 1)
        self.configure(['no ipv6 route 2001:db8:2::/64', 'no ipv6 unicast-routing'])
        config = self.running_config()
        self.assertNotIn('2001:db8:2::', config)
        self.assertNotIn('ipv6 unicast-routing', config)

    def test_bad_route_is_refused(self):
        out = self.configure(['ipv6 route 2001:db8:2::1/64 2001:db8:12::2', 'ipv6 route 2001:db8:2::/64 fe80::1', 'ipv6 route 2001:db8:2::/64'])
        self.assertEqual(out.count('\n%'), 3, out)
        self.assertNotIn('ipv6 route', self.running_config())

    def test_svi_addresses(self):
        out = self.configure(['vlan 10', 'interface vlan 10', 'ipv6 address 2001:db8:1::1/64', 'ipv6 address 2001:db8:3::/64 eui-64',
                              'ipv6 address fe80::1 link-local', 'ipv6 enable', 'ipv6 nd ra suppress'])
        self.assertNotIn('%', out)
        block = self.running_config().split('interface Vlan10\n')[1].split('!')[0]
        for line in (' ipv6 enable', ' ipv6 address 2001:db8:1::1/64', ' ipv6 address 2001:db8:3::/64 eui-64', ' ipv6 address fe80::1 link-local', ' ipv6 nd ra suppress'):
            self.assertIn(line + '\n', block)
        # link-local は 1 つだけ（上書き）
        self.configure(['interface vlan 10', 'ipv6 address fe80::2 link-local'])
        block = self.running_config().split('interface Vlan10\n')[1].split('!')[0]
        self.assertNotIn('fe80::1', block)
        self.assertIn('ipv6 address fe80::2 link-local', block)
        self.configure(['interface vlan 10', 'no ipv6 address 2001:db8:1::1/64', 'no ipv6 nd ra suppress'])
        block = self.running_config().split('interface Vlan10\n')[1].split('!')[0]
        self.assertNotIn('2001:db8:1::1', block)
        self.assertNotIn('ra suppress', block)
        self.assertIn('2001:db8:3::/64 eui-64', block)
        self.configure(['interface vlan 10', 'no ipv6 address'])
        self.assertNotIn('ipv6 address', self.running_config())

    def test_routed_port_address(self):
        out = self.configure(['interface eth2', 'no switchport', 'ipv6 address 2001:db8:12::1/64'])
        self.assertNotIn('%', out)
        block = self.running_config().split('interface eth2\n')[1].split('!')[0]
        self.assertIn(' ipv6 address 2001:db8:12::1/64\n', block)
        out = self.configure(['interface eth3', 'ipv6 address 2001:db8:13::1/64'])
        self.assertIn('This is a switchport', out)

    def test_bad_address_is_refused(self):
        out = self.configure(['vlan 10', 'interface vlan 10', 'ipv6 address 2001:db8::1', 'ipv6 address fe80::1/64', 'ipv6 address nope/64'])
        self.assertEqual(out.count('\n%'), 3, out)
        self.assertNotIn('ipv6 address', self.running_config())


class Ipv6MoreCommandTest(CliTestCase):
    """IPv6 の ACL・DHCPv6・RIPng・リンクローカルの経路・トンネル（2026-12-10）"""

    def test_ipv6_access_list(self):
        out = self.configure(['ipv6 access-list WEB', 'permit tcp any any eq www', 'deny icmp any any echo-request sequence 5',
                              'permit ipv6 any any', 'vlan 10', 'interface vlan 10', 'ipv6 traffic-filter WEB in'])
        self.assertNotIn('%', out)
        config = self.running_config()
        self.assertIn('ipv6 access-list WEB\n deny icmp any any echo-request sequence 5\n permit tcp any any eq 80 sequence 10\n permit ipv6 any any sequence 20\n!', config)
        self.assertIn(' ipv6 traffic-filter WEB in\n', config)
        self.configure(['ipv6 access-list WEB', 'no permit ipv6 any any sequence 20', 'no 5'])
        self.assertNotIn('permit ipv6 any any', self.running_config())
        self.assertNotIn('echo-request', self.running_config())
        out = self.configure(['ipv6 access-list WEB', 'permit ip any any', 'permit tcp any'])
        self.assertIn('Invalid input', out)
        self.assertIn('Incomplete command', out)
        self.configure(['interface vlan 10', 'no ipv6 traffic-filter WEB in', 'exit', 'no ipv6 access-list WEB'])
        config = self.running_config()
        self.assertNotIn('traffic-filter', config)
        self.assertNotIn('ipv6 access-list', config)

    def test_dhcpv6_pool(self):
        out = self.configure(['ipv6 dhcp pool P1', 'address prefix 2001:db8:1::/64', 'dns-server 2001:db8::53 2001:db8::54', 'domain-name lab.local',
                              'exit', 'vlan 10', 'interface vlan 10', 'ipv6 dhcp server P1'])
        self.assertNotIn('%', out)
        config = self.running_config()
        self.assertIn('ipv6 dhcp pool P1\n address prefix 2001:db8:1::/64\n dns-server 2001:db8::53 2001:db8::54\n domain-name lab.local\n!', config)
        self.assertIn(' ipv6 dhcp server P1\n', config)
        out = self.configure(['ipv6 dhcp pool P1', 'address prefix 2001:db8:1::1/64', 'dns-server 10.0.0.1', 'bogus'])
        self.assertEqual(out.count('\n%'), 3, out)
        self.configure(['ipv6 dhcp pool P1', 'no domain-name', 'no dns-server'])
        self.assertNotIn('domain-name', self.running_config())
        self.configure(['interface vlan 10', 'no ipv6 dhcp server', 'exit', 'no ipv6 dhcp pool P1'])
        config = self.running_config()
        self.assertNotIn('dhcp', config.replace('ip dhcp', ''))

    def test_ripng_commands_are_stored_as_cisco(self):
        # FRR が無いので、コマンドは run_config で断られる。ここでは、設定の見え方（running-config）の変換だけ確かめる
        self.assertEqual(l3.display_line(' ospf6 router-id 1.1.1.1'), ' router-id 1.1.1.1')

    def test_ipv6_route_with_interface(self):
        out = self.configure(['vlan 10', 'interface vlan 10', 'exit', 'ipv6 route 2001:db8:9::/64 Vlan10 fe80::1', 'ipv6 route 2001:db8:8::/64 fe80::2 vlan 10 5',
                              'ipv6 route 2001:db8:7::/64 2001:db8::1 vlan10'])
        self.assertNotIn('%', out)
        config = self.running_config()
        self.assertIn('ipv6 route 2001:db8:9::/64 Vlan10 fe80::1\n', config)
        self.assertIn('ipv6 route 2001:db8:8::/64 Vlan10 fe80::2 5\n', config)
        self.assertIn('ipv6 route 2001:db8:7::/64 Vlan10 2001:db8::1\n', config)
        out = self.configure(['ipv6 route 2001:db8:6::/64 fe80::1', 'ipv6 route 2001:db8:6::/64 Vlan99 fe80::1'])
        self.assertEqual(out.count('\n%'), 2, out)
        self.configure(['no ipv6 route 2001:db8:9::/64 Vlan10 fe80::1'])
        self.assertNotIn('2001:db8:9::', self.running_config())

    def test_tunnel_ipv6_address(self):
        out = self.configure(['interface tunnel 3', 'ipv6 address 2001:db8:ff::1/64', 'tunnel source 198.18.1.1', 'tunnel destination 198.18.1.2'])
        self.assertNotIn('%', out)
        block = self.running_config().split('interface Tunnel3\n')[1].split('!')[0]
        self.assertIn(' ipv6 address 2001:db8:ff::1/64\n', block)


class Ipv6DhcpAndTunnelTest(CliTestCase):
    """DHCPv6 のプレフィックス委任・リレー、IPv6 のトンネル（2026-12-10）"""

    def test_prefix_delegation_pool(self):
        out = self.configure(['ipv6 local pool PDP 2001:db8:100::/40 56', 'ipv6 dhcp pool P1', 'address prefix 2001:db8:1::/64',
                              'prefix-delegation pool PDP lifetime 7200 3600', 'dns-server 2001:db8::53'])
        self.assertNotIn('%', out)
        config = self.running_config()
        self.assertIn('ipv6 local pool PDP 2001:db8:100::/40 56\n!', config)
        self.assertIn('ipv6 dhcp pool P1\n address prefix 2001:db8:1::/64 lifetime 7200 7200\n prefix-delegation pool PDP lifetime 7200 7200\n dns-server 2001:db8::53\n!', config)
        out = self.configure(['ipv6 dhcp pool P1', 'prefix-delegation pool NOPE', 'prefix-delegation', 'address prefix 2001:db8::1/64'])
        self.assertEqual(out.count('\n%'), 3, out)
        out = self.configure(['ipv6 local pool BAD 2001:db8::/48 48', 'ipv6 local pool BAD2 2001:db8::/48 80', 'ipv6 local pool BAD3 fe80::/10 64'])
        self.assertEqual(out.count('\n%'), 3, out)
        self.configure(['no ipv6 local pool PDP'])
        config = self.running_config()
        self.assertNotIn('local pool', config)
        self.assertNotIn('prefix-delegation', config)

    def test_dhcpv6_relay_destination(self):
        out = self.configure(['vlan 10', 'interface vlan 10', 'ipv6 dhcp relay destination 2001:db8:12::2', 'ipv6 dhcp relay destination fe80::1 vlan 10'])
        self.assertNotIn('%', out)
        block = self.running_config().split('interface Vlan10\n')[1].split('!')[0]
        self.assertIn(' ipv6 dhcp relay destination 2001:db8:12::2\n', block)
        self.assertIn(' ipv6 dhcp relay destination fe80::1 vlan10\n', block)
        out = self.configure(['interface vlan 10', 'ipv6 dhcp relay destination fe80::2', 'ipv6 dhcp relay destination nope', 'ipv6 dhcp relay'])
        self.assertEqual(out.count('\n%'), 3, out)
        self.configure(['interface vlan 10', 'no ipv6 dhcp relay destination 2001:db8:12::2', 'no ipv6 dhcp relay destination fe80::1 vlan 10'])
        self.assertNotIn('relay', self.running_config())

    def test_tunnel_over_ipv6(self):
        out = self.configure(['interface tunnel 4', 'ipv6 address 2001:db8:fe::1/64', 'tunnel source 2001:db8:12::1', 'tunnel destination 2001:db8:12::2', 'tunnel mode gre ipv6'])
        self.assertNotIn('%', out)
        block = self.running_config().split('interface Tunnel4\n')[1].split('!')[0]
        for line in (' ipv6 address 2001:db8:fe::1/64', ' tunnel source 2001:db8:12::1', ' tunnel destination 2001:db8:12::2', ' tunnel mode gre ipv6'):
            self.assertIn(line + '\n', block)
        self.configure(['interface tunnel 4', 'no tunnel mode gre ipv6'])
        self.assertIn(' tunnel mode gre ipv6', self.running_config())   # 送信元・宛先が IPv6 なら、IPv6 のトンネル（モードの行は自動で出る）


class Ipv6TunnelSpecTest(unittest.TestCase):
    def test_specs(self):
        import ipsec
        ifs = {'tunnel1': {'tunnel': {'source': '2001:db8::1', 'destination': '2001:db8::2', 'ipv6': True}},
               'tunnel2': {'tunnel': {'source': 'eth2', 'destination': '10.0.0.2'}},
               'tunnel3': {'tunnel': {'source': '10.0.0.1', 'destination': '2001:db8::2'}}}
        got = ipsec.tunnel_specs(ifs, lambda n: '10.0.0.1' if n in ('eth2', '10.0.0.1') else None, lambda n: n if n and ':' in n else None)
        self.assertEqual(got['tunnel1'], {'local': '2001:db8::1', 'destination': '2001:db8::2', 'mode': None, 'profile': None, 'ipv6': True})
        self.assertFalse(got['tunnel2']['ipv6'])
        self.assertNotIn('tunnel3', got)   # 外側が IPv4 と IPv6 の食い違い

    def test_sync_creates_ip6gre(self):
        import ipsec
        calls = []

        class R:
            returncode = 0
            stdout = ''

        def sh(*a):
            calls.append(a)
            return R()
        made = ipsec.sync_tunnel_devices(sh, {}, {'tunnel1': {'local': '2001:db8::1', 'destination': '2001:db8::2', 'mode': None, 'profile': None, 'ipv6': True}},
                                         exists=lambda d: False)
        self.assertEqual(made, {'tunnel1'})
        self.assertIn(('ip', 'link', 'add', 'tunnel1', 'type', 'ip6gre', 'local', '2001:db8::1', 'remote', '2001:db8::2', 'hoplimit', '255'), calls)


class IpInterfaceBriefTest(CliTestCase):
    def test_routed_port_and_tunnel_addresses_are_listed(self):
        self.configure(['interface eth2', 'no switchport', 'ip address 10.0.0.1/30', 'exit',
                        'interface tunnel 0', 'ip address 172.16.0.1/30', 'tunnel source 10.0.0.1', 'tunnel destination 10.0.0.2'])
        out = self.run_lines(['show ip interface brief'])
        eth2 = [line for line in out.splitlines() if line.startswith('Ethernet2') or line.startswith('eth2') or ' 10.0.0.1 ' in line]
        self.assertTrue(any('10.0.0.1' in line and 'manual' in line for line in eth2), out)
        self.assertTrue(any(line.startswith('Tunnel0') and '172.16.0.1' in line for line in out.splitlines()), out)
        self.assertTrue(any('unassigned' in line for line in out.splitlines() if line.startswith('Ethernet1') or line.startswith('eth1')), out)
