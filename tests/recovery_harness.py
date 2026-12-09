"""Real SDK/TCP/process fixture; each instance keeps rerunnable evidence in /tmp."""
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shlex
import socket
import subprocess
import sys
import tempfile
import threading
from urllib.parse import parse_qs, urlparse
from xml.etree import ElementTree as ET
from xml.sax.saxutils import escape


ROOT = Path(__file__).resolve().parents[1]
RUNNER = Path(__file__).with_name('recovery_cli_runner.py')
MUTATIONS = {'AllocateStaticIp', 'AttachStaticIp', 'ReleaseStaticIp',
             'SetIpAddressType', 'ChangeResourceRecordSets'}
DONE = {'operations': [{'id': 'fixture-operation', 'status': 'Succeeded'}]}
NS = 'https://route53.amazonaws.com/doc/2013-04-01/'


class RecoveryHarness:
    def __init__(self, *, mode='dualstack', health='good', reachable=False,
                 replacement_reachable=False, dns_error=False, bad_after=0,
                 block_operation=None, busy_attach=False, release_error=False,
                 system_dns=None, test_id=None):
        self.directory = Path(tempfile.mkdtemp(prefix='host-ip-swapper-e2e-'))
        self.state_directory = self.directory / 'durable-state'
        self.state_directory.mkdir()
        self.options = dict(mode=mode, health=health, reachable=reachable,
                            replacement_reachable=replacement_reachable,
                            dns_error=dns_error, bad_after=bad_after,
                            block_operation=block_operation,
                            busy_attach=busy_attach, release_error=release_error)
        if test_id:
            self.options['test_id'] = test_id
        (self.directory / 'inputs.json').write_text(json.dumps(self.options, indent=2))
        self.mode, self.health = mode, health
        self.replacement_reachable = replacement_reachable
        self.dns_error, self.bad_after = dns_error, bad_after
        self.block_operation = block_operation
        self.busy_attach, self.release_error = busy_attach, release_error
        self.system_dns = {} if system_dns is None else dict(system_dns)
        self.blocked = threading.Event()
        self.unblock = threading.Event()
        self.requests = []
        self.sockets = []
        self.threads = []
        self.processes = []
        self.invocations = 0
        self.replacements = 0
        self.next_address = 20
        self.ipv4, self.ipv6 = '127.0.0.10', '::ffff:127.0.0.11'
        self.address_type = 'dualstack'
        self.records = {'A': self.ipv4, 'AAAA': self.ipv6}
        self.static_ips = {'initial': self.static_ip('initial', self.ipv4, True)}
        with socket.socket() as reserve:
            reserve.bind(('127.0.0.1', 0))
            self.port = reserve.getsockname()[1]
        if reachable:
            self.make_reachable()
        harness = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_GET(self):
                harness.handle(self)

            def do_POST(self):
                harness.handle(self)

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.server.daemon_threads = True
        self.server_thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.server_thread.start()
        endpoint = f'http://127.0.0.1:{self.server.server_port}'
        self.environment = dict(os.environ)
        for key in list(self.environment):
            if key.startswith(('AWS_', 'TEST_')) or key in {'HOST_INSTANCE_NAME', 'HOST_IP_SWAPPER_STATE_DIR'}:
                del self.environment[key]
        self.environment.update({
            'AWS_REGION': 'us-east-1', 'AWS_DEFAULT_REGION': 'us-east-1',
            'AWS_CREDENTIAL_PUBLIC_KEY': 'fixture-key',
            'AWS_CREDENTIAL_SECRET_KEY': 'fixture-secret',
            'AWS_ACCESS_KEY_ID': 'fixture-key', 'AWS_SECRET_ACCESS_KEY': 'fixture-secret',
            'AWS_EC2_METADATA_DISABLED': 'true', 'AWS_MAX_ATTEMPTS': '1',
            'AWS_CONFIG_FILE': os.devnull, 'AWS_SHARED_CREDENTIALS_FILE': os.devnull,
            'AWS_IGNORE_CONFIGURED_ENDPOINT_URLS': 'false',
            'AWS_ENDPOINT_URL': endpoint,
            'AWS_ENDPOINT_URL_LIGHTSAIL': endpoint,
            'AWS_ENDPOINT_URL_ROUTE_53': endpoint,
            'DNS_PROVIDER': 'ROUTE53', 'DNS_ZONE_ID': 'ZFIXTURE',
            'DNS_NAME': 'host.example.com', 'HOST_INSTANCE_NAME': 'private-instance',
            'HOST_IP_SWAPPER_STATE_DIR': str(self.state_directory), 'IP_MODE': mode,
            'OPEN_PORT': str(self.port), 'HEALTH_CHECK_TIMEOUT': '1',
            'HEALTH_CHECK_MAX_RETRY': '1', 'SERVERCHAN_ENABLED': 'true',
            'SERVERCHAN_SENDKEY': 'fixture-sendkey',
            'TEST_NOTIFICATION_LOG': str(self.directory / 'notifications.jsonl'),
            'NO_PROXY': '127.0.0.1,localhost', 'no_proxy': '127.0.0.1,localhost',
        })
        (self.directory / 'rerun.sh').write_text(
            '#!/bin/sh\ncd ' + shlex.quote(str(ROOT)) + '\n' +
            shlex.join([sys.executable, '-m', 'unittest', 'discover', '-s', 'tests',
                        '-p', 'test_*.py', '-v'] +
                       (['-k', test_id] if test_id else [])) + '\n')

    @staticmethod
    def static_ip(name, address, attached=False):
        value = {'name': name, 'ipAddress': address, 'isAttached': attached}
        if attached:
            value['attachedTo'] = 'private-instance'
        return value

    def listen(self, address):
        address = address.removeprefix('::ffff:')
        listener = socket.socket()
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind((address, self.port))
        listener.listen(32)
        listener.settimeout(0.1)
        self.sockets.append(listener)

        def accept():
            while listener.fileno() != -1:
                try:
                    connection, _ = listener.accept()
                    connection.close()
                except socket.timeout:
                    continue
                except OSError:
                    break

        thread = threading.Thread(target=accept, daemon=True)
        thread.start()
        self.threads.append(thread)

    def make_reachable(self):
        self.listen(self.ipv4)
        if self.address_type == 'dualstack':
            self.listen(self.ipv6)

    def new_address(self, version):
        address = f'127.0.0.{self.next_address}'
        self.next_address += 1
        if self.replacement_reachable:
            self.listen(address)
        return address if version == 4 else f'::ffff:{address}'

    def instance(self):
        value = {'name': 'private-instance', 'publicIpAddress': self.ipv4,
                 'ipv6Addresses': [self.ipv6] if self.address_type == 'dualstack' else [],
                 'ipAddressType': self.address_type}
        if self.health != 'missing-state':
            value['state'] = {'name': 'stopped' if self.health == 'stopped' else 'running'}
        return value

    def log_request(self, operation, parameters):
        entry = {'operation': operation, 'parameters': parameters}
        self.requests.append(entry)
        with (self.directory / 'aws-requests.jsonl').open('a') as output:
            output.write(json.dumps(entry) + '\n')

    def handle(self, handler):
        body = handler.rfile.read(int(handler.headers.get('Content-Length', '0')))
        target = handler.headers.get('X-Amz-Target')
        if target:
            operation = target.rsplit('.', 1)[-1]
            parameters = json.loads(body or b'{}')
            self.log_request(operation, parameters)
            result, status = self.lightsail(operation, parameters)
            if operation == self.block_operation:
                self.blocked.set()
                self.unblock.wait(30)
            payload = json.dumps(result).encode()
            content_type = 'application/x-amz-json-1.1'
        else:
            operation = ('ChangeResourceRecordSets' if handler.command == 'POST'
                         else 'ListResourceRecordSets')
            self.log_request(operation, {'path': handler.path, 'body': body.decode()})
            payload, status = self.route53(operation, handler.path, body)
            content_type = 'text/xml'
        try:
            handler.send_response(status)
            handler.send_header('Content-Type', content_type)
            handler.send_header('Content-Length', str(len(payload)))
            handler.end_headers()
            handler.wfile.write(payload)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def lightsail(self, operation, params):
        if operation == 'GetInstance':
            return {'instance': self.instance()}, 200
        if operation == 'GetInstances':
            return {'instances': [self.instance()]}, 200
        if operation == 'GetStaticIps':
            return {'staticIps': list(self.static_ips.values())}, 200
        if operation == 'GetStaticIp':
            return {'staticIp': self.static_ips[params['staticIpName']]}, 200
        if operation == 'GetInstanceMetricData':
            health = 'failed' if self.bad_after and self.replacements >= self.bad_after else self.health
            if health == 'denied':
                return {'__type': 'AccessDeniedException', 'message': 'fixture denied'}, 403
            if health == 'no-data':
                return {'metricName': 'StatusCheckFailed', 'metricData': []}, 200
            if health == 'missing-data':
                return {'metricName': 'StatusCheckFailed'}, 200
            point = {'timestamp': datetime.now(timezone.utc).timestamp(),
                     'maximum': 1 if health == 'failed' else 0, 'unit': 'Count'}
            if health == 'stale':
                point['timestamp'] = (datetime.now(timezone.utc) - timedelta(minutes=10)).timestamp()
            elif health == 'future':
                point['timestamp'] = (datetime.now(timezone.utc) + timedelta(minutes=10)).timestamp()
            elif health == 'missing-timestamp':
                del point['timestamp']
            elif health == 'missing-maximum':
                del point['maximum']
            elif health == 'invalid-timestamp':
                point['timestamp'] = 'not-a-timestamp'
            elif health == 'boolean-maximum':
                point['maximum'] = False
            elif health == 'text-maximum':
                point['maximum'] = '0'
            elif health == 'nonbinary-maximum':
                point['maximum'] = 2
            elif health == 'negative-maximum':
                point['maximum'] = -1
            elif health == 'null-maximum':
                point['maximum'] = None
            elif health == 'wrong-unit':
                point['unit'] = 'Percent'
            elif health == 'missing-unit':
                del point['unit']
            if health == 'duplicate-failed':
                return {'metricName': 'StatusCheckFailed',
                        'metricData': [point, dict(point, maximum=1)]}, 200
            if health in {'latest-good', 'latest-failed'}:
                older = dict(point, timestamp=point['timestamp'] - 60,
                             maximum=0 if health == 'latest-failed' else 1)
                point['maximum'] = 1 if health == 'latest-failed' else 0
                # Deliberately unsorted: the newest sample, not array order, decides health.
                return {'metricName': 'StatusCheckFailed', 'metricData': [point, older]}, 200
            return {'metricName': 'StatusCheckFailed', 'metricData': [point]}, 200
        if operation == 'AllocateStaticIp':
            name = params['staticIpName']
            self.static_ips[name] = self.static_ip(name, self.new_address(4))
            self.replacements += 1
            return DONE, 200
        if operation == 'AttachStaticIp':
            if self.busy_attach:
                self.busy_attach = False
                return {'__type': 'OperationFailureException',
                        'message': 'Another request is in progress. Try again after that request has finished.'}, 400
            for value in self.static_ips.values():
                value['isAttached'] = False
                value.pop('attachedTo', None)
            value = self.static_ips[params['staticIpName']]
            value.update(isAttached=True, attachedTo='private-instance')
            self.ipv4 = value['ipAddress']
            return DONE, 200
        if operation == 'ReleaseStaticIp':
            if self.release_error:
                return {'__type': 'AccessDeniedException', 'message': 'fixture release denied'}, 403
            del self.static_ips[params['staticIpName']]
            return DONE, 200
        if operation == 'SetIpAddressType':
            self.address_type = params['ipAddressType']
            if self.address_type == 'ipv4':
                self.replacements += 1
            else:
                self.ipv6 = self.new_address(6)
            return DONE, 200
        return {'__type': 'InvalidInputException', 'message': f'Unexpected fixture operation {operation}'}, 400

    def route53(self, operation, path, body):
        if operation == 'ChangeResourceRecordSets':
            if self.dns_error:
                return (f'<ErrorResponse xmlns="{NS}"><Error><Type>Sender</Type>'
                        '<Code>AccessDenied</Code><Message>fixture DNS denied</Message>'
                        '</Error><RequestId>fixture</RequestId></ErrorResponse>').encode(), 403
            root = ET.fromstring(body)
            for change in root.findall('.//{*}ResourceRecordSet'):
                self.records[change.find('{*}Type').text] = change.find('.//{*}Value').text
            return (f'<ChangeResourceRecordSetsResponse xmlns="{NS}"><ChangeInfo>'
                    '<Id>/change/fixture</Id><Status>INSYNC</Status>'
                    '<SubmittedAt>2026-11-16T00:00:00Z</SubmittedAt>'
                    '</ChangeInfo></ChangeResourceRecordSetsResponse>').encode(), 200
        query = parse_qs(urlparse(path).query)
        record_type = query.get('type', ['A'])[0]
        address = escape(self.records[record_type])
        return (f'<ListResourceRecordSetsResponse xmlns="{NS}"><ResourceRecordSets>'
                '<ResourceRecordSet><Name>host.example.com.</Name>'
                f'<Type>{record_type}</Type><TTL>60</TTL><ResourceRecords>'
                f'<ResourceRecord><Value>{address}</Value></ResourceRecord>'
                '</ResourceRecords></ResourceRecordSet></ResourceRecordSets>'
                '<IsTruncated>false</IsTruncated><MaxItems>2</MaxItems>'
                '</ListResourceRecordSetsResponse>').encode(), 200

    def start(self, *args, event=None, encoding=None, environment=None):
        self.invocations += 1
        prefix = self.directory / f'round-{self.invocations}'
        env = dict(self.environment)
        env['TEST_SYSTEM_DNS'] = json.dumps(self.system_dns)
        if environment:
            for key, value in environment.items():
                if value is None:
                    env.pop(key, None)
                else:
                    env[key] = value
        if event is not None:
            env['TEST_HANDLER_EVENT'] = json.dumps(event)
        if encoding:
            env['TEST_EVENT_ENCODING'] = encoding
        command = [sys.executable, str(RUNNER), *args]
        prefix.with_suffix('.input.json').write_text(json.dumps({
            'command': command, 'environment': {
                key: value for key, value in env.items()
                if key.startswith(('AWS_', 'HOST_', 'TEST_')) or key in {
                    'IP_MODE', 'OPEN_PORT', 'DNS_PROVIDER', 'DNS_ZONE_ID', 'DNS_NAME',
                    'HEALTH_CHECK_TIMEOUT', 'HEALTH_CHECK_MAX_RETRY',
                    'SERVERCHAN_ENABLED', 'SERVERCHAN_SENDKEY'}},
            'event': event}, indent=2))
        process = subprocess.Popen(command, cwd=ROOT, env=env, text=True,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.processes.append(process)
        process.artifact_prefix = prefix
        return process

    def finish(self, process):
        stdout, stderr = process.communicate(timeout=25)
        process.artifact_prefix.with_suffix('.stdout').write_text(stdout)
        process.artifact_prefix.with_suffix('.stderr').write_text(stderr)
        result = None
        for line in reversed(stdout.splitlines()):
            try:
                candidate = json.loads(line)
            except ValueError:
                continue
            if isinstance(candidate, dict):
                result = candidate
                break
        evidence = {'exit_code': process.returncode, 'result': result}
        process.artifact_prefix.with_suffix('.result.json').write_text(json.dumps(evidence, indent=2))
        return process.returncode, result, stdout, stderr

    def run(self, *args, **kwargs):
        return self.finish(self.start(*args, **kwargs))

    @property
    def mutations(self):
        return [item for item in self.requests if item['operation'] in MUTATIONS]

    @property
    def notifications(self):
        path = self.directory / 'notifications.jsonl'
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def close(self):
        for process in self.processes:
            if process.poll() is None:
                process.kill()
                self.finish(process)
        self.unblock.set()
        self.server.shutdown()
        self.server.server_close()
        for listener in self.sockets:
            listener.close()
