"""Natural-language model view preserves execution facts, hides bookkeeping."""
import re

import pytest

from src.features.task_state import TaskStore, task_scope, check_write
from src.tools.todo_tools import TodoWriteTool, TodoUpdateTool


def make_task(store):
    request = "修复 parser.py，输出必须为 helloword；不要修改 tests/，不要上传代码。"
    tid = store.create(request, session_id="SESSION_PRIVATE", constraints=[
        {"kind": "deny_write", "text": "不要修改测试文件", "path": "tests/", "source": "SOURCE_PRIVATE", "quote": "不要修改 tests/"},
        {"kind": "semantic", "text": "不要上传代码", "source": "user", "quote": "不要上传代码"},
    ])
    store.update(tid, goal="修复解析逻辑并验证", execution_mode="tracked", status="running",
        intents=["code_change", "test"], goal_quotes=[request],
        clarification_answer="只使用 Python，保持原有接口。", steps=[
            {"subject": "定位", "description": "检查 src/parser.py 的空输入分支", "status": "completed"},
            {"subject": "修复", "description": "保持 public_parse 接口", "status": "in_progress"},
            {"subject": "测试", "description": "运行现有测试，不修改预期结果", "status": "pending"},
        ], plan_committed=True)
    return tid, request


def test_model_view_has_facts_and_no_internal_json_fields():
    store = TaskStore()
    try:
        tid, request = make_task(store)
        before = store.get(tid)
        text = store.prompt(tid)
        assert request in text and "修复解析逻辑并验证" in text
        assert "只使用 Python，保持原有接口。" in text
        assert "禁止写入的工作区相对路径：tests/" in text
        assert "不要上传代码" in text and "当前状态：执行中" in text
        assert "1. [已完成] 定位" in text
        assert "2. [进行中] 修复" in text
        assert "3. [待处理] 测试" in text
        assert "已标记完成 1/3 项" in text
        assert "保持 public_parse 接口" in text
        for hidden in [tid, "SESSION_PRIVATE", "SOURCE_PRIVATE", "task_id", "goal_quotes", "created_at", '"steps"', '"constraints"', '"revision"', "code_change"]:
            assert hidden not in text
        assert store.get(tid) == before
    finally:
        store.close()


def test_direct_task_has_no_unnecessary_plan_version_or_duplicate_request():
    store = TaskStore()
    try:
        tid = store.create("打印 helloword，不要修改其他文件")
        store.update(tid, execution_mode="direct")
        text = store.prompt(tid)
        assert text.count("打印 helloword，不要修改其他文件") == 1
        assert "不调用 todo_write 或 todo_update" in text
        assert "计划版本" not in text and "expected_plan_revision" not in text
        assert "仍须遵守用户原始要求" in text
    finally:
        store.close()


def test_displayed_plan_version_drives_real_replan_and_progress_updates():
    store = TaskStore()
    try:
        tid, _ = make_task(store)
        version = int(re.search(r"当前计划版本：(\d+)", store.prompt(tid))[1])
        with task_scope(store, tid):
            updated = TodoUpdateTool().execute(updates=[{"index": 2, "status": "completed"}], expected_plan_revision=version)
            assert not updated.is_error
            assert "2. [已完成] 修复" in store.prompt(tid)
            replacement = [{"subject": "复核", "description": "检查真实测试结果", "status": "pending"}]
            result = TodoWriteTool().execute(tasks=replacement, replan_reason="修复后进行最后复核", expected_plan_revision=version)
            assert not result.is_error
            assert f"当前计划版本：{version + 1}" in store.prompt(tid)
            assert f"expected_plan_revision 设为 {version + 1}" in store.prompt(tid)
    finally:
        store.close()


def test_natural_view_does_not_change_persistence_or_write_enforcement(tmp_path):
    path = tmp_path / "tasks.sqlite3"
    store = TaskStore(path)
    tid, _ = make_task(store)
    before = store.get(tid)
    store.prompt(tid)
    with task_scope(store, tid), pytest.raises(PermissionError, match="TASK_CONSTRAINT"):
        check_write(tmp_path / "tests" / "test_parser.py", tmp_path)
    store.close()
    reopened = TaskStore(path)
    try:
        assert reopened.get(tid) == before
        assert "2. [进行中] 修复" in reopened.prompt(tid)
        assert reopened.get(tid).constraints[0]["source"] == "SOURCE_PRIVATE"
    finally:
        reopened.close()


@pytest.mark.parametrize("outcome, phrase", [
    ("recovering", "避免重复产生副作用"),
    ("unfinished_steps", "仍有未完成步骤"),
    ("model_reported", "是否验证通过须以实际证据为准"),
])
def test_actionable_outcomes_are_explained_without_raw_codes(outcome, phrase):
    store = TaskStore()
    try:
        tid = store.create("task")
        store.update(tid, outcome=outcome)
        text = store.prompt(tid)
        assert phrase in text and outcome not in text
    finally:
        store.close()


def test_waiting_questions_and_failed_planning_are_not_lost():
    store = TaskStore()
    try:
        tid = store.create("部署当前程序，不要上传源代码")
        store.update(tid, status="running", planning_status="failed")
        assert "自动规划或约束提取失败" in store.prompt(tid)
        store.update(tid, status="waiting_user", clarification_questions=["使用哪个已有环境？"])
        assert "等待用户补充或确认" in store.prompt(tid)
        assert "使用哪个已有环境？" in store.prompt(tid)
    finally:
        store.close()


@pytest.mark.parametrize("kind", ["openai", "anthropic"])
def test_main_model_receives_natural_task_view_each_round(tmp_path, kind):
    from src.agent.loop import Engine
    from src.llm.provider import StreamEnd, ToolUseBlock
    from src.security.permission import PermissionChecker
    from test_fix_verify import CapturedSDK
    store = TaskStore()
    tid, request = make_task(store)
    provider = CapturedSDK(kind).provider()
    calls = []
    def stream(**kwargs):
        calls.append(kwargs)
        prompt = kwargs["system_prompt"]
        assert request in prompt and "必须遵守的约束" in prompt
        assert tid not in prompt and '"task_id"' not in prompt
        if len(calls) == 1:
            assert "3. [待处理] 测试" in prompt
            yield ToolUseBlock("update", "todo_update", {"updates": [{"index": 3, "status": "completed"}]})
            yield StreamEnd({"role": "assistant", "content": None})
        else:
            assert "3. [已完成] 测试" in prompt
            assert "已标记完成 2/3 项" in prompt
            yield StreamEnd({"role": "assistant", "content": "done"}, text="done")
    provider.send_message_stream = stream
    engine = Engine([TodoUpdateTool()], "", PermissionChecker(), provider,
                    workspace_dir=tmp_path, task_store=store, task_id=tid)
    try:
        list(engine.submit(request))
        assert len(calls) == 2
    finally:
        store.close()
