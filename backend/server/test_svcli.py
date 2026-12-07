"""svcli（サーバーのノードの CLI）と svsvc（syslog・TFTP）のテスト。dnsmasq・ip コマンドは使わず、設定ファイルの生成・コマンドの解釈・小さなサービスを確かめる。"""
import io
import os
import socket
import struct
import tempfile
import threading
import unittest
from contextlib import redirect_stdout

import svcli
import svsvc


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = self.tmp.name
        svcli.RUN_DIR = t
        svcli.RUNNING = os.path.join(t, 'running.json')
        svcli.STARTUP = os.path.join(t, 'startup.json')
        svcli.DNSMASQ_CONF = os.path.join(t, 'dnsmasq.conf')
        svcli.LEASES = os.path.join(t, 'leases')
        svcli.WWW = os.path.join(t, 'www')
        svcli.SYSLOG_FILE = os.path.join(t, 'syslog.log')
        svcli.TFTP_ROOT = os.path.join(t, 'tftp')
        self.cli = svcli.Cli()

    def tearDown(self):
        self.tmp.cleanup()

    def run_lines(self, *lines):
        out = io.StringIO()
        with redirect_stdout(out):
            for ln in lines:
                self.cli.execute(ln)
        return out.getvalue()

    def cfg(self):
        return svcli.load(svcli.RUNNING)


class ValidationTest(unittest.TestCase):
    def test_mask(self):
        self.assertEqual(svcli.mask_to_prefix('255.255.255.0'), 24)
        self.assertEqual(svcli.mask_to_prefix('255.255.0.0'), 16)
        self.assertIsNone(svcli.mask_to_prefix('255.0.255.0'))
        self.assertIsNone(svcli.mask_to_prefix('0.0.0.0'))
        self.assertIsNone(svcli.mask_to_prefix('255.255.255.255'))
        self.assertIsNone(svcli.mask_to_prefix('abc'))

    def test_network(self):
        self.assertEqual(svcli.norm_network('10.0.10.0', '255.255.255.0'), '10.0.10.0/24')
        self.assertEqual(svcli.norm_network('10.0.10.0/24'), '10.0.10.0/24')
        self.assertIsNone(svcli.norm_network('10.0.10.5', '255.255.255.0'))   # ホスト部が残っている
        self.assertIsNone(svcli.norm_network('10.0.10.0/31'))
        self.assertIsNone(svcli.norm_network('::1/64'))

    def test_ip_name(self):
        self.assertTrue(svcli.valid_ip('10.0.0.1'))
        self.assertFalse(svcli.valid_ip('127.0.0.1'))
        self.assertFalse(svcli.valid_ip('224.0.0.1'))
        self.assertFalse(svcli.valid_ip('10.0.0'))
        self.assertTrue(svcli.valid_name('web.lab'))
        self.assertFalse(svcli.valid_name('-bad'))
        self.assertFalse(svcli.valid_name('a b'))
        self.assertTrue(svcli.valid_ifaddr('10.0.20.10/24'))
        self.assertFalse(svcli.valid_ifaddr('10.0.20.10'))

    def test_free_ranges(self):
        import ipaddress
        net = ipaddress.ip_network('10.0.10.0/24')
        ip = lambda s: int(ipaddress.ip_address(s))   # noqa: E731
        segs = svcli.free_ranges(net, [(ip('10.0.10.1'), ip('10.0.10.9')), (ip('10.0.10.100'),) * 2])
        text = [(str(ipaddress.ip_address(a)), str(ipaddress.ip_address(b))) for a, b in segs]
        self.assertEqual(text, [('10.0.10.10', '10.0.10.99'), ('10.0.10.101', '10.0.10.254')])
        self.assertEqual(svcli.free_ranges(net, []), [(ip('10.0.10.1'), ip('10.0.10.254'))])


