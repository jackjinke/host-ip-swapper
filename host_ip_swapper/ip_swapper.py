"""Coordinate one bounded recovery round across every selected address family."""
from host_ip_swapper.recovery_state import MAX_ATTEMPTS, MAX_FAILED_ROUNDS
from host_ip_swapper.server_chan import notify


class RecoveryFailed(RuntimeError):
    def __init__(self, result):
        self.result = result
        detail = '; '.join(result.get('errors', [])) or 'Selected addresses remain unreachable'
        super().__init__(f"Recovery {result['status']}: {detail}")


class RecoveryRound:
    def __init__(self, hosts, dns_helpers, checker, state, dns_name, port, instance_name):
        self.hosts = hosts
        self.dns_helpers = dns_helpers
        self.checker = checker
        self.state = state
        self.dns_name = dns_name
        self.port = port
        self.instance_name = instance_name

    def _require_healthy(self):
        first_host = next(iter(self.hosts.values()))
        first_host.require_healthy({'instance_name': self.instance_name})

    def _observe(self, errors):
        observations = {}
        for family, host in self.hosts.items():
            try:
                dns_ip = self.dns_helpers[family].get_current_ip(self.dns_name)
                info = host.get_host_info(dns_ip)
                ip = host.get_current_ip(info)
                observations[family] = {'dns_ip': dns_ip, 'info': info, 'ip': ip,
                                        'healthy': self.checker.is_healthy(ip, self.port)}
                print(f'IPv{family} instance IP: {ip}; DNS provider IP: {dns_ip}')
            except Exception as error:
                errors.append(error)
        return observations

    def _reconcile(self, observations, dirty, repair_healthy, errors):
        for family, observation in observations.items():
            if family not in dirty and not repair_healthy:
                continue
            host = self.hosts[family]
            try:
                if family in dirty:
                    # An API failure may still have changed the actual instance address.
                    observation['ip'] = host.get_current_ip(observation['info'])
                if observation['dns_ip'] != observation['ip']:
                    self.dns_helpers[family].update_dns_with_ip(
                        self.dns_name, observation['ip'])
            except Exception as error:
                errors.append(error)
            finally:
                if family in dirty:
                    try:
                        host.clean_up()
                    except Exception as error:
                        errors.append(error)

    def run(self, force_families=()):
        with self.state.locked():
            return self._run_locked(set(force_families))

    def _run_locked(self, force_families):
        previous_failures = self.state.failures
        was_paused = self.state.paused
        active = self.state.begin()
        errors = []
        observations = self._observe(errors)
        dirty = set()
        changed = set()
        cloud_blocked = False
        repair_healthy = False

        def require_healthy():
            nonlocal cloud_blocked
            try:
                self._require_healthy()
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
                            ip, info = self.hosts[family].swap_ip(observation['info'])
                            observation.update(ip=ip, info=info)
                            changed.add(family)
                            observation['healthy'] = self.checker.is_healthy(ip, self.port)
        except Exception as error:
            errors.append(error)
        finally:
            if active:
                # Finish reconciliation/cleanup of started work even if a later guard fails.
                self._reconcile(observations, dirty, repair_healthy, errors)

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
            notify(
                'recovered',
                self.dns_name,
                f'Round recovered (attempts {attempts}/{MAX_ATTEMPTS})',
            )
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
                notify(
                    title_action,
                    self.dns_name,
                    f'{summary_action} (failures {self.state.failures}/{MAX_FAILED_ROUNDS}, '
                    f'attempts {attempts}/{MAX_ATTEMPTS})',
                )
            raise RecoveryFailed(result)
        return result
