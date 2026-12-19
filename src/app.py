# 应用引导：组装 Provider/Tools/Engine，运行 REPL
"""Application wiring — assemble config, provider, tools, engine, and launch REPL.

Builds the CLI application from its provider, tools, permissions and engine.
"""

from __future__ import annotations

import os
from datetime import datetime, timezone
from pathlib import Path

from src import terminal as term
from src.agent.loop import Engine
from src.commands import do_resume, handle_command
from src.config import (
    AppConfig,
    load_app_config,
    DEEPSEEK_API_BASE,
    MAX_TOOL_ROUNDS,
    resolve_model,
    default_max_tokens_for_model,
)
from src.llm.anthropic_provider import AnthropicProvider
from src.llm.openai_provider import OpenAIProvider
from src.repl import print_banner, run_repl
from src.security.permission import PermissionChecker, Mode
from src.session.logger import SessionLogger, SessionStore, cleanup_empty
from src.tools.file_tools import (
    ReadFile, WriteFile, ListFiles, SearchFiles, FileEditTool, GlobTool,
    self_test as sandbox_self_test,
)
from src.tools.git_tools import GitDiff
from src.tools.registry import ToolRegistry
from src.tools.shell_tool import RunShell
from src.tools.web_tools import WebFetchTool, WebSearchTool
from src.tools.ask_tool import AskUserQuestionTool
from src.tools.todo_tools import TodoWriteTool, TodoUpdateTool
from src.tools.plan_tool import SavePlanTool
from src.workspace.sandbox import WorkspaceSandbox


