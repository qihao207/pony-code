# Shell 命令执行工具
"""Shell execution tool with sandboxed commands."""

from __future__ import annotations

import locale
import re
import os
import subprocess
from src.agent.cancellation import check_cancelled, TaskCancelled
from src.agent.processes import process_options, own_process, reap_background, kill_tree, managed_popen
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from src.tools.base import Tool, ToolResult
from src.security.shell_sandbox import prepare_shell_execution


class RunShell(Tool):
    """Execute a shell command inside the workspace directory."""

    TIMEOUT = 30
    MAX_OUTPUT = 12000
    MAX_RESULT_CHARS = 30_000  # matches claude-code BashTool

    def __init__(self, workspace_dir: Path) -> None:
        self._ws = workspace_dir.resolve()
        # Include venv Scripts in subprocess PATH so python/pip/pytest are found
        self._venv_bin = str(Path(sys.executable).parent)

    # ------------------------------------------------------------------
    # Tool metadata
    # ------------------------------------------------------------------

    @property
    def name(self) -> str:
        return "run_shell"

    @property
    def description(self) -> str:
        return (
            f"在受限Linux环境执行命令，工作区可写、运行库只读、无宿主API密钥。Windows需Docker，使用Linux命令与相对路径。联网安装不支持。返回退出码与输出。\n\n"
            "**⚠️ 不要用 run_shell 做以下操作——专用工具更好用且更安全：**\n"
            "- 读文件 → read_file（不用 cat/head/tail）\n"
            "- 写文件 → write_file / edit_file（不用 echo >/sed/awk）\n"
            "- 找文件 → glob（不用 find/ls）\n"
            "- 搜内容 → search_files（不用 grep/rg）\n"
            "- 获取网页 → web_fetch / web_search（不用 curl/wget）\n"
            "- 文本输出 → 直接输出到对话（不用 echo/printf）\n\n"
            "**run_shell 的正确用途**：离线包安装（pip --no-index 等）、测试运行（pytest, go test, python3 script.py）、"
            "构建命令（make, cmake）、git 操作（git add/commit，不用 --no-verify）、"
            "离线长任务（run_in_background=true）；当前沙箱不支持联网或监听服务。\n"
            "**⚠️ 严格约束**：工作目录已是当前目录，禁止使用 `cd ... &&` 拼接；禁止使用 `python -c` / `python3 -c` 内联命令（会被权限系统拒绝），运行 Python 验证请先 `write_file` 写单个脚本文件再直接执行 `python3 <script>.py`。"
        )

    @property
    def input_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "command": {
                    "type": "string",
                    "description": (
                        "Single simple shell command to execute in workspace root (already cwd — do NOT prefix with 'cd &&'). "
                        "Do NOT use 'python -c' / 'python3 -c' inline code (denied by permission policy); "
                        "write a script file with write_file and run 'python3 <script>.py' instead."
                    ),
                },
                "run_in_background": {
                    "type": "boolean",
                    "description": (
                        "Set to true to run in background (for long offline checks). "
                        "You'll be notified when it completes. Do NOT poll or check."
                    ),
                },
                "timeout": {
                    "type": "number",
                    "description": f"Optional timeout in ms (default: {self.TIMEOUT * 1000})",
                },
            },
            "required": ["command"],
        }

    @property
    def maxResultSizeChars(self) -> int:
        return self.MAX_RESULT_CHARS

    # -- tool protocol --------------------------------------------------

    def get_activity_description(self, **kwargs: Any) -> str | None:
        cmd = kwargs.get("command", "")
        bg = kwargs.get("run_in_background", False)
        prefix = "[bg] " if bg else ""
        short = cmd[:60] + "..." if len(cmd) > 60 else cmd
        return f"{prefix}Running: {short}" if short else "Running command"

    # ------------------------------------------------------------------
    # Execution — matches claude-code BashTool with auto-background
    # ------------------------------------------------------------------

    # Long-running server patterns: auto-background instead of kill
    _SERVER_PATTERNS = [
        "uvicorn", "flask run", "python -m http", "gunicorn",
        "npm run dev", "npm start", "node server", "next dev",
        "cargo run", "go run", "java -jar", "docker compose up",
        "docker run", "docker-compose",
    ]

    # Short timeout for auto-background (matches claude-code ASSISTANT_BLOCKING_BUDGET_MS)
    BLOCKING_TIMEOUT = 15  # seconds — after this, auto-background
    MAX_TIMEOUT = 600  # 10 minutes max

    def _spawn(self, command, stdout, stderr, timeout_s=600, *, read_only=False):
        from src.security.shell_sandbox import prepare_shell_execution
        from src.agent.cancellation import current_token, CancellationToken, cancellation_scope
        plan=prepare_shell_execution(command,self._ws,timeout_s,read_only=read_only)
        token=current_token() or CancellationToken()
        remove=token.register(plan.stop)
        try:
            token.check()
            with cancellation_scope(token):
                proc=managed_popen(plan.argv,shell=False,stdin=subprocess.DEVNULL,
                    stdout=stdout,stderr=stderr,cwd=str(self._ws),env=plan.env,**process_options())
                stop,release_process=own_process(proc)
        except BaseException:
            remove();plan.close();raise
        def release():
            try:release_process()
            finally:
                remove();plan.close()
        return proc,stop,release

    def execute(self, **kwargs: Any) -> ToolResult:
        """Run the command. Auto-backgrounds long-running commands instead of killing.

        Matches claude-code's pattern:
        - Normal commands: run to completion (up to self.TIMEOUT seconds)
        - Server commands or run_in_background=True: return immediately,
          process keeps running, model gets PID
        - Commands exceeding BLOCKING_TIMEOUT: auto-background instead of kill
        """
        check_cancelled()
        command: str = kwargs.get("command", "")

        # ═══════════════════════════════════════════════════════════════
        # Anti-pattern interception — block shell commands that should
        # use dedicated tools instead. More effective than prompt guidance
        # alone, especially for less disciplined models.
        # ═══════════════════════════════════════════════════════════════
        blocked = _check_anti_pattern(command)
        if blocked:
            return ToolResult(content=blocked, is_error=True)

        if os.name == "nt" and re.search(r"\bpython(?:3(?:\.\d+)?)?(?:\.exe)?[\"]?\s+-[a-z]*c\b", command, re.I) and ("\n" in command or re.search(r'-[a-z]*c\s+["\']\\n', command)):
            return ToolResult(content="为确保沙箱命令转义和验证可靠，不要把空输出和退出码 0 当作测试成功。请用 write_file 创建多行测试脚本，再 run_shell 执行脚本并检查断言输出。", is_error=True)

        run_in_background: bool = kwargs.get("run_in_background", False)
        timeout_ms: float | None = kwargs.get("timeout")
        timeout = (timeout_ms / 1000.0) if timeout_ms else self.TIMEOUT
        timeout = min(timeout, self.MAX_TIMEOUT)

        # Detect if this looks like a server/long-running command
        is_server = any(p in command.lower() for p in self._SERVER_PATTERNS)
        should_background = run_in_background or is_server

        if should_background:
            # Start in background, return immediately with PID
            return self._run_background(command, timeout if timeout_ms else self.MAX_TIMEOUT)

        stdout_f = tempfile.NamedTemporaryFile(
            mode="wb+", suffix=".stdout", delete=False
        )
        stderr_f = tempfile.NamedTemporaryFile(
            mode="wb+", suffix=".stderr", delete=False
        )

        detached = False
        stop = release = None
        try:
            proc, stop, release = self._spawn(command, stdout_f, stderr_f, timeout)
            check_cancelled()

            # First phase: wait up to BLOCKING_TIMEOUT for quick commands
            deadline = time.monotonic() + min(self.BLOCKING_TIMEOUT, timeout)
            while True:
                check_cancelled()
                ret = proc.poll()
                if ret is not None:
                    break
                if time.monotonic() > deadline:
                    if timeout <= self.BLOCKING_TIMEOUT:
                        stop()
                        return ToolResult(content="Shell execution exceeded its deadline; owned process stopped.",
                                          is_error=True,error_code="TOOL_TIMEOUT")
                    # Auto-background: command is taking too long, detach
                    stdout_f.flush()
                    stderr_f.flush()
                    stdout_f.seek(0)
                    stderr_f.seek(0)
                    so_far = _decode(stdout_f.read())[:2000]
                    se_far = _decode(stderr_f.read())[:500]
                    detached = True
                    reap_background(proc, release, lambda: self._close_outputs(stdout_f, stderr_f))
                    return ToolResult(content=(
                        f"[auto-backgrounded after {self.BLOCKING_TIMEOUT}s] "
                        f"PID {proc.pid} is still running in background.\n"
                        f"This is NOT an error — the process continues.\n"
                        f"Do NOT kill and restart. It's already running.\n"
                        f"Output so far:\n{so_far}"
                        + (f"\nstderr:\n{se_far}" if se_far else "")
                    ))
                time.sleep(0.1)

            stdout_f.flush()
            stderr_f.flush()
            stdout_f.seek(0)
            stderr_f.seek(0)
            stdout = _decode(stdout_f.read())
            stderr = _decode(stderr_f.read())

            return ToolResult(content=self._format(ret, stdout, stderr),
                              is_error=ret != 0, error_code="SANDBOX_UNAVAILABLE" if ret == 125 else ("TOOL_TIMEOUT" if ret == 124 or "SANDBOX_TIMEOUT:" in stderr else ("PROCESS_EXIT" if ret else None)))

        except (TaskCancelled, KeyboardInterrupt):
            if stop:
                stop()
            raise
        except Exception as exc:
            if stop:
                stop()
            return ToolResult(content=str(exc), is_error=True, error_code="SANDBOX_UNAVAILABLE" if type(exc).__name__ == "SandboxUnavailable" else "PROCESS_ERROR")
        finally:
            if not detached:
                if release:
                    release()
                self._close_outputs(stdout_f, stderr_f)

    @staticmethod
    def _close_outputs(stdout_f, stderr_f):
        stdout_f.close()
        stderr_f.close()
        _unlink(stdout_f.name)
        _unlink(stderr_f.name)

    def _run_background(self, command: str, timeout_s=600) -> ToolResult:
        """Start a command in the background, return immediately.

        Matches claude-code's run_in_background / LocalShellTask pattern.
        The process keeps running; the model is told it's backgrounded.
        """
        try:
            proc, stop, release = self._spawn(command, subprocess.DEVNULL, subprocess.DEVNULL, timeout_s)
            reap_background(proc, release)
            check_cancelled()
            return ToolResult(content=(
                f"Sandbox execution submitted in background. PID: {proc.pid}\n"
                f"Command: {command[:200]!r}\n"
                f"This confirms launch only, not successful initialization or completion. "
                f"Networking is disabled; execution has a hard deadline."
            ))
        except TaskCancelled:
            raise
        except Exception as exc:
            return ToolResult(content=f"Error starting background process: {exc}", is_error=True)

    # ------------------------------------------------------------------
    # Output formatting
    # ------------------------------------------------------------------

    def _format(self, returncode: int, stdout: str, stderr: str) -> str:
        lines: list[str] = []
        # Command semantics — interpret exit codes so the model doesn't
        # mistake "no matches" or "files differ" for errors (claude-code pattern)
        hint = self._interpret_exit_code(returncode, stdout, stderr)
        if hint:
            lines.append(f"exit_code: {returncode}  ({hint})")
        else:
            lines.append(f"exit_code: {returncode}")

        s_out = stdout.rstrip()
        if s_out:
            lines.append(f"stdout:\n{s_out}")
        else:
            lines.append("stdout: (empty)")

        s_err = stderr.rstrip()
        if s_err:
            lines.append(f"stderr:\n{s_err}")

        if returncode == 0 and re.search(r"(?m)^Traceback \(most recent call last\):", stdout+"\n"+stderr):
            lines.insert(1, "[verification warning] Exit code is 0 but output contains a Python traceback. An exception may have been caught. This does not establish a passing test; use assertions and re-raise failures or exit nonzero. Process status remains 0.")

        output = "\n".join(lines)

        if len(output) > self.MAX_OUTPUT:
            output = (
                output[: self.MAX_OUTPUT]
                + f"\n\n... [truncated at {self.MAX_OUTPUT} chars, "
                + f"total {len(output)} chars]"
            )

        return output

    @staticmethod
    def _interpret_exit_code(exit_code: int, stdout: str, stderr: str) -> str | None:
        """Interpret exit code semantics — matches claude-code commandSemantics.ts.

        Returns a hint string for non-failure exit codes, helping the model
        avoid retrying commands that didn't actually fail.
        """
        # exit 0 is always success
        if exit_code == 0:
            return None
        # exit 1 for grep/rg = no matches found (not an error)
        # exit 1 for diff = files differ (not an error)
        # exit 1 for test/[ = condition false (not an error)
        if exit_code == 1:
            return "this may be expected (grep 'no match', diff 'files differ', test 'false')"
        if exit_code == 2:
            return "error — fix the issue before retrying"
        if exit_code >= 126:
            return "fatal — cannot execute, do NOT retry the same command"
        return f"unexpected exit code — analyze before retrying"

    # ------------------------------------------------------------------
    # Process cleanup
    # ------------------------------------------------------------------

    @staticmethod
    def _kill_tree(proc):
        kill_tree(proc)


