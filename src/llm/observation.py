"""Request observations are scoped to a caller, never shared across agents."""
from contextlib import contextmanager
from contextvars import ContextVar

_observer = ContextVar("llm_observer", default=(None, "auxiliary", 1))


@contextmanager
def observe_requests(trace, purpose="main", attempt=1):
    marker = _observer.set((trace, purpose, attempt))
    try: yield
    finally: _observer.reset(marker)


def current_observer(): return _observer.get()
