"""Staged SQLite interruption + one real API recovery request, no write tools."""
import json
from pathlib import Path
import sys
import time
from types import SimpleNamespace

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from src.agent.loop import Engine
from src.features.task_state import TaskStore
from src.config import load_app_config
from src.llm.openai_provider import OpenAIProvider
from src.llm.rate_limit import APIRateLimiter
from src.security.permission import PermissionChecker


def main():
    directory=ROOT/"benchmark_runs"/"task-recovery"/str(int(time.time()))
    directory.mkdir(parents=True)
    db=directory/"tasks.sqlite3"
    old=TaskStore(db);manager=old.enable_recovery(directory,heartbeat=False)
    tid=old.create("计算2+3，只回答结果，不要修改文件",constraints=[{"kind":"semantic","text":"不要修改文件","source":"user"}])
    old_attempt=manager.begin(tid);old.update(tid,status="running")
    manager.checkpoint(tid,[{"role":"user","content":"计算2+3，只回答结果，不要修改文件"}],"openai")
    old.close()  # Stage owner loss; process hard-exit is covered by offline tests.
    cfg=load_app_config(SimpleNamespace())
    limiter=APIRateLimiter(directory/"api_limits.sqlite3",account=APIRateLimiter.account_key(cfg.base_url,cfg.api_key))
    provider=OpenAIProvider(cfg.model,cfg.api_key,cfg.base_url,rate_limiter=limiter)
    store=TaskStore(db)
    engine=Engine([],"",PermissionChecker(auto_approve=True),provider,model=cfg.model,max_tokens=128,
                  workspace_dir=directory,task_store=store)
    detected=engine._recovery.scan()
    result=engine.resume_task(tid)
    state=store.get(tid)
    report={"mode":"staged owner loss + actual API; no tools", "passed":tid in detected and state.status=="completed" and state.attempt_id!=old_attempt and result is not None and result.replace("**", "").strip().rstrip("。.") in {"5", "2 + 3 = 5", "2+3=5"},
        "task_id":tid,"status":state.status,"original_request":state.original_request,
        "constraints":state.constraints,"attempt_changed":state.attempt_id!=old_attempt,"answer":result,
        "requests":limiter._db.execute("SELECT COUNT(*) FROM api_reservations").fetchone()[0],
        "events":[e["kind"] for e in store.events(tid)]}
    (directory/"report.json").write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding="utf-8")
    store.close();limiter.close()
    print(json.dumps(report,ensure_ascii=False,indent=2))
    print("REPORT",directory/"report.json")
    return 0 if report["passed"] else 1


if __name__=="__main__":raise SystemExit(main())
