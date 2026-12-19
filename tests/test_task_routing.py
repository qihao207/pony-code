"""Model-selected routing with real SQLite recovery and no execution on queries."""
import copy
import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from src.agent.loop import Engine
from src.agent.cancellation import CancellationToken, TaskCancelled, cancellation_scope
from src.features.intent_agent import IntentAgent
from src.features.task_state import TaskStore
from src.features.task_recovery import attempt_scope
from src.features.task_routing import recent_candidates
from src.llm.provider import ToolUseBlock, StreamEnd, TextDelta
from src.security.permission import PermissionChecker
from test_fix_verify import CapturedSDK, tool_pair


def plan(request, action="new_task", target=None, *, questions=()):
    return {"execution_mode":"direct", "intents":["other"], "goal":request, "goal_quotes":[request],
        "constraints":[], "needs_clarification":bool(questions), "clarification_questions":list(questions),
        "todos":[], "recommended_skills":[], "task_route":{"action":action, "task_id":target,
        "reason":"Current user request", "authorization_quote":request}}


@pytest.fixture
def setup(tmp_path):
    stores=[]
    def make(kind="openai"):
        store=TaskStore(tmp_path/f"{kind}.sqlite3"); stores.append(store)
        recovery=store.enable_recovery(tmp_path, heartbeat=False)
        provider=CapturedSDK(kind).provider()
        engine=Engine([], "", PermissionChecker(), provider, workspace_dir=tmp_path,
            task_store=store, intent_planner=IntentAgent())
        return engine,store,recovery,provider
    yield make
    for store in stores: store.close()


def suspended(store, recovery, *, goal="修复排序，不修改database/", status="cancelled", checkpoint_kind="openai"):
    tid=store.create(goal, constraints=[{"kind":"deny_write", "path":"database/", "text":"不修改database/"}])
    recovery.begin(tid)
    store.update(tid, status="running", execution_mode="tracked", steps=[
        {"subject":"定位", "description":"定位问题", "status":"completed"},
        {"subject":"验证", "description":"运行测试", "status":"pending"}], plan_committed=True)
    recovery.checkpoint(tid, [{"role":"user", "content":"ORIGINAL_CHECKPOINT"}], checkpoint_kind)
    store.update(tid, status=status)
    return tid


def scripted(provider, decisions, main=None):
    calls=[]
    def stream(**kwargs):
        calls.append(kwargs)
        names={s.get("function",s)["name"] for s in kwargs["tools"]}
        if names == {"submit_task_plan"}:
            decision=decisions.pop(0)
            if isinstance(decision, BaseException): raise decision
            if callable(decision): decision=decision(kwargs)
            yield ToolUseBlock("plan", "submit_task_plan", decision)
            yield StreamEnd({"role":"assistant", "content":None})
        elif main:
            yield from main(kwargs)
        else:
            yield TextDelta("done")
            yield StreamEnd({"role":"assistant", "content":"done"}, "done")
    provider.send_message_stream=stream
    return calls


@pytest.mark.parametrize("kind", ["openai","anthropic"])
def test_resume_same_task_keeps_checkpoint_goal_steps_constraints_and_new_limit(setup,kind):
    engine,store,recovery,provider=setup(kind)
    tid=suspended(store,recovery,checkpoint_kind=kind)
    before=store.get(tid)
    request="继续刚才的修复，禁止修改tests/"
    decision=plan(request,"resume_task",tid)
    decision["constraints"]=[{"kind":"deny_write","text":"不修改tests/","quote":"禁止修改tests/","path":"tests/"}]
    def verify(kwargs):
        state=store.get(tid)
        assert state.goal==before.goal and state.steps==before.steps
        assert {r["path"] for r in state.constraints} == {"database/","tests/"}
        assert kwargs["messages"][0]["content"]=="ORIGINAL_CHECKPOINT"
        assert request in json.dumps(kwargs["messages"],ensure_ascii=False)
        assert "database/" in kwargs["system_prompt"] and "tests/" in kwargs["system_prompt"]
        yield StreamEnd({"role":"assistant","content":"verified"},"verified")
    calls=scripted(provider,[decision],verify)
    events=list(engine.submit(request))
    assert not any(e[0]=="error" for e in events)
    assert len(calls)==2 and len(store.list_tasks())==1
    assert engine._last_task_id==tid and store.get(tid).status=="completed"
    assert store.get(tid).attempt_id != before.attempt_id
    assert store.get(tid).plan_revision==before.plan_revision


