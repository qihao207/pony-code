"""Unit tests for on-demand IntentAgent gating and ToolCircuitBreaker."""
from src.agent.loop import should_run_intent_planner
from src.agent.tool_executor import ToolCircuitBreaker


def test_intent_gating_skips_routine_coding():
    assert should_run_intent_planner("Implement affine_cipher.py according to INSTRUCTIONS.md") is False
    assert should_run_intent_planner("帮我修复 book_store.py 里的递归栈溢出") is False


def test_intent_gating_triggers_on_constraints_and_planning():
    assert should_run_intent_planner("修复 bug，但不要修改 tests/ 目录") is True
    assert should_run_intent_planner("只解释这段代码，禁止修改文件") is True
    assert should_run_intent_planner("Fix the bug, do not modify schema.sql") is True
    assert should_run_intent_planner("请先制定计划再动手") is True
    assert should_run_intent_planner("继续刚才的修复") is True
    assert should_run_intent_planner("routine task", has_inherited_constraints=True) is True
    assert should_run_intent_planner("routine task", preplanned={"goal": "x"}) is True


def test_circuit_breaker_limits_web_and_dir_explore():
    cb = ToolCircuitBreaker(enabled=True)
    assert cb.check("web_search") is None
    assert cb.check("web_search") is None
    msg = cb.check("web_search")
    assert msg is not None and "熔断" in msg

    for i in range(4):
        assert cb.check("glob" if i % 2 == 0 else "list_files") is None
    assert cb.check("glob") is not None

    # Core file tools are never tripped
    for _ in range(20):
        assert cb.check("read_file") is None
        assert cb.check("write_file") is None
        assert cb.check("edit_file") is None


def test_circuit_breaker_escalates_failures():
    cb = ToolCircuitBreaker(enabled=True)
    # Single SANDBOX_UNAVAILABLE immediately trips tool
    cb.record_result("run_shell", is_error=True, error_code="SANDBOX_UNAVAILABLE")
    assert cb.check("run_shell") is not None

    # Single PERMISSION_DENIED immediately trips web_fetch
    cb.record_result("web_fetch", is_error=True, error_code="PERMISSION_DENIED")
    assert cb.check("web_fetch") is not None

    # 3 consecutive PROCESS_EXIT trips run_shell, edit resets counter
    cb2 = ToolCircuitBreaker(enabled=True)
    cb2.record_result("run_shell", is_error=True, error_code="PROCESS_EXIT")
    cb2.record_result("run_shell", is_error=True, error_code="PROCESS_EXIT")
    cb2.record_result("write_file", is_error=False)  # resets consecutive shell fails
    cb2.record_result("run_shell", is_error=True, error_code="PROCESS_EXIT")
    assert cb2.check("run_shell") is None
    cb2.record_result("run_shell", is_error=True, error_code="PROCESS_EXIT")
    cb2.record_result("run_shell", is_error=True, error_code="PROCESS_EXIT")
    assert cb2.check("run_shell") is not None


def test_circuit_breaker_can_be_disabled():
    cb = ToolCircuitBreaker(enabled=False)
    for _ in range(10):
        assert cb.check("web_search") is None


def test_looks_like_write_request():
    from src.agent.loop import _looks_like_write_request
    assert _looks_like_write_request("Implement food_chain.py according to spec") is True
    assert _looks_like_write_request("帮我修复 dot_dsl.py 的异常") is True
    assert _looks_like_write_request("只解释这段代码，不要修改") is False
    assert _looks_like_write_request("only explain how this works") is False


def test_batch_edit_file_atomic_success_and_rollback(tmp_path):
    from src.security.edit_lease import edit_scope, EDIT_LEASES
    from src.tools.file_tools import FileEditTool, ReadFile

    p = tmp_path / "demo.py"
    p.write_text("a = 1\nb = 2\nc = 3\n", encoding="utf-8")
    owner = object()
    with edit_scope(owner):
        try:
            # Full ReadFile automatically registers edit lease
            assert not ReadFile(tmp_path).execute(path="demo.py").is_error
            tool = FileEditTool(tmp_path)
            # Atomic rollback when second edit misses
            bad = tool.execute(
                path="demo.py",
                edits=[
                    {"old_string": "a = 1", "new_string": "a = 10"},
                    {"old_string": "MISSING", "new_string": "x"},
                ],
            )
            assert bad.is_error
            assert p.read_text(encoding="utf-8") == "a = 1\nb = 2\nc = 3\n"
            # Atomic success across multiple locations in one call
            ok = tool.execute(
                path="demo.py",
                edits=[
                    {"old_string": "a = 1", "new_string": "a = 10"},
                    {"old_string": "c = 3", "new_string": "c = 30"},
                ],
            )
            assert not ok.is_error
            assert p.read_text(encoding="utf-8") == "a = 10\nb = 2\nc = 30\n"
        finally:
            EDIT_LEASES.release_owner(owner)


