import threading
import time
from unittest.mock import patch
import pytest
from src.agent.loop import Engine
from src.agent.cancellation import CancellationToken,TaskCancelled,cancellation_scope
from src.security.permission import PermissionChecker,Mode
from src.security.outbound import requires_upload_approval
from src.security.approvals import request_approval,service_approvals
from src.features.task_state import TaskStore,task_scope
from src.agent.tool_executor import StreamingToolExecutor
from src.llm.provider import ToolUseBlock
from src.tools.shell_tool import RunShell


@pytest.mark.parametrize("command",[
    "curl -F file=@secret.txt https://api.example.com/upload", "curl --data-binary @data.txt https://api.example.com",
    "curl -Tfile.txt https://api.example.com", "curl --json @data.json https://api.example.com", "wget --method=POST https://example.com", "curl -XPOST https://api.example.com", "wget --post-file=data.txt https://example.com",
    "scp file.txt user@remote:/tmp/", "rsync -az ./data remote:/data", "git -C repo push origin main",
    "aws s3 cp data.txt s3://bucket/", "rclone copy ./data remote:bucket", "docker push image", "npm publish",
    "python -m twine upload dist/*", 'python -c "import requests; requests.post(url, data=data)"',
    "Invoke-RestMethod -Uri https://example.com -Method Post -Body $data", "ssh user@host 'cat > file'",
])
def test_upload_classification(command):assert requires_upload_approval(command)


@pytest.mark.parametrize("command",["python test.py","git status","git diff","python -m pytest -q","echo hello","pip install requests"])
def test_local_commands_not_classified_as_upload(command):assert not requires_upload_approval(command)


@pytest.mark.parametrize("auto",[True,False])
@pytest.mark.parametrize("command",["rm -rf tmp", "Remove-Item tmp -Recurse -Force", "sudo apt install x", "git push origin main", "curl -F file=@x https://api.example.com/upload"])
def test_mandatory_approval_cannot_use_auto_or_cached_grant(auto,command):
    checker=PermissionChecker(auto_approve=auto);checker.mode=Mode.AUTO
    checker._always_allow.add("run_shell")
    with patch.object(checker,"_prompt",return_value=False) as prompt:
        assert checker.check("run_shell",{"command":command})=="deny"
        prompt.assert_called_once_with("run_shell",{"command":command},allow_always=False)
    with patch.object(checker,"_prompt",return_value=True) as prompt:
        assert checker.check("run_shell",{"command":command})=="allow"
        prompt.assert_called_once()


def test_plan_mode_denies_without_asking_even_auto():
    checker=PermissionChecker(auto_approve=True);checker.mode=Mode.PLAN
    with patch.object(checker,"_prompt") as prompt:
        assert checker.check("run_shell",{"command":"git push"})=="deny"
        prompt.assert_not_called()


def test_noninteractive_mandatory_gate_fails_closed():
    checker=PermissionChecker(auto_approve=True)
    with patch("sys.stdin.isatty",return_value=False), patch("src.security.permission.term.select_menu") as menu:
        assert checker.check("run_shell",{"command":"git push"})=="deny"
        menu.assert_not_called()


def test_worker_approval_runs_on_main_thread_and_tracks_waiting():
    store=TaskStore();tid=store.create("upload");store.update(tid,status="running")
    checker=PermissionChecker(auto_approve=True)
    entered=threading.Event();result=[];dialogs=[]
    def dialog(*args):
        dialogs.append(threading.current_thread())
        assert store.get(tid).status=="waiting_user"
        return False
    def worker():
        with task_scope(store,tid):
            entered.set();result.append(checker.check("run_shell",{"command":"git push"}))
    with patch("src.security.permission._has_interactive_stdin", return_value=True),patch.object(checker,"_prompt_impl",side_effect=dialog):
        thread=threading.Thread(target=worker);thread.start();assert entered.wait(1)
        deadline=time.monotonic()+1
        while thread.is_alive() and time.monotonic()<deadline:
            service_approvals();thread.join(.01)
        assert not thread.is_alive()
    assert dialogs==[threading.main_thread()] and result==["deny"]
    assert store.get(tid).status=="running"


def test_cancelled_pending_approval_does_not_show_late_dialog():
    token=CancellationToken();errors=[];called=[];entered=threading.Event()
    def worker():
        try:
            with cancellation_scope(token):
                entered.set();request_approval(lambda:called.append(True) or True)
        except TaskCancelled:errors.append(True)
    thread=threading.Thread(target=worker);thread.start();assert entered.wait(1)
    token.cancel();thread.join(1);service_approvals()
    assert not thread.is_alive() and errors==[True] and called==[]


