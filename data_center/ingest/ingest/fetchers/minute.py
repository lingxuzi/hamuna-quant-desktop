"""分钟 fetcher: 历史回补 (正式分区) + 盘中瞬态 (点目录)。

两条路径语义不同, 别混:

  | | 目标 | 谁消费 | 收盘后 |
  | --- | --- | --- | --- |
  | 历史回补 | ``kline_minute/date=*/part.parquet`` | 客户端同步落盘 | 保留 |
  | 盘中瞬态 | ``.intraday_minute/`` ``.index_minute/`` | 中心 ``/v1/full_minute`` ``/v1/minute?asset=index`` | **清理** |

★ 盘中瞬态目录**必须**是点开头。中心扫描 ``data/<table>/date=*``, 正式分区
和瞬态目录若同名会在同一份快照里互相覆盖, 盘中分钟会污染历史分钟。

★ 分钟落盘的是**原始价** (adjust=None)。客户端 ``minute_adjust`` 三层架构
在读取时投影前复权; ingest 写复权价就是双重复权, 且会随因子更新而失效
(历史分钟分区里的复权价不会自动跟着新因子变)。基准标记 ``.raw_basis``
由客户端维护, ingest 不碰。

★ 指数分钟不落正式分区: 客户端历史上就不落 (只读不落盘), 落盘会改变
数据布局。瞬态目录里盘中有效, 收盘即清 —— 分时图用完就扔。
"""

from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from datetime import time as dtime

import polars as pl

from ingest import contract, progress
from ingest.client import ElTdxClient, ElTdxError
from ingest.clock import cn_now, cn_today
from ingest.normalize import minute_rows, symbol_to_eltdx
from ingest.store import clear_dir, table_dir, upsert_partition

logger = logging.getLogger(__name__)

_MINUTE_BARS_PER_DAY = 240
_MINUTE_HISTORY_DAYS = 90  # 实测 1m 可回溯 97 个交易日, 向下留余量
_WORKERS = 12

# 盘中轮询窗口: 9:25 竞价起, 15:05 收盘后留 5 分钟余量
_INTRADAY_START = dtime(9, 25)
_INTRADAY_END = dtime(15, 5)


def _count_for_window(span_days: int) -> int:
    return min(_MINUTE_HISTORY_DAYS, span_days + 3) * _MINUTE_BARS_PER_DAY


def _fetch_one(client: ElTdxClient, symbol: str, count: int,
               start_dt: datetime | None, end_dt: datetime | None) -> pl.DataFrame:
    try:
        bars = client.kline(symbol_to_eltdx(symbol), period_name="1m", count=count)
    except ElTdxError as e:
        raise ElTdxError(f"分钟K {symbol}: {e}") from e
    rows = minute_rows(symbol, bars, start_dt, end_dt)
    return pl.DataFrame(rows, schema=contract.MINUTE) if rows else pl.DataFrame(
        schema=contract.MINUTE)


_HISTORY_TABLE = {"stock": "kline_minute", "etf": "kline_etf_minute"}

def sync_history(client: ElTdxClient, data_dir, symbols: list[str], *, days: int = 90,
                 asset: str = "stock") -> int:
    """历史分钟回补 → ``kline_minute`` (股票) / ``kline_etf_minute`` (ETF)。

    ``days`` 受上游深度限制 (约 97 个交易日)。ETF 与股票同协议, 只是落不同表 ——
    客户端 ``sync_and_persist_minute`` 本来就分股票/ETF 两张表, 中心不产出
    ETF 分钟, 客户端就只能直连上游。
    """
    table = _HISTORY_TABLE.get(asset)
    if table is None:
        raise ValueError(f"不支持的分钟资产: {asset!r} (可用: {', '.join(_HISTORY_TABLE)})")
    if not symbols:
        return 0
    count = _count_for_window(days)
    total = 0
    buf: list[pl.DataFrame] = []
    with ThreadPoolExecutor(max_workers=_WORKERS) as ex:
        futs = [ex.submit(_fetch_one, client, s, count, None, None) for s in symbols]
        for i, fut in enumerate(futs, 1):
            buf.append(fut.result())
            if len(buf) >= 200:
                total += _persist_history(data_dir, buf, table)
                buf = []
            progress.tick(i, len(symbols), f"分钟历史 {asset} {i}/{len(symbols)}")
    if buf:
        total += _persist_history(data_dir, buf, table)
    logger.info("%s 历史回补: %d 行 / %d 只", table, total, len(symbols))
    return total


def _persist_history(data_dir, frames: list[pl.DataFrame], table: str) -> int:
    non_empty = [f for f in frames if not f.is_empty()]
    if not non_empty:
        return 0
    df = pl.concat(non_empty, how="vertical")
    total = 0
    # partition_by 只认列名 (不接受 Expr), 先把日期加成列再按名切。
    df = df.with_columns(pl.col("datetime").dt.date().alias("date"))
    for part in df.partition_by("date"):
        day = part["date"][0].isoformat()
        total += upsert_partition(
            data_dir, table, day,
            contract.conform(part.drop("date"), contract.MINUTE),
        )
    return total


def sync_intraday(client: ElTdxClient, data_dir,
                  stock_symbols: list[str], index_symbols: list[str],
                  etf_symbols: list[str] | None = None) -> dict[str, int]:
    """盘中一轮: 股票 → ``.intraday_minute``, 指数 → ``.index_minute``,
    ETF → ``.etf_intraday_minute``。

    只取「今日窗口」(count 模式尾部天然带前一交易日余量, 按今日过滤掉)。
    ETF 单独瞬态目录: 客户端 ``/v1/full_minute?asset=etf`` 和股票同日修复轮分开取,
    共用 × 股票目录会把 ETF 行当成股票分钟发出去。
    """
    today = cn_today()
    start_dt = datetime.combine(today, dtime(9, 25))
    written: dict[str, int] = {}

    for table, symbols in (("intraday_minute", stock_symbols),
                           ("index_minute", index_symbols),
                           ("etf_intraday_minute", etf_symbols or [])):
        if not symbols:
            continue
        count = _MINUTE_BARS_PER_DAY + 30
        frames: list[pl.DataFrame] = []
        with ThreadPoolExecutor(max_workers=_WORKERS) as ex:
            for frame in ex.map(
                lambda s, n=count: _fetch_one(client, s, n, start_dt, None), symbols
            ):
                if not frame.is_empty():
                    frames.append(frame)
        if not frames:
            written[table] = 0
            continue
        df = contract.conform(pl.concat(frames, how="vertical"), contract.MINUTE)
        written[table] = upsert_partition(data_dir, table, today.isoformat(), df)

    # 收盘后清理: 瞬态数据只服务盘中分时图, 留着会让中心的内存快照白占
    # 一份分钟数据 (盘中 5600 只 × 240 根 ≈ 134 万行)。
    now = cn_now()
    if now.time() > _INTRADAY_END:
        cleared = 0
        for t in ("index_minute", "intraday_minute", "etf_intraday_minute"):
            cleared += clear_dir(table_dir(data_dir, t))
        if cleared:
            logger.info("收盘清理瞬态分钟: %d 个文件", cleared)
    return written


def in_intraday_window(now: datetime | None = None) -> bool:
    n = now or cn_now()
    if n.weekday() >= 5:
        return False
    return _INTRADAY_START <= n.time() <= _INTRADAY_END
