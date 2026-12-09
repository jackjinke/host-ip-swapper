from datetime import datetime
from io import BytesIO
import os
import unittest
from unittest.mock import patch
from urllib.error import URLError
from urllib.parse import parse_qs

from host_ip_swapper.server_chan import MAX_TITLE_LENGTH, format_title, notify


class ServerChanTests(unittest.TestCase):
    def setUp(self):
        environment = patch.dict(os.environ, {
            'SERVERCHAN_ENABLED': 'true',
            'SERVERCHAN_SENDKEY': 'test-sendkey',
        })
        environment.start()
        self.addCleanup(environment.stop)
        transport = patch('host_ip_swapper.server_chan.urlopen')
        self.send = transport.start()
        self.addCleanup(transport.stop)
        self.send.return_value = BytesIO(b'{"code":0}')

    def test_both_enable_flag_and_key_are_required(self):
        for enabled, key in [('', 'test-sendkey'), ('false', 'test-sendkey'), ('true', ''), ('true', '  ')]:
            with self.subTest(enabled=enabled, key_present=bool(key)), patch.dict(os.environ, {
                'SERVERCHAN_ENABLED': enabled, 'SERVERCHAN_SENDKEY': key,
            }):
                notify('IP replaced', 'host.example.com')
        self.send.assert_not_called()

    def test_notification_contains_only_compact_title_domain_summary_detail_and_timestamp(self):
        notify(
            'failed 1/3',
            'us1.sorcery.link',
            'Round failed (failures 1/3, attempts 2/2)',
            'IPv6 port 443 unreachable after swapping IPv6',
        )
        self.send.assert_called_once()
        request = self.send.call_args.args[0]
        payload = parse_qs(request.data.decode('utf-8'))
        self.assertEqual(set(payload), {'title', 'desp'})
        self.assertEqual(payload['title'], ['[us1] IP swap: failed 1/3'])
        self.assertLessEqual(len(payload['title'][0]), MAX_TITLE_LENGTH)
        domain, summary, detail, timestamp = payload['desp'][0].split('\n\n')
        self.assertEqual(domain, 'Domain: us1.sorcery.link')
        self.assertEqual(summary, 'Summary: Round failed (failures 1/3, attempts 2/2)')
        self.assertEqual(detail, 'Detail: IPv6 port 443 unreachable after swapping IPv6')
        self.assertIsNotNone(datetime.fromisoformat(timestamp.removeprefix('Time: ')).tzinfo)
        self.assertNotIn('192.0.2.', str(payload))
        self.assertNotIn('private-instance', str(payload))
        self.assertNotIn('test-sendkey', str(payload))

    def test_title_preserves_action_for_long_host_label_and_handles_blank_dns(self):
        title = format_title('failed 1/3', 'very-long-service-name.example.com')
        self.assertLessEqual(len(title), MAX_TITLE_LENGTH)
        self.assertTrue(title.endswith('] IP swap: failed 1/3'))
        self.assertEqual(format_title('recovered', ''), 'IP swap: recovered')

    def test_notification_without_summary_omits_summary_line_and_caps_title_length(self):
        notify('x' * 50, 'host.example.com')
        self.send.assert_called_once()
        payload = parse_qs(self.send.call_args.args[0].data.decode('utf-8'))
        self.assertEqual(len(payload['title'][0]), MAX_TITLE_LENGTH)
        self.assertTrue(payload['title'][0].startswith('[host] IP swap: '))
        domain, timestamp = payload['desp'][0].split('\n\n')
        self.assertEqual(domain, 'Domain: host.example.com')
        self.assertIsNotNone(datetime.fromisoformat(timestamp.removeprefix('Time: ')).tzinfo)
    def test_transport_failures_are_best_effort_and_do_not_leak_sendkey(self):
        for response in [URLError('https://sctapi.ftqq.com/test-sendkey.send'), b'{"code":400,"message":"test-sendkey"}', b'not-json']:
            with self.subTest(response_type=type(response).__name__):
                self.send.side_effect = response if isinstance(response, Exception) else None
                if isinstance(response, bytes):
                    self.send.return_value = BytesIO(response)
                with self.assertLogs('host_ip_swapper.server_chan', level='WARNING') as logs:
                    notify('Recovery failed', 'host.example.com')
                self.assertNotIn('test-sendkey', str(logs.output))
