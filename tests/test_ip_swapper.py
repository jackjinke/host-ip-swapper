from datetime import datetime
import signal
import unittest
from urllib.parse import parse_qs

from recovery_harness import RecoveryHarness


class RecoveryRoundTests(unittest.TestCase):
    def fixture(self, **options):
        harness = RecoveryHarness(test_id=self.id(), **options)
        self.addCleanup(harness.close)
        return harness

    def assert_private_card(self, notice):
        payload = parse_qs(notice['body'])
        self.assertEqual(set(payload), {'title', 'desp'})
        title = payload['title'][0]
        self.assertTrue(title.startswith('[host] IP swap: '), title)
        lines = payload['desp'][0].split('\n\n')
        self.assertEqual(lines[0], 'Domain: host.example.com')
        self.assertEqual(len(lines), 4, lines)
        self.assertTrue(lines[1].startswith('Summary: '), lines)
        self.assertTrue(lines[2].startswith('Detail: '), lines)
        self.assertTrue(lines[3].startswith('Time: '), lines)
        self.assertIsNotNone(datetime.fromisoformat(lines[3][6:]).tzinfo)
        for secret in ['private-instance', '127.0.0.', '::ffff:', 'fixture-sendkey']:
            self.assertNotIn(secret, str(payload))
        self.assertLessEqual(len(title), 32)
        return title, lines[1], lines[2]
    def test_two_total_replacements_even_when_both_families_remain_unreachable(self):
        fixture = self.fixture()
        old4, old6 = fixture.ipv4, fixture.ipv6
        code, result, stdout, _ = fixture.run(
            environment={'HOST_IP_SWAP_MAX_RETRY': '999'})
        self.assertEqual(code, 1)
        self.assertEqual(result['attempts'], 2)
        self.assertEqual(fixture.replacements, 2)
        self.assertIn(f'Checking if {old4}:', stdout)
        self.assertIn(f'Checking if {old6}:', stdout)
        self.assertEqual(set(result['addresses']), {'v4', 'v6'})
        self.assertEqual(len(fixture.notifications), 1)
        title, _, detail = self.assert_private_card(fixture.notifications[0])
        self.assertEqual(title, '[host] IP swap: failed 1/3')
        self.assertIn('unreachable', detail)
    def test_three_failures_latch_across_process_restarts_and_address_modes(self):
        fixture = self.fixture()
        for count in range(1, 4):
            code, result, _, _ = fixture.run()
            self.assertEqual(code, 1)
            self.assertEqual(result['consecutive_failures'], count)
            self.assertEqual(result['attempts'], 2)
            self.assertEqual(result['paused'], count == 3)
        self.assertEqual(result['status'], 'paused')
        self.assertEqual(fixture.replacements, 6)
        self.assertEqual(len(fixture.notifications), 3)
        for notice in fixture.notifications:
            self.assert_private_card(notice)
        title = parse_qs(fixture.notifications[-1]['body'])['title'][0].lower()
        self.assertRegex(title, r'paus|circuit|open')
        before = list(fixture.mutations)
        for mode, force in [('v4-only', 'v4'), ('v6-only', 'v6'), ('dualstack', 'both')]:
            _, result, _, _ = fixture.run('--force-swap', force,
                                           environment={'IP_MODE': mode})
            self.assertTrue(result['paused'])
            self.assertEqual(result['attempts'], 0)
            self.assertEqual(result['consecutive_failures'], 3)
        self.assertEqual(fixture.mutations, before)
        self.assertEqual(len(fixture.notifications), 3)

    def test_natural_recovery_requires_ports_and_fresh_cloud_health_then_notifies_once(self):
        fixture = self.fixture(mode='v4-only')
        for _ in range(3):
            fixture.run()
        before = list(fixture.mutations)
        fixture.make_reachable()
        fixture.health = 'stale'
        _, result, _, _ = fixture.run()
        self.assertTrue(result['paused'])
        self.assertEqual(fixture.mutations, before)
        self.assertEqual(len(fixture.notifications), 3)
        fixture.health = 'good'
        code, result, _, stderr = fixture.run('--force-swap', 'v4')
        self.assertEqual(code, 0, stderr)
        self.assertEqual(result['status'], 'recovered')
        self.assertFalse(result['paused'])
        self.assertEqual(result['consecutive_failures'], 0)
        self.assertEqual(result['attempts'], 0)
        self.assertEqual(fixture.mutations, before)
        self.assertEqual(len(fixture.notifications), 4)
        title, summary, detail = self.assert_private_card(fixture.notifications[-1])
        self.assertEqual(title, '[host] IP swap: recovered')
        self.assertIn('without IP swap', summary)
        self.assertIn('reachable', detail)
        code, result, _, stderr = fixture.run()
        self.assertEqual(code, 0, stderr)
        self.assertEqual(result['status'], 'healthy')
        self.assertEqual(len(fixture.notifications), 4)

    def test_reset_clears_latch_but_never_bypasses_cloud_gate(self):
        fixture = self.fixture(mode='v4-only')
        for _ in range(3):
            fixture.run()
        before = list(fixture.mutations)
        code, result, _, stderr = fixture.run(event={'reset_circuit': True})
        self.assertEqual(code, 0, stderr)
        self.assertTrue(result['circuit_reset'])
        self.assertFalse(result['paused'])
        self.assertEqual(result['consecutive_failures'], 0)
        self.assertEqual(fixture.mutations, before)
        fixture.health = 'failed'
        code, result, _, _ = fixture.run('--force-swap', 'v4')
        self.assertEqual(code, 1)
        self.assertEqual(result['status'], 'blocked')
        self.assertEqual(result['consecutive_failures'], 1)
        self.assertEqual(result['attempts'], 0)
        self.assertEqual(fixture.mutations, before)

    def test_cloud_health_failures_block_all_mutations_even_with_force(self):
        failures = ['failed', 'stopped', 'missing-state', 'stale', 'future', 'denied',
                    'no-data', 'missing-data', 'missing-timestamp', 'missing-maximum',
                    'latest-failed', 'duplicate-failed', 'invalid-timestamp',
                    'boolean-maximum', 'text-maximum', 'nonbinary-maximum',
                    'negative-maximum', 'null-maximum', 'wrong-unit', 'missing-unit']
        for health in failures:
            with self.subTest(health=health):
                fixture = self.fixture(health=health, reachable=True)
                fixture.records['A'] = '127.0.0.90'
                fixture.records['AAAA'] = '::ffff:127.0.0.91'
                code, result, _, stderr = fixture.run('--force-swap', 'both')
                self.assertEqual(code, 1, stderr)
                self.assertEqual(result['status'], 'blocked')
                self.assertEqual(result['attempts'], 0)
                self.assertEqual(fixture.mutations, [])
                self.assertEqual(len(fixture.notifications), 1)
                title, _, detail = self.assert_private_card(fixture.notifications[0])
                self.assertEqual(title, '[host] IP swap: blocked 1/3')
                self.assertIn('AWS health gate:', detail)
    def test_health_becoming_bad_blocks_next_attempt_but_keeps_cleanup(self):
        fixture = self.fixture(mode='v4-only', bad_after=1)
        code, result, _, _ = fixture.run()
        self.assertEqual(code, 1)
        self.assertEqual(result['attempts'], 1)
        self.assertEqual(fixture.replacements, 1)
        self.assertEqual(result['status'], 'blocked')
        self.assertIn('ReleaseStaticIp', [item['operation'] for item in fixture.requests])
        self.assertEqual(len(fixture.notifications), 1)

    def test_dns_failure_still_releases_detached_ip_and_next_round_repairs_without_swap(self):
        fixture = self.fixture(mode='v4-only', replacement_reachable=True, dns_error=True)
        code, result, _, stderr = fixture.run()
        self.assertEqual(code, 1)
        self.assertEqual(result['attempts'], 1)
        self.assertTrue(stderr.strip())
        self.assertEqual(fixture.replacements, 1)
        releases = [item for item in fixture.requests if item['operation'] == 'ReleaseStaticIp']
        self.assertEqual([item['parameters']['staticIpName'] for item in releases], ['initial'])
        fixture.dns_error = False
        code, result, _, stderr = fixture.run()
        self.assertEqual(code, 0, stderr)
        self.assertEqual(result['attempts'], 0)
        self.assertEqual(fixture.replacements, 1)
        self.assertEqual(fixture.records['A'], fixture.ipv4)
        self.assertEqual(result['consecutive_failures'], 0)

    def test_cleanup_error_is_visible_and_counts_as_failed_round(self):
        fixture = self.fixture(mode='v4-only', replacement_reachable=True, release_error=True)
        code, result, _, stderr = fixture.run()
        self.assertEqual(code, 1)
        self.assertEqual(result['status'], 'failed')
        self.assertEqual(result['consecutive_failures'], 1)
        self.assertRegex(stderr.lower(), r'release|cleanup|unused')
        self.assertEqual(len(fixture.notifications), 1)
        title, _, detail = self.assert_private_card(fixture.notifications[0])
        self.assertEqual(title, '[host] IP swap: failed 1/3')
        self.assertIn('IPv4 cleanup:', detail)
    def test_busy_aws_operation_does_not_spend_a_second_logical_attempt(self):
        fixture = self.fixture(mode='v4-only', replacement_reachable=True, busy_attach=True)
        code, result, _, stderr = fixture.run()
        self.assertEqual(code, 0, stderr)
        self.assertEqual(result['attempts'], 1)
        self.assertEqual(fixture.replacements, 1)
        attaches = [item for item in fixture.requests if item['operation'] == 'AttachStaticIp']
        self.assertEqual(len(attaches), 2)
        self.assertEqual(attaches[0]['parameters'], attaches[1]['parameters'])

    def test_interruption_during_cloud_read_is_durable_unsuccessful_round(self):
        fixture = self.fixture(mode='v4-only', block_operation='GetInstance')
        process = fixture.start()
        self.assertTrue(fixture.blocked.wait(15), str(fixture.directory))
        process.send_signal(signal.SIGKILL)
        self.assertEqual(fixture.finish(process)[0], -signal.SIGKILL)
        self.assertEqual(fixture.mutations, [])
        fixture.block_operation = None
        fixture.unblock.set()
        code, result, _, _ = fixture.run()
        self.assertEqual(code, 1)
        self.assertEqual(result['consecutive_failures'], 2)
        self.assertEqual(result['attempts'], 2)
        self.assertEqual(fixture.replacements, 2)

    def test_killed_third_round_stays_paused_and_cannot_spend_more_budget(self):
        fixture = self.fixture(mode='v4-only')
        for count in [1, 2]:
            _, result, _, _ = fixture.run()
            self.assertEqual(result['consecutive_failures'], count)
        fixture.block_operation = 'AllocateStaticIp'
        process = fixture.start()
        self.assertTrue(fixture.blocked.wait(15), str(fixture.directory))
        self.assertTrue(any(path.stat().st_size for path in fixture.state_directory.rglob('*')
                            if path.is_file()))
        process.send_signal(signal.SIGKILL)
        code, _, _, _ = fixture.finish(process)
        self.assertEqual(code, -signal.SIGKILL)
        fixture.unblock.set()
        fixture.block_operation = None
        before = list(fixture.mutations)
        for _ in range(2):
            _, result, _, _ = fixture.run()
            self.assertTrue(result['paused'])
            self.assertEqual(result['consecutive_failures'], 3)
            self.assertEqual(result['attempts'], 0)
        self.assertEqual(fixture.mutations, before)
        self.assertEqual(fixture.replacements, 5)
        self.assertLessEqual(len(fixture.notifications), 3)

    def test_system_dns_healthy_fast_path_skips_dns_provider_api(self):
        fixture = self.fixture(reachable=True)
        fixture.system_dns = {'4': [fixture.ipv4], '6': [fixture.ipv6]}
        code, result, _, stderr = fixture.run()
        self.assertEqual(code, 0, stderr)
        self.assertEqual(result['status'], 'healthy')
        self.assertEqual(result['attempts'], 0)
        dns_reads = [item for item in fixture.requests
                     if item['operation'] == 'ListResourceRecordSets']
        self.assertEqual(dns_reads, [])
        self.assertEqual(fixture.notifications, [])

    def test_system_dns_stale_unreachable_checks_provider_ip_and_avoids_swap_when_healthy(self):
        fixture = self.fixture(mode='v4-only', reachable=True)
        fixture.system_dns = {'4': ['127.0.0.99']}
        code, result, stdout, stderr = fixture.run()
        self.assertEqual(code, 0, stderr)
        self.assertEqual(result['status'], 'healthy')
        self.assertEqual(result['attempts'], 0)
        self.assertEqual(fixture.replacements, 0)
        self.assertIn('Checking if 127.0.0.99:', stdout)
        self.assertIn(f'Checking if {fixture.ipv4}:', stdout)
        dns_reads = [item for item in fixture.requests
                     if item['operation'] == 'ListResourceRecordSets']
        self.assertEqual(len(dns_reads), 1)

    def test_system_dns_unreachable_consistent_with_provider_confirms_without_reprobe_and_swaps(self):
        fixture = self.fixture(mode='v4-only', reachable=False, replacement_reachable=True)
        old_ip = fixture.ipv4
        fixture.system_dns = {'4': [old_ip]}
        code, result, stdout, stderr = fixture.run()
        self.assertEqual(code, 0, stderr)
        self.assertEqual(result['status'], 'recovered')
        self.assertEqual(result['attempts'], 1)
        self.assertEqual(fixture.replacements, 1)
        self.assertEqual(stdout.count(f'Checking if {old_ip}:'), 1)
        self.assertEqual(len(fixture.notifications), 1)
        title, summary, detail = self.assert_private_card(fixture.notifications[0])
        self.assertEqual(title, '[host] IP swap: swapped 1/2')
        self.assertIn('Swapped IPv4', summary)
        self.assertIn('reachable', detail)

    def test_system_dns_stale_unreachable_and_provider_ip_also_unreachable_swaps(self):
        fixture = self.fixture(mode='v4-only', reachable=False, replacement_reachable=True)
        old_ip = fixture.ipv4
        fixture.system_dns = {'4': ['127.0.0.99']}
        code, result, stdout, stderr = fixture.run()
        self.assertEqual(code, 0, stderr)
        self.assertEqual(result['status'], 'recovered')
        self.assertEqual(result['attempts'], 1)
        self.assertIn('Checking if 127.0.0.99:', stdout)
        self.assertIn(f'Checking if {old_ip}:', stdout)

    def test_system_dns_reachable_decoy_mismatched_with_instance_falls_back_to_provider_and_repairs(self):
        fixture = self.fixture(mode='v4-only', reachable=False, replacement_reachable=True)
        fixture.listen('127.0.0.98')
        fixture.system_dns = {'4': ['127.0.0.98']}
        code, result, stdout, stderr = fixture.run()
        self.assertEqual(code, 0, stderr)
        self.assertEqual(result['status'], 'recovered')
        self.assertEqual(result['attempts'], 1)
        self.assertIn('Checking if 127.0.0.98:', stdout)
        self.assertEqual(fixture.records['A'], fixture.ipv4)
if __name__ == '__main__':
    unittest.main()
