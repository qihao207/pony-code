"""Actual SQLite coordination and hard-exit recovery, without an API."""
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from unittest.mock import patch

import pytest
from test_fix_verify import CapturedSDK
from src.features.task_state import TaskStore, task_scope
from src.features.task_recovery import RecoveryError, attempt_scope
from src.agent.loop import Engine
from src.agent.tool_executor import StreamingToolExecutor
from src.security.permission import PermissionChecker
from src.llm.provider import StreamEnd, TextDelta, ToolUseBlock
from src.tools.base import Tool, ToolResult, ExecutionContent


class Clock:
    now = 1000
    def __call__(self): return self.now


@pytest.fixture
def owners(tmp_path):
    clock = Clock()
    a = TaskStore(tmp_path / "tasks.sqlite3")
    b = TaskStore(tmp_path / "tasks.sqlite3")
    ra = a.enable_recovery(tmp_path, clock=clock, heartbeat=False)
    rb = b.enable_recovery(tmp_path, clock=clock, heartbeat=False)
    yield a, b, ra, rb, clock
    a.close(); b.close()


def start(store, manager, parent=None):
    tid = store.create("修复代码，不修改database/", parent=parent,
                       constraints=[{"kind":"deny_write","path":"database/"}])
    manager.begin(tid)
    store.update(tid,status="running",steps=[{"subject":"verify","status":"in_progress"}])
    manager.checkpoint(tid,[{"role":"user","content":"original context"}],"openai")
    return tid


def test_live_owner_not_stolen_and_expired_task_can_resume(owners):
    a,b,ra,rb,clock=owners
    tid=start(a,ra)
    assert rb.scan()==[]
    with pytest.raises(RecoveryError): rb.resume(tid,"openai")
    old=a.get(tid).attempt_id
    clock.now+=61
    rb.renew()
    assert tid in rb.scan()
    payload=rb.resume(tid,"openai")
    assert b.get(tid).status=="running" and b.get(tid).attempt_id!=old
    assert payload["messages"][0]["content"]=="original context"
    assert b.get(tid).constraints==[{"kind":"deny_write","path":"database/"}]
    with pytest.raises(RecoveryError):
        a.update(tid,steps=[],expected_attempt=old)


def test_two_instances_compete_only_one_claim_wins(owners):
    a,b,ra,rb,clock=owners
    tid=start(a,ra)
    clock.now+=61
    rb.renew();rb.scan()
    c=TaskStore(b._db.execute("PRAGMA database_list").fetchone()[2])
    rc=c.enable_recovery(rb.workspace,clock=clock,heartbeat=False)
    barrier=threading.Barrier(2)
    wins=[];losses=[]
    def claim(manager):
        barrier.wait(2)
        try: wins.append(manager.resume(tid,"openai"))
        except RecoveryError as exc: losses.append(str(exc))
    threads=[threading.Thread(target=claim,args=(m,)) for m in [rb,rc]]
    try:
        for t in threads:t.start()
        for t in threads:t.join(3);assert not t.is_alive()
        assert len(wins)==1 and len(losses)==1
    finally:c.close()


def test_unknown_write_blocks_resume_until_explicit_resolution(owners):
    a,b,ra,rb,clock=owners
    tid=start(a,ra)
    with attempt_scope(a.get(tid).attempt_id):
        op=ra.tool_started(tid,"write","write_file",{"path":"a.py","content":"new"},False)
    clock.now+=61;rb.renew();rb.scan()
    assert rb.operations(tid)[0]["status"]=="unknown"
    with pytest.raises(RecoveryError,match="Uncertain side effects"):rb.resume(tid,"openai")
    assert b.get(tid).status=="interrupted"
    rb.resolve(tid,op,"applied")
    rb.resume(tid,"openai")
    assert rb.cached_effect(tid,"write_file",{"content":"new","path":"a.py"},False)
    with pytest.raises(RecoveryError):rb.resolve(tid,op,"applied")


def test_unknown_reads_can_be_repeated_and_completed_child_results_reused(owners):
    a,b,ra,rb,clock=owners
    tid=start(a,ra)
    child=start(a,ra,parent=a.get(tid))
    ra.checkpoint(child,[{"role":"assistant","content":"found bug in child"}],"openai")
    a.update(child,status="completed")
    ra.tool_started(tid,"read","read_file",{"path":"a.py"},True)
    clock.now+=61;rb.renew();rb.scan()
    payload=rb.resume(tid,"openai")
    assert payload["children"][0]["status"]=="completed"
    assert payload["children"][0]["messages"][0]["content"]=="found bug in child"
    assert rb.cached_effect(tid,"read_file",{"path":"a.py"},True) is None


