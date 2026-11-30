"""分钟落盘: 历史回补必须按 datetime 的日期分到对应分区。

回归自一次真实踩坑: polars 的 ``partition_by`` 只认列名, 传 Expr 会
``TypeError: 'Expr' object is not an instance of 'str'`` —— 分钟历史回补整段失败。
现在分区由 ``staging.StageWriter`` 统一负责, 这里断言端到端落到对的目录、列契约干净。
"""

from __future__ import annotations

from datetime import datetime

import polars as pl
import pytest

from ingest import contract
from ingest.staging import StageWriter


def _frame(symbol: str, day: str, close: float) -> pl.DataFrame:
    rows = [{
        "symbol": symbol,
        "datetime": datetime.fromisoformat(f"{day} 09:3{m}:00"),
        "open": close, "high": close, "low": close, "close": close,
        "volume": 10.0, "amount": close * 10,
    } for m in range(2)]
    return contract.conform(pl.DataFrame(rows), contract.MINUTE)


@pytest.mark.parametrize("table", ["kline_minute", "kline_etf_minute"])
def test_history_partitions_by_date(tmp_path, table):
    writer = StageWriter(tmp_path, table)
    writer.add(_frame("600519.SH", "2026-11-26", 1700.0))
    writer.add(_frame("600519.SH", "2026-11-27", 1710.0))
    n = writer.commit()
    assert n == 4, f"应写 2 天 × 2 行 = 4 行, 实际 {n}"
    d26 = tmp_path / table / "date=2026-11-26" / "part.parquet"
    d27 = tmp_path / table / "date=2026-11-27" / "part.parquet"
    assert d26.exists() and d27.exists(), "两天的分区都要落盘"
    assert pl.read_parquet(d26).schema == contract.MINUTE, "分区列契约必须干净"
    assert pl.read_parquet(d27)["close"].to_list() == [1710.0, 1710.0]
