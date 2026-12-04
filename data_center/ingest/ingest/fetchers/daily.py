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
from ingest.normalize import daily_frame, daily_rows, invalid_price_mask, symbol_to_eltdx
from ingest.parallel import bounded_map
from ingest.staging import StageWriter

logger = logging.getLogger(__name__)

_DAILY_MAX_COUNT = 6000  # ≈24 年; 服务端深度不足时在空页自动终止
_FRAME_SYMBOLS = 200  # 每帧聚合的标的数 → StageWriter 的输入粒度
_WORKERS = 12

TABLE = {"stock": "kline_daily", "index": "kline_index_daily", "etf": "kline_etf_daily"}


def _bars_for_window(span_days: int) -> int:
    return max(30, min(_DAILY_MAX_COUNT, int(span_days * 5 / 7) + 20))


# 单只标的坏行占比超过此值 → 整只丢弃, 不做「挑剩下的」。
# 实测 10 只中招的板块指数里, 5 只 100% 坏, 另 5 只 54%~77% 坏。按行挑剩下的
# 是逐日随机散布的几百个假点 —— 图表照样是垃圾, 只是变成了稀疏的垃圾。
MAX_INVALID_ROW_RATIO = 0.5

# 扶摇日K单次窗口硬上限 10 年 (超了 code=1003)。留出闰年余量, 按 3600 天切段。
_FUYAO_SPAN_DAYS = 3600
# 扶摇兜底的最早起点: 服务端 2000 年起才有数据, 早于它的区间返回空。
_FUYAO_EARLIEST = date(1990, 1, 1)


