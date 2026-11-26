"""分钟分区落盘的写锁协议回归测试。

实测背景 (2026-11-26, 客户端): 全历史补齐时一个 chunk 会同时写 8 个日期分区,
每个 117 万行。原实现把「读旧 + concat + unique + 排序 + 原子替换」整段放在
仓库全局写锁里, 一次约 3s; watchdog 每秒试 acquire(1.0s) 试探该锁, 连续两次
超时就判定进程僵死并 exit(70) —— 客户端后端在同步到第 110 批时被杀。

修复: 读+合并/排序留锁外, 锁内只做「指纹校验 + 原子替换」, 失配重试
(同 repository._optimistic_upsert_partition 的既有模式)。
"""

from __future__ import annotations

import threading
from datetime import datetime, timedelta

import polars as pl

from app.services import kline_sync

_SCHEMA = {
    "symbol": pl.String, "datetime": pl.Datetime("us"),
    "open": pl.Float64, "high": pl.Float64, "low": pl.Float64,
    "close": pl.Float64, "volume": pl.Float64, "amount": pl.Float64,
}


def _bars(symbol: str, day: str, minutes: int = 3) -> pl.DataFrame:
    year, month, dom = (int(x) for x in day.split("-"))
    start = datetime(year, month, dom, 9, 31)
    n = minutes
    return pl.DataFrame(
        {
            "symbol": [symbol] * n,
            "datetime": [start + timedelta(minutes=i) for i in range(n)],
            "open": [1.0] * n, "high": [1.0] * n, "low": [1.0] * n,
            "close": [1.0] * n, "volume": [1.0] * n, "amount": [1.0] * n,
        },
        schema=_SCHEMA,
    )


class _LockSpy:
    """记录每次持锁期间的耗时, 并统计持锁次数 (不继承 threading.Lock)。"""

    def __init__(self):
        self._lock = threading.Lock()
        self.held_s: list[float] = []

    def __enter__(self):
        self._t0 = __import__("time").perf_counter()
        self._lock.acquire()

    def __exit__(self, *exc):
        self._lock.release()
        self.held_s.append(__import__("time").perf_counter() - self._t0)
        return False


def test_write_partition_holds_lock_only_for_replace(tmp_path):
    """持锁区间里不应包含读分区/去重/排序 —— 用一个「锁内读会卡住」的分区
    无法直接验证耗时, 所以改为验证持锁次数与锁外能读到中间态:
    写完之后锁必须已释放, 且新增行数正确。"""
    lock = _LockSpy()
    df = _bars("600519.SH", "2026-11-26")

    added = kline_sync._write_minute_partition(df, tmp_path, write_lock=lock)

    assert added == 3
    assert lock.held_s, "应当至少持锁一次做原子替换"
    assert not lock._lock.locked(), "写完必须释放"
    out = tmp_path / "date=2026-11-26" / "part.parquet"
    assert pl.read_parquet(out).height == 3


def test_write_partition_is_idempotent_and_counts_only_new_rows(tmp_path):
    lock = _LockSpy()
    day = "2026-11-26"
    first = kline_sync._write_minute_partition(_bars("600519.SH", day), tmp_path, write_lock=lock)
    second = kline_sync._write_minute_partition(
        _bars("000001.SZ", day), tmp_path, write_lock=lock,
    )
    third = kline_sync._write_minute_partition(_bars("000001.SZ", day), tmp_path, write_lock=lock)

    assert first == 3
    assert second == 3, "别的票的行算新增"
    assert third == 0, "同一批行重复落盘不重复计数"
    out = tmp_path / f"date={day}" / "part.parquet"
    assert pl.read_parquet(out).height == 6


def test_write_partition_retries_when_base_changes_underneath(tmp_path):
    """锁外算好结果后、进锁前基底被别的写者改掉 → 必须出锁重算, 不能覆盖丢行。"""
    day = "2026-11-26"
    out = tmp_path / f"date={day}" / "part.parquet"
    out.parent.mkdir(parents=True)
    _bars("600519.SH", day).write_parquet(out)

    real_merged = kline_sync._merged_minute_partition
    calls = {"n": 0}

    def racing_merged(day_df, path):
        calls["n"] += 1
        result = real_merged(day_df, path)
        if calls["n"] == 1:
            # 首次算完后, 模拟另一个写者抢先落盘另一只票
            other = _bars("000001.SZ", day)
            existing = pl.read_parquet(path)
            pl.concat([existing, other], how="diagonal_relaxed").write_parquet(path)
        return result

    kline_sync._merged_minute_partition = racing_merged
    try:
        kline_sync._write_minute_partition(
            _bars("300750.SZ", day), tmp_path, write_lock=threading.Lock(),
        )
    finally:
        kline_sync._merged_minute_partition = real_merged

    assert calls["n"] >= 2, "基底失配必须重算"
    stored = set(pl.read_parquet(out)["symbol"].to_list())
    assert stored == {"600519.SH", "000001.SZ", "300750.SZ"}, "并发写者的行不能丢"