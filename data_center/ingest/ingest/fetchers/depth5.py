"""五档日终定版: ``depth5/date=*/part.parquet``。

只落**当日定版** (盘后 16:30 一次), 不落盘中五档 —— 盘中五档由客户端的
depth 通道实时取, 中心不分发。这也是中心 ``/v1/depth5`` 反代 Python 的原因:
那份数据是实时的, 它不在磁盘上。

字段语义 (与 backend ``depth_service._seal_locked`` 逐字对齐, 别自己发明):

  | 列 | 含义 |
  | --- | --- |
  | ``sealed_up`` | 涨停**真封**: 涨停价上卖一为 0。非涨停股为 null |
  | ``sealed_down`` | 跌停真封: 跌停价上买一为 0。非跌停股为 null |
  | ``ask1_vol`` / ``bid1_vol`` | 卖一 / 买一档量 |
  | ``status`` | ``limit_up`` / ``limit_down`` |
  | ``fetched_at`` | 快照时间 (秒级 epoch) |

★ ``sealed_up`` / ``sealed_down`` 是 bool 与 null 混合。不显式给 schema 时
polars 按首行推断, 后续遇到 null 会报 "could not append value"。

★ 涨停/跌停名单来自当日 enriched (``limit_up``/``limit_down`` 列), 不是从这里
反推的 —— 这里只判断「涨停价上还有没有卖单」。
"""

from __future__ import annotations

import logging
import time
from datetime import date

import polars as pl

from ingest import contract
from ingest.client import ElTdxClient, ElTdxError
from ingest.normalize import to_float, symbol_from_eltdx
from ingest.store import upsert_partition

logger = logging.getLogger(__name__)

_DEPTH_BATCH = 100  # eltdx get_depth 单请求上限 100 只


def _limit_sets(data_dir, day: date) -> tuple[set[str], set[str]]:
    """从当日 enriched 分区取涨停/跌停标的。缺分区返回空集 (不封板判定)。"""
    path = data_dir / "kline_daily_enriched" / f"date={day.isoformat()}" / "part.parquet"
    if not path.exists():
        return set(), set()
    try:
        df = pl.read_parquet(path, columns=["symbol", "close", "limit_up", "limit_down"])
    except Exception as e:  # noqa: BLE001
        logger.warning("enriched 分区读取失败, 本轮不判封板: %s", e)
        return set(), set()
    up = set(df.filter(
        pl.col("limit_up").is_not_null() & (pl.col("close") >= pl.col("limit_up"))
    )["symbol"].to_list())
    down = set(df.filter(
        pl.col("limit_down").is_not_null() & (pl.col("close") <= pl.col("limit_down"))
    )["symbol"].to_list())
    return up, down


def sync_depth5(client: ElTdxClient, data_dir, symbols: list[str], day: date) -> int:
    """拉全市场五档 → 当日定版。``symbols`` 应没收窄到「涨停/跌停/全市场」。

    盘后定版取全市场 (5584 只分 56 批), 单批 0.1~0.3s。
    """
    if not symbols:
        return 0
    up_set, down_set = _limit_sets(data_dir, day)
    rows: list[dict] = []
    now_wall = time.time()

    for i in range(0, len(symbols), _DEPTH_BATCH):
        batch = symbols[i:i + _DEPTH_BATCH]
        try:
            records = client.depth([_code(s) for s in batch])
        except ElTdxError as e:
            # 单批失败不拖垮整轮: 定版可以有缺票, 但必须留日志可查。
            logger.warning("depth5 批次 %d 失败 (缺 %d 只): %s", i // _DEPTH_BATCH, len(batch), e)
            continue
        for rec in records:
            sym = symbol_from_eltdx(getattr(rec, "full_code", "") or "")
            if sym is None:
                continue
            asks = getattr(rec, "sell_levels", None) or []
            bids = getattr(rec, "buy_levels", None) or []
            ask1 = to_float(getattr(asks[0], "volume", None)) if asks else None
            bid1 = to_float(getattr(bids[0], "volume", None)) if bids else None
            ts = getattr(rec, "timestamp", None)
            fetched = (ts / 1000.0) if isinstance(ts, (int, float)) and ts else now_wall
            rows.append({
                "symbol": sym,
                # 涨停真封 = 涨停价上卖一为 0; 非涨停股不判 (null)
                "sealed_up": (ask1 == 0) if sym in up_set and ask1 is not None else None,
                "sealed_down": (bid1 == 0) if sym in down_set and bid1 is not None else None,
                "ask1_vol": int(ask1) if ask1 is not None else None,
                "bid1_vol": int(bid1) if bid1 is not None else None,
                "status": "limit_down" if sym in down_set and sym not in up_set else "limit_up",
                "fetched_at": fetched,
            })

    if not rows:
        logger.warning("depth5 定版无有效行, 跳过落盘")
        return 0
    df = contract.conform(pl.DataFrame(rows), contract.DEPTH5)
    n = upsert_partition(data_dir, "depth5", day.isoformat(), df)
    logger.info("depth5 定版: %d 行 (涨停 %d / 跌停 %d)", n, len(up_set), len(down_set))
    return n


def _code(symbol: str) -> str:
    from ingest.normalize import symbol_to_eltdx

    return symbol_to_eltdx(symbol)