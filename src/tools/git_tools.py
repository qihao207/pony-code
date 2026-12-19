# Git 仓库操作工具
"""Git-related tools — read-only operations only."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any
import shlex
import os

from src.tools.base import Tool, ToolResult


class GitDiff(Tool):
    """Show git diff of working-tree or staged changes."""

    MAX_OUTPUT = 12000
    MAX_RESULT_CHARS = 20_000

    def __init__(self, workspace_dir: Path) -> None:
        self._ws = workspace_dir.resolve()

    @property
    def maxResultSizeChars(self) -> int:
        return self.MAX_RESULT_CHARS

    # ------------------------------------------------------------------
    # Tool metadata
    # ------------------------------------------------------------------

    @property
    def name(self) -> str:
        return "git_diff"

    @property
    def description(self) -> str:
        return "显示 git 工作区或暂存区的差异（只读）"

    @property
    def input_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Path relative to workspace (default '.')",
                },
                "staged": {
                    "type": "boolean",
                    "description": "Show staged changes instead of unstaged (default false)",
                },
                "offset": {
                    "type": "integer", "minimum": 0,
                    "description": "字符偏移，默认 0；输出未结束时按 next_offset 继续读取",
                },
            },
            "required": [],
        }

    # -- tool protocol --------------------------------------------------

    def is_read_only(self) -> bool:
        return True

    def get_activity_description(self, **kwargs: Any) -> str | None:
        staged = kwargs.get("staged", False)
        path = kwargs.get("path", ".")
        label = "staged" if staged else "working tree"
        return f"Git diff ({label})"

    # ------------------------------------------------------------------
    # Execution
    # ------------------------------------------------------------------

    def _run_git(self, args, timeout):
        from src.tools.shell_tool import RunShell
        safe_root="/workspace" if os.name=="nt" else str(self._ws)
        args=[args[0],"-c",f"safe.directory={safe_root}",*args[1:]]
        proc,stop,release=RunShell(self._ws)._spawn(shlex.join(args),subprocess.PIPE,subprocess.PIPE,
                                                timeout,read_only=True)
        try:
            out,err=proc.communicate(timeout=timeout+10)
            return subprocess.CompletedProcess(args,proc.returncode,
                out.decode("utf-8",errors="replace").replace("\r\n","\n").replace("\r","\n"),err.decode("utf-8",errors="replace"))
        except BaseException:
            stop();raise
        finally:release()

    def execute(self, **kwargs: Any) -> ToolResult:
        target = kwargs.get("path", ".")
        try:
            from src.security.workspace_paths import resolve_workspace
            resolve_workspace(target,self._ws)
            if target.startswith(":"):
                raise ValueError("Git pathspec magic is forbidden")
        except (ValueError,OSError) as exc:
            return ToolResult(str(exc),is_error=True,error_code="PATH_DENIED")
        staged = kwargs.get("staged", False)
        offset = kwargs.get("offset", 0)
        if type(offset) is not int or offset < 0:
            return ToolResult(content="Error: offset 必须是 >= 0 的整数", is_error=True)

        try:
            check=self._run_git(["git", "rev-parse", "--git-dir"],10)
            if check.returncode==125:
                return ToolResult(check.stderr,is_error=True,error_code="SANDBOX_UNAVAILABLE")
            if check.returncode:raise subprocess.CalledProcessError(check.returncode,check.args)
        except RuntimeError as exc:
            return ToolResult(str(exc),is_error=True,error_code="SANDBOX_UNAVAILABLE")
        except subprocess.TimeoutExpired:
            return ToolResult("Git repository check timed out",is_error=True)
        except (subprocess.CalledProcessError, FileNotFoundError):
            return ToolResult(content="Not a git repository. Initialize one with: git init")

        cmd = ["git", "--no-pager", "-c", "core.fsmonitor=false", "diff", "--no-ext-diff", "--no-textconv"]
        if staged:
            cmd.append("--staged")
        cmd += ["--", target]

        try:
            result = self._run_git(cmd,30)
        except subprocess.TimeoutExpired:
            return ToolResult(content="Error: git diff timed out", is_error=True)
        except RuntimeError as exc:
            return ToolResult(str(exc),is_error=True,error_code="SANDBOX_UNAVAILABLE")
        except FileNotFoundError:
            return ToolResult(content="Error: git is not installed or not on PATH", is_error=True)

        if result.returncode:
            return ToolResult(content=f"Error: git diff failed: {result.stderr.strip()}", is_error=True)
        output = result.stdout.rstrip()
        label = "staged" if staged else "working tree"
        if not output:
            return ToolResult(content=f"No changes ({label} clean)")

        if result.stderr:
            output += f"\n\n[stderr]\n{result.stderr.rstrip()}"

        total = len(output)
        if offset > total:
            return ToolResult(content=f"Error: offset {offset} exceeds total {total}", is_error=True)
        end = min(offset + self.MAX_OUTPUT, total)
        page = output[offset:end]
        if offset or total > self.MAX_OUTPUT:
            next_page = f"next_offset={end}" if end < total else "end of diff"
            page += f"\n\n[diff chars {offset}:{end}/{total}; {next_page}]"

        return ToolResult(content=page)
