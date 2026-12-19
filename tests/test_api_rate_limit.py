"""No network: deterministic quota windows plus actual provider admission."""
import json
from pathlib import Path
import subprocess
import sys
import threading
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from test_fix_verify import CapturedSDK
from src.agent.cancellation import CancellationToken, TaskCancelled, cancellation_scope
from src.llm.rate_limit import APILimits, APIRateLimiter, APIQuotaError, estimate_input_tokens


class Clock:
    def __init__(self):
        self.now = 1000.0
        self.waits = []
    def __call__(self):
        return self.now
    def sleep(self, seconds):
        self.waits.append(seconds)
        self.now += seconds


def payload(max_tokens=100):
    return {"model": "test", "messages": [{"role": "user", "content": "hi"}], "max_tokens": max_tokens}


def limiter(tmp_path, clock, **kwargs):
    return APIRateLimiter(tmp_path / "quota.sqlite3", clock=clock, sleeper=clock.sleep,
                          on_wait=lambda *a: None, **kwargs)


def rows(lim):
    return lim._db.execute("SELECT timestamp,tokens,reserved_tokens,settled FROM api_reservations ORDER BY timestamp").fetchall()


def test_default_limits_and_smooth_rpm(tmp_path):
    clock = Clock()
    lim = limiter(tmp_path, clock)
    assert lim.limits == APILimits(rpm=10, tpm=300000, weekly_tokens=1000000000)
    for _ in range(22):
        lim.reserve(payload())
    timestamps = [r[0] for r in rows(lim)]
    assert all(b - a >= 6.099 for a, b in zip(timestamps, timestamps[1:]))
    assert all(sum(t - 60 < earlier <= t for earlier in timestamps) <= 10 for t in timestamps)


def test_tpm_counts_inflight_maximum_and_usage_does_not_release_minute_quota(tmp_path):
    clock = Clock()
    cost = estimate_input_tokens(payload()) + 100
    lim = limiter(tmp_path, clock, limits=APILimits(tpm=cost * 2))
    first = lim.reserve(payload())
    lim.settle(first, {"prompt_tokens": 1, "completion_tokens": 1}, "openai")
    lim.reserve(payload())
    lim.reserve(payload())
    assert rows(lim)[-1][0] >= 1060
    assert rows(lim)[0][1] == 2 and rows(lim)[0][2] == cost
    data = rows(lim)
    for timestamp, *_ in data:
        assert sum(row[2] for row in data if timestamp - 60 < row[0] <= timestamp) <= lim.limits.tpm


def test_weekly_budget_survives_restart_and_missing_usage(tmp_path):
    clock = Clock()
    cost = estimate_input_tokens(payload()) + 100
    lim = limiter(tmp_path, clock, limits=APILimits(weekly_tokens=cost))
    reservation = lim.reserve(payload())
    lim.settle(reservation, None, "openai")
    lim.close()
    restarted = limiter(tmp_path, clock, limits=APILimits(weekly_tokens=cost))
    with pytest.raises(APIQuotaError, match="API_WEEKLY_QUOTA"):
        restarted.reserve(payload())
    assert len(rows(restarted)) == 1
    clock.now += 7 * 86400 + 1
    restarted.reserve(payload())
    assert len(rows(restarted)) == 1


def test_authoritative_usage_reconciles_weekly_once(tmp_path):
    clock = Clock()
    cost = estimate_input_tokens(payload()) + 100
    lim = limiter(tmp_path, clock, limits=APILimits(weekly_tokens=cost + 2))
    first = lim.reserve(payload())
    lim.settle(first, {"prompt_tokens": 1, "completion_tokens": 1}, "openai")
    lim.settle(first, {"prompt_tokens": 999, "completion_tokens": 999}, "openai")
    assert rows(lim)[0][1] == 2
    lim.reserve(payload())
    with pytest.raises(APIQuotaError):
        lim.reserve(payload())


