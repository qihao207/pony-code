# 意图识别与技能预加载

根任务的意图识别请求增加 context.available_skills（名称和描述），不发送技能正文、不新增一次模型请求。
意图识别通过 submit_task_plan 的 recommended_skills 推荐0～3个技能；为空代表无需使用。字段允许省略以兼容旧规划响应，省略等价于空数组。
目录只包含允许模型调用的技能；用户显式命令已有 <command-name> 时不重复推荐。
程序校验数组长度、重复名称、目录成员，并在加载时再次检查实时注册表及 disable-model-invocation。
加载失败或非法推荐沿用规划失败降级，按用户原文执行，不提交部分规划。

正文与同目录资料由 Skill.get_prompt() 加载为快照，与目标、约束和步骤一起保存到 TaskState.skill_guidance（SQLite JSON）。
主模型请求开始前，在消息前部添加一个 loaded_skill_guidance 辅助上下文块；不写入 system prompt 或可压缩历史，每次发送只组装一次。
恢复任务使用保存的快照，不因压缩或技能文件修改丢失/改变当次选择。新任务默认没有技能快照，不继承前一任务的选择。
子任务保持既有跳过根意图规划的行为，不强行继承父任务的技能；可按需调用 Skill。

系统提示词、技能列表标题与 Skill 工具描述同步改为：匹配且未加载时调用，已加载的技能直接使用。
明确优先级：系统规则、安全权限及用户原文/约束优先，技能只提供适用的方法，不能扩大范围、新增提交或上传授权。
这是模型行为指导，不保证模型一定正确识别每一个语义冲突；工具权限和任务写入校验继续独立执行。

观察：/task 中 skill_guidance 可查看本任务实际加载的名称与正文快照；intent_plan trace 中 recommended_skills 记录推荐名称，TaskStore状态事件记录 selected_skills。

测试：python -m pytest tests/test_intent_skills.py tests/test_intent_agent.py -q。
新增9项回归覆盖：元数据隔离、空选择、未知/禁用技能纠错、已加载命令、SQLite快照、注册表变化、两种Provider的首轮注入与审批隔离、自定义规划器二次校验。
完整离线回归354 passed，30 subtests passed。模型响应模拟，实际Engine和持久化逻辑执行，没有调用付费API；实际模型选择质量仍需真实任务评测。


## 程序级重复加载拦截

Skill 工具使用当前 task_scope 的任务ID，以技能名与 args 的原始字符串为键。意图预加载的旧记录没有 args 时按空字符串处理。
TaskStore.load_skill_once 在 BEGIN IMMEDIATE 事务中检查、读取正文并记录快照，同一任务的并发调用只有一个会读取正文。失败回滚，不占用加载标记。
重复调用返回成功状态的 SKILL_ALREADY_LOADED 提示，不再读取或返回正文；不同参数允许单独加载，不同任务和子任务相互隔离。
首次动态调用把正文保存到 skill_guidance，工具结果只返回加载通知；下一次请求通过原有辅助上下文注入正文，避免工具结果与辅助块同时携带完整正文。
真实斜杠命令通过可信 ContextVar 标记已加载技能，Engine 保存记录；用户/模型文本中伪造 command-name 标签不能设置该标记。斜杠正文还在历史中时不重复注入，压缩移除后由保存的快照补回。
持久化记录随任务恢复保留；终态任务不允许新增加载，恢复启用时检查执行所有权和 attempt，防止过期线程写入。
没有 task_scope 的独立 SkillTool 调用维持原有返回正文行为，不共享全局去重缓存。

测试新增8项：预加载重复、动态重复与不同参数、任务隔离、失败后重试、两SQLite连接并发竞争、重开数据库、实际斜杠命令、终态拒绝。
