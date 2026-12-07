"""rdcli（RADIUS ノードの CLI）のテスト。FreeRADIUS・ip コマンドは使わず、設定ファイルの生成と、コマンドの解釈・保存を確かめる。"""
import io
import os
import tempfile
import unittest
from contextlib import redirect_stdout

import rdcli


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = self.tmp.name
        rdcli.RUN_DIR = t
        rdcli.RUNNING = os.path.join(t, 'running.json')
        rdcli.STARTUP = os.path.join(t, 'startup.json')
        rdcli.AUTHORIZE = os.path.join(t, 'authorize')
        rdcli.CLIENTS = os.path.join(t, 'clients.conf')
        rdcli.RADIUS_LOG = os.path.join(t, 'radius.log')
        rdcli.CA_PEM = os.path.join(t, 'ca.pem')
        self.cli = rdcli.Cli()

    def tearDown(self):
        self.tmp.cleanup()

    def run_lines(self, *lines):
        out = io.StringIO()
        with redirect_stdout(out):
            for ln in lines:
                self.cli.execute(ln)
        return out.getvalue()


class ValidationTest(unittest.TestCase):
    def test_name(self):
        self.assertTrue(rdcli.valid_name('alice'))
        self.assertTrue(rdcli.valid_name('a.b-c_d@x'))
        self.assertFalse(rdcli.valid_name(''))
        self.assertFalse(rdcli.valid_name('a b'))
        self.assertFalse(rdcli.valid_name('a' * 33))

    def test_secret(self):
        self.assertTrue(rdcli.valid_secret('secret123'))
        self.assertTrue(rdcli.valid_secret("p@ss'word#"))
        self.assertFalse(rdcli.valid_secret('has space'))
        self.assertFalse(rdcli.valid_secret('quote"inside'))
        self.assertFalse(rdcli.valid_secret('back\\slash'))

    def test_client(self):
        self.assertEqual(rdcli.norm_client('10.0.0.1'), '10.0.0.1')
        self.assertEqual(rdcli.norm_client('10.0.0.1/32'), '10.0.0.1')
        self.assertEqual(rdcli.norm_client('10.0.0.5/24'), '10.0.0.0/24')
        self.assertIsNone(rdcli.norm_client('999.1.1.1'))
        self.assertIsNone(rdcli.norm_client('::1'))

    def test_ifaddr_and_iface(self):
        self.assertTrue(rdcli.valid_ifaddr('10.0.0.10/24'))
        self.assertFalse(rdcli.valid_ifaddr('10.0.0.10'))
        self.assertFalse(rdcli.valid_ifaddr('127.0.0.1/8'))
        self.assertTrue(rdcli.valid_iface('eth1'))
        self.assertFalse(rdcli.valid_iface('eth0'))
        self.assertFalse(rdcli.valid_iface('lo'))


class RenderTest(unittest.TestCase):
    def test_files(self):
        cfg = rdcli.default_cfg()
        cfg['users'] = {'bob': 'b', 'alice': 'a1'}
        cfg['clients'] = {'10.0.0.1': 'k1', '10.0.1.0/24': 'k2'}
        a = rdcli.render_authorize(cfg)
        self.assertIn('alice Cleartext-Password := "a1"', a)
        self.assertLess(a.index('alice'), a.index('bob'))  # 並びが一定（変更がないのに書き直さないため）
        c = rdcli.render_clients(cfg)
        self.assertIn('ipaddr = 10.0.0.1\n  secret = "k1"', c)
        self.assertIn('ipaddr = 10.0.1.0/24', c)

    def test_running_config(self):
        cfg = rdcli.default_cfg()
        cfg['users'] = {'alice': 'pw'}
        cfg['clients'] = {'10.0.0.1': 'key'}
        cfg['interfaces'] = {'eth1': {'ip': '10.0.0.10/24'}}
        cfg['gateway'] = '10.0.0.254'
        r = rdcli.render_running(cfg)
        for want in ('hostname radius-1', 'username alice password pw', 'client 10.0.0.1 key key',
                     'interface eth1', ' ip address 10.0.0.10/24', 'ip default-gateway 10.0.0.254'):
            self.assertIn(want, r)

    def test_write_if_changed(self):
        with tempfile.TemporaryDirectory() as t:
            p = os.path.join(t, 'x', 'f')
            self.assertTrue(rdcli.write_if_changed(p, 'a'))
            self.assertFalse(rdcli.write_if_changed(p, 'a'))
            self.assertTrue(rdcli.write_if_changed(p, 'b'))


