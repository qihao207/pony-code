"""Offline regressions for evidence retention, diff paging and review convergence."""
import copy
import hashlib
import re
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from src.agent.loop import Engine
from src.agent.progress import ProgressGuard
from src.context import apply_tool_result_budget
from src.llm.provider import StreamEnd, TextDelta, ToolUseBlock
from src.security.permission import PermissionChecker
from src.tools.file_tools import ReadFile
from src.tools.git_tools import GitDiff
from test_fix_verify import CapturedSDK, results, tool_pair


def observation(text="same", path="a.py", name="read_file"):
    return ("call", name, {"path": path}, text, 0.0)


def test_guard_warns_then_finalizes_even_with_todo_updates():
    guard = ProgressGuard()
    batch = [observation(), observation(name="todo_update")]
    assert [guard.observe(batch) for _ in range(6)] == [None, None, None, "warn", None, "finalize"]


def test_guard_accepts_new_content_ranges_and_resets_after_mutation():
    guard = ProgressGuard()
    for i in range(8):
        assert guard.observe([observation(str(i))]) is None
    for i in range(8):
        assert guard.observe([("id", "read_file", {"start_line": i + 1}, "same", 0)]) is None
    guard.observe([observation()])
    guard.observe([observation()])
    assert guard.observe([observation(name="edit_file")]) is None
    assert guard.observe([observation()]) is None
    assert guard.stalled_rounds == 0


@pytest.mark.parametrize("kind", ["openai", "anthropic"])
def test_archive_preserves_exact_output_and_can_be_read(tmp_path, kind):
    raw = "第一行\r\n" + "evidence\n" * 2000 + "FINAL_FINDING"
    provider = CapturedSDK(kind).provider()
    messages = provider.make_tool_result_messages([("id", "run_shell", raw)])
    apply_tool_result_budget(messages, {"run_shell": 4000}, tmp_path)
    preview = results(messages)["id"]["content"]
    relative = ".pony-output/" + hashlib.sha256(raw.encode()).hexdigest()[:32] + ".txt"
    assert relative in preview and len(preview) <= 4000
    assert (tmp_path / relative).read_bytes() == raw.encode()
    tail = ReadFile(tmp_path).execute(path=relative, start_line=2002)
    assert not tail.is_error and "FINAL_FINDING" in tail.content
    before = copy.deepcopy(messages)
    apply_tool_result_budget(messages, {"run_shell": 4000}, tmp_path)
    assert messages == before


def test_archive_failure_does_not_discard_evidence(tmp_path):
    (tmp_path / ".pony-output").write_text("blocked", encoding="utf-8")
    messages = [{"role": "tool", "content": "evidence" * 2000, "_tool_name": "read_file"}]
    before = copy.deepcopy(messages)
    with pytest.raises(OSError):
        apply_tool_result_budget(messages, {"read_file": 4000}, tmp_path)
    assert messages == before
    assert apply_tool_result_budget(messages, {"read_file": 4000}) == before


def test_git_diff_pages_reconstruct_real_diff(tmp_path):
    def git(*args):
        return subprocess.run(["git", "-c", f"safe.directory={tmp_path.as_posix()}", *args],
                              cwd=tmp_path, capture_output=True, text=True, encoding="utf-8", check=True)
    git("init")
    git("config", "core.autocrlf", "false")  # Stable comparison across Windows and isolated Linux Git.
    path = tmp_path / "large.txt"
    path.write_text("old\n", encoding="utf-8")
    git("add", "large.txt")
    path.write_text("\n".join(f"new line {i}" for i in range(4000)) + "\n", encoding="utf-8")
    expected = git("diff", "--", "large.txt").stdout.rstrip()
    tool = GitDiff(tmp_path)
    probe = tool._run_git(["git", "rev-parse", "--git-dir"], 10)
    assert probe.returncode == 0, (probe.returncode, probe.stdout, probe.stderr)
    offset, pages = 0, []
    while True:
        result = tool.execute(path="large.txt", offset=offset)
        if result.error_code == "SANDBOX_UNAVAILABLE":
            pytest.skip("Git diff sandbox unavailable in this environment")
        assert not result.is_error
        assert "\n\n[diff chars " in result.content, f"expected={len(expected)} actual={len(result.content)} prefix={result.content[:150]!r}"
        page, footer = result.content.rsplit("\n\n[diff chars ", 1)
        pages.append(page)
        match = re.search(r"next_offset=(\d+)", footer)
        if not match:
            assert "end of diff" in footer
            break
        offset = int(match.group(1))
    assert len(pages) > 1 and "".join(pages) == expected
    assert tool.execute(path="large.txt", offset=len(expected) + 1).is_error
    staged = tool.execute(path="large.txt", staged=True)
    assert "+old" in staged.content


