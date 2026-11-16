# -*- coding: utf8 -*-
import argparse
from collections.abc import Mapping
import json
import logging
import os
import signal
import sys

from host_ip_swapper.address_mode import AddressMode, ForceSwapMode
from host_ip_swapper.dns.cloudflare_helper import CloudFlareHelper
from host_ip_swapper.dns.route53_helper import Route53Helper
from host_ip_swapper.health_check.open_port_checker import OpenPortChecker
from host_ip_swapper.host.lightsail_helper import LightsailHelper
from host_ip_swapper.ip_swapper import RecoveryFailed, RecoveryRound
from host_ip_swapper.recovery_state import RecoveryState

AWS_REGION = os.getenv('AWS_REGION')
AWS_CREDENTIAL_PUBLIC_KEY = os.getenv('AWS_CREDENTIAL_PUBLIC_KEY')
AWS_CREDENTIAL_SECRET_KEY = os.getenv('AWS_CREDENTIAL_SECRET_KEY')
DNS_PROVIDER = os.getenv('DNS_PROVIDER')
DNS_ZONE_ID = os.getenv('DNS_ZONE_ID')
DNS_NAME = os.getenv('DNS_NAME')
IP_MODE = os.getenv('IP_MODE', AddressMode.DUALSTACK.value)
HOST_INSTANCE_NAME = os.getenv('HOST_INSTANCE_NAME')
STATE_DIR = os.getenv('HOST_IP_SWAPPER_STATE_DIR', '/var/lib/host-ip-swapper')
CLOUDFLARE_EMAIL = os.getenv('CLOUDFLARE_EMAIL')
CLOUDFLARE_API_KEY = os.getenv('CLOUDFLARE_API_KEY')
OPEN_PORT = os.getenv('OPEN_PORT')
HEALTH_CHECK_TIMEOUT = os.getenv('HEALTH_CHECK_TIMEOUT')
HEALTH_CHECK_MAX_RETRY = os.getenv('HEALTH_CHECK_MAX_RETRY')


def _positive_or_default(value, default, name):
    try:
        parsed = int(value)
        if parsed > 0:
            return parsed
    except (TypeError, ValueError):
        pass
    print(f'No valid {name} value found; using default {default}')
    return default


def main_handler(event, context):
    config_logger()
    event_dict = event if isinstance(event, Mapping) else json.loads(event)
    if not isinstance(event_dict, Mapping):
        raise ValueError('Event must be a JSON object')
    try:
        address_mode = AddressMode(IP_MODE)
    except ValueError:
        raise ValueError('IP_MODE must be v4-only, v6-only, or dualstack') from None
    try:
        force_swap = ForceSwapMode(event_dict.get('force_swap', ForceSwapMode.OFF.value))
    except ValueError:
        raise ValueError('force_swap must be off, v4, v6, or both') from None
    if not set(force_swap.families).issubset(address_mode.families):
        raise ValueError('force_swap targets an address family disabled by IP_MODE')
    reset = event_dict.get('reset_circuit', False)
    if type(reset) is not bool:
        raise ValueError('reset_circuit must be a boolean')
    if reset and force_swap is not ForceSwapMode.OFF:
        raise ValueError('reset_circuit is reset-only; do not combine it with force_swap')
    try:
        port = int(OPEN_PORT)
    except (TypeError, ValueError):
        raise ValueError('OPEN_PORT must be an integer between 1 and 65535') from None
    if not 1 <= port <= 65535:
        raise ValueError('OPEN_PORT must be an integer between 1 and 65535')
    if not AWS_REGION or not HOST_INSTANCE_NAME or not DNS_NAME:
        raise ValueError('AWS_REGION, HOST_INSTANCE_NAME and DNS_NAME are required')
    if DNS_PROVIDER not in ('ROUTE53', 'CLOUDFLARE'):
        raise ValueError('Invalid or unsupported DNS provider')
    if not STATE_DIR:
        raise ValueError('HOST_IP_SWAPPER_STATE_DIR must be a durable writable directory')

    # Identity, not DNS/address mode, defines the shared budget for this instance.
    state = RecoveryState(STATE_DIR, f'{AWS_REGION}/{HOST_INSTANCE_NAME}')
    if reset:
        with state.locked():
            state.succeed()
        return {'dns': DNS_NAME, 'circuit_reset': True,
                'consecutive_failures': 0, 'paused': False}

    checker = OpenPortChecker(
        timeout=_positive_or_default(HEALTH_CHECK_TIMEOUT, 5, 'HEALTH_CHECK_TIMEOUT'),
        max_retry=_positive_or_default(HEALTH_CHECK_MAX_RETRY, 3, 'HEALTH_CHECK_MAX_RETRY'))
    hosts = {}
    dns_helpers = {}
    for family in address_mode.families:
        hosts[family] = LightsailHelper(
            region=AWS_REGION, access_key=AWS_CREDENTIAL_PUBLIC_KEY,
            secret_key=AWS_CREDENTIAL_SECRET_KEY, instance_name=HOST_INSTANCE_NAME,
            ip_version=family)
        if DNS_PROVIDER == 'ROUTE53':
            dns_helpers[family] = Route53Helper(
                hosted_zone_id=DNS_ZONE_ID, region=AWS_REGION,
                access_key=AWS_CREDENTIAL_PUBLIC_KEY, secret_key=AWS_CREDENTIAL_SECRET_KEY,
                ip_version=family)
        else:
            dns_helpers[family] = CloudFlareHelper(
                zone_id=DNS_ZONE_ID, email=CLOUDFLARE_EMAIL,
                api_key=CLOUDFLARE_API_KEY, ip_version=family)
    return RecoveryRound(
        hosts, dns_helpers, checker, state, DNS_NAME, port, HOST_INSTANCE_NAME
    ).run(force_swap.families)


def config_logger():
    logging.getLogger('botocore').setLevel(logging.WARN)
    logging.getLogger('boto3').setLevel(logging.WARN)


def _terminate(signum, frame):
    # Unwind cloud-operation cleanup; an uncommitted round remains failed on disk.
    raise SystemExit(f'Recovery interrupted by signal {signum}')


def main(argv=None):
    parser = argparse.ArgumentParser(
        description='Check a host and recover its IP within a durable safety budget.')
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument(
        '--force-swap', choices=[mode.value for mode in ForceSwapMode],
        default=ForceSwapMode.OFF.value,
        help='Request replacement for v4, v6, or both; cannot bypass health or circuit gates.')
    actions.add_argument(
        '--reset-circuit', action='store_true',
        help='Only clear the persisted circuit; do not check or change any addresses.')
    args = parser.parse_args(argv)
    signal.signal(signal.SIGTERM, _terminate)
    try:
        result = main_handler(
            {'force_swap': args.force_swap, 'reset_circuit': args.reset_circuit}, None)
    except RecoveryFailed as error:
        print(json.dumps(error.result))
        print(f'host-ip-swapper: {error}', file=sys.stderr)
        return 1
    except Exception as error:
        print(f'host-ip-swapper: {error}', file=sys.stderr)
        return 1
    print(json.dumps(result))
    return 0
