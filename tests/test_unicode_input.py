from unittest.mock import Mock, patch

import pytest

from src.utils.unicode_input import normalize_user_input, InvalidUserInput
from src.features.task_state import TaskStore
from src.agent.loop import Engine
from src.security.permission import PermissionChecker
from src import terminal


REQUEST = "帮我检查这个文件夹都有什么内容，不要修改代码"


def test_valid_chinese_and_emoji_are_unchanged():
    text = REQUEST + "，包括😀"
    assert normalize_user_input(text) == text


def test_reversible_surrogateescape_restores_entire_request_and_constraint():
    raw = REQUEST.encode("utf-8").decode("ascii", errors="surrogateescape")
    assert normalize_user_input(raw) == REQUEST


def test_utf16_emoji_pair_is_repaired():
    assert normalize_user_input("只读\ud83d\ude00，不修改代码") == "只读😀，不修改代码"


@pytest.mark.parametrize("bad", ["\udce7", "\ud800", "\udfff", "不要修\udce7改代码"])
def test_irrecoverable_input_is_rejected_instead_of_dropping_restrictions(bad):
    with pytest.raises(InvalidUserInput):
        normalize_user_input(bad)


def test_sqlite_create_update_events_preserve_surrogates_without_crashing(tmp_path):
    path = tmp_path / "tasks.sqlite3"
    store = TaskStore(path)
    tid = store.create("raw\udce7", session_id="/tmp/\udce7/session.jsonl")
    store.update(tid, status="running", evidence={"path": "file\udce7.py"},
                 goal="new\udce7", steps=[{"subject": "step\udce7", "status": "pending"}])
    assert store.get(tid).goal == "new\udce7"
    assert store.events(tid)[-1]["evidence"]["path"] == "file\udce7.py"
    store.close()
    reopened = TaskStore(path)
    assert reopened.get(tid).session_id == "/tmp/\udce7/session.jsonl"
    reopened.close()


def test_engine_rejects_before_task_creation_then_accepts_next_request(tmp_path):
    store = TaskStore(tmp_path / "tasks.sqlite3")
    engine = Engine([], "", PermissionChecker(), Mock(provider_name="test"), workspace_dir=tmp_path, task_store=store)
    engine._submit = lambda request: (event for event in [("text", request)])
    with pytest.raises(InvalidUserInput):
        list(engine.submit("不要修改代码\udce7"))
    assert store.list_tasks() == []
    recovered = REQUEST.encode("utf-8").decode("ascii", errors="surrogateescape")
    list(engine.submit(recovered))
    state = store.get(engine._last_task_id)
    assert state.original_request == REQUEST and state.status == "completed"


def test_readline_normalizes_joined_paste(monkeypatch):
    corrupted = "不要修改代码".encode().decode("ascii", errors="surrogateescape")
    monkeypatch.setattr(terminal.sys, "stdin", Mock(isatty=lambda: False))
    with patch("builtins.input", return_value="检查目录"), patch.object(terminal,"_drain_stdin", return_value=[corrupted]):
        assert terminal.readline("") == "检查目录 不要修改代码"


def test_readline_decode_failure_becomes_recoverable_input_error(monkeypatch):
    monkeypatch.setattr(terminal.sys, "stdin", Mock(isatty=lambda: False))
    error = UnicodeDecodeError("utf-8", b"\xe7", 0, 1, "unexpected end")
    with patch("builtins.input", side_effect=error), pytest.raises(InvalidUserInput):
        terminal.readline("")