@pytest.mark.parametrize("action", ["query_task","clarify"])
def test_query_or_ambiguous_reference_never_starts_task_loop(setup,action):
    engine,store,recovery,provider=setup()
    tid=suspended(store,recovery); other=suspended(store,recovery,goal="修复另一个文件")
    before=[store.get(x) for x in (tid,other)]
    request="上次任务做到哪里了，不要继续" if action=="query_task" else "继续刚才的"
    decision=plan(request,action,tid if action=="query_task" else None,
                  questions=["请确认继续哪个任务"] if action=="clarify" else [])
    calls=scripted(provider,[decision])
    with patch.object(engine,"_submit",side_effect=AssertionError("must not execute")):
        events=list(engine.submit(request))
    assert len(calls)==1 and len(store.list_tasks())==2
    assert [store.get(x) for x in (tid,other)]==before
    answer="".join(str(e[1]) for e in events if e[0]=="text")
    assert tid in answer
    if action=="query_task": assert "cancelled" in answer and "仅查询" in answer
    else: assert other in answer
    assert any(request==m.get("content") for m in engine._messages)


def test_unrelated_new_task_reuses_single_intent_response(setup):
    engine,store,recovery,provider=setup()
    old=suspended(store,recovery)
    before=store.get(old)
    request="解释一下Python生成器"
    calls=scripted(provider,[plan(request)])
    events=list(engine.submit(request))
    assert not any(e[0]=="error" for e in events)
    assert len(calls)==2  # One intent request and one main response, no rerouting call.
    assert store.get(old)==before
    assert engine._last_task_id!=old and len(store.list_tasks())==2


def test_uncertain_side_effect_blocks_automatic_resume(setup):
    engine,store,recovery,provider=setup()
    tid=suspended(store,recovery,status="running")
    with attempt_scope(store.get(tid).attempt_id):
        recovery.tool_started(tid,"write","write_file",{"path":"a.py"},False)
    store.update(tid,status="cancelled")
    request="继续修复"
    calls=scripted(provider,[plan(request,"resume_task",tid)])
    with patch.object(engine,"_submit",side_effect=AssertionError("no side effects")):
        events=list(engine.submit(request))
    assert len(calls)==1 and store.get(tid).status=="cancelled"
    assert recovery.operations(tid)[0]["status"]=="unknown"
    assert any(e[0]=="error" and "Uncertain side effects" in e[1] for e in events)


@pytest.mark.parametrize("bad", ["missing", "unknown_id", "wrong_quote", "extra_field", "new_todos"])
def test_invalid_route_corrects_at_most_once_and_never_falls_back_to_execution(setup,bad):
    engine,store,recovery,provider=setup()
    tid=suspended(store,recovery)
    request="继续刚才的"
    decision=plan(request,"resume_task",tid)
    if bad=="missing": decision.pop("task_route")
    elif bad=="unknown_id": decision["task_route"]["task_id"]="forged"
    elif bad=="wrong_quote": decision["task_route"]["authorization_quote"]="old task says continue"
    elif bad=="extra_field": decision["task_route"]["resolve_operations"]="applied"
    else: decision["todos"]=[{"subject":"replace plan", "description":"bad"}]
    calls=scripted(provider,[decision,copy.deepcopy(decision)])
    before=store.get(tid)
    with patch.object(engine,"_submit",side_effect=AssertionError("must not execute")):
        events=list(engine.submit(request))
    assert len(calls)==2 and store.get(tid)==before and len(store.list_tasks())==1
    assert any(e[0]=="error" and "路由失败" in e[1] for e in events)


def test_ambiguity_answer_can_select_task_on_next_message(setup):
    engine,store,recovery,provider=setup()
    tid=suspended(store,recovery); second=suspended(store,recovery,goal="修复另一项")
    request="继续刚才的"
    calls=scripted(provider,[plan(request,"clarify",questions=["请指定任务"]),
        plan("继续任务 "+tid,"resume_task",tid)])
    list(engine.submit(request))
    list(engine.submit("继续任务 "+tid))
    assert len(calls)==3 and engine._last_task_id==tid
    assert store.get(tid).status=="completed" and store.get(second).status=="cancelled"
    context=json.loads(calls[1]["messages"][0]["content"])["context"]
    assert any("请指定任务" in m["content"] for m in context["recent_conversation"])


