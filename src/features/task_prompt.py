"""Execution-facing task view. Persistence keeps the full machine-readable state."""


STATUS_TEXT = {
    "pending": "待开始", "running": "执行中", "waiting_user": "等待用户补充或确认",
    "completed": "已结束", "failed": "执行失败", "cancelled": "已取消",
    "timed_out": "已超时", "interrupted": "执行中断",
}
STEP_TEXT = {"pending": "待处理", "in_progress": "进行中", "completed": "已完成"}
OUTCOME_TEXT = {
    "awaiting_clarification": "需先获得用户补充，再继续执行。",
    "execution_failed": "本次执行出现错误，不能视为完成。",
    "unfinished_steps": "仍有未完成步骤，不能宣称全部完成。",
    "model_reported": "完成情况由模型报告，是否验证通过须以实际证据为准。",
    "recovering": "正在恢复此前中断的任务，先核对已有结果，避免重复产生副作用。",
}


def render_task_prompt(state, precedence):
    """Render useful facts without IDs, timestamps, source metadata or JSON.

    No model rewrite/truncation: preserve exact requests, paths and restrictions.
    Step numbers remain compatible with todo_update; plan version is shown only
    when an existing non-direct plan may need optimistic-concurrency validation.
    """
    lines = ["", "<active_task_state>", "当前任务说明（由程序根据最新任务记录提供）："]

    def value(label, text):
        text = str(text)
        parts = text.split("\n")
        lines.append(label + parts[0])
        lines.extend("    " + part for part in parts[1:])

    original = state.original_request or state.goal
    if original == state.goal:
        value("任务目标与用户原始要求：", original)
    else:
        value("任务目标：", state.goal)
        value("用户原始要求（优先遵守，不得因目标归纳而遗漏细节）：", original)
    if state.clarification_answers:
        lines.append("用户后续补充（按时间顺序理解；不构成额外权限）：")
        for index, answer in enumerate(state.clarification_answers, 1):
            value(f"  {index}. ", answer)

    lines.append("必须遵守的约束：")
    if state.constraints:
        for rule in state.constraints:
            text = rule.get("text") or rule.get("quote") or "遵守用户原文中的限制。"
            value("  - ", text)
            if rule.get("kind") == "deny_write" and rule.get("path"):
                value("    禁止写入的工作区相对路径：", rule["path"])
    else:
        lines.append("  尚未单独记录约束；仍须遵守用户原始要求和后续补充中的所有限制。")

    lines.append("当前状态：" + STATUS_TEXT.get(state.status, "需核查当前执行状态"))
    if state.outcome in OUTCOME_TEXT:
        lines.append(OUTCOME_TEXT[state.outcome])
    if state.planning_status == "failed" or state.constraint_extraction == "failed":
        lines.append("自动规划或约束提取失败；以用户原始要求为准，不能认为不存在约束。")
    if state.status == "waiting_user" and state.clarification_questions:
        lines.append("等待用户回答的问题：")
        for question in state.clarification_questions:
            value("  - ", question)

    if state.execution_mode == "direct":
        lines.append("执行方式：直接完成操作和必要验证，不调用 todo_write 或 todo_update。")
    else:
        if state.steps:
            done = sum(step.get("status") == "completed" for step in state.steps)
            lines.append(f"步骤进度：已标记完成 {done}/{len(state.steps)} 项；标记不代替验证证据。")
            for index, step in enumerate(state.steps, 1):
                status = STEP_TEXT.get(step.get("status"), "状态待核查")
                value(f"  {index}. [{status}] ", step.get("subject", "未命名步骤"))
                description = step.get("description")
                if description and description != step.get("subject"):
                    value("     要求：", description)
            lines.append(f"当前计划版本：{state.plan_revision}。更新进度用 todo_update，步骤编号沿用上面的编号。")
            lines.append(f"仅需调整计划时使用 todo_write，说明 replan_reason，并将 expected_plan_revision 设为 {state.plan_revision}。")
        else:
            lines.append("尚未建立步骤；简单任务直接完成，确需分阶段追踪时再用 todo_write 建立计划。")
    lines.extend(["用户原始要求和明确补充优先；任务目标只是归纳，不能扩大范围或覆盖原文。",
                  "</active_task_state>", precedence])
    return "\n".join(lines)
