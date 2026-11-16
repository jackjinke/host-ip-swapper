import unittest

from recovery_harness import RecoveryHarness


class EntrypointTests(unittest.TestCase):
    def fixture(self, **options):
        harness = RecoveryHarness(test_id=self.id(), **options)
        self.addCleanup(harness.close)
        return harness

    def assert_result(self, result, **expected):
        self.assertIsInstance(result, dict)
        self.assertTrue({'dns', 'addresses', 'attempts', 'consecutive_failures',
                         'paused', 'status'}.issubset(result))
        self.assertEqual(result['dns'], 'host.example.com')
        for key, value in expected.items():
            self.assertEqual(result[key], value, key)

    def test_cli_healthy_dualstack_is_quiet_and_read_only(self):
        fixture = self.fixture(reachable=True)
        code, result, _, stderr = fixture.run()
        self.assertEqual(code, 0, stderr)
        self.assert_result(result, status='healthy', attempts=0,
                           consecutive_failures=0, paused=False)
        self.assertEqual(result['addresses'], {'v4': fixture.ipv4, 'v6': fixture.ipv6})
        self.assertEqual(fixture.mutations, [])
        self.assertEqual(fixture.notifications, [])
        metrics = [item['parameters'] for item in fixture.requests
                   if item['operation'] == 'GetInstanceMetricData']
        self.assertTrue(metrics)
        for request in metrics:
            self.assertEqual(request['metricName'], 'StatusCheckFailed')
            self.assertEqual(request['period'], 60)
            self.assertEqual(request['unit'], 'Count')
            self.assertEqual(request['statistics'], ['Maximum'])

    def test_latest_cloud_sample_wins_over_older_failure(self):
        fixture = self.fixture(reachable=True, health='latest-good')
        code, result, _, stderr = fixture.run()
        self.assertEqual(code, 0, stderr)
        self.assert_result(result, status='healthy', attempts=0)
        self.assertEqual(fixture.mutations, [])

    def test_healthy_provider_address_repairs_stale_dns_without_notification(self):
        fixture = self.fixture(reachable=True)
        fixture.records = {'A': '127.0.0.90', 'AAAA': '::ffff:127.0.0.91'}
        code, result, _, stderr = fixture.run()
        self.assertEqual(code, 0, stderr)
        self.assert_result(result, status='healthy', attempts=0)
        self.assertEqual(fixture.records, {'A': fixture.ipv4, 'AAAA': fixture.ipv6})
        self.assertEqual(fixture.replacements, 0)
        self.assertEqual(fixture.notifications, [])

    def test_force_replaces_healthy_address_and_aligns_dns(self):
        fixture = self.fixture(mode='v4-only', reachable=True, replacement_reachable=True)
        initial = fixture.ipv4
        code, result, _, stderr = fixture.run('--force-swap', 'v4')
        self.assertEqual(code, 0, stderr)
        self.assert_result(result, status='recovered', attempts=1, consecutive_failures=0)
        self.assertNotEqual(fixture.ipv4, initial)
        self.assertEqual(result['addresses']['v4'], fixture.ipv4)
        self.assertEqual(fixture.records['A'], fixture.ipv4)
        self.assertEqual(len(fixture.notifications), 1)

    def test_dict_string_and_bytes_events_accept_force_mode(self):
        for encoding in [None, 'string', 'bytes']:
            with self.subTest(encoding=encoding):
                fixture = self.fixture(mode='v4-only', reachable=True,
                                       replacement_reachable=True)
                code, result, _, stderr = fixture.run(
                    event={'force_swap': 'v4'}, encoding=encoding)
                self.assertEqual(code, 0, stderr)
                self.assert_result(result, attempts=1, status='recovered')

    def test_failed_round_emits_json_and_stderr_and_nonzero_exit(self):
        fixture = self.fixture(mode='v4-only')
        code, result, _, stderr = fixture.run()
        self.assertEqual(code, 1)
        self.assertTrue(stderr.strip())
        self.assert_result(result, status='failed', attempts=2,
                           consecutive_failures=1, paused=False)
        self.assertEqual(fixture.replacements, 2)
        self.assertEqual(len(fixture.notifications), 1)

    def test_handler_failure_exposes_recovery_failed_result(self):
        fixture = self.fixture(mode='v4-only')
        code, result, _, stderr = fixture.run(event={})
        self.assertEqual(code, 1)
        self.assertIn('RecoveryFailed:', stderr)
        self.assert_result(result, attempts=2, consecutive_failures=1)

    def test_configuration_errors_do_not_contact_cloud(self):
        cases = [
            ({'OPEN_PORT': value}, {}) for value in [None, 'invalid', '0', '65536']
        ] + [
            ({'IP_MODE': 'v7'}, {}),
            ({'HOST_INSTANCE_NAME': None}, {}),
            ({}, {'force_swap': True}),
            ({'IP_MODE': 'v4-only'}, {'force_swap': 'both'}),
            ({}, []),
            ({}, {'reset_circuit': True, 'force_swap': 'both'}),
        ]
        fixture = self.fixture()
        for environment, event in cases:
            with self.subTest(environment=environment, event=event):
                code, _, _, stderr = fixture.run(environment=environment, event=event)
                self.assertEqual(code, 1)
                self.assertTrue(stderr.strip())
        self.assertEqual(fixture.requests, [])

    def test_no_ephemeral_fallback_for_invalid_state_directory(self):
        fixture = self.fixture()
        invalid = fixture.directory / 'regular-file'
        invalid.write_text('not a directory')
        code, _, _, stderr = fixture.run(
            environment={'HOST_IP_SWAPPER_STATE_DIR': str(invalid)})
        self.assertEqual(code, 1)
        self.assertTrue(stderr.strip())
        self.assertEqual(fixture.mutations, [])

    def test_reset_is_reset_only_and_force_combination_is_rejected(self):
        fixture = self.fixture(mode='v4-only')
        fixture.run()
        before = len(fixture.requests)
        code, result, _, stderr = fixture.run('--reset-circuit')
        self.assertEqual(code, 0, stderr)
        self.assertTrue(result['circuit_reset'])
        self.assertEqual(result['consecutive_failures'], 0)
        self.assertFalse(result['paused'])
        self.assertEqual(len(fixture.requests), before)
        code, _, _, _ = fixture.run('--reset-circuit', '--force-swap', 'v4')
        self.assertNotEqual(code, 0)
        self.assertEqual(len(fixture.requests), before)


if __name__ == '__main__':
    unittest.main()
