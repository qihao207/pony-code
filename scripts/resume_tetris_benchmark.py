"""Resume an existing Tetris checkpoint for verification only, retaining failures."""
import argparse
from dataclasses import asdict
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import shutil
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT))
from run_tetris_benchmark import evaluate, save, FILES
from src import app, terminal
from src.agent.cancellation import CancellationToken, cancellation_scope
import src.agent.loop as loop_module
import src.agent.retry as retry
from src.features.cost_tracker import CostTracker
from src.security.permission import Mode
from src.tools.registry import ToolRegistry


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("run", type=Path)
    args = parser.parse_args()
    run = args.run.resolve()
    if not run.is_relative_to(PROJECT / "benchmark_runs"):
        raise ValueError("Use a local benchmark run directory")
    original_report = json.loads((run / "report.json").read_text(encoding="utf-8"))
    output = run / ("resume-"+datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ"))
    output.mkdir()
    workspace = run / "workspace"
    before = {n: hashlib.sha256((workspace/n).read_bytes()).hexdigest() for n in FILES}
    cli = SimpleNamespace(workspace=workspace,log_dir=run/"logs",mode="auto",provider="deepseek",model=None,
        api_key=None,api_base=None,max_tokens=4096,resume=False,max_rounds=30,config=None,memory_dir=str(run/"memory"))
    retry.MAX_RETRIES = 3
    terminal.set_no_color()

    def once(**kwargs):
        engine = kwargs["engine"]
        engine._permissions.mode = Mode.AUTO
        tid = original_report["task_id"]
        resolutions = []
        for operation in engine._recovery.operations(tid):
            if operation["status"] != "unknown": continue
            command = json.loads(operation["arguments"])
            # Inspected script only exercises Tetris in memory and exits 1 on
            # the reproduced IndexError. Do not resolve any unrelated effect.
            if operation["tool"] != "run_shell" or command != {"command":"python test_rotate.py"} or "REPRODUCED CRASH" not in operation["result"]:
                raise RuntimeError("Unexpected uncertain operation: inspect it manually")
            engine._recovery.resolve(tid,operation["operation_id"],"applied")
            resolutions.append({"operation_id":operation["operation_id"],"resolution":"applied",
                "reason":"Observed completed reproduction command and its nonzero result; original script inspected. Do not replay as an unknown effect."})
        save(output/"resolutions.json",resolutions)
        allowed = {"read_file","list_files","search_files","glob","run_shell","todo_write","todo_update"}
        engine._tools = {k:v for k,v in engine._tools.items() if k in allowed}
        registry = ToolRegistry()
        for tool in engine._tools.values(): registry.register(tool)
        engine._tool_registry = registry
        loops, requests, tools, errors = [], [], [], []
        started = time.monotonic()
        budget = CancellationToken(deadline=started+240)
        original_call, original_stream = loop_module.call_model_with_retry, engine._provider.send_message_stream
        original_submit, original_run = engine.submit, engine.run
        before_usage = {row["id"] for row in engine._cost_tracker.rows()}
        def count_loop(**call):
            loops.append({"loop":len(loops)+1,"started_s":round(time.monotonic()-started,3)})
            print("RESUME_LOOP",len(loops),flush=True)
            yield from original_call(**call)
        def count_request(**call):
            if len(requests) >= 8: raise RuntimeError("Recovery benchmark request limit")
            row = {"request":len(requests)+1,"loop":len(loops),"complete":False}
            requests.append(row)
            begin = time.monotonic()
            from src.llm.provider import StreamEnd
            try:
                for event in original_stream(**call):
                    if isinstance(event,StreamEnd): row["complete"]=True
                    yield event
            except BaseException as exc:
                row["error"] = f"{type(exc).__name__}: {exc}"
                raise
            finally: row["seconds"]=round(time.monotonic()-begin,3)
        def events(user_input):
            for event in original_submit(user_input):
                if event[0] == "tool_result":
                    tools.append({"name":event[1],"arguments":event[2],"is_error":bool(getattr(event[3],"is_error",False)),"content":str(event[3])})
                elif event[0] == "error": errors.append(str(event[1]))
                yield event
        def verified_resume(instruction):
            return original_run(instruction+"\n本次恢复仅验证与收尾，不改代码。保留已保存修改。用 python ./test_rotate.py 重新运行已有断言测试（之前同名命令属于修复前的复现阶段，已审计为执行过，不能拿旧输出当当前验证）。按实际结果更新Todo，并总结结果；不要读取独立评测器。")
        with patch.object(loop_module,"call_model_with_retry",side_effect=count_loop), \
             patch.object(engine._provider,"send_message_stream",side_effect=count_request), \
             patch.object(engine,"submit",side_effect=events),patch.object(engine,"run",side_effect=verified_resume), \
             cancellation_scope(budget):
            try: answer = engine.resume_task(tid)
            except BaseException as exc:
                answer = None
                errors.append(f"{type(exc).__name__}: {exc}")
        seconds = round(time.monotonic()-started,3)
        budget.cancel()
        state = engine._task_store.get(tid)
        usage_rows = [row for row in engine._cost_tracker.rows() if row["id"] not in before_usage]
        for name in FILES:
            (output/"workspace").mkdir(exist_ok=True)
            shutil.copy2(workspace/name,output/"workspace"/name)
        evaluated = evaluate(output,"workspace")
        summary = {"task_id":tid,"status":state.status,"resume_loop_count":len(loops),
            "total_loops_including_first_attempt":original_report["main_loop_count"]+len(loops),
            "resume_requests":len(requests),"total_requests_including_first_attempt":original_report["sdk_http_create_calls"]+len(requests),
            "seconds":seconds,"requests":requests,"usage":CostTracker.summarize(usage_rows),"tools":tools,
            "answer":answer,"errors":errors,"evaluation":evaluated,
            "game_files_unchanged":before=={n:hashlib.sha256((workspace/n).read_bytes()).hexdigest() for n in FILES},
            "resolutions":resolutions,"trace":str(engine._trace.path),"retry_attempts":3}
        save(output/"task-state.json",asdict(state))
        save(output/"report.json",summary)
        print("RESUME_REPORT",json.dumps(summary,ensure_ascii=False),flush=True)
    with patch.object(app,"run_repl",side_effect=once),patch("sys.stdin.isatty",return_value=False): app.run(cli)


if __name__ == "__main__":main()
