"""Offline usage accounting, persistence, command and real-provider regressions."""
import io
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch

import pytest

from src.features.cost_tracker import CostTracker, estimate_cost, normalize_usage, record_api_usage
from test_fix_verify import CapturedSDK


RAW_OPENAI = {"prompt_tokens": 100, "completion_tokens": 30,
              "prompt_tokens_details": {"cached_tokens": 20}}
RAW_ANTHROPIC = {"input_tokens": 100, "output_tokens": 30, "cache_read_input_tokens": 20,
                 "cache_creation_input_tokens": 10,
                 "cache_creation": {"ephemeral_1h_input_tokens": 4, "ephemeral_5m_input_tokens": 6}}


def test_equal_timestamp_uses_insertion_order_for_session_title(tmp_path):
    cost = CostTracker(tmp_path / "order.sqlite3", "session")
    try:
        with cost.scope("first question"):
            record_api_usage("unknown", RAW_OPENAI, "openai")
        with cost.scope("continued"):
            record_api_usage("unknown", RAW_OPENAI, "openai")
        cost._ledger.db.execute("UPDATE usage SET timestamp='2026-01-01', id=CASE WHEN rowid=1 THEN 'z' ELSE 'a' END")
        cost._ledger.db.commit()
        assert [r["id"] for r in cost.rows()] == ["z", "a"]
        assert "first question" in cost.report()
    finally:
        cost.close()


@pytest.fixture(autouse=True)
def offline():
    with patch("socket.socket.connect", side_effect=AssertionError("Network forbidden")):
        yield


class UsageSDK(CapturedSDK):
    def create(self, **kwargs):
        response = super().create(**kwargs)
        if kwargs.get("stream"):
            return iter([*response, NS(choices=[], usage=NS(**RAW_OPENAI))])
        response.usage = NS(**(RAW_OPENAI if self.kind == "openai" else RAW_ANTHROPIC))
        return response

    def stream(self, **kwargs):
        stream = super().stream(**kwargs)
        final = stream.get_final_message()
        final.usage = NS(**RAW_ANTHROPIC)
        stream.get_final_message = lambda: final
        return stream


def tracker(tmp_path, session="one"):
    return CostTracker(tmp_path / "usage.sqlite3", str(tmp_path / f"session-{session}.jsonl"))


def engine_for(provider, cost, ws):
    from src.agent.loop import Engine
    from src.security.permission import PermissionChecker
    from src.tools.registry import ToolRegistry
    from src.tools.file_tools import ReadFile
    registry = ToolRegistry()
    registry.register(ReadFile(ws))
    return Engine(list(registry.values()), "test", PermissionChecker(auto_approve=True), provider,
                  model=provider.model, cost_tracker=cost, tool_registry=registry, workspace_dir=ws)


def test_normalization_and_cache_pricing():
    oa = normalize_usage(RAW_OPENAI, "openai")
    assert oa["input_tokens"] == 100 and oa["cache_read"] == 20
    ds = normalize_usage({**RAW_OPENAI, "prompt_cache_hit_tokens": 25}, "openai")
    assert ds["cache_read"] == 25
    an = normalize_usage(RAW_ANTHROPIC, "anthropic")
    assert an["input_tokens"] == 130 and an["cache_write_1h"] == 4
    currency, low, high = estimate_cost("claude-sonnet-4-6", an)
    assert currency == "USD" and low == high
    assert low == pytest.approx((100 * 3 + 30 * 15 + 20 * .3 + 6 * 3.75 + 4 * 6) / 1_000_000)
    currency, low, high = estimate_cost("deepseek-v4-flash", ds)
    assert currency == "CNY" and high == low * 2
    assert low == pytest.approx((75 + 30 * 4 + 25 * .02) / 1_000_000)
    assert estimate_cost("claude-opus-4-unknown", an) is None
    assert estimate_cost("custom-model", oa) is None
    assert normalize_usage(None, "openai") is None
    assert normalize_usage({}, "anthropic") is None


