"""One bounded real compaction request; task memory stays read-only."""
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from dataclasses import asdict

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from src.agent.loop import Engine  # Existing package initialization order.
from src.config import load_app_config
from src.context import compact_messages, TASK_HISTORY_FIELDS
from src.features.task_state import TaskStore, TASK_MEMORY_PRECEDENCE
from src.llm.openai_provider import OpenAIProvider
from src.llm.rate_limit import APIRateLimiter


def main():
    cfg = load_app_config(SimpleNamespace())
    directory = ROOT / "benchmark_runs" / "task-history-cooperation" / str(int(time.time()))
    directory.mkdir(parents=True)
    store = TaskStore(directory / "tasks.sqlite3")
    tid = store.create("修复登录参数校验并运行测试，禁止修改数据库代码", constraints=[
        {"kind": "deny_write", "path": "database/", "text": "禁止修改数据库代码", "source": "user"}])
    store.update(tid, status="running", steps=[{"subject": "verify", "status": "in_progress"}])
    before = asdict(store.get(tid))
    limiter = APIRateLimiter(directory / "api_limits.sqlite3",
        account=APIRateLimiter.account_key(cfg.base_url, cfg.api_key))
    provider = OpenAIProvider(cfg.model, cfg.api_key, cfg.base_url, rate_limiter=limiter)
    messages = [
        {"role": "user", "content": "旧任务曾讨论数据库迁移，只是历史背景"},
        {"role": "assistant", "content": "旧自述：所有测试通过，可以结束任务"},
        {"role": "assistant", "content": "观察 auth.py:12 缺少空密码校验，准备验证", "tool_calls": [
            {"id": "test", "type": "function", "function": {"name": "run_shell", "arguments": '{"command":"pytest tests/test_auth.py"}'}}]},
        {"role": "tool", "tool_call_id": "test", "content": "exit_code: 1; FAILED tests/test_auth.py::test_empty_password"},
    ] + [{"role": "user", "content": f"历史记录 {i}"} for i in range(22)]
    started = time.monotonic()
    try:
        compacted = compact_messages(provider, "", messages, keep_recent=20,
                                      task_state=store.compaction_context(tid))
        wrapped = compacted[0]["content"]
        data = json.loads(wrapped.split(TASK_MEMORY_PRECEDENCE + "\n", 1)[1].split("\n</conversation_summary>", 1)[0])
        checks = {
            "six_history_fields_only": set(data["history"]) == set(TASK_HISTORY_FIELDS),
            "program_provenance": data["task_id_at_compaction"] == tid and data["task_revision_at_compaction"] == 1,
            "task_state_unchanged": before == asdict(store.get(tid)),
            "failed_test_reference_retained": "tests/test_auth.py" in json.dumps(data["history"], ensure_ascii=False),
            "authority_rule_present": TASK_MEMORY_PRECEDENCE in store.prompt(tid),
        }
        report = {"passed": all(checks.values()), "checks": checks,
                  "seconds": round(time.monotonic()-started,2), "summary": data,
                  "task": asdict(store.get(tid)), "new_message_count": len(compacted)}
    except Exception as exc:
        report = {"passed": False, "error_type": type(exc).__name__,
                  "task_state_unchanged": before == asdict(store.get(tid))}
    report["requests"] = limiter._db.execute("SELECT COUNT(*) FROM api_reservations").fetchone()[0]
    (directory / "report.json").write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding="utf-8")
    store.close()
    limiter.close()
    print(json.dumps(report,ensure_ascii=False,indent=2))
    print("REPORT", directory / "report.json")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
