"""swcli（L2スイッチのCisco風CLI）のテスト（2026-10-15追加）。

コンテナの外（ホストのPython）でも動くよう、設定の置き場所を一時ディレクトリに、ポートの一覧を固定の値に
差し替えて、CLIの解釈と設定の保存・表示だけを確かめる（ブリッジやmstpdを実際に動かす部分は対象外）。

    python3 -m unittest -v test_swcli    （backend/l2switch/で）
"""
import contextlib
import importlib.machinery
import importlib.util
import io
import os
import re
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
_loader = importlib.machinery.SourceFileLoader('swcli', os.path.join(HERE, 'swcli.py'))
_spec = importlib.util.spec_from_loader('swcli', _loader)
sw = importlib.util.module_from_spec(_spec)
_loader.exec_module(sw)

PORTS = ['eth1', 'eth2', 'eth3', 'eth4']


class CliTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.saved = {k: getattr(sw, k) for k in ('RUN_DIR', 'RUNNING', 'STARTUP_DIR', 'STARTUP', 'LOG_FILE', 'system_ports')}
        sw.RUN_DIR = self.tmp.name
        sw.RUNNING = os.path.join(self.tmp.name, 'running.json')
        sw.STARTUP_DIR = os.path.join(self.tmp.name, 'startup')
        sw.STARTUP = os.path.join(sw.STARTUP_DIR, 'startup.json')
        sw.LOG_FILE = os.path.join(self.tmp.name, 'log')
        sw.system_ports = lambda: list(PORTS)

    def tearDown(self):
        for k, v in self.saved.items():
            setattr(sw, k, v)
        self.tmp.cleanup()

    def run_lines(self, lines, cli=None):
        cli = cli or sw.Cli()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            for line in lines:
                cli.execute(line)
        return buf.getvalue()

    def configure(self, lines):
        return self.run_lines(['configure terminal', *lines, 'end'])

    def running_config(self):
        return self.run_lines(['show running-config'])


class Dot1qTunnelTest(CliTestCase):
    """Q-in-Q（802.1ad）。dot1q-tunnelのポートが顧客側、トランクがプロバイダ側（2026-11-26〜）"""

    def test_cli_and_running_config(self):
        self.configure(['interface eth1', 'switchport mode dot1q-tunnel', 'switchport access vlan 100'])
        rc = self.running_config()
        self.assertIn('switchport mode dot1q-tunnel', rc)
        self.assertIn('switchport access vlan 100', rc)
        self.assertEqual(sw.port_view(sw.load(sw.RUNNING), 'eth1')['mode'], 'dot1q-tunnel')

    def test_back_to_access(self):
        self.configure(['interface eth1', 'switchport mode dot1q-tunnel'])
        self.configure(['interface eth1', 'no switchport mode'])
        self.assertNotIn('dot1q-tunnel', self.running_config())

    def test_tunnel_port_is_like_access_in_the_bridge(self):
        p = sw.port_view({'interfaces': {'eth1': {'mode': 'dot1q-tunnel', 'access_vlan': 100}}}, 'eth1')
        self.assertEqual(sw.desired_vlans(p), {(100, True)})

    def test_bridge_protocol_follows_tunnel_ports(self):
        cfg = {'interfaces': {'eth1': {'mode': 'dot1q-tunnel', 'access_vlan': 100}, 'eth2': {'mode': 'trunk'}}}
        self.assertEqual(sw.bridge_vlan_protocol(cfg, ['eth1', 'eth2']), '802.1ad')
        self.assertEqual(sw.bridge_vlan_protocol(cfg, ['eth2']), '802.1Q')   # トンネルのポートがブリッジに無ければ802.1Q
        self.assertEqual(sw.bridge_vlan_protocol({'interfaces': {}}, ['eth1']), '802.1Q')

    def test_show_dot1q_tunnel_and_vlan_brief(self):
        self.assertIn('No dot1q-tunnel', self.run_lines(['show dot1q-tunnel']))
        self.configure(['interface eth1', 'switchport mode dot1q-tunnel', 'switchport access vlan 100'])
        self.assertIn('S-VLAN 100', self.run_lines(['show dot1q-tunnel']))
        brief = self.run_lines(['show vlan brief'])
        self.assertRegex(brief, r'100\s+VLAN0100\s+active\s+eth1|100\s+VLAN0100\s+active\s+Eth1')