def run(args) -> None:
    """Bootstrap the application from parsed CLI args and enter the REPL."""
    sandbox_self_test()

    # -- Load configuration --------------------
    try:
        app_config = load_app_config(args)
    except ValueError as exc:
        print(term.error(f"Config error: {exc}"))
        return

    # -- Create provider (keep original pattern) ----------------------------
    try:
        rate_limiter = _make_rate_limiter(app_config)
    except ValueError as exc:
        print(term.error(f"API limit config error: {exc}"))
        return
    provider = _make_provider(args, app_config, rate_limiter)
    try:
        workspace = WorkspaceSandbox(args.workspace)
    except ValueError as exc:
        print(term.error(f"Workspace error: {exc}"))
        print("  Hint: please `cd` into a project directory or pass `--workspace <project-dir>` (home/root directories are blocked for safety).")
        return

    # -- Permissions ------------------
    permission = PermissionChecker(auto_approve=(args.mode == "auto"))

    # -- Session store --------------------------------
    session_store = SessionStore(
        cwd=str(workspace.root),
        model=app_config.model,
        mode=args.mode,
        sessions_dir=args.log_dir,
    )

    # -- TraceLogger (unified event tracing, shares SessionStore's file) ------
    from src.session.trace import TraceLogger
    trace = TraceLogger(session_store._path)  # same file, no duplicate
    # Record session metadata
    trace.session_start(
        workspace=str(workspace.root),
        provider=app_config.provider,
        model=app_config.model,
        mode=args.mode,
    )

    # -- Legacy logger (delegates to TraceLogger for backward compat) ---------
    logger = SessionLogger(trace.path, str(workspace.root), trace=trace)

    offline = bool(getattr(args, "offline", False)) or os.getenv("PONY_OFFLINE", "").strip().lower() in {"1", "true", "yes", "on"}
    no_shell = bool(getattr(args, "no_shell", False)) or os.getenv("PONY_NO_SHELL", "").strip().lower() in {"1", "true", "yes", "on"}
    no_intent = bool(getattr(args, "no_intent", False)) or os.getenv("PONY_SKIP_INTENT", "").strip().lower() in {"1", "true", "yes", "on"}
    no_subagents = bool(getattr(args, "no_subagents", False)) or os.getenv("PONY_NO_SUBAGENTS", "").strip().lower() in {"1", "true", "yes", "on"}

    # -- Tool registry ------------------------------------------------------
    registry = ToolRegistry()
    registry.register(ReadFile(workspace.root))
    registry.register(WriteFile(workspace.root))
    registry.register(FileEditTool(workspace.root))
    registry.register(ListFiles(workspace.root))
    registry.register(SearchFiles(workspace.root))
    if not no_shell:
        registry.register(GitDiff(workspace.root))
        registry.register(RunShell(workspace.root))
    registry.register(GlobTool(workspace.root))
    if not offline:
        registry.register(WebFetchTool())
        registry.register(WebSearchTool())
    registry.register(AskUserQuestionTool())
    registry.register(TodoWriteTool())
    registry.register(TodoUpdateTool())
    registry.register(SavePlanTool(workspace.root))

    # -- Skills (new feature) -----------------------------------------------
    from src.features.skills_bundled import register_bundled_skills
    from src.features.skills import discover_skills, start_skill_watcher
    if not no_subagents:
        register_bundled_skills()
        discover_skills(str(workspace.root))

        # Start background skill directory watcher (live reload, no restart needed)
        start_skill_watcher(str(workspace.root))

        # SkillTool — lets the model invoke skills autonomously (matches Claude Code)
        from src.tools.skill_tool import SkillTool
        registry.register(SkillTool())

    # AgentTool — lets the model spawn sub-agents (matches Claude Code AgentTool)
    agent_tool = None
    if not no_subagents:
        from src.tools.agent_tool import AgentTool
        agent_tool = AgentTool(
            parent_engine=None,  # wired after Engine creation
            tool_registry=registry,
            workspace_dir=workspace.root,
        )
        registry.register(agent_tool)

    # PlanIntentTool — lets main agent invoke IntentAgent on demand for complex multi-step tasks
    plan_intent_tool = None
    intent_mode = os.getenv("PONY_INTENT_MODE", "auto").strip().lower()
    if not no_intent and intent_mode not in {"off", "false", "0", "no"}:
        from src.tools.intent_tool import PlanIntentTool
        plan_intent_tool = PlanIntentTool(parent_engine=None)
        registry.register(plan_intent_tool)

    # -- Memory (new feature) -----------------------------------------------
    from src.features.memory import ensure_memory_dir
    memory_dir = app_config.memory_dir
    ensure_memory_dir(memory_dir)

    # -- Plan mode manager (new feature) ------------------------------------
    from src.features.plan import PlanModeManager
    plan_manager = PlanModeManager()
    permission.set_plan_manager(plan_manager)

    # -- Cost tracker (new feature) -----------------------------------------
    from src.features.cost_tracker import CostTracker
    cost_tracker = CostTracker(args.log_dir / "usage.sqlite3", str(session_store.path.resolve()))

    # -- Build system prompt ------------------------------------------------
    from src.context import build_system_prompt
    system_prompt = build_system_prompt(
        cwd=str(workspace.root),
        model=app_config.model,
        memory_dir=memory_dir,
    )

    # -- Build Engine -----------------------
    tools_list = list(registry.values())

    from src.features.intent_agent import IntentAgent
    from src.features.task_state import TaskStore
    intent_mode = os.getenv("PONY_INTENT_MODE", "auto").strip().lower()
    if no_intent or intent_mode in {"off", "false", "0", "no"}:
        intent_planner_obj, intent_gating = None, False
    elif intent_mode in {"always", "on", "force"}:
        intent_planner_obj, intent_gating = IntentAgent(), False
    else:
        intent_planner_obj, intent_gating = IntentAgent(), True
    cb_raw = os.getenv("PONY_CIRCUIT_BREAKER", "on").strip().lower()
    circuit_breaker_enabled = cb_raw not in {"off", "false", "0", "no"}
    task_store = TaskStore(args.log_dir / "tasks.sqlite3")
    engine = Engine(
        task_store=task_store,
        intent_planner=intent_planner_obj,
        intent_gating=intent_gating,
        circuit_breaker_enabled=circuit_breaker_enabled,
        tools=tools_list,
        system_prompt=system_prompt,
        permission_checker=permission,
        provider=provider,
        model=app_config.model,
        max_tokens=app_config.max_tokens,
        max_rounds=app_config.max_rounds,
        session_store=session_store,
        cost_tracker=cost_tracker,
        tool_registry=registry,
        workspace_dir=workspace.root,
        logger=logger,
        trace=trace,
        memory_dir=memory_dir,
        provider_factory=lambda: _make_provider(args, app_config, rate_limiter),
    )

    interrupted = engine._recovery.scan()
    if interrupted:
        print(term.info(f"Found {len(interrupted)} interrupted tasks. Use /task interrupted and /task resume <id>."))

    # Wire AgentTool and PlanIntentTool to the engine (deferred init)
    if agent_tool is not None:
        agent_tool.set_engine(engine)
    if plan_intent_tool is not None:
        plan_intent_tool.set_engine(engine)

    plan_manager.bind_engine(engine)
    plan_manager.set_permissions(permission)

    # -- Handle resume ------------------------------------------------------
    resumed = args.resume is not False
    if resumed:
        do_resume(engine, args.log_dir, str(workspace.root), args.resume)

    if not resumed:
        print_banner(provider, session_store, workspace, permission)

    # -- Enter REPL ---------------------------------------------------------
    from src.agent.cancellation import shutdown_tasks
    from src.features.skills import stop_skill_watcher
    try:
        if getattr(args, "prompt", None):
            engine.run(args.prompt)
        else:
            run_repl(
                registry=registry,
                permission=permission,
                engine=engine,
                log_dir=args.log_dir,
                workspace=str(workspace.root),
                session_store=session_store,
            )
    finally:
        shutdown_tasks()
        task_store.close()
        stop_skill_watcher()
        session_store.close()
        logger.close()
        session_store.close()
        cleanup_empty(logger.path)

    # Print cost summary
    print(f"\n{term.info(engine._cost_tracker.format_cost())}")


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _make_rate_limiter(app_config):
    raw_flag = os.getenv("PONY_API_RATE_LIMIT")
    if raw_flag is not None and raw_flag.strip() != "":
        if raw_flag.strip().lower() in {"off", "false", "0", "no"}:
            return None
    else:
        base = (getattr(app_config, "base_url", None) or "").lower()
        model = (getattr(app_config, "model", None) or "").lower()
        if any(host in base for host in ("127.0.0.1", "localhost", "[::1]")) or model.startswith("qwen4-35b-a3b"):
            return None
    from src.llm.rate_limit import APILimits, APIRateLimiter
    limits = APILimits.from_env()
    quota_db = Path(os.environ.get("PONY_API_LIMIT_DB",
                    str(Path.home() / ".config" / "pony-code" / "api_limits.sqlite3")))
    quota_account = APIRateLimiter.account_key(app_config.base_url,
        app_config.api_key or os.environ.get("DEEPSEEK_API_KEY") or os.environ.get("ANTHROPIC_API_KEY"))
    return APIRateLimiter(quota_db, account=quota_account, limits=limits)


