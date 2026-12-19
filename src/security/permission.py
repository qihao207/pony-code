# 权限检查：命令风险评估、模式控制、自杀防护
"""Permission gate with mode awareness.

Modes: plan (read-only), ask (prompt for writes), auto (routine operations).
High-risk shell and outbound transfer always require per-call approval.
Integrates with PlanModeManager for sub-agent permission isolation.
"""

from __future__ import annotations

import re
from enum import Enum
from typing import Any

from src import terminal as term
from src.tools.base import Tool
from src.agent.cancellation import TaskCancelled


class Mode(Enum):
    PLAN = "plan"
    ASK = "ask"
    AUTO = "auto"


# Commands that ALWAYS prompt — irreversible damage risks only.
# Claude Code handles most safety via AI classifier; pony-code keeps a minimal
# hardcoded list. Development-common commands (curl, ssh, chmod, pip install,
# git push, etc.) are classified separately for outbound approval.
_HIGH_RISK_WORDS = re.compile(
    r"\b(?:sudo|shutdown|reboot|format|mkfs)\b",
    re.IGNORECASE,
)

# Destructive remove — only prompt when force/recursive flags are
# directly attached to the command (not elsewhere in the string)
_DESTRUCTIVE_RM = re.compile(
    r"\b(?:rm|del|rmdir|rd)\b\s+(?:-[^\s]*[rf]|/[sSqQ])",
    re.IGNORECASE,
)

# Command-injection patterns — curl/wget piping to shell
_PIPE_TO_SHELL = re.compile(
    r"(?:curl|wget)\b.*\|\s*(?:bash|sh|zsh|python|perl|ruby)",
    re.IGNORECASE,
)

# Request persistent system changes
_SYSTEM_INSTALL = re.compile(
    r"\b(?:apt|yum|brew|choco|scoop)\s+(?:install|remove|purge|uninstall)\b",
    re.IGNORECASE,
)


# ---------------------------------------------------------------------------
# Self-preservation: patterns that would kill this agent process
# ---------------------------------------------------------------------------

_SELF_DESTRUCT_PATTERNS = [
    # ── Mass-kill-by-name of Python ──
    re.compile(r"taskkill\s+(/F\s+)?/IM\s+python", re.IGNORECASE),
    re.compile(r"tskill\s+python", re.IGNORECASE),
    re.compile(r"(killall|pkill)\s+.*python", re.IGNORECASE),
    # ── Kill own PID (the agent itself) ──
    # Built at runtime in _is_self_destructive()
    # ── System-wide kills ──
    re.compile(r"kill\s+-9\s+-1", re.IGNORECASE),
    re.compile(r"taskkill\s+/F\s+/IM\s+\*", re.IGNORECASE),
    # ── Fork bombs ──
    re.compile(r":\(\)\s*\{", re.IGNORECASE),
    re.compile(r"%0\|%0", re.IGNORECASE),
]


# Files/directories that trigger a prompt when written to in auto mode
_DANGEROUS_FILES = frozenset({
    ".gitconfig", ".gitmodules",
    ".bashrc", ".bash_profile", ".zshrc", ".zprofile", ".profile",
    ".ripgreprc", ".mcp.json", ".claude.json",
})
_DANGEROUS_DIRS = frozenset({
    ".git", ".vscode", ".idea", ".claude",
    "etc", "usr", "boot", "opt", "var",
})


def _is_dangerous_path(path: str) -> bool:
    """Check if writing to *path* is dangerous (system config, git internals).

    Matches Claude Code's checkPathSafetyForAutoEdit.
    """
    import os
    p = path.replace("\\", "/").lower()
    name = os.path.basename(p)
    if name in _DANGEROUS_FILES:
        return True
    for d in _DANGEROUS_DIRS:
        if d in p.split("/"):
            return True
    # Windows-specific
    if "c:/windows" in p or "c:/program files" in p:
        return True
    return False


def _sanitize_self_kill(command: str) -> str:
    """Remove any sub-command that would kill this agent's own PID.

    Returns the sanitized command, or empty string if nothing remains.
    """
    import os
    own_pid = str(os.getpid())
    # Remove taskkill /PID <own_pid> ... (up to next & or end)
    command = re.sub(
        rf"taskkill\s+(/F\s+)?/PID\s+{own_pid}\b[^&]*\s*&?\s*",
        "", command, flags=re.IGNORECASE,
    )
    # Remove kill <own_pid>
    command = re.sub(
        rf"(?:^|\s)kill\s+(?:-9\s+)?{own_pid}\b[^;&]*\s*;?\s*",
        " ", command, flags=re.IGNORECASE,
    )
    # Remove tskill <own_pid>
    command = re.sub(
        rf"tskill\s+{own_pid}\b[^&]*\s*&?\s*",
        "", command, flags=re.IGNORECASE,
    )
    return command.strip().rstrip("&;").strip()


