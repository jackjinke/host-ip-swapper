"""Subprocess adapter: capture notification HTTP requests, never replace recovery logic."""
from io import BytesIO
import json
import os
from pathlib import Path
import sys
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def capture_notification(request, timeout):
    with open(os.environ['TEST_NOTIFICATION_LOG'], 'a', encoding='utf-8') as output:
        output.write(json.dumps({'url': request.full_url,
                                 'body': request.data.decode('utf-8')}) + '\n')
    return BytesIO(b'{"code":0}')


def run():
    import index

    with patch('host_ip_swapper.server_chan.urlopen', capture_notification):
        if 'TEST_HANDLER_EVENT' not in os.environ:
            return index.main(sys.argv[1:])
        event = json.loads(os.environ['TEST_HANDLER_EVENT'])
        if os.environ.get('TEST_EVENT_ENCODING') == 'string':
            event = json.dumps(event)
        elif os.environ.get('TEST_EVENT_ENCODING') == 'bytes':
            event = json.dumps(event).encode()
        try:
            result = index.main_handler(event, None)
        except Exception as error:
            if hasattr(error, 'result'):
                print(json.dumps(error.result))
            print(f'{type(error).__name__}: {error}', file=sys.stderr)
            return 1
        print(json.dumps(result))
        return 0


if __name__ == '__main__':
    sys.exit(run())
