"""Optional ServerChan Turbo notifications without host or IP details."""
from datetime import datetime, timezone
import json
import logging
import os
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen


logger = logging.getLogger(__name__)
MAX_TITLE_LENGTH = 32


def _target_label(dns: str) -> str:
    host = dns.strip().rstrip('.')
    return host.split('.', 1)[0] if host else ''


def format_title(action: str, dns: str) -> str:
    label = _target_label(dns)
    if label:
        prefix = f'[{label}] IP swap: '
        if len(prefix) + len(action) > MAX_TITLE_LENGTH:
            budget = MAX_TITLE_LENGTH - len(f'[] IP swap: {action}')
            if budget >= 1:
                prefix = f'[{label[:budget]}] IP swap: '
    else:
        prefix = 'IP swap: '
    return f'{prefix}{action}'[:MAX_TITLE_LENGTH]


def notify(action: str, dns: str, summary: str | None = None,
           detail: str | None = None) -> None:
    """Send a compact action title (<=32 chars) and short domain/summary/detail/time card."""
    if os.getenv('SERVERCHAN_ENABLED', '').strip().lower() != 'true':
        return
    key = os.getenv('SERVERCHAN_SENDKEY', '').strip()
    if not key:
        return
    title = format_title(action, dns)
    timestamp = datetime.now(timezone.utc).isoformat(timespec='seconds')
    lines = [f'Domain: {dns}']
    if summary:
        lines.append(f'Summary: {summary}')
    if detail:
        lines.append(f'Detail: {detail}')
    lines.append(f'Time: {timestamp}')
    payload = urlencode({
        'title': title,
        'desp': '\n\n'.join(lines),
    }).encode('utf-8')
    request = Request(
        f'https://sctapi.ftqq.com/{quote(key, safe="")}.send',
        data=payload,
        headers={'Content-Type': 'application/x-www-form-urlencoded'},
        method='POST',
    )
    try:
        with urlopen(request, timeout=10) as response:
            result = json.load(response)
        if not isinstance(result, dict) or result.get('code') != 0:
            logger.warning('ServerChan rejected the notification')
    except (OSError, ValueError):
        # Network errors can include the SendKey URL; never log their contents.
        # A notification outage must not interrupt IP recovery or DNS reconciliation.
        logger.warning('ServerChan notification failed')
