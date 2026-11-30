"""落盘契约测试: 原子写 / merge-upsert / 分区唯一 / 瞬态目录。

这几条是「数据一致」的机械保证, 不靠眼睛看:
  - 同分区两次写入, 新值覆盖旧值, 老标的保留 (盘中残缺快照不洗掉全天);
  - 内容没变不写文件 (中心才不会白重建快照);
  - 一个分区只有一个 part.parquet (DuckDB 视图注册成本 ∝ 文件数);
  - 瞬态目录以点开头 (中心扫描 date=* 不撞车)。
"""

from __future__ import annotations

from datetime import date, datetime

import polars as pl

from ingest import contract
from ingest.store import TRANSIENT, clear_dir, table_dir, upsert_partition, write_json


def _daily(symbol: str, day: str, close: float) -> pl.DataFrame:
    return contract.conform(pl.DataFrame([{
        "symbol": symbol, "date": date.fromisoformat(day),
        "open": close, "high": close, "low": close, "close": close,
        "volume": 100, "amount": close * 100,
    }]), contract.DAILY)


def test_merge_upsert_keeps_unseen_and_overwrites_seen(tmp_path):
    upsert_partition(tmp_path, "kline_daily", "2026-11-27",
                     pl.concat([_daily("600000.SH", "2026-11-27", 10.0),
                                _daily("000001.SZ", "2026-11-27", 12.0)]))
    # 残缺快照: 只剩一只 → 另一只不能被洗掉
    upsert_partition(tmp_path, "kline_daily", "2026-11-27",
                     _daily("600000.SH", "2026-11-27", 11.0))

    df = pl.read_parquet(tmp_path / "kline_daily" / "date=2026-11-27" / "part.parquet")
    assert df.height == 2, "残缺快照把当天的其他标的洗掉了"
    assert df.filter(pl.col("symbol") == "600000.SH")["close"].to_list() == [11.0]
    assert len(list((tmp_path / "kline_daily" / "date=2026-11-27").glob("*.parquet"))) == 1


def test_no_write_when_identical(tmp_path):
    upsert_partition(tmp_path, "kline_daily", "2026-11-27",
                     _daily("600000.SH", "2026-11-27", 10.0))
    out = tmp_path / "kline_daily" / "date=2026-11-27" / "part.parquet"
    before = out.stat().st_mtime_ns
    upsert_partition(tmp_path, "kline_daily", "2026-11-27",
                     _daily("600000.SH", "2026-11-27", 10.0))
    assert out.stat().st_mtime_ns == before, "内容没变却重写了文件, 中心会白重建一次"


def test_conform_fills_missing_columns_with_typed_nulls(tmp_path):
    df = pl.DataFrame({"symbol": ["600000.SH"], "date": [date(2026, 11, 27)]})
    out = contract.conform(df, contract.DAILY)
    assert out.schema == contract.DAILY, f"列类型不对: {out.schema}"


def test_transient_dirs_are_dot_prefixed(tmp_path):
    for name, rel in TRANSIENT.items():
        assert rel.startswith("."), f"{name} 的目录 {rel!r} 不是点开头"
        assert table_dir(tmp_path, name) == tmp_path / rel


def test_clear_dir_removes_partitions(tmp_path):
    upsert_partition(tmp_path, "intraday_minute", "2026-11-27",
                     contract.conform(pl.DataFrame([{
                         "symbol": "600000.SH",
                         "datetime": datetime(2026, 11, 27, 9, 31, 0),
                         "open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0,
                         "volume": 1.0, "amount": 1.0,
                     }]), contract.MINUTE))
    assert clear_dir(table_dir(tmp_path, "intraday_minute")) == 1
    assert not (tmp_path / ".intraday_minute").exists() or \
        not list((tmp_path / ".intraday_minute").rglob("*.parquet"))


def test_write_json_skips_unchanged(tmp_path):
    out = tmp_path / "trading_calendar.json"
    write_json({"today": "2026-11-29", "is_trading_day": False}, out)
    before = out.stat().st_mtime_ns
    write_json({"today": "2026-11-29", "is_trading_day": False}, out)
    assert out.stat().st_mtime_ns == before, "JSON 内容没变却重写, 中心每轮都会重建"


def test_write_json_rewrites_on_change(tmp_path):
    out = tmp_path / "trading_calendar.json"
    write_json({"today": "2026-11-29", "is_trading_day": False}, out)
    write_json({"today": "2026-11-29", "is_trading_day": True}, out)
    text = out.read_text(encoding="utf-8")
    assert '"is_trading_day":true' in text.replace(" ", "")