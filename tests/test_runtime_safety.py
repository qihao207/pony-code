"""Offline failures, retry boundaries and real process cancellation."""
import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

import pytest

from src.agent.cancellation import (CancellationToken, TaskCancelled, cancellation_scope,
                                    current_token, shutdown_tasks)
from src.agent.loop import Engine
from src.agent.retry import call_model_with_retry
from src.agent.tool_executor import StreamingToolExecutor
from src.llm.provider import ToolUseBlock, StreamEnd
from src.security.permission import PermissionChecker
from src.tools.base import Tool, ToolResult, ExecutionContent
from src.tools.file_tools import WriteFile
from src.tools.registry import ToolRegistry
from src.tools.shell_tool import RunShell
from test_fix_verify import CapturedSDK


class Probe(Tool):
    name = "probe"
    description = "test"
    input_schema = {"type": "object", "required": ["value"], "properties": {
        "value": {"type": "integer", "minimum": 1},
        "mode": {"enum": ["a", "b"]},
        "items": {"type": "array", "items": {"type": "string"}},
    }}
    def __init__(self, fn=None, read=True):
        self.fn, self.read, self.calls = fn, read, []
    def is_read_only(self):
        return self.read
    def execute(self, **kwargs):
        self.calls.append(kwargs)
        return self.fn(**kwargs) if self.fn else ToolResult("ok")


def executor(tool):
    return StreamingToolExecutor({tool.name: tool}, PermissionChecker(auto_approve=True))


def engine(tmp_path, provider, tool):
    registry = ToolRegistry()
    registry.register(tool)
    return Engine(tools=[tool], system_prompt="test", provider=provider, model="test",
                  permission_checker=PermissionChecker(auto_approve=True),
                  workspace_dir=tmp_path, tool_registry=registry)


def final_call(block):
    return StreamEnd({"role": "assistant", "content": None, "tool_calls": [{
        "id": block.id, "type": "function", "function": {
            "name": block.name, "arguments": json.dumps(block.arguments)}}]})


@pytest.mark.parametrize("args", [None, [], {}, {"value": "1"}, {"value": True},
                                   {"value": 0}, {"value": 1, "mode": "bad"},
                                   {"value": 1, "items": [2]}, {"value": 1, "extra": 2}])
def test_validation_precedes_permissions_and_execution(args):
    tool = Probe()
    ex = executor(tool)
    ex._permissions.check = Mock(side_effect=AssertionError("must not ask"))
    try:
        ex.add_tool(ToolUseBlock("id", "probe", args))
        result = ex.get_remaining_results()[0][3]
        assert result.is_error and json.loads(result)["error"]["code"] == "INVALID_ARGUMENTS"
        assert tool.calls == []
    finally:
        ex.close()


@pytest.mark.parametrize("kind", ["openai", "anthropic"])
def test_parse_error_cannot_execute_no_argument_tool(kind):
    tool = Probe()
    ex = executor(tool)
    try:
        ex.add_tool(ToolUseBlock("id", "probe", {}, parse_error="invalid JSON"))
        result = ex.get_remaining_results()[0][3]
        messages = CapturedSDK(kind).provider().make_tool_result_messages([("id", "probe", result)])
        assert not tool.calls and json.loads(result)["error"]["code"] == "INVALID_JSON"
        if kind == "anthropic":
            assert messages[0]["content"][0]["is_error"] is True
        assert copy.deepcopy(messages) == messages
    finally:
        ex.close()


def test_missing_apply_content_rejected_before_approval(tmp_path):
    ex = executor(WriteFile(tmp_path))
    ex._permissions.check = Mock(side_effect=AssertionError("must not ask"))
    try:
        ex.add_tool(ToolUseBlock("id", "write_file", {"path": "new.txt"}))
        assert ex.get_remaining_results()[0][3].is_error
        assert not (tmp_path / "new.txt").exists()
    finally:
        ex.close()


def test_structural_error_does_not_depend_on_words():
    tool = Probe(lambda **kw: ToolResult("permission mismatch", True))
    ex = executor(tool)
    try:
        ex.add_tool(ToolUseBlock("id", "probe", {"value": 1}))
        content = ex.get_remaining_results()[0][3]
        assert content.is_error and ex.consecutive_errors == 1
        success = ExecutionContent(ToolResult("Error is just a word in this file"))
        assert not success.is_error
    finally:
        ex.close()