def _make_provider(args, app_config: AppConfig, rate_limiter=None):
    """Create LLM provider from args + resolved config."""
    provider_name = (app_config.provider or getattr(args, "provider", None) or "deepseek").lower()
    if provider_name in ("deepseek", "openai"):
        model = app_config.model
        api_key = (
            app_config.api_key
            or os.environ.get("OPENAI_API_KEY")
            or os.environ.get("DEEPSEEK_API_KEY")
        )
        base_url = app_config.base_url or (
            os.environ.get("OPENAI_BASE_URL") if provider_name == "openai" else DEEPSEEK_API_BASE
        )
        enable_thinking = True if getattr(args, "thinking", False) else None
        return OpenAIProvider(
            model=model,
            api_key=api_key,
            base_url=base_url,
            rate_limiter=rate_limiter,
            enable_thinking=enable_thinking,
        )

    # Anthropic
    model = app_config.model
    if app_config.api_key:
        os.environ["ANTHROPIC_API_KEY"] = app_config.api_key
    return AnthropicProvider(model=model, rate_limiter=rate_limiter, base_url=app_config.base_url)


def _make_trace_logger(log_dir: Path, workspace: str = "") -> "TraceLogger":
    from src.session.logger import _workspace_dir_name
    from src.session.trace import TraceLogger
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    ws_dir = log_dir / (_workspace_dir_name(workspace) if workspace else "_default")
    ws_dir.mkdir(parents=True, exist_ok=True)
    return TraceLogger(ws_dir / f"session-{ts}.jsonl")


def _make_logger(log_dir: Path, workspace: str = "") -> SessionLogger:
    from src.session.logger import _workspace_dir_name
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    ws_dir = log_dir / (_workspace_dir_name(workspace) if workspace else "_default")
    ws_dir.mkdir(parents=True, exist_ok=True)
    return SessionLogger(ws_dir / f"session-{ts}.jsonl", workspace=workspace)
