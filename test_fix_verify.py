"""Offline compression regressions: python test_fix_verify.py (or pytest).

SDK clients are simulated; providers, context helpers and Engine stay real.
No API key or network is needed. Each subtest covers both provider formats.
"""
import copy
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from src.context import _COMPACTABLE_TOOLS, apply_tool_result_budget, compact_messages, micro_compact
from src.llm.anthropic_provider import AnthropicProvider
from src.llm.openai_provider import OpenAIProvider
from src.llm.llm_utils import strip_meta
from src.llm.provider import StreamEnd

PROVIDERS = ("openai", "anthropic")
CLEARED = "[Old tool result content cleared]"


class FakeStream:
    def __init__(self, tool=False):
        self.tool = tool
        self.text_stream = iter(["done"])

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def __iter__(self):
        if self.tool:
            yield NS(type="content_block_start", index=0,
                     content_block=NS(type="tool_use", id="call1", name="read_file"))
            yield NS(type="content_block_delta", index=0,
                     delta=NS(type="input_json_delta", partial_json='{"path":"large.txt"}'))
            yield NS(type="content_block_stop", index=0)
        else:
            yield NS(type="content_block_delta", delta=NS(type="text_delta", text="done"))

    def get_final_message(self):
        from anthropic.types import TextBlock, ToolUseBlock
        if self.tool:
            return NS(content=[ToolUseBlock(type="tool_use", id="call1", name="read_file",
                                            input={"path": "large.txt"})])
        return NS(content=[TextBlock(type="text", text="done")])


class CapturedSDK:
    """Capture SDK-bound payloads; optionally request one real file read."""
    def __init__(self, kind, tool_first=False, fail_summary=False, structured_summary=False):
        self.kind, self.tool_first, self.fail_summary = kind, tool_first, fail_summary
        self.structured_summary = structured_summary
        self.calls = []
        self.client = NS(chat=NS(completions=NS(create=self.create)),
                         messages=NS(create=self.create, stream=self.stream))

    def create(self, **kwargs):
        streaming = kwargs.get("stream", False)
        self.calls.append((streaming, copy.deepcopy(kwargs)))
        if not streaming:
            if self.fail_summary:
                raise RuntimeError("simulated summary failure")
            summary = "SUMMARY"
            if self.structured_summary:
                from src.context import TASK_HISTORY_FIELDS
                data = {name: [] for name in TASK_HISTORY_FIELDS}
                data["findings"] = ["SUMMARY: observed history"]
                summary = json.dumps(data)
            return NS(choices=[NS(message=NS(content=summary))],
                      content=[NS(type="text", text=summary)])
        tool, self.tool_first = self.tool_first, False
        delta = NS(content=None if tool else "done", tool_calls=None)
        if tool:
            delta.tool_calls = [NS(index=0, id="call1", function=NS(
                name="read_file", arguments='{"path":"large.txt"}'))]
        return iter([NS(choices=[NS(delta=delta)])])

    def stream(self, **kwargs):
        self.calls.append((True, copy.deepcopy(kwargs)))
        tool, self.tool_first = self.tool_first, False
        return FakeStream(tool)

    def provider(self):
        if self.kind == "openai":
            with patch("src.llm.openai_provider.OpenAI", return_value=self.client):
                return OpenAIProvider(model="test-model")
        with patch("src.llm.anthropic_provider.anthropic.Anthropic", return_value=self.client):
            return AnthropicProvider(model="test-model")


def results(messages):
    """Index native tool results by call ID, including mixed Anthropic blocks."""
    found = {}
    for msg in messages:
        if msg.get("role") == "tool":
            found[msg["tool_call_id"]] = msg
        elif isinstance(msg.get("content"), list):
            for block in msg["content"]:
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    found[block["tool_use_id"]] = block
    return found


def tool_pair(provider, tid, name, text, ts=100.0):
    if provider.provider_name == "openai":
        call = {"role": "assistant", "content": None, "tool_calls": [
            {"id": tid, "type": "function", "function": {"name": name, "arguments": "{}"}}]}
    else:
        call = {"role": "assistant", "content": [
            {"type": "tool_use", "id": tid, "name": name, "input": {}}]}
    pair = [call, *provider.make_tool_result_messages([(tid, name, text)])]
    for msg in pair:
        msg["_ts"] = ts
    return pair


