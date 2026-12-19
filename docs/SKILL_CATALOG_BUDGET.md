# Skill 描述预算与推荐排序

主 Agent 的系统提示词使用统一目录构建器 `src/features/skill_catalog.py`。

## 窗口与预算

`PONY_CONTEXT_WINDOW` 可指定实际模型上下文窗口，例如 `512000`。
未指定时复用项目原有的模型名称窗口映射。历史压缩与 Skill 目录使用同一窗口来源；
Skill 描述预算为完整窗口的 `floor(window / 100)`，不是输出上限的 1%。
配置错误会明确报错，不会静默采用错误预算。

当前无需额外依赖，使用 UTF-8 字节数作为保守 Token 估计（Trace 中
`counter=utf8_bytes_conservative`）。对基于字节的 tokenizer，这是偏保守的预算，
不是服务商的精确 Token 计费结果。自定义 tokenizer 需要另行校准。

只计算目录描述；名称、标记、目录格式、已加载正文和参考资料不包含在这 1% 内。
仅名称目录可能超过 1%；当前不删技能名称。正文仍保持现有完整加载方式。

## 降级

1. 所有描述合计未超预算时完整展示。
2. 超预算后，按各描述原长度比例分配额度，向下取整。
3. 本地截取文本，尽可能在附近的句子或单词边界结束，省略号也计入额度。
   不调用模型，不修改磁盘中的 Skill 描述。
4. 分配额度低于 `min(原长度, 20)` 时，或最终检查不能满足预算时，所有描述删除，
   只保留名称和已加载标记。这是摘要长度降级，不保证截断后语义完整；需要完整规则时
   仍应读取 Skill 正文，描述不能作为安全授权。

目录只放在系统提示词；Skill 工具的 schema 描述不再重复列出技能目录。
意图识别请求仍沿用独立的元数据目录（每条最多 500 字符）；本预算面向主 Agent，
不表示意图识别请求和所有已加载正文也已获得总预算限制。

## 推荐与持久化

意图识别返回的 0–3 个名称按顺序保存到 `TaskState.recommended_skills`。
每轮构建主 Agent 目录时，将仍存在且允许模型调用的推荐项稳定置顶；其他项保持注册顺序。
不修改全局注册表，多任务互不影响。SQLite 旧记录缺少该字段时默认空列表。
已成功加载的项根据 `skill_guidance` 标记 `[已加载]`，模型应直接使用，避免再次调用。
恢复任务沿用已保存的推荐顺序，不以新一轮路由重写旧计划。

Trace 的 `skill_catalog` 事件记录降级模式、预算、原描述长度、最终描述长度和名称顺序。

## 验证

```powershell
python -m pytest tests/test_skill_catalog_budget.py tests/test_intent_skills.py tests/test_skill_dedup.py tests/test_task_routing.py tests/test_task_history_compaction.py -q
python -m pytest tests test_fix_verify.py -q
```

覆盖边界、按比例缩短、中英文和 Emoji、低预算名称降级、推荐稳定排序、禁止自动调用项、
任务并发隔离、SQLite 重开与旧记录兼容、规划提交到主执行的衔接、重复目录移除和窗口配置。
