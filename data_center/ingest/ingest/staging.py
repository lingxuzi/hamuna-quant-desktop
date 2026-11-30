"""流式落盘: 边取数边写私有 staging, 全部取完再一次性提交正式分区。

★ 为什么不直接逐批 ``upsert_partition``:

    ``upsert_partition`` 每次都要「读回整份旧分区 → concat → unique → sort →
    zstd 重写」。日K 90 天窗口 + 每 500 只一批 = 28 批 × 90 个日期 ≈ 2500 次
    分区整体重写, 平均每次重写已有 67 万行 —— 读写放大 14 倍, 全是 CPU。

    客户端的做法 (``backend/app/services/kline_sync.py:_persist_daily_chunks``):
    chunk 先写 staging (写完不回读), 收尾时每个日期只合并一次。内存驻留 =
    行数上限 + 一个 chunk, 与历史长度无关。

本模块是那段逻辑的最小版。staging 目录以点开头, 中心扫描 ``date=*`` 不会把它
当成正式分区。
"""

from __future__ import annotations

import shutil
import uuid
from collections import defaultdict
from pathlib import Path

import polars as pl

from ingest.store import KEYS, table_dir, upsert_partition

# 一次最多在内存里攒多少行才落 staging。与客户端同量级 (20 万行)。
BATCH_ROWS = 200_000

_STAGING = ".staging"


def _write_stage(df: pl.DataFrame, out: Path) -> None:
    """staging 文件只写不回读, 不需要原子改名 (正式分区才要)。

    ``atomic_write_parquet`` 会先写 ``.tmp`` 再 rename —— 对 staging 是白付一次
    目录项变更, 且崩溃时残留的 ``.tmp`` 反正会被 ``close()`` 整目录删掉。
    """
    out.parent.mkdir(parents=True, exist_ok=True)
    df.write_parquet(out, compression="zstd")


class StageWriter:
    """按日期分桶的 staging 写入器。

        writer = StageWriter(data_dir, "kline_daily")
        for frame in frames:      # 任意分区前帧
            writer.add(frame)
        writer.commit()           # 每个日期一次 merge-upsert
        writer.close()

    也可以直接 ``with`` —— 退出时只清理 staging, 提交要显式调 (取数失败就别提交)。
    """

    def __init__(self, data_dir: Path, table: str, batch_rows: int = BATCH_ROWS) -> None:
        self.table = table
        self.keys = KEYS[table]  # 未声明唯一键的表根本不该走流式落盘
        self.batch_rows = batch_rows
        self._data_dir = Path(data_dir)
        self._root = table_dir(data_dir, table) / _STAGING / uuid.uuid4().hex
        self._root.mkdir(parents=True, exist_ok=True)
        self._pending: dict[str, list[pl.DataFrame]] = defaultdict(list)
        self._pending_rows = 0
        self._file_no = 0

    def add(self, frame: pl.DataFrame) -> None:
        """攒一帧; 攒到行数上限就落一批 staging 文件。"""
        if frame.is_empty():
            return
        # partition_by 只认列名 (传 Expr 直接 TypeError), 先落一列再按名切。
        # 日K 的 date 本身就是契约列兼唯一键, 不能丢; 分钟的 date 是临时加的。
        if "date" in frame.columns:
            by_date, synthetic = frame.partition_by("date"), False
        elif "datetime" in frame.columns:
            stamped = frame.with_columns(pl.col("datetime").dt.date().alias("date"))
            by_date, synthetic = stamped.partition_by("date"), True
        else:
            raise ValueError(f"{self.table} 的帧既无 date 也无 datetime 列")
        for part in by_date:
            ds = part["date"][0].isoformat()
            self._pending[ds].append(part.drop("date") if synthetic else part)
            self._pending_rows += part.height
        if self._pending_rows >= self.batch_rows:
            self._flush()

    def _flush(self) -> None:
        # 不在这一步 unique/sort: 去重排序在 commit 的 merge-upsert 里做一次就够,
        # 在这里再做一遍是纯重复劳动 (实测占掉一半耗时)。
        for ds, frames in self._pending.items():
            df = frames[0] if len(frames) == 1 else pl.concat(frames, how="diagonal_relaxed")
            _write_stage(df, self._root / f"date={ds}" / f"part-{self._file_no}.parquet")
        self._file_no += 1
        self._pending.clear()
        self._pending_rows = 0

    def commit(self) -> int:
        """每个日期只做一次 merge-upsert。返回写入分区行数合计。"""
        if self._pending:
            self._flush()
        written = 0
        for date_dir in sorted(self._root.glob("date=*")):
            files = sorted(date_dir.glob("*.parquet"))
            if not files:
                continue
            ds = date_dir.name[len("date="):]
            incoming = (
                pl.read_parquet(files[0]) if len(files) == 1
                else pl.concat([pl.read_parquet(f) for f in files], how="diagonal_relaxed")
            )
            written += upsert_partition(self._data_dir, self.table, ds, incoming)
        self.close()
        return written

    def close(self) -> None:
        shutil.rmtree(self._root, ignore_errors=True)
        parent = self._root.parent
        if parent.exists() and not any(parent.iterdir()):
            parent.rmdir()

    def __enter__(self) -> StageWriter:
        return self

    def __exit__(self, *exc) -> None:
        self.close()
