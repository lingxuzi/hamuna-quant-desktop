"""完整性检查的「先完整查一次、之后只比指纹」。

设计: 第一次扫到某个分区时完整读一遍 parquet 验行, 并记下这个分区的指纹
(文件名+大小+mtime 的哈希, 只 stat 不读数据)。之后同一分区指纹没变 → 认定
完好, 不再重读; 指纹变了 (分区被原子替换/修好) → 重新完整查。

顺带修一个假通过: 中心的交易日历有时只回今天一天, 拿它筛候选日会把候选筛成
空 → 检查一个分区都不看就报「完整」。日历覆盖不足时改用本地分区证明开过市。
"""
from __future__ import annotations

from datetime import date, timedelta

import polars as pl
import pytest

from app.services import data_integrity as di

TODAY = date(2026, 8, 24)
FRIDAY = date(2026, 8, 21)
THURSDAY = date(2026, 8, 20)


def _write_day(root, table: str, day: date, symbols=("600001.SH",)) -> None:
    part = root / table / f"date={day.isoformat()}"
    part.mkdir(parents=True, exist_ok=True)
    n = len(symbols)
    pl.DataFrame({
        "symbol": list(symbols),
        "date": [day] * n,
        "open": [10.0] * n,
        "high": [10.1] * n,
        "low": [9.9] * n,
        "close": [10.0] * n,
        "volume": [100.0] * n,
        "amount": [1000.0] * n,
        "quote_ts": [None] * n,
    }).write_parquet(part / "part.parquet")


@pytest.fixture()
def dataset(tmp_path, monkeypatch):
    """两天日K (周四/周五) + 只回今天一天的坏日历。"""
    root = tmp_path / "data"
    for table in di._DAILY_TABLES:
        _write_day(root, table, THURSDAY)
        _write_day(root, table, FRIDAY)
    # 中心整年日历没 ingest 时只回今天一天 —— 用它筛候选日会把候选筛成空。
    monkeypatch.setattr(di, "_trading_calendar", lambda: {TODAY})
    return root


def test_partition_fingerprint_is_stable_and_changes_with_content(dataset):
    part = dataset / "kline_daily" / f"date={FRIDAY.isoformat()}"

    first = di.partition_fingerprint(part)
    assert first, "有文件的分区必须有指纹"
    assert di.partition_fingerprint(part) == first, "同一个分区指纹要稳定"

    f = part / "part.parquet"
    f.write_bytes(f.read_bytes() + b"\x00")
    assert di.partition_fingerprint(part) != first, "内容变了指纹必须变"


def test_empty_partition_has_no_fingerprint(dataset):
    empty = dataset / "kline_daily" / "date=2026-08-22"
    empty.mkdir(parents=True)
    assert di.partition_fingerprint(empty) == ""


def test_second_scan_reuses_fingerprint_instead_of_rereading(dataset, monkeypatch):
    """第一次完整检查并记指纹; 第二次只比指纹, 不再逐分区重读。"""
    calls: list[date] = []
    original = di.inspect_daily_partition

    def spy(data_dir, table, day, **kwargs):
        calls.append(day)
        return original(data_dir, table, day, **kwargs)

    monkeypatch.setattr(di, "inspect_daily_partition", spy)

    di.scan_recent_integrity(dataset, today=TODAY, lookback_days=7)
    first_round = len(calls)
    assert first_round > 0, "第一次必须真的检查分区"

    calls.clear()
    issues = di.scan_recent_integrity(dataset, today=TODAY, lookback_days=7)
    assert calls == [], "指纹没变就不该再读分区"
    assert not issues


def test_changed_partition_is_rechecked(dataset, monkeypatch):
    """分区被替换 (指纹变) → 重新完整检查这个分区。"""
    calls: list[date] = []
    original = di.inspect_daily_partition

    def spy(data_dir, table, day, **kwargs):
        calls.append(day)
        return original(data_dir, table, day, **kwargs)

    monkeypatch.setattr(di, "inspect_daily_partition", spy)
    di.scan_recent_integrity(dataset, today=TODAY, lookback_days=7)
    baseline = len(calls)

    calls.clear()
    part = dataset / "kline_daily" / f"date={FRIDAY.isoformat()}" / "part.parquet"
    part.write_bytes(part.read_bytes() + b"\x00")

    di.scan_recent_integrity(dataset, today=TODAY, lookback_days=7)
    assert calls, "指纹变了必须重新检查"


def test_calendar_too_small_still_checks_partitions(dataset, monkeypatch):
    """日历只回一天时不能什么都不查 —— 用本地分区证明开过市。"""
    calls: list[date] = []
    original = di.inspect_daily_partition

    def spy(data_dir, table, day, **kwargs):
        calls.append(day)
        return original(data_dir, table, day, **kwargs)

    monkeypatch.setattr(di, "inspect_daily_partition", spy)
    di.scan_recent_integrity(dataset, today=TODAY, lookback_days=7)

    assert calls, "日历不够用时要退回本地分区, 不能查都不查就报完整"
    assert FRIDAY in calls and THURSDAY in calls


def test_fingerprint_cache_is_pruned_to_scanned_window(dataset):
    di.scan_recent_integrity(dataset, today=TODAY, lookback_days=7)
    cache = di.load_fingerprints(dataset)
    assert cache, "检查过就要留下指纹"
    assert all("/" in key for key in cache)
    # 窗口外的分区不留指纹 (缓存不能无限长)
    di.scan_recent_integrity(dataset, today=TODAY, lookback_days=2)
    pruned = di.load_fingerprints(dataset)
    assert len(pruned) <= len(cache)