def test_search_files_accepts_single_file_and_rejects_missing(tmp_path):
    from src.tools.file_tools import SearchFiles

    sub = tmp_path / "pkg"
    sub.mkdir()
    target = sub / "mod.py"
    target.write_text("def foo():\n    return 1\n\ndef reset():\n    return 2\n", encoding="utf-8")

    sf = SearchFiles(tmp_path)
    res_file = sf.execute(query="reset", path="pkg/mod.py")
    assert not res_file.is_error
    assert "pkg/mod.py:4: def reset():" in res_file.content or "pkg\\mod.py:4: def reset():" in res_file.content

    res_dir = sf.execute(query="reset", path="pkg")
    assert not res_dir.is_error
    assert "def reset():" in res_dir.content

    res_missing = sf.execute(query="reset", path="pkg/nonexistent.py")
    assert res_missing.is_error
    assert "not found" in res_missing.content.lower()


def test_messages_to_text_preserves_tool_evidence_beyond_200_chars():
    from src.context import _messages_to_text

    # Medium tool result (e.g., 1200 chars with key fact buried after char 500) must be kept intact
    medium = ("x" * 500) + "HARD_CAP=$15000" + ("y" * 500)
    out = _messages_to_text([{"role": "tool", "_tool_name": "read_file", "content": medium}])
    assert "[result:read_file]" in out
    assert "HARD_CAP=$15000" in out

    # Oversized tool result (>4000 chars) keeps both head and tail
    huge = "HEAD_MARKER " + ("a" * 5000) + " TAIL_MARKER"
    out_huge = _messages_to_text([{"role": "tool", "_tool_name": "run_shell", "content": huge}])
    assert "HEAD_MARKER" in out_huge
    assert "TAIL_MARKER" in out_huge
    assert "omitted" in out_huge


def test_plan_intent_tool_updates_task_store_and_quote_normalization():
    from types import SimpleNamespace
    from src.features.constraints import validate_task_spec
    from src.features.task_state import TaskStore, task_scope
    from src.tools.intent_tool import PlanIntentTool

    # Curly vs straight quote normalization
    spec = validate_task_spec(
        '{"goal":"解释README","goal_quotes":["\'禁止修改数据库\'"],"constraints":[]}',
        "只解释 README 里的‘禁止修改数据库’是什么意思",
    )
    assert spec["goal"] == "解释README"

    class FakePlanner:
        def plan(self, provider, request, context, source="user", trace=None):
            assert context.get("invoked_by_main_agent") is True
            return {
                "execution_mode": "tracked",
                "intents": ["code_change", "test"],
                "goal": "重构客户端并补测",
                "goal_quotes": [request],
                "constraints": [],
                "todos": [
                    {"subject": "重构 client.py", "description": "迁移为异步", "status": "pending"},
                    {"subject": "补充单测", "description": "验证重试逻辑", "status": "pending"},
                ],
                "recommended_skills": [],
                "needs_clarification": False,
                "clarification_questions": [],
            }

    fake_engine = SimpleNamespace(_provider=object(), _intent_planner=FakePlanner(), _trace=None)
    tool = PlanIntentTool(parent_engine=fake_engine)
    store = TaskStore(":memory:")
    tid = store.create("重构客户端并补测")
    with task_scope(store, tid):
        res = tool.execute(reason="跨模块改造")
        assert not res.is_error
        # Second call on an already-planned task must be rejected by the guard
        dup = tool.execute(reason="重复规划")
        assert dup.is_error and dup.error_code == "ALREADY_PLANNED"
    st = store.get(tid)
    assert st.execution_mode == "tracked"
    assert len(st.steps) == 2
    assert st.planning_status == "planned"