def test_concurrent_failure_keeps_other_results_in_call_order():
    second_done = threading.Event()
    def execute(value):
        if value == 1:
            assert second_done.wait(3)
            raise ValueError("broken")
        second_done.set()
        return ToolResult("second completed")
    ex = executor(Probe(execute))
    try:
        ex.add_tool(ToolUseBlock("first", "probe", {"value": 1}))
        ex.add_tool(ToolUseBlock("second", "probe", {"value": 2}))
        result = ex.get_remaining_results()
        assert [r[0] for r in result] == ["first", "second"]
        assert result[0][3].is_error and not result[1][3].is_error
    finally:
        ex.close()


def test_replayed_call_id_does_not_repeat_write():
    tool = Probe(read=False)
    ex = executor(tool)
    block = ToolUseBlock("same", "probe", {"value": 1})
    try:
        ex.add_tool(block)
        ex.add_tool(block)
        ex.get_remaining_results()
        ex.add_tool(block)
        ex.get_remaining_results()
        assert len(tool.calls) == 1
    finally:
        ex.close()


def test_stream_retry_cannot_replay_side_effect(tmp_path):
    target = tmp_path / "counter.txt"
    def mutate(**kwargs):
        target.write_text(target.read_text() + "x" if target.exists() else "x")
        return ToolResult("written")
    tool = Probe(mutate, read=False)
    provider = CapturedSDK("openai").provider()
    calls = []
    def stream(**kwargs):
        calls.append(1)
        if len(calls) <= 2:
            block = ToolUseBlock(f"attempt-{len(calls)}", "probe", {"value": 1})
            yield block
            if len(calls) == 1:
                assert not target.exists()
                raise TimeoutError("stream timeout")
            yield final_call(block)
        else:
            yield StreamEnd({"role": "assistant", "content": "done"}, "done")
    provider.send_message_stream = stream
    with patch("src.agent.retry._compute_retry_delay", return_value=0):
        events = list(engine(tmp_path, provider, tool).submit("write"))
    assert len(calls) == 3 and target.read_text() == "x"
    assert not any(e[0] == "error" for e in events)


def test_five_returned_errors_stop_across_rounds(tmp_path):
    provider = CapturedSDK("openai").provider()
    tool = Probe(lambda **kwargs: ToolResult("failed", True))
    calls = []
    def stream(**kwargs):
        calls.append(1)
        block = ToolUseBlock(str(len(calls)), "probe", {"value": len(calls)})
        yield block
        yield final_call(block)
    provider.send_message_stream = stream
    events = list(engine(tmp_path, provider, tool).submit("fail"))
    assert len(calls) == 5 and any(e[0] == "error" for e in events)


def test_cancellation_interrupts_retry_wait():
    entered = threading.Event()
    token = CancellationToken()
    def stream(**kwargs):
        entered.set()
        raise TimeoutError("timeout")
        yield
    def run():
        with cancellation_scope(token):
            return list(call_model_with_retry(NS(send_message_stream=stream), "s", [], [], 20))
    with ThreadPoolExecutor(1) as pool, patch("src.agent.retry._compute_retry_delay", return_value=30):
        future = pool.submit(run)
        assert entered.wait(3)
        token.cancel()
        with pytest.raises(TaskCancelled):
            future.result(timeout=3)


def test_abort_closes_active_api_stream(tmp_path):
    entered, closed = threading.Event(), threading.Event()
    class Response:
        def __iter__(self):
            entered.set()
            assert closed.wait(3)
            raise OSError("stream closed")
            yield
        def close(self):
            closed.set()
    sdk = CapturedSDK("openai")
    sdk.client.chat.completions.create = lambda **kwargs: Response()
    agent = engine(tmp_path, sdk.provider(), Probe())
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(lambda: list(agent.submit("wait")))
        assert entered.wait(3)
        agent.abort()
        with pytest.raises(TaskCancelled):
            future.result(timeout=3)
    assert closed.is_set()


def wait_for(predicate, timeout=5):
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() >= deadline:
            pytest.fail("timed out waiting for subprocess")
        time.sleep(0.02)


