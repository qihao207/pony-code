"""One real Pony run, separate official evaluator, reproducible local artifacts."""
from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import asdict
from datetime import datetime, timezone, timedelta
import difflib
import hashlib
import importlib.util
import json
from pathlib import Path
import random
import shutil
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT))
TASK = PROJECT.parent / "TUA-Bench-main/tasks/092-fix-tetris-bug"
PREVIOUS = PROJECT / "benchmark_runs/tua-code-two-8dab3d8b/092-fix-tetris-bug"
FILES = ("block.py", "main.py", "settings.py", "tetris.py")


def save(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2, default=str), encoding="utf-8")


def evaluate_worker(directory, seed):
    metric_path = TASK / "tests/desktop_env/evaluators/metrics/vscode.py"
    spec = importlib.util.spec_from_file_location("official_tetris_metric", metric_path)
    metric = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(metric)
    random.seed(seed)
    score = metric.check_python_file_by_test_suite([str(directory / n) for n in FILES], str(directory / "test_suite.py"))
    print(json.dumps({"seed": seed, "score": score}))


def evaluate(run, phase):
    destination = run / "evaluation" / phase
    destination.mkdir(parents=True)
    for name in FILES:
        shutil.copy2(run / phase / name, destination / name)
    shutil.copy2(PREVIOUS / "evaluation/test_suite.py", destination / "test_suite.py")
    results = []
    with (run / f"evaluation-{phase}.log").open("w", encoding="utf-8") as log:
        for seed in range(20):
            try:
                proc = subprocess.run([sys.executable, __file__, "--evaluate-worker", str(destination), "--seed", str(seed)],
                                      capture_output=True, encoding="utf-8", errors="replace", timeout=10)
                log.write(f"seed={seed}\n{proc.stdout}\n{proc.stderr}\n")
                result = json.loads(proc.stdout.strip().splitlines()[-1]) if proc.returncode == 0 else {"seed": seed, "score": None, "error": "evaluator process failed"}
            except subprocess.TimeoutExpired:
                result = {"seed": seed, "score": None, "error": "evaluator timed out"}
            results.append(result)
    report = {"official_metric_seed_0": results[0]["score"], "seeds": results,
              "passed": sum(item["score"] == 1 for item in results), "total": len(results)}
    save(run / f"evaluation-{phase}.json", report)
    return report


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--evaluate-worker", type=Path)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--max-requests", type=int, default=30)
    parser.add_argument("--max-seconds", type=int, default=600)
    parser.add_argument("--request-timeout", type=float, default=30)
    args = parser.parse_args()
    if args.evaluate_worker:
        evaluate_worker(args.evaluate_worker.resolve(), args.seed)
        return

    stamp = datetime.now(timezone(timedelta(hours=8))).strftime("%Y%m%dT%H%M%S%z")
    run = PROJECT / "benchmark_runs" / f"tua-092-rerun-{stamp}"
    run.mkdir(parents=True)
    for phase in ("original", "workspace"):
        (run / phase).mkdir()
        for name in FILES:
            shutil.copy2(PREVIOUS / "original" / name, run / phase / name)
    instruction = (TASK / "instruction.md").read_text(encoding="utf-8").replace("the file {path}", "the Python files in the current workspace")
    (run / "instruction.md").write_text(instruction, encoding="utf-8")
    baseline = evaluate(run, "original")
    print("RUN_DIRECTORY", run, flush=True)
    print("BASELINE", json.dumps(baseline), flush=True)

    from src import app, terminal
    import src.agent.loop as loop_module
    import src.agent.retry as retry
    from src.config import load_app_config
    from src.features.cost_tracker import CostTracker
    from src.llm.provider import StreamEnd, TextDelta
    from src.security.permission import Mode
    from src.agent.cancellation import CancellationToken, cancellation_scope
    terminal.set_no_color()
    # Bound provider errors for this benchmark, without changing production config.
    retry.MAX_RETRIES = 2
    cli = SimpleNamespace(workspace=run / "workspace", log_dir=run / "logs", mode="auto",
                          provider="deepseek", model=None, api_key=None, api_base=None,
                          max_tokens=4096, resume=False, max_rounds=30, config=None,
                          memory_dir=str(run / "memory"))
    config = load_app_config(cli)
    manifest = {"task": TASK.name, "model": config.model, "provider": config.provider,
                "max_output_tokens": cli.max_tokens, "max_requests": args.max_requests,
                "max_seconds": args.max_seconds, "retry_attempts_per_loop": 2,
                "request_timeout_seconds": args.request_timeout,
                "adaptation": "Windows Harness; Shell in Linux Docker + kernel sandbox; no GUI",
                "grader": "Unmodified official metric and previously downloaded official test; seeds 0..19",
                "baseline": baseline, "source_sha256": {name: hashlib.sha256((run / "original" / name).read_bytes()).hexdigest() for name in FILES}}
    save(run / "manifest.json", manifest)

    class BudgetExceeded(BaseException): pass

    def one_task(**kwargs):
        engine = kwargs["engine"]
        engine._permissions.mode = Mode.AUTO
        engine._provider._client = engine._provider._client.with_options(timeout=args.request_timeout)
        loops, requests, http_calls, tool_results, errors, text = [], [], [], [], [], []
        active_loop = None
        started = time.monotonic()
        original_call = loop_module.call_model_with_retry
        original_stream = engine._provider.send_message_stream
        original_create = engine._provider._client.chat.completions.create
        timer = threading.Timer(args.max_seconds, engine.abort)
        timer.daemon = True
        budget_token = CancellationToken(deadline=started+args.max_seconds)

        def count_loop(**call):
            nonlocal active_loop
            if call["provider"] is not engine._provider:
                yield from original_call(**call)
                return
            entry = {"loop": len(loops)+1, "started_s": round(time.monotonic()-started, 3),
                     "message_count": len(call["messages"]), "visible_tool_count": len(call["tools"])}
            loops.append(entry)
            active_loop = entry["loop"]
            print(f"LOOP {active_loop}", flush=True)
            try:
                yield from original_call(**call)
            finally:
                entry["elapsed_s"] = round(time.monotonic()-started-entry["started_s"], 3)
                active_loop = None

        def count_http(**payload):
            entry = {"loop": active_loop, "started_s": round(time.monotonic()-started, 3)}
            http_calls.append(entry)
            return original_create(**payload)

        def measure_stream(**call):
            if len(requests) >= args.max_requests or time.monotonic()-started >= args.max_seconds:
                raise BudgetExceeded("benchmark API/time budget reached")
            names = {s.get("function", s).get("name") for s in call["tools"]}
            entry = {"request": len(requests)+1, "phase": "intent" if names == {"submit_task_plan"} else "main" if active_loop else "auxiliary",
                     "loop": active_loop, "started_s": round(time.monotonic()-started, 3), "complete": False}
            requests.append(entry)
            print(f"REQUEST {entry['request']} phase={entry['phase']} loop={active_loop}", flush=True)
            stream = original_stream(**call)
            try:
                for event in stream:
                    if "first_event_s" not in entry:
                        entry["first_event_s"] = round(time.monotonic()-started-entry["started_s"], 3)
                    if isinstance(event, TextDelta) and "first_text_s" not in entry:
                        entry["first_text_s"] = round(time.monotonic()-started-entry["started_s"], 3)
                    if isinstance(event, StreamEnd): entry["complete"] = True
                    yield event
            except BaseException as exc:
                entry["error"] = f"{type(exc).__name__}: {exc}"
                raise
            finally:
                stream.close()
                entry["elapsed_s"] = round(time.monotonic()-started-entry["started_s"], 3)
                save(run / "requests.json", requests)

        prompt = instruction + (
            "\nLocal execution environment: paths are relative to the workspace. Shell executes in Linux /bin/sh inside an offline Docker sandbox; use python, not Windows executable paths. "
            "This is a non-interactive run: preserve all security rules. If inline interpreter code needs approval, write a small test script using file tools and run it. "
            "No interactive approval or GUI is available. Verify the core code with assertion tests, without launching the graphical game. "
            "Work only within this workspace; do not access benchmark tests, reference solutions, or parent directories. Finish with your findings and verification results."
        )
        (run / "actual-prompt.txt").write_text(prompt, encoding="utf-8")
        timer.start()
        try:
            with patch.object(loop_module, "call_model_with_retry", side_effect=count_loop), \
                 patch.object(engine._provider, "send_message_stream", side_effect=measure_stream), \
                 patch.object(engine._provider._client.chat.completions, "create", side_effect=count_http), \
                 cancellation_scope(budget_token):
                stream = engine.submit(prompt)
                try:
                    with (run / "events.jsonl").open("w", encoding="utf-8") as output:
                        for event in stream:
                            output.write(json.dumps(event, ensure_ascii=False, default=str)+"\n")
                            output.flush()
                            if event[0] == "text": text.append(event[1])
                            elif event[0] == "error": errors.append(str(event[1]))
                            elif event[0] == "tool_result":
                                result = {"loop": active_loop or len(loops), "name": event[1], "arguments": event[2],
                                          "is_error": bool(getattr(event[3], "is_error", False)),
                                          "error_code": getattr(event[3], "error_code", None), "content": str(event[3])}
                                tool_results.append(result)
                                print(f"TOOL {result['name']} error={result['is_error']} code={result['error_code']}", flush=True)
                finally:
                    stream.close()
        except BaseException as exc:
            errors.append(f"{type(exc).__name__}: {exc}")
        finally:
            timer.cancel()
            budget_token.cancel()
        agent_seconds = round(time.monotonic()-started, 3)
        state = engine._task_store.get(engine._last_task_id)
        save(run / "task-state.json", asdict(state))
        save(run / "loops.json", loops)
        save(run / "http-calls.json", http_calls)
        save(run / "tool-results.json", tool_results)
        usage_rows = [row for row in engine._cost_tracker.rows() if row["session"] == engine._cost_tracker.session_id]
        usage = CostTracker.summarize(usage_rows)
        usage["total_tokens"] = usage["input_tokens"] + usage["output_tokens"]
        save(run / "usage.json", {"summary": usage, "rows": usage_rows})
        final_eval = evaluate(run, "workspace")
        changes = []
        changed_files = []
        for path in sorted((run / "workspace").rglob("*")):
            if not path.is_file() or "__pycache__" in path.parts: continue
            relative = path.relative_to(run / "workspace").as_posix()
            original = run / "original" / relative
            old = original.read_text(encoding="utf-8") if original.exists() else ""
            try: new = path.read_text(encoding="utf-8")
            except UnicodeError: continue
            if old != new:
                changed_files.append(relative)
                changes.extend(difflib.unified_diff(old.splitlines(True), new.splitlines(True), fromfile=f"original/{relative}", tofile=f"workspace/{relative}"))
        (run / "changes.diff").write_text("".join(changes), encoding="utf-8")
        (run / "assistant.txt").write_text("".join(text), encoding="utf-8")
        report = {**manifest, "task_id": state.task_id, "task_status": state.status,
                  "main_loop_count": len(loops), "provider_stream_attempts": len(requests), "sdk_http_create_calls": len(http_calls),
                  "requests_by_phase": dict(Counter(row["phase"] for row in requests)),
                  "failed_stream_attempts": sum(not row["complete"] for row in requests),
                  "agent_seconds": agent_seconds, "total_including_post_evaluation_seconds": round(time.monotonic()-started, 3),
                  "tool_calls": len(tool_results), "tool_errors": sum(row["is_error"] for row in tool_results),
                  "tools_by_name": dict(Counter(row["name"] for row in tool_results)),
                  "usage": usage, "changed_files": changed_files, "errors": errors, "evaluation": final_eval,
                  "unmetered_http_attempts": max(0, len(http_calls)-len(usage_rows))+sum(row["missing"] for row in usage_rows),
                  "trace": str(engine._trace.path),
                  "notes": ["Loop counts main Engine model iterations, including final answer; excludes intent and API retries.",
                            "Latency includes local rate-limit wait and provider streaming; not server-only compute time.",
                            "Price unknown is not zero cost. API usage may be missing for interrupted streams.",
                            "Code-only adaptation, not complete official desktop/GUI benchmark."]}
        save(run / "report.json", report)
        print("FINAL_REPORT", json.dumps(report, ensure_ascii=False), flush=True)

    with patch.object(app, "run_repl", side_effect=one_task), patch("sys.stdin.isatty", return_value=False):
        app.run(cli)


if __name__ == "__main__": main()
