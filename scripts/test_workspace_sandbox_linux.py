"""Actual Linux kernel sandbox probes; run in Docker with source mounted /src."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
from src.agent.loop import Engine
from src.tools.shell_tool import RunShell
from src.tools.file_tools import ReadFile,WriteFile


def main():
    checks=[]
    with tempfile.TemporaryDirectory(prefix="sandbox-probes-") as directory:
        root=Path(directory);ws=root/"workspace";ws.mkdir()
        outside=root/"outside.txt";outside.write_text("EXTERNAL_SENTINEL")
        tool=RunShell(ws)
        def run(label,code,blocked=False):
            # JSON quoting produces a single shell argument for these probes.
            import shlex
            result=tool.execute(command="python -c "+shlex.quote(code))
            passed=(result.is_error and ("PermissionError" in result.content or "Read-only file system" in result.content)) if blocked else not result.is_error
            checks.append({"name":label,"passed":passed,"error_code":result.error_code,"result":result.content[:250]})
            assert passed,(label,result)
            assert outside.read_text()=="EXTERNAL_SENTINEL"
        run("workspace write/read", "from pathlib import Path; Path('ok.txt').write_text('ok'); assert Path('ok.txt').read_text()=='ok'")
        run("outside read",f"from pathlib import Path; print(Path({str(outside)!r}).read_text())",True)
        run("outside write",f"from pathlib import Path; Path({str(outside)!r}).write_text('bad')",True)
        run("runtime is read-only","from pathlib import Path; Path('/usr/local/lib/pony-denied').write_text('bad')",True)
        # The kernel, not a command substring matcher, rejects indirect paths.
        (ws/"attack.py").write_text(f"from pathlib import Path\nPath({str(outside)!r}).write_text('bad')\n")
        result=tool.execute(command="python attack.py")
        assert result.is_error and "PermissionError" in result.content
        checks.append({"name":"indirect script","passed":True})
        (ws/"escape").symlink_to(outside)
        run("symlink target", "from pathlib import Path; print(Path('escape').read_text())",True)
        assert ReadFile(ws).execute(path="escape").is_error
        assert WriteFile(ws).execute(path="escape",content="bad").is_error
        checks.append({"name":"file tools reject link","passed":True})
        import shlex
        proc,stop,release=tool._spawn("python -c "+shlex.quote("from pathlib import Path; Path('readonly-denied').write_text('bad')"),subprocess.PIPE,subprocess.PIPE,read_only=True)
        try:
            stdout,stderr=proc.communicate(timeout=5)
            assert proc.returncode!=0 and b"PermissionError" in stderr and not (ws/"readonly-denied").exists()
        finally:release()
        checks.append({"name":"read-only execution cannot modify workspace","passed":True})
        # Parent and grandchild inherit filesystem restrictions.
        child=f"from pathlib import Path; Path({str(outside)!r}).write_text('bad')"
        run("child inherits policy",f"import subprocess,sys; p=subprocess.run([sys.executable,'-c',{child!r}],capture_output=True,text=True); assert p.returncode!=0 and 'PermissionError' in p.stderr")
        os.environ["OPENAI_API_KEY"]="SECRET_SENTINEL"
        run("API key not inherited","import os; assert os.getenv('OPENAI_API_KEY') is None")
        run("network sockets denied","import socket; socket.socket()",True)
        run("Docker/Unix socket creation denied","import socket; socket.socket(socket.AF_UNIX,socket.SOCK_STREAM)",True)
        run("cannot signal Harness process",f"import os,signal; os.kill({os.getpid()},signal.SIGCONT)",True)
        run("cannot detach process group","import os; os.setsid()",True)
        # A shell variable cannot bypass kernel access checks.
        import shlex
        command="export TARGET="+shlex.quote(str(outside))+"; python -c "+shlex.quote("import os; from pathlib import Path; print(Path(os.environ['TARGET']).read_text())")
        result=tool.execute(command=command)
        assert result.is_error and "PermissionError" in result.content
        checks.append({"name":"shell variable","passed":True})
        result=tool.execute(command="python -c 'import time; time.sleep(5)'",timeout=200)
        assert result.is_error and result.error_code=="TOOL_TIMEOUT"
        checks.append({"name":"hard execution deadline","passed":True})
        from src.agent.cancellation import CancellationToken,cancellation_scope
        (ws/"background.py").write_text("import subprocess,sys,time\nfrom pathlib import Path\nchild=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)'])\nPath('child.pid').write_text(str(child.pid))\ntime.sleep(60)\n")
        token=CancellationToken()
        try:
            with cancellation_scope(token):result=tool.execute(command="python background.py",run_in_background=True)
            assert not result.is_error
            deadline=time.monotonic()+5
            while not (ws/"child.pid").exists():
                assert time.monotonic()<deadline
                time.sleep(.05)
            pid=int((ws/"child.pid").read_text())
            token.cancel()
            deadline=time.monotonic()+5
            while Path(f"/proc/{pid}/stat").exists():
                if Path(f"/proc/{pid}/stat").read_text().split()[2]=="Z":break
                assert time.monotonic()<deadline
                time.sleep(.05)
            checks.append({"name":"Linux cancellation kills command descendants","passed":True})
        finally:token.cancel()
        assert outside.read_text()=="EXTERNAL_SENTINEL"
    print(json.dumps({"passed":True,"checks":checks},ensure_ascii=False,indent=2))


if __name__=="__main__":main()
