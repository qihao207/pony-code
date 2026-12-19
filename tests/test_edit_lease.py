"""Real tool and Engine regressions for trusted edit ownership and stale writes."""
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import pytest

from src.security.edit_lease import EDIT_LEASES, edit_scope, current_owner
from src.tools.file_tools import FileEditTool, ReadFile, WriteFile


@pytest.fixture(autouse=True)
def owner():
    identity = object()
    with edit_scope(identity):
        yield identity
    EDIT_LEASES.release_owner(identity)


@pytest.mark.parametrize("cls", [FileEditTool, WriteFile])
def test_prepare_snapshot_and_unchanged_reader(tmp_path, cls):
    p = tmp_path / "a.txt"
    p.write_bytes("A=0\r\n中文\r\n".encode())
    before = p.read_bytes()
    tool = cls(tmp_path)
    assert "expected_hash" not in tool.input_schema["properties"]
    result = tool.execute(path="a.txt", action="prepare")
    assert not result.is_error and "中文" in result.content
    assert p.read_bytes() == before
    assert ReadFile(tmp_path).execute(path="a.txt").content == "A=0\n中文\n"
    assert ReadFile(tmp_path).execute(path="a.txt", start_line=1, end_line=1).content == "     1 | A=0"


def apply(tool, text="done"):
    if isinstance(tool, FileEditTool):
        return tool.execute(path="a.txt", old_string="A=0", new_string=text)
    return tool.execute(path="a.txt", content=text)


@pytest.mark.parametrize("first,second", [(FileEditTool, FileEditTool), (WriteFile, WriteFile),
                                         (FileEditTool, WriteFile)])
def test_competing_agents_share_lease_and_can_retry(tmp_path, first, second):
    (tmp_path / "a.txt").write_text("A=0")
    barrier = threading.Barrier(2)
    owners = [object(), object()]
    def worker(cls, identity):
        with edit_scope(identity):
            tool = cls(tmp_path)
            prep = tool.execute(path="a.txt", action="prepare")
            barrier.wait(timeout=5)
            if prep.is_error:
                return prep
            return apply(tool)
    try:
        with ThreadPoolExecutor(2) as pool:
            fs = [pool.submit(worker, cls, identity) for cls, identity in zip((first, second), owners)]
            results = [f.result(timeout=10) for f in fs]
        assert sum(not r.is_error for r in results) == 1
        assert "FILE_BUSY" in next(r.content for r in results if r.is_error)
        with edit_scope(object()):
            t = WriteFile(tmp_path)
            assert not t.execute(path="a.txt", action="prepare").is_error
            assert not apply(t, "retry").is_error
    finally:
        for identity in owners:
            EDIT_LEASES.release_owner(identity)


@pytest.mark.parametrize("cls", [FileEditTool, WriteFile])
@pytest.mark.parametrize("change", ["modify", "delete"])
def test_external_change_or_delete_rejects_stale_write(tmp_path, cls, change):
    p = tmp_path / "a.txt"; p.write_text("A=0")
    tool = cls(tmp_path)
    tool.execute(path="a.txt", action="prepare")
    if change == "delete": p.unlink()
    else: p.write_text("A=0\nexternal change outside edit range")
    result = apply(tool)
    assert result.is_error and "FILE_CHANGED" in result.content
    assert (not p.exists()) if change == "delete" else "external" in p.read_text()


def test_existing_file_requires_prepare_and_each_success_releases(tmp_path):
    (tmp_path / "a.txt").write_text("A=0")
    tool = WriteFile(tmp_path)
    assert "PREPARE_REQUIRED" in apply(tool).content
    assert not tool.execute(path="a.txt", action="prepare").is_error
    assert not apply(tool).is_error
    assert "PREPARE_REQUIRED" in apply(tool).content


def test_expiry_cannot_apply_old_snapshot(tmp_path, monkeypatch):
    now = [10.0]
    monkeypatch.setattr(EDIT_LEASES, "clock", lambda: now[0])
    (tmp_path / "a.txt").write_text("A=0")
    tool = WriteFile(tmp_path)
    tool.execute(path="a.txt", action="prepare")
    now[0] += EDIT_LEASES.ttl + 1
    assert "PREPARE_REQUIRED" in apply(tool).content
    with edit_scope("other"):
        assert not tool.execute(path="a.txt", action="prepare").is_error
        assert not apply(tool).is_error


def test_cross_agent_release_and_forged_owner_cannot_steal(tmp_path, owner):
    (tmp_path / "a.txt").write_text("A=0")
    tool = WriteFile(tmp_path)
    tool.execute(path="a.txt", action="prepare")
    with edit_scope("other"):
        assert "FILE_BUSY" in tool.execute(path="a.txt", action="release", owner=owner).content
        assert "FILE_BUSY" in tool.execute(path="a.txt", content="bad", owner=owner).content
    assert not tool.execute(path="a.txt", action="release").is_error
    with edit_scope("other"):
        assert not tool.execute(path="a.txt", action="prepare").is_error
        assert not apply(tool).is_error