# ------------------------------------------------------------------
# Helpers
# ------------------------------------------------------------------

def _decode(data: bytes) -> str:
    """Decode subprocess output, trying UTF-8 first, then locale encoding.

    UTF-8 is tried first because it reliably raises UnicodeDecodeError on
    non-UTF-8 input, while code-page encodings (cp936, Latin-1) silently
    decode almost any byte sequence into garbage characters.
    """
    if not data:
        return ""

    locale_enc = locale.getpreferredencoding(do_setlocale=False)
    encodings = ["utf-8", locale_enc, "gbk", "cp936", "latin-1"]
    seen: set[str] = set()
    for enc in encodings:
        if enc in seen:
            continue
        seen.add(enc)
        try:
            return data.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue

    return data.decode("utf-8", errors="replace")


def _unlink(path: str) -> None:
    try:
        Path(path).unlink(missing_ok=True)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Anti-pattern detection — return error message if shell command should
# use a dedicated tool instead. Matches Claude Code's Bash tool validation.
# ---------------------------------------------------------------------------

import re as _re

_ANTI_PATTERNS: list[tuple[str, str, str]] = [
    # (regex, tool_name, chinese_hint)
    (r"^(dir|ls)\b", "list_files / glob", "列目录用 list_files 或 glob"),
    (r"^(type|cat|head|tail)\b", "read_file", "读文件用 read_file"),
    (r"^(find)\b(?!.*-name.*\.git)", "glob", "找文件用 glob"),
    (r"^(grep|rg)\b(?!.*git\s)", "search_files", "搜代码内容用 search_files"),
    (r"^(sed|awk)\b", "edit_file", "编辑文件用 edit_file"),
    (r"^echo\b.*>", "write_file", "写文件用 write_file"),
    (r"^(curl|wget)\b(?!.*api\.)", "web_fetch / web_search", "获取网页用 web_fetch 或 web_search"),
]