class ConfigTest(Base):
    def test_dhcp_pool_commands(self):
        out = self.run_lines('enable', 'configure terminal', 'ip dhcp pool LAN10', 'network 10.0.10.0 255.255.255.0',
                             'default-router 10.0.10.1', 'dns-server 10.0.20.10 8.8.8.8', 'domain-name lab.local', 'lease 0 12', 'end')
        self.assertNotIn('%', out)
        p = self.cfg()['pools']['LAN10']
        self.assertEqual(p['network'], '10.0.10.0/24')
        self.assertEqual(p['router'], '10.0.10.1')
        self.assertEqual(p['dns'], ['10.0.20.10', '8.8.8.8'])
        self.assertEqual(p['domain'], 'lab.local')
        self.assertEqual(p['lease_hours'], 12)
        self.assertEqual(self.cli.mode, 'exec')

    def test_network_prefix_form_and_errors(self):
        self.run_lines('enable', 'conf t', 'ip dhcp pool P', 'network 10.0.5.0/24')
        self.assertEqual(self.cfg()['pools']['P']['network'], '10.0.5.0/24')
        out = self.run_lines('network 10.0.5.7 255.255.255.0')
        self.assertIn('Invalid network', out)
        self.assertEqual(self.cfg()['pools']['P']['network'], '10.0.5.0/24')
        self.assertIn('Invalid input', self.run_lines('network 10.0.5.0 255.0.255.0'))

    def test_no_pool_and_excluded(self):
        self.run_lines('enable', 'conf t', 'ip dhcp pool P', 'exit', 'ip dhcp excluded-address 10.0.10.1 10.0.10.9',
                       'ip dhcp excluded-address 10.0.10.100', 'ip dhcp excluded-address 10.0.10.9 10.0.10.1')
        self.assertEqual(self.cfg()['excluded'], [['10.0.10.1', '10.0.10.9'], ['10.0.10.100', '10.0.10.100']])
        self.run_lines('no ip dhcp excluded-address 10.0.10.100', 'no ip dhcp pool P')
        self.assertEqual(self.cfg()['excluded'], [['10.0.10.1', '10.0.10.9']])
        self.assertEqual(self.cfg()['pools'], {})

    def test_dns_and_services(self):
        self.run_lines('enable', 'conf t', 'ip host Web.Lab 10.0.20.10', 'ip name-server 8.8.8.8 1.1.1.1', 'ip http server',
                       'ntp master', 'service syslog', 'service tftp')
        c = self.cfg()
        self.assertEqual(c['hosts'], {'web.lab': '10.0.20.10'})
        self.assertEqual(c['nameservers'], ['8.8.8.8', '1.1.1.1'])
        self.assertEqual(c['services'], {'http': True, 'syslog': True, 'ntp': True, 'tftp': True})
        self.run_lines('no ip host web.lab', 'no ip http server', 'no ntp master', 'no service syslog', 'no service tftp', 'no ip name-server')
        c = self.cfg()
        self.assertEqual((c['hosts'], c['nameservers']), ({}, []))
        self.assertFalse(any(c['services'].values()))

    def test_http_page_text(self):
        self.run_lines('enable', 'conf t', 'ip http page Hello  from my   server')
        self.assertEqual(self.cfg()['page'], 'Hello  from my   server')
        self.assertIn('ip http page Hello  from my   server', svcli.render_running({**self.cfg(), 'services': {**self.cfg()['services'], 'http': True}}))
        self.run_lines('no ip http page')
        self.assertIsNone(self.cfg()['page'])

    def test_interface_and_gateway(self):
        self.run_lines('enable', 'conf t', 'interface eth1', 'ip address 10.0.20.10/24', 'exit', 'ip default-gateway 10.0.20.1')
        c = self.cfg()
        self.assertEqual(c['interfaces']['eth1']['ip'], '10.0.20.10/24')
        self.assertEqual(c['gateway'], '10.0.20.1')

    def test_abbreviations_and_modes(self):
        self.run_lines('en', 'conf t', 'ip dhcp po X')
        self.assertEqual(self.cli.mode, 'dhcp')
        self.assertEqual(self.cli.prompt(), 'server-1(dhcp-config)#')
        self.run_lines('exit')
        self.assertEqual(self.cli.mode, 'config')

    def test_write_and_show_startup(self):
        self.run_lines('enable', 'conf t', 'hostname srv9', 'end')
        self.assertIn('startup-config is not present', self.run_lines('show startup-config'))
        self.assertIn('[OK]', self.run_lines('write memory'))
        self.assertEqual(svcli.load(svcli.STARTUP)['hostname'], 'srv9')
        self.assertIn('hostname srv9', self.run_lines('show startup-config'))


