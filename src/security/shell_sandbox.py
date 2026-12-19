"""Fail-closed shell execution: Landlock on Linux, disposable Docker on Windows."""
from dataclasses import dataclass
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import uuid
import stat


_WORKER_SOURCE = Path(__file__).with_name("shell_worker.py").read_bytes()


class SandboxUnavailable(RuntimeError):pass


@dataclass
class ShellExecution:
    argv: list
    env: dict
    scratch: object
    docker: str | None = None
    container: str | None = None

    def stop(self):
        if self.docker and self.container:
            options={"creationflags":subprocess.CREATE_NO_WINDOW} if os.name=="nt" else {}
            subprocess.run([self.docker,"rm","-f",self.container],capture_output=True,timeout=10,**options)

    def close(self):
        try:self.stop()
        finally:
            if self.scratch:self.scratch.cleanup()


def shell_environment():
    return {k:v for k,v in os.environ.items() if k in {
        "PATH","SystemRoot","SYSTEMROOT","WINDIR","COMSPEC","TEMP","TMP","PATHEXT"}}



def validate_workspace_links(workspace):
    """Reject existing hard-link aliases before granting access to a tree.

    Directory links are not traversed; the kernel policy handles their targets.
    """
    from src.agent.cancellation import check_cancelled
    pending=[Path(workspace)]
    while pending:
        check_cancelled()
        directory=pending.pop()
        with os.scandir(directory) as entries:
            for entry in entries:
                info=os.lstat(entry.path)  # Windows DirEntry metadata does not reliably include link counts.
                if stat.S_ISLNK(info.st_mode) or getattr(info,"st_file_attributes",0)&0x400:
                    continue
                if stat.S_ISREG(info.st_mode) and info.st_nlink>1:
                    raise SandboxUnavailable("Workspace contains a hard-linked file; remove the alias before execution")
                if stat.S_ISDIR(info.st_mode):pending.append(Path(entry.path))


def prepare_shell_execution(command, workspace, timeout_s=600, *, read_only=False):
    workspace=Path(workspace).resolve(strict=True)
    if workspace==Path(workspace.anchor) or workspace==Path.home().resolve():
        raise SandboxUnavailable("Workspace cannot be a filesystem root or user home")
    if Path(tempfile.gettempdir()).resolve().is_relative_to(workspace):
        raise SandboxUnavailable("Workspace cannot contain the trusted temporary launcher directory")
    validate_workspace_links(workspace)
    scratch=tempfile.TemporaryDirectory(prefix="pony-shell-")
    worker=Path(scratch.name)/"shell_worker.py"
    worker.write_bytes(_WORKER_SOURCE)
    if sys.platform=="linux":
        executable=Path(getattr(sys,"_base_executable",sys.executable)).resolve()
        if executable.is_relative_to(workspace):
            scratch.cleanup();raise SandboxUnavailable("Trusted Python runtime must be outside workspace")
        return ShellExecution([str(executable),"-I",str(worker),str(workspace),scratch.name,command,str(min(timeout_s,600)),"read-only" if read_only else "read-write"],shell_environment(),scratch)
    if sys.platform!="win32":
        scratch.cleanup();raise SandboxUnavailable("No supported shell sandbox for this platform")
    docker=os.getenv("PONY_DOCKER_BIN") or shutil.which("docker")
    if docker and not Path(docker).is_file() and not shutil.which(docker):
        docker=None
    if not docker:
        scratch.cleanup();raise SandboxUnavailable("Docker required on Windows; native shell execution disabled")
    name="pony-exec-"+uuid.uuid4().hex
    # Only the selected workspace and a single read-only launcher are mounted.
    # Runtime API keys, memory, task databases outside workspace and Docker socket are not passed.
    if "," in str(workspace) or "," in scratch.name:
        scratch.cleanup();raise SandboxUnavailable("Docker mount paths containing commas are unsupported")
    argv=[docker,"run","--pull","never","--rm","--name",name,"--label","pony.execution=true",
          "--network","none","--read-only","--cap-drop","ALL","--security-opt","no-new-privileges",
          "--cpus","2","--memory","1g","--memory-swap","1g","--pids-limit","128",
          "--user","1000:1000","--tmpfs","/tmp:rw,nosuid,nodev,size=128m,mode=1777",
          "--mount",f"type=bind,source={workspace},target=/workspace"+(",readonly" if read_only else ""),
          "--mount",f"type=bind,source={scratch.name},target=/pony-launcher,readonly",
          "--workdir","/workspace","--entrypoint","python",os.getenv("PONY_EXECUTION_IMAGE","pony-code:latest"),
          "-I","/pony-launcher/shell_worker.py","/workspace","/tmp",command,str(min(timeout_s,600)),"read-only" if read_only else "read-write"]
    return ShellExecution(argv,shell_environment(),scratch,docker,name)