class CliTest(Base):
    def test_username_and_client(self):
        self.run_lines('enable', 'configure terminal', 'username alice password secret123',
                       'client 10.0.0.1 key testing123', 'client 10.0.2.7/24 key k')
        cfg = rdcli.load(rdcli.RUNNING)
        self.assertEqual(cfg['users'], {'alice': 'secret123'})
        self.assertEqual(cfg['clients'], {'10.0.0.1': 'testing123', '10.0.2.0/24': 'k'})
        self.run_lines('no username alice', 'no client 10.0.0.1')
        cfg = rdcli.load(rdcli.RUNNING)
        self.assertEqual(cfg['users'], {})
        self.assertEqual(cfg['clients'], {'10.0.2.0/24': 'k'})

    def test_modes_and_prompt(self):
        self.assertEqual(self.cli.prompt(), 'radius-1>')
        self.run_lines('enable')
        self.assertEqual(self.cli.prompt(), 'radius-1#')
        self.run_lines('configure terminal')
        self.assertEqual(self.cli.prompt(), 'radius-1(config)#')
        self.run_lines('hostname rad')
        self.assertEqual(self.cli.prompt(), 'rad(config)#')
        self.run_lines('interface eth1')
        self.assertEqual(self.cli.prompt(), 'rad(config-if)#')
        self.run_lines('exit', 'end')
        self.assertEqual(self.cli.prompt(), 'rad#')

    def test_config_commands_need_config_mode(self):
        out = self.run_lines('enable', 'username alice password x')
        self.assertIn('Invalid input', out)
        self.assertEqual(rdcli.load(rdcli.RUNNING)['users'], {})

    def test_invalid_arguments(self):
        out = self.run_lines('enable', 'configure terminal', 'username a b password x', 'client 999.1.1.1 key k',
                             'username alice password has"quote', 'interface eth0')
        self.assertEqual(out.count('Invalid input'), 4)
        self.assertEqual(rdcli.load(rdcli.RUNNING)['users'], {})

    def test_incomplete_and_ambiguous(self):
        self.assertIn('Incomplete', self.run_lines('enable', 'configure terminal', 'username alice'))

    def test_prefix_abbreviation(self):
        out = self.run_lines('en', 'conf t', 'user alice password x', 'end', 'sh run')
        self.assertIn('username alice password x', out)

    def test_interface_ip(self):
        self.run_lines('enable', 'configure terminal', 'interface eth1', 'ip address 10.0.0.10/24', 'exit',
                       'ip default-gateway 10.0.0.254')
        cfg = rdcli.load(rdcli.RUNNING)
        self.assertEqual(cfg['interfaces'], {'eth1': {'ip': '10.0.0.10/24'}})
        self.assertEqual(cfg['gateway'], '10.0.0.254')
        self.run_lines('interface eth1', 'no ip address', 'end')
        self.assertEqual(rdcli.load(rdcli.RUNNING)['interfaces'], {})

    def test_write_memory_and_show_startup(self):
        self.assertIn('not present', self.run_lines('enable', 'show startup-config'))
        out = self.run_lines('configure terminal', 'username alice password pw', 'end', 'write memory', 'show startup-config')
        self.assertIn('[OK]', out)
        self.assertIn('username alice password pw', out)
        self.assertEqual(rdcli.load(rdcli.STARTUP)['users'], {'alice': 'pw'})

    def test_do_in_config_mode(self):
        out = self.run_lines('enable', 'configure terminal', 'username alice password pw', 'do show radius users')
        self.assertIn('alice', out)
        self.assertEqual(self.cli.mode, 'config')

    def test_show_clients_users_empty_hints(self):
        out = self.run_lines('enable', 'show radius clients', 'show radius users')
        self.assertIn('client <switch-ip> key <secret>', out)
        self.assertIn('username <name> password <password>', out)

    def test_show_log_filters_auth_lines(self):
        with open(rdcli.RADIUS_LOG, 'w') as f:
            f.write('Info: Ready\nAuth: (1)  Login OK: [alice] (from client c0 port 0)\nAuth: (2)  Login incorrect: [bob]\n')
        out = self.run_lines('enable', 'show radius log')
        self.assertIn('Login OK: [alice]', out)
        self.assertIn('Login incorrect', out)
        self.assertNotIn('Ready', out)
        os.remove(rdcli.RADIUS_LOG)
        self.assertIn('No authentication results', self.run_lines('show radius log 5'))

    def test_show_ca_missing_and_present(self):
        self.assertIn('not ready', self.run_lines('enable', 'show radius ca'))
        with open(rdcli.CA_PEM, 'w') as f:
            f.write('-----BEGIN CERTIFICATE-----\nAAA\n-----END CERTIFICATE-----\n')
        self.assertIn('BEGIN CERTIFICATE', self.run_lines('show radius ca'))

    def test_help_lists_next_words(self):
        out = io.StringIO()
        with redirect_stdout(out):
            self.cli.execute('enable')
            self.cli.help('configure ')
            self.cli.help('sh')
        self.assertIn('terminal', out.getvalue())
        self.assertIn('show', out.getvalue())


