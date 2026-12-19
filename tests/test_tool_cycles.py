"""Task-wide cycle detection with real file effects and Engine enforcement."""
import pytest
from src.agent.progress import ProgressGuard
from src.tools.base import ToolResult, ExecutionContent
from src.tools.file_tools import WriteFile
from src.security.edit_lease import edit_scope, EDIT_LEASES


def item(name, args, text="same", error=False):
    return ("id", name, args, ExecutionContent(ToolResult(text, error)), 0)


@pytest.mark.parametrize("period", [2, 3, 4])
def test_cycles_across_rounds_warn_then_stop(period):
    guard = ProgressGuard()
    calls = [item("run_shell", {"command": f"check{i}"}) for i in range(period)]
    decisions = [guard.observe([call]) for call in calls * 3]
    assert decisions[period * 2 - 1] == "cycle_warn"
    assert decisions[-1] == "finalize"


def test_argument_order_and_bookkeeping_do_not_hide_cycle():
    guard = ProgressGuard()
    decisions = []
    for i in range(3):
        args = {"path": "a", "start_line": 1} if i % 2 else {"start_line": 1, "path": "a"}
        decisions.append(guard.observe([item("read_file", args)]))
        guard.observe([item("todo_update", {"i": i})])
        guard.observe([item("write_file", {"path": "a", "action": "prepare"})])
        decisions.append(guard.observe([item("run_shell", {"command": "check"}, "failed", True)]))
    assert decisions[3] == "cycle_warn"
    assert decisions[-1] == "finalize"


def test_changed_outcomes_are_not_repeated_cycles():
    guard = ProgressGuard()
    for i in range(8):
        assert guard.observe([item("read_file", {"path": "a"}, f"version{i}")]) is None
        assert guard.observe([item("run_shell", {"command": "pytest"}, f"failures={8-i}")]) is None


def test_normal_edit_test_iterations_are_not_blocked(tmp_path):
    guard = ProgressGuard()
    tool = WriteFile(tmp_path)
    owner = object()
    try:
        with edit_scope(owner):
            for i in range(6):
                tool.execute(path="a.py", action="prepare")
                result = tool.execute(path="a.py", content=f"value={i}")
                assert not result.is_error
                assert guard.observe([("id", "write_file", {"path": "a.py", "content": f"value={i}"}, ExecutionContent(result), 0)]) is None
                assert guard.observe([item("run_shell", {"command": "pytest"}, f"failures={6-i}")]) is None
    finally:
        EDIT_LEASES.release_owner(owner)


def test_real_file_oscillation_even_with_changed_arguments(tmp_path):
    guard = ProgressGuard()
    tool = WriteFile(tmp_path)
    owner = object()
    decisions = []
    try:
        with edit_scope(owner):
            for i in range(6):
                tool.execute(path="a.py", action="prepare")
                result = tool.execute(path="a.py", content=str(i % 2))
                assert not result.is_error
                # Different call arguments cannot hide identical disk states.
                args = {"path": "a.py", "content": str(i % 2), "variation": i}
                decisions.append(guard.observe([("id", "write_file", args, ExecutionContent(result), 0)]))
        assert decisions[3] == "cycle_warn"
        assert decisions[-1] == "finalize"
        assert (tmp_path / "a.py").read_text() == "1"
    finally:
        EDIT_LEASES.release_owner(owner)


@pytest.mark.parametrize("ignores_stop", [False, True])
def test_engine_enforces_cycle_stop(tmp_path, ignores_stop):
    from src.agent.loop import Engine
    from src.llm.provider import ToolUseBlock, StreamEnd
    from src.security.permission import PermissionChecker
    from test_fix_verify import CapturedSDK, tool_pair
    provider = CapturedSDK("openai").provider()
    executions = []
    class Probe(WriteFile):
        @property
        def name(self): return "probe"
        @property
        def input_schema(self): return {"type": "object", "properties": {"value": {"type": "integer"}}, "required": ["value"]}
        def execute(self, **args):
            executions.append(args["value"])
            return ToolResult("unchanged")
    requests = []
    def stream(system_prompt, messages, tools, max_tokens=4096):
        requests.append(tools)
        tid = str(len(requests))
        if tools or ignores_stop:
            yield ToolUseBlock(tid, "probe", {"value": len(requests) % 2})
            yield StreamEnd(tool_pair(provider, tid, "probe", "")[0])
        else:
            yield StreamEnd({"role": "assistant", "content": "partial result"}, text="partial result")
    provider.send_message_stream = stream
    engine = Engine(tools=[Probe(tmp_path)], system_prompt="test", provider=provider,
                    model="test", permission_checker=PermissionChecker(auto_approve=True), workspace_dir=tmp_path)
    events = list(engine.submit("check"))
    # The duplicate-call guard rejects one of six attempts before execution.
    assert len(executions) == 5
    assert len(requests) == 7 and requests[-1] == []
    assert any(e[0] == "error" for e in events) == ignores_stop
