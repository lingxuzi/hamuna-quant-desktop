"""原子写 + merge-upsert 落盘。

为什么不是「就地覆写分区文件」: 中心 serve 一直在读, 半截文件会让 parquet-go
解码失败, 整天消失。做法与 backend ``repository.py`` 同源:

  1. 写 ``<name>.tmp`` —— 后缀不匹配 ``*.parquet`` glob, 不会被误扫;
  2. ``os.replace`` 原子替换 (Windows 上目标被读时短退避重试);
  3. 一个分区只留一个 ``part.parquet``。

★ 一个分区一个文件是硬约束。DuckDB 注册视图的成本与**文件数**成正比、
与行数无关 (实测 5578 个碎片: 0.028s → 1.4s)。逐 chunk 落文件是性能事故。

merge-upsert 的语义: 新行覆盖旧行 (``keep="last"``), 未出现的老行保留。
这样盘中残缺快照不会把当天数据洗掉, 而重跑同一窗口得到幂等结果。
"""

from __future__ import annotations

import os
import time
from pathlib import Path

import polars as pl

# 各数据集的唯一键。分区文件内按此去重, 新值覆盖旧值。
KEYS: dict[str, list[str]] = {
    "kline_daily": ["symbol", "date"],
    "kline_index_daily": ["symbol", "date"],
    "kline_etf_daily": ["symbol", "date"],
    "kline_minute": ["symbol", "datetime"],
    "kline_etf_minute": ["symbol", "datetime"],
    "index_minute": ["symbol", "datetime"],
    "intraday_minute": ["symbol", "datetime"],
    "etf_intraday_minute": ["symbol", "datetime"],
    "adj_factor": ["symbol", "trade_date"],
    "adj_factor_etf": ["symbol", "trade_date"],
    "depth5": ["symbol"],
    "instruments": ["symbol"],
    "instruments_index": ["symbol"],
    "instruments_etf": ["symbol"],
    # 整市场统计: 一个分区只有一行, 键就是日期。
    "market_stat": ["date"],
    "price_limit": ["symbol", "trade_date"],
    "money_flow": ["symbol", "date"],
}

# 瞬时目录: 点开头, 与 data/<table>/date=* 的扫描互不干扰。
TRANSIENT = {
    "index_minute": ".index_minute",
    "intraday_minute": ".intraday_minute",
    "etf_intraday_minute": ".etf_intraday_minute",
}


def replace_with_retry(src: Path, dst: Path, *, attempts: int = 10, delay_s: float = 0.3) -> None:
    """``os.replace`` 在 Windows 上遇到「目标正被读」会抛 PermissionError。

    Linux 上 rename 是原子的、不会失败; 这里是为了同代码能在开发机上跑。
    """
    for i in range(attempts):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if i == attempts - 1:
                raise
            time.sleep(delay_s)


def atomic_write_parquet(df: pl.DataFrame, out: Path) -> None:
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(out.name + ".tmp")
    df.write_parquet(tmp, compression="zstd")
    replace_with_retry(tmp, out)


def table_dir(data_dir: Path, table: str) -> Path:
    """``kline_daily`` → ``<data>/kline_daily``; 瞬态表落在点目录。"""
    return data_dir / TRANSIENT.get(table, table)


def upsert_partition(
    data_dir: Path, table: str, day: str, incoming: pl.DataFrame
) -> int:
    """把 ``incoming`` 按 (唯一键 merge-upsert) 写进 ``<table>/date=<day>/part.parquet``。

    返回写入后的分区行数。空输入不碰磁盘。
    """
    if incoming.is_empty():
        return 0
    keys = KEYS.get(table)
    if keys is None:
        raise KeyError(f"未声明唯一键的数据集: {table}")

    out = table_dir(data_dir, table) / f"date={day}" / "part.parquet"
    # ponytail: 单进程串行写, 不做乐观锁 + 指纹校验 (backend 那套是为了
    # 实时轮询/管道/回补三路并发写同一分区)。ingest 是唯一写入者,
    # 加锁只会多一个死锁点; 要并行写时再补。
    if out.exists():
        existing = pl.read_parquet(out)
        merged = (
            pl.concat([existing, incoming], how="diagonal_relaxed")
            .unique(subset=keys, keep="last")
            .sort(keys)
        )
        if existing.equals(merged):
            return merged.height  # 完全没变, 不动 mtime (中心不会白重建)
    else:
        merged = incoming.unique(subset=keys, keep="last").sort(keys)
    atomic_write_parquet(merged, out)
    return merged.height


def write_single(data_dir: Path, table: str, filename: str, df: pl.DataFrame) -> None:
    """单文件数据集 (instruments / adj_factor)。"""
    atomic_write_parquet(df, data_dir / table / filename)


def write_json(payload: dict, out: Path) -> None:
    """小 JSON 落盘 (premarket / us_overnight / trading_calendar)。

    中心按 mtime 判断是否重读, 所以「内容没变就不写」比写重要 —— 否则每 30s
    一次 mtime 变化会让 serve 无谓重建。用 UTF-8 无 BOM, 与 httpx 读回一致。
    """
    import json

    text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    if out.exists() and out.read_text(encoding="utf-8") == text:
        return
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(out.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    replace_with_retry(tmp, out)


def clear_dir(path: Path) -> int:
    """删除瞬态目录下所有内容, 返回删掉的文件数。目录不存在视为 0。"""
    if not path.exists():
        return 0
    n = 0
    for f in sorted(path.rglob("*"), reverse=True):
        if f.is_file():
            f.unlink(missing_ok=True)
            n += 1
        elif f.is_dir():
            f.rmdir()
    return n