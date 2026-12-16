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
    stored_matrix_field_count,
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


def _write_partition(root: Path, columns: dict) -> None:
    import pyarrow as pa
    import pyarrow.parquet as pq

    part = root / "date=2024-01-02"
    part.mkdir(parents=True)
    pq.write_table(pa.table(columns), part / "part.parquet")


def test_stored_field_count_excludes_key_and_signal_columns(tmp_path: Path) -> None:
    """依赖列名里的 date/symbol/name/signal_* 不落 per-cell 数组, 只数真实数值列。

    曾把依赖列名个数直接当 per-cell 字段数, 把矩阵本体高估约 2.2 倍 —— 明明内存够
    却报「内存不足」。这里锁定折算口径: OHLCV 五张核心数组不重复计, 键列/信号列不计。
    """
    root = tmp_path / "kline_daily_enriched"
    _write_partition(root, {
        "symbol": ["600000"],
        "date": [date(2024, 1, 2)],
        "open": [1.0], "high": [1.0], "low": [1.0], "close": [1.0], "volume": [1.0],
        "raw_close": [1.0], "turnover_rate": [0.01], "consecutive_limit_ups": [0],
    })
    field_columns = {
        "open", "high", "low", "close", "volume",               # 已计入核心五张
        "raw_close", "turnover_rate", "consecutive_limit_ups",  # 真实额外数值列 = 3
        "date", "symbol", "name", "signal_limit_up", "signal_limit_down",  # 键/现算列: 不计
    }
    assert stored_matrix_field_count(root, field_columns) == 3
    # 只有 OHLCV 时没有额外数值字段
    assert stored_matrix_field_count(root, {"open", "high", "low", "close", "volume"}) == 0
    # 读不到分区时退回列名个数 (保守高估, 不低估 OOM 风险)
    assert stored_matrix_field_count(tmp_path / "missing", {"raw_close", "turnover_rate"}) == 2


def test_estimate_uses_real_fields_not_dependency_names() -> None:
    """折算后矩阵本体应落在真实字节量级; 直接按依赖列名个数会高估一倍以上。"""
    # 真实矩阵: 5 张核心 float32 + 1 张额外 float32 + 4 张 uint8 掩码 ≈ 28 B/cell
    real_like = matrix_body_bytes(days=1000, symbols=5000, fields=1)
    naive = matrix_body_bytes(days=1000, symbols=5000, fields=14)  # 14 个依赖列名
    assert real_like < naive / 1.8


def test_disk_cache_counts_only_anonymous_memory() -> None:
    """memmap 本体是文件页 (可回收), 只计构建期匿名内存: seen + 派生字段 + 缓冲。

    按本体大小估算会把「读哪折换入哪折」的磁盘矩阵误判成内存不足 —— 这正是超集矩阵
    能一次建成、所有折切片复用的前提。用大矩阵 (本体占主导) 验证投影远小于本体。
    """
    days, symbols, fields = 2400, 5500, 10
    body = matrix_body_bytes(days=days, symbols=symbols, fields=fields)
    in_ram = estimate_matrix_bytes(days=days, symbols=symbols, fields=fields, disk_cache=False)
    cached = estimate_matrix_bytes(days=days, symbols=symbols, fields=fields, disk_cache=True)
    cells = days * symbols
    assert in_ram == pytest.approx(body * 3.0)
    # 匿名内存 = seen(1B/cell) + 至多一个派生字段(4B/cell) + 有界构建缓冲
    assert cached == cells * 5 + 256 * 1024**2
    assert cached < body < in_ram          # 文件页不计入 → 投影远小于本体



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


def test_windows_commit_floor_stays_fixed() -> None:
    """Windows 提交上限 42GiB 时地板仍是 512MiB, 不按 5% 抬到 2.1GiB。

    42.4GiB 提交上限下 5% = 2.12GiB; 装好的包 PyInstaller 进程 commit 高,
    还剩 1GiB 提交余量就会撞线中止, 而同样的策略 dev 能跑完。
    """
    total = int(42.4 * GIB)
    assert system_memory_floor_bytes(total, commit_limit=True) == FLOOR
    assert system_memory_floor_bytes(total, commit_limit=False) == int(total * 0.05)
