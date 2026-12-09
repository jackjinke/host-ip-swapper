import copy
import json
import os
from pathlib import Path
import shlex
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import cloudflare

from host_ip_swapper.dns.cloudflare_helper import CloudFlareHelper
from host_ip_swapper.dns.route53_helper import Route53Helper


class Route53Tests(unittest.TestCase):
    def setUp(self):
        with patch('host_ip_swapper.dns.route53_helper.boto3.client') as client:
            self.helper = Route53Helper('zone', 'region', 'key', 'secret')
        self.client = client.return_value
        self.record = {'Name': 'host.example.', 'Type': 'A', 'TTL': 3600,
                       'ResourceRecords': [{'Value': '192.0.2.1'}]}
        self.client.list_resource_record_sets.return_value = {
            'ResourceRecordSets': [self.record], 'IsTruncated': False}

    def test_reads_control_plane_and_preserves_ttl_on_update(self):
        self.assertEqual(self.helper.get_current_ip('HOST.example'), '192.0.2.1')
        self.helper.update_dns_with_ip('host.example.', '192.0.2.2')
        changes = self.client.change_resource_record_sets.call_args.kwargs['ChangeBatch']['Changes']
        self.assertEqual(changes, [{'Action': 'UPSERT', 'ResourceRecordSet': {
            'Name': 'host.example.', 'Type': 'A', 'TTL': 3600,
            'ResourceRecords': [{'Value': '192.0.2.2'}]}}])
        self.assertEqual(self.record['ResourceRecords'], [{'Value': '192.0.2.1'}])

    def test_ipv6_reads_and_updates_aaaa_record(self):
        with patch('host_ip_swapper.dns.route53_helper.boto3.client') as client:
            helper = Route53Helper('zone', 'region', 'key', 'secret', ip_version=6)
        record = {'Name': 'host.example.', 'Type': 'AAAA', 'TTL': 300,
                  'ResourceRecords': [{'Value': '2001:db8::1'}]}
        client.return_value.list_resource_record_sets.return_value = {
            'ResourceRecordSets': [record]}

        self.assertEqual(helper.get_current_ip('host.example'), '2001:db8::1')
        helper.update_dns_with_ip('host.example', '2001:db8::2')

        client.return_value.list_resource_record_sets.assert_called_with(
            HostedZoneId='zone', StartRecordName='host.example.',
            StartRecordType='AAAA', MaxItems='2')
        change = client.return_value.change_resource_record_sets.call_args.kwargs
        self.assertEqual(change['ChangeBatch']['Changes'][0]['ResourceRecordSet']['Type'], 'AAAA')
        self.assertEqual(change['ChangeBatch']['Changes'][0]['ResourceRecordSet']['ResourceRecords'],
                         [{'Value': '2001:db8::2'}])

    def test_rejects_missing_neighbor_multiple_alias_and_routing_records(self):
        neighbor = dict(self.record, Name='other.example.')
        alias = {'Name': 'host.example.', 'Type': 'A', 'AliasTarget': {
            'DNSName': 'target.example.', 'HostedZoneId': 'zone', 'EvaluateTargetHealth': False}}
        multiple = dict(self.record, ResourceRecords=[{'Value': '192.0.2.1'}, {'Value': '192.0.2.3'}])
        weighted = dict(self.record, SetIdentifier='weighted', Weight=1)
        health_checked = dict(self.record, HealthCheckId='check')
        for records in ([], [neighbor], [alias], [multiple], [weighted], [health_checked],
                        [self.record, self.record]):
            with self.subTest(records=records):
                self.client.list_resource_record_sets.return_value = {'ResourceRecordSets': records}
                with self.assertRaises(ValueError):
                    self.helper.get_current_ip('host.example')
                with self.assertRaises(ValueError):
                    self.helper.update_dns_with_ip('host.example', '192.0.2.2')
                self.client.change_resource_record_sets.assert_not_called()

    def test_read_failure_does_not_mutate(self):
        self.client.list_resource_record_sets.side_effect = RuntimeError('permission denied')
        with self.assertRaises(RuntimeError):
            self.helper.update_dns_with_ip('host.example', '192.0.2.2')
        self.client.change_resource_record_sets.assert_not_called()

    def test_rejects_invalid_current_and_replacement_addresses(self):
        self.record['ResourceRecords'][0]['Value'] = '2001:db8::1'
        with self.assertRaises(ValueError):
            self.helper.get_current_ip('host.example')
        with self.assertRaises(ValueError):
            self.helper.update_dns_with_ip('host.example', 'not-an-ip')
        self.client.change_resource_record_sets.assert_not_called()


