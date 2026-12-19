"""Workspace paths across OS syntax, links, tool traversal and write handles."""
import os
from pathlib import Path
import pytest
from src.agent.loop import Engine
from src.tools.file_tools import ReadFile,WriteFile,ListFiles,SearchFiles,GlobTool,safe_path
from src.tools.git_tools import GitDiff
from src.security.workspace_paths import read_workspace_bytes,write_workspace_text


@pytest.mark.parametrize("path",["../secret","a/../../secret","/etc/passwd",r"C:\secret",r"C:secret",r"\\server\share\secret",r"\\?\C:\secret",r"\rooted", "file.txt:stream", "NUL", "con.txt", "LPT1.log", "folder./file", "folder /file", "bad\x00name"])
def test_unsafe_names_rejected(tmp_path,path):
    with pytest.raises(ValueError):safe_path(path,tmp_path)
    assert ReadFile(tmp_path).execute(path=path).is_error
    assert WriteFile(tmp_path).execute(path=path,content="bad").is_error


def test_regular_nested_file_creation_and_read(tmp_path):
    tool=WriteFile(tmp_path)
    assert not tool.execute(path="nested/a.txt",content="中文").is_error
    assert ReadFile(tmp_path).execute(path="nested/a.txt").content=="中文"


@pytest.mark.parametrize("folder",[".git",".sessions",".GIT",".SESSIONS"])
def test_internal_state_cannot_be_written(tmp_path,folder):
    assert WriteFile(tmp_path).execute(path=f"{folder}/state",content="bad").is_error
    assert not (tmp_path/folder).exists()


def test_hardlink_cannot_modify_external_inode(tmp_path):
    ws=tmp_path/"ws";ws.mkdir();outside=tmp_path/"secret";outside.write_text("safe")
    try:
        os.link(outside,ws/"alias")
    except OSError:
        pytest.skip("Hard links unavailable in this environment")
    assert ReadFile(ws).execute(path="alias").is_error
    assert WriteFile(ws).execute(path="alias",content="bad").is_error
    assert outside.read_text()=="safe"


def test_links_are_not_followed_by_read_write_search_glob(tmp_path):
    ws=tmp_path/"ws";ws.mkdir();outside=tmp_path/"secret";outside.write_text("SECRET_SENTINEL")
    try:(ws/"alias").symlink_to(outside)
    except OSError:pytest.skip("OS does not grant symlink creation")
    assert ReadFile(ws).execute(path="alias").is_error
    assert WriteFile(ws).execute(path="alias",content="bad").is_error
    assert SearchFiles(ws).execute(query="SECRET_SENTINEL").content.startswith("No matches")
    assert "alias" not in GlobTool(ws).execute(pattern="*").content
    assert "alias" not in ListFiles(ws).execute().content
    assert outside.read_text()=="SECRET_SENTINEL"


@pytest.mark.parametrize("pattern",["../*","/tmp/*",r"C:\*",":(top)*"])
def test_glob_and_git_paths_do_not_escape(tmp_path,pattern):
    assert GlobTool(tmp_path).execute(pattern=pattern).is_error
    assert GitDiff(tmp_path).execute(path=pattern).is_error


def test_windows_handle_or_linux_dirfd_blocks_link_substitution(tmp_path,monkeypatch):
    import src.security.workspace_paths as paths
    ws=tmp_path/"ws";ws.mkdir();outside=tmp_path/"secret";outside.write_text("safe")
    target=ws/"target";target.write_text("original")
    original=paths.resolve_workspace
    swapped=[]
    def resolve(*args,**kwargs):
        result=original(*args,**kwargs)
        if not swapped:
            target.unlink()
            try:target.symlink_to(outside)
            except OSError:pytest.skip("OS does not grant symlink creation")
            swapped.append(True)
        return result
    monkeypatch.setattr(paths,"resolve_workspace",resolve)
    with pytest.raises((ValueError,OSError)):write_workspace_text(target,ws,"bad")
    assert outside.read_text()=="safe"



def test_skill_reference_and_project_instruction_links_do_not_leak(tmp_path):
    from src.features.skills import Skill
    from src.context import load_project_instructions
    outside=tmp_path/"secret";outside.write_text("SECRET_CONTENT")
    ws=tmp_path/"ws";ws.mkdir()
    try:
        (ws/"reference.txt").symlink_to(outside)
        (ws/"CLAUDE.md").symlink_to(outside)
    except OSError:pytest.skip("OS does not grant symlink creation")
    skill=Skill("s","s","safe body",files=[str(ws/"reference.txt")],source=str(ws))
    assert "SECRET_CONTENT" not in skill.get_prompt()
    assert "SECRET_CONTENT" not in load_project_instructions(ws)


def test_archive_link_cannot_overwrite_external_file(tmp_path):
    from src.context import _budget_string
    ws=tmp_path/"ws";ws.mkdir();outside=tmp_path/"outside";outside.mkdir()
    try:(ws/".pony-output").symlink_to(outside,target_is_directory=True)
    except OSError:pytest.skip("OS does not grant symlink creation")
    with pytest.raises(ValueError):_budget_string("x"*5000,4000,"read_file",ws)
    assert list(outside.iterdir())==[]



@pytest.mark.parametrize("root",[Path(Path.cwd().anchor),Path.home()])
def test_application_rejects_overbroad_workspace(root):
    from src.workspace.sandbox import WorkspaceSandbox
    with pytest.raises(ValueError):WorkspaceSandbox(root)


def test_workspace_is_directory_not_file(tmp_path):
    from src.workspace.sandbox import WorkspaceSandbox
    file=tmp_path/"file";file.write_text("data")
    with pytest.raises(ValueError):WorkspaceSandbox(file)
