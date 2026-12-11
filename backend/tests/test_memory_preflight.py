"""矩阵回测内存预检 (issue: 10 年全市场回测把机器撑爆)。"""
from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import pytest

from app.backtest.memory_preflight import (
    count_trading_days,
    estimate_matrix_bytes,
    matrix_body_bytes,
    require_matrix_memory_headroom,
    system_memory_floor_bytes,
)

GIB = 1024**3
FLOOR = 512 * 1024**2


@pytest.fixture()
def parquet_root(tmp_path: Path) -> Path:
    root = tmp_path / "kline_daily_enriched"
    for day in ("2024-01-02", "2024-01-03", "2024-01-04", "2024-01-05"):
        part = root / f"date={day}"
        part.mkdir(parents=True)
        (part / "data.parquet").write_bytes(b"")
    (root / "not-a-date").mkdir()
    return root


@pytest.fixture()
def long_parquet_root(tmp_path: Path) -> Path:
    """1500 个交易日 —— 乘上全市场标的数就是 GB 级。"""
    root = tmp_path / "kline_daily_enriched"
    for i in range(1500):
        day = date(2020, 1, 1) + timedelta(days=i)
        (root / f"date={day.isoformat()}").mkdir(parents=True, exist_ok=True)
    return root


def test_count_trading_days_only_counts_window(parquet_root: Path) -> None:
    assert count_trading_days(parquet_root, date(2024, 1, 1), date(2024, 1, 31)) == 4
    assert count_trading_days(parquet_root, date(2024, 1, 3), date(2024, 1, 4)) == 2
    assert count_trading_days(parquet_root, date(2025, 1, 1), date(2025, 12, 31)) == 0


def test_estimate_scales_with_days_symbols_and_fields() -> None:
    small = estimate_matrix_bytes(days=100, symbols=100, fields=10)
    big = estimate_matrix_bytes(days=200, symbols=200, fields=10)
    assert big == pytest.approx(small * 4, rel=0.01)
    wider = estimate_matrix_bytes(days=100, symbols=100, fields=20)
    assert wider > small


def test_disk_cache_counts_less_than_in_memory_matrix() -> None:
    """矩阵本体落在 memmap 文件里时是可回收的文件页, 只有临时数组吃匿名内存。"""
    body = matrix_body_bytes(days=1000, symbols=1000, fields=10)
    in_ram = estimate_matrix_bytes(days=1000, symbols=1000, fields=10, disk_cache=False)
    cached = estimate_matrix_bytes(days=1000, symbols=1000, fields=10, disk_cache=True)
    assert cached < in_ram
    assert in_ram == pytest.approx(body * 3.0)
    assert cached == pytest.approx(body * 1.5)


def test_floor_is_shared_with_worker() -> None:
    """预检用的整机地板必须和 watchdog 的中止线同一份, 否则预检放行、watchdog 杀。"""
    from app.backtest import worker

    assert worker._system_memory_floor_bytes(6 * GIB) == system_memory_floor_bytes(6 * GIB)
    assert worker._system_memory_floor_bytes(6 * GIB) == FLOOR
    assert worker._system_memory_floor_bytes(100 * GIB) == int(100 * GIB * 0.05)


def test_watchdog_uses_physical_plus_virtual_total(monkeypatch) -> None:
    """watchdog 看的是「物理+虚拟还能再分配多少」(Windows: 提交余量)。

    只盯物理内存会把「页面文件还能顶」的活误杀 —— 换页只是慢, 杀掉才是白干。
    非 Windows 没有页面文件概念, 口径就是物理可用 (Linux CI 走这条)。
    """
    import sys

    from app.backtest import worker
    from app.services import memory_budget

    if not sys.platform.startswith("win"):
        pytest.skip("提交余量是 Windows 概念; 非 Windows 用物理可用")

    monkeypatch.setattr(memory_budget, "windows_commit_bytes", lambda: (14 * GIB, 5 * GIB))
    monkeypatch.setattr(memory_budget, "memory_budget", lambda *a, **k: memory_budget.MemoryBudget(7 * GIB, GIB))

    available, total = worker._system_memory()

    assert (available, total) == (5 * GIB, 14 * GIB)


def test_refuses_when_allocatable_memory_cannot_cover_it(long_parquet_root: Path) -> None:
    with pytest.raises(MemoryError) as excinfo:
        require_matrix_memory_headroom(
            parquet_root=long_parquet_root,
            start=date(2020, 1, 1),
            end=date(2024, 12, 31),
            symbols=5000,
            field_count=14,
            available_bytes=GIB,
            floor_bytes=FLOOR,
        )
    message = str(excinfo.value)
    assert "内存不足" in message
    assert "交易日" in message
    assert "5000" in message
    assert "物理+虚拟" in message


def test_physical_pressure_alone_does_not_refuse(long_parquet_root: Path) -> None:
    """物理内存紧张但页面文件还能顶 → 跑得完(会换页变慢), 不该拦下来。"""
    footprint = require_matrix_memory_headroom(
        parquet_root=long_parquet_root,
        start=date(2020, 1, 1),
        end=date(2024, 12, 31),
        symbols=5000,
        field_count=14,
        available_bytes=8*GIB,
        floor_bytes=FLOOR,
        physical_available_bytes=GIB//2,
    )
    assert footprint.fits
    assert footprint.will_page
    assert "换页" in footprint.paging_message()


def test_allows_when_footprint_fits(parquet_root: Path) -> None:
    footprint = require_matrix_memory_headroom(
        parquet_root=parquet_root,
        start=date(2024, 1, 1),
        end=date(2024, 1, 31),
        symbols=100,
        field_count=10,
        available_bytes=8*GIB,
        floor_bytes=FLOOR,
        physical_available_bytes=8*GIB,
    )
    assert footprint.fits
    assert not footprint.will_page
    assert footprint.days == 4
    assert footprint.symbols == 100
    assert footprint.usable_bytes == 8*GIB - FLOOR


def test_small_backtest_is_never_refused(parquet_root: Path) -> None:
    """小回测本来就装得下 —— 不该因为机器正忙就把人挡在门外。"""
    footprint = require_matrix_memory_headroom(
        parquet_root=parquet_root,
        start=date(2024, 1, 1),
        end=date(2024, 1, 31),
        symbols=100,
        field_count=10,
        available_bytes=0,
        floor_bytes=FLOOR,
        physical_available_bytes=0,
    )
    assert footprint.projected_bytes < 1024**3
