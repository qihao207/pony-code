# API 配额防限流

未配置时 Pony 默认启用本地限流：RPM 10、TPM 300000、滚动 7 天总 token 1000000000。当前 `.env.example` 使用 `PONY_API_RATE_LIMIT=off`，复制该示例或在环境中设置同名变量即可关闭本地限流；服务商配额不受影响。
限流器在Provider发出SDK请求前执行，覆盖主Agent、后台/前台子Agent、IntentAgent、压缩、记忆提取，以及失败后的每次重试。
父子Provider工厂共享同一限流器；使用相同数据库与API身份的其他Pony进程也共享配额。

## 请求与token

- 每次网络尝试先登记；按60秒滑动窗口计数，并以60/RPM+0.1秒平滑发出请求，默认约6.1秒。
- 包含system、messages、tools的JSON UTF-8字节数加64作为保守输入token估计，再预留max_tokens输出预算。
- 估计输入能放入TPM而输出预算过大时，下调本次max_tokens，不截断输入。估计输入本身超过TPM时拒绝发送，提示先压缩上下文。
- 分钟窗口保留完整预留额度，即便实际输出较少也不提前释放，兼容按最大输出预算计量的网关。
- 周窗口在收到完整usage后按输入+输出对账（输入已含缓存，不重复相加）；usage缺失、超时、断流、崩溃时保留预留值。
- 周预算不足直接返回API_WEEKLY_QUOTA，不发送请求、不自动重试、不等待一周。每次请求按当前时间重新检查过期记录。
- 429的Retry-After同步到共享数据库，无此字段时冷却60秒。已在途请求无法撤回，外部程序也可能消耗同一账号配额，因此仍保留原有有限重试。
- 等待期间检查取消信号、处理主线程审批，并显示等待原因。原有子Agent总时限及IntentAgent截止时间仍包含排队时间，繁忙时可能超时。

## 持久化与配置

默认数据库：~/.config/pony-code/api_limits.sqlite3。
Windows通常为C:/Users/Administrator/.config/pony-code/api_limits.sqlite3；Docker中为/home/coder/.config/pony-code/api_limits.sqlite3。
保存API身份摘要、请求时间、token预留/对账和冷却时间，不保存API密钥或提示词。
挂载整个 /home/coder/.config/pony-code 配置目录，可在容器重建后保留额度记录。
多容器要使用相同可共享SQLite文件路径；独立数据卷/主机各自的SQLite不能协调账号总配额。

可在 `.env` 或进程环境中配置；关闭本地限流时，以下额度参数不会生效：

```dotenv
PONY_API_RATE_LIMIT=on
PONY_API_RATE_LIMIT=on
PONY_API_RPM=10
PONY_API_TPM=300000
PONY_API_WEEKLY_TOKENS=1000000000
# 可选：同账号多个Pony实例应使用同一文件
# PONY_API_LIMIT_DB=D:/PonyData/api_limits.sqlite3
```

限流数据库与/cost的usage.sqlite3用途不同：前者包含尚未完成/结果未知的预留；后者保存API返回的用量和费用。
周统计从启用新机制时开始，无法知道账号之前或其他客户端的消耗；它不是服务商账户剩余额度查询。
UTF-8字节估算比实际token通常高，可能提前排队或拒绝较长上下文。未知模型的分词或隐藏计量规则仍需服务端429作为兜底。
清空数据库会失去历史额度保护；更换路径不会继承旧记录。

## 测试

```powershell
python -m pytest tests/test_api_rate_limit.py -q
python scripts/test_api_limits_live.py
```

离线测试用虚拟时间覆盖RPM/TPM窗口、滚动七天、实际usage对账、未知结果保守预留、竞争、跨进程、防绕过、429冷却与取消。
真实测试需要已配置API，只发出两次最多128输出token的小请求，不使用工具。
真实记录：benchmark_runs/api-rate-limit/1791817059/report.json。
两个线程同时请求，实际预约间隔6.1175秒，两次均成功；每次usage为16token，预留304token，证明实际usage对账与平滑发出同时生效。

