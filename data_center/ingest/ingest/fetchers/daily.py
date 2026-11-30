"""日K fetcher: 股票 / 指数 / ETF 三资产 → kline_{,index_,etf_}daily。

与 backend ``ElTdxProvider.iter_daily`` 同口径, 但 ingest 侧是**批量落盘**:
先聚帧再按日分区写, 不逐标的落文件 (逐标的 = 标的数 × 天数 个文件, 全市场
一年 139 万个, DuckDB 视图注册会从 0.03s 掉到 1.4s)。

count 模式: eltdx 日K按「最近 N 根」取, 不是按日期区间。所以窗口跨度换算成
根数 (交易日 ≈ 自然日 × 5/7, 加停牌冗余), 取回后再按区间裁剪。
"""

from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta

import polars as pl

from ingest import contract
from ingest.client import ElTdxClient, ElTdxError
from ingest.clock import cn_today
from ingest.normalize import daily_frame, daily_rows, symbol_to_eltdx
from ingest.store import upsert_partition

logger = logging.getLogger(__name__)

_DAILY_MAX_COUNT = 6000  # ≈24 年; 服务端深度不足时在空页自动终止
_FRAME_SYMBOLS = 500  # 每帧聚合的标的数 → 落盘 = 帧数 × 天数 个 staging
_WORKERS = 12

TABLE = {"stock": "kline_daily", "index": "kline_index_daily", "etf": "kline_etf_daily"}


def _bars_for_window(span_days: int) -> int:
    return max(30, min(_DAILY_MAX_COUNT, int(span_days * 5 / 7) + 20))


def _fetch_one(client: ElTdxClient, symbol: str, count: int,
               start_d: date | None, end_d: date) -> pl.DataFrame:
    try:
        bars = client.kline(symbol_to_eltdx(symbol), period_name="day", count=count)
    except ElTdxError as e:
        # 单票失败上浮: 静默跳过会让「同步成功」掩盖整天缺票。
        raise ElTdxError(f"日K {symbol}: {e}") from e
    return daily_frame(daily_rows(symbol, bars, start_d, end_d), contract.DAILY)


def sync_daily(
    client: ElTdxClient,
    data_dir,
    universe: dict[str, list[str]],
    *,
    start: date | None = None,
    end: date | None = None,
) -> dict[str, int]:
    """拉 ``universe = {"stock": [...], "index": [...], "etf": [...]}`` 的日K并落盘。

    返回 ``{table: 写入分区行数合计}``。
    """
    end_d = end or cn_today()
    span = (end_d - start).days if start else 3650
    count = _bars_for_window(span)
    written: dict[str, int] = {}

    for asset, symbols in universe.items():
        table = TABLE.get(asset)
        if table is None or not symbols:
            continue
        if asset == "index":
            # 指数没有停牌语义, filter_halt_days 会把「零成交额」的指数行误删
            # (部分指数某日确实零成交)。指数走不过滤的路径。
            pass
        buf: list[pl.DataFrame] = []
        total = 0
        with ThreadPoolExecutor(max_workers=_WORKERS) as ex:
            futs = {
                sym: ex.submit(_fetch_one, client, sym, count, start, end_d)
                for sym in symbols
            }
            for i, (sym, fut) in enumerate(futs.items(), 1):
                buf.append(fut.result())
                if len(buf) >= _FRAME_SYMBOLS:
                    total += _persist(data_dir, table, buf, start, end_d, asset)
                    buf = []
                    logger.info("daily %s: %d/%d 只", asset, i, len(symbols))
        if buf:
            total += _persist(data_dir, table, buf, start, end_d, asset)
        written[table] = total
    return written


def _persist(data_dir, table: str, frames: list[pl.DataFrame],
             start: date | None, end: date | None, asset: str) -> int:
    df = pl.concat([f for f in frames if not f.is_empty()], how="vertical") \
        if any(not f.is_empty() for f in frames) else pl.DataFrame(schema=contract.DAILY)
    if df.is_empty():
        return 0
    if asset == "index":
        df = df.filter(pl.col("volume") > 0)  # 指数停牌日 = 零量; 与股票判定不同源
    total = 0
    for part in df.partition_by("date"):
        day = part["date"][0].isoformat()
        total += upsert_partition(data_dir, table, day, contract.conform(part, contract.DAILY))
    return total


def window_start_for_backfill(days: int) -> date:
    """首次回补窗口起点 (自然日)。"""
    return cn_today() - timedelta(days=days)