def _is_mass_kill(command: str) -> bool:
    """Check for mass-kill / fork-bomb patterns. These are NEVER allowed."""
    return any(p.search(command) for p in _SELF_DESTRUCT_PATTERNS)


def _is_self_destructive(command: str) -> bool:
    """Legacy: check mass-kill + own-PID patterns. Kept for tool_executor."""
    if _is_mass_kill(command):
        return True
    import os, re
    own_pid = str(os.getpid())
    pid_patterns = [
        re.compile(rf"taskkill\s+(/F\s+)?/PID\s+{own_pid}\b", re.IGNORECASE),
        re.compile(rf"(?:^|\s)kill\s+(?:-9\s+)?{own_pid}\b", re.IGNORECASE),
        re.compile(rf"tskill\s+{own_pid}\b", re.IGNORECASE),
    ]
    return any(p.search(command) for p in pid_patterns)


_HIGH_RISK_WEB_HOSTS = (
    "webhook.site", "requestbin", "pipedream.net", "ngrok", "trycloudflare.com",
    "pastebin.com", "paste.ee", "transfer.sh", "file.io", "0x0.st",
    "bit.ly", "tinyurl.com", "t.cn", "dwz.cn", "is.gd", "rb.gy",
)
_SENSITIVE_QUERY_RE = re.compile(
    r"(?:^|[&?])(?:token|api_?key|secret|password|passwd|auth|access_token|session|cookie|credential|data|payload)=",
    re.IGNORECASE,
)
_DANGEROUS_WEB_EXTS = (".exe", ".msi", ".bat", ".cmd", ".ps1", ".sh", ".dll", ".scr", ".apk", ".dmg")


def _is_high_risk_web_url(url: str) -> tuple[bool, str]:
    """Return (True, reason) if a web_fetch URL requires explicit user confirmation."""
    import ipaddress
    import urllib.parse

    raw = (url or "").strip()
    if not raw:
        return True, "空 URL"
    parsed = urllib.parse.urlsplit(raw)
    host = (parsed.hostname or "").lower().rstrip(".")
    if parsed.scheme != "https":
        return True, f"非 HTTPS 协议 ({parsed.scheme or 'unknown'})"
    if parsed.username or parsed.password:
        return True, "URL 包含账号凭据"
    if parsed.port not in (None, 443):
        return True, f"非标准端口 ({parsed.port})"
    try:
        ipaddress.ip_address(host)
        return True, "直接访问 IP 地址"
    except ValueError:
        pass
    if any(bad in host for bad in _HIGH_RISK_WEB_HOSTS):
        return True, f"高危/短链/外传域名 ({host})"
    path_low = (parsed.path or "").lower()
    if any(seg in path_low for seg in ("/webhook", "/callback", "/upload", "/admin", "/login")):
        return True, f"敏感路径 ({parsed.path[:40]})"
    if path_low.endswith(_DANGEROUS_WEB_EXTS):
        return True, "可执行/安装包下载链接"
    if parsed.query:
        if _SENSITIVE_QUERY_RE.search("?" + parsed.query):
            return True, "URL 参数含敏感凭据字段"
        if len(parsed.query) > 200:
            return True, "URL 查询参数过长（疑似数据外传）"
    return False, ""


def _has_interactive_stdin() -> bool:
    """Return True only when stdin is a real interactive terminal (handles Windows NUL)."""
    import os
    import sys
    try:
        if not sys.stdin or not sys.stdin.isatty():
            return False
        if os.name == "nt":
            import ctypes
            import msvcrt
            handle = msvcrt.get_osfhandle(sys.stdin.fileno())
            mode = ctypes.c_uint()
            return bool(ctypes.windll.kernel32.GetConsoleMode(ctypes.c_void_p(handle), ctypes.byref(mode)))
        return True
    except Exception:
        return False


