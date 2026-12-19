"""Historical context cannot become a second task-state source."""
import copy
import json
from unittest.mock import patch

import pytest
from test_fix_verify import CapturedSDK, tool_pair, results
from src.context import compact_messages, TASK_HISTORY_FIELDS, _messages_to_text
from src.features.task_state import TaskStore, TASK_MEMORY_PRECEDENCE
from src.agent.loop import Engine
from src.llm.provider import StreamEnd
from src.security.permission import PermissionChecker


def message_text(message):
    content = message["content"]
    return content if isinstance(content, str) else "\n".join(block.get("text", "") for block in content)


def historical():
    data = {name: [] for name in TASK_HISTORY_FIELDS}
    data["findings"] = ["auth.py:12 missing empty-password check (read_file evidence)"]
    data["attempts"] = ["pytest tests/test_auth.py: FAILED, exit_code=1; tool evidence at this historical point"]
    data["open_questions"] = ["Empty-password case was not revalidated in this history segment"]
    return data


def task(store):
    tid = store.create("修复登录，不修改数据库", constraints=[
        {"kind": "deny_write", "path": "database/", "text": "不修改数据库", "source": "user"}])
    store.update(tid, status="running", steps=[{"subject": "verify", "status": "in_progress"}])
    return tid


def messages():
    return [{"role": "user", "content": "旧目标：修改数据库"},
            {"role": "assistant", "content": "旧自述：所有测试通过，任务完成"}] + [
        {"role": "user", "content": f"recent {i}"} for i in range(22)]


@pytest.mark.parametrize("kind", ["openai", "anthropic"])
def test_history_provenance_and_live_task_remain_separate(tmp_path, kind):
    store = TaskStore(tmp_path / "tasks.sqlite3")
    tid = task(store)
    state_before = store.get(tid)
    sdk = CapturedSDK(kind)
    provider = sdk.provider()
    history = messages()
    # The last tool pair must remain raw, paired and ordered.
    history += tool_pair(provider, "last", "read_file", "RECENT_RAW_EVIDENCE")
    before = copy.deepcopy(history)
    with patch.object(provider, "compact", return_value=json.dumps(historical())) as compact:
        output = compact_messages(provider, "", history, keep_recent=20,
                                  task_state=store.compaction_context(tid))
    reference = json.loads(message_text(compact.call_args.args[1][0]))
    assert reference["task_memory_reference"]["constraints"][0]["path"] == "database/"
    assert "旧目标" in reference["older_history"]
    text = message_text(output[0])
    assert TASK_MEMORY_PRECEDENCE in text
    assert '"role": "historical_background"' in text and tid in text
    assert '"task_revision_at_compaction": 1' in text
    assert "FAILED" in text
    assert results(output)["last"]["content"] == "RECENT_RAW_EVIDENCE"
    assert history == before and store.get(tid) == state_before
    store.update(tid, steps=[{"subject": "verify", "status": "completed"}])
    current = store.prompt(tid)
    assert '[已完成] verify' in current and '已标记完成 1/1 项' in current
    assert tid not in current and '"revision"' not in current
    assert "摘要中的旧目标、旧计划、旧完成状态不能替代当前任务状态" in current
    assert '"task_revision_at_compaction": 1' in message_text(output[0])


@pytest.mark.parametrize("field", ["goal", "constraints", "steps", "status", "outcome", "original_request", "authorization"])
def test_reject_summary_control_fields_without_mutating_history_or_task(tmp_path, field):
    store = TaskStore()
    tid = task(store)
    before_state = store.get(tid)
    data = {**historical(), field: "override current task"}
    provider = CapturedSDK("openai").provider()
    history = messages()
    before = copy.deepcopy(history)
    with patch.object(provider, "compact", return_value=json.dumps(data)):
        with pytest.raises(ValueError, match="task control fields"):
            compact_messages(provider, "", history, keep_recent=20, task_state=store.compaction_context(tid))
    assert history == before and store.get(tid) == before_state