@pytest.mark.parametrize("kind", ["openai", "anthropic"])
def test_all_provider_paths_count_exactly_once(tmp_path, kind):
    cost = tracker(tmp_path)
    sdk = UsageSDK(kind)
    provider = sdk.provider()
    provider.model = "deepseek-v4-flash" if kind == "openai" else "claude-sonnet-4-6"
    with cost.scope("first question"):
        assert provider.send_message("s", [], []).text == "done"
        assert list(provider.send_message_stream("s", [], []))[-1].text == "done"
        assert provider.compact("s", []) == "SUMMARY"
    rows = cost.rows()
    # Requests can share a timestamp; UUID tie-breaking is not request order.
    assert len(rows) == 3 and sorted(r["purpose"] for r in rows) == ["chat", "chat", "compact"]
    assert sum(r["output_tokens"] for r in rows) == 90
    assert sum(r["input_tokens"] for r in rows) == (300 if kind == "openai" else 390)
    assert all(r["missing"] == 0 for r in rows)
    if kind == "openai":
        assert sdk.calls[0][1]["stream_options"] == {"include_usage": True}
    cost.close()


@pytest.mark.parametrize("kind", ["openai", "anthropic"])
def test_absent_usage_is_explicitly_unknown(tmp_path, kind):
    cost = tracker(tmp_path)
    provider = CapturedSDK(kind).provider()
    with cost.scope():
        list(provider.send_message_stream("s", [], []))
    summary = cost.summarize(cost.rows())
    assert summary["requests"] == 1 and summary["missing"] == 1
    assert summary["costs"] == {}
    assert "用量缺失 1" in cost.report()
    cost.close()


def test_persistence_resume_session_isolation_and_currencies(tmp_path):
    one = tracker(tmp_path)
    two_path = str(tmp_path / "session-two.jsonl")
    two = one.for_session(two_path)
    with one.scope("question one"):
        record_api_usage("deepseek-v4-flash", RAW_OPENAI, "openai")
    with two.scope("question two"):
        record_api_usage("claude-sonnet-4-6", RAW_ANTHROPIC, "anthropic")
        record_api_usage("unknown", RAW_OPENAI, "openai")
    one.close()
    resumed = tracker(tmp_path)
    with resumed.scope("continued"):
        record_api_usage("deepseek-v4-flash", RAW_OPENAI, "openai")
    rows = resumed.rows()
    assert len(rows) == 4
    assert len([r for r in rows if r["session"] == resumed.session_id]) == 2
    summary = resumed.summarize(rows)
    assert set(summary["costs"]) == {"CNY", "USD"}
    assert summary["unknown"] == 1
    report = resumed.report()
    assert "question one" in report and "question two" in report
    assert "总 token 550" in report
    resumed.close()


def test_concurrent_connections_do_not_lose_requests(tmp_path):
    first = tracker(tmp_path)
    second = tracker(tmp_path, "two")
    def write(cost):
        with cost.scope("parallel"):
            for _ in range(20):
                record_api_usage("deepseek-v4-flash", RAW_OPENAI, "openai")
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(write, [first, second, first, second]))
    rows = first.rows()
    assert len(rows) == 80 and sum(r["output_tokens"] for r in rows) == 2400
    assert len([r for r in rows if r["session"] == first.session_id]) == 40
    first.close()
    second.close()


@pytest.mark.parametrize("kind", ["openai", "anthropic"])
def test_engine_tool_round_and_manual_compaction_are_counted(tmp_path, kind):
    cost = tracker(tmp_path)
    sdk = UsageSDK(kind, tool_first=True)
    provider = sdk.provider()
    (tmp_path / "large.txt").write_text("hello")
    engine = engine_for(provider, cost, tmp_path)
    list(engine.submit("read file"))
    assert len(cost.rows()) == 2
    engine.set_messages([{"role": "user", "content": str(i)} for i in range(30)])
    with redirect_stdout(io.StringIO()):
        engine._maybe_compact()
    assert len(cost.rows()) == 3 and sum(r["purpose"] == "compact" for r in cost.rows()) == 1
    engine.clear()
    assert len(cost.rows()) == 3  # /clear is not a billing reset.
    engine.switch_session(tmp_path / "session-two.jsonl")
    list(engine.submit("new session"))
    assert cost.rows()[-1]["session"] == str((tmp_path / "session-two.jsonl").resolve())
    assert len([r for r in cost.rows() if r["session"] == cost.session_id]) == 3
    cost.close()


