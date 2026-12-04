"""市场统计 / 涨跌停价 / 资金流 —— 三张 eltdx 汇总表。

三张表性质不同, 所以要分开看:

  - ``market_stat``  **只能取当下**, 无 trade_date 参数。价值就是「从今天开始攒」。
  - ``price_limit``  **带 trade_date**, 唯一能回填历史的。涨停判定从此有权威源。
  - ``money_flow``   上游只留最近 60 天, 不每日落盘就永久丢 —— 三张里唯一有时间
                     紧迫性的。

共同点: 都是整市场量级(或逐只全市场), 都是**按日落一个分区**。写入走
``upsert_partition``, 重跑同一天是幂等的。
"""

from __future__ import annotations

import logging
from datetime import date

import polars as pl

from ingest import contract, progress
from ingest.client import ElTdxClient
from ingest.clock import cn_today
from ingest.normalize import symbol_from_eltdx, symbol_to_eltdx
from ingest.store import upsert_partition

logger = logging.getLogger(__name__)

_BATCH = 200

# 上游给真实涨跌停价的最早交易日 (2026-12-03 实测)。只用在日志里解释空壳行,
# 判定交给 pre_close is None —— 不写死日期, 免得上游哪天延长了历史反而被我们拒。
EARLIEST_HINT = "2023-08-16"


def sync_market_stat(client: ElTdxClient, data_dir, day: date | None = None) -> int:
    """整市场当日统计 → ``market_stat/date=<今天>``。一行。

    ★ 上游没有 trade_date 参数, 永远返回「当下」。所以分区一律用 ``cn_today()``,
    **不接受**调用方指定的历史日期 —— 否则会把今天的数据写成历史那天的,
    而且是静默错。``day`` 只用于校验: 与今天不同就拒绝。
    """
    today = cn_today()
    if day is not None and day != today:
        raise ValueError(
            f"market_stat 只能取当日 (上游无 trade_date 参数), 请求 {day} / 今天 {today}"
        )
    day = today
    progress.step("市场统计")
    stat = client.market_stat()
    row = {
        "date": day,
        "up_count": getattr(stat, "up_count", None),
        "down_count": getattr(stat, "down_count", None),
        "neutral_count": getattr(stat, "neutral_count", None),
        "suspended_count": getattr(stat, "suspended_count", None),
        "total_count": getattr(stat, "total_count", None),
        "limit_up_count": getattr(stat, "limit_up_count", None),
        "limit_down_count": getattr(stat, "limit_down_count", None),
        "total_amount": getattr(stat, "total_amount", None),
        "total_volume": getattr(stat, "total_volume", None),
        "total_market_cap": getattr(stat, "total_market_cap", None),
    }
    df = contract.conform(pl.DataFrame([row]), contract.MARKET_STAT)
    return upsert_partition(data_dir, "market_stat", day.isoformat(), df)


def sync_price_limit(
    client: ElTdxClient, data_dir, symbols: list[str], day: date | None = None,
) -> int:
    """指定交易日的涨跌停价 → ``price_limit/date=<day>``。

    这是唯一能回填历史的新数据源: 上游按 trade_date 给, 但**只对 2023-08-16
    及之后**返回真实价格, 更早全是空壳行 (见下方过滤)。``symbols`` 是全市场
    代码 (契约符号), 内部切成 200 一只批量拉。
    """
    day = day or cn_today()
    codes = [symbol_to_eltdx(s) for s in symbols if s]
    if not codes:
        logger.warning("涨跌停价: 标的列表为空, 跳过 %s", day)
        return 0
    progress.step(f"涨跌停价 {day} ({len(codes)} 只)")
    rows: list[dict] = []
    missing = 0
    for i in range(0, len(codes), _BATCH):
        batch = codes[i:i + _BATCH]
        for rec in client.daily_price_limits(batch, trade_date=day):
            sym = symbol_from_eltdx(getattr(rec, "full_code", "") or "")
            if sym is None:
                continue
            pre_close = getattr(rec, "pre_close", None)
            limit_up = getattr(rec, "limit_up_price", None)
            # ★ 空壳行不落盘: 上游对早于 2023-08-16 的日期返回
            # pre_close=None / limit_up=None 但 limit_rule 照填, status 是
            # 'missing_pre_close'。写进去会让「有这一行」看起来像「这一天有数据」,
            # 前端画出来是空白 —— 宁可没有行, 也不留语义不明的行。
            if pre_close is None or limit_up is None:
                missing += 1
                continue
            rows.append({
                "symbol": sym,
                "trade_date": getattr(rec, "trade_date", None) or day,
                "pre_close": pre_close,
                "limit_up": limit_up,
                "limit_down": getattr(rec, "limit_down_price", None),
                "limit_ratio_pct": getattr(rec, "limit_ratio_pct", None),
                "limit_rule": getattr(rec, "limit_rule", None),
                "limit_status": getattr(rec, "limit_status", None),
                "pre_close_source": getattr(rec, "pre_close_source", None),
            })
    if missing:
        logger.warning(
            "涨跌停价 %s: 丢弃 %d 行空壳 (上游 pre_close/limit_up 为 None, "
            "通常是早于 %s 的日期或当日未成交)", day, missing, EARLIEST_HINT,
        )
    if not rows:
        logger.warning("涨跌停价 %s: 上游无返回, 跳过本轮", day)
        return 0
    df = contract.conform(pl.DataFrame(rows), contract.PRICE_LIMIT)
    return upsert_partition(data_dir, "price_limit", day.isoformat(), df)