class MenuTest(Base):
    def menu(self, *answers):
        """menu に答えを順に入力する。入力が尽きたら EOF（メニューを閉じる）"""
        it = iter(answers)

        def fake(prompt=''):
            try:
                return next(it)
            except StopIteration:
                raise EOFError
        self.cli.read = fake
        self.cli.mode = 'exec'
        out = io.StringIO()
        with redirect_stdout(out):
            self.cli.execute('menu')
        return out.getvalue()

    def test_menu_command_listed(self):
        self.assertIn('menu', self.cli.build_grammar()['exec'][-1][0])

    def test_add_client_and_user_show_same_command(self):
        out = self.menu('2', '10.0.0.1', 'radsecret', '4', 'alice', 'alicepw', '0')
        c = self.cli.cfg()
        self.assertEqual(c['clients'], {'10.0.0.1': 'radsecret'})
        self.assertEqual(c['users'], {'alice': 'alicepw'})
        self.assertIn('client 10.0.0.1 key radsecret', out)
        self.assertIn('username alice password alicepw', out)

    def test_invalid_input_is_asked_again(self):
        out = self.menu('4', 'bad name', 'alice', 'pw 1', 'alicepw', '0')
        self.assertEqual(self.cli.cfg()['users'], {'alice': 'alicepw'})
        self.assertEqual(out.count('Invalid input'), 2)

    def test_empty_input_cancels(self):
        self.menu('2', '', '4', 'alice', '', '0')
        c = self.cli.cfg()
        self.assertEqual(c['clients'], {})
        self.assertEqual(c['users'], {})

    def test_delete_by_number(self):
        self.run_lines('enable', 'configure terminal', 'username a password x', 'username b password y', 'client 10.0.0.1 key k')
        out = self.menu('5', '2', '3', '1', '0')
        c = self.cli.cfg()
        self.assertEqual(c['users'], {'a': 'x'})
        self.assertEqual(c['clients'], {})
        self.assertIn('no username b', out)
        self.assertIn('no client 10.0.0.1', out)

    def test_delete_when_empty_and_bad_number(self):
        out = self.menu('5', '3', '9', '0')
        self.assertIn('Nothing is registered', out)
        self.assertIn('number from 0 to 8', out)

    def test_ip_address(self):
        orig = rdcli.current_ifaces
        rdcli.current_ifaces = lambda: ['eth0', 'eth1', 'eth2']
        self.addCleanup(setattr, rdcli, 'current_ifaces', orig)
        out = self.menu('1', '2', '10.0.0.10/24', '0')
        self.assertEqual(self.cli.cfg()['interfaces'], {'eth2': {'ip': '10.0.0.10/24'}})
        self.assertIn('interface eth2', out)

    def test_save_and_show(self):
        out = self.menu('4', 'alice', 'pw', '6', '8', '6', '0')
        self.assertIn('not saved yet', out)
        self.assertIn('saved', out)
        self.assertEqual(rdcli.load(rdcli.STARTUP)['users'], {'alice': 'pw'})

    def test_do_menu_from_config_mode_and_eof(self):
        self.cli.read = lambda prompt='': (_ for _ in ()).throw(EOFError)
        out = io.StringIO()
        self.cli.mode = 'exec'
        with redirect_stdout(out):
            self.cli.execute('menu')
            self.cli.mode = 'config'
            self.cli.execute('do menu')
        self.assertIn('RADIUS menu', out.getvalue())


