"""Intent planning and Todo tools share one authoritative plan."""
from concurrent.futures import ThreadPoolExecutor
import pytest
from src.features.task_state import TaskStore, task_scope
from src.tools.todo_tools import TodoWriteTool, TodoUpdateTool


def steps():
    return [{"subject":n,"description":n,"status":"pending"} for n in ("edit","test")]


def setup():
    store=TaskStore();tid=store.create("task")
    store.update(tid,execution_mode="tracked",steps=steps(),plan_committed=True)
    return store,tid


def test_initial_plan_updates_without_recreation():
    store,tid=setup();revision=store.get(tid).plan_revision
    with task_scope(store,tid):
        result=TodoUpdateTool().execute(updates=[{"index":1,"status":"in_progress"}])
    assert not result.is_error
    assert store.get(tid).steps[0]["status"]=="in_progress"
    assert store.get(tid).plan_revision==revision


def test_replacing_existing_plan_requires_reason_and_revision():
    store,tid=setup();replacement=steps()[:1]
    with task_scope(store,tid):
        assert TodoWriteTool().execute(tasks=replacement).is_error
        assert TodoWriteTool().execute(tasks=replacement,replan_reason="scope changed").is_error
        revision=store.get(tid).plan_revision
        assert TodoWriteTool().execute(tasks=replacement,replan_reason="scope changed",expected_plan_revision=revision+1).is_error
        assert store.get(tid).steps==steps()
        assert not TodoWriteTool().execute(tasks=replacement,replan_reason="scope changed",expected_plan_revision=revision).is_error
    assert store.get(tid).plan_revision==revision+1


def test_identical_write_is_noop():
    store,tid=setup();before=store.get(tid).revision
    with task_scope(store,tid):assert not TodoWriteTool().execute(tasks=steps()).is_error
    assert store.get(tid).revision==before


def test_invalid_update_batch_is_atomic():
    store,tid=setup()
    with task_scope(store,tid):
        result=TodoUpdateTool().execute(updates=[{"index":1,"status":"completed"},{"index":99,"status":"completed"}])
    assert result.is_error and store.get(tid).steps==steps()


def test_concurrent_status_updates_are_not_lost():
    store,tid=setup()
    def worker(index):
        with task_scope(store,tid):
            return TodoUpdateTool().execute(updates=[{"index":index,"status":"completed"}])
    with ThreadPoolExecutor(2) as pool:
        assert all(not r.is_error for r in pool.map(worker,[1,2]))
    assert all(s["status"]=="completed" for s in store.get(tid).steps)


def test_stale_index_after_replan_is_rejected():
    store,tid=setup();revision=store.get(tid).plan_revision
    with task_scope(store,tid):
        TodoWriteTool().execute(tasks=list(reversed(steps())),replan_reason="dependency changed",expected_plan_revision=revision)
        result=TodoUpdateTool().execute(updates=[{"index":1,"status":"completed"}],expected_plan_revision=revision)
    assert result.is_error and all(s["status"]=="pending" for s in store.get(tid).steps)


def test_direct_tools_leave_steps_empty():
    store=TaskStore();tid=store.create("simple");store.update(tid,execution_mode="direct")
    with task_scope(store,tid):
        TodoWriteTool().execute(tasks=steps())
        TodoUpdateTool().execute(updates=[{"index":1,"status":"completed"}])
    assert store.get(tid).steps==[]


@pytest.mark.parametrize("mode",["existing","empty","completed","updated","failed_update"])
def test_engine_reminders_match_plan_and_successful_updates(tmp_path,mode):
    from src.agent.loop import Engine
    from src.llm.provider import StreamEnd, ToolUseBlock
    from src.security.permission import PermissionChecker
    from src.tools.file_tools import WriteFile
    from src.tools.base import ToolResult
    from test_fix_verify import CapturedSDK, tool_pair
    provider=CapturedSDK("openai").provider();calls=[]
    class Probe(WriteFile):
        @property
        def name(self):return "probe"
        @property
        def input_schema(self):return {"type":"object","properties":{"i":{"type":"integer"}},"required":["i"]}
        def execute(self,**args):return ToolResult(str(args["i"]))
    engine=Engine([Probe(tmp_path),TodoWriteTool(),TodoUpdateTool()],"",PermissionChecker(auto_approve=True),provider,workspace_dir=tmp_path)
    def stream(**kwargs):
        calls.append(kwargs)
        i=len(calls)
        if i==1:
            initial=steps() if mode!="empty" else []
            if mode=="completed":
                for step in initial:step["status"]="completed"
            engine._task_store.update(engine._last_task_id,execution_mode="tracked",steps=initial,plan_committed=True)
        if i<=13:
            name="todo_update" if mode=="updated" or (mode=="failed_update" and i%2) else "probe"
            args={"updates":[{"index":99 if mode=="failed_update" else 1,"status":"in_progress"}]} if name=="todo_update" else {"i":i}
            yield ToolUseBlock(str(i),name,args)
            yield StreamEnd(tool_pair(provider,str(i),name,"")[0])
        else:yield StreamEnd({"role":"assistant","content":"done"},text="done")
    provider.send_message_stream=stream
    list(engine.submit("task"))
    text=str(calls[12]["messages"])
    if mode in {"existing","failed_update"}:
        assert "请按实际证据用todo_update更新现有步骤" in text
        assert "当前没有规划步骤" not in text
    elif mode=="empty":assert "当前没有规划步骤" in text
    else:
        assert "请按实际证据用todo_update更新现有步骤" not in text
        assert "当前没有规划步骤" not in text