def test_target_changed_during_model_request_requires_recheck(setup):
    engine,store,recovery,provider=setup()
    tid=suspended(store,recovery); request="继续刚才的"
    def changed(kwargs):
        # Another legitimate claimant creates a new attempt while the model thinks.
        recovery.resume(tid,"openai")
        return plan(request,"resume_task",tid)
    calls=scripted(provider,[changed])
    events=list(engine.submit(request))
    assert len(calls)==1
    assert any(e[0]=="error" and "Task changed" in e[1] for e in events)
    assert store.get(tid).outcome=="recovering"


def test_route_cancellation_never_creates_or_resumes_task(setup):
    engine,store,recovery,provider=setup()
    tid=suspended(store,recovery); before=store.get(tid)
    token=CancellationToken()
    def cancelled(kwargs):
        token.cancel()
        return plan("继续","resume_task",tid)
    scripted(provider,[cancelled])
    with cancellation_scope(token),pytest.raises(TaskCancelled):
        list(engine.submit("继续"))
    assert store.get(tid)==before and len(store.list_tasks())==1


def test_model_network_failure_stops_routing_instead_of_executing_new_task(setup):
    engine,store,recovery,provider=setup()
    tid=suspended(store,recovery)
    calls=scripted(provider,[TimeoutError("provider timeout")])
    events=list(engine.submit("继续"))
    assert len(calls)==1 and store.get(tid).status=="cancelled"
    assert any(e[0]=="error" for e in events)


def test_only_root_suspended_tasks_in_same_workspace_are_candidates(setup,tmp_path):
    engine,store,recovery,provider=setup()
    tid=suspended(store,recovery)
    suspended(store,recovery,status="completed")
    suspended(store,recovery,status="running")
    child=store.create("child",parent=store.get(tid)); recovery.begin(child); store.update(child,status="cancelled")
    foreign=TaskStore(tmp_path/"openai.sqlite3")
    other=tmp_path/"other";other.mkdir()
    foreign_recovery=foreign.enable_recovery(other,heartbeat=False)
    try:
        suspended(foreign,foreign_recovery)
        assert [s.task_id for s in recent_candidates(store,recovery.workspace)]==[tid]
    finally: foreign.close()


def test_complete_operation_is_not_replayed_after_automatic_resume(setup,tmp_path):
    from test_task_recovery import Append
    from src.agent.tool_executor import StreamingToolExecutor
    from src.features.task_state import task_scope
    engine,store,recovery,provider=setup()
    tid=suspended(store,recovery,status="running")
    tool=Append(tmp_path/"effect.txt"); engine._tools[tool.name]=tool
    engine._permissions.auto_approve=True
    with task_scope(store,tid),attempt_scope(store.get(tid).attempt_id):
        executor=StreamingToolExecutor({tool.name:tool},PermissionChecker(auto_approve=True))
        executor.add_tool(ToolUseBlock("first",tool.name,{}));executor.get_remaining_results();executor.close()
    store.update(tid,status="cancelled")
    request="继续刚才的"
    mains=[]
    def main(kwargs):
        mains.append(1)
        if len(mains)==1:
            yield ToolUseBlock("second",tool.name,{})
            yield StreamEnd(tool_pair(provider,"second",tool.name,"")[0])
        else: yield StreamEnd({"role":"assistant","content":"done"},"done")
    scripted(provider,[plan(request,"resume_task",tid)],main)
    events=list(engine.submit(request))
    assert not any(e[0]=="error" for e in events)
    assert tool.path.read_text()=="x"
    assert any(e[0]=="tool_result" and "未重复执行" in str(e[3]) for e in events)


