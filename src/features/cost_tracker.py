"""Persistent per-session API usage. Prices are estimates, never account bills."""
from __future__ import annotations

import re
import sqlite3
import threading
import uuid
import warnings
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


_ACTIVE: ContextVar[CostTracker | None] = ContextVar("usage_tracker", default=None)
_USAGE_PURPOSE = ContextVar("usage_purpose", default=None)

# Standard global USD / million tokens: input, output, cache read, 5m/1h write.
# Checked 2026-09-27: https://platform.claude.com/docs/en/about-claude/pricing
_CLAUDE = {
    "claude-opus-4-6": (5, 25), "claude-opus-4-5": (5, 25),
    "claude-opus-4-1": (15, 75), "claude-opus-4": (15, 75),
    "claude-sonnet-4-6": (3, 15), "claude-sonnet-4-5": (3, 15),
    "claude-sonnet-4": (3, 15), "claude-haiku-4-5": (1, 5),
    "claude-3-5-haiku": (0.8, 4),
}
# CNY / million: off-peak input, output, cache read. Peak prices are 2x.
# Use a range rather than guessing holidays, request timing or negotiated rates.
# https://api-docs.deepseek.com/zh-cn/quick_start/pricing/ (2026-09-27)
_DEEPSEEK = {
    "deepseek-flash": (1, 4, 0.02), "deepseek-v4-flash": (1, 4, 0.02),
    "deepseek-v4-flash-vision-exp": (1, 4, 0.02),
    "deepseek-v4-pro": (4.5, 13.5, 0.15),
}


def _value(obj: Any, key: str, default: Any = 0) -> Any:
    return obj.get(key, default) if isinstance(obj, dict) else getattr(obj, key, default)


def normalize_usage(raw: Any, provider: str) -> dict[str, int] | None:
    if raw is None:
        return None
    def number(key, obj=raw):
        value = _value(obj, key)
        return max(0, int(value)) if isinstance(value, (int, float)) else 0
    if provider == "anthropic":
        if _value(raw, "input_tokens", None) is None or _value(raw, "output_tokens", None) is None:
            return None
        read = number("cache_read_input_tokens")
        write = number("cache_creation_input_tokens")
        hour = min(write, number("ephemeral_1h_input_tokens", _value(raw, "cache_creation", {})))
        return dict(input_tokens=number("input_tokens") + read + write,
                    output_tokens=number("output_tokens"), cache_read=read,
                    cache_write=write, cache_write_1h=hour)
    if _value(raw, "prompt_tokens", None) is None or _value(raw, "completion_tokens", None) is None:
        return None
    total = number("prompt_tokens")
    read = number("prompt_cache_hit_tokens") if _value(raw, "prompt_cache_hit_tokens", None) is not None else number(
        "cached_tokens", _value(raw, "prompt_tokens_details", {}))
    return dict(input_tokens=total, output_tokens=number("completion_tokens"),
                cache_read=min(read, total), cache_write=0, cache_write_1h=0)


def estimate_cost(model: str, usage: dict[str, int] | None) -> tuple[str, float, float] | None:
    if usage is None:
        return None
    # Match exact IDs or dated revisions, never arbitrary similarly named models.
    def matches(prefix):
        return re.fullmatch(re.escape(prefix) + r"(?:-\d{8})?", model.lower()) is not None
    uncached = max(0, usage["input_tokens"] - usage["cache_read"] - usage["cache_write"])
    for name, (inp, out) in _CLAUDE.items():
        if matches(name):
            cost = (uncached * inp + usage["output_tokens"] * out + usage["cache_read"] * inp * 0.1
                    + (usage["cache_write"] - usage["cache_write_1h"]) * inp * 1.25
                    + usage["cache_write_1h"] * inp * 2) / 1_000_000
            return "USD", cost, cost
    for name, (inp, out, cached) in _DEEPSEEK.items():
        if matches(name):
            cost = (uncached * inp + usage["output_tokens"] * out + usage["cache_read"] * cached) / 1_000_000
            return "CNY", cost, cost * 2
    return None


