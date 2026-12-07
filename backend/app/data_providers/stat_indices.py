"""通达信 880 号段里的「统计量」—— 不是指数, 不进标的池。

eltdx 把 880005 涨跌家数 / 880006 停板家数 等 10 个**统计量**塞在 880 指数号段,
OHLC 装的是家数而不是价格 (如 ``open=8 high=74 low=7 close=68``)。这些行数学上
有时自洽 (能过完整性判据), 有时自相矛盾 (``low > close``, 被自检判坏), 但两
种情况都是垃圾行情。中心 ingest 已有两道防线 (``STAT_INDEX_EXCLUDE`` 不再收录
+ ``purge`` 清历史行), 但历史存量与客户端 merge-upsert 的维表仍会把它们带回来。

客户端这一份是第三道防线: 维表落盘前剔除, 使 880xxx 永远进不了指数池 ——
不进池 = 不同步日K = 不自检 = 不登记异常 = 修补死循环的源头消失。

清单必须与中心 ``data_center/ingest/ingest/fetchers/instruments.py`` 的
``STAT_INDEX_EXCLUDE`` 保持一致 (测试锁住)。
"""
from __future__ import annotations

STAT_INDEX_SYMBOLS: frozenset[str] = frozenset({
    "880005.SH",  # 涨跌家数
    "880006.SH",  # 停板家数
    "880015.SH",
    "880016.SH",
    "880035.SH",
    "880036.SH",
    "880045.SH",
    "880046.SH",
    "880075.SH",
    "880076.SH",
})


def is_stat_index(symbol: str | None) -> bool:
    return symbol is not None and symbol.strip() in STAT_INDEX_SYMBOLS
