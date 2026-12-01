"""历史股本表 fetcher: eltdx 股本变迁 (0x000f) → data/financials/shares/part.parquet。

★ 扶摇无股本接口 (financial.py 里有说明), 这张表只能走 eltdx。否则客户端的
  「股本」页与历史换手率/市值/PE 的分母长期为空。

数据来源: ``capital_changes`` 的股本类事件 (category 2/3/5/7/8/9/10)。
每条事件的 ``c3_value`` = 事件生效后的**流通股本**, ``c4_value`` = **总股本**,
单位股, 且已是累计快照而非增量 (全市场逐只取最后一次事件与 ``finance_batch``
当前股本核对: 5572/5581 精确吻合, 其余 9 只差异全部来自尚未生效的未来解禁
事件 —— 已按生效日过滤)。

★ 排除的类别:
  cat 6 (增发新股) —— c3 是本次发行数量而非累计股本, 混进来会造出错误股本;
  cat 1 (除权除息) / 11–15 (扩缩股/权证/重整, 比例或权证口径) —— 不是股本数量。

★ 列口径 (与 backend ``share_capital`` / 旧客户端股本表逐列一致):
  symbol / period_end / announce_date / float_shares / total_shares。
  period_end 与 announce_date 都取事件生效日 —— 股本从该日起可用, 客户端
  ``apply_historical_float_shares`` 的 join_asof 据此回填历史换手/市值。
"""

from __future__ import annotations

import logging
from datetime import date

import polars as pl

from ingest import progress
from ingest.client import ElTdxClient
from ingest.clock import cn_today
from ingest.normalize import symbol_from_eltdx, symbol_to_eltdx, to_float
from ingest.store import atomic_write_parquet

logger = logging.getLogger(__name__)

# 股本数量类事件: c3=流通股本, c4=总股本, 均为事件生效后的累计股数
_SHARE_CATEGORIES = frozenset({2, 3, 5, 7, 8, 9, 10})

# 一个批次多少只。eltdx 默认 75; 每只只回十几条记录, 200 一批全市场 ≈ 20s。
_BATCH_SIZE = 200

_SCHEMA = {
    "symbol": pl.String,
    "period_end": pl.String,
    "announce_date": pl.String,
    "float_shares": pl.Float64,
    "total_shares": pl.Float64,
}


def sync_shares(
    client: ElTdxClient, data_dir, symbols: list[str], today: date | None = None,
) -> dict[str, int]:
    """全市场股本变迁 → 历史股本表。返回 {table: rows}。"""
    today = today or cn_today()
    valid = [
        sym for sym in symbols
        if _parsable(sym)
    ]
    if not valid:
        logger.warning("shares skipped: 无可解析标的")
        return {"shares": 0}

    progress.step(f"股本 ({len(valid)} 只)")
    blocks = client.capital_changes_batch(valid, batch_size=_BATCH_SIZE)
    rows: list[dict] = []
    for block in blocks:
        symbol = symbol_from_eltdx(block.full_code)
        if symbol is None:
            continue
        rows.extend(_share_rows(symbol, block.records, today))

    df = _frame(rows)
    out = data_dir / "financials" / "shares" / "part.parquet"
    if df.is_empty():
        logger.warning("shares: 无有效股本事件")
        return {"shares": 0}

    # 内容未变不动 mtime (中心按 mtime 判断重读); 同一份全市场历史每天重算结果一致。
    if out.exists():
        try:
            if pl.read_parquet(out).equals(df):
                return {"shares": df.height}
        except Exception:  # noqa: BLE001
            pass
    atomic_write_parquet(df, out)
    logger.info("shares: %d 行 / %d 只", df.height, df["symbol"].n_unique())
    return {"shares": df.height}


def _parsable(symbol: str) -> bool:
    try:
        symbol_to_eltdx(symbol)
        return True
    except ValueError:
        return False


def _share_rows(symbol: str, records, today: date) -> list[dict]:
    """单只标的的股本类事件 → 契约行。未来解禁/上市事件尚未生效, 丢弃。"""
    out: list[dict] = []
    for rec in records:
        if rec.category_raw not in _SHARE_CATEGORIES:
            continue
        event_date = rec.date
        if event_date is None or event_date > today:
            continue
        float_shares = to_float(rec.c3_value)
        total_shares = to_float(rec.c4_value)
        if not float_shares and not total_shares:
            continue
        day = event_date.isoformat()
        out.append({
            "symbol": symbol,
            "period_end": day,
            "announce_date": day,
            "float_shares": float_shares,
            "total_shares": total_shares,
        })
    return out


def _frame(rows: list[dict]) -> pl.DataFrame:
    """行 → 定型帧: 同 (symbol, period_end) 取最后一条 (累计口径的终态)。"""
    if not rows:
        return pl.DataFrame(schema=_SCHEMA)
    return (
        pl.DataFrame(rows, schema=_SCHEMA)
        .filter((pl.col("float_shares") > 0) | (pl.col("total_shares") > 0))
        .unique(subset=["symbol", "period_end"], keep="last")
        .sort(["symbol", "period_end"])
    )