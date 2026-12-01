"""按规范化工作区路径协调父轮与子代理的冲突读写。

父轮和多个后台子代理共享同一个工作区；模型对「不要同时改同一个文件」的承诺不可验证，
所以串行化必须由服务端完成：

- 每个**规范化后的绝对路径**一把可重入锁（同一线程嵌套获取不会自锁）；
- 读写都按目标路径加锁：同一目标上的读与写不会并发，不同目标仍可并行；
- 路径来自 ``Workspace.resolve``（拒绝越界/链接），不是模型给出的原始字符串；
- 等待超时后由调用方把任务交还父轮，而不是无限阻塞。

锁表只存在于当前 Web 进程，与服务重启后清空的子代理运行记录一致。
"""

from contextlib import contextmanager
from os.path import normcase
from threading import RLock
from typing import Iterator


class WorkspaceClaims:
    """In-process path claims; the parent turn and all subagents share one instance."""

    def __init__(self) -> None:
        self._lock = RLock()
        self._locks: dict[str, RLock] = {}

    @staticmethod
    def normalize(path) -> str:
        """Normalize a resolved workspace path into a stable claim key."""

        return normcase(str(path))

    @contextmanager
    def claim(self, path, *, timeout: float = 30.0) -> Iterator[None]:
        """Hold the claim for one normalized path, serializing conflicting access."""

        key = self.normalize(path)
        with self._lock:
            lock = self._locks.setdefault(key, RLock())
        acquired = lock.acquire(timeout=timeout)
        if not acquired:
            raise TimeoutError(f"workspace path is busy: {key}")
        try:
            yield
        finally:
            lock.release()

    def active_claims(self) -> int:
        """Number of tracked paths (diagnostics/tests only, no path disclosure)."""

        with self._lock:
            return len(self._locks)


__all__ = ["WorkspaceClaims"]
