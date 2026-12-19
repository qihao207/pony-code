# 历史摘要与任务记忆协作

## 分工

任务记忆由TaskStore管理goal、original_request、constraints、steps、status、outcome与revision。
摘要只保存历史背景：findings、attempts、decisions、open_questions、project_facts、historical_user_context。
摘要不是最新执行状态，不会写回TaskStore，也不能新增操作授权。

Engine的自动与手动压缩都会读取最新任务快照，作为摘要模型的只读task_memory_reference。
模型输出必须是六个字段的JSON对象，字段值为字符串数组；每字段最多12项、每项最多1200字符。
额外goal、constraints、steps、status、outcome、authorization等字段、非法JSON、缺失字段或错误类型会被拒绝。
不重试生成修复，不额外增加模型请求；自动压缩沿用原有失败处理并保留原消息。
模型输出结构通过校验后，程序补充historical_background标记、task_id_at_compaction及task_revision_at_compaction。
摘要仍通过Provider包装为conversation_summary，近期工具调用与结果的配对规则不变。

## 优先级

- 原始用户要求与后续明确澄清优先，模型提取的goal/constraints不能扩大或改变原文要求。
- 当前active_task_state以自然语言提供目标、约束、执行状态和带编号的步骤进度；每轮重新读取，不再向主Agent暴露任务ID和内部修订号。已有多步计划仅保留重规划所需的计划版本。
- 执行事实以最新实际工具结果及可核验的证据为准；任务步骤与证据矛盾时应核查更新。
- 历史摘要中的旧目标、旧授权、旧完成状态不能覆盖当前任务状态；open_questions不自动成为Todo。

示例：旧摘要声称所有测试通过，但后续工具返回pytest失败。
新摘要记录历史失败证据，并区分旧模型自述；当前步骤仍保持in_progress，不会由压缩改成completed。
之后步骤更新至completed，旧摘要修订号保持不变，模型仍读取最新任务状态。
历史用户偏好及前序任务原话可以保留，但应标明来源与范围，不能直接成为当前任务约束或授权。

## 兼容和边界

没有TaskState的旧调用保留原摘要模式，以免丢失唯一来源的用户目标和约束。
恢复的旧格式摘要也由每轮任务提示中的优先级规则降为历史背景，不被当成最新状态。
JSON校验防止重复控制字段，不保证字符串内所有事实正确，也不是安全沙箱。
自由文本中的语义冲突仍需模型结合当前用户指令与实际证据判断。
工具参数中共存的普通分析文本与Tool Calls现在都会进入摘要输入，避免历史执行动作遗漏。

## 验证

python -m pytest tests test_fix_verify.py -q
结果：293 passed，30 subtests passed。
新增18项测试覆盖两种Provider协议、非法控制字段、JSON格式、最新任务修订、失败后原历史保留、自动/手动入口和无任务记忆的兼容路径。
真实API测试：python scripts/test_task_history_live.py。
记录：benchmark_runs/task-history-cooperation/1791865217/report.json。
仅1次压缩请求，6.76秒；六字段结构通过，失败测试证据保留，任务状态和约束未改变。
该小样例不是所有任务下事实准确率或约束遵守率的证明。
