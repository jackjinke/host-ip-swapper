"""Coordinate one bounded recovery round across every selected address family."""
from ipaddress import ip_address
import re
import socket

from host_ip_swapper.recovery_state import MAX_ATTEMPTS, MAX_FAILED_ROUNDS
from host_ip_swapper.server_chan import notify


MAX_DETAIL_LENGTH = 240
_URL_PATTERN = re.compile(r'https?://\S+')
_TOKEN_PATTERN = re.compile(r'[^\s,;()"\'<>]+')


def _same_ip(first: str, second: str) -> bool:
    try:
        return ip_address(first) == ip_address(second)
    except ValueError:
        return first == second


def resolve_system_dns(dns_name: str, family: int) -> str | None:
    """Resolve one A or AAAA address via the OS resolver; return None if missing or ambiguous."""
    af = socket.AF_INET if family == 4 else socket.AF_INET6
    try:
        infos = socket.getaddrinfo(dns_name, None, family=af, type=socket.SOCK_STREAM)
    except OSError:
        return None
    addresses = []
    for info in infos:
        try:
            normalized = str(ip_address(info[4][0]))
        except ValueError:
            continue
        if normalized not in addresses:
            addresses.append(normalized)
    if len(addresses) != 1:
        return None
    return addresses[0]


def _scrub_token(match: re.Match) -> str:
    token = match.group(0)
    candidate = token.strip('[]').rstrip('.')
    if candidate.startswith('['):
        candidate = candidate.split(']', 1)[0].lstrip('[')
    else:
        host_part, sep, port_part = candidate.rpartition(':')
        if sep and port_part.isdigit() and '.' in host_part:
            candidate = host_part
    try:
        ip_address(candidate)
    except ValueError:
        return token
    return '<ip>'


def _sanitize_detail(text: str, instance_name: str | None = None) -> str:
    cleaned = _URL_PATTERN.sub('<url>', text)
    if instance_name:
        cleaned = cleaned.replace(instance_name, '<instance>')
    cleaned = _TOKEN_PATTERN.sub(_scrub_token, cleaned)
    cleaned = ' '.join(cleaned.split())
    if len(cleaned) > MAX_DETAIL_LENGTH:
        return cleaned[:MAX_DETAIL_LENGTH - 3] + '...'
    return cleaned


class RecoveryFailed(RuntimeError):
    def __init__(self, result):
        self.result = result
        detail = '; '.join(result.get('errors', [])) or 'Selected addresses remain unreachable'
        super().__init__(f"Recovery {result['status']}: {detail}")


