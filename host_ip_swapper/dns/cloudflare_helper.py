from itertools import islice
from ipaddress import IPv4Address, IPv6Address

from cloudflare import Cloudflare
from host_ip_swapper.dns.dns_helper_interface import DnsHelperInterface


class CloudFlareHelper(DnsHelperInterface):
    def __init__(self, zone_id: str, email: str, api_key: str, ip_version=4,
                 timeout: float = 15.0, max_retries: int = 2) -> None:
        if ip_version not in (4, 6):
            raise ValueError('ip_version must be 4 or 6')
        # 2.x interpreted email + token as a global key, and token alone as Bearer.
        auth = ({'api_email': email, 'api_key': api_key} if email is not None
                else {'api_token': api_key})
        self.client = Cloudflare(**auth, timeout=timeout, max_retries=max_retries)
        if email is None:
            # The SDK otherwise reloads our token-valued CLOUDFLARE_API_KEY as a key.
            self.client.api_email = None
            self.client.api_key = None
        self.zone_id = zone_id
        self.record_type = 'A' if ip_version == 4 else 'AAAA'
        self.address_class = IPv4Address if ip_version == 4 else IPv6Address

    def _get_record(self, dns: str):
        name = dns.rstrip('.').lower()
        # Two matches suffice to reject ambiguity, including paginated results.
        page = self.client.dns.records.list(
            zone_id=self.zone_id, name={'exact': name}, match='all',
            type=self.record_type, per_page=2, page=1)
        # Never exhaust an auto-paginated response: two records prove ambiguity.
        records = list(islice(page, 2))
        if len(records) != 1:
            raise ValueError('Expected exactly one {} record for {}'.format(self.record_type, dns))
        record = records[0]
        if record.type != self.record_type or record.name.rstrip('.').lower() != name:
            raise ValueError('Expected an exact {} record for {}'.format(self.record_type, dns))
        self.address_class(record.content)
        return record

    def get_current_ip(self, dns: str) -> str:
        return self._get_record(dns).content

    def update_dns_with_ip(self, dns: str, ip: str) -> None:
        self.address_class(ip)
        record = self._get_record(dns)
        print("Updating {} in DNS zone {}: {} -> {}".format(
            self.record_type, self.zone_id, dns, ip))
        # PATCH leaves TTL, proxy state, comments, tags and settings untouched.
        # The generated edit/update methods require name, TTL and type, even for PATCH.
        self.client.patch(
            '/zones/{}/dns_records/{}'.format(self.zone_id, record.id),
            cast_to=object, body={'content': ip})
