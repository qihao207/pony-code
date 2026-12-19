"""The Plan-mode write exception must not become a general file writer."""
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import pytest

from src.security.permission import Mode, PermissionChecker
from src.security.edit_lease import EDIT_LEASES, edit_scope
from src.tools.plan_tool import SavePlanTool


def test_save_utf8_markdown_creates_only_fixed_directory(tmp_path):
    tool = SavePlanTool(tmp_path)
    result = tool.execute(filename="login-plan.md", content="# 登录方案\n\n1. 阅读代码\n2. 实现并测试\n")
    assert not result.is_error
    assert ".pony/plans/login-plan.md" in result.content
    assert (tmp_path/".pony/plans/login-plan.md").read_text("utf-8").startswith("# 登录方案")
    assert not tool.is_read_only()  # Writes remain serial and tracked as effects.


@pytest.mark.parametrize("filename", [
    "../main.py", "../escape.md", "sub/plan.md", r"sub\plan.md",
    ".pony/plans/a.md", "/tmp/a.md", r"C:\a.md", r"C:a.md",
    r"\\server\share\a.md", "plan.md:stream", "plan.md.", "plan.md ",
    "plan.py", "plan.py.md", "CON.md", "NUL.md", "plan.md\n", "plan\x00.md",
])
def test_unsafe_filename_cannot_write_anything(tmp_path, filename):
    result = SavePlanTool(tmp_path).execute(filename=filename, content="bad")
    assert result.is_error
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("params", [
    {"filename":"x.md", "content":"", "path":"main.py"},
    {"filename":"x.md", "content":"bad", "workspace_dir":".."},
    {"filename":"x.md", "content":" "},
    {"filename":"x.md", "content":123},
    {"filename":123, "content":"bad"},
    {"filename":"x.md", "content":"x"*100001},
])
def test_direct_call_validation_does_not_depend_on_model_schema(tmp_path, params):
    assert SavePlanTool(tmp_path).execute(**params).is_error
    assert list(tmp_path.iterdir()) == []


def test_existing_plan_and_racing_creators_never_overwrite(tmp_path):
    tool = SavePlanTool(tmp_path)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda text: tool.execute(filename="same.md", content=text), ["first", "second"]))
    assert sum(not r.is_error for r in results) == 1
    path = tmp_path/".pony/plans/same.md"
    before = path.read_bytes()
    assert tool.execute(filename="same.md", content="overwrite").error_code == "PLAN_EXISTS"
    assert path.read_bytes() == before


def test_external_creation_between_check_and_open_is_exclusively_rejected(tmp_path):
    import src.tools.plan_tool as plans
    original = plans.write_workspace_text
    def race(path, root, content, **kwargs):
        path.parent.mkdir(parents=True)
        path.write_text("external winner")
        return original(path, root, content, **kwargs)
    with patch.object(plans, "write_workspace_text", side_effect=race):
        result = SavePlanTool(tmp_path).execute(filename="race.md", content="must not overwrite")
    assert result.error_code == "PLAN_EXISTS"
    assert (tmp_path/".pony/plans/race.md").read_text() == "external winner"


@pytest.mark.parametrize("component", [".pony", ".pony/plans"])
def test_symlink_parent_cannot_redirect_plan_outside_or_elsewhere_inside_workspace(tmp_path, component):
    ws=tmp_path/"ws"; ws.mkdir()
    elsewhere=tmp_path/"elsewhere"; elsewhere.mkdir()
    link=ws/component
    link.parent.mkdir(parents=True, exist_ok=True)
    try: link.symlink_to(elsewhere, target_is_directory=True)
    except OSError: pytest.skip("OS does not grant symlink creation")
    result=SavePlanTool(ws).execute(filename="escape.md", content="bad")
    assert result.is_error and list(elsewhere.iterdir()) == []


@pytest.mark.parametrize("hardlink", [False, True])
def test_target_links_cannot_overwrite_another_file(tmp_path, hardlink):
    ws=tmp_path/"ws"; ws.mkdir()
    target=tmp_path/"important.md"; target.write_text("original")
    directory=ws/".pony/plans"; directory.mkdir(parents=True)
    try:
        if hardlink: os.link(target, directory/"x.md")
        else: (directory/"x.md").symlink_to(target)
    except OSError: pytest.skip("OS does not grant link creation")
    assert SavePlanTool(ws).execute(filename="x.md", content="bad").is_error
    assert target.read_text() == "original"


def test_parent_link_substitution_after_validation_cannot_escape(tmp_path):
    import src.tools.plan_tool as plans
    ws=tmp_path/"ws"; ws.mkdir()
    directory=ws/".pony/plans"; directory.mkdir(parents=True)
    outside=tmp_path/"outside"; outside.mkdir()
    original=plans.write_workspace_text
    def swap(path, root, text, **kwargs):
        directory.rmdir()
        try: directory.symlink_to(outside, target_is_directory=True)
        except OSError: pytest.skip("OS does not grant symlink creation")
        return original(path, root, text, **kwargs)
    with patch.object(plans, "write_workspace_text", side_effect=swap):
        result=SavePlanTool(ws).execute(filename="x.md", content="bad")
    assert result.is_error and list(outside.iterdir()) == []


