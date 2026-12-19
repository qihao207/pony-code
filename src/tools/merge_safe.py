# 容错合并：冲突时标记，不丢数据
"""Fault-tolerant merge: keep both sides on conflict, never silently drop.

当两个子 agent 并发修改同一文件的相同区域时：
    1. 我们是「进程内互斥」的，所以不会同时 读-改-写。
    2. 但如果 A 先写完、B 随后基于过期内容写，B 会覆盖 A。
       这是「丢失更新」问题，merge 就是为了兜住这一点。

策略（B 写之前发现 base 已经变了）：
    - 合并所有非冲突改动
    - 冲突区域用显式标记保留双方内容，绝不静默覆盖
"""

import json

# 冲突标记（3-way diff 简化版）
_CONFLICT_BEG = "<<<<<<< ours"
_CONFLICT_MID = "======="
_CONFLICT_END = ">>>>>>> theirs"


def merge_json(base: dict, patch: dict) -> dict:
    """字段级合并：patch 覆盖 base（显式 last-writer-wins）。

    用于 JSON 结构文件（如 MEMORY.json）。不递归合并列表（列表整体覆盖），
    匹配大多数元数据文件的需求。
    """
    out = dict(base)
    for key, value in patch.items():
        if (
            key in out
            and isinstance(out[key], dict)
            and isinstance(value, dict)
        ):
            out[key] = merge_json(out[key], value)
        else:
            out[key] = value
    return out


def merge_patch(base_text: str, patch_text: str, ours_label: str = "base", theirs_label: str = "patch") -> str:
    """行级并：把 patch_text 的改动合并到 base_text 上。

    对不存在于 base 的补丁行直接加入；对双方都改动的同一行
    用冲突标记包起来，交给上层（用户）解决。
    """
    base_lines = base_text.splitlines()
    patch_lines = patch_text.splitlines()

    # 简单但实用的策略：逐行合并，遇到“同一索引不同内容”即冲突
    out: list[str] = []
    used: set[int] = set()

    for i, pline in enumerate(patch_lines):
        if i < len(base_lines):
            bline = base_lines[i]
            if pline == bline:
                out.append(pline)
                used.add(i)
            else:
                # 冲突：保留双方
                out.append(f"{_CONFLICT_BEG} [{ours_label}]\n{bline}")
                out.append(f"{_CONFLICT_MID} [{theirs_label}]\n{pline}")
                out.append(_CONFLICT_END)
                used.add(i)
        else:
            out.append(pline)

    # 补上 base 中没有被 patch 触及的行
    for i, bline in enumerate(base_lines):
        if i not in used:
            out.append(bline)

    return "\n".join(out)


__all__ = ["merge_json", "merge_patch"]
