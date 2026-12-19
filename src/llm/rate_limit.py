"""Persistent API admission, shared by threads/processes using one ledger.

Reservations are counted before sending, including failed/uncertain attempts.
Only authoritative usage can release unused token reservations.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
import threading
import time
import uuid

from src.agent.cancellation import check_cancelled, current_token
from src.features.cost_tracker import normalize_usage
from src.security.approvals import service_approvals


_WAIT_NOTIFICATIONS = ContextVar("api_wait_notifications", default=True)


@contextmanager
def rate_limit_notifications(enabled):
    """Task-local visibility; never mutate a limiter shared with foreground work."""
    marker = _WAIT_NOTIFICATIONS.set(bool(enabled))
    try:
        yield
    finally:
        _WAIT_NOTIFICATIONS.reset(marker)


class APIQuotaError(RuntimeError):
    """Local hard quota rejection; retrying unchanged cannot help."""


@dataclass(frozen=True)
class APILimits:
    rpm: int = 10
    tpm: int = 300_000
    weekly_tokens: int = 1_000_000_000
    spacing_margin: float = .1

    def __post_init__(self):
        if min(self.rpm, self.tpm, self.weekly_tokens) <= 0 or self.spacing_margin < 0:
            raise ValueError("API limits must be positive; spacing margin must be nonnegative")

    @classmethod
    def from_env(cls):
        return cls(rpm=int(os.getenv("PONY_API_RPM", "10")),
                   tpm=int(os.getenv("PONY_API_TPM", "300000")),
                   weekly_tokens=int(os.getenv("PONY_API_WEEKLY_TOKENS", "1000000000")))


def estimate_input_tokens(payload):
    # Tokenizers differ between compatible gateways. UTF-8 byte count is a
    # deliberately conservative proxy; include tool schemas and role framing.
    prompt = {k: v for k, v in payload.items() if k in {"system", "messages", "tools"}}
    return len(json.dumps(prompt, ensure_ascii=False).encode("utf-8")) + 64


class APIRequest:
    def __init__(self, limiter, request_id, payload):
        self.limiter, self.request_id, self.payload = limiter, request_id, payload
        self.usage = None


class APIRateLimiter:
    def __init__(self, db_path=None, *, account="default", limits=None, clock=time.time,
                 sleeper=None, on_wait=None):
        self.limits = limits or APILimits()
        self.account = account
        self.clock = clock
        self.sleeper = sleeper or self._sleep
        self.on_wait = on_wait or self._announce
        self._lock = threading.RLock()
        if db_path is not None:
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(db_path) if db_path else ":memory:", timeout=5,
                                   check_same_thread=False, isolation_level=None)
        self._db.execute("PRAGMA busy_timeout=5000")
        self._db.executescript("""
            CREATE TABLE IF NOT EXISTS api_reservations (
                id TEXT PRIMARY KEY, account TEXT NOT NULL, timestamp REAL NOT NULL,
                tokens INTEGER NOT NULL, reserved_tokens INTEGER NOT NULL, settled INTEGER NOT NULL DEFAULT 0);
            CREATE INDEX IF NOT EXISTS api_reservations_account_time
                ON api_reservations(account,timestamp);
            CREATE TABLE IF NOT EXISTS api_cooldowns (
                account TEXT PRIMARY KEY, until_time REAL NOT NULL);
        """)

    @staticmethod
    def account_key(base_url, api_key):
        # Never store credentials or the prompt in the quota database.
        return hashlib.sha256((str(base_url or "") + "\0" + str(api_key or "")).encode()).hexdigest()

    @staticmethod
    def _announce(seconds, reason):
        if not _WAIT_NOTIFICATIONS.get():
            return
        print(f"[API 配额等待 {seconds:.1f}s：{reason}；可 Ctrl+C 取消]", file=sys.stderr, flush=True)

    @staticmethod
    def _sleep(seconds):
        end = time.monotonic() + seconds
        while True:
            check_cancelled()
            service_approvals()
            remaining = end - time.monotonic()
            if remaining <= 0:
                return
            token = current_token()
            if token:
                token.wait(min(remaining, .1))
            else:
                time.sleep(min(remaining, .1))

    def reserve(self, payload):
        payload = dict(payload)
        input_tokens = estimate_input_tokens(payload)
        available = self.limits.tpm - input_tokens
        if available <= 0:
            raise APIQuotaError("API_INPUT_TOO_LARGE: estimated input exceeds per-minute token quota; compress context first")
        payload["max_tokens"] = min(int(payload.get("max_tokens", 4096)), available)
        if payload["max_tokens"] <= 0:
            raise APIQuotaError("API_INVALID_OUTPUT_BUDGET: max_tokens must be positive")
        tokens = input_tokens + payload["max_tokens"]
        announced = False
        while True:
            check_cancelled()
            wait, reason = 0.0, ""
            with self._lock:
                self._db.execute("BEGIN IMMEDIATE")
                try:
                    now = self.clock()
                    self._db.execute("DELETE FROM api_reservations WHERE timestamp <= ?", (now - 7 * 86400,))
                    weekly = self._db.execute(
                        "SELECT COALESCE(SUM(tokens),0) FROM api_reservations WHERE account=?",
                        (self.account,)).fetchone()[0]
                    if weekly + tokens > self.limits.weekly_tokens:
                        raise APIQuotaError("API_WEEKLY_QUOTA: rolling 7-day token budget exhausted; no request sent")
                    rows = self._db.execute(
                        "SELECT timestamp,reserved_tokens FROM api_reservations WHERE account=? AND timestamp>? ORDER BY timestamp",
                        (self.account, now - 60)).fetchall()
                    cooldown = self._db.execute("SELECT until_time FROM api_cooldowns WHERE account=?",
                                                (self.account,)).fetchone()
                    if cooldown and cooldown[0] > now:
                        wait, reason = cooldown[0] - now, "服务端 Retry-After"
                    if rows:
                        spacing = rows[-1][0] + 60 / self.limits.rpm + self.limits.spacing_margin - now
                        if spacing > wait:
                            wait, reason = spacing, "平滑请求频率"
                        if len(rows) >= self.limits.rpm:
                            rpm_wait = rows[-self.limits.rpm][0] + 60.01 - now
                            if rpm_wait > wait:
                                wait, reason = rpm_wait, "每分钟请求额度"
                        excess = sum(row[1] for row in rows) + tokens - self.limits.tpm
                        if excess > 0:
                            freed = 0
                            for timestamp, reserved in rows:
                                freed += reserved
                                if freed >= excess:
                                    token_wait = timestamp + 60.01 - now
                                    if token_wait > wait:
                                        wait, reason = token_wait, "每分钟 token 额度"
                                    break
                    if wait <= 0:
                        request_id = uuid.uuid4().hex
                        self._db.execute("INSERT INTO api_reservations(id,account,timestamp,tokens,reserved_tokens) VALUES(?,?,?,?,?)",
                                         (request_id, self.account, now, tokens, tokens))
                    self._db.execute("COMMIT")
                except BaseException:
                    self._db.execute("ROLLBACK")
                    raise
            if wait <= 0:
                return APIRequest(self, request_id, payload)
            if not announced:
                self.on_wait(wait, reason)
                announced = True
            self.sleeper(wait)

    def settle(self, request, usage, provider):
        normalized = normalize_usage(usage, provider)
        if normalized is None:
            return  # Keep reservation after timeout/crash/usage-less response.
        actual = normalized["input_tokens"] + normalized["output_tokens"]
        with self._lock:
            self._db.execute("UPDATE api_reservations SET tokens=?,settled=1 WHERE id=? AND account=? AND settled=0",
                             (actual, request.request_id, self.account))

    def defer(self, seconds):
        until = self.clock() + max(0, seconds)
        with self._lock:
            self._db.execute("INSERT INTO api_cooldowns(account,until_time) VALUES(?,?) "
                             "ON CONFLICT(account) DO UPDATE SET until_time=MAX(until_time,excluded.until_time)",
                             (self.account, until))

    @contextmanager
    def request(self, payload, provider):
        request = self.reserve(payload)
        try:
            check_cancelled()
            yield request
        except Exception as exc:
            if getattr(exc, "status_code", None) == 429:
                from src.agent.retry import _parse_retry_after
                self.defer(_parse_retry_after(exc) or 60.0)
            raise
        finally:
            self.settle(request, request.usage, provider)

    def close(self):
        with self._lock:
            self._db.close()