class Dot1xCliTest(CliTestCase):
    """802.1X の設定（Cisco の書式）。認証の動作はエージェント（段階3）。ここは、設定・検査・表示（2026-11-26〜）"""

    def rc(self):
        return self.running_config()

    def test_global_and_port_lines_in_running_config(self):
        self.configure(['dot1x system-auth-control', 'dot1x user alice password secret123',
                        'interface eth1', 'switchport access vlan 10', 'dot1x port-control auto',
                        'dot1x guest-vlan 999', 'dot1x reauthentication', 'dot1x timeout reauth-period 600'])
        rc = self.rc()
        for line in ('dot1x system-auth-control', 'dot1x user alice password secret123', ' dot1x port-control auto',
                     ' dot1x guest-vlan 999', ' dot1x reauthentication', ' dot1x timeout reauth-period 600'):
            self.assertIn(line, rc)

    def test_defaults_are_not_shown_and_no_commands_reset(self):
        self.configure(['interface eth1', 'dot1x port-control auto', 'dot1x guest-vlan 999', 'dot1x reauthentication',
                        'dot1x timeout reauth-period 600'])
        self.configure(['interface eth1', 'no dot1x port-control', 'no dot1x guest-vlan', 'no dot1x reauthentication',
                        'no dot1x timeout reauth-period'])
        self.assertNotIn('dot1x', self.rc())
        self.assertEqual(sw.load(sw.RUNNING)['interfaces'].get('eth1', {}), {})

    def test_reauth_period_default_is_not_stored(self):
        self.configure(['interface eth1', 'dot1x timeout reauth-period 3600'])
        self.assertNotIn('timeout reauth-period', self.rc())

    def test_global_disabled_warns(self):
        out = self.configure(['interface eth1', 'dot1x port-control auto'])
        self.assertIn('not enabled globally', out)
        self.assertIn('dot1x system-auth-control', out)
        self.assertIn('not enabled globally', self.run_lines(['show dot1x all']))
        self.assertNotIn('not enabled globally', self.configure(['dot1x system-auth-control', 'interface eth2', 'dot1x port-control auto']))
        self.assertNotIn('not enabled globally', self.run_lines(['show dot1x all']))

    def test_no_system_auth_control(self):
        self.configure(['dot1x system-auth-control'])
        self.assertIn('dot1x system-auth-control', self.rc())
        self.configure(['no dot1x system-auth-control'])
        self.assertNotIn('dot1x', self.rc())

    def test_users(self):
        self.configure(['dot1x user alice password secret123', 'dot1x user bob password 0 pw2'])
        self.assertIn('dot1x user alice password secret123', self.rc())
        self.configure(['no dot1x user alice'])
        self.assertNotIn('alice', self.rc())
        self.assertIn('dot1x user bob password pw2', self.rc())
        self.assertIn('does not exist', self.configure(['no dot1x user nobody']))

    def test_users_are_shown_as_type7_with_service_password_encryption(self):
        self.configure(['service password-encryption', 'dot1x user alice password secret123'])
        m = re.search(r'dot1x user alice password 7 (\S+)', self.rc())
        self.assertIsNotNone(m)
        self.assertEqual(sw.type7_decode(m.group(1)), 'secret123')
        # type 7 で入れ直しても、元の文字列で持つ
        self.configure([f'dot1x user carol password 7 {sw.type7_encode("p@ss")}'])
        self.assertEqual(sw.load(sw.RUNNING)['dot1x']['users']['carol'], 'p@ss')

    def test_invalid_user_and_password(self):
        self.assertIn('Invalid user name', self.configure(['dot1x user a"b password x']))
        self.assertIn('Invalid password', self.configure(['dot1x user alice password a"b']))
        self.assertIn('Invalid password', self.configure(['dot1x user alice password ' + 'x' * 65]))
        self.assertNotIn('dot1x', sw.load(sw.RUNNING))

    def test_auto_needs_access_port(self):
        self.assertIn('not an access port', self.configure(['interface eth1', 'switchport mode trunk', 'dot1x port-control auto']))
        self.assertIn('not an access port', self.configure(['interface eth2', 'switchport mode dot1q-tunnel', 'dot1x port-control auto']))
        self.assertNotIn('port-control', self.rc())

    def test_cannot_change_mode_of_a_dot1x_port(self):
        self.configure(['interface eth1', 'dot1x port-control auto'])
        self.assertIn('uses 802.1X', self.configure(['interface eth1', 'switchport mode trunk']))
        self.assertIn('uses 802.1X', self.configure(['interface eth1', 'switchport mode dot1q-tunnel']))
        self.assertEqual(sw.port_view(sw.load(sw.RUNNING), 'eth1')['mode'], 'access')

    def test_dot1x_and_port_security_are_exclusive(self):
        self.configure(['interface eth1', 'dot1x port-control auto'])
        self.assertIn('cannot be used together', self.configure(['interface eth1', 'switchport port-security']))
        self.configure(['interface eth2', 'switchport port-security'])
        self.assertIn('port-security enabled', self.configure(['interface eth2', 'dot1x port-control auto']))

    def test_force_modes(self):
        self.configure(['interface eth1', 'dot1x port-control force-unauthorized'])
        self.assertIn('dot1x port-control force-unauthorized', self.rc())
        self.assertIn('UNAUTHORIZED', self.run_lines(['show dot1x interface eth1']))
        self.configure(['interface eth1', 'dot1x port-control force-authorized'])
        self.assertNotIn('dot1x', self.rc())

    def test_interface_range(self):
        self.configure(['dot1x system-auth-control', 'interface range eth1-2', 'dot1x port-control auto'])
        self.assertEqual(self.rc().count(' dot1x port-control auto'), 2)

    def test_show_dot1x(self):
        self.configure(['dot1x system-auth-control', 'interface eth1', 'dot1x port-control auto', 'dot1x guest-vlan 999'])
        out = self.run_lines(['show dot1x all'])
        self.assertIn('Sysauthcontrol              Enabled', out)
        self.assertIn('PortControl               = AUTO', out)
        self.assertIn('GuestVlan                 = 999', out)
        self.assertIn('Port Status               = UNAUTHORIZED', out)   # まだ誰も認証していない
        # エージェントが状態ファイルに書いた認証済みの端末が出る
        self.write_state('eth1', mac='aa:bb:cc:dd:ee:ff')
        out = self.run_lines(['show dot1x interface eth1'])
        self.assertIn('Port Status               = AUTHORIZED', out)
        self.assertIn('aabb.ccdd.eeff', out)

    def test_show_dot1x_with_no_ports(self):
        self.assertIn('No interfaces are configured', self.run_lines(['show dot1x']))

    def test_global_off_means_the_port_is_not_controlled(self):
        # 全体が無効なら、ポートの設定は効かない（Ciscoと同じ。警告が出る）。通信は止まらないので AUTHORIZED
        self.configure(['interface eth1', 'dot1x port-control auto'])
        out = self.run_lines(['show dot1x interface eth1'])
        self.assertIn('Port Status               = AUTHORIZED', out)
        self.assertIn('not enabled globally', out)
        self.assertNotIn('Supplicant MAC', out)

    def write_state(self, port, mac='aa:bb:cc:dd:ee:ff', user=None):
        os.makedirs(sw.dot1x_state_dir(), exist_ok=True)
        with open(sw.dot1x_state_path(port), 'w') as f:
            f.write(__import__('json').dumps({'mac': mac, 'user': user}))


