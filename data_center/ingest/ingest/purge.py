"""从已落盘的分区里剔除指定标的 (一次性清理, 非日常调度任务)。

为什么需要它: 维表与日K的写入都是 merge-upsert —— **新数据不出现不等于旧行消失**。
把 880005 这类「涨跌家数」从 universe 里剔掉后, 已经写进 243 个分区的历史行会
一直留着, 继续通过 /v1/daily 分发给客户端。只能显式删一次。

**删之前先备份**: 一个分区文件就是一天的全部行情, 误删无法从上游补齐 —— 上游
只给最近 6000 根 (约 24 年), 但某只标的哪天起才有数据是不可恢复的。

用法::

    python -m ingest.purge --data-dir /data --table kline_index_daily \\
        --symbols 880005.SH,880006.SH --backup /data/.purge_backup
"""

from __future__ import annotations

import argparse
import logging
import shutil
import sys
from pathlib import Path

import polars as pl

from ingest.store import atomic_write_parquet, table_dir

logger = logging.getLogger(__name__)

# 「涨跌家数 / 停板家数」这类统计量 —— 与 instruments.STAT_INDEX_EXCLUDE 同一份,
# 那边负责「不再收录」, 这里负责「已收录的清掉」。两处必须一致, 由测试锁住。
DEFAULT_SYMBOLS = [
    "880005.SH", "880006.SH", "880015.SH", "880016.SH", "880035.SH",
    "880036.SH", "880045.SH", "880046.SH", "880075.SH", "880076.SH",
]


def _purge_frame(src: pl.DataFrame, target: list[str]) -> tuple[pl.DataFrame, int]:
    """返回 (剔除后的帧, 删掉的行数)。没有 symbol 列视为不相关。"""
    if "symbol" not in src.columns:
        return src, 0
    mask = src["symbol"].is_in(target)
    return src.filter(~mask), int(mask.sum())


def purge_symbols(data_dir: Path, table: str, symbols: list[str],
                  *, backup_dir: Path | None = None) -> dict[str, int]:
    """从 ``<data>/<table>`` 里删掉 ``symbols`` 的行。

    两种布局都支持: 日期分区型 (``date=*/part.parquet``, 如 kline_*_daily) 和
    单文件型 (``<table>/<table>.parquet``, 如 instruments_index)。

    返回 ``{"partitions": 改动的分区/文件数, "rows": 删掉的行数}``。备份只覆盖
    被改动的那些, 写成 ``<backup_dir>/<table>__<date>.parquet`` —— 备份失败不吞
    异常, 宁可整次中止, 也不做无法回滚的删除。
    """
    target = sorted(set(symbols))
    if not target:
        return {"partitions": 0, "rows": 0}
    root = table_dir(data_dir, table)
    hit_parts = hit_rows = 0

    single = root / f"{table}.parquet"
    if single.exists():
        src = pl.read_parquet(single)
        kept, removed = _purge_frame(src, target)
        if removed:
            if backup_dir is not None:
                backup_dir.mkdir(parents=True, exist_ok=True)
                atomic_write_parquet(src.filter(pl.col("symbol").is_in(target)),
                                     backup_dir / f"{table}__all.parquet")
            atomic_write_parquet(kept, single)
            hit_parts += 1
            hit_rows += removed
            logger.info("%s %s: 删 %d 行", table, single.name, removed)

    for part in sorted(root.glob("date=*")):
        files = sorted(part.glob("*.parquet"))
        if not files:
            continue
        src = (pl.read_parquet(files[0]) if len(files) == 1
               else pl.concat([pl.read_parquet(f) for f in files], how="diagonal_relaxed"))
        kept, removed = _purge_frame(src, target)
        if not removed:
            continue
        if backup_dir is not None:
            backup_dir.mkdir(parents=True, exist_ok=True)
            atomic_write_parquet(src.filter(pl.col("symbol").is_in(target)),
                                 backup_dir / f"{table}__{part.name[5:]}.parquet")
        if kept.is_empty():
            # 整天只剩这些标的 → 整个分区删掉。留空目录会让 serve 以为那天有数据。
            shutil.rmtree(part)
        else:
            atomic_write_parquet(kept, part / "part.parquet")
            for f in files:
                if f.name != "part.parquet":
                    f.unlink(missing_ok=True)
        hit_parts += 1
        hit_rows += removed
        logger.info("%s %s: 删 %d 行", table, part.name, removed)
    logger.info("%s 清理完成: %d 个分区/文件 / %d 行", table, hit_parts, hit_rows)
    return {"partitions": hit_parts, "rows": hit_rows}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="从已落盘分区剔除标的 (一次性清理)")
    ap.add_argument("--data-dir", type=Path, required=True)
    ap.add_argument("--table", default="kline_index_daily")
    ap.add_argument("--symbols", default=",".join(DEFAULT_SYMBOLS))
    ap.add_argument("--backup", type=Path, default=None)
    ap.add_argument("--apply", action="store_true", help="不加此参数只做 dry-run 统计")
    a = ap.parse_args(argv)
    symbols = [s.strip() for s in a.symbols.split(",") if s.strip()]
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    if not a.apply:
        # dry-run: 只统计会影响多少行, 不碰磁盘
        root = table_dir(a.data_dir, a.table)
        paths = [root / f"{a.table}.parquet", *sorted(root.glob("date=*/*.parquet"))]
        total = 0
        for p in paths:
            if not p.exists():
                continue
            d = pl.read_parquet(p, columns=["symbol"])
            total += int(d["symbol"].is_in(symbols).sum())
        print(f"dry-run: {a.table} 将删除 {total} 行 (加 --apply 执行)")
        return 0
    out = purge_symbols(a.data_dir, a.table, symbols, backup_dir=a.backup)
    print(f"已删除 {out['partitions']} 个分区 / {out['rows']} 行")
    return 0


if __name__ == "__main__":
    sys.exit(main())
