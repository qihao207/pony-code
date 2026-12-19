"""Budget boundaries, multilingual shortening and per-task recommendation order."""
import json
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from src.features import skills
from src.features.skill_catalog import build_skill_catalog, description_tokens
from src.features.task_state import TaskStore, task_scope
from src.llm.context_window import context_window_size
from src.tools.skill_tool import SkillTool


@pytest.fixture(autouse=True)
def registry(monkeypatch):
    monkeypatch.setattr(skills, "_registry", {})
    monkeypatch.delenv("PONY_CONTEXT_WINDOW", raising=False)


def catalog(descriptions, window, **kwargs):
    return build_skill_catalog([skills.Skill(f"s{i}", d) for i, d in enumerate(descriptions)], window, **kwargs)


def test_exact_boundary_and_full_description():
    result = catalog(["a" * 40, "b" * 60], 10_000)
    assert result["mode"] == "full"
    assert result["description_budget"] == result["final_description_tokens"] == 100


def test_proportional_allocation_and_suffix_counted():
    result = catalog(["a" * 100, "b" * 200, "c" * 300], 30_000)
    assert result["mode"] == "proportional"
    lines = result["text"].splitlines()[2:]
    assert [description_tokens(line.split(": ", 1)[1]) for line in lines] == [50, 100, 150]
    assert result["final_description_tokens"] == 300


@pytest.mark.parametrize("description", ["检查算法边界条件；不修改代码。" * 40, "🙂é中文 test. " * 60])
def test_multilingual_budget_and_valid_unicode(description):
    result = catalog([description, description], 30_000)
    assert result["mode"] == "proportional"
    assert result["final_description_tokens"] <= 300
    assert "�" not in result["text"]
    result["text"].encode("utf-8")


def test_tiny_budget_drops_all_descriptions_and_keeps_names():
    result = catalog(["a" * 100, "b" * 100], 1000)
    assert result["mode"] == "names_only"
    assert result["final_description_tokens"] == 0
    assert result["ordered_names"] == ["s0", "s1"]
    assert ": " not in result["text"]


@pytest.mark.parametrize("window", [0, 1, 99, 100, 1000, 10_000, 512_000])
def test_budget_invariant_for_large_registry(window):
    result = catalog([("检查. " * (i + 1)) for i in range(100)], window)
    assert result["final_description_tokens"] <= window // 100
    assert len(result["ordered_names"]) == 100


def test_short_complete_description_is_not_forced_to_twenty_tokens():
    result = catalog(["ok", "x" * 100], 8000)
    # Proportional quota cannot retain 'ok' in full: fallback, never exceed budget.
    assert result["mode"] == "names_only"
    assert catalog(["ok"], 200)["mode"] == "full"


def test_recommendations_order_loaded_marker_and_no_registry_mutation():
    items = [skills.Skill(n, "desc") for n in ["a", "b", "c", "d"]]
    items.append(skills.Skill("disabled", "hidden", disable_model_invocation=True))
    result = build_skill_catalog(items, 100_000, ["c", "missing", "a", "c", "disabled"], ["c"])
    assert result["ordered_names"] == ["c", "a", "b", "d"]
    assert "- /c [已加载]: desc" in result["text"]
    assert [s.name for s in items] == ["a", "b", "c", "d", "disabled"]
    assert "hidden" not in result["text"]


def test_persisted_recommendations_and_concurrent_task_isolation(tmp_path):
    path = tmp_path / "tasks.sqlite3"
    store = TaskStore(path)
    ids = [store.create("task") for _ in range(2)]
    for n in ["a", "b", "c"]:
        skills.register_skill(skills.Skill(n, "desc"))
    store.update(ids[0], recommended_skills=["c", "a"], skill_guidance=[{"name": "c", "body": "body"}])
    store.update(ids[1], recommended_skills=["b"])
    store.close()
    store = TaskStore(path)
    def render(tid):
        with task_scope(store, tid):
            report = {}
            text = skills.build_skills_prompt_section(report=report)
            return text, report
    with ThreadPoolExecutor(2) as pool:
        first, second = list(pool.map(render, ids))
    assert first[1]["ordered_names"] == ["c", "a", "b"]
    assert second[1]["ordered_names"] == ["b", "a", "c"]
    assert "[已加载]" in first[0] and "[已加载]" not in second[0]
    assert [s.name for s in skills.list_skills()] == ["a", "b", "c"]
    store.close()