class RenderTest(Base):
    def make(self):
        self.run_lines('enable', 'conf t', 'interface eth1', 'ip address 10.0.20.10/24', 'exit',
                       'ip host web.lab 10.0.20.10', 'ip dhcp excluded-address 10.0.10.1 10.0.10.9',
                       'ip dhcp pool LAN10', 'network 10.0.10.0 255.255.255.0', 'default-router 10.0.10.1',
                       'dns-server 10.0.20.10', 'domain-name lab.local', 'lease 2', 'end')

    def test_dnsmasq(self):
        self.make()
        text = svcli.render_dnsmasq(self.cfg())
        self.assertIn('address=/web.lab/10.0.20.10', text)
        self.assertIn('local=/web.lab/', text)   # AAAA を REFUSED にしない
        self.assertIn('no-resolv', text)
        self.assertIn('dhcp-range=set:LAN10,10.0.10.10,10.0.10.254,255.255.255.0,48h', text)   # .1〜.9 は除外、ルーター .1 も除外
        self.assertIn('dhcp-option=tag:LAN10,option:router,10.0.10.1', text)
        self.assertIn('dhcp-option=tag:LAN10,option:dns-server,10.0.20.10', text)
        self.assertIn('dhcp-option=tag:LAN10,option:domain-name,lab.local', text)
        self.assertIn('except-interface=eth0', text)

    def test_dnsmasq_unset_options_are_not_sent(self):
        self.run_lines('enable', 'conf t', 'ip dhcp pool P', 'network 10.0.5.0/24', 'end')
        text = svcli.render_dnsmasq(self.cfg())
        self.assertIn('dhcp-option=tag:P,option:router\n', text)
        self.assertIn('dhcp-option=tag:P,option:dns-server\n', text)

    def test_dnsmasq_own_address_and_router_excluded(self):
        self.run_lines('enable', 'conf t', 'interface eth1', 'ip address 10.0.10.5/24', 'exit', 'ip dhcp pool P',
                       'network 10.0.10.0/24', 'default-router 10.0.10.1', 'end')
        text = svcli.render_dnsmasq(self.cfg())
        self.assertIn('10.0.10.2,10.0.10.4,', text)
        self.assertIn('10.0.10.6,10.0.10.254,', text)

    def test_pool_without_network_is_skipped_in_dnsmasq(self):
        self.run_lines('enable', 'conf t', 'ip dhcp pool P', 'end')
        # network 未設定のプールは、範囲を出さない（落ちない）
        text = svcli.render_dnsmasq(self.cfg())
        self.assertNotIn('dhcp-range', text)

    def test_nameservers(self):
        self.run_lines('enable', 'conf t', 'ip name-server 8.8.8.8', 'end')
        text = svcli.render_dnsmasq(self.cfg())
        self.assertIn('server=8.8.8.8', text)
        self.assertNotIn('no-resolv', text)

    def test_running_config_roundtrip(self):
        self.make()
        self.run_lines('conf t', 'ip http server', 'ip http page Hi there', 'service syslog', 'ntp master', 'end')
        out = self.run_lines('show running-config')
        for line in ['hostname server-1', ' ip address 10.0.20.10/24', 'ip host web.lab 10.0.20.10', 'ip dhcp excluded-address 10.0.10.1 10.0.10.9',
                     'ip dhcp pool LAN10', ' network 10.0.10.0 255.255.255.0', ' default-router 10.0.10.1', ' dns-server 10.0.20.10',
                     ' domain-name lab.local', ' lease 2', 'ip http server', 'ip http page Hi there', 'ntp master', 'service syslog']:
            self.assertIn(line, out)
        self.assertNotIn('service tftp', out)

    def test_page_is_escaped(self):
        self.run_lines('enable', 'conf t', 'ip http page <script>x</script>')
        page = svcli.render_page(self.cfg())
        self.assertNotIn('<script>', page)
        self.assertIn('&lt;script&gt;', page)
        self.assertIn('Welcome to FreeNetworkLab server server-1', svcli.render_page(svcli.default_cfg()))

    def test_write_configs_and_wanted_processes(self):
        self.make()
        self.run_lines('conf t', 'ip http server', 'service syslog', 'service tftp', 'ntp master', 'end')
        c = self.cfg()
        self.assertEqual(svcli.write_configs(c), {'dnsmasq', 'http'})
        self.assertEqual(svcli.write_configs(c), set())
        self.assertTrue(os.path.exists(os.path.join(svcli.WWW, 'index.html')))
        self.assertEqual(sorted(svcli.wanted_processes(c)), ['dnsmasq', 'http', 'ntp', 'syslog', 'tftp'])
        self.assertEqual(svcli.wanted_processes(svcli.default_cfg()), {})   # IP が無ければ、何も動かさない