def test_parent_link_substitution_after_io_validation_cannot_escape(tmp_path):
    import src.security.workspace_paths as paths
    ws=tmp_path/"ws"; ws.mkdir()
    directory=ws/".pony/plans"; directory.mkdir(parents=True)
    outside=tmp_path/"outside"; outside.mkdir()
    original=paths.resolve_workspace
    def swap(*args, **kwargs):
        result=original(*args, **kwargs)
        directory.rmdir()
        try: directory.symlink_to(outside, target_is_directory=True)
        except OSError: pytest.skip("OS does not grant symlink creation")
        return result
    with patch.object(paths, "resolve_workspace", side_effect=swap):
        result=SavePlanTool(ws).execute(filename="x.md", content="bad")
    assert result.is_error and list(outside.iterdir()) == []


def test_active_edit_lease_is_not_bypassed(tmp_path):
    from src.tools.file_tools import WriteFile
    owner=object()
    try:
        with edit_scope(owner):
            assert not WriteFile(tmp_path).execute(path=".pony/plans/x.md", action="prepare").is_error
        result=SavePlanTool(tmp_path).execute(filename="x.md", content="bad")
        assert result.error_code == "FILE_BUSY"
        assert not (tmp_path/".pony/plans/x.md").exists()
    finally: EDIT_LEASES.release_owner(owner)


def test_task_constraint_and_user_cancellation_are_respected(tmp_path):
    from src.features.task_state import TaskStore, task_scope
    from src.agent.cancellation import CancellationToken, cancellation_scope, TaskCancelled
    store=TaskStore()
    tid=store.create("do not write plans")
    store.update(tid, constraints=[{"kind":"deny_write", "path":".pony", "text":"do not write plans"}])
    with task_scope(store, tid):
        assert SavePlanTool(tmp_path).execute(filename="x.md", content="bad").error_code == "PLAN_PATH_DENIED"
    token=CancellationToken(); token.cancel()
    with cancellation_scope(token), pytest.raises(TaskCancelled):
        SavePlanTool(tmp_path).execute(filename="x.md", content="bad")
    assert list(tmp_path.iterdir()) == []
    store.close()


@pytest.mark.parametrize("mode", [Mode.PLAN, Mode.ASK, Mode.AUTO])
def test_plan_writer_is_allowed_without_approval_but_generic_writes_stay_blocked_in_plan(mode):
    tool=SavePlanTool(Path.cwd())
    permission=PermissionChecker(); permission.mode=mode
    with patch.object(permission, "_prompt", side_effect=AssertionError("no approval needed")):
        assert permission.check(tool, {"filename":"p.md", "content":"plan"}) == "allow"
        if mode == Mode.PLAN:
            assert permission.check("write_file", {"path":".pony/plans/p.md", "content":"bad"}) == "deny"
            assert permission.check("edit_file", {"path":"main.py"}) == "deny"


@pytest.mark.parametrize("name", ["CLAUDE.md", "CLAUDE.local.md"])
def test_plan_cannot_bypass_writer_restriction_using_maintenance_shortcut(name):
    permission=PermissionChecker(auto_approve=True); permission.mode=Mode.PLAN
    for tool in ("write_file", "edit_file"):
        assert permission.check(tool, {"path":name, "content":"bad"}) == "deny"


@pytest.mark.parametrize("kind", ["openai", "anthropic"])
def test_plan_engine_saves_document_and_keeps_code_unchanged(tmp_path, kind):
    from src.agent.loop import Engine
    from src.llm.provider import ToolUseBlock, StreamEnd
    from src.tools.file_tools import WriteFile
    from src.tools.registry import ToolRegistry
    from test_fix_verify import CapturedSDK, tool_pair
    code=tmp_path/"main.py"; code.write_text("original code")
    provider=CapturedSDK(kind).provider()
    permission=PermissionChecker(); permission.mode=Mode.PLAN
    registry=ToolRegistry()
    registry.register(SavePlanTool(tmp_path)); registry.register(WriteFile(tmp_path))
    calls=[]
    def stream(**kwargs):
        calls.append(kwargs)
        names={s.get("function",s)["name"] for s in kwargs["tools"]}
        assert names == {"save_plan"}
        if len(calls) == 1:
            yield ToolUseBlock("save", "save_plan", {"filename":"implementation.md", "content":"# Plan\nRead, implement, test."})
            yield StreamEnd(tool_pair(provider,"save","save_plan","")[0])
        else:
            yield StreamEnd({"role":"assistant", "content":"Plan saved"}, "Plan saved")
    provider.send_message_stream=stream
    engine=Engine(list(registry.values()), "", permission, provider, workspace_dir=tmp_path, tool_registry=registry)
    events=list(engine.submit("Only save the plan"))
    assert not any(e[0]=="error" for e in events)
    assert len(calls)==2 and code.read_text()=="original code"
    assert (tmp_path/".pony/plans/implementation.md").read_text("utf-8").startswith("# Plan")
    assert "save_plan" in calls[0]["system_prompt"]
    assert engine._task_store.get(engine._last_task_id).status == "completed"