def test_old_sqlite_records_without_recommendations_are_compatible():
    store = TaskStore()
    tid = store.create("old task")
    row = store._db.execute("SELECT data FROM tasks WHERE task_id=?", (tid,)).fetchone()
    data = json.loads(row[0]); del data["recommended_skills"]
    store._db.execute("UPDATE tasks SET data=? WHERE task_id=?", (json.dumps(data), tid))
    assert store.get(tid).recommended_skills == []
    store.close()


def test_engine_commits_recommendations_before_first_main_request(tmp_path):
    from src.agent.loop import Engine
    from src.security.permission import PermissionChecker
    from test_intent_agent import Provider, plan
    for name in ["a", "b", "c", "d"]:
        skills.register_skill(skills.Skill(name, "description", "BODY"))
    value = plan("test")
    value["recommended_skills"] = ["d", "b", "a"]
    engine = Engine([SkillTool()], "", PermissionChecker(), Provider([]), workspace_dir=tmp_path,
                    intent_planner=SimpleNamespace(plan=lambda *a, **k: value))
    def execute(_):
        report = {}
        skills.build_skills_prompt_section(report=report)
        assert report["ordered_names"] == ["d", "b", "a", "c"]
        yield ("text", "done")
    engine._submit = execute
    list(engine.submit("test"))
    assert engine._task_store.get(engine._last_task_id).recommended_skills == ["d", "b", "a"]


def test_system_catalog_uses_configured_window_without_duplicate_tool_descriptions(tmp_path, monkeypatch):
    from src.context import build_system_prompt
    monkeypatch.setenv("PONY_CONTEXT_WINDOW", "512000")
    skills.register_skill(skills.Skill("a", "UNIQUE_DESCRIPTION_SENTINEL"))
    report = {}
    prompt = build_system_prompt(workspace_dir=tmp_path, model="custom", skill_catalog_report=report)
    assert report["description_budget"] == 5120
    assert prompt.count("UNIQUE_DESCRIPTION_SENTINEL") == 1
    assert "UNIQUE_DESCRIPTION_SENTINEL" not in SkillTool().description
    assert context_window_size("custom") == 512000


@pytest.mark.parametrize("value", ["0", "-10", "oops"])
def test_bad_window_config_fails_explicitly(monkeypatch, value):
    monkeypatch.setenv("PONY_CONTEXT_WINDOW", value)
    with pytest.raises(ValueError, match="PONY_CONTEXT_WINDOW"):
        context_window_size("custom")


@pytest.mark.parametrize("kind", ["openai", "anthropic"])
def test_actual_main_request_catalog_order_and_budget(tmp_path, monkeypatch, kind):
    from src.agent.loop import Engine
    from src.features.intent_agent import IntentAgent
    from src.llm.provider import StreamEnd, ToolUseBlock
    from src.security.permission import PermissionChecker
    from test_fix_verify import CapturedSDK
    from test_intent_agent import plan
    monkeypatch.setenv("PONY_CONTEXT_WINDOW", "10000")
    for n in ["a", "b", "c", "d"]:
        skills.register_skill(skills.Skill(n, "DESC_SENTINEL " * 30, "BODY"))
    provider = CapturedSDK(kind).provider()
    requests = []
    def stream(**kwargs):
        requests.append(kwargs)
        schemas = kwargs["tools"]
        names = [s.get("function", s).get("name") for s in schemas]
        if names == ["submit_task_plan"]:
            value = plan("test")
            value["execution_mode"] = "direct"
            value["recommended_skills"] = ["d", "b", "a"]
            value["todos"] = []
            yield ToolUseBlock("p", "submit_task_plan", value)
            yield StreamEnd({"role": "assistant", "content": ""})
        else:
            prompt = kwargs["system_prompt"]
            listing = prompt.split("## Available Skills", 1)[1]
            assert listing.index("- /d") < listing.index("- /b") < listing.index("- /a") < listing.index("- /c")
            assert "[已加载]" in listing
            assert "DESC_SENTINEL" not in json.dumps(schemas)
            yield StreamEnd({"role": "assistant", "content": "done"}, text="done")
    provider.send_message_stream = stream
    engine = Engine([SkillTool()], "", PermissionChecker(), provider, workspace_dir=tmp_path,
                    intent_planner=IntentAgent())
    list(engine.submit("test"))
    assert len(requests) == 2
    # Parse the actual outgoing lines, not only the isolated helper's report.
    lines = requests[-1]["system_prompt"].split("## Available Skills", 1)[1].splitlines()
    descriptions = [line.split(": ", 1)[1] for line in lines if line.startswith("- /") and ": " in line]
    assert sum(map(description_tokens, descriptions)) <= 100