class ShowTest(Base):
    def test_show_dhcp_binding(self):
        self.assertIn('No DHCP bindings', self.run_lines('show ip dhcp binding'))
        with open(svcli.LEASES, 'w') as f:
            f.write('1900000000 aa:bb:cc:00:00:02 10.0.10.11 pc2 *\n0 aa:bb:cc:00:00:01 10.0.10.10 * *\n')
        out = self.run_lines('show ip dhcp binding').splitlines()
        self.assertIn('10.0.10.10', out[1])      # IP の順
        self.assertIn('infinite', out[1])
        self.assertIn('10.0.10.11', out[2])
        self.assertIn('pc2', out[2])

    def test_show_pools_hosts_services(self):
        self.run_lines('enable', 'conf t', 'ip dhcp pool P', 'network 10.0.5.0/24', 'end', 'conf t', 'ip host a.lab 10.0.0.1', 'end')
        self.assertIn('10.0.5.0/24', self.run_lines('show ip dhcp pool'))
        self.assertIn('% No such pool', self.run_lines('show ip dhcp pool Z'))
        self.assertIn('a.lab', self.run_lines('show hosts'))
        out = self.run_lines('show services')
        self.assertIn('DHCP    on', out)
        self.assertIn('Web     off', out)

    def test_show_logging_with_pipe(self):
        with open(svcli.SYSLOG_FILE, 'w') as f:
            f.write('2026-12-02 12:00:00 10.0.10.1 local7.err %LINK-3-UPDOWN: down\n2026-12-02 12:00:01 10.0.10.2 daemon.info started\n')
        out = self.run_lines('enable', 'show logging | include local7')
        self.assertIn('LINK-3-UPDOWN', out)
        self.assertNotIn('started', out)
        self.assertIn('Syslog reception is off', self.run_lines('show logging'))
        self.run_lines('clear logging')
        self.assertIn('No syslog messages yet', self.run_lines('show logging'))

    def test_show_tftp_and_ntp(self):
        os.makedirs(svcli.TFTP_ROOT)
        with open(os.path.join(svcli.TFTP_ROOT, 'r1-confg'), 'w') as f:
            f.write('hostname r1\n')
        out = self.run_lines('show tftp')
        self.assertIn('r1-confg', out)
        self.assertIn('TFTP server is off', out)
        self.assertIn('NTP server is off', self.run_lines('show ntp status'))


