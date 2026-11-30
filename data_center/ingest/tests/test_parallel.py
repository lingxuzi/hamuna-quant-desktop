"""bounded_map: 顺序产出 + 并发窗口有界。

回归自一次 OOM: 一次性 ``ex.submit`` 全市场, 消费端按顺序取, 一只慢票后面的
已完成帧全部驻留 —— 日K 全市场 ≈2GB, 分钟更大。
"""

from __future__ import annotations

import threading
import time

import pytest

from ingest.parallel import bounded_map


def test_preserves_order_and_runs_all_items():
    got = list(bounded_map(lambda x: x * 2, range(20), workers=4, window=3))
    assert got == [x * 2 for x in range(20)]


def test_in_flight_never_exceeds_window():
    live = 0
    peak = 0
    lock = threading.Lock()

    def slow(x: int) -> int:
        nonlocal live, peak
        with lock:
            live += 1
            peak = max(peak, live)
        time.sleep(0.02)
        with lock:
            live -= 1
        return x

    list(bounded_map(slow, range(40), workers=8, window=4))
    assert peak <= 4, f"在飞任务超过窗口: {peak}"


def test_stops_early_when_consumer_breaks():
    """取数失败时消费端抛异常, 不应继续把剩下几千只排进队列。"""
    consumed = []

    def boom(x: int) -> int:
        if x == 5:
            raise RuntimeError("上游断了")
        return x

    with pytest.raises(RuntimeError):
        for v in bounded_map(boom, range(10_000), workers=4, window=4):
            consumed.append(v)

    assert consumed == [0, 1, 2, 3, 4], "异常前只该消费到卡住的那一项之前"
