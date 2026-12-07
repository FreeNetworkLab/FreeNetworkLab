"""fnl-syslog-fwd（ルーターのログの送信）の、設定の読み取りと、パケットの形のテスト（Python だけ。FRR は動かさない）"""
import importlib.machinery
import importlib.util
import os
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
_loader = importlib.machinery.SourceFileLoader('fwd', os.path.join(HERE, 'fnl-syslog-fwd'))
_spec = importlib.util.spec_from_loader('fwd', _loader)
fwd = importlib.util.module_from_spec(_spec)
_loader.exec_module(fwd)


class ParseTest(unittest.TestCase):
    def test_destination_level_facility(self):
        t = 'log file /var/log/frr/syslog@10.0.20.10.log errors\nlog facility local5\n'
        self.assertEqual(fwd.parse_conf(t), ('10.0.20.10', 3, 'local5', '/var/log/frr/syslog@10.0.20.10.log'))

    def test_short_name_without_directory(self):
        # FRR は、相対のファイル名の頭に / を付けて、running-config に残す
        got = fwd.parse_conf('log file //syslog@10.0.20.10 informational\nlog facility local5\n')
        self.assertEqual(got, ('10.0.20.10', 6, 'local5', '//syslog@10.0.20.10'))

    def test_defaults(self):
        got = fwd.parse_conf('log file /var/log/frr/syslog@10.0.20.10.log')
        self.assertEqual(got[1:3], (7, 'local7'))   # レベル：すべて、facility：Cisco の既定

    def test_other_log_file_is_not_a_destination(self):
        self.assertIsNone(fwd.parse_conf('log file /var/log/frr/frr.log informational\nlog facility local5\n'))
        self.assertIsNone(fwd.parse_conf(''))

    def test_bad_facility_is_ignored(self):
        self.assertEqual(fwd.parse_conf('log file /var/log/frr/syslog@1.2.3.4.log\nlog facility nope')[2], 'local7')


class PacketTest(unittest.TestCase):
    def test_severity_from_record_priority(self):
        self.assertEqual(fwd.severity_of('2026/12/02 06:10:00.123 errors: BGP: x'), 3)
        self.assertEqual(fwd.severity_of('2026/12/02 06:10:00 notifications: %ADJCHANGE: neighbor 10.0.0.2 Up'), 5)
        self.assertEqual(fwd.severity_of('2026/12/02 06:10:00 BGP: no priority'), 6)

    def test_packet_is_cisco_style(self):
        self.assertEqual(fwd.packet('*Dec  2 06:10:00.000: %LINK-3-UPDOWN: x', 7, 'local7', 3), b'<187>7: *Dec  2 06:10:00.000: %LINK-3-UPDOWN: x')
        self.assertTrue(fwd.packet('x', 1, 'local5', 5).startswith(b'<173>1: '))


if __name__ == '__main__':
    unittest.main()
