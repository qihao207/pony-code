from unittest.mock import patch

import pytest

from src.agent.loop import Engine
from src.agent.tool_executor import StreamingToolExecutor
from src.llm.provider import ToolUseBlock
from src.security.permission import Mode, PermissionChecker
from src.tools.base import Tool
from src.tools.registry import ToolRegistry
from test_fix_verify import CapturedSDK


READ_ONLY = {"read_file", "list_files", "search_files", "glob", "git_diff", "web_fetch", "web_search", "Skill"}
PLAN_ALLOWED = READ_ONLY | {"save_plan"}
BLOCKED = {"write_file", "edit_file", "run_shell", "agent", "ask_user", "todo_write", "todo_update", "unknown_extension"}


class StubTool(Tool):
    def __init__(self, name): self._name = name
    @property
    def name(self): return self._name
    @property
    def description(self): return "test tool"
    @property
    def input_schema(self): return {"type": "object", "properties": {}}
    def execute(self, **kwargs): raise AssertionError("must not execute")


@pytest.mark.parametrize("provider_kind", ["openai", "anthropic", "neutral"])
def test_plan_filters_schemas_and_mode_switch_restores_them(tmp_path, provider_kind):
    registry = ToolRegistry()
    for name in sorted(PLAN_ALLOWED | BLOCKED): registry.register(StubTool(name))
    checker = PermissionChecker(auto_approve=True)
    provider = CapturedSDK("openai" if provider_kind == "neutral" else provider_kind).provider()
    engine = Engine(list(registry.values()), "", checker, provider, workspace_dir=tmp_path,
                    tool_registry=None if provider_kind == "neutral" else registry)
    def names(): return {schema.get("function", schema)["name"] for schema in engine._tools_for_provider()}
    checker.mode = Mode.PLAN
    with patch.object(checker, "_prompt") as prompt:
        assert names() == PLAN_ALLOWED
        prompt.assert_not_called()
    for mode in (Mode.ASK, Mode.AUTO):
        checker.mode = mode
        assert names() == PLAN_ALLOWED | BLOCKED
    checker.mode = Mode.PLAN
    assert names() == PLAN_ALLOWED
    # Filtering is per request: registered tools remain intact.
    assert {name for name, _ in registry.items()} == PLAN_ALLOWED | BLOCKED


@pytest.mark.parametrize("name", sorted(BLOCKED))
def test_hidden_tool_call_still_denied_by_executor(name):
    checker = PermissionChecker(auto_approve=True)
    checker.mode = Mode.PLAN
    checker._always_allow.add(name)
    executor = StreamingToolExecutor({name: StubTool(name)}, checker)
    try:
        with patch.object(checker, "_prompt") as prompt:
            executor.add_tool(ToolUseBlock(id="hidden", name=name, arguments={}))
            executor.get_remaining_results()
            assert executor.get_all_results()[0][3].error_code == "PERMISSION_DENIED"
            prompt.assert_not_called()
    finally:
        executor.close()


@pytest.mark.parametrize("name", sorted(PLAN_ALLOWED))
def test_plan_visibility_matches_execution_policy(name):
    checker = PermissionChecker()
    checker.mode = Mode.PLAN
    assert checker.is_tool_visible(name)
    if name == "web_fetch":
        with patch.object(checker, "_prompt", return_value=True):
            assert checker.check(name, {}) == "allow"
    else:
        assert checker.check(name, {}) == "allow"


def test_direct_task_filter_still_composes_with_plan(tmp_path):
    registry = ToolRegistry()
    for name in ("read_file", "todo_write", "todo_update"): registry.register(StubTool(name))
    checker = PermissionChecker()
    engine = Engine(list(registry.values()), "", checker, CapturedSDK("openai").provider(),
                    workspace_dir=tmp_path, tool_registry=registry)
    tid = engine._task_store.create("simple")
    engine._task_store.update(tid, execution_mode="direct")
    engine._last_task_id = tid
    for mode in (Mode.PLAN, Mode.ASK):
        checker.mode = mode
        assert [s["function"]["name"] for s in engine._tools_for_provider()] == ["read_file"]
