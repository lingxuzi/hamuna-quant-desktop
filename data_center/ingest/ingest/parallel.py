"""有界并发的顺序取数。

★ 为什么不写 ``futs = [ex.submit(f, s) for s in symbols]``:

    那样会把全市场一次性塞进队列。消费端按提交顺序取结果, 只要某只票卡住
    (上游慢 / 重试), 后面已经跑完的帧全部驻留内存 —— 日K 6000 根/帧 ≈ 0.4MB,
    整池 5600 只就是 2GB; 分钟帧更大。窗口化之后驻留上限 = window × 单帧。

    窗口还顺带让进度条真实反映「已经取到第几只」, 而不是「排到了第几只」。
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from typing import TypeVar

T = TypeVar("T")
R = TypeVar("R")

_SENTINEL = object()


def bounded_map(
    fn: Callable[[T], R],
    items: Iterable[T],
    *,
    workers: int,
    window: int | None = None,
) -> Iterator[R]:
    """按输入顺序产出 ``fn(item)``, 同时在飞的任务不超过 ``window`` 个。"""
    window = max(1, window or workers * 4)
    it = iter(items)
    pending: deque = deque()
    with ThreadPoolExecutor(max_workers=workers) as ex:
        for item in it:
            pending.append(ex.submit(fn, item))
            if len(pending) >= window:
                break
        while pending:
            yield pending.popleft().result()
            nxt = next(it, _SENTINEL)
            if nxt is not _SENTINEL:
                pending.append(ex.submit(fn, nxt))
