"""除权因子 fetcher: 除权事件 → 单事件比值 → adj_factor{,_etf}/all.parquet。

链: eltdx ``capital_changes`` (每 10 股口径) → ÷10 成每股 → 配当日日K前收 →
``ex_factor.factor_rows`` (交易所公式 + 涨跌停自检) → 单事件因子。

★ 必须**先于**日K之后的客户端复权投影拉取: 客户端 ``indicators.pipeline``
用这份因子链算前复权。因子缺失 = 复权价错 = 回测结果全错。

★ 单事件比值, 不是累积链。累积由客户端 ``indicators.pipeline._apply_adj_factor``
构建。这里写累积就是双重复权。
"""

from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta

import polars as pl

from ingest import contract, ex_factor
from ingest.client import ElTdxClient, ElTdxError
from ingest.clock import cn_today
from ingest.normalize import to_float
from ingest.store import write_single

logger = logging.getLogger(__name__)

_ADJ_BACKDAYS = 30   # 找「除权日前收盘」的回看天数 (容忍长期停牌)
_ADJ_FUTURE_DAYS = 15  # 未来已公告事件窗口
_DAILY_MAX_COUNT = 6000  # eltdx 日K深度上限 (≈24 年), 与 daily.py 同值
_WORKERS = 12

# (符号, 事件日期) → 契约行
# c1..c4 是 eltdx 匿名列, 语义靠实测: c1=每10股派息(元), c2=配股价(元/股),
# c3=每10股送转(股), c4=每10股配股(股)。反过来会让全部历史因子被涨跌停自检剔除。
_TABLE = {"stock": ("adj_factor", "all.parquet"), "etf": ("adj_factor_etf", "all.parquet")}


def _events(client: ElTdxClient, full_code: str) -> list[dict]:
    """capital_changes → 每股口径事件 [{date, dividend, bonus, allot, allot_price}]。"""
    out: list[dict] = []
    for rec in client.capital_changes(full_code):
        # category 1 = 除权除息; 其余(送配股说明等)不进因子
        try:
            if int(rec.category_raw) != 1 or rec.date is None:
                continue
        except (TypeError, ValueError, AttributeError):
            continue
        # 每 10 股口径 → 每股; 配股价除外 (已是元/股)
        out.append({
            "date": rec.date,
            "dividend": (to_float(rec.c1_value) or 0.0) / 10.0,
            "bonus": (to_float(rec.c3_value) or 0.0) / 10.0,
            "allot": (to_float(rec.c4_value) or 0.0) / 10.0,
            "allot_price": to_float(rec.c2_value),
        })
    return out


def _closes(client: ElTdxClient, full_code: str, count: int) -> dict[date, float]:
    """日K收盘序列 (原始价), 用于取除权日前收与涨跌停自检。"""
    out: dict[date, float] = {}
    for bar in client.kline(full_code, period_name="day", count=count):
        t = getattr(bar, "time", None)
        d = t.date() if hasattr(t, "date") else None
        c = to_float(getattr(bar, "close", None))
        if d is not None and c is not None:
            out[d] = c
    return out


def _fetch_one(client: ElTdxClient, symbol: str) -> list[dict]:
    """单标的全部除权事件 → 因子行。

    日K只拉「最早事件前回看 30 天」那么深, 而不是固定根数: 固定 720 根会把
    三年前的除权全判成「日K未覆盖」丢掉, 而拉满 6000 根又让每只票都为
    一次 2010 年的分红付 24 年数据。事件本身很便宜, 先取事件再定量。
    """
    from ingest.normalize import symbol_to_eltdx

    code = symbol_to_eltdx(symbol)
    try:
        events = _events(client, code)
        if not events:
            return []
        end_d = cn_today()
        earliest = min(ev["date"] for ev in events) - timedelta(days=_ADJ_BACKDAYS)
        count = _bars_for_window((end_d - earliest).days)
        closes = _closes(client, code, count)
    except ElTdxError as e:
        logger.warning("除权因子 %s 拉取失败: %s", symbol, e)
        return []
    return ex_factor.factor_rows(symbol, events, closes, None, end_d,
                                 future_days=_ADJ_FUTURE_DAYS)


def sync_adj_factor(client: ElTdxClient, data_dir, universe: dict[str, list[str]]) -> dict[str, int]:
    """``universe = {"stock": [...], "etf": [...]}`` → 单文件因子表。

    每次全量重算 (单事件因子只由事件本身决定, 幂等; 2 万行量级成本可忽略)。
    """
    written: dict[str, int] = {}
    for asset, symbols in universe.items():
        spec = _TABLE.get(asset)
        if spec is None or not symbols:
            continue
        table, filename = spec
        rows: list[dict] = []
        with ThreadPoolExecutor(max_workers=_WORKERS) as ex:
            for part in ex.map(lambda s: _fetch_one(client, s), symbols):
                rows.extend(part)
        df = contract.conform(
            pl.DataFrame(rows, schema=contract.ADJ) if rows else pl.DataFrame(),
            contract.ADJ,
        ).drop_nulls(["symbol", "trade_date", "ex_factor"])
        write_single(data_dir, table, filename, df.sort(["symbol", "trade_date"]))
        written[table] = df.height
        logger.info("adj_factor %s: %d 条 (标的 %d 只)", asset, df.height, len(symbols))
    return written


def _bars_for_window(span_days: int) -> int:
    """自然日跨度 → 日K根数 (交易日 ≈自然日×5/7, 加停牌冗余, 封顶上游深度)。"""
    return max(30, min(_DAILY_MAX_COUNT, int(span_days * 5 / 7) + 20))