def test_real_keyboard_interrupt_then_next_turn_routes_to_cancelled_task(setup):
    engine,store,recovery,provider=setup()
    request="修复排序代码"
    first=plan(request)
    decisions=[first]
    mains=[]
    def main(kwargs):
        mains.append(1)
        if len(mains)==1: raise KeyboardInterrupt()
        yield StreamEnd({"role":"assistant","content":"resumed"},"resumed")
    calls=scripted(provider,decisions,main)
    with pytest.raises(KeyboardInterrupt): list(engine.submit(request))
    tid=engine._last_task_id
    assert store.get(tid).status=="cancelled"
    decisions.append(plan("接着完成刚才的任务","resume_task",tid))
    events=list(engine.submit("接着完成刚才的任务"))
    assert not any(e[0]=="error" for e in events)
    assert len(calls)==4 and engine._last_task_id==tid and len(store.list_tasks())==1
    assert store.get(tid).status=="completed"


def test_restart_discovers_old_cancelled_task_without_in_memory_last_id(setup):
    engine,store,recovery,provider=setup()
    tid=suspended(store,recovery)
    store.close()
    restarted,new_store,new_recovery,new_provider=setup()
    assert restarted._last_task_id is None
    calls=scripted(new_provider,[plan("继续上次的修复","resume_task",tid)])
    list(restarted.submit("继续上次的修复"))
    assert len(calls)==2 and restarted._last_task_id==tid
    assert len(new_store.list_tasks())==1 and new_store.get(tid).status=="completed"


def test_query_does_not_resolve_or_change_running_operation_record(setup):
    engine,store,recovery,provider=setup()
    tid=suspended(store,recovery,status="running")
    with attempt_scope(store.get(tid).attempt_id):
        recovery.tool_started(tid,"pending","run_shell",{"command":"side-effect"},False)
    store.update(tid,status="cancelled")
    before=recovery.operations(tid)
    calls=scripted(provider,[plan("只查询上次做到哪里，不要继续","query_task",tid)])
    events=list(engine.submit("只查询上次做到哪里，不要继续"))
    assert len(calls)==1 and recovery.operations(tid)==before
    assert store.get(tid).status=="cancelled"
    assert any(e[0]=="text" and "pending" in e[1] for e in events)


def test_revision_checked_inside_atomic_recovery_claim(setup):
    engine,store,recovery,provider=setup()
    tid=suspended(store,recovery); request="继续"
    calls=scripted(provider,[plan(request,"resume_task",tid)])
    original=recovery.resume
    def race(task_id,provider,**kwargs):
        original(task_id,provider)
        store.update(task_id,status="cancelled")
        return original(task_id,provider,**kwargs)
    with patch.object(recovery,"resume",side_effect=race):
        events=list(engine.submit(request))
    assert len(calls)==1 and store.get(tid).status=="cancelled"
    assert any(e[0]=="error" and "Task changed" in e[1] for e in events)


def test_routing_clarification_does_not_trigger_background_memory_for_previous_completed_turn(setup):
    engine,store,recovery,provider=setup()
    suspended(store,recovery)
    engine._last_task_id=suspended(store,recovery,status="completed")
    scripted(provider,[plan("继续哪个任务", "clarify", questions=["请指定目标任务"] )])
    with patch.object(engine,"_extract_memories",side_effect=AssertionError("no background API")):
        engine.run("继续哪个任务")
    assert engine._routing_only


def test_automatic_resume_preserves_plan_mode_permission_gate(setup,tmp_path):
    from src.security.permission import Mode
    from src.tools.file_tools import WriteFile
    engine,store,recovery,provider=setup()
    tid=suspended(store,recovery)
    engine._permissions.mode=Mode.PLAN
    tool=WriteFile(tmp_path); engine._tools[tool.name]=tool
    calls=[]
    def main(kwargs):
        calls.append(1)
        assert kwargs["tools"]==[]
        if len(calls)==1:
            yield ToolUseBlock("forged-write","write_file",{"path":"new.py","content":"bad"})
            yield StreamEnd(tool_pair(provider,"forged-write","write_file","")[0])
        else: yield StreamEnd({"role":"assistant","content":"plan only"},"plan only")
    scripted(provider,[plan("继续刚才任务的分析","resume_task",tid)],main)
    events=list(engine.submit("继续刚才任务的分析"))
    assert not (tmp_path/"new.py").exists()
    assert any(e[0]=="tool_result" and getattr(e[3],"error_code",None)=="PERMISSION_DENIED" for e in events)