class _Ledger:
    def __init__(self, path: Path | None):
        if path is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.error = ""
        self.db = sqlite3.connect(str(path) if path else ":memory:", timeout=30, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("""CREATE TABLE IF NOT EXISTS usage (
            id TEXT PRIMARY KEY, timestamp TEXT, session TEXT, title TEXT, model TEXT,
            purpose TEXT, input_tokens INTEGER, output_tokens INTEGER,
            cache_read INTEGER, cache_write INTEGER, missing INTEGER,
            currency TEXT, cost_low REAL, cost_high REAL)""")
        self.db.commit()


class CostTracker:
    def __init__(self, db_path: Path | None = None, session_id: str = "", *, _ledger=None):
        self._ledger = _ledger or _Ledger(db_path)
        self.session_id = session_id or "unsaved-" + uuid.uuid4().hex
        self.title = ""

    def for_session(self, session_id: str) -> CostTracker:
        return CostTracker(session_id=session_id, _ledger=self._ledger)

    @contextmanager
    def scope(self, title: str = ""):
        if title and not self.title:
            self.title = title.splitlines()[0][:80]
        token = _ACTIVE.set(self)
        try:
            yield
        finally:
            _ACTIVE.reset(token)

    def add_usage(self, model: str, usage: dict[str, int] | None, *, purpose="chat") -> None:
        price = estimate_cost(model, usage)
        u = usage or {}
        with self._ledger.lock, self._ledger.db:
            self._ledger.db.execute("INSERT INTO usage VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (
                uuid.uuid4().hex, datetime.now(timezone.utc).isoformat(), self.session_id, self.title,
                model, purpose, u.get("input_tokens", 0), u.get("output_tokens", 0),
                u.get("cache_read", 0), u.get("cache_write", 0), int(usage is None),
                price[0] if price else None, price[1] if price else None, price[2] if price else None,
            ))

    def rows(self):
        with self._ledger.lock:
            return [dict(row) for row in self._ledger.db.execute("SELECT * FROM usage ORDER BY timestamp, rowid")]

    @staticmethod
    def summarize(rows):
        totals = {key: sum(row[key] for row in rows) for key in
                  ("input_tokens", "output_tokens", "cache_read", "cache_write", "missing")}
        totals.update(requests=len(rows), unknown=sum(row["currency"] is None and not row["missing"] for row in rows))
        totals["costs"] = {}
        for row in rows:
            if row["currency"]:
                pair = totals["costs"].setdefault(row["currency"], [0.0, 0.0])
                pair[0] += row["cost_low"]
                pair[1] += row["cost_high"]
        return totals

    @staticmethod
    def _format(summary):
        costs = " + ".join(f"{currency} {low:.6f}" + (f"–{high:.6f}" if high != low else "")
                           for currency, (low, high) in sorted(summary["costs"].items())) or "暂无可估算费用"
        return (f"输入 {summary['input_tokens']:,} / 输出 {summary['output_tokens']:,} / "
                f"总 token {summary['input_tokens'] + summary['output_tokens']:,} | "
                f"缓存读 {summary['cache_read']:,} / 写 {summary['cache_write']:,} | "
                f"请求 {summary['requests']} | 估算 {costs} | "
                f"用量缺失 {summary['missing']} / 价格未知 {summary['unknown']}")

    def format_cost(self):
        return self._format(self.summarize([r for r in self.rows() if r["session"] == self.session_id]))

    def report(self):
        rows = self.rows()
        lines = ["用量统计（当前日志目录内，启用统计以来）", "总计：" + self._format(self.summarize(rows)),
                 "当前会话：" + self._format(self.summarize([r for r in rows if r["session"] == self.session_id])),
                 "各会话："]
        groups = {}
        for row in rows:
            groups.setdefault(row["session"], []).append(row)
        for session, group in groups.items():
            title = " ".join(group[0]["title"].split())
            models = ", ".join(sorted({row["model"] for row in group}))
            lines.append(f"{'*' if session == self.session_id else '-'} {Path(session).stem} {title}\n  "
                         + self._format(self.summarize(group)) + f"\n  模型：{models}")
        if not groups:
            lines.append("  暂无用量记录；旧会话没有历史用量，无法回填。")
        lines.append("输入已含缓存 token，不重复相加。费用为标准 token 估算；CNY 区间为闲时至高峰价。")
        lines.append("含压缩与子 agent 请求；缺失 usage 的请求无法精确计量，旧记录不回填。")
        if self._ledger.error:
            lines.append("统计写入失败，数据可能不完整：" + self._ledger.error)
        return "\n".join(lines)

    def close(self):
        with self._ledger.lock:
            self._ledger.db.close()


@contextmanager
def usage_scope(tracker: CostTracker | None, title: str = "", purpose: str | None = None):
    marker = _USAGE_PURPOSE.set(purpose) if purpose is not None else None
    try:
        if tracker is None:
            yield
        else:
            with tracker.scope(title):
                yield
    finally:
        if marker is not None: _USAGE_PURPOSE.reset(marker)


def record_api_usage(model: str, raw: Any, provider: str, purpose="chat") -> None:
    tracker = _ACTIVE.get()
    if tracker is None:
        return
    try:
        tracker.add_usage(model, normalize_usage(raw, provider), purpose=(_USAGE_PURPOSE.get() or purpose) if purpose == "chat" else purpose)
    except (OSError, sqlite3.Error) as exc:
        # Accounting errors must not cause a successful API request to be retried.
        if not tracker._ledger.error:
            warnings.warn(f"用量统计写入失败: {exc}", RuntimeWarning)
        tracker._ledger.error = str(exc)
