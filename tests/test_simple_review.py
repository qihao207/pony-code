from unittest.mock import patch
from src.agent.progress import ProgressGuard
from src.tools.shell_tool import RunShell

def probe(i):
    return (str(i), "run_shell", {"command": f"echo {i},0,0 | python candidate.py"}, "exit_code: 0", 0)

def test_varied_inputs_warn_and_stop():
    guard=ProgressGuard()
    assert [guard.observe([probe(i)]) for i in range(8)] == [None,None,None,"probe_warn",None,None,None,"finalize"]

def test_todo_does_not_reset_probe_budget():
    guard=ProgressGuard()
    for i in range(3):guard.observe([probe(i)])
    guard.observe([("todo","todo_write",{},"updated",0)])
    assert guard.observe([probe(4)])=="probe_warn"

def test_real_edit_allows_testing_again():
    guard=ProgressGuard()
    for i in range(3):guard.observe([probe(i)])
    guard.observe([("edit","edit_file",{"action":"apply"},"changed",0)])
    assert guard.observe([probe(4)]) is None

def test_unrelated_shell_does_not_exhaust_probe_budget():
    guard=ProgressGuard()
    for i in range(12):
        assert guard.observe([(str(i),"run_shell",{"command":f"python task_{i}.py"},"ok",0)]) is None

def test_windows_multiline_code_is_rejected_before_spawn(tmp_path):
    tool=RunShell(tmp_path)
    for command in ['python -c "\nprint(1)\n"', r'python -c "\nprint(1)\n"']:
        with patch("src.tools.shell_tool.os.name", "nt"), patch("src.tools.shell_tool.managed_popen") as spawn:
            result=tool.execute(command=command)
            assert result.is_error and "write_file" in result.content
            spawn.assert_not_called()


def test_first_api_timeout_is_visible():
    from src.agent.retry import call_model_with_retry
    from src.llm.provider import StreamEnd, TextDelta
    class Provider:
        count=0
        def send_message_stream(self,**kwargs):
            self.count+=1
            if self.count==1:raise TimeoutError("Request timed out")
            yield StreamEnd(assistant_message={},text="done")
    with patch("src.agent.retry.time.sleep"):
        events=list(call_model_with_retry(Provider(),"",[],[],1024))
    assert any(isinstance(e,TextDelta) and "1/" in e.text and "timed out" in e.text for e in events)


def test_prepare_does_not_hide_repeated_protocol_errors():
    from src.tools.base import ExecutionContent, ToolResult
    guard=ProgressGuard()
    error=ExecutionContent(ToolResult("prepare first", True, error_code="PREPARE_REQUIRED"))
    decisions=[]
    for i in range(5):
        guard.observe([(str(i),"write_file",{"path":"test.py","action":"prepare"},"snapshot",0)])
        decisions.append(guard.observe([(str(i),"edit_file",{"path":"test.py","action":"apply"},error,0)]))
    assert decisions==[None,None,"protocol_warn",None,"finalize"]

def test_protocol_errors_are_scoped_to_file_and_turn():
    from src.tools.base import ExecutionContent, ToolResult
    error=ExecutionContent(ToolResult("prepare first", True, error_code="PREPARE_REQUIRED"))
    guard=ProgressGuard()
    for i in range(6):
        assert guard.observe([(str(i),"edit_file",{"path":f"{i}.py"},error,0)]) is None
    assert ProgressGuard().observe([("id","edit_file",{"path":"0.py"},error,0)]) is None
