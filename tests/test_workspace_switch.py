from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import main
from src.repl import WorkspaceSwitch, run_repl


def test_cd_switches_workspace_and_validates_path(tmp_path):
    original = tmp_path / "original"
    target = tmp_path / "target"
    original.mkdir()
    target.mkdir()
    lines = iter(["/cd missing", "/cd", '/cd "../target"'])
    permission = SimpleNamespace(mode=SimpleNamespace(value="ask"))

    with patch("src.terminal.readline", side_effect=lambda _: next(lines)):
        with pytest.raises(WorkspaceSwitch) as switched:
            run_repl(None, permission, None, workspace=str(original))

    assert switched.value.workspace == target.resolve()


def test_main_restarts_in_new_workspace(tmp_path):
    target = tmp_path / "target"
    target.mkdir()
    seen = []

    def run_once(args):
        seen.append((Path(args.workspace), args.resume))
        if len(seen) == 1:
            raise WorkspaceSwitch(target)

    with patch("sys.argv", ["main.py", "--workspace", str(tmp_path), "--resume"]):
        with patch("main.run", side_effect=run_once):
            main.main()

    assert seen == [(tmp_path, True), (target, False)]
