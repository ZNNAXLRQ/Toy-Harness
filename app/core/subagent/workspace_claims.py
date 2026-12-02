"""按规范化工作区路径协调父轮与子代理的冲突读写。

父轮和多个后台子代理共享同一个工作区；模型对「不要同时改同一个文件」的承诺不可验证，
所以串行化必须由服务端完成：

- 每个**规范化后的绝对路径**一条声明；同一线程对同一路径的重入不会自锁；
- **递归目录读取**（``list_files``）声明整棵子树：子树内任何路径的读写都不能与该读取
  并发，反之亦然；按路径组件比较，``a/b`` 与 ``a/bc`` 不算重叠；
- 不相交的目标仍可并行；
- 路径来自 ``Workspace.resolve``（拒绝越界/链接），不是模型给出的原始字符串；
- 等待超时后由调用方把任务交还父轮，而不是无限阻塞。

锁表只存在于当前 Web 进程，与服务重启后清空的子代理运行记录一致。
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from os.path import normcase
from pathlib import PurePath
from threading import Condition, RLock, get_ident
from time import monotonic
from typing import Iterator


@dataclass
class _Held:
    """One active claim; ``subtree`` marks a recursive directory read."""

    key: str
    parts: tuple[str, ...]
    subtree: bool
    owner: int
    depth: int = 1


def _within(child: tuple[str, ...], parent: tuple[str, ...]) -> bool:
    """True when ``child`` is ``parent`` or one of its descendants (by component)."""

    return len(child) >= len(parent) and child[: len(parent)] == parent


class WorkspaceClaims:
    """In-process path claims; the parent turn and all subagents share one instance."""

    def __init__(self) -> None:
        self._condition = Condition(RLock())
        self._held: list[_Held] = []

    @staticmethod
    def normalize(path) -> str:
        """Normalize a resolved workspace path into a stable claim key."""

        return normcase(str(path))

    @staticmethod
    def _parts(key: str) -> tuple[str, ...]:
        return tuple(normcase(part) for part in PurePath(key).parts)

    @classmethod
    def _overlaps(cls, held: _Held, key: str, parts: tuple[str, ...], subtree: bool) -> bool:
        """Conflict rule: same path, or a recursive read covering the other path."""

        if held.key == key:
            return True
        if held.subtree and _within(parts, held.parts):
            return True
        return subtree and _within(held.parts, parts)

    def _acquire(self, key: str, parts: tuple[str, ...], subtree: bool,
                 owner: int, deadline: float) -> _Held:
        while True:
            blockers = [held for held in self._held
                        if held.owner != owner and self._overlaps(held, key, parts, subtree)]
            if not blockers:
                entry = _Held(key=key, parts=parts, subtree=subtree, owner=owner)
                self._held.append(entry)
                return entry
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise TimeoutError(f"workspace path is busy: {key}")
            # Wake up periodically: another thread may release a covering claim.
            self._condition.wait(min(remaining, 0.05))

    @contextmanager
    def claim(self, path, *, subtree: bool = False, timeout: float = 30.0) -> Iterator[None]:
        """Hold the claim for one normalized path, serializing conflicting access.

        ``subtree`` declares the whole directory subtree (a recursive
        ``list_files``); plain reads/writes declare only their own path.
        """

        key = self.normalize(path)
        parts = self._parts(key)
        owner = get_ident()
        deadline = monotonic() + max(0.0, float(timeout))
        with self._condition:
            entry = next((held for held in self._held
                          if held.owner == owner and held.key == key), None)
            if entry is not None:
                # Same thread re-entering the same path (e.g. ScopedTools then
                # the parent tool view): count the nesting, never self-block.
                entry.depth += 1
                entry.subtree = entry.subtree or subtree
                added = False
            else:
                entry = self._acquire(key, parts, subtree, owner, deadline)
                added = True
        try:
            yield
        finally:
            with self._condition:
                entry.depth -= 1
                if added and entry.depth <= 0:
                    self._held = [held for held in self._held if held is not entry]
                    self._condition.notify_all()

    def active_claims(self) -> int:
        """Number of tracked paths (diagnostics/tests only, no path disclosure)."""

        with self._condition:
            return len({held.key for held in self._held})


__all__ = ["WorkspaceClaims"]
