"""Regression tests for terminal background states, including stuck workers."""
import json
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from src.agent.cancellation import CancellationToken, cancellation_scope, current_token
from src.tools import agent_tool as module
from src.tools.agent_tool import AgentTool, _get_background_task, _start_background_agent
from src.tools.registry import ToolRegistry
from src.tools.validation import validate_call
from src.llm.provider import ToolUseBlock


def wait_terminal(tid):
    end = time.monotonic() + 3
    while time.monotonic() < end:
        task = _get_background_task(tid)
        if task.status != "running":
            return task
        time.sleep(0.005)
    raise AssertionError("Task remained running")


def launch(tmp_path, timeout_s=1, trace=None):
    return _start_background_agent("work", "test", SimpleNamespace(_trace=trace),
                                   ToolRegistry(), tmp_path, timeout_s=timeout_s)


@pytest.mark.parametrize("exc", [RuntimeError("crash"), SystemExit("exit"), KeyboardInterrupt(), BaseException("fatal")])
def test_worker_crashes_always_publish_failed(tmp_path, exc):
    with patch.object(module, "_run_agent", side_effect=exc):
        task = wait_terminal(launch(tmp_path))
    assert task.status == "failed"
    assert type(exc).__name__ in task.error
    assert task.completed_at >= task.created_at
    assert task.cancellation.event.is_set()


def test_stuck_worker_times_out_and_late_success_cannot_overwrite(tmp_path):
    release, returned = threading.Event(), threading.Event()
    def work(**kwargs):
        release.wait(3)  # Deliberately ignores cooperative cancellation.
        returned.set()
        return "late result"
    with patch.object(module, "_run_agent", side_effect=work):
        try:
            tid = launch(tmp_path, timeout_s=0.05)
            task = wait_terminal(tid)
            assert task.status == "timed_out"
            assert task.result == ""
            assert task.cancellation.event.is_set()
            release.set()
            assert returned.wait(1)
        finally:
            release.set()
    assert not module._finish_background_task(tid, "completed", result="late")
    assert _get_background_task(tid).status == "timed_out"


def test_cancellation_updates_state_even_when_worker_is_blocked(tmp_path):
    release, entered, exited = threading.Event(), threading.Event(), threading.Event()
    token = CancellationToken()
    def work(**kwargs):
        entered.set()
        try:
            release.wait(3)
            return "late"
        finally:
            exited.set()
    with patch.object(module, "_run_agent", side_effect=work):
        try:
            with cancellation_scope(token):
                tid = launch(tmp_path)
            assert entered.wait(1)
            token.cancel()
            assert wait_terminal(tid).status == "cancelled"
        finally:
            release.set()
            assert exited.wait(1)
    assert _get_background_task(tid).status == "cancelled"


def test_cooperative_worker_is_interrupted_at_deadline(tmp_path):
    exited = threading.Event()
    def work(**kwargs):
        try:
            current_token().wait(10)
        finally:
            exited.set()
    with patch.object(module, "_run_agent", side_effect=work):
        task = wait_terminal(launch(tmp_path, timeout_s=0.05))
        assert task.status == "timed_out"
        assert exited.wait(1)


def test_success_and_snapshot_are_stable(tmp_path):
    with patch.object(module, "_run_agent", return_value="done"):
        tid = launch(tmp_path, timeout_s=0.1)
        task = wait_terminal(tid)
    assert task.status == "completed"
    task.status = "running"  # A consumer cannot corrupt the canonical task.
    assert not module._finish_background_task(tid, "failed", error="late error")
    assert _get_background_task(tid).status == "completed"
    assert _get_background_task(tid).result == "done"


def test_trace_failure_cannot_leave_task_running(tmp_path):
    trace = SimpleNamespace(agent_start=lambda *a: (_ for _ in ()).throw(SystemExit()),
                            agent_done=lambda *a, **k: (_ for _ in ()).throw(RuntimeError()))
    with patch.object(module, "_run_agent", return_value="done"):
        assert wait_terminal(launch(tmp_path, trace=trace)).status == "completed"


@pytest.mark.parametrize("failed_start", [1, 2])
def test_thread_start_failure_closes_task(tmp_path, failed_start):
    original = module.start_background
    started, stored = [], []
    original_store = module._store_background_task
    def store(task):
        stored.append(task.task_id)
        original_store(task)
    def start(*args, **kwargs):
        started.append(kwargs["name"])
        if len(started) == failed_start:
            raise RuntimeError("cannot start thread")
        return original(*args, **kwargs)
    with patch.object(module, "start_background", side_effect=start), patch.object(module, "_store_background_task", side_effect=store):
        with pytest.raises(RuntimeError, match="cannot start"):
            launch(tmp_path)
    task = wait_terminal(stored[0])
    assert task.status == "failed"
    assert "Unable to start" in task.error


def test_tool_can_query_terminal_task_without_starting_another(tmp_path):
    with patch.object(module, "_run_agent", side_effect=RuntimeError("crash")) as work:
        tid = launch(tmp_path)
        wait_terminal(tid)
        tool = AgentTool()
        block = ToolUseBlock(id="query", name="agent", arguments={"task_id": tid})
        assert validate_call(tool, block) is None
        result = tool.execute(task_id=tid)
        assert result.is_error and result.error_code == "AGENT_FAILED"
        assert json.loads(result.content)["status"] == "failed"
        assert work.call_count == 1
    assert tool.execute(task_id="missing").error_code == "UNKNOWN_TASK"


def test_background_timeout_is_validated_before_execution():
    tool = AgentTool()
    for value in [0, -1, 3601]:
        args = {"description": "task", "prompt": "work", "timeout_s": value}
        assert validate_call(tool, ToolUseBlock(id="x", name="agent", arguments=args)).is_error


def test_simultaneous_terminal_updates_only_one_wins():
    token = CancellationToken()
    task = module.BackgroundTask(task_id="race", description="race", cancellation=token,
                                 deadline=time.monotonic() + 10)
    module._store_background_task(task)
    barrier = threading.Barrier(3)
    accepted = []
    def finish(status):
        barrier.wait()
        accepted.append(module._finish_background_task("race", status, result="done", error="cancel"))
    threads = [threading.Thread(target=finish, args=(status,)) for status in ["completed", "cancelled"]]
    for thread in threads:
        thread.start()
    barrier.wait()
    for thread in threads:
        thread.join(1)
        assert not thread.is_alive()
    assert sorted(accepted) == [False, True]
    assert _get_background_task("race").status in {"completed", "cancelled"}
    token.cancel()


def test_expired_completion_cannot_win_before_watchdog_runs():
    token = CancellationToken()
    task = module.BackgroundTask(task_id="expired", description="expired", cancellation=token,
                                 deadline=time.monotonic() - 1)
    module._store_background_task(task)
    assert module._finish_background_task("expired", "completed", result="late")
    final = _get_background_task("expired")
    assert final.status == "timed_out" and final.result == ""
    assert token.event.is_set()


def test_real_thread_start_failure_does_not_leak_shutdown_registry(tmp_path):
    from src.agent import cancellation
    stored = []
    original_store = module._store_background_task
    def store(task):
        stored.append(task.task_id)
        original_store(task)
    with cancellation._lock:
        before = set(cancellation._threads)
    with patch.object(threading.Thread, "start", side_effect=RuntimeError("thread unavailable")), patch.object(module, "_store_background_task", side_effect=store):
        with pytest.raises(RuntimeError, match="thread unavailable"):
            launch(tmp_path)
    assert wait_terminal(stored[0]).status == "failed"
    with cancellation._lock:
        assert cancellation._threads <= before
