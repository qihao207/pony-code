import copy
import threading
import time
from types import SimpleNamespace
import pytest
from src.agent.loop import Engine
from src.agent.cancellation import CancellationToken,TaskCancelled,cancellation_scope,current_token
from src.features.intent_agent import IntentAgent,SubmitTaskPlan
from src.features.task_state import TaskStore,current_task
from src.llm.provider import ToolUseBlock,StreamEnd
from src.security.permission import PermissionChecker

REQUEST="修复排序并运行测试，禁止修改tests/目录"

def plan(request=REQUEST, clarify=False):
    return {"execution_mode":"tracked","intents":["code_change","test"],"goal":"修复排序并验证","goal_quotes":[request],
      "constraints":[{"kind":"deny_write","text":"不修改tests/","quote":"禁止修改tests/目录","path":"tests/"}] if request==REQUEST else [],
      "needs_clarification":clarify,"clarification_questions":["请选择目标环境"] if clarify else [],
      "todos":[] if clarify else [{"subject":"修复排序","description":"检查后修复实现","status":"pending"},
                                  {"subject":"验证","description":"运行相关测试","status":"pending"}]}

class Provider:
    provider_name="openai"
    def __init__(self,responses):self.responses=list(responses);self.calls=[]
    def send_message_stream(self,**kwargs):
        self.calls.append(kwargs)
        response=self.responses.pop(0)
        if isinstance(response,Exception):raise response
        yield ToolUseBlock(id="p",name="submit_task_plan",arguments=response)
        yield StreamEnd(assistant_message={"role":"assistant","content":None},text="")
    def make_user_message(self,text):return {"role":"user","content":text}


def test_planner_has_only_submit_and_pending_todos():
    provider=Provider([plan()])
    result=IntentAgent().plan(provider,REQUEST,{})
    assert len(provider.calls)==1
    assert [t["function"]["name"] for t in provider.calls[0]["tools"]]==["submit_task_plan"]
    assert all(t["status"]=="pending" for t in result["todos"])
    assert result["constraints"][0]["source"]=="user"


@pytest.mark.parametrize("bad",["completed","in_progress"])
def test_invalid_steps_corrected_once(bad):
    invalid=plan();invalid["todos"][0]["status"]=bad
    provider=Provider([invalid,plan()])
    result=IntentAgent().plan(provider,REQUEST,{})
    assert len(provider.calls)==2 and result["todos"][0]["status"]=="pending"


def test_invalid_response_does_not_commit_partial_plan(tmp_path):
    invalid=plan();invalid["goal_quotes"]=["not in source"]
    provider=Provider([invalid,invalid])
    engine=Engine([],"",PermissionChecker(),provider,workspace_dir=tmp_path,intent_planner=IntentAgent())
    engine._submit=lambda _: (e for e in [("text","fallback")])
    events=list(engine.submit(REQUEST))
    state=engine._task_store.get(engine._last_task_id)
    assert state.planning_status=="failed" and state.goal==REQUEST and state.steps==[] and state.constraints==[]
    assert len(provider.calls)==2
    assert any("规划失败" in str(e) for e in events)


def test_engine_atomically_commits_plan_and_context(tmp_path):
    provider=Provider([plan()])
    engine=Engine([],"",PermissionChecker(),provider,workspace_dir=tmp_path,intent_planner=IntentAgent())
    def execute(_):
        state=engine._task_store.get(engine._last_task_id)
        assert state.goal=="修复排序并验证" and len(state.steps)==2 and len(state.constraints)==1
        assert current_task()[1]==state.task_id
        yield ("text","done")
    engine._submit=execute
    list(engine.submit(REQUEST))
    state=engine._task_store.get(engine._last_task_id)
    commits=[e for e in engine._task_store.events(state.task_id) if e.get("planning_status")=="succeeded"]
    assert len(commits)==1 and len(commits[0]["steps"])==2 and commits[0]["constraints"]
    assert state.plan_revision==1 and state.outcome=="unfinished_steps"


def test_clarification_resumes_same_task_without_executing_early(tmp_path):
    request="请部署到合适的环境"
    provider=Provider([plan(request,True),plan(request+"\n用户补充：\n测试环境")])
    engine=Engine([],"",PermissionChecker(),provider,workspace_dir=tmp_path,intent_planner=IntentAgent())
    executions=[]
    def execute(text):executions.append(text);yield ("text","done")
    engine._submit=execute
    events=list(engine.submit(request));tid=engine._last_task_id
    assert not executions and engine._task_store.get(tid).status=="waiting_user"
    assert any("目标环境" in str(e) for e in events)
    assert current_task() is None
    list(engine.submit("测试环境"))
    state=engine._task_store.get(tid)
    assert engine._last_task_id==tid and state.clarification_answers==["测试环境"]
    assert state.status=="completed" and executions==["测试环境"]
    assert state.original_request==request