class RadiusCliTest(CliTestCase):
    """802.1X の RADIUS 対応（2026-11-30〜）：aaa authentication dot1x・radius server（Ciscoの書式）、hostapd の設定"""

    SETUP = ['radius server RAD1', 'address ipv4 10.0.0.10 auth-port 1812 acct-port 1813', 'key testing123',
             'exit', 'aaa authentication dot1x default group radius', 'dot1x system-auth-control']

    def rc(self):
        return self.running_config()

    def test_running_config(self):
        self.configure(self.SETUP)
        rc = self.rc()
        for line in ('aaa authentication dot1x default group radius', 'radius server RAD1',
                     ' address ipv4 10.0.0.10 auth-port 1812 acct-port 1813', ' key testing123'):
            self.assertIn(line, rc)
        self.assertLess(rc.index('aaa authentication'), rc.index('radius server RAD1'))
        self.assertNotIn('new-model', rc)

    def test_mode_prompt_and_exit(self):
        cli = sw.Cli()
        self.run_lines(['configure terminal', 'radius server RAD1'], cli)
        self.assertEqual(cli.mode, 'radius-server')
        self.assertTrue(cli.prompt().endswith('(config-radius-server)#'))
        self.run_lines(['exit'], cli)
        self.assertEqual(cli.mode, 'config')

    def test_ports_default_and_change(self):
        self.configure(['radius server R', 'address ipv4 10.0.0.9', 'key k'])
        self.assertIn(' address ipv4 10.0.0.9 auth-port 1812 acct-port 1813', self.rc())
        self.configure(['radius server R', 'address ipv4 10.0.0.9 auth-port 1645 acct-port 1646'])
        self.assertIn(' address ipv4 10.0.0.9 auth-port 1645 acct-port 1646', self.rc())
        self.configure(['radius server R', 'address ipv4 10.0.0.9'])   # 打ち直すと、書かなかったポートは既定に戻る
        self.assertIn('auth-port 1812 acct-port 1813', self.rc())

    def test_invalid_input_rejected(self):
        out = self.configure(['radius server R', 'address ipv4 999.1.1.1', 'address ipv4 10.0.0.1 auth-port 70000', 'key has"quote'])
        self.assertEqual(out.count('Invalid input'), 2)
        self.assertIn('Invalid key', out)
        out = self.configure(['radius server bad name'])
        self.assertIn('Invalid input', out)

    def test_aaa_authentication_works_without_new_model(self):
        self.configure(self.SETUP)
        self.assertEqual(len(sw.dot1x_radius_list(sw.load(sw.RUNNING))), 1)

    def test_new_model_is_accepted_and_ignored(self):
        out = self.configure(['aaa new-model', 'no aaa new-model'])
        self.assertNotIn('Invalid', out)
        self.configure(self.SETUP + ['aaa new-model'])
        rc = self.rc()
        self.assertNotIn('new-model', rc)
        self.assertEqual(len(sw.dot1x_radius_list(sw.load(sw.RUNNING))), 1)
        self.configure(['no aaa new-model'])   # 古い Cisco の設定の癖で打っても、RADIUS の設定は外れない
        self.assertIn('aaa authentication dot1x default group radius', self.rc())

    def test_warns_without_complete_server(self):
        out = self.configure(['aaa authentication dot1x default group radius'])
        self.assertIn('No complete RADIUS server', out)
        cfg = sw.load(sw.RUNNING)
        self.assertEqual(sw.dot1x_radius_list(cfg), [])

    def test_no_commands(self):
        self.configure(self.SETUP)
        self.configure(['no aaa authentication dot1x default'])
        self.assertNotIn('aaa authentication', self.rc())
        self.configure(['no radius server RAD1'])
        self.assertNotIn('radius server', self.rc())
        self.assertIn('does not exist', self.configure(['no radius server RAD1']))

    def test_key_type7_and_encryption(self):
        self.configure(['service password-encryption', 'radius server R', 'address ipv4 10.0.0.9', 'key secretkey'])
        rc = self.rc()
        self.assertNotIn('secretkey', rc)
        enc = [x for x in rc.splitlines() if x.startswith(' key 7 ')][0].split()[-1]
        self.configure(['radius server R2', f'key 7 {enc}', 'address ipv4 10.0.0.8'])
        self.assertEqual(sw.radius_servers(sw.load(sw.RUNNING))['R2']['key'], 'secretkey')

    def test_show_dot1x_shows_method(self):
        self.assertIn('LOCAL (dot1x user)', self.run_lines(['show dot1x all']))
        self.configure(self.SETUP)
        self.assertIn('RADIUS (RAD1 10.0.0.10:1812)', self.run_lines(['show dot1x all']))

    def test_hostapd_conf_radius_vs_local(self):
        self.configure(self.SETUP + ['radius server RAD2', 'address ipv4 10.0.0.11', 'key k2', 'interface eth1', 'dot1x port-control auto'])
        conf = sw.dot1x_hostapd_conf(sw.load(sw.RUNNING), 'eth1')
        self.assertIn('eap_server=0', conf)
        self.assertIn('auth_server_addr=10.0.0.10\nauth_server_port=1812\nauth_server_shared_secret=testing123', conf)
        self.assertIn('auth_server_addr=10.0.0.11', conf)
        self.assertIn('nas_identifier=', conf)
        self.assertNotIn('eap_user_file', conf)
        self.configure(['no aaa authentication dot1x default'])
        self.assertIn('eap_server=1', sw.dot1x_hostapd_conf(sw.load(sw.RUNNING), 'eth1'))   # 台帳に戻る

    def test_session_user_parse(self):
        orig = sw.sh
        sw.sh = lambda *a, **k: type('R', (), {'stdout': 'flags=[AUTHORIZED]\ndot1xAuthSessionUserName=alice\n'})()
        try:
            self.assertEqual(sw.dot1x_session_user('eth1', 'aa:bb:cc:dd:ee:ff'), 'alice')
            sw.sh = lambda *a, **k: type('R', (), {'stdout': 'flags=[AUTHORIZED]\n'})()
            self.assertIsNone(sw.dot1x_session_user('eth1', 'aa:bb:cc:dd:ee:ff'))
        finally:
            sw.sh = orig