class SetupTest(Base):
    def feed(self, *answers):
        it = iter(answers)

        def fake(prompt=''):
            try:
                return next(it)
            except StopIteration:
                raise EOFError
        self.cli.read = fake

    def run_fn(self, fn, *a):
        out = io.StringIO()
        with redirect_stdout(out):
            fn(*a)
        return out.getvalue()

    def test_initial_setup_asks_ip_then_gateway_and_saves(self):
        svcli.current_ifaces = lambda: ['eth0', 'eth1']
        self.feed('', 'bad', '10.0.20.10/24', '10.0.20.1', 'y')
        out = self.run_fn(self.cli.initial_setup)
        self.assertIn('This setting is required', out)
        self.assertEqual(self.cfg()['interfaces']['eth1']['ip'], '10.0.20.10/24')
        self.assertEqual(self.cfg()['gateway'], '10.0.20.1')
        self.assertTrue(os.path.exists(svcli.STARTUP))
        self.assertEqual(self.cli.missing_setup(), [])

    def test_no_setup_when_ip_exists(self):
        self.run_lines('enable', 'conf t', 'interface eth1', 'ip address 10.0.0.2/24', 'end')
        self.feed()
        self.assertEqual(self.run_fn(self.cli.initial_setup), '')

    def test_menu_pool_add_and_command_text(self):
        self.feed('LAN10', '10.0.10.0/24', '10.0.10.1', '10.0.20.10', '', '0')
        out = self.run_fn(self.cli.menu_pool_add)
        self.assertIn('ip dhcp pool LAN10', out)
        self.assertIn('default-router 10.0.10.1', out)
        p = self.cfg()['pools']['LAN10']
        self.assertEqual((p['network'], p['router'], p['dns'], p['lease_hours']), ('10.0.10.0/24', '10.0.10.1', ['10.0.20.10'], 24))

    def test_menu_excluded_add_and_del(self):
        self.feed('10.0.10.1', '10.0.10.9')
        out = self.run_fn(self.cli.menu_excluded_add)
        self.assertIn('ip dhcp excluded-address 10.0.10.1 10.0.10.9', out)
        self.feed('10.0.10.20', '')
        self.run_fn(self.cli.menu_excluded_add)
        self.assertEqual(self.cfg()['excluded'], [['10.0.10.1', '10.0.10.9'], ['10.0.10.20', '10.0.10.20']])
        self.feed('1')
        out = self.run_fn(self.cli.menu_excluded_del)
        self.assertIn('no ip dhcp excluded-address 10.0.10.1 10.0.10.9', out)
        self.assertEqual(self.cfg()['excluded'], [['10.0.10.20', '10.0.10.20']])

    def test_menu_services_toggle_several_at_once(self):
        self.feed('3', '')   # 1つ切り替えて、空で戻る
        out = self.run_fn(self.cli.menu_services)
        self.assertIn('ntp master', out)
        self.assertTrue(self.cfg()['services']['ntp'])
        self.feed('1 2 4', '')   # まとめて（メニューを出入りしない）
        out = self.run_fn(self.cli.menu_services)
        self.assertEqual([self.cfg()['services'][k] for k in ('http', 'syslog', 'ntp', 'tftp')], [True, True, True, True])
        for want in ('ip http server', 'service syslog', 'service tftp'):
            self.assertIn(want, out)
        self.feed('3', '')
        self.assertIn('no ntp master', self.run_fn(self.cli.menu_services))
        self.assertFalse(self.cfg()['services']['ntp'])

    def test_menu_services_all_none_and_bad_input(self):
        self.feed('all', '')
        self.run_fn(self.cli.menu_services)
        self.assertTrue(all(self.cfg()['services'].values()))
        self.feed('9', 'x', 'none', '')   # 範囲外・文字は、聞き直す
        out = self.run_fn(self.cli.menu_services)
        self.assertEqual(out.count('Invalid input'), 2)
        self.assertFalse(any(self.cfg()['services'].values()))

    def test_menu_host_add_del(self):
        self.feed('Web.Lab', '10.0.20.10')
        self.run_fn(self.cli.menu_host_add)
        self.assertEqual(self.cfg()['hosts'], {'web.lab': '10.0.20.10'})
        self.feed('1')
        self.assertIn('no ip host web.lab', self.run_fn(self.cli.menu_host_del))

    def test_menu_closes(self):
        self.feed('13', '0')
        out = self.run_fn(self.cli.do_menu, None)
        self.assertIn('==== FreeNetworkLab server menu ====', out)
        self.assertIn('[DHCP pools]', out)