def _fuyao_rows(fy, symbol: str, start_d: date, end_d: date) -> pl.DataFrame:
    """扶摇日K → 契约帧 (只用于补 eltdx 的缺口, 不做主源)。

    单位: 扶摇 ``volume`` 是股, 契约是手 → ÷100 取整; ``turnover`` 元直传。
    ★ 只对**个股**可用 —— 实测指数 ``volume`` 与 eltdx 差 1 万倍量级 (口径不同),
    用它兜底指数等于伪造成交量, 所以调用方只在 stock 资产上启用。
    """
    from datetime import timedelta

    from ingest import fuyao as fy_mod

    rows: list[dict] = []
    cursor = start_d
    while cursor <= end_d:
        chunk_end = min(end_d, cursor + timedelta(days=_FUYAO_SPAN_DAYS - 1))
        for raw in fy.historical_daily(symbol, cursor, chunk_end):
            d = fy_mod.date_of_ms(raw.get("date_ms"))
            if d is None:
                continue
            shares = fy_mod.to_float(raw.get("volume"))
            rows.append({
                "symbol": symbol, "date": d,
                "open": fy_mod.to_float(raw.get("open_price")),
                "high": fy_mod.to_float(raw.get("high_price")),
                "low": fy_mod.to_float(raw.get("low_price")),
                "close": fy_mod.to_float(raw.get("close_price")),
                "volume": None if shares is None else int(shares // 100),
                "amount": fy_mod.to_float(raw.get("turnover")),
            })
        cursor = chunk_end + timedelta(days=1)
    frame = daily_frame(rows, contract.DAILY)
    if frame.is_empty():
        return frame
    # 兜底源也要过同一套判据: 它同样可能给出自相矛盾的行。
    keep = frame.filter(~invalid_price_mask(frame))
    if keep.height < frame.height:
        logger.warning("扶摇日K %s: 丢弃 %d 行自相矛盾记录", symbol, frame.height - keep.height)
    return keep


def _fill_gaps(fy, symbol: str, kept: pl.DataFrame,
               start_d: date, end_d: date) -> pl.DataFrame:
    """用扶摇补 eltdx 缺的日期 (只补缺口, 不覆盖 eltdx 已有的行)。"""
    try:
        filler = _fuyao_rows(fy, symbol, start_d, end_d)
    except Exception as e:  # noqa: BLE001 —— 兜底失败不能拖垮整个同步
        logger.warning("扶摇兜底 %s 失败: %s", symbol, e)
        return kept
    if filler.is_empty():
        return kept
    dates = kept.select("date") if not kept.is_empty() else \
        pl.DataFrame(schema={"date": pl.Date})
    gap = filler.join(dates, on="date", how="anti")
    if gap.is_empty():
        return kept
    logger.warning("日K %s: 扶摇补回 %d 行 eltdx 缺失/坏行", symbol, gap.height)
    return pl.concat([kept, gap], how="vertical_relaxed") if not kept.is_empty() else gap


def _fetch_one(client: ElTdxClient, symbol: str, count: int,
               start_d: date | None, end_d: date,
               fy=None) -> pl.DataFrame:
    try:
        bars = client.kline(symbol_to_eltdx(symbol), period_name="day", count=count)
    except ElTdxError as e:
        # 单票失败上浮: 静默跳过会让「同步成功」掩盖整天缺票。
        # 这里也不走扶摇兜底 —— 取数失败是链路故障, 掩盖它会让上游故障无声无息。
        raise ElTdxError(f"日K {symbol}: {e}") from e
    frame = daily_frame(daily_rows(symbol, bars, start_d, end_d), contract.DAILY)
    if frame.is_empty():
        return frame
    # 上游对极少数标的长期返回错位价 (见 normalize.invalid_price_mask)。
    # 这类行过不了客户端的完整性自检 —— 放行只会让客户端反复「取数 → 判坏 →
    # 拒绝入库」。在中心丢掉: 剩下的是缺数据 (客户端能如实展示), 不是假行情。
    bad = invalid_price_mask(frame)
    dropped = int(bad.sum())
    if not dropped:
        # ponytail: 干净帧不调扶摇 —— 逐只多一次 HTTP 会翻倍日K同步耗时;
        # 等「eltdx 静默少给几天」成为真问题再改成按缺口比例触发。
        return frame
    ratio = dropped / frame.height
    label = "整只丢弃" if ratio > MAX_INVALID_ROW_RATIO else "按行丢弃"
    logger.warning("日K %s: %s %d/%d 行非法 (%.0f%%), 上游数据源自身错误",
                   symbol, label, dropped, frame.height, ratio * 100)
    kept = frame.clear() if ratio > MAX_INVALID_ROW_RATIO else frame.filter(~bad)
    if fy is None:
        return kept
    # 扶摇覆盖不到这只 (ETF / 880 板块指数报 Unknown thscode) 时原样返回,
    # 缺口就是缺口 —— 由调用方如实上报缺数据。
    return _fill_gaps(fy, symbol, kept, start_d or _FUYAO_EARLIEST, end_d)


def sync_daily(
    client: ElTdxClient,
    data_dir,
    universe: dict[str, list[str]],
    *,
    start: date | None = None,
    end: date | None = None,
    fy=None,
) -> dict[str, int]:
    """拉 ``universe = {"stock": [...], "index": [...], "etf": [...]}`` 的日K并落盘。

    ``start`` 缺省 = 上游深度上限 (约 24 年)。
    ``fy`` 是扶摇客户端 (未配 key 时为 None)。给了就只对 **stock** 启用兜底:
    eltdx 判坏或缺失的日子用扶摇补齐 —— 指数/ETF 扶摇覆盖不到 (880 板块指数
    与 ETF 一律 ``Unknown thscode``), 而 ETF 即使有也不能混用 (成交量口径不同)。
    返回 ``{table: 写入分区行数合计}``。
    """
    end_d = end or cn_today()
    count = _bars_for_window((end_d - start).days) if start else _DAILY_MAX_COUNT
    written: dict[str, int] = {}

    todo = [(a, s) for a, s in universe.items() if TABLE.get(a) and s]
    for asset, symbols in todo:
        table = TABLE[asset]
        progress.step(f"日K {asset} ({len(symbols)} 只)")
        fallback = fy if asset == "stock" else None
        writer = StageWriter(data_dir, table)
        try:
            buf: list[pl.DataFrame] = []
            fetched = bounded_map(
                lambda sym, fb=fallback: _fetch_one(client, sym, count, start, end_d, fy=fb),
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
