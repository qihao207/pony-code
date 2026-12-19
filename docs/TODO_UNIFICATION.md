# 初始规划与Todo统一

意图识别的 todos 写入 TaskState.steps，Todo工具读取同一份状态。
direct 的 steps 保持空，模型不获得Todo工具，直接调用工具也不会创建步骤。
tracked/auto 已有步骤时，todo_update 原子更新指定状态；没有步骤时才用 todo_write 创建。

已有计划不同于提交的列表时，todo_write 必须提供非空 replan_reason 和当前 expected_plan_revision，否则返回 TODO_PLAN_CONFLICT，不覆盖状态。
完全相同的列表是幂等空操作；真正替换才增加 plan_revision。todo_update 不增加 plan_revision，可选 expected_plan_revision 防止旧编号更新新计划。
更新在 TaskStore 的 BEGIN IMMEDIATE 事务中完成，批量索引先全部校验；任一无效则整个批次不修改。并发更新不同步骤不会使用旧快照互相覆盖。
保持恢复所有权/attempt校验及终态拒绝。替换理由是模型解释，不能证明计划在语义上正确；Todo状态仍需工具证据验证。

系统提示、TaskState提示和工具描述保持同一规则。进度提醒：
- direct 不提醒；已有未完成步骤提醒todo_update，不要求重新创建。
- 已有步骤全部完成不催促重新建计划；没有步骤时才建议复杂任务创建计划。
- 成功todo_write或todo_update都重置提醒计数，失败调用不重置。
- 每轮用户任务开始重置计数，提醒持久化并进入当次模型请求。

新增12项测试覆盖初始计划更新、替换原因/版本、幂等写、批量原子失败、并发更新、旧编号拒绝、direct保护及5种主循环提醒场景。
测试入口：python -m pytest tests/test_todo_unification.py -q。
