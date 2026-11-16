"""A locked, durable instance-wide recovery budget, never an ephemeral fallback."""
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import tempfile


MAX_ATTEMPTS = 2
MAX_FAILED_ROUNDS = 3


class RecoveryState:
    def __init__(self, directory, target):
        self.directory = Path(directory)
        self.target = target
        name = hashlib.sha256(target.encode('utf-8')).hexdigest()
        self.path = self.directory / f'{name}.json'
        self.lock_path = self.directory / f'{name}.lock'
        self._lock = None
        self.data = None

    @contextmanager
    def locked(self):
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        with os.fdopen(os.open(self.lock_path, os.O_CREAT | os.O_RDWR, 0o600), 'a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self._lock = lock
            try:
                self._load()
                yield self
            finally:
                self._lock = None
                fcntl.flock(lock, fcntl.LOCK_UN)

    def _fresh(self):
        return {'version': 1, 'target': self.target, 'failures': 0, 'attempts': 0,
                'paused': False, 'in_flight': False, 'pause_notified': False}

    def _load(self):
        try:
            with self.path.open(encoding='utf-8') as stream:
                data = json.load(stream)
        except FileNotFoundError:
            data = self._fresh()
        expected = self._fresh()
        if (not isinstance(data, dict) or set(data) != set(expected)
                or type(data['version']) is not int or data['version'] != 1
                or data['target'] != self.target
                or type(data['failures']) is not int or not 0 <= data['failures'] <= MAX_FAILED_ROUNDS
                or type(data['attempts']) is not int or not 0 <= data['attempts'] <= MAX_ATTEMPTS
                or any(type(data[key]) is not bool
                       for key in ('paused', 'in_flight', 'pause_notified'))
                or (data['paused'] and data['in_flight'])
                or (data['failures'] == MAX_FAILED_ROUNDS
                    and not data['paused'] and not data['in_flight'])
                or (not data['failures'] and data['attempts'])
                or (data['paused'] and data['failures'] != MAX_FAILED_ROUNDS)
                or (data['in_flight'] and not data['failures'])
                or (data['pause_notified'] and not data['paused'])):
            raise ValueError('Invalid recovery state; refusing to reset safety counters')
        self.data = data
        if data['in_flight']:
            # A reserved round is already a failure unless it durably committed success.
            data['in_flight'] = False
            data['paused'] = data['failures'] >= MAX_FAILED_ROUNDS
            self._save()

    def _save(self):
        if self._lock is None:
            raise RuntimeError('Recovery state must be locked before writing')
        descriptor, temporary = tempfile.mkstemp(prefix='.recovery-', dir=self.directory)
        try:
            with os.fdopen(descriptor, 'w', encoding='utf-8') as stream:
                json.dump(self.data, stream, sort_keys=True)
                stream.write('\n')
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
            directory_fd = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    @property
    def failures(self):
        return self.data['failures']

    @property
    def attempts(self):
        return self.data['attempts']

    @property
    def paused(self):
        return self.data['paused']

    def begin(self):
        if self.paused:
            return False
        self.data.update(failures=self.failures + 1, attempts=0, in_flight=True)
        self._save()
        return True

    def reserve_attempt(self):
        if self.paused or not self.data['in_flight'] or self.attempts >= MAX_ATTEMPTS:
            raise RuntimeError('Recovery round has no remaining IP change budget')
        self.data['attempts'] += 1
        self._save()

    def fail(self):
        self.data.update(in_flight=False, paused=self.failures >= MAX_FAILED_ROUNDS)
        self._save()

    def succeed(self):
        self.data = self._fresh()
        self._save()

    def claim_pause_notice(self):
        if not self.paused or self.data['pause_notified']:
            return False
        # At most one delivery attempt, even if the process dies during notification.
        self.data['pause_notified'] = True
        self._save()
        return True
