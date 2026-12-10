"""矩阵回测的内存足迹预检 —— 宁可开工前说清楚, 不要跑一半把机器撑爆。

矩阵本体是 (交易日 × 标的) 的稠密 float32: 10 年 × 5586 只 × 十几个字段就是 GB 级。
策略 compute_signals 与引擎撮合还会同时持有十几张同尺寸的临时数组。

两个口径要分清:
- **跑得动吗** —— 门槛是「整机还能再分配多少」(Windows: 提交余量 = 物理内存 +
  页面文件; Linux: 物理可用), 再减去 worker 的整机中止地板。换页只是慢, 不是
  跑不了 —— 不能因为物理内存紧张就把一个「页面文件还能顶」的回测判死, 那等于
  白白杀掉一个本来跑得完的作业。
- **跑得快吗** —— 超过物理可用内存时会大量换页, 机器变慢。只警告, 不拦。

矩阵磁盘缓存开着时矩阵本体落在 memmap 文件里 (页缓存可回收, 不吃提交量),
只有策略/引擎的临时数组是匿名内存, 所以两种模式的估算系数不同。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date
from pathlib import Path

logger = logging.getLogger(__name__)

# 整机可分配内存下限: 低于它 worker 就主动中止 (backend/app/backtest/worker.py 的
# watchdog 用同一份)。预检必须按同一份算 —— 否则预检放行、watchdog 杀掉。
SYSTEM_MEMORY_FLOOR_RATIO = 0.05
SYSTEM_MEMORY_FLOOR_BYTES = 512 * 1024**2


def system_memory_floor_bytes(total_bytes: int) -> int:
    """整机可分配内存下限: 低于它就随时可能被内核 OOM killer 杀掉。"""
    return max(SYSTEM_MEMORY_FLOOR_BYTES, int(total_bytes * SYSTEM_MEMORY_FLOOR_RATIO))

# 矩阵本体: open/high/low/close/volume 五个 float32 + 每个字段一个 float32,
# 外加 tradable / 涨跌停锁 / seen 四个 bool 掩码。
_CORE_FLOAT_FIELDS = 5
_BOOL_MASKS = 4
_FLOAT32_BYTES = 4
_BOOL_BYTES = 1

# 矩阵之外的同尺寸临时数组 (策略 compute_signals + 引擎撮合) 的倍数。
# 实测策略侧临时数组约为矩阵本体的 0.6 倍, 撮合侧再约 1 倍, 取 3 倍留余量。
WORKING_SET_FACTOR = 3.0
# 走 memmap 缓存时矩阵本体是可回收的文件页, 只有临时数组是匿名内存。
_MMAP_WORKING_SET_FACTOR = 1.5

# 低于这个体量不值得预检 (小回测本来就装得下), 也不该因为机器正忙而被拒。
_MIN_PREFLIGHT_BYTES = 1024**3


@dataclass(frozen=True)
class MatrixFootprint:
    days: int
    symbols: int
    fields: int
    matrix_bytes: int
    projected_bytes: int
    available_bytes: int
    floor_bytes: int = 0
    commit_available_bytes: int | None = None
    physical_available_bytes: int | None = None

    @property
    def usable_bytes(self) -> int:
        """这次回测真正能用的内存: 整机可分配余量减去中止地板。

        「可分配余量」在 Windows 上是提交余量 (物理内存 + 页面文件 的总和口径),
        物理内存紧张但页面文件还能顶时照样算能跑 —— 只是会换页变慢, 不该被杀。
        """
        return max(0, self.available_bytes - self.floor_bytes)

    @property
    def fits(self) -> bool:
        """跑得动吗: 投影是否落在真正能用的内存里。"""
        return self.projected_bytes <= self.usable_bytes

    @property
    def will_page(self) -> bool:
        """跑得快吗: 超过物理可用内存 → 会大量换页 (只是慢, 不是跑不了)。"""
        physical = self.physical_available_bytes
        if physical is None:
            return False
        return self.projected_bytes > physical

    def message(self) -> str:
        gib = 1024**3
        parts = [
            f"矩阵回测内存不足: {self.days} 个交易日 × {self.symbols} 只标的 × "
            f"{self.fields} 个字段, 预计需要 {self.projected_bytes / gib:.1f} GiB "
            f"(矩阵本体 {self.matrix_bytes / gib:.1f} GiB), 整机还能再分配 "
            f"{self.available_bytes / gib:.1f} GiB(物理+虚拟合计), 扣除中止地板 "
            f"{self.floor_bytes / gib:.1f} GiB 后只剩 {self.usable_bytes / gib:.1f} GiB"
        ]
        parts.append("。请缩短回测区间、缩小标的池, 或先关掉其他占内存的程序后重试。")
        return "".join(parts)

    def paging_message(self) -> str:
        gib = 1024**3
        physical = self.physical_available_bytes
        if physical is None:
            return ""
        return (
            f"矩阵回测预计需要 {self.projected_bytes / gib:.1f} GiB, 超过当前物理可用 "
            f"{physical / gib:.1f} GiB —— 会大量换页, 机器会很慢(但跑得完)。"
            f"建议缩短回测区间或缩小标的池。"
        )


def count_trading_days(parquet_root: Path, start: date, end: date) -> int:
    """窗口内的交易日分区数 (data/.../date=YYYY-MM-DD)。目录扫描, 不读数据。"""
    count = 0
    for part in parquet_root.glob("date=*"):
        try:
            day = date.fromisoformat(part.name.split("=", 1)[-1])
        except ValueError:
            continue
        if start <= day <= end:
            count += 1
    return count


def matrix_body_bytes(*, days: int, symbols: int, fields: int) -> int:
    """矩阵本体 (不含临时数组) 的字节数。"""
    cells = max(days, 0) * max(symbols, 0)
    per_cell = (_CORE_FLOAT_FIELDS + max(fields, 0)) * _FLOAT32_BYTES + _BOOL_MASKS * _BOOL_BYTES
    return int(cells * per_cell)


def estimate_matrix_bytes(
    *, days: int, symbols: int, fields: int, disk_cache: bool = False
) -> int:
    """矩阵 + 临时数组的内存足迹估算 (字节)。"""
    body = matrix_body_bytes(days=days, symbols=symbols, fields=fields)
    factor = _MMAP_WORKING_SET_FACTOR if disk_cache else WORKING_SET_FACTOR
    return int(body * factor)


def estimate_footprint(
    *,
    parquet_root: Path,
    start: date,
    end: date,
    symbols: int | None,
    field_count: int,
    disk_cache: bool = False,
    available_bytes: int | None = None,
    floor_bytes: int | None = None,
    physical_available_bytes: int | None = None,
) -> MatrixFootprint:
    """按 (交易日 × 标的 × 字段) 估一次矩阵回测的内存足迹。

    available_bytes = 整机还能再分配多少 (Windows: 提交余量, 物理+页面文件总和);
    physical_available_bytes = 只算物理内存, 用来判断会不会换页变慢。
    """
    from app.services.memory_budget import allocatable_memory, memory_budget

    days = count_trading_days(parquet_root, start, end)
    if available_bytes is None:
        available_bytes, allocatable_total = allocatable_memory()
    else:
        allocatable_total = available_bytes
    if physical_available_bytes is None:
        physical_available_bytes = memory_budget().physical_available_bytes
    if floor_bytes is None:
        floor_bytes = system_memory_floor_bytes(allocatable_total)
    body = matrix_body_bytes(days=days, symbols=symbols, fields=field_count)
    factor = _MMAP_WORKING_SET_FACTOR if disk_cache else WORKING_SET_FACTOR
    return MatrixFootprint(
        days=days,
        symbols=max(symbols, 0),
        fields=max(field_count, 0),
        matrix_bytes=body,
        projected_bytes=int(body * factor),
        available_bytes=int(available_bytes),
        floor_bytes=int(floor_bytes),
        commit_available_bytes=None,
        physical_available_bytes=int(physical_available_bytes),
    )


def require_matrix_memory_headroom(
    *,
    parquet_root: Path,
    start: date,
    end: date,
    symbols: int | None,
    field_count: int,
    disk_cache: bool = False,
    available_bytes: int | None = None,
    floor_bytes: int | None = None,
    physical_available_bytes: int | None = None,
) -> MatrixFootprint:
    """跑不动就直接拒绝回测 (fail-closed), 跑得动返回足迹明细。

    门槛 = 整机可分配余量 (物理+页面文件总和) − 中止地板。物理内存只用来提示
    「会换页、会很慢」—— 换页不等于跑不了, 不该因此杀掉一个本来跑得完的回测。
    """
    footprint = estimate_footprint(
        parquet_root=parquet_root,
        start=start,
        end=end,
        symbols=symbols,
        field_count=field_count,
        disk_cache=disk_cache,
        available_bytes=available_bytes,
        floor_bytes=floor_bytes,
        physical_available_bytes=physical_available_bytes,
    )
    if footprint.projected_bytes < _MIN_PREFLIGHT_BYTES:
        return footprint
    if not footprint.fits:
        logger.warning("矩阵回测内存预检不通过: %s", footprint.message())
        raise MemoryError(footprint.message())
    if footprint.will_page:
        logger.warning("矩阵回测内存预检: %s", footprint.paging_message())
    logger.info(
        "矩阵回测内存预检通过: 预计 %.1f GiB / 可分配 %.1f GiB (%d 交易日 × %d 只)",
        footprint.projected_bytes / 1024**3,
        footprint.usable_bytes / 1024**3,
        footprint.days,
        footprint.symbols,
    )
    return footprint