class Dot1xAgentTest(CliTestCase):
    """802.1X のエージェントの部品（hostapd の設定、VLAN の決め方、フック、証明書）。hostapd 自体は動かさない"""

    def cfg_with(self, lines):
        self.configure(lines)
        return sw.load(sw.RUNNING)

    def test_effective_vlan_before_and_after_authentication(self):
        cfg = self.cfg_with(['dot1x system-auth-control', 'interface eth1', 'switchport access vlan 10',
                             'dot1x port-control auto', 'dot1x guest-vlan 999'])
        p = sw.port_view(cfg, 'eth1')
        self.assertEqual(sw.desired_vlans(sw.dot1x_effective_view(cfg, 'eth1', p, False)), {(999, True)})   # 認証前：guest VLAN
        self.assertEqual(sw.desired_vlans(sw.dot1x_effective_view(cfg, 'eth1', p, True)), {(10, True)})     # 認証後：access の VLAN

    def test_no_guest_vlan_means_nothing_passes_before_authentication(self):
        cfg = self.cfg_with(['dot1x system-auth-control', 'interface eth1', 'switchport access vlan 10', 'dot1x port-control auto'])
        p = sw.port_view(cfg, 'eth1')
        self.assertEqual(sw.desired_vlans(sw.dot1x_effective_view(cfg, 'eth1', p, False)), set())
        self.assertEqual(sw.desired_vlans(sw.dot1x_effective_view(cfg, 'eth1', p, True)), {(10, True)})

    def test_not_controlled_when_global_off_or_force_authorized(self):
        cfg = self.cfg_with(['interface eth1', 'switchport access vlan 10', 'dot1x port-control auto'])   # 全体が無効
        p = sw.port_view(cfg, 'eth1')
        self.assertEqual(sw.desired_vlans(sw.dot1x_effective_view(cfg, 'eth1', p, False)), {(10, True)})
        cfg = self.cfg_with(['dot1x system-auth-control', 'interface eth1', 'dot1x port-control force-authorized'])
        self.assertEqual(sw.desired_vlans(sw.dot1x_effective_view(cfg, 'eth1', sw.port_view(cfg, 'eth1'), False)), {(10, True)})   # force-authorized は、認証前でも、そのまま

    def test_force_unauthorized_blocks_even_with_guest_vlan(self):
        cfg = self.cfg_with(['dot1x system-auth-control', 'interface eth1', 'dot1x port-control force-unauthorized', 'dot1x guest-vlan 999'])
        p = sw.port_view(cfg, 'eth1')
        self.assertEqual(sw.desired_vlans(sw.dot1x_effective_view(cfg, 'eth1', p, False)), set())
        self.assertEqual(sw.desired_vlans(sw.dot1x_effective_view(cfg, 'eth1', p, True)), set())

    def test_eap_user_file(self):
        cfg = self.cfg_with(['dot1x user bob password pw2', 'dot1x user alice password secret123'])
        self.assertEqual(sw.dot1x_eap_user_text(cfg), '* PEAP,TLS\n"alice" MSCHAPV2 "secret123" [2]\n"bob" MSCHAPV2 "pw2" [2]\n')   # 方式は1行（EAP-TLS も許す）
        self.assertEqual(sw.dot1x_eap_user_text({}), '* TLS\n')   # ユーザーがいなければ PEAP は無い

    def test_hostapd_conf(self):
        cfg = self.cfg_with(['interface eth1', 'dot1x reauthentication', 'dot1x timeout reauth-period 600'])
        conf = sw.dot1x_hostapd_conf(cfg, 'eth1')
        for line in ('interface=eth1', 'driver=wired', 'ieee8021x=1', 'eap_reauth_period=600', 'eap_server=1'):
            self.assertIn(line + '\n', conf)
        cfg = self.cfg_with(['interface eth2'])
        self.assertIn('eap_reauth_period=0\n', sw.dot1x_hostapd_conf(cfg, 'eth2'))   # 再認証しない

    def test_hook_writes_and_removes_state_and_logs(self):
        sw.dot1x_hook(['eth1', 'AP-STA-CONNECTED', 'AA:BB:CC:DD:EE:FF'])
        self.assertEqual(sw.load_dot1x_state()['eth1']['mac'], 'aa:bb:cc:dd:ee:ff')
        sw.dot1x_hook(['eth1', 'CTRL-EVENT-EAP-FAILURE', 'aa:bb:cc:dd:ee:ff'])
        sw.dot1x_hook(['eth1', 'CTRL-EVENT-EAP-FAILURE2', 'aa:bb:cc:dd:ee:ff'])   # RADIUS のときのイベント
        sw.dot1x_hook(['eth1', 'AP-STA-DISCONNECTED', 'aa:bb:cc:dd:ee:ff'])
        self.assertEqual(sw.load_dot1x_state(), {})
        with open(sw.LOG_FILE) as f:
            log = f.read()
        self.assertIn('%DOT1X-5-SUCCESS: Authentication successful for client (aabb.ccdd.eeff) on Interface eth1', log)
        self.assertIn('%DOT1X-5-FAIL: Authentication failed for client (aabb.ccdd.eeff) on Interface eth1', log)
        self.assertEqual(log.count('%DOT1X-5-FAIL'), 2)
        self.assertIn('%DOT1X-5-LOGOFF', log)

    def test_failure_reason_in_show_dot1x(self):
        """拒否されたら、理由が show dot1x interface に出る。RADIUS の拒否と、台帳の拒否は、文言が違う。成功したら消える"""
        cfg = self.cfg_with(['dot1x system-auth-control', 'interface eth1', 'dot1x port-control auto'])
        self.assertNotIn('Last failure', sw.show_dot1x_interface(cfg, 'eth1'))
        sw.dot1x_hook(['eth1', 'CTRL-EVENT-EAP-FAILURE', 'aa:bb:cc:dd:ee:ff'])
        out = sw.show_dot1x_interface(cfg, 'eth1')
        self.assertIn('Last failure', out)
        self.assertIn('dot1x user', out)
        sw.dot1x_hook(['eth1', 'CTRL-EVENT-EAP-FAILURE2', 'aa:bb:cc:dd:ee:ff'])
        self.assertIn('Rejected by the RADIUS server', sw.show_dot1x_interface(cfg, 'eth1'))
        with open(sw.LOG_FILE) as f:
            self.assertIn('(reason: rejected by RADIUS server)', f.read())
        sw.dot1x_hook(['eth1', 'AP-STA-CONNECTED', 'aa:bb:cc:dd:ee:ff'])
        self.assertNotIn('Last failure', sw.show_dot1x_interface(cfg, 'eth1'))

    def test_failure_reason_no_response_from_radius(self):
        cfg = self.cfg_with(['dot1x system-auth-control', 'radius server R1', 'address ipv4 10.0.0.10', 'key k', 'exit',
                             'aaa authentication dot1x default group radius', 'interface eth1', 'dot1x port-control auto'])
        os.makedirs(sw.dot1x_run_dir(), exist_ok=True)
        log = os.path.join(sw.dot1x_run_dir(), 'eth1.log')
        with open(log, 'w') as f:
            f.write('eth1: AP-ENABLED \neth1: CTRL-EVENT-EAP-STARTED aa:bb:cc:dd:ee:ff\neth1: CTRL-EVENT-EAP-PROPOSED-METHOD vendor=0 method=1\n')
        now = os.path.getmtime(log)
        self.assertIsNone(sw.dot1x_last_failure(cfg, 'eth1', now=now + 2))   # まだ待っている途中
        self.assertIn('No response from the RADIUS server 10.0.0.10:1812', sw.dot1x_last_failure(cfg, 'eth1', now=now + 10))
        with open(log, 'a') as f:
            f.write('eth1: CTRL-EVENT-EAP-SUCCESS2 aa:bb:cc:dd:ee:ff\n')
        self.assertIsNone(sw.dot1x_last_failure(cfg, 'eth1', now=now + 10))   # 終わっていれば、応答無しではない

    def test_failure_reason_unreachable(self):
        cfg = self.cfg_with(['dot1x system-auth-control', 'radius server R1', 'address ipv4 10.0.0.10', 'key k', 'exit',
                             'aaa authentication dot1x default group radius', 'interface eth1', 'dot1x port-control auto'])
        os.makedirs(sw.dot1x_run_dir(), exist_ok=True)
        log = os.path.join(sw.dot1x_run_dir(), 'eth1.log')
        with open(log, 'w') as f:
            f.write('eth1: CTRL-EVENT-EAP-STARTED aa:bb:cc:dd:ee:ff\nconnect[radius]: Network unreachable\n')
        self.assertIn('unreachable from the switch', sw.dot1x_last_failure(cfg, 'eth1', now=os.path.getmtime(log) + 10))
        with open(log, 'w') as f:   # 起動時の古い行だけなら、「応答が無い」
            f.write('connect[radius]: Network unreachable\neth1: CTRL-EVENT-EAP-STARTED aa:bb:cc:dd:ee:ff\n')
        self.assertIn('No response', sw.dot1x_last_failure(cfg, 'eth1', now=os.path.getmtime(log) + 10))

    def test_hook_ignores_bad_input(self):
        sw.dot1x_hook([])
        sw.dot1x_hook(['../etc', 'AP-STA-CONNECTED', 'aa:bb:cc:dd:ee:ff'])   # ポート名が eth<数字> でなければ無視（パスの注入を防ぐ）
        sw.dot1x_hook(['eth1', 'AP-STA-CONNECTED'])
        sw.dot1x_hook(['eth1', 'SOMETHING-ELSE', 'aa:bb:cc:dd:ee:ff'])
        self.assertEqual(sw.load_dot1x_state(), {})

    def test_agent_wants_only_open_auto_ports(self):
        cfg = self.cfg_with(['dot1x system-auth-control', 'interface eth1', 'dot1x port-control auto',
                             'interface eth2', 'dot1x port-control auto', 'shutdown', 'interface eth3', 'dot1x port-control force-unauthorized'])
        agent = sw.Dot1xAgent()
        real = os.path.exists
        os.path.exists = lambda path: True if str(path).startswith('/sys/class/net/') else real(path)
        try:
            self.assertEqual(agent.wanted(cfg), ['eth1'])   # shutdown と auto 以外は、hostapd を動かさない
            self.assertEqual(agent.wanted(self.cfg_with(['no dot1x system-auth-control'])), [])
        finally:
            os.path.exists = real

    @unittest.skipUnless(__import__('shutil').which('openssl'), 'openssl が無い')
    def test_pki_and_client_cert(self):
        sw.STARTUP_DIR = os.path.join(self.tmp.name, 'startup-dir')
        self.assertTrue(sw.ensure_dot1x_pki('sw1'))
        files = sw.dot1x_pki_files()
        self.assertTrue(all(os.path.exists(f) for f in files.values()))
        self.assertEqual(oct(os.stat(files['server.key']).st_mode & 0o777), '0o600')
        def read(path):
            with open(path) as f:
                return f.read()
        before = read(files['ca.pem'])
        self.assertTrue(sw.ensure_dot1x_pki('sw1'))                      # 2回目は作り直さない（同じ CA）
        self.assertEqual(read(files['ca.pem']), before)
        # サーバー証明書は、CA で検証できる
        self.assertEqual(sw.sh('openssl', 'verify', '-CAfile', files['ca.pem'], files['server.pem']).returncode, 0)
        crt, key = sw.issue_dot1x_client_cert('alice', 'sw1')
        self.assertIn('BEGIN CERTIFICATE', crt)
        self.assertIn('PRIVATE KEY', key)
        path = os.path.join(self.tmp.name, 'c.pem')
        with open(path, 'w') as f:
            f.write(crt)
        self.assertEqual(sw.sh('openssl', 'verify', '-CAfile', files['ca.pem'], '-purpose', 'sslclient', path).returncode, 0)
        self.assertEqual(os.listdir(sw.dot1x_pki_dir()).count('server.csr'), 0)   # 作業用のファイルは残さない


