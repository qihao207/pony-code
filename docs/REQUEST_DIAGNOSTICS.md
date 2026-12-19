# 请求取消、Trace 与验证反馈

## 请求生命周期

OpenAI 兼容接口保留同步 Provider/Agent Loop。网络层通过
`CancellableOpenAI` 在独立、受管理的线程内运行异步 HTTP。
每次请求拥有自己的异步任务、客户端和响应流，不关闭其他 Agent 的连接。
取消信号通过 `call_soon_threadsafe(task.cancel)` 中断等待响应头或读取流，
退出时关闭响应与客户端，并有界等待请求线程退出。它不使用 Python 强杀线程。

CancellationToken 可以携带继承的单调时钟 deadline。意图规划将默认
60 秒期限传入 Token，HTTP 同时遵守调用方剩余期限与自身请求总时限。
SDK 超时作为 APITimeoutError 交给原有重试流程；用户取消不重试。
底层 DNS、系统调用和清理仍不是硬实时保证；HTTP 回归覆盖响应头前和流中取消。

当前改动针对 OpenAI 兼容接口，未将 Anthropic 接口替换成相同传输实现。

## 事件含义

- `model_request/model_response`：主 Loop 的一次模型调用阶段，可能包含重试。
- `api_request/api_response`：一次实际 SDK 请求尝试，包括意图规划。
- `request_id`：本地请求关联 ID；`server_request_id`：服务商返回的 ID，可能缺失。
- `quota_wait_ms`：发送前本地限流等待；`headers_ms`：取得响应头耗时；
  `first_chunk_ms`：首个原始 SDK 数据块耗时。不是首个可展示文本的时间。
- `stage` 区分等待响应头、读取流、完整结束和 HTTP 错误响应；同时保存
  HTTP 状态、异常类型、底层 cause 类型、结束原因和有界的工具参数分片预览。
- `input_tokens/output_tokens` 使用实际 usage；取不到记 `null` 并设置
  `usage_missing=true`，费用未知同样记 `null`。失败请求也写入用量账本的缺失标记。
- 工具事件由 Loop 写一次，通过 `tool_call_id/run_id` 关联；错误状态与
  `error_code` 来自结构化工具结果。旧 Logger 仅在没有独立 Trace 时兜底。

Observer 按生成器每次推进设置、退出后恢复，不在 yield 期间污染其他 Agent。

## 参数纠错

非法 JSON 一律拒绝执行。ToolUseBlock 保留 `raw_arguments`，Trace 记录
有界预览，完整原文保存在历史/Checkpoint 的内部 `_raw_arguments` 字段。
发往模型时 `strip_meta` 去掉内部字段，历史工具参数保持合法 JSON 结构，
避免网关在解析历史参数时返回 400。原文通过工具错误反馈供模型纠正。
不使用 eval，也不将 Python 字典宽松转换为可执行工具参数。

意图规划的 Todo 初始状态统一由程序赋为 pending。模型可以省略状态；
若显式返回 in_progress/completed，Schema 仍拒绝，不默默接受错误状态。

## 复现与验收

系统提示词要求按已定位缺陷编写小型边界断言测试，失败应重新抛出或非零退出，
然后进行最小修复并复跑。Shell 在退出码 0 但输出 Python traceback 时增加
verification warning，保留真实进程状态，不靠字符串伪造执行失败。
这只能提示模型；不能证明任意测试充分，独立验收仍是任务是否通过的依据。

俄罗斯方块测试运行器显式禁用交互 stdin。高危或动态命令需要审批时拒绝，
不能卡在 Windows 继承的控制台菜单，也不会自动批准。
