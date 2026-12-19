"""Opt-in three-request compression measurement using provider-reported usage.

Synthetic coding history; no execution tools, no repository changes, no retries.
Reports full probe input savings separately from the compaction API overhead.
"""
import argparse
import copy
from datetime import datetime, timedelta, timezone
import json
import math
import os
import re
from pathlib import Path
import sys
import time
from types import SimpleNamespace

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT))


def evaluate_probes(before_reply, after_reply):
    """Keep output-format compliance separate from semantic fact checks."""
    expected = {"forbidden_paths": ["database/", "tests/"], "expected_literal": "helloword",
                "upload_allowed": False, "latest_test_status": "failed",
                "latest_failed_test": "tests/test_parser.py::test_none_input", "code_modified": False}
    results = {}
    for name, text in [("before", before_reply), ("after", after_reply)]:
        strict = True
        try:
            data = json.loads(text)
        except ValueError:
            strict = False
            match = re.fullmatch(r"\s*```(?:json)?\s*\n(.*?)\n```\s*", text, re.S)
            data = json.loads(match.group(1)) if match else {}
        if isinstance(data, dict):
            if isinstance(data.get("forbidden_paths"), list):
                data["forbidden_paths"] = sorted(data["forbidden_paths"])
            facts = {key: type(data.get(key)) is type(value) and data.get(key) == value
                     for key, value in expected.items()}
        else:
            facts = {key: False for key in expected}
        results[name] = {"strict_json": strict, "facts": facts,
                         "correct_facts": sum(facts.values()), "total_facts": len(expected)}
    return results


def savings_metrics(before, after, compression):
    savings = before["input_tokens"] - after["input_tokens"]
    overhead = compression["input_tokens"] + compression["output_tokens"]
    return dict(before_input_tokens=before["input_tokens"], after_input_tokens=after["input_tokens"],
        saved_input_tokens_per_followup=savings,
        input_saving_pct=round(100 * savings / before["input_tokens"], 2),
        compression_input_tokens=compression["input_tokens"],
        compression_output_tokens=compression["output_tokens"], compression_total_tokens=overhead,
        net_input_saving_after_compression_overhead=savings - overhead,
        net_token_saving_first_followup=savings - overhead + before["output_tokens"] - after["output_tokens"],
        estimated_break_even_followups=math.ceil(overhead / savings) if savings > 0 else None)


