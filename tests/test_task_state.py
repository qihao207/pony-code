import threading
import pytest
from pathlib import Path
from src.features.task_state import TaskStore, task_scope, waiting_for_user
from src.features.todo import TodoManager
from src.agent.loop import Engine
from src.tools.file_tools import WriteFile
from src.security.permission import PermissionChecker
from src.agent.cancellation import TaskCancelled


def test_persistence_revision_and_terminal_guard(tmp_path):
    path=tmp_path/"tasks.sqlite3"
    store=TaskStore(path)
    tid=store.create("task")
    store.update(tid,status="running",expected_revision=0)
    with pytest.raises(ValueError): store.update(tid,steps=[],expected_revision=0)
    store.update(tid,status="timed_out")
    assert not store.update(tid,status="completed")
    store.close()
    reopened=TaskStore(path)
    assert reopened.get(tid).status=="timed_out"
    assert [e.get("status") for e in reopened.events(tid)]==["pending","running","timed_out"]


def test_concurrent_updates_do_not_lose_evidence():
    store=TaskStore(); tid=store.create("test"); store.update(tid,status="running")
    threads=[threading.Thread(target=store.update,args=(tid,),kwargs={"evidence":{"n":i}}) for i in range(20)]
    for t in threads:t.start()
    for t in threads:t.join()
    assert len(store.get(tid).evidence)==20
    assert store.get(tid).revision==21


def test_inheritance_todo_isolation_and_write_constraint(tmp_path):
    store=TaskStore(); parent=store.create("禁止修改 `tests/`；修复实现",constraints=[{"kind":"deny_write","path":"tests/","source":"user"}])
    child=store.create("run tests",parent=store.get(parent))
    store.update(child,status="running")
    with task_scope(store,child):
        TodoManager.set_tasks([{"subject":"verify","status":"pending"}])
        with waiting_for_user(): assert store.get(child).status=="waiting_user"
        assert store.get(child).status=="running"
        (tmp_path/"tests").mkdir()
        result=WriteFile(tmp_path).execute(path="tests/a.py",content="bad")
        assert result.is_error and "TASK_CONSTRAINT" in result.content
        assert not (tmp_path/"tests/a.py").exists()
        assert TodoManager.get_tasks()[0]["subject"]=="verify"
    assert store.get(parent).steps==[]
    assert "tests/" in store.prompt(child)


@pytest.mark.parametrize("mode,expected",[("ok","completed"),("error","failed"),("cancel","cancelled")])
def test_engine_lifecycle(mode,expected,tmp_path):
    engine=Engine([],"",PermissionChecker(),object(),workspace_dir=tmp_path)
    def submit(_):
        yield ("text","start")
        if mode=="error": yield ("error","failed")
        if mode=="cancel": raise TaskCancelled()
    engine._submit=submit
    if mode=="cancel":
        with pytest.raises(TaskCancelled): list(engine.submit("task"))
    else: list(engine.submit("task"))
    state=engine._task_store.get(engine._last_task_id)
    assert state.status==expected


def test_generator_close_cancels_task(tmp_path):
    engine=Engine([],"",PermissionChecker(),object(),workspace_dir=tmp_path)
    def produce(_):
        yield ("text","first")
        yield ("text","second")
    engine._submit=produce
    stream=engine.submit("task"); next(stream);stream.close()
    assert engine._task_store.get(engine._last_task_id).status=="cancelled"


@pytest.mark.parametrize("finish",["completed","failed","timed_out","cancelled"])
def test_background_state_uses_same_store(tmp_path,finish):
    import time
    from types import SimpleNamespace
    from unittest.mock import patch
    from src.tools import agent_tool as module
    store=TaskStore(tmp_path/"tasks.sqlite3")
    parent=store.create("禁止修改 `tests/`",constraints=[{"kind":"deny_write","path":"tests/","source":"user"}])
    store.update(parent,status="running")
    release=threading.Event()
    entered=threading.Event()
    def work(**kwargs):
        entered.set()
        if finish=="failed": raise SystemExit("worker crash")
        if finish in {"timed_out","cancelled"}: release.wait(2)
        return "done"
    engine=SimpleNamespace(_task_store=store,_trace=None,_cost_tracker=None)
    with patch.object(module,"_run_agent",side_effect=work):
        try:
            with task_scope(store,parent):
                tid=module._start_background_agent("child","test",engine,None,tmp_path,
                    timeout_s=0.05 if finish=="timed_out" else 2)
            assert entered.wait(1)
            if finish=="cancelled":module._get_background_task(tid).cancellation.cancel()
            deadline=time.monotonic()+1
            while store.get(tid).status=="running" and time.monotonic()<deadline:time.sleep(.01)
            assert store.get(tid).status==finish
            assert store.get(tid).parent_id==parent
            assert any(c.get("kind")=="deny_write" for c in store.get(tid).constraints)
        finally: release.set()
    assert not store.update(tid,status="completed")


