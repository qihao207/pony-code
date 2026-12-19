"""Marshal worker permission dialogs to the main terminal thread."""
from contextvars import copy_context
from contextlib import contextmanager
from dataclasses import dataclass, field
import queue
import threading
from src.agent.cancellation import check_cancelled

_pending=queue.Queue()
_ui_depth=0

@dataclass
class Request:
    callback: object
    context: object
    done: threading.Event=field(default_factory=threading.Event)
    value: bool=False
    error: BaseException | None=None
    cancelled: bool=False


def _invoke(callback):
    global _ui_depth
    _ui_depth+=1
    try:return callback()
    finally:_ui_depth-=1


def request_approval(callback):
    check_cancelled()
    if threading.current_thread() is threading.main_thread():
        return _invoke(callback)
    request=Request(callback,copy_context())
    _pending.put(request)
    try:
        while not request.done.wait(.05):check_cancelled()
        check_cancelled()
        if request.error:raise request.error
        return request.value
    except BaseException:
        request.cancelled=True
        raise


def service_approvals():
    if threading.current_thread() is not threading.main_thread() or _ui_depth:return
    try:request=_pending.get_nowait()
    except queue.Empty:return
    try:
        if not request.cancelled:
            def execute():
                check_cancelled()
                return _invoke(request.callback)
            request.value=bool(request.context.run(execute))
    except BaseException as exc:request.error=exc
    finally:request.done.set()


@contextmanager
def terminal_ui():
    """Prevent queued approvals from nesting inside another terminal menu."""
    global _ui_depth
    _ui_depth+=1
    try:yield
    finally:_ui_depth-=1