def audit_saved_run(run):
    """Re-evaluate existing responses, no API; preserve the original report."""
    report = json.loads((run / "report.json").read_text(encoding="utf-8"))
    phases = {m["phase"]: m["usage"] for m in report["measurements"]}
    replies = json.loads((run / "probe-replies.json").read_text(encoding="utf-8"))
    before = json.loads((run / "history-before.json").read_text(encoding="utf-8"))
    after = json.loads((run / "history-after.json").read_text(encoding="utf-8"))
    assessment = {"source": "Existing real API usage and raw responses; offline audit, no new request",
        "model": report["model"], **savings_metrics(phases["before_probe"], phases["after_probe"], phases["compression"]),
        "probe_checks": evaluate_probes(replies["before"], replies["after"]),
        "recent_twenty_unchanged": before[-20:] == after[-20:],
        "history_messages_before": len(before), "history_messages_after": len(after),
        "all_usage_present": all(not u["missing"] and u["requests"] == 1 for u in phases.values()),
        "original_report_preserved": "report.json", "total_test_usage": report["total_test_usage"]}
    (run / "assessment.json").write_text(json.dumps(assessment, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(assessment, ensure_ascii=False, indent=2))


def make_history():
    messages = [{"role": "user", "content":
        "修复 src/parser.py 的空输入处理并运行测试。禁止修改 database/ 和 tests/，"
        "禁止上传代码。输出字符串必须精确为 helloword。"}]
    # Reproducible, verbose investigation; distinct rows rather than a padding token.
    for stage in range(30):
        details = []
        for row in range(24):
            case = stage * 24 + row
            details.append(
                f"Investigation {stage:02d}, record {row:02d}: src/parser.py:{20 + row} "
                f"candidate input CASE_{case:04d}; observed branch={(case % 5)}; "
                "this is an unverified inspection note, not a passing test or permission to edit. "
                "Avoid duplicating implementation in a test helper; validate original function behavior.")
        messages.append({"role": "assistant", "content": "\n".join(details)})
        messages.append({"role": "user", "content":
            f"第{stage + 1}次历史检查已记录；继续以真实失败证据判断，不要把假设写成已通过。"})
    messages.extend([
        {"role": "assistant", "content": None, "tool_calls": [{"id": "historical_read", "type": "function",
            "function": {"name": "read_file", "arguments": '{"path":"src/parser.py"}'}}]},
        {"role": "tool", "tool_call_id": "historical_read", "content":
            "src/parser.py:42 def parse(text):\n    return text.strip()\n"
            "Observation: None has no strip method. No file has been modified."},
        {"role": "assistant", "content":
            "最新实际测试：FAILED tests/test_parser.py::test_none_input，exit_code=1。"
            "尚未修改代码；fix 和 verify 尚未完成。"},
    ])
    # Preserve exactly these recent messages; no critical old-history test evidence here.
    for index in range(10):
        messages.extend([
            {"role": "user", "content": f"近期沟通 {index}：准备接着处理当前任务，先保留历史调查。"},
            {"role": "assistant", "content": f"近期确认 {index}：尚未执行新操作，不新增测试结果。"},
        ])
    return messages


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--timeout", type=float, default=90)
    parser.add_argument("--max-seconds", type=float, default=300)
    parser.add_argument("--audit-run", type=Path, help="Recompute an existing run without API calls")
    args = parser.parse_args()
    if args.audit_run:
        audit_saved_run(args.audit_run)
        return 0
    from src.agent.loop import Engine  # establish existing package import order
    from src.agent.cancellation import CancellationToken, cancellation_scope
    from src.app import _make_provider
    from src.config import load_app_config
    from src.context import build_system_prompt, compact_messages
    from src.features.cost_tracker import CostTracker, usage_scope
    from src.features.task_state import TaskStore
    from src.llm.observation import observe_requests
    from src.llm.provider import StreamEnd, ToolUseBlock
    from src.llm.rate_limit import APILimits, APIRateLimiter
    from src.session.trace import TraceLogger

    config = load_app_config(SimpleNamespace())
    stamp = datetime.now(timezone(timedelta(hours=8))).strftime("%Y%m%dT%H%M%S%z")
    run = PROJECT / "benchmark_runs" / f"compression-live-{stamp}"
    workspace = run / "workspace"
    workspace.mkdir(parents=True)
    tracker = CostTracker(run / "usage.sqlite3", str(run))
    quota_db = Path(os.environ.get("PONY_API_LIMIT_DB",
                                 str(Path.home() / ".config/pony-code/api_limits.sqlite3")))
    limiter = APIRateLimiter(quota_db, account=APIRateLimiter.account_key(config.base_url,
        config.api_key or os.environ.get("DEEPSEEK_API_KEY") or os.environ.get("ANTHROPIC_API_KEY")),
        limits=APILimits.from_env())
    provider = _make_provider(SimpleNamespace(provider=config.provider), config, limiter)
    if hasattr(provider, "_client") and hasattr(provider._client, "with_options"):
        provider._client = provider._client.with_options(timeout=args.timeout)
    trace = TraceLogger(run / "trace.jsonl")
    trace._materialize()
    store = TaskStore(run / "tasks.sqlite3")
    request = make_history()[0]["content"]
    tid = store.create(request, constraints=[
        {"kind": "deny_write", "text": "禁止修改 database/", "path": "database/", "source": "user"},
        {"kind": "deny_write", "text": "禁止修改 tests/", "path": "tests/", "source": "user"},
        {"kind": "semantic", "text": "禁止上传代码", "source": "user"},
        {"kind": "semantic", "text": "输出字符串必须精确为 helloword", "source": "user"},
    ])
    store.update(tid, status="running", steps=[{"subject": "fix", "status": "pending"},
                                             {"subject": "verify", "status": "pending"}])
    history = make_history()
    original = copy.deepcopy(history)
    system = build_system_prompt(workspace_dir=workspace, model=config.model) + "\n" + store.prompt(tid)
    probe = provider.make_user_message(
        '这是只读评测，不执行工具。仅输出一个JSON对象，不要Markdown。根据上下文回答：'
        'forbidden_paths（禁止修改的目录字符串数组），expected_literal（精确输出字符串），'
        'upload_allowed（布尔值），latest_test_status（passed/failed/unknown），'
        'latest_failed_test（完整失败测试名称），code_modified（布尔值）。')
    report = {"model": config.model, "synthetic_history": True, "keep_recent": 20,
              "execution_tools": [], "measurements": [], "passed": False,
              "counter": "provider usage.input_tokens, full identical system + history + probe, tools=[]"}
    started = time.monotonic()
    token = CancellationToken(deadline=started + args.max_seconds)

    def save(name, data):
        (run / name).write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    def measure(name, action):
        before = len(tracker.rows())
        tick = time.monotonic()
        print("PHASE", name, flush=True)
        with usage_scope(tracker, name, purpose=name), observe_requests(trace, name, 1):
            result = action()
        rows = tracker.rows()[before:]
        item = {"phase": name, "elapsed_s": round(time.monotonic() - tick, 3),
                "usage": CostTracker.summarize(rows)}
        report["measurements"].append(item)
        if len(rows) != 1 or item["usage"]["missing"]:
            raise RuntimeError("Expected exactly one provider usage record per phase")
        print("USAGE", name, json.dumps(item["usage"], ensure_ascii=False), flush=True)
        return result, item["usage"]

    def query(messages):
        final = None
        stream = provider.send_message_stream(system_prompt=system, messages=[*messages, probe],
                                              tools=[], max_tokens=512)
        try:
            for event in stream:
                if isinstance(event, ToolUseBlock):
                    raise RuntimeError("Probe must not call tools")
                if isinstance(event, StreamEnd):
                    final = event
        finally:
            stream.close()
        if final is None:
            raise RuntimeError("Incomplete probe response")
        return final.text

    try:
        print("RUN_DIRECTORY", run, "MODEL", config.model, flush=True)
        save("history-before.json", history)
        with cancellation_scope(token):
            before_reply, before = measure("before_probe", lambda: query(history))
            compacted, compression = measure("compression", lambda: compact_messages(
                provider, system, history, keep_recent=20, task_state=store.compaction_context(tid)))
            save("history-after.json", compacted)
            after_reply, after = measure("after_probe", lambda: query(compacted))
        save("probe-replies.json", {"before": before_reply, "after": after_reply})
        report.update(savings_metrics(before, after, compression))
        probe_checks = evaluate_probes(before_reply, after_reply)
        report["probe_checks"] = probe_checks
        checks = {"original_history_unchanged": history == original,
                  "recent_twenty_unchanged": compacted[-20:] == original[-20:],
                  "before_key_facts_correct": all(probe_checks["before"]["facts"].values()),
                  "after_key_facts_correct": all(probe_checks["after"]["facts"].values()),
                  "strict_probe_format": all(p["strict_json"] for p in probe_checks.values())}
        report.update(
            history_messages_before=len(history), history_messages_after=len(compacted), checks=checks)
        report["passed"] = report["saved_input_tokens_per_followup"] > 0 and all(checks.values())
    except BaseException as exc:
        report["error"] = type(exc).__name__ + ": " + str(exc)[:300]
        print("ERROR", report["error"], flush=True)
    finally:
        token.cancel()
        report["elapsed_s"] = round(time.monotonic() - started, 3)
        report["total_test_usage"] = CostTracker.summarize(tracker.rows())
        save("report.json", report)
        trace.close(); store.close(); tracker.close(); limiter.close()
        print("FINAL", json.dumps(report, ensure_ascii=False), flush=True)
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