class CloudflareTests(unittest.TestCase):
    def setUp(self):
        self.record = {'id': 'record', 'name': 'host.example', 'type': 'A',
                       'content': '192.0.2.1', 'proxied': True, 'ttl': 1,
                       'comment': 'keep me', 'tags': ['owner:team'],
                       'settings': {'ipv4_only': True},
                       'meta': {'future_server_metadata': 'keep this too'}}
        self.pages = None
        self.status = {'GET': 200, 'PATCH': 200}
        self.status_sequence = {}
        self.page_status = {}
        self.requests = []
        self.responses = []
        self.helpers = []
        self.artifact = Path(tempfile.mkdtemp(prefix='cloudflare-sdk-'))
        fixture = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                self.respond()

            def do_PATCH(self):
                self.respond()

            def do_PUT(self):
                self.respond()

            def do_POST(self):
                self.respond()

            def do_DELETE(self):
                self.respond()

            def respond(self):
                url = urlsplit(self.path)
                body = self.rfile.read(int(self.headers.get('Content-Length', 0)))
                request = {
                    'method': self.command, 'path': url.path,
                    'query': parse_qs(url.query),
                    'headers': dict(self.headers.items()),
                    'body': json.loads(body) if body else None,
                }
                fixture.requests.append(request)
                sequence = fixture.status_sequence.get(self.command)
                if sequence:
                    status = sequence.pop(0)
                else:
                    status = fixture.status.get(self.command, 405)
                expected_path = '/client/v4/zones/zone/dns_records'
                if url.path != expected_path + (
                        '' if self.command == 'GET' else '/record'):
                    status = 404
                if self.command == 'GET':
                    page = int(request['query'].get('page', ['1'])[0])
                    status = fixture.page_status.get(page, status)
                if status == 'drop':
                    self.close_connection = True
                    return
                response = {'success': status == 200, 'errors': [], 'messages': []}
                if status != 200:
                    response['errors'] = [{'code': 10000, 'message': 'permission denied'}]
                elif self.command == 'GET':
                    page = int(request['query'].get('page', ['1'])[0])
                    pages = fixture.pages if fixture.pages is not None else [[fixture.record]]
                    records = pages[page - 1] if 0 < page <= len(pages) else []
                    response['result'] = copy.deepcopy(records)
                    response['result_info'] = {
                        'page': page, 'per_page': 2, 'count': len(records),
                        'total_count': sum(len(items) for items in pages),
                        'total_pages': len(pages),
                    }
                else:
                    fixture.record.update(request['body'])
                    response['result'] = copy.deepcopy(fixture.record)
                fixture.responses.append({'status': status, 'body': response})
                encoded = json.dumps(response).encode()
                self.send_response(status)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.thread = threading.Thread(
            target=self.server.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True)
        self.thread.start()
        self.addCleanup(self.finish_fixture)
        self.environment = patch.dict(os.environ, {
            'CLOUDFLARE_BASE_URL': 'http://127.0.0.1:{}/client/v4'.format(
                self.server.server_port),
            'CLOUDFLARE_API_KEY': 'configured-credential',
            'CLOUDFLARE_EMAIL': '',
            'CLOUDFLARE_API_TOKEN': 'unrelated-sdk-token',
            'CLOUDFLARE_API_USER_SERVICE_KEY': 'unrelated-service-key',
            'CLOUDFLARE_CUSTOM_HEADERS': '',
            'NO_PROXY': '127.0.0.1',
            'no_proxy': '127.0.0.1',
        })
        self.environment.start()
        self.addCleanup(self.environment.stop)

    def finish_fixture(self):
        for helper in self.helpers:
            helper.client.close()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        result = getattr(self._outcome, 'result', None)
        failures = [detail for test, detail in
                    getattr(result, 'failures', []) + getattr(result, 'errors', [])
                    if test is self or getattr(test, 'test_case', None) is self]
        artifacts = {
            'inputs.json': {'test': self.id(), 'responses': self.responses},
            'requests.json': self.requests,
            'results.json': {'passed': not failures, 'failures': failures,
                             'final_record': self.record},
        }
        for name, value in artifacts.items():
            (self.artifact / name).write_text(json.dumps(value, indent=2) + '\n')
        command = '{} -m unittest {}'.format(shlex.quote(sys.executable), self.id())
        (self.artifact / 'rerun.txt').write_text(
            'cd {} && PYTHONPATH=tests {}\n'.format(
                shlex.quote(str(Path(__file__).resolve().parents[1])), command))

    def helper(self, ip_version=4, email='account@example.com'):
        helper = CloudFlareHelper('zone', email, 'configured-credential', ip_version)
        self.helpers.append(helper)
        return helper

    def assert_no_mutations(self, requests):
        self.assertTrue(all(request['method'] == 'GET' for request in requests), requests)

    def test_reads_and_updates_both_families_without_clobbering_metadata(self):
        for family, record_type, current, replacement in (
                (4, 'A', '192.0.2.1', '192.0.2.2'),
                (6, 'AAAA', '2001:db8::1', '2001:db8::2')):
            with self.subTest(family=family):
                self.record.update(type=record_type, content=current, name='HOST.example.')
                self.record.update(proxied=family == 4, ttl=1 if family == 4 else 300,
                                   settings={'ipv4_only': family == 4})
                original = copy.deepcopy(self.record)
                start = len(self.requests)
                helper = self.helper(family)
                self.assertEqual(helper.get_current_ip('HOST.example.'), current)
                helper.update_dns_with_ip('HOST.example.', replacement)
                requests = self.requests[start:]
                self.assertEqual(self.record, dict(original, content=replacement))
                self.assertEqual([r['method'] for r in requests],
                                 ['GET', 'GET', 'GET', 'GET', 'PATCH'])
                for request in requests[:-1]:
                    self.assertEqual(request['path'], '/client/v4/zones/zone/dns_records')
                    self.assertEqual(request['query'], {
                        'name.exact': ['host.example'], 'match': ['all'],
                        'type': [record_type], 'per_page': ['2'],
                        'page': request['query']['page'],
                    })
                self.assertEqual([r['query']['page'] for r in requests[:-1]],
                                 [['1'], ['2'], ['1'], ['2']])
                self.assertEqual(requests[-1]['path'],
                                 '/client/v4/zones/zone/dns_records/record')
                self.assertEqual(requests[-1]['body'], {'content': replacement})

    def test_preserves_global_key_auth_when_email_is_present(self):
        self.helper().get_current_ip('host.example')
        for request in self.requests:
            headers = {key.lower(): value for key, value in request['headers'].items()}
            self.assertEqual(headers.get('x-auth-email'), 'account@example.com')
            self.assertEqual(headers.get('x-auth-key'), 'configured-credential')
            self.assertNotIn('authorization', headers)
            self.assertNotIn('x-auth-user-service-key', headers)

    def test_preserves_bearer_auth_without_email_despite_api_key_environment(self):
        self.helper(email=None).get_current_ip('host.example')
        for request in self.requests:
            headers = {key.lower(): value for key, value in request['headers'].items()}
            self.assertEqual(headers.get('authorization'),
                             'Bearer ' + 'configured-credential')
            self.assertNotIn('x-auth-email', headers)
            self.assertNotIn('x-auth-key', headers)
            self.assertNotIn('x-auth-user-service-key', headers)

    def test_rejects_missing_duplicate_and_inexact_records_without_mutation(self):
        cases = (
            [],
            [[self.record, dict(self.record, id='second')]],
            [[self.record], [dict(self.record, id='second')], [self.record]],
            [[dict(self.record, type='CNAME')]],
            [[dict(self.record, type='AAAA', content='2001:db8::1')]],
            [[dict(self.record, name='other.example')]],
        )
        helper = self.helper()
        for pages in cases:
            with self.subTest(pages=pages):
                self.pages = pages
                original = copy.deepcopy(self.record)
                for operation in (lambda: helper.get_current_ip('host.example'),
                                  lambda: helper.update_dns_with_ip(
                                      'host.example', '192.0.2.2')):
                    start = len(self.requests)
                    with self.assertRaises(ValueError):
                        operation()
                    requests = self.requests[start:]
                    self.assertLessEqual(len(requests), 2)
                    self.assert_no_mutations(requests)
                    self.assertEqual(self.record, original)

    def test_rejects_invalid_current_addresses_for_both_families(self):
        for family, invalid, replacement in (
                (4, '2001:db8::1', '192.0.2.2'),
                (4, 'not-an-ip', '192.0.2.2'),
                (6, '192.0.2.1', '2001:db8::2'),
                (6, 'not-an-ip', '2001:db8::2')):
            with self.subTest(family=family, invalid=invalid):
                self.record.update(type='A' if family == 4 else 'AAAA', content=invalid)
                helper = self.helper(family)
                start = len(self.requests)
                with self.assertRaises(ValueError):
                    helper.get_current_ip('host.example')
                with self.assertRaises(ValueError):
                    helper.update_dns_with_ip('host.example', replacement)
                self.assert_no_mutations(self.requests[start:])

    def test_rejects_invalid_replacements_before_any_http_request(self):
        for family, invalid in ((4, '2001:db8::2'), (4, 'not-an-ip'),
                                (6, '192.0.2.2'), (6, 'not-an-ip')):
            with self.subTest(family=family, invalid=invalid):
                helper = self.helper(family)
                with self.assertRaises(ValueError):
                    helper.update_dns_with_ip('host.example', invalid)
        self.assertEqual(self.requests, [])

    def test_rejects_unsupported_address_family_before_any_http_request(self):
        with self.assertRaises(ValueError):
            self.helper(ip_version=5)
        self.assertEqual(self.requests, [])

    def test_non_retryable_read_errors_propagate_without_mutation_or_retries(self):
        helper = self.helper()
        original = copy.deepcopy(self.record)
        self.status['GET'] = 403
        for operation in (lambda: helper.get_current_ip('host.example'),
                          lambda: helper.update_dns_with_ip('host.example', '192.0.2.2')):
            with self.subTest(operation=operation):
                start = len(self.requests)
                with self.assertRaises(cloudflare.PermissionDeniedError):
                    operation()
                self.assertEqual(len(self.requests[start:]), 1)
                self.assert_no_mutations(self.requests[start:])
                self.assertEqual(self.record, original)

    def test_transient_read_and_write_errors_retry_and_recover(self):
        helper = self.helper()
        self.status_sequence['GET'] = ['drop', 503, 200]
        self.assertEqual(helper.get_current_ip('host.example'), '192.0.2.1')
        self.assertGreaterEqual(len(self.requests), 3)
        start = len(self.requests)
        self.status_sequence['PATCH'] = ['drop', 503, 200]
        helper.update_dns_with_ip('host.example', '192.0.2.2')
        patches = [r for r in self.requests[start:] if r['method'] == 'PATCH']
        self.assertEqual(len(patches), 3)
        self.assertEqual(self.record['content'], '192.0.2.2')

    def test_persistent_server_errors_exhaust_retries_without_clobbering_metadata(self):
        helper = self.helper()
        original = copy.deepcopy(self.record)
        self.status['GET'] = 503
        start = len(self.requests)
        with self.assertRaises(cloudflare.InternalServerError):
            helper.get_current_ip('host.example')
        self.assertEqual(len(self.requests[start:]), 3)
        self.assert_no_mutations(self.requests[start:])
        self.status['GET'] = 200
        self.status['PATCH'] = 503
        start = len(self.requests)
        with self.assertRaises(cloudflare.InternalServerError):
            helper.update_dns_with_ip('host.example', '192.0.2.2')
        self.assertEqual([r['method'] for r in self.requests[start:]],
                         ['GET', 'GET', 'PATCH', 'PATCH', 'PATCH'])
        self.assertEqual(self.record, original)

    def test_two_records_on_first_page_stop_pagination(self):
        helper = self.helper()
        # Two records on page one require no second request, even when more exist.
        self.pages = [[self.record, dict(self.record, id='second')], [self.record]]
        with self.assertRaises(ValueError):
            helper.update_dns_with_ip('host.example', '192.0.2.2')
        self.assertEqual(len(self.requests), 1)
        self.assert_no_mutations(self.requests)

    def test_later_page_read_error_propagates_without_mutation(self):
        helper = self.helper()
        self.page_status[2] = 403
        original = copy.deepcopy(self.record)
        with self.assertRaises(cloudflare.PermissionDeniedError):
            helper.update_dns_with_ip('host.example', '192.0.2.2')
        self.assertEqual([r['query']['page'] for r in self.requests], [['1'], ['2']])
        self.assert_no_mutations(self.requests)
        self.assertEqual(self.record, original)

    def test_non_retryable_write_errors_propagate_without_retries_or_metadata_changes(self):
        helper = self.helper()
        original = copy.deepcopy(self.record)
        self.status['PATCH'] = 403
        start = len(self.requests)
        with self.assertRaises(cloudflare.PermissionDeniedError):
            helper.update_dns_with_ip('host.example', '192.0.2.2')
        self.assertEqual([r['method'] for r in self.requests[start:]],
                         ['GET', 'GET', 'PATCH'])
        self.assertEqual(self.requests[-1]['body'], {'content': '192.0.2.2'})
        self.assertEqual(self.record, original)

if __name__ == '__main__':
    unittest.main()