class SyslogSendTest(CliTestCase):
    """logging host / trap / facility：ログを syslog サーバーへ送る（2026-12-02〜）"""

    def test_cli_and_running_config(self):
        self.configure(['logging host 10.0.20.10', 'logging host 10.0.20.11', 'logging trap errors', 'logging facility local6'])
        rc = self.running_config()
        self.assertIn('logging host 10.0.20.10\nlogging host 10.0.20.11', rc)
        self.assertIn('logging trap errors', rc)
        self.assertIn('logging facility local6', rc)
        out = self.run_lines(['show logging'])
        self.assertIn('Trap logging: level errors, facility local6, 2 hosts configured', out)
        self.assertIn('Logging to 10.0.20.10', out)
        self.configure(['no logging host 10.0.20.10', 'no logging trap', 'no logging facility'])
        rc = self.running_config()
        self.assertNotIn('10.0.20.10', rc)
        self.assertIn('logging host 10.0.20.11', rc)
        self.assertNotIn('logging trap', rc)
        self.configure(['no logging host 10.0.20.11'])
        self.assertNotIn('logging host', self.running_config())
        self.assertNotIn('logging', sw.load(sw.RUNNING))

    def test_bad_values(self):
        self.configure(['logging trap loud', 'logging facility nope', 'logging host 999.1.1.1'])
        self.assertNotIn('logging', sw.load(sw.RUNNING))

    def test_level_names(self):
        self.assertEqual([sw.parse_level(x) for x in ('0', '7', 'errors', 'error', 'warnings', 'informational', 'debugging', 'x', '8')],
                         [0, 7, 3, 3, 4, 6, 7, None, None])

    def test_packet_is_cisco_style_with_pri(self):
        line = '*Dec  2 12:00:00.123: %LINK-3-UPDOWN: Interface eth1, changed state to up'
        pkt, sev = sw.syslog_packet(line, 5, 'local7')
        self.assertEqual(sev, 3)
        self.assertEqual(pkt, b'<187>5: ' + line.encode())   # local7(23)*8+3
        self.assertEqual(sw.syslog_packet(line, 1, 'kern')[0][:5], b'<3>1:')
        self.assertIsNone(sw.syslog_packet('*Dec  2: no mnemonic here', 1, 'local7')[0])

    def test_forwarder_sends_by_trap_level(self):
        import socket
        rx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        rx.bind(('127.0.0.1', 0))
        rx.settimeout(1)
        fw = sw.LogForwarder()
        saved, sw.SYSLOG_PORT = sw.SYSLOG_PORT, rx.getsockname()[1]
        self.addCleanup(setattr, sw, 'SYSLOG_PORT', saved)
        cfg = {'logging': {'hosts': ['127.0.0.1'], 'trap': 3, 'facility': 'local6'}}
        sw.log_event('%OLD-3-BEFORE: before start')
        fw.tick(cfg)   # 起動前の行は送らない
        sw.log_event('%LINK-3-UPDOWN: Interface eth1, changed state to down')
        sw.log_event('%SYS-5-CONFIG_I: Configured from console by console')   # 5 > trap 3 → 送らない
        fw.tick(cfg)
        data, _ = rx.recvfrom(2048)
        self.assertTrue(data.startswith(b'<179>1: *'), data)   # local6(22)*8+3
        self.assertIn(b'%LINK-3-UPDOWN', data)
        with self.assertRaises(socket.timeout):
            rx.recvfrom(2048)
        rx.close()
        fw.sock.close()


