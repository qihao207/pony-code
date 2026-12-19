"""Two tiny real requests to verify shared provider-level pacing.

Uses configured credentials without printing them. No tools or file mutations.
"""
import json
from pathlib import Path
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from src.config import load_app_config
from src.agent.cancellation import CancellationToken, cancellation_scope
from src.llm.openai_provider import OpenAIProvider
from src.llm.rate_limit import APILimits, APIRateLimiter


def main():
    cfg = load_app_config(SimpleNamespace())
    directory = ROOT / "benchmark_runs" / "api-rate-limit" / str(int(time.time()))
    directory.mkdir(parents=True)
    notices = []
    limiter = APIRateLimiter(directory / "api_limits.sqlite3", limits=APILimits(),
        account=APIRateLimiter.account_key(cfg.base_url, cfg.api_key),
        on_wait=lambda seconds, reason: notices.append({"seconds": seconds, "reason": reason}))
    token = CancellationToken()
    barrier = threading.Barrier(2)
    def request(index):
        provider = OpenAIProvider(cfg.model, cfg.api_key, cfg.base_url, rate_limiter=limiter)
        barrier.wait(5)
        with cancellation_scope(token):
            try:
                events = list(provider.send_message_stream("Reply concisely.",
                    [{"role": "user", "content": "Reply only OK."}], [], max_tokens=128))
                return {"index": index, "ok": True, "answer": events[-1].text}
            except Exception as exc:
                return {"index": index, "ok": False, "error_type": type(exc).__name__,
                        "http_status": getattr(exc, "status_code", None)}
    pool = ThreadPoolExecutor(2)
    start = time.monotonic()
    try:
        futures = [pool.submit(request, i) for i in range(2)]
        results = [f.result() for f in futures]
    finally:
        token.cancel()
        pool.shutdown(wait=True, cancel_futures=True)
    rows = limiter._db.execute("SELECT timestamp,tokens,reserved_tokens,settled FROM api_reservations ORDER BY timestamp").fetchall()
    gap = rows[1][0] - rows[0][0] if len(rows) == 2 else None
    report = {"requests": len(rows), "results": results, "seconds": round(time.monotonic() - start, 2),
        "start_gap_seconds": gap, "minimum_gap_seconds": 6.1,
        "passed": all(r["ok"] for r in results) and gap is not None and gap >= 6.09,
        "waits": notices, "reservations": rows}
    (directory / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    limiter.close()
    print(json.dumps(report, ensure_ascii=False, indent=2))
    print("REPORT", directory / "report.json")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