class CompressionPipelineTests(unittest.TestCase):
    def setUp(self):
        archive = tempfile.TemporaryDirectory()
        self.addCleanup(archive.cleanup)
        self.archive_workspace = Path(archive.name)
        blocker = patch("socket.socket.connect", side_effect=AssertionError("Network forbidden"))
        blocker.start()
        self.addCleanup(blocker.stop)

    def assert_no_meta(self, value):
        if isinstance(value, dict):
            self.assertFalse(any(k.startswith("_") for k in value), value.keys())
            for nested in value.values():
                self.assert_no_meta(nested)
        elif isinstance(value, list):
            for nested in value:
                self.assert_no_meta(nested)

    def test_compactable_allowlist(self):
        self.assertTrue({"read_file", "list_files", "search_files", "git_diff",
                         "run_shell", "write_file", "edit_file", "web_fetch"} <= _COMPACTABLE_TOOLS)
        self.assertTrue({"file_tools", "ask_user", "todo_write", "todo_update"}.isdisjoint(_COMPACTABLE_TOOLS))

    def test_metadata_tracks_each_tool_in_mixed_batch(self):
        for kind in PROVIDERS:
            with self.subTest(provider=kind):
                blocks = results(CapturedSDK(kind).provider().make_tool_result_messages([
                    ("read", "read_file", "file"), ("shell", "run_shell", "output")]))
                self.assertEqual(blocks["read"]["_tool_name"], "read_file")
                self.assertEqual(blocks["shell"]["_tool_name"], "run_shell")

    def test_recursive_strip_preserves_original_and_text(self):
        sample = [{"role": "user", "_ts": 1, "content": [
            {"type": "tool_result", "_tool_name": "read_file", "content": [
                {"type": "text", "text": "literal _ts and _tool_name", "_private": True}]}]}]
        before = copy.deepcopy(sample)
        cleaned = strip_meta(sample)
        self.assert_no_meta(cleaned)
        self.assertEqual(sample, before)
        self.assertEqual(cleaned[0]["content"][0]["content"][0]["text"], "literal _ts and _tool_name")

    def test_all_six_provider_send_paths_strip_metadata(self):
        for kind in PROVIDERS:
            for method in ("send_message", "send_message_stream", "compact"):
                with self.subTest(provider=kind, method=method):
                    sdk = CapturedSDK(kind)
                    provider = sdk.provider()
                    messages = tool_pair(provider, "read", "read_file", "KEEP_RESULT")
                    messages[-1]["_private"] = {"nested": True}
                    before = copy.deepcopy(messages)
                    if method == "compact":
                        self.assertEqual(provider.compact("system", messages), "SUMMARY")
                    elif method == "send_message":
                        response = provider.send_message("system", messages, [])
                        self.assertEqual(response.text, "done")
                        json.dumps(response.assistant_message)
                    else:
                        events = list(provider.send_message_stream("system", messages, []))
                        self.assertIsInstance(events[-1], StreamEnd)
                        self.assertEqual(events[-1].text, "done")
                        json.dumps(events[-1].assistant_message)
                    self.assertEqual(len(sdk.calls), 1)
                    payload = sdk.calls[0][1]["messages"]
                    self.assert_no_meta(payload)
                    self.assertEqual(results(payload)["read"]["content"], "KEEP_RESULT")
                    self.assertEqual(messages, before)

    def test_budget_large_read_and_shell_and_unlimited_tool(self):
        for kind in PROVIDERS:
            with self.subTest(provider=kind):
                big = "X" * 5_000_000
                messages = CapturedSDK(kind).provider().make_tool_result_messages([
                    ("read", "read_file", big), ("shell", "run_shell", big),
                    ("unlimited", "ask_user", big), ("small", "read_file", "KEEP_SMALL")])
                limits = {"read_file": 8000, "run_shell": 4000}
                out = apply_tool_result_budget(messages, limits, self.archive_workspace)
                blocks = results(out)
                for tid, limit in (("read", 8000), ("shell", 4000)):
                    self.assertLessEqual(len(blocks[tid]["content"]), limit)
                    self.assertIn("5000000", blocks[tid]["content"])
                    self.assertIn("<persisted-output>", blocks[tid]["content"])
                self.assertEqual(blocks["unlimited"]["content"], big)
                self.assertEqual(blocks["small"]["content"], "KEEP_SMALL")
                before = copy.deepcopy(out)
                self.assertEqual(apply_tool_result_budget(out, limits, self.archive_workspace), before)

    def test_budget_respects_each_block_limit(self):
        for kind in PROVIDERS:
            with self.subTest(provider=kind):
                messages = CapturedSDK(kind).provider().make_tool_result_messages([
                    ("read", "read_file", "R" * 6000), ("shell", "run_shell", "S" * 6000)])
                out = results(apply_tool_result_budget(messages, {"read_file": 8000, "run_shell": 4000}, self.archive_workspace))
                self.assertEqual(out["read"]["content"], "R" * 6000)
                self.assertLessEqual(len(out["shell"]["content"]), 4000)

    def test_microcompact_old_results_preserves_other_tools_and_user(self):
        for kind in PROVIDERS:
            with self.subTest(provider=kind):
                provider = CapturedSDK(kind).provider()
                history = [{"role": "user", "content": "KEEP_USER", "_ts": 100.0}]
                history += tool_pair(provider, "old", "read_file", "OLD_" * 1000)
                history += tool_pair(provider, "keep", "ask_user", "KEEP_ANSWER")
                history += [{"role": "assistant", "content": "KEEP_ASSISTANT", "_ts": 100.0}]
                history += [{"role": "user", "content": "tail", "_ts": 100.0} for _ in range(8)]
                with patch("time.monotonic", return_value=1000.0):
                    out = micro_compact(history, keep_recent=8, protected_window_s=30)
                self.assertEqual(results(out)["old"]["content"], CLEARED)
                self.assertEqual(results(out)["keep"]["content"], "KEEP_ANSWER")
                self.assertEqual(out[0]["content"], "KEEP_USER")
                self.assertTrue(any(m.get("content") == "KEEP_ASSISTANT" for m in out))

    def test_microcompact_count_and_time_protection(self):
        for kind in PROVIDERS:
            for protection in ("count", "time"):
                with self.subTest(provider=kind, protection=protection):
                    provider = CapturedSDK(kind).provider()
                    history = tool_pair(provider, "old", "read_file", "OLD")
                    history += [{"role": "user", "content": "old filler", "_ts": 100.0} for _ in range(8)]
                    ts = 995.0 if protection == "time" else 100.0
                    history += tool_pair(provider, "protected", "read_file", "KEEP_PROTECTED", ts)
                    if protection == "time":
                        history += [{"role": "user", "content": "fresh filler", "_ts": ts} for _ in range(12)]
                    with patch("time.monotonic", return_value=1000.0):
                        out = micro_compact(history, keep_recent=8, protected_window_s=30)
                    self.assertEqual(results(out)["old"]["content"], CLEARED)
                    self.assertEqual(results(out)["protected"]["content"], "KEEP_PROTECTED")

    def make_engine(self, provider, ws):
        from src.agent.loop import Engine
        from src.security.permission import PermissionChecker
        from src.tools.file_tools import ReadFile
        from src.tools.registry import ToolRegistry
        registry = ToolRegistry()
        registry.register(ReadFile(ws))
        return Engine(tools=list(registry.values()), system_prompt="test", provider=provider,
                      model="test-model", permission_checker=PermissionChecker(auto_approve=True),
                      tool_registry=registry, workspace_dir=ws)

    def test_engine_real_tool_result_budget_reaches_sdk(self):
        for kind in PROVIDERS:
            with self.subTest(provider=kind), tempfile.TemporaryDirectory() as tmp:
                ws = Path(tmp)
                (ws / "large.txt").write_text("L" * 100_000, encoding="utf-8")
                sdk = CapturedSDK(kind, tool_first=True)
                engine = self.make_engine(sdk.provider(), ws)
                events = list(engine.submit("read large.txt"))
                self.assertFalse(any(e[0] == "error" for e in events), events)
                self.assertEqual(len(sdk.calls), 2)
                outgoing = sdk.calls[1][1]["messages"]
                self.assert_no_meta(outgoing)
                content = results(outgoing)["call1"]["content"]
                self.assertLessEqual(len(content), 80_000)
                self.assertIn("<persisted-output>", content)
                self.assertEqual(results(engine.get_messages())["call1"]["_tool_name"], "read_file")
                # Real SDK response objects must also survive later summarization.
                summarized = compact_messages(engine._provider, "system", engine.get_messages(), keep_recent=1)
                self.assertIn("SUMMARY", json.dumps(summarized[0]))

    def test_engine_preserves_old_evidence_until_summary(self):
        for kind in PROVIDERS:
            with self.subTest(provider=kind), tempfile.TemporaryDirectory() as tmp:
                sdk = CapturedSDK(kind)
                provider = sdk.provider()
                engine = self.make_engine(provider, Path(tmp))
                history = tool_pair(provider, "old", "read_file", "OLD_" * 1000)
                history += tool_pair(provider, "keep", "ask_user", "KEEP_ANSWER")
                history += [{"role": "user", "content": f"filler {i}", "_ts": 100.0} for i in range(14)]
                engine.set_messages(history)
                self.assertEqual(engine.get_messages(), history)
                with patch("time.monotonic", return_value=1000.0):
                    list(engine.submit("continue"))
                self.assertEqual(results(history)["old"]["content"], "OLD_" * 1000)
                self.assertEqual(len(sdk.calls), 1)
                outgoing = sdk.calls[0][1]["messages"]
                self.assert_no_meta(outgoing)
                self.assertEqual(results(outgoing)["old"]["content"], "OLD_" * 1000)
                self.assertEqual(results(outgoing)["keep"]["content"], "KEEP_ANSWER")

    def test_summary_preserves_tool_pair_at_cutoff(self):
        for kind in PROVIDERS:
            with self.subTest(provider=kind):
                sdk = CapturedSDK(kind)
                provider = sdk.provider()
                old = [{"role": "user", "content": "OLD_CONTEXT"},
                       {"role": "assistant", "content": "OLD_REPLY"}]
                pair = tool_pair(provider, "recent", "read_file", "KEEP_RECENT")
                history = old + pair + [{"role": "assistant", "content": "last reply"}]
                before = copy.deepcopy(history)
                out = compact_messages(provider, "system", history, keep_recent=2)
                self.assertEqual(out[1:], before[2:])
                self.assertIn("SUMMARY", json.dumps(out[0]))
                self.assertEqual(history, before)
                self.assertEqual(len(sdk.calls), 1)
                self.assert_no_meta(sdk.calls[0][1]["messages"])
                request = json.dumps(sdk.calls[0][1]["messages"])
                self.assertIn("OLD_CONTEXT", request)
                self.assertNotIn("KEEP_RECENT", request)

    def test_summary_failure_preserves_entire_history(self):
        for kind in PROVIDERS:
            with self.subTest(provider=kind):
                sdk = CapturedSDK(kind, fail_summary=True)
                provider = sdk.provider()
                pair = tool_pair(provider, "recent", "read_file", "KEEP_RECENT")
                history = [{"role": "user", "content": "old"}] + pair
                before = copy.deepcopy(history)
                with self.assertRaisesRegex(RuntimeError, "simulated summary failure"):
                    compact_messages(provider, "system", history, keep_recent=1)
                self.assertEqual(history, before)

    def test_short_history_skips_summary_request(self):
        for kind in PROVIDERS:
            with self.subTest(provider=kind):
                sdk = CapturedSDK(kind)
                history = [{"role": "user", "content": "keep"}]
                self.assertEqual(compact_messages(sdk.provider(), "system", history, keep_recent=2), history)
                self.assertEqual(sdk.calls, [])

    def test_engine_auto_summary_reaches_next_request(self):
        for kind in PROVIDERS:
            with self.subTest(provider=kind), tempfile.TemporaryDirectory() as tmp:
                sdk = CapturedSDK(kind, structured_summary=True)
                engine = self.make_engine(sdk.provider(), Path(tmp))
                engine.set_messages([{"role": "user", "content": f"context {i}"} for i in range(30)])
                # Force only the trigger; summary construction and request stay real.
                with patch("src.agent.loop.isAutoCompactEnabled", return_value=True), \
                     patch("src.agent.loop.should_auto_compact", return_value=True), redirect_stdout(io.StringIO()):
                    events = list(engine.submit("continue"))
                self.assertFalse(any(e[0] == "error" for e in events), events)
                self.assertEqual([streaming for streaming, _ in sdk.calls], [False, True])
                outgoing = sdk.calls[1][1]["messages"]
                self.assert_no_meta(outgoing)
                self.assertIn("SUMMARY", json.dumps(outgoing))
                self.assertIn("context 29", json.dumps(outgoing))
                self.assertLess(len(engine.get_messages()), 31)


if __name__ == "__main__":
    unittest.main(verbosity=2)