class InitialSetupTest(Base):
    def setup_run(self, *answers):
        it = iter(answers)

        def fake(prompt=''):
            try:
                return next(it)
            except StopIteration:
                raise EOFError
        self.cli.read = fake
        orig = rdcli.current_ifaces
        rdcli.current_ifaces = lambda: ['eth0', 'eth1']
        self.addCleanup(setattr, rdcli, 'current_ifaces', orig)
        out = io.StringIO()
        with redirect_stdout(out):
            self.cli.initial_setup()
        return out.getvalue()

    def test_asks_everything_and_saves(self):
        out = self.setup_run('10.0.0.10/24', '10.0.0.1', 'radsecret', 'alice', 'alicepw', '')
        c = self.cli.cfg()
        self.assertEqual(c['interfaces'], {'eth1': {'ip': '10.0.0.10/24'}})
        self.assertEqual(c['clients'], {'10.0.0.1': 'radsecret'})
        self.assertEqual(c['users'], {'alice': 'alicepw'})
        self.assertEqual(rdcli.load(rdcli.STARTUP)['users'], {'alice': 'alicepw'})
        self.assertIn('[1/3]', out)
        self.assertIn('Initial setup is done', out)

    def test_empty_input_is_not_accepted(self):
        out = self.setup_run('', '', '10.0.0.10/24', '10.0.0.1', 'k', 'alice', 'p', 'n')
        self.assertEqual(out.count('This setting is required'), 2)
        self.assertFalse(os.path.exists(rdcli.STARTUP))

    def test_only_missing_items_are_asked(self):
        self.run_lines('enable', 'configure terminal', 'username a password x', 'client 10.0.0.1 key k')
        out = self.setup_run('10.0.0.10/24', 'n')
        self.assertIn('[1/1]', out)
        self.assertEqual(self.cli.missing_setup(), [])

    def test_nothing_missing_shows_nothing(self):
        self.run_lines('enable', 'configure terminal', 'username a password x', 'client 10.0.0.1 key k', 'interface eth1', 'ip address 10.0.0.10/24')
        self.assertEqual(self.setup_run(), '')

    def test_ctrl_c_skips(self):
        def boom(prompt=''):
            raise KeyboardInterrupt
        self.cli.read = boom
        out = io.StringIO()
        with redirect_stdout(out):
            self.cli.initial_setup()
        self.assertIn('skipped', out.getvalue())
        self.assertEqual(self.cli.cfg()['users'], {})


