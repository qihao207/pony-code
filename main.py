


# 入口文件：解析 CLI 参数，启动 Pony 引擎
"""Pony — entry point.

Supports --provider, --model, --max-tokens, and related CLI options.
"""

import argparse
from pathlib import Path

from src.app import run
from src.repl import WorkspaceSwitch
from src.config import PROVIDER, MAX_TOOL_ROUNDS


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Pony — a minimal AI coding agent"
    )
    parser.add_argument("--workspace", type=Path, default=Path.cwd(),
                        help="Workspace root directory")
    parser.add_argument("--log-dir", type=Path, default=Path.cwd() / ".sessions",
                        help="Session log directory")
    parser.add_argument("--mode", type=str, choices=["plan", "ask", "auto"], default="ask",
                        help="Permission mode (default: ask)")
    parser.add_argument("--provider", type=str, choices=["anthropic", "deepseek", "openai"],
                        default=None,
                        help=f"LLM provider (default: {PROVIDER} or PONY_PROVIDER)")
    parser.add_argument("--model", type=str, default=None,
                        help="Model name override (supports aliases: sonnet, opus, haiku)")
    parser.add_argument("--api-key", type=str, default=None,
                        help="API key (env var by default)")
    parser.add_argument("--api-base", type=str, default=None,
                        help="API base URL override")
    parser.add_argument("--max-tokens", type=int, default=None,
                        help="Maximum output tokens per model response")
    parser.add_argument("--resume", nargs="?", const=True, default=False,
                        help="Resume from a previous session")
    parser.add_argument("--max-rounds", type=int, default=MAX_TOOL_ROUNDS,
                        help="Review finalization threshold; other turns hard-stop at 5x this value")
    parser.add_argument("--no-color", action="store_true", default=False,
                        help="Disable ANSI color output")
    parser.add_argument("--config", type=str, default=None,
                        help="Path to a TOML config file")
    parser.add_argument("--memory-dir", type=str, default=None,
                        help="Override memory directory path")
    parser.add_argument("--offline", action="store_true", default=False,
                        help="Disable web_search and web_fetch tools for offline coding")
    parser.add_argument("--no-shell", action="store_true", default=False,
                        help="Disable run_shell tool (e.g. Windows without Docker)")
    parser.add_argument("--no-intent", action="store_true", default=False,
                        help="Skip the 2-call IntentAgent pre-planner for lower latency")
    parser.add_argument("--no-subagents", action="store_true", default=False,
                        help="Disable AgentTool and SkillTool for focused direct execution")
    parser.add_argument("--thinking", action="store_true", default=False,
                        help="Explicitly enable thinking mode and preserve reasoning_content across turns")
    parser.add_argument("prompt", nargs="?", help="Run one prompt and exit")
    args = parser.parse_args()
    if args.max_rounds <= 0:
        parser.error("--max-rounds must be a positive integer")

    if args.no_color:
        from src import terminal as term
        term.set_no_color()

    while True:
        try:
            run(args)
            break
        except WorkspaceSwitch as switch:
            args.workspace = switch.workspace
            args.resume = False
        except KeyboardInterrupt:
            break


if __name__ == "__main__":
    main()