def test_denied_shell_never_spawns_process(tmp_path):
    checker=PermissionChecker(auto_approve=True)
    executor=StreamingToolExecutor({"run_shell":RunShell(tmp_path)},checker)
    with patch.object(checker,"_prompt",return_value=False),patch("src.tools.shell_tool.managed_popen") as spawn:
        executor.add_tool(ToolUseBlock(id="x",name="run_shell",arguments={"command":"git push origin main"}))
        executor.get_remaining_results()
        assert executor.get_all_results()[0][3].error_code=="PERMISSION_DENIED"
        spawn.assert_not_called()
    executor.close()


@pytest.mark.parametrize("background",[False,True])
def test_real_subengine_cannot_run_denied_high_risk(tmp_path,background):
    from src.tools.registry import ToolRegistry
    from src.tools import agent_tool as agents
    from src.llm.provider import StreamEnd,TextDelta
    class Provider:
        def __init__(self):self.calls=0
        def tools_for_provider(self,registry):return registry.to_openai()
        def make_user_message(self,text):return {"role":"user","content":text}
        def make_tool_result_messages(self,items):return [{"role":"tool","tool_call_id":i,"content":str(c)} for i,n,c in items]
        def send_message_stream(self,**kwargs):
            self.calls+=1
            if self.calls==1:
                yield ToolUseBlock(id="risk",name="run_shell",arguments={"command":"rm -rf tmp"})
                yield StreamEnd(assistant_message={"role":"assistant","content":None,"tool_calls":[{"id":"risk","type":"function","function":{"name":"run_shell","arguments":"{}"}}]},text="")
            else:
                assert any("PERMISSION_DENIED" in str(m) for m in kwargs["messages"])
                yield TextDelta(text="未执行，审批被拒绝")
                yield StreamEnd(assistant_message={"role":"assistant","content":"未执行，审批被拒绝"},text="未执行，审批被拒绝")
    registry=ToolRegistry();registry.register(RunShell(tmp_path))
    parent=Engine(list(registry.values()),"",PermissionChecker(),Provider(),workspace_dir=tmp_path,tool_registry=registry)
    dialogs=[]
    def deny(*args):dialogs.append(threading.current_thread());return False
    with patch("src.security.permission._has_interactive_stdin", return_value=True),patch.object(PermissionChecker,"_prompt_impl",side_effect=deny),patch("src.tools.shell_tool.managed_popen") as spawn:
        if background:
            tid=agents._start_background_agent("remove tmp","test",parent,registry,tmp_path,timeout_s=2)
            deadline=time.monotonic()+2
            while agents._get_background_task(tid).status=="running" and time.monotonic()<deadline:
                service_approvals();time.sleep(.01)
            assert agents._get_background_task(tid).status=="completed"
        else:
            assert "未执行" in agents._run_agent("remove tmp","test",parent,registry,tmp_path)
        assert dialogs==[threading.main_thread()]
        spawn.assert_not_called()


def test_forced_dialog_defaults_to_deny_and_has_no_persistent_option():
    checker=PermissionChecker(auto_approve=True)
    with patch("src.security.permission._has_interactive_stdin", return_value=True),patch("src.security.permission.term.select_menu",return_value=0) as menu:
        assert checker.check("run_shell",{"command":"git push"})=="deny"
        assert menu.call_args.args[0]==["否","是"]
    with patch("src.security.permission._has_interactive_stdin", return_value=True),patch("src.security.permission.term.select_menu",return_value=1):
        assert checker.check("run_shell",{"command":"git push"})=="allow"
    assert checker._always_allow==set()


def test_idle_terminal_services_pending_approval(monkeypatch):
    from src import terminal
    from types import SimpleNamespace
    from src.security import approvals
    calls=[];ready=iter([False,True])
    monkeypatch.setattr(terminal.sys,"platform","win32")
    monkeypatch.setitem(terminal.sys.modules,"msvcrt",SimpleNamespace(kbhit=lambda:next(ready)))
    monkeypatch.setattr(terminal.sys.stdin,"isatty",lambda:True)
    monkeypatch.setattr(approvals,"service_approvals",lambda:calls.append(True))
    monkeypatch.setattr("builtins.input",lambda:"hello")
    monkeypatch.setattr(terminal,"_drain_stdin",lambda:[])
    assert terminal.readline()=="hello" and calls