def _check_anti_pattern(command: str) -> str | None:
    """Check if a shell command should use a dedicated tool instead.

    Returns an error message string if blocked, None if allowed.
    Skips commands that are part of a longer pipeline (|) or
    are git subcommands.
    """
    cmd_stripped = command.strip()
    if not cmd_stripped:
        return None
    from src.security.shell_syntax import parse_shell, ShellSyntaxError
    try:
        program = parse_shell(cmd_stripped)
    except ShellSyntaxError:
        # Permission gate requires approval; this check is only tool guidance.
        return None
    # Only genuine pipelines/compound commands skip dedicated-tool guidance.
    if len(program.pipelines) != 1 or len(program.pipelines[0]) != 1:
        return None
    words = program.pipelines[0][0].argv
    cmd_stripped = " ".join(words)
    # git subcommands are valid shell usage
    first_word = cmd_stripped.split()[0].lower() if cmd_stripped.split() else ""
    if first_word == "git":
        return None

    for pattern, tool, hint in _ANTI_PATTERNS:
        if _re.search(pattern, cmd_stripped, _re.IGNORECASE):
            return (
                f"[反模式拦截] {hint}，不要用 run_shell。\n"
                f"被拦截的命令: {cmd_stripped[:120]}\n"
                f"请换用 {tool} 工具重新操作。"
            )
    return None