def test_missing_file_reservation_and_atomic_creation(tmp_path):
    tool = WriteFile(tmp_path)
    tool.execute(path="a.txt", action="prepare")
    with edit_scope("other"):
        assert "FILE_BUSY" in apply(tool).content
    assert not apply(tool).is_error
    assert (tmp_path / "a.txt").read_text() == "done"


def test_two_unprepared_creators_only_one_wins(tmp_path):
    barrier = threading.Barrier(2)
    def create():
        with edit_scope(object()):
            barrier.wait(timeout=5)
            return apply(WriteFile(tmp_path))
    with ThreadPoolExecutor(2) as pool:
        fs = [pool.submit(create) for _ in range(2)]
        assert sum(not f.result(timeout=10).is_error for f in fs) == 1


def test_replace_all_and_failed_validation_keep_snapshot(tmp_path):
    p = tmp_path / "a.txt"; p.write_text("A=0 A=0")
    tool = FileEditTool(tmp_path)
    tool.execute(path="a.txt", action="prepare")
    assert apply(tool).is_error
    assert not tool.execute(path="a.txt", old_string="A=0", new_string="ok", replace_all=True).is_error
    assert p.read_text() == "ok ok"


def make_engine(tmp_path, final_error=False):
    from src.agent.loop import Engine
    from src.llm.provider import ToolUseBlock, StreamEnd
    from src.security.permission import PermissionChecker
    from test_fix_verify import CapturedSDK, tool_pair
    provider = CapturedSDK("openai").provider()
    calls = []
    def stream(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            yield ToolUseBlock("prep", "write_file", {"path": "a.txt", "action": "prepare"})
            yield StreamEnd(tool_pair(provider, "prep", "write_file", "")[0])
        elif final_error:
            raise ValueError("test failure")
        else:
            yield StreamEnd({"role": "assistant", "content": "done"}, text="done")
    provider.send_message_stream = stream
    return Engine(tools=[WriteFile(tmp_path)], system_prompt="test", provider=provider,
                  model="test", permission_checker=PermissionChecker(auto_approve=True), workspace_dir=tmp_path)


@pytest.mark.parametrize("finish", ["normal", "close", "error"])
def test_engine_releases_on_finish_cancel_or_error(tmp_path, finish):
    p = tmp_path / "a.txt"; p.write_text("A=0")
    engine = make_engine(tmp_path, final_error=finish == "error")
    stream = engine.submit("prepare")
    for event in stream:
        if event[0] == "tool_result": break
    assert "FILE_BUSY" in WriteFile(tmp_path).execute(path="a.txt", action="prepare").content
    if finish == "close": stream.close()
    else: list(stream)
    assert not WriteFile(tmp_path).execute(path="a.txt", action="prepare").is_error


def test_two_engines_sharing_tools_do_not_share_identity(tmp_path):
    (tmp_path / "a.txt").write_text("A=0")
    first, second = make_engine(tmp_path), make_engine(tmp_path)
    second._tools = first._tools
    stream = first.submit("prepare")
    for event in stream:
        if event[0] == "tool_result": break
    events = list(second.submit("prepare"))
    assert any(e[0] == "tool_result" and "FILE_BUSY" in e[3] for e in events)
    stream.close()


def test_worker_receives_trusted_context(tmp_path):
    from src.agent.tool_executor import StreamingToolExecutor
    from src.llm.provider import ToolUseBlock
    from types import SimpleNamespace
    from src.tools.base import ToolResult
    seen = []
    def execute(**kwargs):
        seen.append(current_owner())
        return ToolResult(content="ok")
    tool = SimpleNamespace(execute=execute, is_read_only=lambda: True)
    ex = StreamingToolExecutor({"probe": tool}, SimpleNamespace(check=lambda *args: "allow"))
    identity = current_owner()
    try:
        ex.add_tool(ToolUseBlock("probe", "probe", {}))
        ex.get_remaining_results()
        assert seen == [identity]
    finally:
        ex.cancel_all()


def test_prepare_and_apply_on_different_threads(tmp_path, owner):
    (tmp_path / "a.txt").write_text("A=0")
    tool = WriteFile(tmp_path)
    assert not tool.execute(path="a.txt", action="prepare").is_error
    def worker():
        with edit_scope(owner):
            return apply(tool)
    with ThreadPoolExecutor(1) as pool:
        assert not pool.submit(worker).result(timeout=5).is_error


def test_expired_owner_cannot_steal_reassigned_lease(tmp_path, monkeypatch):
    now = [1.0]
    monkeypatch.setattr(EDIT_LEASES, "clock", lambda: now[0])
    (tmp_path / "a.txt").write_text("A=0")
    tool = WriteFile(tmp_path)
    tool.execute(path="a.txt", action="prepare")
    now[0] += EDIT_LEASES.ttl + 1
    with edit_scope("new-owner"):
        assert not tool.execute(path="a.txt", action="prepare").is_error
    assert "FILE_BUSY" in apply(tool).content
    with edit_scope("new-owner"):
        assert not apply(tool).is_error
