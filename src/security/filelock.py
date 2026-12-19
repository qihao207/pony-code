# 文件写互斥：按文件路径分桶的进程内锁 + 可重入
"""File write mutual exclusion: per-path, in-process, reentrant lock.

为什么需要：
    主 agent 可能同时派出多个子 agent，子 agent 又持有自己的 Engine 线程。
    "两个子 agent 同时编辑同一文件" 这时就会发生读-改-写竞争。

这层锁保证：
    1. 同一文件的 读-改-写 三段操作，一次只有一个人在做（互斥）。
    2. 用 RLock，支持的树形递归工具调用（如 agent 里再嵌套 agent）。
    3. 可配置超时，锁被长期占用时不至于无限等待。

边界：
    - 只在进程内互斥。跨进程（两个 `python main.py` 同时跑）不保证。
    - 本实现锁的是「项目进程」而非文件系统，因此不需要文件系统级权限
      （Windows 上没有 os.O_EXCL 的坑，也不依赖 msvcrt/flock）。
"""

import threading
import time
from collections import defaultdict
from pathlib import Path
from typing import DefaultDict


class FileLockManager:
    """全局唯一的按文件锁管理器（进程内）。"""

    def __init__(self, timeout: float = 30.0) -> None:
        self._timeout = timeout
        # key: 规范化绝对路径字符串; value: 一把 RLock（可重入、支持递归）
        self._locks: DefaultDict[str, threading.RLock] = defaultdict(threading.RLock)
        self._root_lock = threading.Lock()   # 保护 _locks / _counter 字典本身
        self._counter: DefaultDict[str, int] = defaultdict(int)

    def key(self, path: "Path | str") -> str:
        """把路径规范为绝对路径，Windows 下也把大小写统一再当 key。"""
        p = Path(path).expanduser().resolve()
        try:
            return str(p).lower() if hasattr(p, "drive") and str(p)[1:2] == ":" else str(p)
        except Exception:
            return str(p)

    def acquire(self, path: "Path | str", timeout: "float | None" = None) -> str:
        """获取路径锁并返回本次实际使用的 key；超时抛 TimeoutError。"""
        k = self.key(path)
        with self._root_lock:
            self._locks[k]   # 初始化
            self._counter[k] += 1
        wait = self._timeout if timeout is None else timeout
        deadline = time.monotonic() + wait
        while True:
            if self._locks[k].acquire(timeout=max(0.05, deadline - time.monotonic())):
                return k
            if time.monotonic() >= deadline:
                # 等一下，避免反复成功尝试后把锁留给未处理的误配
                raise TimeoutError(f"等待文件锁超时: {k}")

    def release(self, path: "Path | str") -> None:
        """释放锁。引用计数归零时删除字典条目防止内存泄漏。"""
        k = self.key(path)
        self._release_key(k)

    def _release_key(self, k: str) -> None:
        # Context-managed IO must release the exact lock acquired, even if a
        # directory is substituted and resolving the path now gives a new key.
        self._locks[k].release()
        with self._root_lock:
            self._counter[k] -= 1
            if self._counter[k] <= 0:
                self._locks.pop(k, None)

    def lock(self, path: "Path | str"):
        """返回一个可重入的上下文管理器。"""
        return _FileLockCtx(self, path)


class _FileLockCtx:
    def __init__(self, mgr: FileLockManager, path: "Path | str") -> None:
        self._mgr = mgr
        self._path = path

    def __enter__(self):
        self._key = self._mgr.acquire(self._path)
        return self

    def __exit__(self, exc_type, exc, tb):
        self._mgr._release_key(self._key)
        return False


# 进程内单例：所有 Engine（主、子）共享同一把锁，实现全局互斥
FILE_LOCK_MANAGER = FileLockManager(timeout=30.0)
