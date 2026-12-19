"""Fail-closed launch policy and worker environment, without Docker dependency."""
import os
from pathlib import Path
from types import SimpleNamespace
import pytest
from src.agent.loop import Engine
from src.security import shell_sandbox


def test_windows_plan_isolated_mounts_resources_and_no_secrets(tmp_path,monkeypatch):
    monkeypatch.setattr(shell_sandbox.sys,"platform","win32")
    monkeypatch.setattr(shell_sandbox.shutil,"which",lambda name:"docker.exe")
    monkeypatch.setenv("OPENAI_API_KEY","secret")
    plan=shell_sandbox.prepare_shell_execution("python test.py",tmp_path)
    try:
        assert plan.argv[0]=="docker.exe"
        assert "--read-only" in plan.argv and "--pids-limit" in plan.argv
        assert plan.argv[plan.argv.index("--network")+1]=="none"
        assert "secret" not in str(plan.env)+str(plan.argv)
        assert not any("docker.sock" in s for s in plan.argv)
        assert sum(s.startswith("type=bind") for s in plan.argv)==2
    finally:plan.scratch.cleanup()


def test_missing_docker_is_fail_closed(tmp_path,monkeypatch):
    monkeypatch.setattr(shell_sandbox.sys,"platform","win32")
    monkeypatch.setattr(shell_sandbox.shutil,"which",lambda name:None)
    monkeypatch.setattr(Path,"is_file",lambda self:False)
    with pytest.raises(shell_sandbox.SandboxUnavailable):shell_sandbox.prepare_shell_execution("python test.py",tmp_path)


def test_linux_launches_restricted_worker(tmp_path,monkeypatch):
    monkeypatch.setattr(shell_sandbox.sys,"platform","linux")
    plan=shell_sandbox.prepare_shell_execution("python test.py",tmp_path)
    try:
        assert plan.argv[1]=="-I" and Path(plan.argv[2]).name=="shell_worker.py"
        assert plan.argv[-3]=="python test.py"
    finally:plan.close()


def test_container_cleanup_uses_owned_name_only(tmp_path,monkeypatch):
    calls=[]
    monkeypatch.setattr(shell_sandbox.subprocess,"run",lambda args,**kwargs:calls.append(args))
    plan=shell_sandbox.ShellExecution([],{},None,"docker","pony-exec-test")
    plan.stop()
    assert calls==[["docker","rm","-f","pony-exec-test"]]


def test_landlock_failure_never_executes_command(tmp_path,monkeypatch,capsys):
    from src.security import shell_worker
    monkeypatch.setattr(shell_worker.sys,"argv",["worker",str(tmp_path),str(tmp_path),"touch bad"])
    def denied(*args):raise OSError("unsupported kernel")
    monkeypatch.setattr(shell_worker,"restrict_filesystem",denied)
    monkeypatch.setattr(shell_worker.os,"execv",lambda *a:pytest.fail("unconfined execution"))
    assert shell_worker.main()==125
    assert "SANDBOX_UNAVAILABLE" in capsys.readouterr().err



def test_worker_source_snapshot_cannot_be_reloaded_from_workspace(tmp_path,monkeypatch):
    monkeypatch.setattr(shell_sandbox.sys,"platform","linux")
    monkeypatch.setattr(shell_sandbox,"_WORKER_SOURCE",b"trusted worker")
    original=Path.read_bytes
    monkeypatch.setattr(Path,"read_bytes",lambda self:pytest.fail("source reread"))
    plan=shell_sandbox.prepare_shell_execution("python test.py",tmp_path)
    try:assert original(Path(plan.argv[2]))==b"trusted worker"
    finally:plan.close()



def test_execution_rejects_preexisting_hardlink_alias(tmp_path):
    workspace=tmp_path/"ws";workspace.mkdir()
    outside=tmp_path/"outside";outside.write_text("private")
    try:
        os.link(outside,workspace/"alias")
    except OSError:
        pytest.skip("Hard links unavailable in this environment")
    with pytest.raises(shell_sandbox.SandboxUnavailable):shell_sandbox.prepare_shell_execution("python test.py",workspace)
    assert outside.read_text()=="private"



def test_workspace_cannot_include_launcher_temp_root(tmp_path,monkeypatch):
    monkeypatch.setattr(shell_sandbox.tempfile,"gettempdir",lambda:str(tmp_path))
    with pytest.raises(shell_sandbox.SandboxUnavailable):shell_sandbox.prepare_shell_execution("python test.py",tmp_path)
