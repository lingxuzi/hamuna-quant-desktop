"""日K fetcher: 股票 / 指数 / ETF 三资产 → kline_{,index_,etf_}daily。

与 backend ``ElTdxProvider.iter_daily`` 同口径, 但落盘走 ``staging.StageWriter``:
先攒帧按日分区写 staging, 全部取完再每个日期合并一次 —— 不逐标的落文件
(逐标的 = 标的数 × 天数 个文件, 全市场一年 139 万个, DuckDB 视图注册会从
0.03s 掉到 1.4s), 也不逐批 upsert (那会反复读回整份旧分区, 读写放大 14 倍)。

count 模式: eltdx 日K按「最近 N 根」取, 不是按日期区间。所以窗口跨度换算成
根数 (交易日 ≈ 自然日 × 5/7, 加停牌冗余), 取回后再按区间裁剪。

★ 缺省窗口取到上游深度上限 (``_DAILY_MAX_COUNT`` ≈24 年), 不留「最近一年」:
中心是客户端的唯一数据源, 这里少取一年, 客户端 ``extend_history`` 就只能拉到
一年, 再往前补不回来。
"""

from __future__ import annotations

import logging
from datetime import date

import polars as pl

from ingest import contract, progress
from ingest.client import ElTdxClient, ElTdxError
from ingest.clock import cn_today
from ingest.normalize import daily_frame, daily_rows, symbol_to_eltdx
from ingest.parallel import bounded_map
from ingest.staging import StageWriter

logger = logging.getLogger(__name__)

_DAILY_MAX_COUNT = 6000  # ≈24 年; 服务端深度不足时在空页自动终止
_FRAME_SYMBOLS = 200  # 每帧聚合的标的数 → StageWriter 的输入粒度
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

    ``start`` 缺省 = 上游深度上限 (约 24 年)。
    返回 ``{table: 写入分区行数合计}``。
    """
    end_d = end or cn_today()
    count = _bars_for_window((end_d - start).days) if start else _DAILY_MAX_COUNT
    written: dict[str, int] = {}

    todo = [(a, s) for a, s in universe.items() if TABLE.get(a) and s]
    for asset, symbols in todo:
        table = TABLE[asset]
        progress.step(f"日K {asset} ({len(symbols)} 只)")
        writer = StageWriter(data_dir, table)
        try:
            buf: list[pl.DataFrame] = []
            fetched = bounded_map(
                lambda sym: _fetch_one(client, sym, count, start, end_d),
                symbols, workers=_WORKERS,
            )
            for i, frame in enumerate(fetched, 1):
                buf.append(frame)
                if len(buf) >= _FRAME_SYMBOLS:
                    writer.add(_frame(buf, asset))
                    buf = []
                progress.tick(i, len(symbols), f"日K {asset} {i}/{len(symbols)}")
            if buf:
                writer.add(_frame(buf, asset))
            written[table] = writer.commit()
        finally:
            writer.close()  # commit 已清理时是幂等 no-op
    return written


def _frame(frames: list[pl.DataFrame], asset: str) -> pl.DataFrame:
    non_empty = [f for f in frames if not f.is_empty()]
    if not non_empty:
        return pl.DataFrame(schema=contract.DAILY)
    df = pl.concat(non_empty, how="vertical")
    # 指数停牌日 = 零量; 与股票判定不同源 (股票停牌由 normalize.filter_halt_days 过滤)
    return df.filter(pl.col("volume") > 0) if asset == "index" else df