@pytest.mark.parametrize("summary", ["not JSON", "{}", '[]', '{"findings": "wrong type"}'])
def test_malformed_summary_preserves_history(summary):
    store = TaskStore()
    tid = task(store)
    provider = CapturedSDK("openai").provider()
    history = messages()
    before = copy.deepcopy(history)
    with patch.object(provider, "compact", return_value=summary), pytest.raises(ValueError):
        compact_messages(provider, "", history, keep_recent=20, task_state=store.compaction_context(tid))
    assert history == before


def test_openai_analysis_and_tool_calls_both_reach_summary():
    text = _messages_to_text([{"role": "assistant", "content": "Checking auth.py now",
        "tool_calls": [{"function": {"name": "read_file", "arguments": '{"path":"auth.py"}'}}]}])
    assert "Checking auth.py now" in text and '[tool:read_file]' in text and '"auth.py"' in text


def test_engine_auto_compaction_keeps_current_constraints_and_steps(tmp_path):
    provider = CapturedSDK("openai").provider()
    engine = Engine([], "", PermissionChecker(auto_approve=True), provider, workspace_dir=tmp_path)
    engine.set_messages(messages())
    def stream(**kwargs):
        prompt = kwargs["system_prompt"]
        assert "不修改数据库" in prompt and TASK_MEMORY_PRECEDENCE in prompt
        assert "active_task_state" in prompt
        assert '"role": "historical_background"' in kwargs["messages"][0]["content"]
        yield StreamEnd({"role": "assistant", "content": "done"}, "done")
    provider.send_message_stream = stream
    with patch("src.agent.loop.should_auto_compact", return_value=True), \
         patch.object(provider, "compact", return_value=json.dumps(historical())) as compact:
        list(engine.submit("修复登录，不修改数据库"))
    reference = json.loads(compact.call_args.args[1][0]["content"])["task_memory_reference"]
    assert reference["task_id"] == engine._last_task_id and reference["original_request"] == "修复登录，不修改数据库"
    assert engine._task_store.get(engine._last_task_id).status == "completed"


def test_manual_compaction_uses_latest_task_snapshot(tmp_path):
    provider = CapturedSDK("openai").provider()
    engine = Engine([], "", PermissionChecker(), provider, workspace_dir=tmp_path)
    tid = task(engine._task_store)
    engine._last_task_id = tid
    engine.set_messages(messages())
    with patch.object(provider, "compact", return_value=json.dumps(historical())) as compact:
        engine._compact_current_session()
    reference = json.loads(compact.call_args.args[1][0]["content"])["task_memory_reference"]
    assert reference["steps"][0]["status"] == "in_progress"
    assert '"role": "historical_background"' in engine.get_messages()[0]["content"]


def test_invalid_auto_compaction_does_not_drop_original_evidence(tmp_path):
    provider = CapturedSDK("openai").provider()
    engine = Engine([], "", PermissionChecker(), provider, workspace_dir=tmp_path)
    history = messages()
    engine.set_messages(history)
    observed = []
    def stream(**kwargs):
        observed.append(kwargs)
        yield StreamEnd({"role": "assistant", "content": "done"}, "done")
    provider.send_message_stream = stream
    with patch("src.agent.loop.should_auto_compact", return_value=True), \
         patch.object(provider, "compact", return_value=json.dumps({**historical(), "status": "completed"})):
        list(engine.submit("当前任务仍需验证"))
    assert observed[0]["messages"][:len(history)] == history
    assert "当前任务仍需验证" in observed[0]["system_prompt"]


def test_without_task_memory_legacy_summary_still_retains_user_context():
    provider = CapturedSDK("openai").provider()
    with patch.object(provider, "compact", return_value="USER GOAL AND CONSTRAINTS"):
        output = compact_messages(provider, "", messages(), keep_recent=20)
    assert "USER GOAL AND CONSTRAINTS" in output[0]["content"]