class ParsingTest(unittest.TestCase):
    def test_vlan_list(self):
        self.assertEqual(sw.parse_vlan_list('10,20-22,5'), [5, 10, 20, 21, 22])
        self.assertIsNone(sw.parse_vlan_list('0'))
        self.assertIsNone(sw.parse_vlan_list('4095'))
        self.assertIsNone(sw.parse_vlan_list('30-20'))
        self.assertEqual(sw.format_vlan_list([1, 2, 3, 5, 7, 8]), '1-3,5,7-8')

    def test_iface_names(self):
        for text in ('eth1', 'e1', 'Ethernet1', 'ETH1'):
            self.assertEqual(sw.norm_iface(text), 'eth1', text)
        self.assertEqual(sw.norm_iface('po3'), 'po3')
        self.assertEqual(sw.norm_iface('port-channel3'), 'po3')
        self.assertIsNone(sw.norm_iface('eth0'))  # 管理用は触らせない
        self.assertIsNone(sw.norm_iface('gi0/1'))
        self.assertEqual(sw.norm_iface_range('eth1-3,eth5'), ['eth1', 'eth2', 'eth3', 'eth5'])
        self.assertIsNone(sw.norm_iface_range('eth3-1'))

    def test_tokenize(self):
        self.assertEqual(sw.tokenize('interface eth 1'), ['interface', 'eth1'])
        self.assertEqual(sw.tokenize('int vlan10'), ['int', 'vlan', '10'])
        # Ciscoと同じ空白入りのrange（2026-10-15）
        self.assertEqual(sw.tokenize('interface range eth2 - 3 , eth 5'), ['interface', 'range', 'eth2-3,eth5'])
        # range以外の行の「-」はそのまま
        self.assertEqual(sw.tokenize('description a - b'), ['description', 'a', '-', 'b'])

    def test_masks(self):
        self.assertEqual(sw.mask_to_prefix('255.255.255.0'), 24)
        self.assertIsNone(sw.mask_to_prefix('255.0.255.0'))
        self.assertEqual(sw.prefix_to_mask(20), '255.255.240.0')

    def test_ipv4_rejects_fullwidth_digits(self):
        self.assertTrue(sw.is_ipv4('10.0.0.1'))
        self.assertFalse(sw.is_ipv4('１０.0.0.1'))
        self.assertIsNone(sw.mask_to_prefix('２５５.255.255.0'))

    def test_merge_changes(self):
        d = {'a': 1, 'b': 2}
        sw.merge_changes(d, {'a': None, 'c': 3})
        self.assertEqual(d, {'b': 2, 'c': 3})

    def test_mac(self):
        self.assertEqual(sw.parse_mac('aabb.ccdd.eeff'), 'aa:bb:cc:dd:ee:ff')
        self.assertEqual(sw.parse_mac('AA-BB-CC-DD-EE-FF'), 'aa:bb:cc:dd:ee:ff')
        self.assertEqual(sw.cisco_mac('aa:bb:cc:dd:ee:ff'), 'aabb.ccdd.eeff')

    def test_password_types(self):
        # type 7はCiscoの機器と互換（よく知られた例：0822455D0A16 = cisco）
        self.assertEqual(sw.type7_decode('0822455D0A16'), 'cisco')
        for plain in ('cisco', 'p@ss w0rd!', 'x' * 25):
            self.assertEqual(sw.type7_decode(sw.type7_encode(plain)), plain)
        hashed = sw.type9_hash('secret')
        self.assertTrue(hashed.startswith('$9$'))
        self.assertTrue(sw.type9_check('secret', hashed))
        self.assertFalse(sw.type9_check('Secret', hashed))

    def test_filter_output(self):
        lines = ['interface eth1', ' switchport mode access', '!', 'interface eth2', ' shutdown', '!']
        self.assertEqual(sw.filter_output(lines, 'include', re.compile('eth')), ['interface eth1', 'interface eth2'])
        self.assertEqual(sw.filter_output(lines, 'begin', re.compile('eth2')), lines[3:])
        self.assertEqual(sw.filter_output(lines, 'section', re.compile('eth2')), ['interface eth2', ' shutdown'])