def process_alive(pid):
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel.OpenProcess(0x1000, False, pid)
        if not handle:
            return False
        code = wintypes.DWORD()
        try:
            return bool(kernel.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == 259
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


@pytest.mark.parametrize("background", [False, True])
def test_cancel_shell_terminates_real_process_tree(tmp_path, background, monkeypatch):
    from src.security.shell_sandbox import ShellExecution
    monkeypatch.setattr("src.security.shell_sandbox.prepare_shell_execution",
        lambda command,workspace,*args,**kwargs: ShellExecution([sys.executable,str(workspace/"worker.py")],os.environ.copy(),None))
    script = tmp_path / "worker.py"
    pidfile = tmp_path / "child.pid"
    script.write_text("import subprocess,sys,time\nfrom pathlib import Path\n"
                      "child=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)'])\n"
                      f"Path({str(pidfile)!r}).write_text(str(child.pid))\n"
                      "time.sleep(60)\n", encoding="utf-8")
    token = CancellationToken()
    tool = RunShell(tmp_path)
    def run():
        with cancellation_scope(token):
            return tool.execute(command=f'"{sys.executable}" "{script}"', run_in_background=background)
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(run)
        try:
            wait_for(lambda: pidfile.exists() and bool(pidfile.read_text()))
            pid = int(pidfile.read_text())
            assert process_alive(pid)
            if background:
                assert not future.result(timeout=3).is_error
            token.cancel()
            if not background:
                with pytest.raises(TaskCancelled):
                    future.result(timeout=5)
            wait_for(lambda: not process_alive(pid))
        finally:
            token.cancel()


def test_parent_cancellation_reaches_background_agent(tmp_path):
    from src.tools.agent_tool import _start_background_agent, _get_background_task
    token = CancellationToken()
    entered = threading.Event()
    parent = engine(tmp_path, CapturedSDK("openai").provider(), Probe())
    def work(**kwargs):
        entered.set()
        current_token().wait(30)
    with patch("src.tools.agent_tool._run_agent", side_effect=work):
        with cancellation_scope(token):
            tid = _start_background_agent("work", "work", parent, parent._tool_registry, tmp_path)
        assert entered.wait(3)
        token.cancel()
        wait_for(lambda: _get_background_task(tid).status == "cancelled")


def test_shutdown_cancels_owned_background_process(tmp_path,monkeypatch):
    from src.security.shell_sandbox import ShellExecution
    monkeypatch.setattr("src.security.shell_sandbox.prepare_shell_execution",
        lambda command,workspace,*args,**kwargs: ShellExecution([sys.executable,str(workspace/"background.py")],os.environ.copy(),None))
    marker = tmp_path / "pid.txt"
    script = tmp_path / "background.py"
    script.write_text("import os,time\nfrom pathlib import Path\n"
                      f"Path({str(marker)!r}).write_text(str(os.getpid()))\n"
                      "time.sleep(60)\n", encoding="utf-8")
    token = CancellationToken()
    try:
        with cancellation_scope(token):
            result = RunShell(tmp_path).execute(command=f'"{sys.executable}" "{script}"', run_in_background=True)
        assert not result.is_error
        wait_for(lambda: marker.exists() and bool(marker.read_text()))
        pid = int(marker.read_text())
        shutdown_tasks()
        wait_for(lambda: not process_alive(pid))
    finally:
        token.cancel()


@pytest.mark.parametrize("kind", ["openai", "anthropic"])
def test_provider_preserves_json_parse_failure(kind):
    from test_fix_verify import FakeStream
    sdk = CapturedSDK(kind)
    if kind == "openai":
        sdk.client.chat.completions.create = lambda **kw: iter([NS(choices=[NS(delta=NS(
            content=None, tool_calls=[NS(index=0, id="bad", function=NS(name="probe", arguments="{"))]))])])
    else:
        class BadStream(FakeStream):
            def __iter__(self):
                yield NS(type="content_block_start", index=0, content_block=NS(type="tool_use", id="bad", name="probe"))
                yield NS(type="content_block_delta", index=0, delta=NS(type="input_json_delta", partial_json="{"))
                yield NS(type="content_block_stop", index=0)
        sdk.client.messages.stream = lambda **kw: BadStream()
    blocks = [e for e in sdk.provider().send_message_stream("s", [], []) if isinstance(e, ToolUseBlock)]
    assert len(blocks) == 1 and blocks[0].parse_error


@pytest.mark.parametrize("status", [429, 529])
def test_retry_classifies_http_status_without_message_keywords(status):
    class StatusError(Exception):
        status_code = status
    calls = []
    def stream(**kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise StatusError("opaque")
        yield StreamEnd({"role": "assistant", "content": "done"})
    with patch("src.agent.retry._compute_retry_delay", return_value=0):
        list(call_model_with_retry(NS(send_message_stream=stream), "s", [], [], 20))
    assert len(calls) == 2


def test_cancel_prevents_pending_write_from_starting():
    entered = threading.Event()
    token = CancellationToken()
    def read(**kwargs):
        entered.set()
        current_token().wait(10)
    reader = Probe(read)
    writer = Probe(read=False)
    writer.name = "write"
    with cancellation_scope(token):
        ex = StreamingToolExecutor({"probe": reader, "write": writer}, PermissionChecker(auto_approve=True))
        ex.add_tool(ToolUseBlock("r", "probe", {"value": 1}))
        ex.add_tool(ToolUseBlock("w", "write", {"value": 1}))
    try:
        assert entered.wait(3)
        token.cancel()
        with pytest.raises(TaskCancelled):
            ex.get_remaining_results()
        assert writer.calls == []
    finally:
        ex.cancel_all()


def test_invalid_tool_call_is_returned_to_model_without_aborting(tmp_path):
    provider = CapturedSDK("openai").provider()
    calls = []
    tool = Probe()
    def stream(**kwargs):
        calls.append(copy.deepcopy(kwargs["messages"]))
        if len(calls) == 1:
            block = ToolUseBlock("invalid", "probe", [1, 2])
            yield block
            yield final_call(block)
        else:
            yield StreamEnd({"role": "assistant", "content": "corrected"})
    provider.send_message_stream = stream
    events = list(engine(tmp_path, provider, tool).submit("invalid arguments"))
    assert len(calls) == 2 and not tool.calls
    assert json.loads(calls[1][-1]["content"])["error"]["code"] == "INVALID_ARGUMENTS"
    assert not any(e[0] == "error" for e in events)


@pytest.mark.skipif(os.name != "nt", reason="Windows Job Object host-exit guarantee")
def test_host_termination_closes_job_and_kills_background_child(tmp_path):
    marker = tmp_path / "pid.txt"
    worker = tmp_path / "worker.py"
    worker.write_text("import os,time\nfrom pathlib import Path\n"
                      f"Path({str(marker)!r}).write_text(str(os.getpid()))\n"
                      "time.sleep(60)\n", encoding="utf-8")
    host_script = tmp_path / "host.py"
    host_script.write_text("import time,sys,os\nfrom pathlib import Path\nfrom src.agent.loop import Engine\nfrom src.tools.shell_tool import RunShell\n"
                          "from src.security import shell_sandbox\n"
                          "shell_sandbox.prepare_shell_execution=lambda command,workspace,*args,**kwargs: shell_sandbox.ShellExecution([sys.executable,str(workspace/'worker.py')],os.environ.copy(),None)\n"
                          f"print(RunShell(Path({str(tmp_path)!r})).execute(command={f'"{sys.executable}" "{worker}"'!r}, run_in_background=True), file=sys.stderr, flush=True)\n"
                          "time.sleep(60)\n", encoding="utf-8")
    env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1]))
    diagnostics = tmp_path / "host-stderr.txt"
    with diagnostics.open("wb") as stderr_file:
        host = subprocess.Popen([sys.executable, str(host_script)], env=env,
                                stdout=subprocess.DEVNULL, stderr=stderr_file)
    try:
        try:
            wait_for(lambda: marker.exists() and bool(marker.read_text()), timeout=15)
        except BaseException:
            pytest.fail(f"Host exited {host.poll()}: {diagnostics.read_text(errors='replace')}")
        pid = int(marker.read_text())
        assert process_alive(pid)
        host.kill()
        host.wait(timeout=5)
        wait_for(lambda: not process_alive(pid))
    finally:
        if host.poll() is None:
            host.kill()
        host.wait(timeout=5)