class SupervisorTest(unittest.TestCase):
    def test_start_replace_and_stop(self):
        sup = svcli.Supervisor()
        sup.reconcile({'a': ['sleep', '60']})
        p = sup.procs['a']
        self.assertIsNone(p.poll())
        sup.reconcile({'a': ['sleep', '60']})
        self.assertIs(sup.procs['a'], p)                      # 変わらなければ、そのまま
        sup.reconcile({'a': ['sleep', '60']}, restart=['a'])
        self.assertIsNot(sup.procs['a'], p)                   # 再起動の指定
        sup.reconcile({'a': ['sleep', '61']})
        p2 = sup.procs['a']
        sup.reconcile({'a': ['sleep', '61']})
        self.assertIs(sup.procs['a'], p2)
        p2.kill()
        p2.wait()
        sup.reconcile({'a': ['sleep', '61']})
        self.assertIsNot(sup.procs['a'], p2)                  # 落ちたら起こし直す
        sup.stop()
        self.assertEqual(sup.procs, {})


class SyslogParseTest(unittest.TestCase):
    A = ('10.0.10.1', 514)

    def p(self, raw):
        return svsvc.parse_syslog(raw, self.A, now=0)

    def body(self, raw):
        return self.p(raw)[len('1970-01-01 00:00:00 10.0.10.1 '):] if False else ' '.join(self.p(raw).split(' ')[3:])

    def test_cisco_style(self):
        # <189> = local7(23)*8 + notice(5)
        line = self.p(b'<189>123: *Dec  2 12:00:00.123: %LINK-3-UPDOWN: Interface eth1, changed state to down')
        self.assertIn(' 10.0.10.1 local7.notice 123: ', line)
        self.assertIn('%LINK-3-UPDOWN', line)

    def test_linux_rfc3164(self):
        self.assertIn(' daemon.info Dec  2 12:00:00 host sshd[12]: hello', self.p(b'<30>Dec  2 12:00:00 host sshd[12]: hello'))
        self.assertIn(' kern.emerg ', self.p(b'<0>boom'))
        self.assertIn(' auth.crit ', self.p(b'<34>su: bad'))   # 34 = 4*8+2

    def test_rfc5424_version_removed(self):
        line = self.p(b'<165>1 2026-12-02T12:00:00Z host app 1 ID47 - message text')
        self.assertIn(' local4.notice 2026-12-02T12:00:00Z host app 1 ID47 - message text', line)

    def test_broken_input_is_kept(self):
        self.assertIn(' user.notice no priority here', self.p(b'no priority here'))
        self.assertIn(' user.notice <999>x', self.p(b'<999>x'))
        self.assertIn(' user.notice <abc>x', self.p(b'<abc>x'))
        self.assertTrue(self.p(b'').endswith('user.notice'))

    def test_multiline_and_binary(self):
        line = self.p(b'<14>a\nb\x00\xff')
        self.assertEqual(line.count('\n'), 0)
        self.assertIn('user.info a b', line)

    def test_timestamp_and_source(self):
        self.assertTrue(self.p(b'<14>x').startswith('1970-01-01 '))

    def test_trim_file(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, 'log')
            with open(p, 'w') as f:
                f.write(''.join(f'line {i}\n' for i in range(100)))
            svsvc.trim_file(p, max_bytes=10, keep_lines=5)
            self.assertEqual(open(p).read().splitlines(), [f'line {i}' for i in range(95, 100)])