def test_parent_resume_detects_uncertain_child_side_effect(owners):
    a,b,ra,rb,clock=owners
    tid=start(a,ra);child=start(a,ra,parent=a.get(tid))
    with attempt_scope(a.get(child).attempt_id):
        ra.tool_started(child,"shell","run_shell",{"command":"upload"},False)
    clock.now+=61;rb.renew();rb.scan()
    with pytest.raises(RecoveryError,match="Uncertain side effects"):rb.resume(tid,"openai")


def test_manual_cancel_not_auto_resumed_but_user_can_resume(owners):
    a,b,ra,rb,clock=owners
    tid=start(a,ra);a.update(tid,status="cancelled")
    assert rb.scan()==[] and a.get(tid).status=="cancelled"
    ra.resume(tid,"openai")
    assert a.get(tid).status=="running"


def test_old_attempt_cannot_finish_after_same_instance_resume(owners):
    a,b,ra,rb,clock=owners
    tid=start(a,ra);old=a.get(tid).attempt_id
    a.update(tid,status="cancelled");ra.resume(tid,"openai")
    with pytest.raises(RecoveryError):a.update(tid,status="completed",expected_attempt=old)
    with attempt_scope(old),pytest.raises(RecoveryError):ra.tool_started(tid,"late","write",{},False)


def test_workspace_and_provider_mismatch_rejected(owners,tmp_path):
    a,b,ra,rb,clock=owners
    tid=start(a,ra);a.update(tid,status="cancelled")
    with pytest.raises(RecoveryError,match="provider"):ra.resume(tid,"anthropic")
    a.close()  # Use the second store after owner shutdown.
    rb.workspace=str(tmp_path / "other")
    with pytest.raises(RecoveryError,match="workspace"):rb.resume(tid,"openai")


class Append(Tool):
    name="append"
    description="append once"
    input_schema={"type":"object","properties":{}}
    def __init__(self,path):self.path=path
    def execute(self,**kwargs):
        with self.path.open("a") as f:f.write("x")
        return ToolResult("appended")


def test_executor_does_not_replay_successful_side_effect_after_resume(owners,tmp_path):
    a,b,ra,rb,clock=owners
    tid=start(a,ra);tool=Append(tmp_path/"effect.txt")
    with task_scope(a,tid),attempt_scope(a.get(tid).attempt_id):
        ex=StreamingToolExecutor({tool.name:tool},PermissionChecker(auto_approve=True))
        ex.add_tool(ToolUseBlock("one",tool.name,{}));ex.get_remaining_results();ex.close()
    a.update(tid,status="cancelled");ra.resume(tid,"openai")
    with task_scope(a,tid),attempt_scope(a.get(tid).attempt_id):
        ex=StreamingToolExecutor({tool.name:tool},PermissionChecker(auto_approve=True))
        ex.add_tool(ToolUseBlock("new-call",tool.name,{}));result=ex.get_remaining_results()[0][3];ex.close()
    assert tool.path.read_text()=="x" and "未重复执行" in result


def test_engine_restores_task_without_replanning(owners,tmp_path):
    a,b,ra,rb,clock=owners
    tid=start(a,ra);a.update(tid,status="cancelled")
    provider=CapturedSDK("openai").provider()
    def stream(**kwargs):
        assert "database/" in kwargs["system_prompt"]
        assert kwargs["messages"][0]["content"]=="original context"
        yield TextDelta("restored")
        yield StreamEnd({"role":"assistant","content":"restored"},"restored")
    provider.send_message_stream=stream
    planner=__import__('unittest.mock',fromlist=['Mock']).Mock()
    engine=Engine([],"",PermissionChecker(),provider,workspace_dir=tmp_path,task_store=a,intent_planner=planner)
    engine.resume_task(tid)
    assert engine._last_task_id==tid and a.get(tid).status=="completed"
    planner.plan.assert_not_called()
    assert any(e["kind"]=="resumed" for e in a.events(tid))
    assert ra.latest(tid)["messages"][-1]["content"]=="restored"


def test_real_process_hard_exit_preserves_uncertain_file_write(tmp_path):
    db=tmp_path/"tasks.sqlite3"
    script="""
import os,sys
from pathlib import Path
from src.features.task_state import TaskStore
s=TaskStore(sys.argv[1]);r=s.enable_recovery(sys.argv[2],lease_seconds=0.1,heartbeat=False)
t=s.create('append file');r.begin(t);s.update(t,status='running');r.checkpoint(t,[{'role':'user','content':'append once'}],'openai')
r.tool_started(t,'write','append',{},False)
Path(sys.argv[2],'effect.txt').write_text('x')
Path(sys.argv[2],'task-id').write_text(t)
os._exit(0)
"""
    proc=subprocess.run([sys.executable,"-c",script,str(db),str(tmp_path)],cwd=Path(__file__).resolve().parents[1],capture_output=True,timeout=10)
    assert proc.returncode==0
    tid=(tmp_path/"task-id").read_text()
    store=TaskStore(db);manager=store.enable_recovery(tmp_path,heartbeat=False)
    try:
        time.sleep(.12)
        assert tid in manager.scan()
        with pytest.raises(RecoveryError,match="Uncertain side effects"):manager.resume(tid,"openai")
        op=manager.operations(tid)[0]
        assert op["status"]=="unknown" and (tmp_path/"effect.txt").read_text()=="x"
    finally:store.close()