def test_limits_include_tool_schema_and_cap_output_not_context(tmp_path):
    clock = Clock()
    data = payload(999999)
    data["tools"] = [{"description": "x" * 100}]
    input_size = estimate_input_tokens(data)
    lim = limiter(tmp_path, clock, limits=APILimits(tpm=input_size + 23))
    admitted = lim.reserve(data)
    assert admitted.payload["max_tokens"] == 23
    assert data["max_tokens"] == 999999
    assert admitted.payload["tools"] == data["tools"]
    oversized = payload()
    oversized["messages"][0]["content"] = "x" * 1000
    with pytest.raises(APIQuotaError, match="API_INPUT_TOO_LARGE"):
        lim.reserve(oversized)
    assert len(rows(lim)) == 1


def test_two_instances_and_accounts_share_only_their_own_quota(tmp_path):
    clock = Clock()
    a = limiter(tmp_path, clock, account="same")
    b = limiter(tmp_path, clock, account="same")
    other = limiter(tmp_path, clock, account="other")
    a.reserve(payload())
    other.reserve(payload())
    assert clock.waits == []
    b.reserve(payload())
    assert clock.waits[-1] >= 6.099


def test_second_process_cannot_bypass_persisted_request_spacing(tmp_path):
    clock = Clock()
    lim = limiter(tmp_path, clock)
    lim.reserve(payload())
    script = """
import sys
from src.llm.rate_limit import APIRateLimiter
l=APIRateLimiter(sys.argv[1],clock=lambda:1000,sleeper=lambda seconds:(_ for _ in ()).throw(RuntimeError('WAIT_REQUIRED')),on_wait=lambda *a:None)
try:l.reserve({'messages':[], 'max_tokens':100})
except RuntimeError as e:print(str(e))
"""
    result = subprocess.run([sys.executable, "-c", script, str(tmp_path / "quota.sqlite3")],
                            capture_output=True, text=True, timeout=10,
                            cwd=Path(__file__).resolve().parents[1])
    assert result.returncode == 0 and "WAIT_REQUIRED" in result.stdout
    assert len(rows(lim)) == 1


def test_cancellation_in_queue_sends_nothing_and_handles_approvals(tmp_path):
    lim = APIRateLimiter(tmp_path / "quota.sqlite3", on_wait=lambda *a: None)
    lim.reserve(payload())
    token = CancellationToken()
    timer = threading.Timer(.04, token.cancel)
    with patch("src.llm.rate_limit.service_approvals") as service:
        try:
            timer.start()
            with cancellation_scope(token), pytest.raises(TaskCancelled):
                lim.reserve(payload())
        finally:
            token.cancel()
            timer.join(1)
    assert service.called and len(rows(lim)) == 1


@pytest.mark.parametrize("kind", ["openai", "anthropic"])
@pytest.mark.parametrize("method", ["send_message", "send_message_stream", "compact"])
def test_all_provider_send_paths_admit_before_sdk_and_settle(tmp_path, kind, method):
    clock = Clock()
    lim = limiter(tmp_path, clock)
    sdk = CapturedSDK(kind)
    provider = sdk.provider()
    provider._rate_limiter = lim
    if method == "compact":
        provider.compact("system", [])
    elif method == "send_message_stream":
        list(provider.send_message_stream("system", [], []))
    else:
        provider.send_message("system", [], [])
    assert len(sdk.calls) == 1 and len(rows(lim)) == 1
    # Fake SDK does not provide usage: its reservation must stay intact.
    assert rows(lim)[0][1] == rows(lim)[0][2]
    provider.compact("system", [])
    assert len(rows(lim)) == 2 and clock.waits[-1] >= 6.099


@pytest.mark.parametrize("kind", ["openai", "anthropic"])
def test_weekly_denial_happens_before_sdk_call(tmp_path, kind):
    lim = APIRateLimiter(limits=APILimits(weekly_tokens=1))
    sdk = CapturedSDK(kind)
    provider = sdk.provider()
    provider._rate_limiter = lim
    with pytest.raises(APIQuotaError):
        list(provider.send_message_stream("system", [], []))
    assert not sdk.calls


def test_429_shared_cooldown_applies_to_compaction_and_final_attempt(tmp_path):
    clock = Clock()
    lim = limiter(tmp_path, clock)
    class Limited(Exception):
        status_code = 429
        response = SimpleNamespace(headers={"retry-after": "90"})
    with pytest.raises(Limited):
        with lim.request(payload(), "openai"):
            raise Limited("opaque")
    lim.defer(1)  # A shorter sibling backoff cannot reduce the cooldown.
    sdk = CapturedSDK("openai")
    provider = sdk.provider()
    provider._rate_limiter = lim
    provider.compact("system", [])
    assert clock.waits[-1] >= 90 and len(rows(lim)) == 2


