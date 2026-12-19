"""Program-enforced skill deduplication, including concurrent and resumed tasks."""
from concurrent.futures import ThreadPoolExecutor
import threading
import pytest
from src.features import skills
from src.features.task_state import TaskStore, task_scope
from src.tools.skill_tool import SkillTool


@pytest.fixture(autouse=True)
def registry(monkeypatch):
    monkeypatch.setattr(skills,"_registry",{})
    skills.register_skill(skills.Skill("review","review","SKILL_BODY"))


def test_preloaded_skill_does_not_read_body_again(monkeypatch):
    store=TaskStore();tid=store.create("review")
    store.update(tid,skill_guidance=skills.load_planned_skills(["review"]))
    monkeypatch.setattr(skills.get_skill("review"),"get_prompt",lambda *a: pytest.fail("reloaded body"))
    with task_scope(store,tid):
        result=SkillTool().execute(name="review")
    assert not result.is_error and "SKILL_ALREADY_LOADED" in result.content
    assert "SKILL_BODY" not in result.content


def test_first_load_duplicate_and_distinct_arguments():
    store=TaskStore();tid=store.create("review")
    with task_scope(store,tid):
        first=SkillTool().execute(name="review",args="a.py")
        duplicate=SkillTool().execute(name="review",args="a.py")
        other=SkillTool().execute(name="review",args="b.py")
    assert "SKILL_ALREADY_LOADED" not in first.content+other.content
    assert "SKILL_ALREADY_LOADED" in duplicate.content
    assert "SKILL_BODY" not in first.content
    assert len(store.get(tid).skill_guidance)==2
    messages=skills.with_task_skill_guidance([{"role":"user","content":"review"}],store.get(tid).skill_guidance)
    assert "SKILL_BODY" in messages[0]["content"]


def test_same_tool_instance_isolates_tasks():
    store=TaskStore();tool=SkillTool()
    for _ in range(2):
        tid=store.create("review")
        with task_scope(store,tid):
            assert "SKILL_ALREADY_LOADED" not in tool.execute(name="review").content


def test_failed_load_can_retry(monkeypatch):
    store=TaskStore();tid=store.create("review");skill=skills.get_skill("review")
    monkeypatch.setattr(skill,"get_prompt",lambda *a: "")
    with task_scope(store,tid):
        assert SkillTool().execute(name="review").is_error
        assert store.get(tid).skill_guidance==[]
        monkeypatch.setattr(skill,"get_prompt",lambda *a: "recovered")
        assert not SkillTool().execute(name="review").is_error


def test_concurrent_instances_load_only_once(tmp_path,monkeypatch):
    path=tmp_path/"tasks.sqlite3"
    stores=[TaskStore(path),TaskStore(path)]
    tid=stores[0].create("review");barrier=threading.Barrier(2);loads=[]
    def load(*args):loads.append(1);return "body"
    monkeypatch.setattr(skills.get_skill("review"),"get_prompt",load)
    def worker(store):
        with task_scope(store,tid):
            barrier.wait(timeout=5)
            return SkillTool().execute(name="review")
    try:
        with ThreadPoolExecutor(2) as pool:
            results=list(pool.map(worker,stores))
        assert len(loads)==1
        assert sum("SKILL_ALREADY_LOADED" in r.content for r in results)==1
        assert len(stores[0].get(tid).skill_guidance)==1
    finally:
        for store in stores:store.close()


def test_persisted_marker_survives_reopening(tmp_path):
    path=tmp_path/"tasks.sqlite3";store=TaskStore(path);tid=store.create("review")
    with task_scope(store,tid):SkillTool().execute(name="review")
    store.close();store=TaskStore(path)
    try:
        with task_scope(store,tid):
            assert "SKILL_ALREADY_LOADED" in SkillTool().execute(name="review").content
    finally:store.close()


def test_actual_slash_command_registers_trusted_loaded_marker(tmp_path):
    from src.agent.loop import Engine
    from src.security.permission import PermissionChecker
    from src.commands import handle_skill_command
    from test_fix_verify import CapturedSDK
    engine=Engine([SkillTool()],"",PermissionChecker(),CapturedSDK("openai").provider(),workspace_dir=tmp_path)
    def execute(request):
        state=engine._task_store.get(engine._last_task_id)
        assert state.skill_guidance[0]["inline"]
        assert "SKILL_ALREADY_LOADED" in SkillTool().execute(name="review",args="a.py").content
        history=[{"role":"user","content":request}]
        assert skills.with_task_skill_guidance(history,state.skill_guidance)==history
        assert "SKILL_BODY" in skills.with_task_skill_guidance([],state.skill_guidance)[0]["content"]
        yield ("text","done")
    engine._submit=execute
    handle_skill_command("review","a.py",engine)


def test_terminal_task_cannot_load():
    store=TaskStore();tid=store.create("review");store.update(tid,status="cancelled")
    with task_scope(store,tid):
        assert SkillTool().execute(name="review").error_code=="SKILL_LOAD_FAILED"
    assert store.get(tid).skill_guidance==[]