def test_child_inherits_constraints_and_skips_replanning(tmp_path):
    from src.features.task_state import task_scope
    store=TaskStore();parent=store.create(REQUEST,constraints=[{"kind":"deny_write","path":"tests/"}])
    provider=Provider([])
    engine=Engine([],"",PermissionChecker(),provider,workspace_dir=tmp_path,task_store=store,intent_planner=IntentAgent())
    engine._submit=lambda _: (e for e in [("text","done")])
    with task_scope(store,parent):list(engine.submit("检查排序"))
    child=store.get(engine._last_task_id)
    assert child.parent_id==parent and child.constraints==store.get(parent).constraints
    assert child.planning_status=="delegated" and provider.calls==[]


def test_timeout_and_parent_cancellation():
    class Blocked:
        def send_message_stream(self,**kwargs):
            token=current_token();token.wait(1)
            yield StreamEnd(assistant_message={},text="")
    with pytest.raises(TimeoutError):IntentAgent(.02).plan(Blocked(),REQUEST,{})
    parent=CancellationToken()
    timer=threading.Timer(.02,parent.cancel);timer.start()
    try:
        with cancellation_scope(parent):
            with pytest.raises(TaskCancelled):IntentAgent(1).plan(Blocked(),REQUEST,{})
    finally:timer.cancel()


def test_network_failure_has_no_infinite_retry():
    provider=Provider([TimeoutError("network")])
    with pytest.raises(TimeoutError):IntentAgent().plan(provider,REQUEST,{})
    assert len(provider.calls)==1


def test_unknown_tool_does_not_execute():
    class Other(Provider):
        def send_message_stream(self,**kwargs):
            self.calls.append(kwargs)
            yield ToolUseBlock(id="evil",name="run_shell",arguments={"command":"bad"})
            yield StreamEnd(assistant_message={},text="")
    provider=Other([])
    with pytest.raises(ValueError):IntentAgent().plan(provider,REQUEST,{})
    assert len(provider.calls)==2


def test_cancelling_waiting_task_does_not_reuse_it(tmp_path):
    request="请选部署环境"
    provider=Provider([plan(request,True)])
    engine=Engine([],"",PermissionChecker(),provider,workspace_dir=tmp_path,intent_planner=IntentAgent())
    list(engine.submit(request));tid=engine._last_task_id
    assert engine._messages[-1]["role"]=="assistant"
    engine.abort()
    assert engine._awaiting_task_id is None and engine._task_store.get(tid).status=="cancelled"


def test_planner_usage_has_distinct_purpose(tmp_path):
    from src.features.cost_tracker import CostTracker,usage_scope,record_api_usage
    tracker=CostTracker(tmp_path/"usage.sqlite3","test")
    with usage_scope(tracker,"/intent",purpose="intent"):
        record_api_usage("test-model",{"prompt_tokens":10,"completion_tokens":2},"openai")
    with usage_scope(tracker,"execute"):
        record_api_usage("test-model",{"prompt_tokens":20,"completion_tokens":3},"openai")
    assert [r["purpose"] for r in tracker.rows()]==["intent","chat"]


def test_unexpected_constraint_fields_are_rejected_by_schema():
    from src.tools.validation import validate_call
    value=plan();value["constraints"][0]["source"]="model"
    tool=SubmitTaskPlan(REQUEST)
    assert validate_call(tool,ToolUseBlock(id="x",name=tool.name,arguments=value)).is_error


def test_direct_plan_discards_unnecessary_steps_and_keeps_constraints():
    request="帮我写一个python脚本，计算2+3等于几，不要写java"
    payload=plan(request);payload["execution_mode"]="direct"
    payload["constraints"]=[{"kind":"semantic","text":"不要写Java","quote":"不要写java"}]
    result=IntentAgent().plan(Provider([payload]),request,{})
    assert result["todos"]==[] and result["constraints"][0]["quote"]=="不要写java"


@pytest.mark.parametrize("provider_kind",["openai","anthropic"])
def test_direct_mode_omits_todo_schemas_and_prevents_steps(tmp_path,provider_kind):
    from src.tools.todo_tools import TodoWriteTool,TodoUpdateTool
    from src.tools.registry import ToolRegistry
    from test_fix_verify import CapturedSDK
    from src.features.task_state import task_scope
    registry=ToolRegistry()
    for tool in [TodoWriteTool(),TodoUpdateTool()]:registry.register(tool)
    engine=Engine(list(registry.values()),"",PermissionChecker(),CapturedSDK(provider_kind).provider(),workspace_dir=tmp_path,tool_registry=registry)
    tid=engine._task_store.create("simple")
    engine._task_store.update(tid,execution_mode="direct")
    engine._last_task_id=tid
    assert engine._tools_for_provider()==[]
    with task_scope(engine._task_store,tid):
        result=TodoWriteTool().execute(tasks=[{"subject":"unnecessary","description":"step","status":"pending"}])
        assert not result.is_error
        TodoUpdateTool().execute(updates=[{"index":1,"status":"in_progress"}])
    assert engine._task_store.get(tid).steps==[]
    engine._task_store.update(tid,execution_mode="tracked")
    assert len(engine._tools_for_provider())==2