@pytest.mark.parametrize("offset", [-1, "1", True])
def test_git_diff_rejects_invalid_offsets(tmp_path, offset):
    assert GitDiff(tmp_path).execute(offset=offset).is_error


def test_git_error_is_not_reported_as_clean(tmp_path):
    with patch.object(GitDiff,"_run_git", side_effect=[
        SimpleNamespace(returncode=0,args=[]), SimpleNamespace(returncode=128, stdout="", stderr="fatal failure")
    ]):
        result = GitDiff(tmp_path).execute()
    assert result.is_error and "fatal failure" in result.content


@pytest.mark.parametrize("kind", ["openai", "anthropic"])
@pytest.mark.parametrize("ignores_final_instruction", [False, True])
def test_engine_stops_repeated_reads_and_requests_report(tmp_path, kind, ignores_final_instruction):
    (tmp_path / "a.py").write_text("important evidence", encoding="utf-8")
    provider = CapturedSDK(kind).provider()
    tool = ReadFile(tmp_path)
    engine = Engine(tools=[tool], system_prompt="test", provider=provider, model="test-model",
                    permission_checker=PermissionChecker(auto_approve=True), workspace_dir=tmp_path)
    calls = []

    def stream(system_prompt, messages, tools, max_tokens=4096):
        calls.append(copy.deepcopy((messages, tools)))
        if tools or ignores_final_instruction:
            tid = f"call{len(calls)}"
            yield ToolUseBlock(tid, "read_file", {"path": "a.py"})
            yield StreamEnd(tool_pair(provider, tid, "read_file", "unused")[0])
        else:
            yield TextDelta("Partial review: evidence checked; remaining scope unverified.")
            yield StreamEnd({"role": "assistant", "content": "report"}, text="report")

    with patch.object(provider, "send_message_stream", side_effect=stream), \
         patch.object(tool, "execute", wraps=tool.execute) as execute:
        events = list(engine.submit("<command-name>/review</command-name>\nReview changes"))
    # The repeated-call guard blocks two duplicate executions before finalization.
    assert len(calls) == 7 and execute.call_count == 4
    assert calls[-1][1] == []
    assert "未完成" in str(calls[-1][0])
    assert any(e[0] == "error" for e in events) == ignores_final_instruction
    assert len(results(engine.get_messages())) == 6


def test_review_budget_forces_report_even_with_new_evidence(tmp_path):
    provider = CapturedSDK("openai").provider()
    tool = ReadFile(tmp_path)
    engine = Engine(tools=[tool], system_prompt="test", provider=provider, model="test-model",
                    permission_checker=PermissionChecker(auto_approve=True), workspace_dir=tmp_path, max_rounds=4)
    calls = []

    def stream(system_prompt, messages, tools, max_tokens=4096):
        calls.append(tools)
        if tools:
            (tmp_path / "a.py").write_text(str(len(calls)), encoding="utf-8")
            tid = str(len(calls))
            yield ToolUseBlock(tid, "read_file", {"path": "a.py"})
            yield StreamEnd(tool_pair(provider, tid, "read_file", "unused")[0])
        else:
            yield TextDelta("partial report")
            yield StreamEnd({"role": "assistant", "content": "partial report"}, text="partial report")

    with patch.object(provider, "send_message_stream", side_effect=stream):
        list(engine.submit("<command-name>/review</command-name>\nReview changes"))
    assert len(calls) == 4 and calls[-1] == []


@pytest.mark.parametrize("kind", ["openai", "anthropic"])
def test_failed_auto_summary_keeps_evidence_in_next_request(tmp_path, kind):
    sdk = CapturedSDK(kind, fail_summary=True)
    provider = sdk.provider()
    engine = Engine(tools=[], system_prompt="test", provider=provider, model="test-model",
                    permission_checker=PermissionChecker(auto_approve=True), workspace_dir=tmp_path)
    history = tool_pair(provider, "old", "read_file", "CRITICAL_FINDING")
    history += [{"role": "user", "content": f"context {i}"} for i in range(30)]
    engine.set_messages(history)
    with patch("src.agent.loop.isAutoCompactEnabled", return_value=True), \
         patch("src.agent.loop.should_auto_compact", return_value=True):
        list(engine.submit("continue"))
    assert [streaming for streaming, _ in sdk.calls] == [False, True]
    outgoing = sdk.calls[-1][1]["messages"]
    assert results(outgoing)["old"]["content"] == "CRITICAL_FINDING"


def test_empty_summary_preserves_original_history():
    from src.context import compact_messages
    provider = CapturedSDK("openai").provider()
    history = [{"role": "user", "content": str(i)} for i in range(20)]
    before = copy.deepcopy(history)
    with patch.object(provider, "compact", return_value=" "), pytest.raises(ValueError, match="empty summary"):
        compact_messages(provider, "test", history, keep_recent=3)
    assert history == before