def test_compaction_does_not_remove_task_constraints(monkeypatch,tmp_path):
    from src.agent import loop
    from src.llm.provider import StreamEnd
    class Provider:
        def send_message_stream(self,**kwargs):
            assert "禁止修改 `tests/`" in kwargs["system_prompt"]
            assert "active_task_state" in kwargs["system_prompt"]
            assert kwargs["messages"]==[{"role":"user","content":"compressed summary without constraints"}]
            yield StreamEnd(assistant_message={"role":"assistant","content":"done"},text="done")
    monkeypatch.setattr(loop,"should_auto_compact",lambda *a,**k:True)
    monkeypatch.setattr(loop,"compact_messages",lambda **k:[{"role":"user","content":"compressed summary without constraints"}])
    engine=Engine([],"",PermissionChecker(),Provider(),workspace_dir=tmp_path)
    list(engine.submit("禁止修改 `tests/`"))
    assert engine._task_store.get(engine._last_task_id).status=="completed"


def test_trace_correlates_task_and_query_command(tmp_path,capsys):
    import json
    from src.session.trace import TraceLogger
    from src.commands import handle_command
    from src.tools.registry import ToolRegistry
    store=TaskStore();tid=store.create("goal");store.update(tid,status="running")
    trace=TraceLogger(tmp_path/"trace.jsonl")
    with task_scope(store,tid):trace.user_input("hello")
    trace._materialize();trace.close()
    assert json.loads((tmp_path/"trace.jsonl").read_text().splitlines()[-1])["task_id"]==tid
    from types import SimpleNamespace
    engine=SimpleNamespace(_task_store=store,_last_task_id=tid,_trace=None)
    assert handle_command("task","",engine,ToolRegistry(),PermissionChecker(),tmp_path,str(tmp_path))
    assert tid in capsys.readouterr().out


@pytest.mark.parametrize("goal",["thiree.py这个脚本是干什么的", "修复登录问题", "这个函数为什么不能修改？"])
def test_goal_is_not_a_constraint(goal):
    store=TaskStore()
    state=store.get(store.create(goal))
    assert state.goal==goal
    assert state.constraints==[]
    assert goal in store.prompt(state.task_id)


def test_only_explicit_restrictions_and_inherited_rules_are_constraints():
    store=TaskStore()
    parent=store.get(store.create("分析脚本，只解释，不修改文件；禁止修改 `tests/`",constraints=[{"kind":"semantic","text":"只解释"},{"kind":"semantic","text":"不修改文件"},{"kind":"deny_write","path":"tests/"}]))
    assert {c["kind"] for c in parent.constraints}=={"semantic","deny_write"}
    assert [c["text"] for c in parent.constraints if c["kind"]=="semantic"]==["只解释","不修改文件"]
    child=store.get(store.create("检查实现",parent=parent))
    assert child.goal=="检查实现"
    assert child.constraints==parent.constraints
    child.constraints.clear()
    assert store.get(parent.task_id).constraints


def test_explicit_constraints_survive_sqlite_reload(tmp_path):
    db=tmp_path/"tasks.sqlite3"
    store=TaskStore(db)
    tid=store.create("解释脚本，不修改文件",constraints=[{"kind":"semantic","text":"不修改文件","source":"user"}])
    store.close()
    reopened=TaskStore(db)
    assert reopened.get(tid).constraints==[{"kind":"semantic","text":"不修改文件","source":"user"}]
