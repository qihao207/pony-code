# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## 项目简介

Pony Code（`pony-code`）— 轻量级终端编程助手，纯 Python 实现。Agent 通过 `while True` 循环自主调用工具（文件操作、shell、web 搜索等）与代码库交互，支持流式输出、Landlock/Docker 沙箱、混合意图规划、增量账本上下文压缩、Skills 系统和 KAIROS 记忆。

## 常用命令

```bash
# 运行所有单元测试（23 个，无需 API key）
python -m pytest test_all.py -v

# 运行所有测试（含 tests/ 目录）
python -m pytest tests/ -v

# 只跑单个测试文件
python -m pytest tests/test_edit_lease.py -v
python -m pytest tests/test_runtime_safety.py -q

# 只跑某个具体测试函数
python -m pytest test_all.py::test_agent_single_tool_cycle -v

# 集成测试
python tests/integration/test_project_workflow.py

# 直接启动（需设置 DEEPSEEK_API_KEY）
python main.py
python main.py --provider deepseek --model deepseek-v4-flash --mode ask
python main.py --workspace /path/to/project --mode auto

# pip 安装后可全局使用
pip install git+https://github.com/<your-username>/pony-code.git
pony
```

**环境变量**：
- `DEEPSEEK_API_KEY` — DeepSeek API key（默认 provider）
- `ANTHROPIC_API_KEY` — Anthropic API key（provider=anthropic 时）
- `PONY_MODEL` — 覆盖模型名
- `PONY_DISABLE_AUTO_COMPACT=1` — 禁用自动压缩

## 架构

### 入口链路

```
main.py → src/app.py::run() → 组装 Provider/Tools/Engine → src/repl.py::run_repl() → 交互循环
```

`src/app.py::run()` 是唯一的组装点：加载配置（CLI > env > TOML）、创建 Provider、注册全部工具到 `ToolRegistry`、初始化 SessionStore/PermissionChecker/PlanModeManager/CostTracker，最后创建 `Engine` 并传入 REPL。`AgentTool` 在 Engine 创建后通过 `set_engine()` 延迟绑定（因为创建工具时 Engine 还不存在）。

### Agent 主循环（src/agent/loop.py）

Engine 核心流程（每轮迭代）：
1. **Microcompact** — 截断旧工具结果（零 API 成本，30s 时间屏蔽 + 8 工具白名单）
2. **Auto-compact** — token 超阈值时用 LLM 做结构化摘要（连续 3 次失败熔断）
3. **API 流式调用** — 带重试（指数退避 + jitter，最多 10 次）
4. **工具执行** — `StreamingToolExecutor`：只读工具并行（ThreadPoolExecutor），写入工具串行
5. **终止判断** — 模型不再调用工具则返回

终止原因（Terminal.reason）：`completed`、`aborted_streaming`、`aborted_tools`、`model_error`、`max_turns`、`blocking_limit`、`prompt_too_long` 等。

关键常量：`MAX_TOOL_ROUNDS=60`（警告）、`AUTOCOMPACT_BUFFER_TOKENS=13_000`、`MAX_CONSECUTIVE_AUTOCOMPACT_FAILURES=3`。

### 工具系统（src/tools/）

- `base.py` — `Tool` 协议 + `ToolResult`（含 error_code、retryable 字段）
- `registry.py` — `ToolRegistry` 注册/查询
- `validation.py` — `jsonschema` 参数校验（prepare/apply 区分必填字段）
- `file_tools.py` — ReadFile/WriteFile/FileEditTool/ListFiles/SearchFiles/GlobTool，共享**进程内编辑租约**（prepare→apply→release，两个工具共享锁，apply 时在锁内比较文件字节防覆盖）
- `shell_tool.py` — RunShell：30s 超时、>15s 自动转后台、Windows Job Object 进程树管理、exit code 语义解释
- `agent_tool.py` — 子 Agent 工具（独立 Engine，共享 tool_registry）
- `safety.py` — StuckDetector（连续重复读取检测）+ StaleReadDetector

### 权限系统（src/security/permission.py）

三种模式：`plan`（只读，拒绝写入）/ `ask`（写入需确认）/ `auto`（低风险自动，高风险确认）。
**自杀防护**（任何模式永不允许）：`taskkill /IM python`、`kill -9 -1`、fork bomb。
**高危命令检测**：sudo/shutdown/rm -rf/curl|bash 等即使 auto 也需确认。
文件工具通过 `WorkspaceSandbox.safe_path()` 限制在工作区内（拒绝 `..` 和绝对路径越界）。**`run_shell` 不受路径限制**。

### 上下文管理（src/context.py）

- `build_system_prompt()` — 静态部分（工具说明/安全规则）+ 动态部分（cwd/日期/Git/CLAUDE.md/记忆/Skills）
- `compact_messages()` — LLM 结构化摘要（auto-compact 用）
- `apply_tool_result_budget()` — per-tool 大小上限，超大输出持久化到 `.pony-output/`

### 会话与记忆

- `src/session/logger.py` — SessionStore/SessionLogger，`.sessions/<workspace>/session-*.jsonl`
- `src/session/trace.py` — TraceLogger（事件追踪，与 SessionLogger 共用文件）
- `src/features/memory.py` — KAIROS 记忆：子 Agent 自动提取，存 `~/.config/pony-code/memory/`，MEMORY.md 索引 + 独立 .md 文件（YAML frontmatter），超 1 天注入"可能过时"提示

### Skills 系统（src/features/skills.py）

双入口触发：模型调用 `SkillTool` 或用户斜杠命令（`/review`、`/commit` 等）。
- `skills_bundled.py` — 内建 skills
- `discover_skills()` — 扫描工作区 `SKILL.md`
- `start_skill_watcher()` — 后台文件监听，支持热加载

## 重要设计约定

- **配置优先级**：CLI 参数 > 环境变量 > TOML 文件（`~/.config/pony-code/config.toml` 或 `./.pony-code.toml`）
- **Provider**：`deepseek`（默认，OpenAI 兼容协议）和 `anthropic`（原生流式），统一抽象为 `LLMProvider`
- **编辑租约**：修改已有文件必须 `action="prepare"` 获取最新内容 + 300s 租约，再 `action="apply"` 提交；`release` 放弃。新建文件可直接 apply。
- **取消传播**：`CancellationToken` 经 ContextVar 传递，Ctrl+C 取消当前 Engine，`/cancel` 取消后台任务。取消不回滚已完成的文件修改。
- **超大工具输出**：超过 per-tool 上限时持久化到工作区 `.pony-output/`，消息中留占位符，不自动清理
