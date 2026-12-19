# REPL 交互循环：读取用户输入、路由斜杠命令
"""Terminal REPL — banner, prompt, input loop, slash-command routing."""

from __future__ import annotations

import os
import re
import shutil
import sys
import time
import unicodedata
from pathlib import Path

from src import terminal as term
from src.utils.unicode_input import InvalidUserInput
from src.agent.loop import AbortedError
from src.security.permission import PermissionChecker
from src.tools.registry import ToolRegistry


# Double-press timeout (matches claude-code's DOUBLE_PRESS_TIMEOUT_MS = 800)
DOUBLE_PRESS_SECONDS = 0.8


class WorkspaceSwitch(Exception):
    """Ask the entry point to restart the agent in another workspace."""

    def __init__(self, workspace: Path) -> None:
        self.workspace = workspace


_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def _visible_width(text: str) -> int:
    """Compute terminal column width ignoring ANSI codes and counting CJK chars as 2."""
    plain = _ANSI_RE.sub("", text)
    width = 0
    for ch in plain:
        width += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return width


def _pad_visible(text: str, target_width: int) -> str:
    """Pad *text* with trailing spaces to reach *target_width* visible columns."""
    w = _visible_width(text)
    if w >= target_width:
        return text
    return text + (" " * (target_width - w))


def _truncate_middle(text: str, max_width: int) -> str:
    """Shorten a long path/string in the middle while preserving start and end."""
    if _visible_width(text) <= max_width:
        return text
    if max_width <= 6:
        return text[:max_width]
    keep = max_width - 3
    head = keep // 2
    tail = keep - head
    return f"{text[:head]}...{text[-tail:]}"


def _detect_sandbox_label() -> str:
    if sys.platform == "linux":
        return "Landlock + Seccomp (native)"
    if os.name == "nt":
        return "Docker CLI detected" if (os.getenv("PONY_DOCKER_BIN") or shutil.which("docker")) else "No Docker (shell unavailable)"
    return "Restricted"