def sync_money_flow(
    client: ElTdxClient, data_dir, symbols: list[str], day: date | None = None,
) -> int:
    """全市场当日资金流 → ``money_flow/date=<day>``。

    ★ 上游只保留最近 60 天。断一天就永久少一天, 没有回补途径。
    ``money_flow.daily`` 一次可传一批, 内部已做分块并发。
    """
    day = day or cn_today()
    codes = [symbol_to_eltdx(s) for s in symbols if s]
    if not codes:
        logger.warning("资金流: 标的列表为空, 跳过 %s", day)
        return 0
    progress.step(f"资金流 {day} ({len(codes)} 只)")
    rows: list[dict] = []
    for i in range(0, len(codes), _BATCH):
        for blk in client.money_flow_daily(codes[i:i + _BATCH]):
            sym = symbol_from_eltdx(getattr(blk, "full_code", "") or "")
            if sym is None:
                continue
            recs = list(getattr(blk, "records", ()) or ())
            if not recs:
                continue
            r = recs[0]  # 单条 block 只带当日一行
            # ★ 分区键用上游返回的日期, 不用传入的 day: ``money_flow.daily``
            # 没有 trade_date 参数, 永远返回「当下」—— 传 12-02 而实际拿到 12-03
            # 时, 按 day 落盘会把 12-03 的数据写成 12-02 的。日常调度两者相同,
            # 但这个函数的签名允许传历史日, 必须让磁盘跟上真实数据日期。
            rdate = getattr(r, "date", None) or day
            if rdate != day:
                logger.warning("资金流: 上游返回 %s 而请求 %s (上游只给当日), 按实际日期落盘",
                               rdate, day)
            rows.append({
                "symbol": sym,
                "date": rdate,
                "total_amount": getattr(r, "total_amount", None),
                "main_net": getattr(r, "main_net", None),
                "main_ratio": getattr(r, "main_ratio", None),
                "main_buy_net": getattr(r, "main_buy_net", None),
                "main_buy_ratio": getattr(r, "main_buy_ratio", None),
                "super_large_net": getattr(r, "main_super_large_net", None),
                "large_net": getattr(r, "main_large_net", None),
                "medium_net": getattr(r, "main_medium_net", None),
                "small_net": getattr(r, "main_small_net", None),
                "main_buy_super_large_net": getattr(r, "main_buy_super_large_net", None),
                "main_buy_large_net": getattr(r, "main_buy_large_net", None),
                "main_buy_medium_net": getattr(r, "main_buy_medium_net", None),
                "main_buy_small_net": getattr(r, "main_buy_small_net", None),
            })
    if not rows:
        logger.warning("资金流 %s: 上游无返回, 跳过本轮", day)
        return 0
    df = contract.conform(pl.DataFrame(rows), contract.MONEY_FLOW)
    # 分区按数据实际日期: 保证分区名与 date 列永远一致 (上面已保证同批同日)。
    actual = df["date"][0]
    return upsert_partition(data_dir, "money_flow", actual.isoformat(), df)
