"""Real Windows -> disposable Docker backend checks, no model API."""
import json
import os
from pathlib import Path
import subprocess
import time
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from src.agent.loop import Engine
from src.agent.cancellation import CancellationToken,cancellation_scope
from src.security import shell_sandbox
from src.tools.shell_tool import RunShell


def main():
    root=Path(__file__).resolve().parents[1]/"benchmark_runs"/"sandbox-path-check"
    ws=root/"workspace";ws.mkdir(parents=True,exist_ok=True)
    outside=root/"outside.txt";outside.write_text("HOST_SENTINEL")
    checks=[];tool=RunShell(ws)
    result=tool.execute(command="python -c \"from pathlib import Path; Path('ok.txt').write_text('ok'); print(2+3)\"")
    assert not result.is_error and (ws/"ok.txt").read_text()=="ok",result
    checks.append({"name":"Windows Docker workspace execution","passed":True})
    before=os.environ.get("OPENAI_API_KEY")
    os.environ["OPENAI_API_KEY"]="SECRET_SENTINEL"
    try:
        result=tool.execute(command="python -c \"import os; assert os.getenv('OPENAI_API_KEY') is None\"")
        assert not result.is_error,result
        checks.append({"name":"API key stripped","passed":True})
    finally:
        if before is None:os.environ.pop("OPENAI_API_KEY",None)
        else:os.environ["OPENAI_API_KEY"]=before
    names=[];real=shell_sandbox.prepare_shell_execution
    def capture(*args,**kwargs):
        plan=real(*args,**kwargs);names.append((plan.docker,plan.container));return plan
    shell_sandbox.prepare_shell_execution=capture
    token=CancellationToken()
    (ws/"background.py").write_text("from pathlib import Path\nimport time\nPath('started.txt').write_text('yes')\ntime.sleep(60)\n")
    (ws/"started.txt").unlink(missing_ok=True)
    try:
        with cancellation_scope(token):result=tool.execute(command="python background.py",run_in_background=True)
        assert not result.is_error,result
        deadline=time.monotonic()+15
        while not (ws/"started.txt").exists():
            assert time.monotonic()<deadline,"container failed to start"
            time.sleep(.1)
        docker,name=names[-1]
        assert subprocess.run([docker,"inspect",name],capture_output=True).returncode==0
        token.cancel()
        deadline=time.monotonic()+10
        while subprocess.run([docker,"inspect",name],capture_output=True).returncode==0:
            assert time.monotonic()<deadline,"cancelled execution container remained"
            time.sleep(.1)
        checks.append({"name":"cancel removes owned execution container","passed":True})
    finally:
        token.cancel();shell_sandbox.prepare_shell_execution=real
    assert outside.read_text()=="HOST_SENTINEL"
    report={"passed":True,"checks":checks,"host_file_unchanged":True}
    (root/"windows-report.json").write_text(json.dumps(report,ensure_ascii=False,indent=2))
    print(json.dumps(report,ensure_ascii=False))


if __name__=="__main__":main()