class SyslogReceiverTest(unittest.TestCase):
    def test_receives_over_udp(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, 'sub', 'syslog.log')
            stop = threading.Event()
            probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            probe.bind(('127.0.0.1', 0))
            port = probe.getsockname()[1]
            probe.close()
            t = threading.Thread(target=svsvc.syslog_receiver, args=(path, port, '127.0.0.1', stop))
            t.start()
            try:
                c = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                for _ in range(50):
                    c.sendto(b'<189>%SYS-5-CONFIG_I: Configured from console', ('127.0.0.1', port))
                    import time
                    time.sleep(0.05)
                    if os.path.exists(path) and 'CONFIG_I' in open(path).read():
                        break
                self.assertIn('127.0.0.1 local7.notice %SYS-5-CONFIG_I', open(path).read())
            finally:
                stop.set()
                t.join(5)


class TftpTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = os.path.join(self.tmp.name, 'root')
        self.stop = threading.Event()
        ready = threading.Event()
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        probe.bind(('127.0.0.1', 0))
        self.port = probe.getsockname()[1]
        probe.close()
        self.t = threading.Thread(target=svsvc.tftp_server, args=(self.root, self.port, '127.0.0.1', self.stop, True, ready))
        self.t.start()
        self.assertTrue(ready.wait(5))

    def tearDown(self):
        self.stop.set()
        self.t.join(5)
        self.tmp.cleanup()

    def client(self):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(3)
        return s

    def get(self, name):
        s = self.client()
        s.sendto(struct.pack('!H', 1) + name.encode() + b'\x00octet\x00', ('127.0.0.1', self.port))
        data, n = b'', 1
        while True:
            pkt, srv = s.recvfrom(4096)
            op, blk = struct.unpack('!HH', pkt[:4])
            if op == 5:
                return ('error', blk, pkt[4:-1].decode())
            self.assertEqual((op, blk), (3, n))
            data += pkt[4:]
            s.sendto(struct.pack('!HH', 4, blk), srv)
            if len(pkt) - 4 < 512:
                return data
            n += 1

    def put(self, name, data):
        s = self.client()
        s.sendto(struct.pack('!H', 2) + name.encode() + b'\x00octet\x00', ('127.0.0.1', self.port))
        pkt, srv = s.recvfrom(4096)
        self.assertEqual(struct.unpack('!HH', pkt[:4]), (4, 0))
        chunks = [data[i:i + 512] for i in range(0, len(data), 512)]
        if not data or len(data) % 512 == 0:
            chunks.append(b'')
        for n, c in enumerate(chunks, 1):
            s.sendto(struct.pack('!HH', 3, n) + c, srv)
            ack, _ = s.recvfrom(4096)
            self.assertEqual(struct.unpack('!HH', ack[:4]), (4, n))

    def test_write_then_read_various_sizes(self):
        for size in (0, 1, 511, 512, 513, 1024, 5000):
            data = bytes((i * 7) % 256 for i in range(size))
            self.put(f'f{size}', data)
            self.assertEqual(open(os.path.join(self.root, f'f{size}'), 'rb').read(), data)
            self.assertEqual(self.get(f'f{size}'), data)

    def test_missing_file(self):
        res = self.get('nothing')
        self.assertEqual(res[0], 'error')
        self.assertEqual(res[1], 1)

    def test_path_traversal_refused(self):
        os.makedirs(self.root, exist_ok=True)
        with open(os.path.join(self.tmp.name, 'secret'), 'w') as f:
            f.write('x')
        self.assertEqual(self.get('../secret')[:2], ('error', 2))
        self.assertEqual(self.get('/etc/passwd')[:2], ('error', 1))   # root の中の etc/passwd として見る → 無い

    def test_tftp_path(self):
        self.assertIsNone(svsvc.tftp_path('/srv/tftp', '../x'))
        self.assertIsNone(svsvc.tftp_path('/srv/tftp', ''))
        self.assertIsNone(svsvc.tftp_path('/srv/tftp', '/'))
        self.assertEqual(svsvc.tftp_path('/srv/tftp', '/r1-confg'), '/srv/tftp/r1-confg')
        self.assertEqual(svsvc.tftp_path('/srv/tftp', 'a/b'), '/srv/tftp/a/b')


if __name__ == '__main__':
    unittest.main()