def print_banner(provider, session_store, workspace, permission) -> None:
    cols = shutil.get_terminal_size((88, 24)).columns
    box_w = max(72, min(92, cols - 2))
    inner_w = box_w - 2

    border = term._LIGHT_BLACK
    accent = term._CYAN
    brand = term._MAGENTA
    reset = term._RESET
    bold = term._BOLD
    dim = term._DIM

    # Resolve runtime info
    prov_name = getattr(provider, "provider_name", "?")
    model_name = getattr(provider, "model", "?")
    if hasattr(session_store, "session_id"):
        sess_id = str(session_store.session_id)[:14]
    elif hasattr(session_store, "path"):
        sess_id = str(session_store.path.name)[:14]
    else:
        sess_id = "-"
    ws_str = str(getattr(workspace, "root", workspace))
    mode_val = getattr(permission.mode, "value", str(permission.mode)).lower()
    mode_colors = {"plan": term._YELLOW, "ask": term._CYAN, "auto": term._GREEN}
    mode_color = mode_colors.get(mode_val, term._CYAN)
    mode_badge = f"{bold}{mode_color}● {mode_val.upper()}{reset}"

    intent_mode = os.getenv("PONY_INTENT_MODE", "auto").strip().lower()
    breaker_mode = os.getenv("PONY_CIRCUIT_BREAKER", "on").strip().lower()
    thinking_mode = os.getenv("PONY_THINKING", "off").strip().lower()
    sandbox_label = _detect_sandbox_label()

    # Left column: geometric Pony Code emblem (fixed 23 visible cols)
    left_w = 23
    logo_lines = [
        f"   {brand}{bold}▄▄▄▄   ▄▄▄  ▄▄  ▄{reset}",
        f"   {brand}{bold}█▄▄█  █   █ █ ▀▄█{reset}",
        f"   {accent}{bold}█     ▀▄▄▄▀ █   █{reset}",
        f"   {accent}{bold}P O N Y   C O D E{reset}",
        f"   {dim}Terminal AI Agent{reset}",
        "",
    ]

    # Right column: structured live dashboard
    right_w = inner_w - left_w - 3  # 1 col divider + 2 cols padding
    val_max = max(20, right_w - 13)

    def _kv(label: str, value: str) -> str:
        return f"{dim}{label:<10}{reset} {value}"

    features_str = f"Intent:{intent_mode} · Compact:ledger · Breaker:{breaker_mode}"
    if thinking_mode in {"on", "1", "true", "yes"}:
        features_str += " · Think:on"

    right_lines = [
        _kv("Model", f"{bold}{accent}{_truncate_middle(f'{prov_name} / {model_name}', val_max)}{reset}"),
        _kv("Mode", f"{mode_badge}   {dim}Session:{reset} {sess_id}"),
        _kv("Workspace", _truncate_middle(ws_str, val_max)),
        _kv("Sandbox", f"{term._GREEN}{_truncate_middle(sandbox_label, val_max)}{reset}"),
        _kv("Engine", f"{dim}{_truncate_middle(features_str, val_max)}{reset}"),
        "",
    ]

    # Top header with embedded title
    title = f" {bold}{brand}◆ Pony Code{reset} {dim}v0.2.0{reset} "
    title_w = _visible_width(title)
    top_right_dashes = max(2, inner_w - 2 - title_w)
    top_bar = f"{border}╭──{reset}{title}{border}{'─' * top_right_dashes}╮{reset}"
    mid_bar = f"{border}├{'─' * left_w}┴{'─' * (inner_w - left_w - 1)}┤{reset}"
    bot_bar = f"{border}╰{'─' * inner_w}╯{reset}"

    lines = ["", top_bar]
    for l_raw, r_raw in zip(logo_lines, right_lines):
        l_cell = _pad_visible(l_raw, left_w)
        r_cell = _pad_visible(f" {r_raw}", inner_w - left_w - 1)
        lines.append(f"{border}│{reset}{l_cell}{border}│{reset}{r_cell}{border}│{reset}")

    lines.append(mid_bar)

    cmd_row = (
        f"  {bold}{accent}/perm{reset} {dim}模式{reset}  "
        f"{bold}{accent}/task{reset} {dim}任务{reset}  "
        f"{bold}{accent}/compact{reset} {dim}压缩{reset}  "
        f"{bold}{accent}/tools{reset} {dim}工具{reset}  "
        f"{bold}{accent}/skills{reset} {dim}技能{reset}  "
        f"{bold}{accent}/cost{reset} {dim}费用{reset}"
    )
    tip_row = (
        f"  {dim}输入自然语言开始编码 · /init 规范 · /cd 目录 · /clear 清空 · Ctrl+C×2 退出{reset}"
    )
    lines.append(f"{border}│{reset}{_pad_visible(cmd_row, inner_w)}{border}│{reset}")
    lines.append(f"{border}│{reset}{_pad_visible(tip_row, inner_w)}{border}│{reset}")
    lines.append(bot_bar)
    lines.append("")

    print("\n".join(lines))