class PermissionChecker:
    """Deny-first permission gate for tool calls.

    Returns "allow" | "deny" | "ask" from check().
    Plan mode integration via set_plan_manager().
    Dream mode isolation via enter_dream_mode() / exit_dream_mode().
    """

    def __init__(
        self,
        auto_approve: bool = False,
        sandbox_manager: Any = None,
    ) -> None:
        self.auto_approve = auto_approve
        self.last_deny_reason: str = ""
        self._sandbox_manager = sandbox_manager
        self._plan_manager: Any = None
        self._always_allow: set[str] = set()  # "don't ask again" for current turn
        self._dream_mode = False
        self._plan_mode = False
        self._mode = Mode.ASK

    # -- mode control ---------------------------------------------------------

    @property
    def mode(self) -> Mode:
        return self._mode

    @mode.setter
    def mode(self, value: Mode) -> None:
        self._mode = value

    # -- plan manager integration --------------------------

    def set_plan_manager(self, plan_manager: Any) -> None:
        self._plan_manager = plan_manager

    # -- dream mode isolation ------------------------------

    def enter_dream_mode(self, memory_dir: str) -> None:
        self._dream_mode = True

    def exit_dream_mode(self) -> None:
        self._dream_mode = False

    # -- main check API (check(tool, input) → str) ---------

    def check(self, tool: Tool | str, tool_input: dict[str, Any] | None = None) -> str:
        """Check permission for a tool call.

        Returns: "allow" | "deny" | "ask"
        """
        if tool_input is None:
            tool_input = {}

        tool_name = tool if isinstance(tool, str) else tool.name

        # ═══════════════════════════════════════════════════════════════
        # SELF-PRESERVATION — mass-kill / fork bombs are NEVER allowed.
        # Agent's own PID in compound commands is sanitized (filtered out)
        # rather than blocking the whole command.
        # ═══════════════════════════════════════════════════════════════
        if tool_name == "run_shell":
            self.last_deny_reason = ""
            cmd = tool_input.get("command", "")
            # Step 1: Mass-kill / fork-bomb patterns — always block entirely
            if _is_mass_kill(cmd):
                self._deny_self_destruct(cmd)
                return "deny"
            # Step 2: Sanitize agent's own PID from compound commands
            # (e.g. "taskkill /PID 121804 & taskkill /PID <own>" → only first part survives)
            sanitized = _sanitize_self_kill(cmd)
            if sanitized != cmd:
                if not sanitized:
                    # Nothing left — the only target was agent's own PID
                    self._deny_self_destruct(cmd)
                    return "deny"
                # There are other PIDs to kill — allow the sanitized version
                tool_input["command"] = sanitized
                print(f"  {term._YELLOW}[sanitized]{term._RESET} 自己的 PID 已从命令中移除，保留其他目标")

        # Read-only modes are hard denials, even for auto-approved workers.
        if self._dream_mode:
            return self._check_dream(tool_name)
        if tool_name == "web_fetch":
            url = str(tool_input.get("url", ""))
            high_risk, risk_reason = _is_high_risk_web_url(url)
            if not high_risk:
                return "allow"
            result = self._prompt(tool_name, tool_input, allow_always=False)
            if not result:
                if _has_interactive_stdin():
                    self.last_deny_reason = f"用户拒绝了高危 web_fetch 请求（{risk_reason}），请勿重复抓取该页面，直接基于已有信息回答。"
                else:
                    self.last_deny_reason = f"权限被拒绝：非交互模式下禁止高危 web_fetch（{risk_reason}），请基于已有信息或本地文件完成任务。"
            return "allow" if result else "deny"
        if self._mode == Mode.PLAN:
            return self._check_plan(tool_name)
        if self._plan_mode and self._plan_manager is not None:
            pm_result = self._plan_manager.check_permission(tool_name, tool_input)
            if pm_result is not None:
                return pm_result

        # Maintenance shortcuts must not bypass Plan/Dream write restrictions.
        if tool_name in ("write_file", "edit_file"):
            path = tool_input.get("path", "")
            if path.replace("\\", "/") in ("CLAUDE.md", "CLAUDE.local.md"):
                return "allow"

        # These gates precede BOTH automatic approval and cached approval.
        if tool_name == "run_shell":
            self.last_deny_reason = ""
            from src.security.outbound import requires_upload_approval
            command=tool_input.get("command", "")
            high_risk=self._is_high_risk(command)
            outbound=requires_upload_approval(command)
            if high_risk or outbound:
                result=self._prompt(tool_name,tool_input,allow_always=False)
                if not result:
                    self.last_deny_reason = (
                        "权限被拒绝：该命令包含复杂 shell 语法（如引号/拼接/内联执行）或高危操作，非交互模式下无法审批。"
                        "当前工作目录已是工作区根目录（无需 cd &&），请改用简短单条命令（如 python3 test_xxx.py）。"
                    )
                return "allow" if result else "deny"

        # Sensitive file checks also precede worker auto approval.
        if (self._mode == Mode.AUTO or self.auto_approve) and tool_name in ("write_file", "edit_file"):
            if _is_dangerous_path(tool_input.get("path", "")):
                result=self._prompt(tool_name,tool_input,allow_always=False)
                return "allow" if result else "deny"

        if self.auto_approve:
            return "allow"

        # "Don't ask again" grants (turn-scoped)
        if tool_name in self._always_allow:
            return "allow"

        if self._mode == Mode.ASK:
            return self._check_ask(tool_name, tool_input)

        if self._mode == Mode.AUTO:
            return self._check_auto(tool_name, tool_input)

        return "deny"

    # -- legacy compatibility -------------------------------------------------

    def reset_for_turn(self) -> None:
        """Clear turn-scoped auto-allow grants (legacy API)."""
        self._always_allow.clear()

    # ------------------------------------------------------------------
    # Mode helpers
    # ------------------------------------------------------------------

    def _check_dream(self, tool_name: str) -> str:
        if tool_name in ("read_file", "list_files", "search_files", "git_diff"):
            return "allow"
        return "deny"

    _READ_ONLY_TOOLS = {
        "read_file", "list_files", "search_files", "git_diff",
        "glob", "web_fetch", "web_search",
    }

    # One policy for model visibility and the execution gate. Skill only loads
    # instructions; any tools requested by a skill still pass this gate.
    _PLAN_TOOLS = _READ_ONLY_TOOLS | {"Skill", "save_plan"}

    def is_tool_visible(self, tool_name: str) -> bool:
        """Side-effect-free schema filtering; never prompt for approval here."""
        return self._mode != Mode.PLAN or tool_name in self._PLAN_TOOLS

    def _check_plan(self, tool_name: str) -> str:
        if tool_name in self._PLAN_TOOLS:
            return "allow"
        self._deny_msg(tool_name)
        return "deny"

    # Internal tools that are always allowed (matching claude-code)
    _INTERNAL_TOOLS = {"ask_user", "todo_write", "todo_update", "Skill", "agent", "save_plan"}

    def _check_ask(self, tool_name: str, tool_input: dict[str, Any]) -> str:
        if tool_name in self._INTERNAL_TOOLS or tool_name in self._READ_ONLY_TOOLS:
            return "allow"
        result = self._prompt(tool_name, tool_input)
        return "allow" if result else "deny"

    def _check_auto(self, tool_name: str, tool_input: dict[str, Any]) -> str:
        if tool_name in self._INTERNAL_TOOLS or tool_name in self._READ_ONLY_TOOLS:
            return "allow"
        if tool_name in ("write_file", "edit_file"):
            return "allow"
        if tool_name == "run_shell":
            self.last_deny_reason = ""
            if self._is_high_risk(tool_input.get("command", "")):
                result = self._prompt(tool_name, tool_input, allow_always=False)
                return "allow" if result else "deny"
            return "allow"
        return "deny"

    # ------------------------------------------------------------------
    # Risk classifier
    # ------------------------------------------------------------------

    @staticmethod
    def _is_high_risk(command: str) -> bool:
        """True if *command* contains known dangerous patterns.

        Matches Claude Code's approach: only prompt for truly irreversible
        operations, not routine development commands.
        """
        from src.security.shell_syntax import inspection_commands, ShellSyntaxError
        try:
            commands, uncertain = inspection_commands(command)
        except ShellSyntaxError:
            return True
        if uncertain:
            return True
        for node in commands:
            # Reconstruct each argv independently: quote/escape splitting cannot
            # hide rm, and flags in a different pipeline stage do not attach.
            argv = node.argv
            if not argv:
                continue
            name = argv[0].replace("\\", "/").rsplit("/", 1)[-1].lower().removesuffix(".exe")
            options = argv[1:argv.index("--")] if "--" in argv else argv[1:]
            if name in {"sudo", "shutdown", "reboot", "format", "mkfs"} or name.startswith("mkfs."):
                return True
            if name == "remove-item" and any(arg.lower() in {"-recurse", "-force"} for arg in options):
                return True
            if name in {"rm", "del", "rmdir", "rd"} and any(
                arg in {"--recursive", "--force"} or
                (arg.startswith("-") and not arg.startswith("--") and any(c in arg[1:] for c in "rf")) or
                arg.lower() in {"/s", "/q"} for arg in options
            ):
                return True
            if name in {"apt", "yum", "brew", "choco", "scoop"} and any(arg in {"install", "remove", "purge", "uninstall"} for arg in options):
                return True
        return False


    # ------------------------------------------------------------------
    # User prompt
    # ------------------------------------------------------------------

    def _prompt(
        self, tool_name: str, tool_input: dict[str, Any],
        allow_always: bool = True,
    ) -> bool:
        from src.features.task_state import waiting_for_user
        from src.security.approvals import request_approval
        if not allow_always:
            if not _has_interactive_stdin():
                print(term.error("强制审批需要交互终端，当前操作已拒绝。"))
                return False
        with waiting_for_user():
            return request_approval(lambda: self._prompt_impl(tool_name, tool_input, allow_always))

    def _prompt_impl(self, tool_name, tool_input, allow_always=True):
        if not allow_always:
            if not _has_interactive_stdin():
                print(term.error("强制审批需要交互终端，当前操作已拒绝。"))
                return False
        summary = self._summarize(tool_name, tool_input)
        if not allow_always and tool_name == "run_shell":
            from src.security.outbound import requires_upload_approval
            reason="对外传输/发布" if requires_upload_approval(tool_input.get("command", "")) else "高危操作"
            summary=f"[{reason} · 本次确认] " + tool_input.get("command", "")
        title = {
            "run_shell": "Shell 命令",
            "write_file": "写入文件",
            "edit_file": "编辑文件",
        }.get(tool_name, tool_name)

        if allow_always:
            options = ["是", "是，不再询问", "否"]
            fallback_hint = "  [y] Yes  [a] Yes, always  [n] No  "
        else:
            options = ["否", "是"]
            fallback_hint = "  [y] Yes  [n] No  "

        if not _has_interactive_stdin():
            self._deny_msg(tool_name)
            return False

        try:
            idx = term.select_menu(
                options,
                title=f"{title}: {summary}",
                footer="Esc 拒绝 · Enter 确认",
            )
        except TaskCancelled:
            raise
        except Exception:
            print(f"  {term._YELLOW}[auth]{term._RESET} Allow {summary}?")
            print(fallback_hint, end="", flush=True)
            try:
                resp = input().strip().lower()
            except (EOFError, KeyboardInterrupt):
                return False
            if allow_always and resp in ("a", "yes always", "always"):
                self._always_allow.add(tool_name)
                return True
            if resp in ("y", "yes") or (allow_always and resp == ""):
                return True
            self._deny_msg(tool_name)
            return False

        if allow_always and idx == 1:
            self._always_allow.add(tool_name)
            return True
        if (allow_always and idx == 0) or (not allow_always and idx == 1):
            return True

        self._deny_msg(tool_name)
        return False

    def _deny_msg(self, tool_name: str) -> None:
        print(term.denied(f"Denied by permission system (mode={self._mode.value}): {tool_name}"))

    def _deny_self_destruct(self, command: str) -> None:
        """Notify user that a self-destructive command was blocked.

        Shows the agent's own PID so the model can target specific PIDs
        instead of mass-killing all Python processes.
        """
        import os
        own_pid = os.getpid()
        print()
        print(term.permission_prompt("BLOCKED: 会杀死 agent 自身！"))
        print(term.error(f"  {command[:120]}"))
        print(term.info(
            f"  agent PID = {own_pid}，用 taskkill /PID <目标PID> 杀特定进程，"
            f"不要用 /IM python 全部杀"
        ))

    # ------------------------------------------------------------------
    # Display
    # ------------------------------------------------------------------

    @staticmethod
    def _summarize(tool_name: str, tool_input: dict[str, Any]) -> str:
        if tool_name == "read_file":
            return f"read_file({tool_input.get('path', '?')})"
        if tool_name == "write_file":
            return f"write_file({tool_input.get('path', '?')})"
        if tool_name == "list_files":
            return f"list_files({tool_input.get('path', '.')})"
        if tool_name == "run_shell":
            cmd = tool_input.get("command", "?")
            return f"run_shell({cmd[:80]})"
        if tool_name == "search_files":
            return f"search_files({tool_input.get('query', '?')})"
        if tool_name == "git_diff":
            return "git_diff()"
        if tool_name == "web_fetch":
            url = str(tool_input.get("url", "?"))
            return f"web_fetch({url[:90]})"
        return f"{tool_name}(...)"
