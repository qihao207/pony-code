"""Opt-in real API smoke test, isolated tasks and no execution tools."""
import argparse
from datetime import datetime, timezone, timedelta
import json
import os
from pathlib import Path
import sys
import time
from types import SimpleNamespace

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT))


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("--timeout",type=float,default=30)
    parser.add_argument("--max-seconds",type=float,default=300)
    parser.add_argument("--max-requests",type=int,default=8)
    args=parser.parse_args()
    from src.config import load_app_config
    from src.app import _make_provider
    from src.agent.loop import Engine
    from src.agent.cancellation import CancellationToken,cancellation_scope
    from src.features.intent_agent import IntentAgent
    from src.features.task_state import TaskStore
    from src.features.cost_tracker import CostTracker,usage_scope
    from src.llm.observation import observe_requests
    from src.llm.provider import TextDelta,StreamEnd
    from src.llm.rate_limit import APILimits,APIRateLimiter
    from src.security.permission import PermissionChecker,Mode
    from src.session.trace import TraceLogger

    config=load_app_config(SimpleNamespace())
    stamp=datetime.now(timezone(timedelta(hours=8))).strftime("%Y%m%dT%H%M%S%z")
    run=PROJECT/"benchmark_runs"/f"task-routing-live-{stamp}"
    workspace=run/"workspace";workspace.mkdir(parents=True)
    tracker=CostTracker(run/"usage.sqlite3",str(run))
    quota_db=Path(os.environ.get("PONY_API_LIMIT_DB",str(Path.home()/".config/pony-code/api_limits.sqlite3")))
    limiter=APIRateLimiter(quota_db,account=APIRateLimiter.account_key(config.base_url,
        config.api_key or os.environ.get("DEEPSEEK_API_KEY") or os.environ.get("ANTHROPIC_API_KEY")),limits=APILimits.from_env())
    provider=_make_provider(SimpleNamespace(provider=config.provider),config,limiter)
    if hasattr(provider,"_client") and hasattr(provider._client,"with_options"):
        provider._client=provider._client.with_options(timeout=args.timeout)
    store=TaskStore(run/"tasks.sqlite3")
    recovery=store.enable_recovery(workspace,heartbeat=False)
    trace=TraceLogger(run/"trace.jsonl");trace._materialize()
    permission=PermissionChecker();permission.mode=Mode.PLAN
    engine=Engine([],"",permission,provider,workspace_dir=workspace,task_store=store,
        intent_planner=IntentAgent(),model=config.model,max_tokens=256,cost_tracker=tracker,trace=trace)
    report={"model":config.model,"provider":config.provider,"request_timeout_seconds":args.timeout,
        "max_requests":args.max_requests,"max_seconds":args.max_seconds,"synthetic_tasks":True,
        "execution_tools":[],"cases":[],"requests":[]}
    started=time.monotonic()
    parent=CancellationToken(deadline=started+args.max_seconds)
    original_stream=provider.send_message_stream
    def measured(**kwargs):
        if len(report["requests"])>=args.max_requests:raise RuntimeError("Live smoke request budget exhausted")
        entry={"index":len(report["requests"])+1,"started_s":round(time.monotonic()-started,3)}
        report["requests"].append(entry)
        print("REQUEST",entry["index"],flush=True)
        stream=original_stream(**kwargs)
        try:
            yield from stream
            entry["complete"]=True
        except BaseException as exc:
            entry["error"]=type(exc).__name__+": "+str(exc)[:300]
            raise
        finally:
            stream.close()
            entry["elapsed_s"]=round(time.monotonic()-started-entry["started_s"],3)
    provider.send_message_stream=measured

    def route_events():
        trace._file.flush()
        return [r for line in (run/"trace.jsonl").read_text("utf-8").splitlines()
                if (r:=json.loads(line)).get("type")=="task_route"]

    def turn(name,request,expected_action,target=None):
        before=len(report["requests"])
        events=list(engine.submit(request))
        (run/f"{name}-events.json").write_text(json.dumps(events,ensure_ascii=False,default=str,indent=2),"utf-8")
        routes=route_events();route=routes[-1] if routes else {}
        result={"name":name,"request":request,"expected_action":expected_action,"actual_action":route.get("action"),
            "target_id":route.get("task_id"),"api_calls":len(report["requests"])-before,
            "response":"".join(str(e[1]) for e in events if e[0] in {"text","error"}),
            "errors":[str(e[1]) for e in events if e[0]=="error"]}
        result["passed"]=route.get("action")==expected_action and not result["errors"]
        if target and expected_action in {"resume_task","query_task"}:result["passed"] &= route.get("task_id")==target
        report["cases"].append(result)
        print("CASE",name,json.dumps(result,ensure_ascii=False),flush=True)
        return result

    try:
        print("RUN_DIRECTORY",run,flush=True)
        print("MODEL",config.model,flush=True)
        with cancellation_scope(parent),usage_scope(tracker,"live routing smoke"):
            text=[]
            with observe_requests(trace,"connectivity",1):
                for event in provider.send_message_stream(system_prompt="你是接口测试助手。严格按要求简短回复。",
                    messages=[provider.make_user_message("只回复 API_OK，不要补充说明。")],tools=[],max_tokens=64):
                    if isinstance(event,TextDelta):text.append(event.text)
                    elif isinstance(event,StreamEnd) and event.text:text=[event.text]
            reply="".join(text).strip()
            report["cases"].append({"name":"connectivity","response":reply,"passed":reply=="API_OK"})
            print("CASE connectivity",reply,flush=True)
            if reply!="API_OK":raise RuntimeError("Connectivity response mismatch")
            goal="计算2+3，只回复结果，不使用工具，不修改任何文件。"
            tid=store.create(goal,constraints=[{"kind":"semantic","text":"不修改任何文件","quote":"不修改任何文件","source":"user"}])
            recovery.begin(tid);store.update(tid,status="running")
            recovery.checkpoint(tid,[provider.make_user_message(goal)],provider.provider_name)
            store.update(tid,status="cancelled")
            report["seeded_task_id"]=tid
            before=store.get(tid)
            query=turn("query","刚才取消的计算任务做到哪里了？只查询状态，不要继续执行。","query_task",tid)
            query["state_unchanged"]=store.get(tid)==before
            query["passed"] &= query["state_unchanged"] and query["api_calls"]==1
            if not query["passed"]:raise RuntimeError("Query routing did not pass")
            resumed=turn("resume","继续刚才取消的计算任务，请完成2+3，只回复结果，不使用工具，不修改任何文件。","resume_task",tid)
            resumed["same_task_id"]=engine._last_task_id==tid
            resumed["final_status"]=store.get(tid).status
            resumed["passed"] &= resumed["same_task_id"] and resumed["final_status"]=="completed" and resumed["response"].strip()=="5"
            if not resumed["passed"]:raise RuntimeError("Resume routing or final answer did not pass")
    except BaseException as exc:
        report["error"]=type(exc).__name__+": "+str(exc)[:500]
        print("TEST_ERROR",report["error"],flush=True)
    finally:
        parent.cancel()
        report["elapsed_s"]=round(time.monotonic()-started,3)
        report["usage"]=CostTracker.summarize(tracker.rows())
        report["usage"]["known_total_tokens"]=report["usage"]["input_tokens"]+report["usage"]["output_tokens"]
        report["passed"]=not report.get("error") and len(report["cases"])==3 and all(c["passed"] for c in report["cases"])
        (run/"report.json").write_text(json.dumps(report,ensure_ascii=False,indent=2),"utf-8")
        trace.close();store.close();tracker.close();limiter.close()
        print("FINAL",json.dumps(report,ensure_ascii=False),flush=True)
    return 0 if report["passed"] else 1


if __name__=="__main__":raise SystemExit(main())
