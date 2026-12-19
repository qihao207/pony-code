"""Offline request capture and approximate input attribution; never calls an API.

Uses an already-cached cl100k_base as a proxy, NOT DeepSeek's tokenizer. Blocks
tokenizer downloads. Reports counts/hashes only, never stores prompt contents.
"""
import argparse
from datetime import datetime, timezone, timedelta
import hashlib
import json
from pathlib import Path
import re
import sys
from types import SimpleNamespace
from unittest.mock import patch

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--workspace", type=Path, default=PROJECT)
    args = parser.parse_args()
    import tiktoken
    with patch("requests.get", side_effect=RuntimeError("Tokenizer cache missing; network disabled")):
        encoder = tiktoken.get_encoding("cl100k_base")
    def count(text):
        return len(encoder.encode(text, disallowed_special=()))
    def dump(value):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))

    from src.agent.loop import Engine
    from src.config import load_app_config
    from src.features.skills_bundled import register_bundled_skills
    from src.features.skills import discover_skills, list_skills, load_planned_skills
    from src.features.task_state import TaskStore
    from src.llm.provider import StreamEnd
    from src.llm.llm_utils import strip_meta
    from src.security.permission import PermissionChecker, Mode
    from src.tools.registry import ToolRegistry
    from src.tools.file_tools import ReadFile, WriteFile, FileEditTool, ListFiles, SearchFiles, GlobTool
    from src.tools.git_tools import GitDiff
    from src.tools.shell_tool import RunShell
    from src.tools.web_tools import WebFetchTool, WebSearchTool
    from src.tools.ask_tool import AskUserQuestionTool
    from src.tools.todo_tools import TodoWriteTool, TodoUpdateTool
    from src.tools.plan_tool import SavePlanTool
    from src.tools.skill_tool import SkillTool
    from src.tools.agent_tool import AgentTool

    workspace = args.workspace.resolve()
    config = load_app_config(SimpleNamespace())
    register_bundled_skills()
    discover_skills(str(workspace))
    registry = ToolRegistry()
    tools = [ReadFile(workspace), WriteFile(workspace), FileEditTool(workspace), ListFiles(workspace),
             SearchFiles(workspace), GitDiff(workspace), RunShell(workspace), GlobTool(workspace),
             WebFetchTool(), WebSearchTool(), AskUserQuestionTool(), TodoWriteTool(), TodoUpdateTool(),
             SavePlanTool(workspace), SkillTool()]
    tools.append(AgentTool(tool_registry=registry, workspace_dir=workspace))
    for tool in tools:
        registry.register(tool)
    report = {"model": config.model, "workspace": str(workspace), "permission_mode": "ask",
              "counter": "cl100k_base proxy, not DeepSeek tokenizer", "api_requests": 0,
              "scope": "Fresh synthetic first-main-loop examples using current Engine and application tools",
              "percent_denominator": "sum of independently tokenized components; not context-window size",
              "skills": [s.name for s in list_skills()], "cases": []}

    def capture_case(name, mode, loaded):
        store = TaskStore()
        request = ("解释 src/agent/loop.py 的主要作用，不要修改代码。" if mode == "direct" else
                   "检查算法边界并修复问题，不要修改 tests/，保持接口兼容，完成后运行测试。")
        tid = store.create(request, constraints=[{"kind": "semantic", "text": "不要修改代码"}] if mode == "direct" else
            [{"kind": "deny_write", "text": "不要修改 tests/", "path": "tests/"},
             {"kind": "semantic", "text": "保持接口兼容，完成后运行测试"}])
        store.update(tid, execution_mode=mode,
            steps=[] if mode == "direct" else [
                {"subject": "定位", "description": "检查代码和边界条件", "status": "pending"},
                {"subject": "修复并验证", "description": "运行相关测试确认行为", "status": "pending"}],
            recommended_skills=loaded, skill_guidance=load_planned_skills(loaded))
        captured = {}
        def stream(**kwargs):
            captured.update(kwargs)
            captured["task_prompt"] = store.prompt(tid)
            yield StreamEnd({"role": "assistant", "content": "offline capture"}, text="offline capture")
        provider = SimpleNamespace(provider_name="openai", tools_for_provider=lambda r: r.to_openai(),
            make_user_message=lambda text: {"role": "user", "content": text}, send_message_stream=stream)
        permission = PermissionChecker(); permission.mode = Mode.ASK
        engine = Engine(tools, "", permission, provider, model=config.model, max_tokens=config.max_tokens,
            workspace_dir=workspace, memory_dir=config.memory_dir, tool_registry=registry, task_store=store, task_id=tid)
        list(engine.submit(request))
        system = captured["system_prompt"]
        task_prompt = captured["task_prompt"]
        assert system.endswith(task_prompt)
        core = system[:-len(task_prompt)]
        parts = {}
        parts["当前任务说明"] = count(task_prompt)
        for tag, label in [("project_instructions", "项目说明 CLAUDE.md"), ("project_memory", "长期记忆索引")]:
            match = re.search(r"<" + tag + r">.*?</" + tag + r">", core, re.S)
            parts[label] = count(match.group()) if match else 0
            if match:
                core = core.replace(match.group(), "", 1)
        skill_start = core.find("──────────────────────────────────────────\n🔧 AVAILABLE SKILLS")
        listing = core[skill_start:] if skill_start >= 0 else ""
        core = core[:skill_start] if skill_start >= 0 else core
        descriptions, names = [], []
        for line in listing.splitlines():
            if line.startswith("- /") and ": " in line:
                descriptions.append(line.split(": ", 1)[1])
                names.append(line.split(": ", 1)[0])
            else:
                names.append(line)
        parts["基础系统提示词及环境"] = count(core)
        parts["Skill 目录描述"] = sum(count(d) for d in descriptions)
        parts["Skill 名称及目录格式"] = count("\n".join(names))
        schemas = captured["tools"]
        tool_report = []
        for schema in schemas:
            fn = schema.get("function", schema)
            description = count(fn.get("description", ""))
            parameters = count(dump(fn.get("parameters", fn.get("input_schema", {}))))
            wrapper = {**schema, "function": {"name": fn["name"], "description": "", "parameters": {}}}
            overhead = count(dump(wrapper))
            tool_report.append({"name": fn["name"], "description_tokens": description,
                                "schema_tokens": parameters, "wrapper_tokens": overhead,
                                "total": description + parameters + overhead})
        parts["工具功能描述"] = sum(t["description_tokens"] for t in tool_report)
        parts["工具参数 Schema（含参数说明）"] = sum(t["schema_tokens"] for t in tool_report)
        parts["工具名称及结构"] = sum(t["wrapper_tokens"] for t in tool_report)
        messages = strip_meta(captured["messages"])
        parts["已加载 Skill 正文及包装"] = sum(count(dump(m)) for m in messages
            if isinstance(m.get("content"), str) and m["content"].startswith("[已加载技能 / loaded_skill_guidance]"))
        parts["用户请求及其他消息"] = sum(count(dump(m)) for m in messages
            if not (isinstance(m.get("content"), str) and m["content"].startswith("[已加载技能 / loaded_skill_guidance]")))
        total = sum(parts.values())
        payload = {"messages": [{"role": "system", "content": system}, *messages], "tools": schemas}
        result = {"name": name, "execution_mode": mode, "loaded_skills": loaded, "tool_count": len(schemas),
            "message_count": len(messages), "estimated_total": total,
            "whole_json_proxy_tokens": count(dump(payload)),
            "components": [{"name": k, "tokens": v, "pct": round(v / total * 100, 2)} for k, v in parts.items()],
            "tools": sorted(tool_report, key=lambda t: t["total"], reverse=True),
            "payload_sha256": hashlib.sha256(dump(payload).encode()).hexdigest()}
        report["cases"].append(result)
        store.close()
    capture_case("新任务首轮：直接执行，未加载技能正文", "direct", [])
    capture_case("新任务首轮：多步任务，未加载技能正文", "tracked", [])
    selected = [n for n in ["algorithm-review", "test"] if n in report["skills"]]
    capture_case("新任务首轮：多步任务，已加载算法审查与测试技能", "tracked", selected)
    stamp = datetime.now(timezone(timedelta(hours=8))).strftime("%Y%m%dT%H%M%S%z")
    output = PROJECT / "benchmark_runs" / f"prompt-parts-{stamp}"
    output.mkdir(parents=True)
    (output / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print("REPORT", output / "report.json")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