def run_repl(
    registry: ToolRegistry,
    permission: PermissionChecker,
    engine: Any,
    log_dir: Path | None = None,
    workspace: str = "",
    session_store: Any = None,
) -> None:
    """Interactive REPL. Double-press Ctrl+C to exit (matches claude-code).

    Flow:
      - Ctrl+C once during engine.run() → cancel turn, back to prompt
      - Ctrl+C once at empty prompt → "Press again to exit"
      - Ctrl+C twice quickly → exit
    """
    from src.commands import handle_command, do_resume

    _mode_names = {"plan": "PLAN", "ask": "ASK", "auto": "AUTO"}
    _mode_colors = {
        "plan": term._YELLOW,
        "ask": term._CYAN,
        "auto": term._GREEN,
    }

    def _prompt() -> str:
        m = permission.mode.value
        label = _mode_names.get(m, m)
        color = _mode_colors.get(m, "")
        return (
            f"  {term._BOLD}{color}● {label}{term._RESET} "
            f"{term._BOLD_GREEN}❯{term._RESET} "
        )

    if log_dir is None:
        log_dir = Path.cwd() / ".sessions"
    if not workspace:
        workspace = str(Path.cwd())

    first = True
    last_ctrlc = 0.0

    while True:
        try:
            if not first:
                print(term.hr(), flush=True)
            first = False

            # Read input (Ctrl+C here triggers double-press exit)
            try:
                line = term.readline(_prompt())
            except (EOFError, KeyboardInterrupt):
                now = time.monotonic()
                if now - last_ctrlc <= DOUBLE_PRESS_SECONDS:
                    print("\nGoodbye.")
                    sys.exit(0)
                last_ctrlc = now
                sys.stdout.write(f"\n{term._YELLOW}Press Ctrl+C again to exit{term._RESET}\n")
                sys.stdout.flush()
                first = True
                deadline = time.monotonic() + DOUBLE_PRESS_SECONDS
                while time.monotonic() < deadline:
                    try:
                        ch = term._getch()
                    except KeyboardInterrupt:
                        sys.stdout.write("Goodbye.\n")
                        sys.exit(0)
                    if ch == "\x03":
                        sys.stdout.write("Goodbye.\n")
                        sys.exit(0)
                    # Any other key pressed → cancel, erase warning
                    break
                # Erase warning line and the blank line after it
                sys.stdout.write("\033[A\033[K\033[A\033[K")
                sys.stdout.flush()
                last_ctrlc = 0.0
                continue

            last_ctrlc = 0.0
            stripped = line.strip()
            if not stripped:
                continue

            # Slash commands — handle /exit BEFORE handle_command
            if stripped.startswith("/"):
                parts = stripped[1:].split(maxsplit=1)
                cmd_name = parts[0].lower()
                cmd_args = parts[1] if len(parts) > 1 else ""

                if cmd_name in ("exit", "quit"):
                    sys.exit(0)

                if cmd_name == "cd":
                    if not cmd_args.strip():
                        print(term.info(f"Workspace: {workspace}"))
                        continue
                    from src.workspace.sandbox import WorkspaceSandbox
                    path_text = cmd_args.strip().strip('"')
                    target = Path(path_text).expanduser()
                    if not target.is_absolute():
                        target = Path(workspace) / target
                    try:
                        target = WorkspaceSandbox(target).root
                    except ValueError as exc:
                        print(term.error(str(exc)))
                        continue
                    if target == Path(workspace).resolve():
                        print(term.info(f"Already in workspace: {target}"))
                        continue
                    raise WorkspaceSwitch(target)

                if cmd_name == "resume":
                    do_resume(engine, log_dir, workspace,
                              True if not cmd_args else cmd_args)
                    continue

                if handle_command(
                    cmd_name, cmd_args,
                    engine=engine, registry=registry, permission=permission,
                    log_dir=log_dir, workspace=workspace, session_store=session_store,
                ):
                    continue

                print(term.info(f"Unknown command: /{cmd_name}"))
                continue

            # Normal query — visual separator between input and response
            print(term.hr())
            engine.run(stripped)
        except (KeyboardInterrupt, AbortedError):
            print()
            print(term.info("Turn cancelled."))
            continue
        except InvalidUserInput:
            print(term.error("输入编码异常，请重新输入或粘贴。未开始任务，不会丢弃字符后执行。"))
            continue
        except EOFError:
            sys.exit(0)
        except WorkspaceSwitch:
            raise
        except Exception:
            import traceback
            print()
            traceback.print_exc()
            print()
            print(term.error("Engine crashed — but I'm still alive. Try again."))
            continue

    # Clean up on exit
    print("\033[2K\033[1A\033[2K\033[1A\033[2K", end="")
    sys.stdout.flush()