def test_subagent_cost_belongs_to_parent_session(tmp_path):
    from src.tools.agent_tool import _run_agent
    cost = tracker(tmp_path)
    sdk = UsageSDK("openai")
    parent = engine_for(sdk.provider(), cost, tmp_path)
    assert _run_agent("child task", "child", parent, parent._tool_registry, tmp_path) == "done"
    assert len(cost.rows()) == 1 and cost.rows()[0]["session"] == cost.session_id
    cost.close()


def test_background_agent_keeps_original_session_after_switch(tmp_path):
    from src.tools.agent_tool import _start_background_agent
    cost = tracker(tmp_path)
    parent = engine_for(UsageSDK("openai").provider(), cost, tmp_path)
    # Hold the worker until after /resume, then run its real entry point.
    with patch("src.tools.agent_tool.threading.Thread") as thread:
        _start_background_agent("child", "child", parent, parent._tool_registry, tmp_path)
        runner = thread.call_args.kwargs["target"]
    parent.switch_session(tmp_path / "session-two.jsonl")
    runner()
    assert len(cost.rows()) == 1 and cost.rows()[0]["session"] == cost.session_id
    cost.close()


def test_memory_extraction_is_included(tmp_path):
    from src.features.memory import _do_extraction
    cost = tracker(tmp_path)
    parent = engine_for(UsageSDK("openai").provider(), cost, tmp_path)
    _do_extraction(parent, tmp_path, [], None, "test-model", cost)
    # The write-request guard can make a second API call; both requests count.
    assert len(cost.rows()) == 2 and all(row["session"] == cost.session_id for row in cost.rows())
    cost.close()


def test_interleaved_engines_do_not_leak_accounting_scope(tmp_path):
    cost = tracker(tmp_path)
    other = cost.for_session("other")
    first = engine_for(UsageSDK("openai").provider(), cost, tmp_path).submit("first")
    second = engine_for(UsageSDK("openai").provider(), other, tmp_path).submit("second")
    pending = [first, second]
    while pending:
        for iterator in list(pending):
            try:
                next(iterator)
            except StopIteration:
                pending.remove(iterator)
    rows = cost.rows()
    assert len(rows) == 2 and {r["session"] for r in rows} == {cost.session_id, "other"}
    # No engine is running: a provider call must not inherit an earlier scope.
    list(UsageSDK("openai").provider().send_message_stream("s", [], []))
    assert len(cost.rows()) == 2
    cost.close()


def test_cost_command_and_alias_do_not_call_model(tmp_path, capsys):
    from src.commands import handle_command
    cost = tracker(tmp_path)
    sdk = UsageSDK("openai")
    engine = engine_for(sdk.provider(), cost, tmp_path)
    for command in ("cost", "usage"):
        assert handle_command(command, "", engine, engine._tool_registry, engine.permission, tmp_path, str(tmp_path))
        text = capsys.readouterr().out
        assert "总计" in text and "当前会话" in text and "各会话" in text and "暂无用量记录" in text
    assert sdk.calls == []
    cost.close()


def test_accounting_error_does_not_retry_or_break_response(tmp_path):
    cost = tracker(tmp_path)
    sdk = UsageSDK("openai")
    with patch.object(cost, "add_usage", side_effect=sqlite3.OperationalError("disk full")), cost.scope():
        with pytest.warns(RuntimeWarning, match="写入失败"):
            assert sdk.provider().send_message("s", [], []).text == "done"
    assert len(sdk.calls) == 1 and "数据可能不完整" in cost.report()
    cost.close()


@pytest.mark.parametrize("kind", ["openai", "anthropic"])
def test_cancelled_stream_is_not_silently_counted_as_zero(tmp_path, kind):
    cost = tracker(tmp_path)
    provider = UsageSDK(kind).provider()
    with cost.scope():
        stream = provider.send_message_stream("s", [], [])
        next(stream)
        stream.close()
    assert len(cost.rows()) == 1 and cost.rows()[0]["missing"] == 1
    cost.close()