def test_complete_model_response_logged_before_tool_side_effect(owners,tmp_path):
    a,b,ra,rb,clock=owners
    class CheckedAppend(Append):
        def execute(self,**kwargs):
            row=a._db.execute("SELECT calls FROM task_model_responses ORDER BY id DESC LIMIT 1").fetchone()
            assert row and json.loads(row[0])[0]["name"]=="append"
            return super().execute(**kwargs)
    tool=CheckedAppend(tmp_path/"effect.txt")
    provider=CapturedSDK("openai").provider()
    calls=[]
    def stream(**kwargs):
        calls.append(1)
        if len(calls)==1:
            yield ToolUseBlock("one","append",{})
            yield StreamEnd({"role":"assistant","content":None,"tool_calls":[{"id":"one","type":"function","function":{"name":"append","arguments":"{}"}}]})
        else:
            yield TextDelta("done");yield StreamEnd({"role":"assistant","content":"done"},"done")
    provider.send_message_stream=stream
    engine=Engine([tool],"",PermissionChecker(auto_approve=True),provider,workspace_dir=tmp_path,task_store=a)
    assert engine.run("append once",quiet=True)=="done"
    assert tool.path.read_text()=="x"
    assert ra.operations(engine._last_task_id)[0]["status"]=="succeeded"
    assert ra.latest(engine._last_task_id)["messages"][-1]["content"]=="done"


@pytest.mark.parametrize("background", [False, True])
def test_real_child_engine_has_independent_attempt_with_shared_store(owners,tmp_path,background):
    from src.tools.agent_tool import AgentTool
    from src.tools.registry import ToolRegistry
    a,b,ra,rb,clock=owners
    tid=start(a,ra)
    def factory():
        provider=CapturedSDK("openai").provider()
        def stream(**kwargs):
            yield TextDelta("child result")
            yield StreamEnd({"role":"assistant","content":"child result"},"child result")
        provider.send_message_stream=stream
        return provider
    registry=ToolRegistry()
    parent=Engine([],"",PermissionChecker(auto_approve=True),factory(),workspace_dir=tmp_path,
                  task_store=a,tool_registry=registry,provider_factory=factory)
    tool=AgentTool(parent,registry,tmp_path)
    args={"description":"child","prompt":"inspect only","run_in_background":background}
    with task_scope(a,tid),attempt_scope(a.get(tid).attempt_id):
        result=tool.execute(**args)
        if background:
            result=list(tool.collect_background_results([("call","agent",args,ExecutionContent(result),0)]))[0][1][3]
    assert not getattr(result,"is_error",False)
    children=[s for s in a.list_tasks(100) if s.parent_id==tid]
    assert len(children)==1 and children[0].status=="completed"
    assert children[0].attempt_id!=a.get(tid).attempt_id
    assert children[0].constraints==a.get(tid).constraints


def test_task_commands_scan_and_resolve_without_executing(owners,tmp_path,capsys):
    from types import SimpleNamespace
    from src.commands import handle_command
    from src.tools.registry import ToolRegistry
    a,b,ra,rb,clock=owners
    tid=start(a,ra)
    op=ra.tool_started(tid,"one","write_file",{"path":"a.py"},False)
    clock.now+=61;rb.renew()
    engine=SimpleNamespace(_task_store=b,_recovery=rb,_trace=None,_last_task_id=None)
    args=dict(engine=engine,registry=ToolRegistry(),permission=PermissionChecker(),log_dir=tmp_path,workspace=str(tmp_path))
    assert handle_command("task","interrupted",**args)
    assert tid in capsys.readouterr().out
    assert handle_command("task",f"operations {tid}",**args)
    assert op in capsys.readouterr().out
    assert handle_command("task",f"resolve {tid} {op} not_applied",**args)
    assert b.get(tid).status=="interrupted" and rb.operations(tid)[0]["resolution"]=="not_applied"


def test_new_pending_task_has_atomic_owner_and_can_recover_without_checkpoint(owners):
    a,b,ra,rb,clock=owners
    tid=a.create("read-only explanation")
    assert a.get(tid).attempt_id and a.get(tid).run_id==ra.run_id
    clock.now+=61;rb.renew();rb.scan()
    payload=rb.resume(tid,"openai")
    assert payload["messages"]==[] and b.get(tid).original_request=="read-only explanation"
