# 任务规划阶段

应用在Engine构造时注入IntentAgent，替代目标/约束提取请求，不同时调用两者。
它用独立上下文调用同一Provider，只暴露submit_task_plan，不提供文件、Shell、网络或子Agent工具。
上下文包含原始任务、最多8条近期用户/助手消息（每条最多1000字符）、上一同会话任务摘要、继承约束、工作区、权限模式及工具名称。

## 提交与保存

规划工具提交intents、goal、goal_quotes、constraints、needs_clarification、clarification_questions、todos。
JSON Schema和原文/路径校验通过后，Engine以一次SQLite事务保存目标、追加约束、初始Todo和规划字段。
Todo初始状态只能pending。主Agent可根据证据调整步骤，修改会记录事件并增加plan_revision。
意图类型不是权限授权；继承约束不能被规划移除。

## 生命周期

planning_status依次为not_started、analyzing、succeeded；失败时failed，取消时cancelled。
需要澄清时任务状态waiting_user，主执行不启动；下一条普通输入作为补充，同一task_id重新规划。
问题与回答分别保存到会话/任务状态；/cancel、/clear、切换会话会取消待澄清任务。
格式错误最多修正一次；网络错误不无限重试。规划默认总时限60秒，取消信号可关闭支持取消的模型流。
失败显示警告，保留原始任务并标记planner_error，再由主Agent按原文处理。

## 子任务与观测

通用子Agent继承父约束，planning_status为delegated，不重复调用前置规划Agent；其委派指令由父Agent提供，子Todo独立。
/task查看意图、规划状态、Todo、plan_revision及错误；Trace记录intent_request/intent_invalid/intent_plan/intent_failed并关联task_id。
用量purpose=intent区别于执行chat；仍共用同一会话费用账本。

## 边界

它是进程内独立推理阶段，不是独立服务器。规划只说明意图和建议，不能保证业务验收。
语义约束依赖模型遵守，明确路径规则只检查专用文件工具，不约束任意Shell脚本。
没有进程重启恢复、依赖图调度或分布式任务领取；待澄清续接指针也只保存在当前Engine内。
原始任务持续保留并注入，目标归纳不能覆盖原文。


## 简单任务直接执行

规划提交新增execution_mode（direct/tracked）。单文件实现明确、一次运行可验证的任务默认direct，技术选型约束不构成复杂度。
direct模式程序清空规划里的多余Todo，执行请求不提供todo_write/todo_update，也不触发Todo提醒。
该模式下Todo工具不会修改步骤；复杂任务tracked仍可使用进度工具。
模型分类仍可能错误；当前所有主任务仍先规划一次，并未免除规划API调用。
