"""Background execution must not move the prompt; extraction is batched."""
import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from test_fix_verify import CapturedSDK
from src.agent.loop import Engine
from src.features import memory
from src.llm.provider import ToolUseBlock, StreamEnd, TextDelta
from src.security.permission import PermissionChecker
from src.tools.base import Tool, ToolResult
from src import terminal


class Note(Tool):
    name = "note"
    description = "serial tool"
    input_schema = {"type": "object", "properties": {}}
    def execute(self, **kwargs):
        return ToolResult("stored")


@pytest.mark.parametrize("kind", ["openai", "anthropic"])
def test_actual_quiet_loop_with_serial_tool_has_no_newline_or_spinner(tmp_path, capsys, kind):
    provider = CapturedSDK(kind).provider()
    calls = []
    def stream(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            yield ToolUseBlock("one", "note", {})
            if kind == "openai":
                assistant = {"role": "assistant", "content": None, "tool_calls": [
                    {"id": "one", "type": "function", "function": {"name": "note", "arguments": "{}"}}]}
            else:
                assistant = {"role": "assistant", "content": [
                    {"type": "tool_use", "id": "one", "name": "note", "input": {}}]}
            yield StreamEnd(assistant)
        else:
            yield TextDelta("done")
            yield StreamEnd({"role": "assistant", "content": "done"}, "done")
    provider.send_message_stream = stream
    engine = Engine([Note()], "", PermissionChecker(auto_approve=True), provider, workspace_dir=tmp_path)
    assert engine.run("remember", quiet=True) == "done"
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err == ""
    assert len(calls) == 2 and engine._task_store.get(engine._last_task_id).status == "completed"


def test_quiet_spinner_never_starts_a_thread_or_writes_carriage_return(capsys):
    with terminal.quiet_output(True):
        spinner = terminal.Spinner()
        spinner.start()
        spinner.stop()
        terminal.print_if_visible()
    assert spinner._thread is None
    assert capsys.readouterr().out == ""
    terminal.print_if_visible("foreground visible")
    assert "foreground visible" in capsys.readouterr().out


def history(index=0):
    return [{"role": "user", "content": "preference"},
            {"role": "assistant", "content": "answer"},
            {"role": "user", "content": str(index)}]


def test_memory_batches_three_turns_and_enforces_cooldown(tmp_path, monkeypatch):
    memory.ensure_memory_dir(tmp_path)
    parent = SimpleNamespace(_trace=None, _cost_tracker=None, _cancellation=None)
    launched = []
    monkeypatch.setenv("PONY_MEMORY_EXTRACT_MIN_TURNS", "3")
    monkeypatch.setenv("PONY_MEMORY_EXTRACT_COOLDOWN_S", "300")
    with patch.object(memory.time, "time", return_value=1000), \
         patch.object(memory, "start_background", side_effect=lambda fn, **kw: launched.append(fn)):
        for i in range(3):
            memory.run_memory_extraction(parent, tmp_path, history(i))
        assert len(launched) == 1
        memory._release_lock(tmp_path)  # Worker completion in this scheduling fixture.
        for i in range(3, 7):
            memory.run_memory_extraction(parent, tmp_path, history(i))
        assert len(launched) == 1
    with patch.object(memory.time, "time", return_value=1301), \
         patch.object(memory, "start_background", side_effect=lambda fn, **kw: launched.append(fn)):
        memory.run_memory_extraction(parent, tmp_path, history(7))
    assert len(launched) == 2
    memory._release_lock(tmp_path)


def test_memory_can_be_disabled_with_zero_background_requests(tmp_path, monkeypatch):
    monkeypatch.setenv("PONY_MEMORY_AUTO_EXTRACT", "0")
    with patch.object(memory, "start_background") as spawn:
        for i in range(10):
            memory.run_memory_extraction(SimpleNamespace(_trace=None), tmp_path, history(i))
    spawn.assert_not_called()


def test_successful_snapshot_is_not_extracted_again_after_restart(tmp_path):
    memory.ensure_memory_dir(tmp_path)
    messages = history()
    memory._record_extraction(tmp_path, messages)
    assert not memory._should_extract(messages, tmp_path)
    assert memory._should_extract(history(1), tmp_path)
    assert "history_digest" in json.loads((tmp_path / ".last_extraction.json").read_text())


def test_thread_start_failure_releases_memory_lock(tmp_path, monkeypatch):
    memory.ensure_memory_dir(tmp_path)
    monkeypatch.setenv("PONY_MEMORY_EXTRACT_MIN_TURNS", "1")
    monkeypatch.setenv("PONY_MEMORY_EXTRACT_COOLDOWN_S", "0")
    with patch.object(memory,"start_background",side_effect=RuntimeError("thread failed")):
        with pytest.raises(RuntimeError):
            memory.run_memory_extraction(SimpleNamespace(_trace=None,_cost_tracker=None),tmp_path,history())
    assert not (tmp_path / ".extraction.lock").exists()


def test_one_completed_turn_can_extract_but_next_turn_waits_300_seconds(tmp_path, monkeypatch):
    memory.ensure_memory_dir(tmp_path)
    monkeypatch.setenv("PONY_MEMORY_EXTRACT_MIN_TURNS", "1")
    monkeypatch.setenv("PONY_MEMORY_EXTRACT_COOLDOWN_S", "300")
    parent = SimpleNamespace(_trace=None, _cost_tracker=None)
    messages = [{"role": "user", "content": "记住偏好"}, {"role": "assistant", "content": "收到"}]
    launches = []
    with patch.object(memory, "start_background", side_effect=lambda fn, **kw: launches.append(fn)):
        with patch.object(memory.time, "time", return_value=1000):
            memory.run_memory_extraction(parent, tmp_path, messages)
        assert len(launches) == 1
        memory._release_lock(tmp_path)
        with patch.object(memory.time, "time", return_value=1299):
            memory.run_memory_extraction(parent, tmp_path, messages + history(1))
        assert len(launches) == 1
        with patch.object(memory.time, "time", return_value=1300):
            memory.run_memory_extraction(parent, tmp_path, messages + history(2))
        assert len(launches) == 2
    memory._release_lock(tmp_path)