class CliTest(CliTestCase):
    def test_invalid_input_marker(self):
        out = self.run_lines(['show runnin-config'])
        self.assertIn('^', out)
        self.assertIn('% Invalid input', out)

    def test_abbreviations(self):
        self.configure(['host SW1', 'int e1', 'sw mo acc', 'sw acc vl 10'])
        cfg = sw.load(sw.RUNNING)
        self.assertEqual(cfg['hostname'], 'SW1')
        self.assertEqual(sw.port_view(cfg, 'eth1')['access_vlan'], 10)

    def test_access_vlan_creates_vlan(self):
        out = self.configure(['interface eth1', 'switchport access vlan 30'])
        self.assertIn('30', sw.load(sw.RUNNING)['vlans'])
        self.assertIn('Access VLAN does not exist. Creating vlan 30', out)

    def test_interface_range(self):
        self.configure(['interface range eth2 - 3', 'switchport mode trunk', 'switchport trunk allowed vlan 10,20-30'])
        cfg = sw.load(sw.RUNNING)
        for name in ('eth2', 'eth3'):
            self.assertEqual(sw.port_view(cfg, name)['mode'], 'trunk')
            self.assertEqual(sw.port_view(cfg, name)['allowed'], [10, *range(20, 31)])
        self.assertEqual(sw.port_view(cfg, 'eth1')['mode'], 'access')

    def test_pipe_only_for_show(self):
        # 設定の文字の`|`は出力フィルタとして扱わない（description uplink | core）
        self.configure(['interface eth1', 'description uplink | core'])
        self.assertEqual(sw.port_view(sw.load(sw.RUNNING), 'eth1')['description'], 'uplink | core')

    def test_pipe_include(self):
        self.configure(['hostname SW1', 'interface eth1', 'description uplink'])
        self.assertEqual(self.run_lines(['show running-config | include description']).strip(), 'description uplink')

    def test_running_config_round_trip(self):
        """show running-configを別のスイッチに流し込むと同じ設定になる（write memoryの保存形式と同じ考え方）"""
        self.configure([
            'hostname SW9',
            'vlan 10', 'name users', 'exit',
            'vlan 20,30',
            'spanning-tree mode mst',
            'spanning-tree mst configuration', 'name region1', 'revision 2', 'instance 1 vlan 10,20', 'exit',
            'spanning-tree mst 1 priority 4096',
            'enable secret cisco',
            'cdp run', 'lldp run',
            'interface eth1', 'description to PC', 'switchport mode access', 'switchport access vlan 10',
            'spanning-tree portfast', 'spanning-tree bpduguard enable',
            'switchport port-security', 'switchport port-security maximum 2', 'switchport port-security violation restrict', 'exit',
            'interface range eth2 - 3', 'switchport mode trunk', 'switchport trunk allowed vlan 10,20,30',
            'channel-group 1 mode active', 'exit',
            'interface eth4', 'shutdown', 'no cdp enable', 'exit',
            # SVIはCiscoと同じく作った時はshutdown。no shutdownした状態はrunning-configに何も出ないので、
            # 流し込み直すとshutdownに戻る（Ciscoも同じ）。ここではshutdownのままで往復を確かめる
            'interface vlan 10', 'ip address 192.168.10.2 255.255.255.0', 'exit',
            'ip default-gateway 192.168.10.1',
            'line console 0', 'password 7 0822455D0A16', 'login', 'exit',
        ])
        first_cfg = sw.load(sw.RUNNING)
        first = self.running_config()
        self.assertIn('enable secret 9 $9$', first)
        self.assertIn('interface Port-channel1', first)

        os.remove(sw.RUNNING)
        body = [line for line in first.splitlines() if line and not line.startswith(('Building', 'Current configuration', '!', 'end'))]
        out = self.configure(body)
        self.assertNotIn('% Invalid', out, out)
        self.assertNotIn('% Incomplete', out, out)
        self.assertEqual(self.running_config(), first)
        # 内部のJSONは既定値を明示するかどうかで違ってよい。各ポートの実際の設定値で比べる
        second_cfg = sw.load(sw.RUNNING)
        for name in sw.all_ports(first_cfg):
            self.assertEqual(sw.port_view(second_cfg, name), sw.port_view(first_cfg, name), name)
        for key in ('hostname', 'vlans', 'svi', 'default_gateway'):
            self.assertEqual(second_cfg.get(key), first_cfg.get(key), key)

    def test_svi_shutdown(self):
        self.configure(['interface vlan 10', 'ip address 10.0.0.2 255.255.255.0'])
        self.assertIn(' shutdown', self.running_config())
        self.configure(['interface vlan 10', 'no shutdown'])
        self.assertNotIn(' shutdown', self.running_config())
        self.assertFalse(sw.svi_view(sw.load(sw.RUNNING), 10)['shutdown'])

    def test_write_memory_and_startup(self):
        self.configure(['hostname SAVED'])
        self.run_lines(['write memory'])
        self.assertEqual(sw.load(sw.STARTUP)['hostname'], 'SAVED')
        self.assertIn('hostname SAVED', self.run_lines(['show startup-config']))


if __name__ == '__main__':
    unittest.main()
