# SQLite任务中断恢复

默认应用的tasks.sqlite3增加恢复表，原有tasks/task_events兼容读取，不删除历史数据。
Engine使用持久化TaskStore时自动启用；仅内存TaskStore不启用恢复。

## 持久化数据

- task_runs：每个Pony实例的run_id、工作区、PID、租约和状态。默认10秒续约、60秒租约。
- task_attempts：task_id保持不变，每次恢复产生新的attempt_id，旧尝试保留。
- task_checkpoints：规划后、开始执行请求、工具结果完整回传、正常结束时的消息快照与任务修订。
- task_model_responses：完整流成功且调用ID合法后，先记录模型响应和所有工具调用，再允许执行工具。
- task_operations：执行前登记调用和参数，执行后记录成功/失败；未确定结果的操作恢复时转为unknown。

创建任务和所属尝试在同一SQLite事务内保存，避免创建完成后、绑定实例前崩溃的窗口。
领取恢复使用BEGIN IMMEDIATE事务。run_id、attempt_id和租约检查防止旧实例或迟到子线程覆盖新执行状态。
失效租约只说明实例失去执行权，不等于操作没有产生副作用。

## 使用

```text
/task interrupted
/task operations <task_id>
/task resume <task_id>
```

启动时扫描已失效的已知实例，不自动执行任务。硬退出后可能需要等待原60秒租约到期，再查询或恢复。
活跃实例的任务不能被另一个实例接管；completed任务不能再次恢复。
用户主动取消不会自动变成需要执行的任务，但显式/task resume可以恢复cancelled任务；failed也支持手动恢复。
必须使用原工作区和同一Provider消息协议，保留原SQLite文件。Docker重建须保留挂载的.sessions/tasks.sqlite3。
/任务恢复与/resume对话恢复不同；/resume仍负责会话历史。

恢复加载最近稳定消息、原任务目标/约束/步骤，跳过再次意图规划。
完成工具记录和子任务结果作为恢复证据注入，主模型判断剩余工作，不恢复旧Python线程或模型流。
已完成子任务复用记录；中断子任务不自动重放旧线程，主Agent核查后再决定派发新的子任务。
最终completed仅表示当前Engine流程正常结束，不是独立的任务验收证明。

## 不确定副作用

只读操作可重新核验。文件prepare/release视为无内容写入动作，恢复时重新获取租约。
Shell、文件apply以及其他可能写入的工具没有确定结果时，拒绝恢复整个相关任务树。
先核查文件、外部服务及旧进程确实已停止，再记录处理结论：

```text
/task resolve <task_id> <operation_id> applied
/task resolve <task_id> <operation_id> not_applied
/task resolve <task_id> <operation_id> abandon
```

三个值表示确认已应用、确认未产生效果、不再执行该操作。这是用户核查后的声明，程序不会代替用户证明。
只记录结论，不执行工具。子任务的不确定操作要用对应子task_id处理，然后再恢复父任务。
恢复期间同一任务中已成功的相同工具/参数，或确认applied/abandon的相同操作，会返回此前记录而不再次执行。
这是保守的防重复措施，不是跨任务/任意参数变化的恰好一次保证；需重新运行相同Shell命令时必须先评估这一保护。
当前不自动核验外部副作用、不自动杀死遗留宿主子进程、不保证响应取消的任意Python线程被强杀。
没有实例/尝试记录的旧版本任务不会凭PID或running状态被猜测接管，需作为新任务人工继续。

## 验证

```powershell
python -m pytest tests test_fix_verify.py -q
python scripts/test_task_recovery_live.py
```

覆盖：实例存活/租约失效、并发单次领取、旧尝试拒绝、父子身份隔离、完整响应先登记、未知副作用阻断、已成功操作防重放、手动取消恢复、路径/协议不一致及恢复命令。
硬退出测试在真实子进程写入文件后os._exit，验证SQLite遗留running操作转为unknown且不盲目重复写入。
真实API报告：benchmark_runs/task-recovery/1791871479/report.json，模拟旧实例丢失后真实执行1次模型请求；同task_id、不同attempt_id，保留原约束，interrupted→running→completed，回答5。
首轮记录1791871198中恢复同样完成，但测试最初只接受裸数字5而拒绝等价表达2+3=5；后续样例判定接受两种表达，原记录保留。

最终完整回归：332 passed，30 subtests passed。