class RecoveryRound:
    def __init__(self, hosts, dns_helpers, checker, state, dns_name, port, instance_name,
                 system_resolver=resolve_system_dns):
        self.hosts = hosts
        self.dns_helpers = dns_helpers
        self.checker = checker
        self.state = state
        self.dns_name = dns_name
        self.port = port
        self.instance_name = instance_name
        self.system_resolver = system_resolver

    def _require_healthy(self):
        first_host = next(iter(self.hosts.values()))
        first_host.require_healthy({'instance_name': self.instance_name})

    def _step(self, stage, fn):
        try:
            return fn()
        except Exception as error:
            error._recovery_stage = stage
            raise

    def _record_error(self, errors, error_details, error, fallback_stage):
        stage = getattr(error, '_recovery_stage', fallback_stage)
        errors.append(error)
        message = _sanitize_detail(str(error), self.instance_name) or type(error).__name__
        entry = f'{stage}: {message}'
        if entry not in error_details:
            error_details.append(entry)

    def _observe_family(self, family, host, force_families):
        dns_helper = self.dns_helpers[family]
        local_ip = None if family in force_families else self.system_resolver(self.dns_name, family)
        if local_ip is not None:
            local_healthy = self._step(
                f'IPv{family} port check',
                lambda: self.checker.is_healthy(local_ip, self.port))
            if local_healthy:
                info = self._step(f'IPv{family} host lookup', lambda: host.get_host_info(local_ip))
                ip = self._step(f'IPv{family} host lookup', lambda: host.get_current_ip(info))
                if _same_ip(local_ip, ip):
                    print(f'IPv{family} instance IP: {ip}; system DNS IP: {local_ip}')
                    return {'dns_ip': ip, 'info': info, 'ip': ip, 'healthy': True}
                # System DNS returned a reachable IP that does not match the instance.
                dns_ip = self._step(
                    f'IPv{family} DNS lookup',
                    lambda: dns_helper.get_current_ip(self.dns_name))
                healthy = self._step(
                    f'IPv{family} port check',
                    lambda: self.checker.is_healthy(ip, self.port))
                print(f'IPv{family} instance IP: {ip}; DNS provider IP: {dns_ip} '
                      f'(system DNS IP: {local_ip})')
                return {'dns_ip': dns_ip, 'info': info, 'ip': ip, 'healthy': healthy}

            # System DNS IP is unreachable: verify against the DNS provider before acting.
            dns_ip = self._step(
                f'IPv{family} DNS lookup',
                lambda: dns_helper.get_current_ip(self.dns_name))
            info = self._step(f'IPv{family} host lookup', lambda: host.get_host_info(dns_ip))
            ip = self._step(f'IPv{family} host lookup', lambda: host.get_current_ip(info))
            if _same_ip(local_ip, dns_ip):
                if _same_ip(ip, local_ip):
                    healthy = False
                else:
                    healthy = self._step(
                        f'IPv{family} port check',
                        lambda: self.checker.is_healthy(ip, self.port))
            else:
                # System DNS disagreed with DNS provider: probe the authoritative IP.
                provider_healthy = self._step(
                    f'IPv{family} port check',
                    lambda: self.checker.is_healthy(dns_ip, self.port))
                if _same_ip(ip, dns_ip):
                    healthy = provider_healthy
                elif _same_ip(ip, local_ip):
                    healthy = False
                else:
                    healthy = self._step(
                        f'IPv{family} port check',
                        lambda: self.checker.is_healthy(ip, self.port))
            print(f'IPv{family} instance IP: {ip}; DNS provider IP: {dns_ip} '
                  f'(system DNS IP: {local_ip})')
            return {'dns_ip': dns_ip, 'info': info, 'ip': ip, 'healthy': healthy}

        dns_ip = self._step(
            f'IPv{family} DNS lookup',
            lambda: dns_helper.get_current_ip(self.dns_name))
        info = self._step(f'IPv{family} host lookup', lambda: host.get_host_info(dns_ip))
        ip = self._step(f'IPv{family} host lookup', lambda: host.get_current_ip(info))
        healthy = self._step(
            f'IPv{family} port check',
            lambda: self.checker.is_healthy(ip, self.port))
        print(f'IPv{family} instance IP: {ip}; DNS provider IP: {dns_ip}')
        return {'dns_ip': dns_ip, 'info': info, 'ip': ip, 'healthy': healthy}

    def _observe(self, errors, error_details, force_families):
        observations = {}
        for family, host in self.hosts.items():
            try:
                observations[family] = self._observe_family(family, host, force_families)
            except Exception as error:
                self._record_error(errors, error_details, error, f'IPv{family} observe')
        return observations

    def _reconcile(self, observations, dirty, repair_healthy, errors, error_details):
        repaired = set()
        for family, observation in observations.items():
            if family not in dirty and not repair_healthy:
                continue
            host = self.hosts[family]
            try:
                if family in dirty:
                    # An API failure may still have changed the actual instance address.
                    observation['ip'] = self._step(
                        f'IPv{family} host lookup',
                        lambda: host.get_current_ip(observation['info']))
                if not _same_ip(observation['dns_ip'], observation['ip']):
                    self._step(
                        f'IPv{family} DNS update',
                        lambda: self.dns_helpers[family].update_dns_with_ip(
                            self.dns_name, observation['ip']))
                    repaired.add(family)
            except Exception as error:
                self._record_error(errors, error_details, error, f'IPv{family} reconcile')
            finally:
                if family in dirty:
                    try:
                        self._step(f'IPv{family} cleanup', host.clean_up)
                    except Exception as error:
                        self._record_error(errors, error_details, error, f'IPv{family} cleanup')
        return repaired

    def _format_families(self, families):
        ordered = [f'IPv{family}' for family in self.hosts if family in families]
        return ', '.join(ordered)

    def _build_failure_detail(self, observations, changed, error_details):
        parts = []
        unhealthy = [family for family, item in observations.items() if not item['healthy']]
        if unhealthy:
            label = self._format_families(unhealthy)
            if changed:
                parts.append(
                    f'{label} port {self.port} unreachable after swapping '
                    f'{self._format_families(changed)}')
            else:
                parts.append(f'{label} port {self.port} unreachable')
        parts.extend(error_details)
        detail = '; '.join(parts) or 'Selected addresses remain unreachable'
        return _sanitize_detail(detail, self.instance_name)

    def run(self, force_families=()):
        with self.state.locked():
            return self._run_locked(set(force_families))

    def _run_locked(self, force_families):
        previous_failures = self.state.failures
        was_paused = self.state.paused
        active = self.state.begin()
        errors = []
        error_details = []
        observations = self._observe(errors, error_details, force_families)
        dirty = set()
        changed = set()
        repaired = set()
        cloud_blocked = False
        repair_healthy = False

        def require_healthy():
            nonlocal cloud_blocked
            try:
                self._step('AWS health gate', self._require_healthy)
            except Exception:
                cloud_blocked = True
                raise

        try:
            if not errors:
                all_reachable = all(item['healthy'] for item in observations.values())
                if was_paused:
                    if all_reachable:
                        require_healthy()
                elif all_reachable and not force_families:
                    require_healthy()
                    repair_healthy = True
                else:
                    for family, observation in observations.items():
                        while ((not observation['healthy'] or family in force_families - changed)
                               and self.state.attempts < MAX_ATTEMPTS):
                            require_healthy()
                            self.state.reserve_attempt()
                            dirty.add(family)
                            print(f'Replacing IPv{family} address '
                                  f'(attempt {self.state.attempts}/{MAX_ATTEMPTS} this round)')
                            ip, info = self._step(
                                f'IPv{family} IP swap',
                                lambda: self.hosts[family].swap_ip(observation['info']))
                            observation.update(ip=ip, info=info)
                            changed.add(family)
                            observation['healthy'] = self._step(
                                f'IPv{family} port check',
                                lambda: self.checker.is_healthy(ip, self.port))
        except Exception as error:
            self._record_error(errors, error_details, error, 'Recovery')
        finally:
            if active:
                # Finish reconciliation/cleanup of started work even if a later guard fails.
                repaired = self._reconcile(
                    observations, dirty, repair_healthy, errors, error_details)

        attempts = self.state.attempts if active else 0
        reachable = (len(observations) == len(self.hosts)
                     and all(item['healthy'] for item in observations.values()))
        fulfilled = was_paused or force_families.issubset(changed)
        success = reachable and fulfilled and not errors
        if success:
            self.state.succeed()
            status = 'recovered' if previous_failures or attempts else 'healthy'
        else:
            if active:
                self.state.fail()
            status = 'paused' if self.state.paused else 'blocked' if cloud_blocked else 'failed'

        result = {
            'dns': self.dns_name,
            'addresses': {f'v{family}': item['ip'] for family, item in observations.items()},
            'attempts': attempts,
            'consecutive_failures': self.state.failures,
            'paused': self.state.paused,
            'status': status,
        }
        if errors:
            result['errors'] = [str(error) for error in errors]

        if success and status == 'recovered':
            checked = self._format_families(observations)
            if attempts:
                swapped = self._format_families(changed)
                title_action = f'swapped {attempts}/{MAX_ATTEMPTS}'
                summary = f'Swapped {swapped} (attempts {attempts}/{MAX_ATTEMPTS})'
                detail = f'{checked} port {self.port} reachable'
            else:
                title_action = 'recovered'
                summary = (f'Recovered without IP swap '
                           f'(previous failures {previous_failures}, attempts 0/{MAX_ATTEMPTS})')
                if repaired:
                    detail = (f'Repaired {self._format_families(repaired)} DNS; '
                              f'{checked} port {self.port} reachable')
                else:
                    detail = f'{checked} port {self.port} reachable'
            notify(title_action, self.dns_name, summary, detail)
        elif not success:
            paused_notice = self.state.claim_pause_notice()
            if active or paused_notice:
                if self.state.paused:
                    title_action = 'circuit paused'
                    summary_action = 'Circuit paused'
                elif cloud_blocked:
                    title_action = f'blocked {self.state.failures}/{MAX_FAILED_ROUNDS}'
                    summary_action = 'Round blocked'
                else:
                    title_action = f'failed {self.state.failures}/{MAX_FAILED_ROUNDS}'
                    summary_action = 'Round failed'
                detail = self._build_failure_detail(observations, changed, error_details)
                notify(
                    title_action,
                    self.dns_name,
                    f'{summary_action} (failures {self.state.failures}/{MAX_FAILED_ROUNDS}, '
                    f'attempts {attempts}/{MAX_ATTEMPTS})',
                    detail,
                )
            raise RecoveryFailed(result)
        return result