class AgentTest(Base):
    def test_apply_once_writes_files_without_radiusd(self):
        calls = []
        orig = rdcli.sh
        rdcli.sh = lambda *a: (calls.append(a), type('R', (), {'stdout': '', 'returncode': 0})())[1]
        try:
            cfg = rdcli.default_cfg()
            cfg['users'] = {'alice': 'pw'}
            cfg['clients'] = {'10.0.0.1': 'k'}
            self.assertTrue(rdcli.apply_once(cfg))
            self.assertIn(('pkill', 'radiusd'), calls)  # クライアントが変わったら、再起動（HUP では読み直されない）
            calls.clear()
            cfg['users']['bob'] = 'b'
            self.assertTrue(rdcli.apply_once(cfg))
            self.assertIn(('pkill', '-HUP', 'radiusd'), calls)  # ユーザーだけなら HUP
            self.assertNotIn(('pkill', 'radiusd'), calls)
            calls.clear()
            self.assertFalse(rdcli.apply_once(cfg))  # 変更なし
            self.assertFalse([c for c in calls if c[0] == 'pkill'])
        finally:
            rdcli.sh = orig


class TestAaaTest(Base):
    """test aaa：ふつうの RADIUS サーバー（このテストの中の小さな UDP サーバー）に、PAP の要求を送って、応答を読む"""

    def serve(self, users, secret=b'k1'):
        import hashlib
        import socket
        import threading
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.bind(('127.0.0.1', 0))
        sock.settimeout(3)
        seen = {}

        def run():
            try:
                data, addr = sock.recvfrom(4096)
            except OSError:
                return
            auth, i, attrs = data[4:20], 20, {}
            while i < len(data):
                attrs[data[i]] = data[i + 2:i + data[i + 1]]
                i += data[i + 1]
            pw, prev, out = attrs[2], auth, b''
            for j in range(0, len(pw), 16):
                out += bytes(a ^ b for a, b in zip(pw[j:j + 16], hashlib.md5(secret + prev).digest()))
                prev = pw[j:j + 16]
            seen['user'], seen['pw'], seen['ma'] = attrs[1].decode(), out.rstrip(b'\x00').decode(errors='replace'), 80 in attrs
            ok = users.get(seen['user']) == seen['pw']
            code, body = (2, b'') if ok else (3, bytes([18, 9]) + b'nope!!!')
            head = bytes([code, data[1]]) + (20 + len(body)).to_bytes(2, 'big')
            sock.sendto(head + hashlib.md5(head + auth + body + secret).digest() + body, addr)
        t = threading.Thread(target=run, daemon=True)
        t.start()
        return sock.getsockname()[1], seen, sock

    def test_accept_and_reject(self):
        for pw, want in (('long-password-over-16-chars', 'accept'), ('bad', 'reject')):
            port, seen, sock = self.serve({'alice': 'long-password-over-16-chars'})
            got, msg = rdcli.radius_test('alice', pw, port=port, secret='k1')
            sock.close()
            self.assertEqual(got, want)
            self.assertEqual((seen['user'], seen['pw'], seen['ma']), ('alice', pw, True))
        self.assertEqual(msg, 'nope!!!')

    def test_wrong_secret_or_no_server_is_timeout(self):
        port, _, sock = self.serve({'alice': 'x'}, secret=b'other')
        self.assertEqual(rdcli.radius_test('alice', 'x', port=port, secret='k1', timeout=1)[0], 'timeout')   # 応答の署名が合わない
        sock.close()
        self.assertEqual(rdcli.radius_test('alice', 'x', port=1, timeout=0.5)[0], 'timeout')

    def test_command(self):
        port, _, sock = self.serve({'alice': 'secret123'}, secret=rdcli.SELF_KEY.encode())
        orig = rdcli.radius_test
        rdcli.radius_test = lambda u, p, **kw: orig(u, p, port=port, timeout=1)
        try:
            self.run_lines('enable', 'configure terminal', 'username alice password secret123', 'end')
            out = self.run_lines('test aaa group radius alice secret123 new-code')
        finally:
            rdcli.radius_test = orig
            sock.close()
        self.assertIn('successfully authenticated', out)
        out = self.run_lines('test aaa user nobody password x')
        self.assertIn('is not defined', out)

    def test_clients_conf_has_self_client(self):
        self.assertIn('ipaddr = 127.0.0.1', rdcli.render_clients(rdcli.default_cfg()))


if __name__ == '__main__':
    unittest.main()
