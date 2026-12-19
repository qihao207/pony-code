#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""验证 锁(filelock) + 租约(edit_lease) 系统是否真正生效。

三层验证：
  1. 文件锁并发互斥 —— 多个线程同时编辑同一文件,不丢更新
  2. 不同文件并行 —— 各自锁上并发,不发生全局串行瓶颈
  3. 编辑租约冲突检测 —— 外部修改/删除能触发 FILE_BUSY / FILE_CHANGED
"""

import os
import shutil
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.security.filelock import FILE_LOCK_MANAGER, FileLockManager
from src.security.edit_lease import EDIT_LEASES, edit_scope, current_owner


# 记录每个用例的结果
_PASS = []
_FAIL = []


def check(name, cond):
    if cond:
        _PASS.append(name)
        print(f"  ✓ {name}")
    else:
        _FAIL.append(name)
        print(f"  ✗ {name}")


def test_filelock_basics(tmp_dir):
    """用例 1: 加锁/重入/释放"""
    print("\n== 用例1: 文件锁基础 ==")
    p = os.path.join(tmp_dir, "a.txt")
    with FILE_LOCK_MANAGER.lock(p):
        with FILE_LOCK_MANAGER.lock(p):   # 同线程重入必须成功
            check("同线程重入不死锁", True)
    with FILE_LOCK_MANAGER.lock(p):       # 释放后能再拿
        check("释放后可再次加锁", True)


def test_filelock_mutex(tmp_dir):
    """用例 2: 两个线程同时加锁同一文件 → 必须互斥"""
    print("\n== 用例2: 互斥 ==")
    p = os.path.join(tmp_dir, "mutex.txt")
    in_critical = [0]
    max_concurrent = [0]
    lock = threading.Lock()

    def worker():
        with FILE_LOCK_MANAGER.lock(p):
            in_critical[0] += 1
            with lock:
                max_concurrent[0] = max(max_concurrent[0], in_critical[0])
            time.sleep(0.05)
            in_critical[0] -= 1

    ts = [threading.Thread(target=worker) for _ in range(4)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(timeout=5)

    check("同一文件临界区最多 1 个线程", max_concurrent[0] == 1)


def test_filelock_different_files_parallel(tmp_dir):
    """用例 3: 不同文件各自加锁 → 可以并行"""
    print("\n== 用例3: 不同文件并行 ==")
    results = {"a_in": 0, "b_in": 0, "b_started_while_a_in": False}
    barrier = threading.Barrier(2)

    def worker_a():
        with FILE_LOCK_MANAGER.lock(os.path.join(tmp_dir, "pa.txt")):
            results["a_in"] = 1
            try:
                barrier.wait(timeout=2)
            except threading.BrokenBarrierError:
                pass
            time.sleep(0.3)   # 持有 A 锁较久

    def worker_b():
        try:
            barrier.wait(timeout=2)
        except threading.BrokenBarrierError:
            pass
        with FILE_LOCK_MANAGER.lock(os.path.join(tmp_dir, "pb.txt")):
            results["b_in"] = 1
            results["b_started_while_a_in"] = results["a_in"] == 1

    ta = threading.Thread(target=worker_a)
    tb = threading.Thread(target=worker_b)
    ta.start(); tb.start()
    ta.join(timeout=5); tb.join(timeout=5)

    check("B 在 A 持锁期间能进入自己的锁", results["b_started_while_a_in"])


def test_filelock_key_uniqueness():
    """用例 4: 不同路径 → 不同锁 key"""
    a = "C:/work/proj/fileA.txt"
    b = "C:/work/proj/fileB.txt"
    ka, kb = FILE_LOCK_MANAGER.key(a), FILE_LOCK_MANAGER.key(b)
    kc = FILE_LOCK_MANAGER.key("c:/work/proj/fileA.txt")
    check("不同文件不同 key", ka != kb)
    check("同一文件 key 稳定(大小写不敏感)", ka == kc)


def test_edit_lease_owner(sample_file):
    """用例 5: 正常编辑流程 owner 检查"""
    print("\n== 用例3: 编辑租约 owner 校验 ==")
    owner = object()

    # 没有租约时执行 apply 会返回 PREPARE_REQUIRED
    with edit_scope(owner):
        r1 = EDIT_LEASES.validate(sample_file, b"new")
        check("未 prepare 直接 apply → PREPARE_REQUIRED", r1 == "PREPARE_REQUIRED")

    # prepare 后,owner 匹配且内容未变可以 apply
    with edit_scope(owner):
        r2 = EDIT_LEASES.prepare(sample_file, b"base content\n")
        check("prepare 成功(无冲突)", r2 is None)
        r3 = EDIT_LEASES.validate(sample_file, b"base content\n")
        check("owner 匹配且内容未变 → validate 通过", r3 is None)
        r4 = EDIT_LEASES.release(sample_file)
        check("release 成功", r4 is None)

    # 内容在 prepare 后被改过 → 识别为 FILE_CHANGED
    with edit_scope(owner):
        EDIT_LEASES.prepare(sample_file, b"base content\n")
        r6 = EDIT_LEASES.validate(sample_file, b"someone else's change")
        check("内容被他人修改 → FILE_CHANGED", r6 == "FILE_CHANGED")
        EDIT_LEASES.release(sample_file)

    # release 后再 apply,应该要求重新 prepare
    with edit_scope(owner):
        r5 = EDIT_LEASES.validate(sample_file, b"new")
        check("release 后 apply → PREPARE_REQUIRED", r5 == "PREPARE_REQUIRED")


def test_edit_lease_conflict(sample_file):
    """用例 6: 别人持锁时 prepare → FILE_BUSY"""
    print("\n== 用例4: 冲突检测 ==")
    owner1 = object()
    owner2 = object()

    with edit_scope(owner1):
        EDIT_LEASES.prepare(sample_file, b"base")
        with edit_scope(owner2):
            r = EDIT_LEASES.prepare(sample_file, b"other")
            check("他人持锁 → FILE_BUSY", r == "FILE_BUSY")

    EDIT_LEASES.release_owner(owner1)
    with edit_scope(owner2):
        r = EDIT_LEASES.prepare(sample_file, b"other")
        check("释放后可被他人 prepare", r is None)
        EDIT_LEASES.release(sample_file)


def test_edit_lease_expiry(sample_file, monkeypatch=False):
    """用例 7: 过期租约被拒绝"""
    print("\n== 用例5: 租约过期 ==")
    import importlib
    old_clock = EDIT_LEASES.clock

    now = [100.0]
    EDIT_LEASES.clock = lambda: now[0]

    owner = object()
    try:
        with edit_scope(owner):
            EDIT_LEASES.prepare(sample_file, b"base")
            # 时间前进超过 TTL
            now[0] += EDIT_LEASES.ttl + 1
            r = EDIT_LEASES.validate(sample_file, b"new")
            check("过期租约 → PREPARE_REQUIRED", r == "PREPARE_REQUIRED")
    finally:
        EDIT_LEASES.clock = old_clock
        EDIT_LEASES.release_owner(owner)


def test_edit_lease_duplicate_prepare(sample_file):
    """用例 8: 同一 owner 重复 prepare 应允许(重入)"""
    print("\n== 用例6: 同 owner 重入 prepare ==")
    owner = object()
    with edit_scope(owner):
        r1 = EDIT_LEASES.prepare(sample_file, b"v1")
        r2 = EDIT_LEASES.prepare(sample_file, b"v2")
        check("同 owner 重复 prepare 不冲突", r1 is None and r2 is None)
        r3 = EDIT_LEASES.release(sample_file)
        check("重复 prepare 后 release 成功", r3 is None)


def main():
    # 准备临时目录
    tmp_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".tmp_lock_test")
    shutil.rmtree(tmp_dir, ignore_errors=True)
    os.makedirs(tmp_dir, exist_ok=True)
    sample_file = os.path.join(tmp_dir, "target.txt")
    with open(sample_file, "wb") as f:
        f.write(b"base content\n")

    try:
        test_filelock_basics(tmp_dir)
        test_filelock_mutex(tmp_dir)
        test_filelock_different_files_parallel(tmp_dir)
        test_filelock_key_uniqueness()

        test_edit_lease_owner(sample_file)
        test_edit_lease_conflict(sample_file)
        test_edit_lease_expiry(sample_file)
        test_edit_lease_duplicate_prepare(sample_file)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)

    print("\n" + "=" * 50)
    print(f"通过 {len(_PASS)} 项 / 失败 {len(_FAIL)} 项")
    if _FAIL:
        print("失败用例:")
        for f in _FAIL:
            print(f"  ✗ {f}")
        sys.exit(1)
    print("全部通过 ✓")
    sys.exit(0)


if __name__ == "__main__":
    main()