def test_credentials_are_not_persisted(tmp_path):
    clock = Clock()
    secret = "private-api-key"
    key = APIRateLimiter.account_key("https://example.invalid", secret)
    lim = limiter(tmp_path, clock, account=key)
    lim.reserve(payload())
    lim.close()
    assert secret.encode() not in (tmp_path / "quota.sqlite3").read_bytes()


def test_thread_competition_cannot_overbook_tpm_or_weekly(tmp_path):
    clock = Clock()
    cost = estimate_input_tokens(payload()) + 100
    lim = limiter(tmp_path, clock, limits=APILimits(weekly_tokens=cost))
    barrier = threading.Barrier(6)
    admitted, denied = [], []
    def run():
        barrier.wait(2)
        try:
            admitted.append(lim.reserve(payload()).request_id)
        except APIQuotaError:
            denied.append(True)
    threads = [threading.Thread(target=run) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(3)
        assert not thread.is_alive()
    assert len(admitted) == 1 and len(denied) == 5 and len(rows(lim)) == 1


@pytest.mark.parametrize("method", ["send_message", "send_message_stream", "compact"])
def test_openai_actual_usage_replaces_weekly_reservation(tmp_path, method):
    clock = Clock()
    lim = limiter(tmp_path, clock)
    sdk = CapturedSDK("openai")
    usage = SimpleNamespace(prompt_tokens=7, completion_tokens=3)
    original_create = sdk.client.chat.completions.create
    def create(**kwargs):
        response = original_create(**kwargs)
        if kwargs.get("stream"):
            return iter([*response, SimpleNamespace(choices=[], usage=usage)])
        response.usage = usage
        return response
    sdk.client.chat.completions.create = create
    provider = sdk.provider()
    provider._rate_limiter = lim
    if method == "compact":
        provider.compact("system", [])
    elif method == "send_message_stream":
        list(provider.send_message_stream("system", [], []))
    else:
        provider.send_message("system", [], [])
    row = rows(lim)[0]
    assert row[1] == 10 and row[2] > 10 and row[3] == 1


@pytest.mark.parametrize("quiet", [True, False])
def test_engine_quiet_scopes_default_wait_notifications(tmp_path, capsys, quiet):
    from src.agent.loop import Engine
    from src.security.permission import PermissionChecker
    clock = Clock()
    lim = APIRateLimiter(clock=clock, sleeper=clock.sleep)
    engine = Engine([], "", PermissionChecker(), object(), workspace_dir=tmp_path)
    def submit(_):
        lim.reserve(payload())
        lim.reserve(payload())
        yield ("text", "done")
    engine.submit = submit
    assert engine.run("inspect", quiet=quiet) == "done"
    captured = capsys.readouterr()
    assert ("API 配额等待" in captured.err) == (not quiet)
    assert clock.waits and len(rows(lim)) == 2
    # The visibility context must be restored on return, even after quiet work.
    lim.reserve(payload())
    assert "API 配额等待" in capsys.readouterr().err


def test_quiet_wait_does_not_suppress_foreground_thread(tmp_path, capsys):
    from src.llm.rate_limit import rate_limit_notifications
    barrier = threading.Barrier(2)
    def work(enabled):
        with rate_limit_notifications(enabled):
            barrier.wait(2)
            APIRateLimiter._announce(6.1, "shared quota")
    threads = [threading.Thread(target=work, args=(enabled,)) for enabled in [False, True]]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(2)
        assert not thread.is_alive()
    assert capsys.readouterr().err.count("API 配额等待") == 1


def test_quiet_context_restores_notifications_after_exception(capsys):
    from src.llm.rate_limit import rate_limit_notifications
    with pytest.raises(RuntimeError):
        with rate_limit_notifications(False):
            APIRateLimiter._announce(1, "quiet")
            raise RuntimeError("cancelled background operation")
    assert capsys.readouterr().err == ""
    APIRateLimiter._announce(1, "foreground")
    assert "API 配额等待" in capsys.readouterr().err
