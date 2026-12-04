"""标的维表 fetcher: 股票 13 列 / 指数与 ETF 4 列。

★ 维表合并语义 (指数/ETF) 不是覆盖: 源的代码表不稳定 (实测指数从 607 掉到
100), 整表覆盖会把已知指数删掉 —— 维表同时是日K同步的标的全集, 删了就不再
刷新, 历史行情还在但取不到名称。这里的 upsert 已按 symbol 保留旧行。

★ 股票维表的 share 字段 (total/float_shares) 客户端会自己从 enriched 换手率
反推补齐; ingest 只搬上游真给的值, 拿不到就留 null —— **不许补 0**。
「源里没有」和「值为 0」在客户端是两种语义 (price_limits.is_no_limit_day)。
"""

from __future__ import annotations

import logging

import polars as pl

from ingest import contract, progress
from ingest.client import ElTdxClient
from ingest.clock import cn_today
from ingest.normalize import symbol_from_eltdx, to_float
from ingest.store import write_single

logger = logging.getLogger(__name__)

_CORE_INDEX_NAMES = {
    "000001.SH": "上证指数",
    "399001.SZ": "深证成指",
    "399006.SZ": "创业板指",
}

# 通达信把「涨跌家数 / 停板家数」这类**统计量**塞进了指数号段 880xxx, OHLC 里装的
# 其实是家数而不是价格 (880005 涨跌家数: open=1959 high=5583 low=186 close=3431)。
# 它们数学上自洽, 过得了完整性判据, 但画出来的 K 线是垃圾 —— 家数不是价格。
#
# 实测 2026-12-03 全量 1678 只指数按「振幅中位数」分档: **1668 只 < 1.5**,
# 只有下面 10 只 ≥ 21.8 (最高 880036 创业停板的 600 倍), 分离度极大, 不会误伤。
# 同号段的 880001 总市值 / 880003 平均股价 / 880008 全Ａ等权 等振幅恒为 1.0x,
# 是规整的价格序列, 不在排除之列。
#
# ★ 为什么不用名称判定: ingest 走的 eltdx 拿不到指数名称 —— ``codes.all_indices()``
# 只有代码, ``quotes.get_snapshots()`` / ``helpers.full_quotes()`` 的 ``name`` 恒为
# None, ``helpers.board_quotes()`` 的 427 条记录里这 10 个一个都没有 (里面只有
# 880081/880082/880556/880699/880874 五个别的指标)。名称只有 easytdx 的
# MAC 报价通道能拿到, 为它多引一条上游不值得。
STAT_INDEX_EXCLUDE = frozenset({
    "880005.SH",  # 涨跌家数
    "880006.SH",  # 停板家数
    "880015.SH",  # 主板涨跌
    "880016.SH",  # 主板停板
    "880035.SH",  # 创业涨跌
    "880036.SH",  # 创业停板
    "880045.SH",  # 科创涨跌
    "880046.SH",  # 科创停板
    "880075.SH",  # 北证涨跌
    "880076.SH",  # 北证停板
})


def sync_stock_instruments(client: ElTdxClient, data_dir) -> int:
    """股票维表。eltdx 只有 rank_snapshot 一处能拿到全市场名称+代码。

    ST / 停牌标记不进 parquet (parquet 里没有这一列, 加了就改契约); 客户端
    需要这两项时走 provider 的 ext, 不是读维表。
    """
    rows: list[dict] = []
    seen: set[str] = set()
    progress.step(f"股票维表 ({len(client.all_stocks())} 只待取)")
    for rec in client.rank_snapshot():
        sym = symbol_from_eltdx(getattr(rec, "full_code", "") or "")
        if sym is None or sym in seen:
            continue
        seen.add(sym)
        price = to_float(getattr(rec, "last_price", None))
        if price is None or price <= 0:
            continue  # 停牌/未上市快照 OHLC 全 0, 不进维表
        rows.append(_stock_row(sym, getattr(rec, "name", None)))

    if not rows:
        logger.warning("股票维表为空 (rank_snapshot 无有效行), 跳过本轮")
        return 0
    df = contract.conform(pl.DataFrame(rows), contract.INSTRUMENTS)
    write_single(data_dir, "instruments", "instruments.parquet", df.sort("symbol"))
    logger.info("instruments: %d 只", df.height)
    return df.height


def _stock_row(symbol: str, name: str | None) -> dict:
    code, _, exch = symbol.partition(".")
    return {
        "symbol": symbol, "name": name or None, "code": code,
        "exchange": exch, "region": "CN", "type": "stock",
        "listing_date": None, "total_shares": None, "float_shares": None,
        "tick_size": None,
        "as_of": cn_today(),
    }


def sync_index_instruments(client: ElTdxClient, data_dir) -> int:
    """指数维表 4 列。代码表无名称 → 名称留 null, 客户端合并时保留旧值。

    ``STAT_INDEX_EXCLUDE`` 里的统计量在这里就剔掉: 维表同时是日K同步的标的全集,
    源头上不收录, 后面的日K/分钟就不会去取, 也不会向客户端分发「家数当价格」。
    """
    progress.step("指数维表")
    symbols = [s for s in _dedupe(client.index_codes()) if s not in STAT_INDEX_EXCLUDE]
    rows = [_slim_row(sym, None, "index") for sym in symbols]
    has = {r["symbol"] for r in rows}
    for sym, name in _CORE_INDEX_NAMES.items():
        if sym not in has:
            rows.append(_slim_row(sym, name, "index"))
    return _write_slim(data_dir, "instruments_index", rows)


def sync_etf_instruments(client: ElTdxClient, data_dir) -> int:
    progress.step("ETF 维表")
    return _write_slim(
        data_dir, "instruments_etf",
        [_slim_row(s, None, "etf") for s in _dedupe(client.etf_codes())],
    )


def _dedupe(full_codes: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for fc in full_codes or ():
        sym = symbol_from_eltdx(fc)
        if sym and sym not in seen:
            seen.add(sym)
            out.append(sym)
    return out


def _slim_row(symbol: str, name: str | None, asset_type: str) -> dict:
    return {
        "symbol": symbol, "name": name,
        "code": symbol.split(".")[0],
        "asset_type": asset_type,
    }


def _write_slim(data_dir, table: str, rows: list[dict]) -> int:
    if not rows:
        logger.warning("%s 维表为空, 跳过本轮", table)
        return 0
    df = contract.conform(pl.DataFrame(rows), contract.INSTRUMENTS_SLIM)
    # 与既有维表合并: 新行覆盖, 缺失名保留旧名 (源漏名字段时不许抹成 null)
    out = data_dir / table / f"{table}.parquet"
    if out.exists():
        try:
            old = pl.read_parquet(out)
            # 合并前先剔掉黑名单: 只过滤新行不够 —— 旧维表里的脏标的一直「保留旧行」,
            # 而维表就是日K的标的全集, 删不掉就不再刷新, 却也不会停止取数。
            if table == "instruments_index" and "symbol" in old.columns:
                old = old.filter(~pl.col("symbol").is_in(STAT_INDEX_EXCLUDE))
            df = (
                pl.concat([old, df], how="diagonal_relaxed")
                .unique(subset=["symbol"], keep="last")
                .sort("symbol")
            )
        except Exception as e:  # noqa: BLE001
            logger.warning("%s 旧维表读取失败, 本轮以新数据覆盖: %s", table, e)
    write_single(data_dir, table, f"{table}.parquet", df)
    logger.info("%s: %d 只", table, df.height)
    return df.height