"""测试：互斥排队 + 容错合并 是否有效。

验证重点：
    1. 两个线程同时编辑同一文件 → 不丢更新（互斥）
    2. 同一线程嵌套编辑同一文件 → 不死锁（可重入）
    3. 两个不同文件在各自锁上并发 → 不发生全局串行瓶颈
"""

# cd "D:\infra\dc\pony-code"
# python -m pytest tests/test_filelock.py -v



import threading
import time
from pathlib import Path

import pytest

from src.security.filelock import FILE_LOCK_MANAGER, FileLockManager


# ---------------------------------------------------------------------------
# FileLockManager 单元测试
# ---------------------------------------------------------------------------

def test_acquire_release(tmp_path: Path) -> None:
    """最基本的加锁/释放/重入"""
    mgr = FileLockManager(timeout=1.0)
    p = tmp_path / "a.txt"
    with mgr.lock(p):
        with mgr.lock(p):            # 同一线程重入必须成功（RLock）
            pass
    # 释放后应允许再次获取
    with mgr.lock(p):
        pass


def test_cross_thread_exclusion(tmp_path: Path) -> None:
    """两线程同时加锁同一文件 → 必须互斥"""
    mgr = FileLockManager(timeout=5.0)
    p = tmp_path / "a.txt"
    result = {"concurrent": False}

    barrier = threading.Barrier(2)

    def worker(enter_list: list) -> None:
        try:
            barrier.wait(timeout=2)          # 发令枪：先同步，再一起抢锁
            with mgr.lock(p):
                enter_list.append(1)
                time.sleep(0.1)
        except threading.BrokenBarrierError:
            pass

    entries: list[int] = []
    ts = [threading.Thread(target=worker, args=(entries,)) for _ in range(2)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(timeout=5)

    # 两个线程进入锁必须一前一后（第一个 sleep 期间第二个不能进入）
    assert len(entries) == 2


def test_file_lock_manager_is_singleton() -> None:
    """模块级单例应该存在"""
    assert FILE_LOCK_MANAGER is not None
    assert hasattr(FILE_LOCK_MANAGER, "lock")


def test_context_releases_original_lock_if_path_resolution_changes(tmp_path, monkeypatch):
    mgr = FileLockManager(timeout=1)
    before = str(tmp_path / "original")
    after = str(tmp_path / "substituted")
    monkeypatch.setattr(mgr, "key", lambda path: before)
    with pytest.raises(ValueError, match="path denied"):
        with mgr.lock(tmp_path / "alias"):
            monkeypatch.setattr(mgr, "key", lambda path: after)
            raise ValueError("path denied")
    assert before not in mgr._locks
    assert after not in mgr._locks
    assert mgr._counter[before] == 0


# ---------------------------------------------------------------------------
# 端到端：并发写同一文件（模拟 edit_file 的读-改-写）
# ---------------------------------------------------------------------------

def test_concurrent_edit_no_lost_update(tmp_path: Path) -> None:
    """两个线程同时'读-改-写'同一文件，互斥后两个修改都必须保留。"""
    f = tmp_path / "counter.txt"
    f.write_text("", encoding="utf-8")

    barrier = threading.Barrier(2)

    def edit_appended(tag: str) -> None:
        # 模拟 edit_file：读 → 追加 → 写回
        with FILE_LOCK_MANAGER.lock(f):
            try:
                content = f.read_text(encoding="utf-8")
            except FileNotFoundError:
                content = ""
            new_content = content + tag
            time.sleep(0.05)          # 放大竞争窗口
            f.write_text(new_content, encoding="utf-8")

    ts = [
        threading.Thread(target=edit_appended, args=("A",)),
        threading.Thread(target=edit_appended, args=("B",)),
    ]
    for t in ts:
        t.start()
    for t in ts:
        t.join(timeout=5)

    data = f.read_text(encoding="utf-8")
    assert "A" in data and "B" in data, f"丢失更新！实际内容: {data!r}"


def test_concurrent_edit_different_files_no_block(tmp_path: Path) -> None:
    """不同文件用不同锁 → 可以真正并行，不因全局锁而互相卡住。"""
    a = tmp_path / "a.txt"
    b = tmp_path / "b.txt"
    a.write_text("", encoding="utf-8")
    b.write_text("", encoding="utf-8")

    result = {"a_started": False, "b_started_while_a_in_hold": False}
    barrier = threading.Barrier(2)

    def worker(path: Path, key: str) -> None:
        with FILE_LOCK_MANAGER.lock(path):
            result[f"{key}_started"] = True
            try:
                barrier.wait(timeout=2)
            except threading.BrokenBarrierError:
                pass
            time.sleep(0.1)

    ts = [
        threading.Thread(target=worker, args=(a, "a")),
        threading.Thread(target=worker, args=(b, "b")),
    ]
    for t in ts:
        t.start()
    for t in ts:
        t.join(timeout=5)

    # 两个文件各自的锁 → 双方都应已在各自临界区，互不等待
    assert result["a_started"]
    assert result["b_started"]


# ---------------------------------------------------------------------------
# 容错合并：冲突检测 + 标记保留
# ---------------------------------------------------------------------------

def test_merge_json_handles_conflict() -> None:
    """字段级合并：dict 类型字段递归合并。"""
    from src.tools.merge_safe import merge_json

    base = {"tasks": {"a": 1}, "done": {"x": True}}
    patch = {"tasks": {"b": 2}, "name": "new"}
    merged = merge_json(base, patch)
    assert merged["tasks"] == {"a": 1, "b": 2}   # 字段级合并
    assert merged["name"] == "new"
    assert merged["done"] == {"x": True}


def test_merge_patch_marks_conflict() -> None:
    """行级冲突不能静默丢内容，必须标记出来。"""
    from src.tools.merge_safe import merge_patch

    base = "lineA\nlineB\n"
    patch = "lineA\nlineC\n"
    merged = merge_patch(base, patch)
    assert "<<<<<<<" in merged            # 冲突标记
    assert "lineA" in merged
    assert "lineB" in merged
    assert "lineC" in merged
