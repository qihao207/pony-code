import json
import pytest
from src.agent.loop import Engine
from src.llm.provider import StreamEnd
from src.features.constraints import extract_constraints,validate_constraints,extract_task_spec,validate_task_spec
from src.features.task_state import TaskStore,current_task
from src.security.permission import PermissionChecker

GOAL="帮我写一个脚本，打印helloword，用python写，不要用java"
RULES=[{"kind":"semantic","text":"使用Python编写","quote":"用python写"},
       {"kind":"semantic","text":"不要使用Java","quote":"不要用java"}]

class Provider:
    def __init__(self, payload):self.payload=payload;self.calls=[]
    def send_message_stream(self,**kwargs):
        self.calls.append(kwargs)
        if len(self.calls)==1:
            assert kwargs["tools"]==[]
            yield StreamEnd(assistant_message={"role":"assistant","content":self.payload},text=self.payload)
        else:
            assert "使用Python编写" in kwargs["system_prompt"]
            assert "不要使用Java" in kwargs["system_prompt"]
            yield StreamEnd(assistant_message={"role":"assistant","content":"done"},text="done")


def test_model_extraction_injected_and_stored(tmp_path):
    provider=Provider(json.dumps({"goal":"编写打印helloword的脚本","goal_quotes":["帮我写一个脚本，打印helloword"],"constraints":RULES},ensure_ascii=False))
    engine=Engine([],"",PermissionChecker(),provider,workspace_dir=tmp_path,constraint_extractor=extract_task_spec)
    list(engine.submit(GOAL))
    state=engine._task_store.get(engine._last_task_id)
    assert state.constraint_extraction=="succeeded"
    assert state.goal=="编写打印helloword的脚本" and state.original_request==GOAL and len(state.constraints)==2
    assert all(c["source"]=="user" for c in state.constraints)
    assert state.status=="completed" and len(provider.calls)==2


@pytest.mark.parametrize("payload",["not json",'{"constraints":[{"kind":"semantic","text":"fake","quote":"not in request"}]}',
    '{"constraints":[{"kind":"allow","text":"fake","quote":"用python写"}]}'])
def test_invalid_output_rejected(payload):
    with pytest.raises(ValueError):validate_constraints(payload,GOAL)


def test_extraction_failure_visible_and_preserves_goal(tmp_path):
    class Bad:
        def send_message_stream(self,**kwargs):
            assert GOAL in kwargs["system_prompt"]
            yield StreamEnd(assistant_message={"role":"assistant","content":"done"},text="done")
    def broken(*args):raise ValueError("bad extraction")
    engine=Engine([],"",PermissionChecker(),Bad(),workspace_dir=tmp_path,constraint_extractor=broken)
    events=[]
    for event in engine.submit(GOAL):
        assert current_task() is None
        events.append(event)
    state=engine._task_store.get(engine._last_task_id)
    assert state.constraint_extraction=="failed" and state.constraints==[]
    assert any(e[0]=="text" and "提取失败" in e[1] for e in events)


def test_grounded_deny_paths_and_no_regex_in_store():
    goal="不要修改tests/目录"
    rule={"kind":"deny_write","text":"不能修改测试目录","quote":goal,"path":"tests/"}
    assert validate_constraints(json.dumps({"constraints":[rule]}),goal)[0]["path"]=="tests/"
    for path in ["../tests", "C:/tests", "/tests", "other/"]:
        rule["path"]=path
        with pytest.raises(ValueError):validate_constraints(json.dumps({"constraints":[rule]}),goal)
    store=TaskStore()
    assert store.get(store.create(goal)).constraints==[]


def test_no_constraints_and_inherited_constraints_are_not_removed():
    assert validate_constraints('{"constraints":[]}',"解释脚本")==[]
    store=TaskStore()
    parent=store.create("parent",constraints=[{"kind":"deny_write","path":"tests/"}])
    child=store.create("child",parent=store.get(parent))
    store.update(child,constraints=[],constraint_extraction="succeeded")
    assert store.get(child).constraints==store.get(parent).constraints


def test_openai_omits_empty_tools_but_keeps_available_tools():
    from test_fix_verify import CapturedSDK
    sdk=CapturedSDK("openai")
    provider=sdk.provider()
    list(provider.send_message_stream("system",[{"role":"user","content":"hello"}],[],max_tokens=100))
    assert "tools" not in sdk.calls[-1][1]
    tools=[{"type":"function","function":{"name":"read","parameters":{"type":"object"}}}]
    list(provider.send_message_stream("system",[{"role":"user","content":"hello"}],tools,max_tokens=100))
    assert sdk.calls[-1][1]["tools"]==tools


@pytest.mark.parametrize("user_request,goal",[("thiree.py这个脚本是干什么的","解释thiree.py的用途"),
    ("修复登录错误，补充测试并运行验证","修复登录错误、补充测试并验证")])
def test_joint_goal_extraction_keeps_original_and_all_actions(tmp_path,user_request,goal):
    class Joint:
        def __init__(self):self.calls=0
        def send_message_stream(self,**kwargs):
            self.calls+=1
            text=json.dumps({"goal":goal,"goal_quotes":[user_request],"constraints":[]},ensure_ascii=False) if self.calls==1 else "done"
            if self.calls==2:
                assert goal in kwargs["system_prompt"] and user_request in kwargs["system_prompt"]
            yield StreamEnd(assistant_message={"role":"assistant","content":text},text=text)
    provider=Joint()
    engine=Engine([],"",PermissionChecker(),provider,workspace_dir=tmp_path,constraint_extractor=extract_task_spec)
    list(engine.submit(user_request))
    state=engine._task_store.get(engine._last_task_id)
    assert state.goal==goal and state.original_request==user_request
    assert state.goal_quotes==[user_request] and state.constraints==[]
    assert provider.calls==2


@pytest.mark.parametrize("goal,quotes",[("",[GOAL]),("打印hello",[]),("打印hello",["fabricated source"])])
def test_invalid_goal_is_rejected(goal,quotes):
    with pytest.raises(ValueError):
        validate_task_spec(json.dumps({"goal":goal,"goal_quotes":quotes,"constraints":[]}),GOAL)


def test_joint_goal_persistence_and_inherited_rules(tmp_path):
    from src.features.task_state import task_scope
    store=TaskStore(tmp_path/"tasks.sqlite3")
    parent=store.create("parent",constraints=[{"kind":"deny_write","path":"tests/"}])
    child=store.create(GOAL,parent=store.get(parent))
    spec=validate_task_spec(json.dumps({"goal":"打印helloword的脚本","goal_quotes":[GOAL],"constraints":RULES}),GOAL,"delegation")
    store.update(child,**spec,constraint_extraction="succeeded")
    store.close()
    reopened=TaskStore(tmp_path/"tasks.sqlite3")
    state=reopened.get(child)
    assert state.original_request==GOAL and state.goal==spec["goal"]
    assert state.parent_id==parent and state.constraints[0]["kind"]=="deny_write"
