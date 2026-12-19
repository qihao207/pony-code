"""Cooperative cancellation and ownership of application background work."""
from contextlib import contextmanager
from contextvars import ContextVar
import atexit
import threading
import time
import weakref


class TaskCancelled(Exception):
    pass


_current = ContextVar("task_cancellation", default=None)
_tokens = weakref.WeakSet()
_threads = set()
_lock = threading.RLock()


class CancellationToken:
    def __init__(self, parent=None, *, deadline=None):
        inherited = getattr(parent, "deadline", None)
        self.deadline = min(inherited, deadline) if inherited is not None and deadline is not None else (inherited if deadline is None else deadline)
        self.event = threading.Event()
        self._lock = threading.RLock()
        self._callbacks = {}
        self._parent_remove = parent.register(self.cancel) if parent else None
        with _lock:
            _tokens.add(self)

    def check(self):
        if self.deadline is not None and time.monotonic() >= self.deadline:
            self.cancel()
        if self.event.is_set():
            raise TaskCancelled("Task cancelled")

    def wait(self, seconds):
        if self.event.wait(seconds):
            self.check()

    def register(self, callback):
        key = object()
        with self._lock:
            cancelled = self.event.is_set()
            if not cancelled:
                self._callbacks[key] = callback
        if cancelled:
            callback()
        def remove():
            with self._lock:
                self._callbacks.pop(key, None)
        return remove

    def cancel(self):
        with self._lock:
            self.event.set()
            callbacks = list(self._callbacks.values())
            self._callbacks.clear()
        for callback in callbacks:
            try:
                callback()
            except Exception:
                pass
        self.detach()

    def detach(self):
        remove = getattr(self, "_parent_remove", None)
        if remove:
            self._parent_remove = None
            remove()

    @property
    def has_resources(self):
        with self._lock:
            return bool(self._callbacks)


def current_token():
    return _current.get()


def check_cancelled():
    token = current_token()
    if token:
        token.check()


@contextmanager
def cancellation_scope(token):
    marker = _current.set(token)
    try:
        yield token
    finally:
        _current.reset(marker)


def start_background(target, *, name="agent-background"):
    """Track threads for bounded joining during graceful application exit."""
    def run():
        try:
            target()
        finally:
            with _lock:
                _threads.discard(threading.current_thread())
    thread = threading.Thread(target=run, name=name, daemon=True)
    with _lock:
        _threads.add(thread)
    try:
        thread.start()
    except BaseException:
        with _lock:
            _threads.discard(thread)
        raise
    return thread


def shutdown_tasks(timeout=5.0):
    with _lock:
        tokens = list(_tokens)
    for token in tokens:
        token.cancel()
    deadline = time.monotonic() + timeout
    with _lock:
        threads = list(_threads)
    for thread in threads:
        if thread is not threading.current_thread():
            thread.join(max(0, deadline - time.monotonic()))


atexit.register(shutdown_tasks)
