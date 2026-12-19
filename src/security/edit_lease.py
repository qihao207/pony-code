"""Process-local editing leases; no lock is held between model requests."""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import threading
import time

from src.security.filelock import FILE_LOCK_MANAGER

_OWNER = ContextVar("edit_owner", default=None)


def current_owner():
    # Direct tool consumers have a thread-local identity. Engine always supplies
    # a unique trusted identity; model arguments cannot select it.
    return _OWNER.get() or ("standalone", threading.get_ident())


@contextmanager
def edit_scope(owner):
    token = _OWNER.set(owner)
    try:
        yield
    finally:
        _OWNER.reset(token)


@dataclass
class Lease:
    owner: object
    original: bytes | None
    expires: float


class EditLeaseManager:
    def __init__(self, ttl=300.0, clock=time.monotonic):
        self.ttl = ttl
        self.clock = clock
        self._leases = {}
        self._mutex = threading.RLock()

    @contextmanager
    def transaction(self, path):
        # Short critical section only. Includes validation and disk write, so
        # prepare/release cannot race with a cooperative writer.
        from src.agent.cancellation import check_cancelled
        check_cancelled()
        with FILE_LOCK_MANAGER.lock(path), self._mutex:
            check_cancelled()
            yield

    def get(self, path):
        key = FILE_LOCK_MANAGER.key(path)
        lease = self._leases.get(key)
        if lease and lease.expires <= self.clock():
            del self._leases[key]
            return None
        return lease

    def prepare(self, path, data):
        lease = self.get(path)
        if lease and lease.owner != current_owner():
            return "FILE_BUSY"
        self._leases[FILE_LOCK_MANAGER.key(path)] = Lease(current_owner(), data, self.clock() + self.ttl)
        return None

    def validate(self, path, data):
        key = FILE_LOCK_MANAGER.key(path)
        previous = self._leases.get(key)
        lease = self.get(path)
        if not lease:
            if previous is not None or data is not None:
                return "PREPARE_REQUIRED"
            return None  # Atomic creation of a genuinely absent file.
        if lease.owner != current_owner():
            return "FILE_BUSY"
        if lease.original != data:
            del self._leases[key]
            return "FILE_CHANGED"
        return None

    def release(self, path):
        lease = self.get(path)
        if lease and lease.owner != current_owner():
            return "FILE_BUSY"
        self._leases.pop(FILE_LOCK_MANAGER.key(path), None)
        return None

    def release_owner(self, owner):
        with self._mutex:
            for key, lease in list(self._leases.items()):
                if lease.owner == owner or lease.expires <= self.clock():
                    del self._leases[key]


EDIT_LEASES = EditLeaseManager()
