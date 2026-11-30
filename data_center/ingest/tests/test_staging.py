"""StageWriter: 按日分桶 → 每日期只 merge 一次 → staging 清干净。

回归自两次真实踩坑:
  1. ``partition_by`` 只认列名, 传 Expr 会 TypeError —— 分钟帧走的就是
     ``datetime → date`` 那条分支, 一写就炸。
  2. 逐批 ``upsert_partition`` 每次读回整份旧分区, 读写放大 14 倍;
     StageWriter 存在的唯一理由就是把这个次数压到「每个日期一次」。
"""

from __future__ import annotations

from datetime import datetime

import polars as pl
import pytest

from ingest import contract
from ingest.staging import StageWriter


def _minute(symbol: str, day: str, close: float) -> pl.DataFrame:
    rows = [{
        "symbol": symbol,
        "datetime": datetime.fromisoformat(f"{day} 09:3{m}:00"),
        "open": close, "high": close, "low": close, "close": close,
        "volume": 10.0, "amount": close * 10,
    } for m in range(2)]
    return contract.conform(pl.DataFrame(rows), contract.MINUTE)


def _daily(symbol: str, day: str, close: float) -> pl.DataFrame:
    return contract.conform(pl.DataFrame([{
        "symbol": symbol, "date": datetime.fromisoformat(day).date(),
        "open": close, "high": close, "low": close, "close": close,
        "volume": 100, "amount": close * 100,
    }]), contract.DAILY)


@pytest.mark.parametrize("table,frame,rows_per_day", [
    ("kline_minute", _minute, 2),      # 每天两根分钟 bar
    ("kline_etf_minute", _minute, 2),
    ("kline_daily", _daily, 1),        # 每天一根日K
])
def test_commit_splits_by_date_and_cleans_staging(tmp_path, table, frame, rows_per_day):
    writer = StageWriter(tmp_path, table)
    writer.add(frame("600519.SH", "2026-11-26", 1700.0))
    writer.add(frame("600519.SH", "2026-11-27", 1710.0))
    n = writer.commit()

    assert n == 2 * rows_per_day, f"应写 2 天 × {rows_per_day} 行, 实际 {n}"
    for ds, close in (("2026-11-26", 1700.0), ("2026-11-27", 1710.0)):
        part = tmp_path / table / f"date={ds}" / "part.parquet"
        assert part.exists(), f"{ds} 分区没落盘"
        df = pl.read_parquet(part)
        schema = contract.MINUTE if "minute" in table else contract.DAILY
        assert df.schema == schema, "分区列契约必须干净"
        assert df["close"].to_list() == [close] * rows_per_day
    assert not (tmp_path / table / ".staging").exists(), "staging 必须清干净"


def test_commit_merges_existing_partition_instead_of_overwriting(tmp_path):
    """老行保留、新行覆盖 —— 这是 upsert 语义, 不能被 staging 弄丢。"""
    first = StageWriter(tmp_path, "kline_daily")
    first.add(_daily("600519.SH", "2026-11-26", 1700.0))
    first.add(_daily("000001.SZ", "2026-11-26", 11.0))
    first.commit()

    second = StageWriter(tmp_path, "kline_daily")
    second.add(_daily("600519.SH", "2026-11-26", 1750.0))  # 同键新值
    second.commit()

    df = pl.read_parquet(tmp_path / "kline_daily" / "date=2026-11-26" / "part.parquet")
    by_symbol = dict(zip(df["symbol"].to_list(), df["close"].to_list()))
    assert by_symbol == {"600519.SH": 1750.0, "000001.SZ": 11.0}


def test_chunk_overflow_flushes_to_staging_then_commit(tmp_path):
    """攒满 batch_rows 先落分数个 staging 文件; 提交时仍只 merge 一次。"""
    writer = StageWriter(tmp_path, "kline_daily", batch_rows=2)
    for i in range(5):
        writer.add(_daily(f"60000{i}.SH", "2026-11-26", 10.0 + i))

    staged = list((tmp_path / "kline_daily" / ".staging").glob("*/date=2026-11-26/*.parquet"))
    assert len(staged) >= 2, "超过 batch_rows 却没落 staging 文件"

    assert writer.commit() == 5
    df = pl.read_parquet(tmp_path / "kline_daily" / "date=2026-11-26" / "part.parquet")
    assert df.height == 5
    assert not (tmp_path / "kline_daily" / ".staging").exists()


def test_close_without_commit_leaves_no_trace(tmp_path):
    """取数失败时 close() 丢弃 staging, 正式分区不受影响。"""
    writer = StageWriter(tmp_path, "kline_daily")
    writer.add(_daily("600519.SH", "2026-11-26", 1700.0))
    writer.close()
    assert not (tmp_path / "kline_daily").exists() or not any(
        (tmp_path / "kline_daily").glob("date=*"))
