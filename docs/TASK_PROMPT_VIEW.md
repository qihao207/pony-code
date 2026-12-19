# 给主 Agent 的自然语言任务视图

TaskStore 保留完整 SQLite 数据；`TaskStore.prompt()` 委托 `task_prompt.render_task_prompt()`
只渲染执行所需内容。无需模型翻译，不增加 API 调用，每轮读取最新状态。

保留：精确用户原文、归纳目标（与原文不同时）、用户补充、约束及禁止写入路径、当前执行状态、
恢复/失败等影响决策的结果、步骤编号/状态/要求。相同目标和原文只显示一次，不截断约束。

省略：任务/会话/父任务/运行/尝试 ID、内部修订号、时间戳、工作区管理字段、意图分类、
原文引用及来源等元数据。不重复注入证据账本或技能正文。

已有非 direct 步骤时，仍显示“当前计划版本”，并告诉模型将该数字用于工具参数
expected_plan_revision。步骤编号与 todo_update 的 1-based 编号一致。direct 无需该信息，
只提醒直接执行、不调用 Todo。无步骤时不伪造完成百分比。

示例（外围 active_task_state 标签用于分隔，不再包裹 JSON）：

```text
任务目标：修复解析逻辑并验证
用户原始要求（优先遵守，不得因目标归纳而遗漏细节）：修复 parser.py，不要修改 tests/
必须遵守的约束：
  - 不要修改测试文件
    禁止写入的工作区相对路径：tests/
当前状态：执行中
步骤进度：已标记完成 1/2 项；标记不代替验证证据。
  1. [已完成] 定位问题
  2. [进行中] 修改并测试
当前计划版本：1。更新进度用 todo_update，步骤编号沿用上面的编号。
仅需调整计划时使用 todo_write，说明 replan_reason，并将 expected_plan_revision 设为 1。
```

此修改只影响主循环的当前任务提示，不改变 `/task` 用户查询、SQLite 存储、检查点、
恢复校验和摘要模型的内部结构化协议。历史摘要的程序来源标记也保留。

测试覆盖：两种 Provider 的实际主循环请求组装、进度跨轮更新、版本驱动重规划、
存储不变、禁止写入仍有效、SQLite 重开、原文精确字面值、用户补充、等待问题和恢复说明。

```powershell
python -m pytest tests/test_task_prompt_view.py tests/test_task_state.py tests/test_todo_unification.py tests/test_task_history_compaction.py tests/test_task_routing.py -q
```
