"""三张 eltdx 汇总表: 落盘契约 + 幂等 + 空输入不写盘。

用假 client 而不是真上游 —— 上游是网络依赖, 测试要能离线跑且确定。
假对象只带真 API 用到的属性名, 属性名漂移会在这里立刻炸出来。
"""

from __future__ import annotations

from datetime import date
from types import SimpleNamespace

import polars as pl
import pytest

from ingest import contract
from ingest.clock import cn_today
from ingest.fetchers import market_extra

DAY = date(2026, 12, 2)
TODAY = cn_today()  # market_stat 只能写今天


class _FakeClient:
    def __init__(self, *, stat=None, limits=None, flows=None):
        self._stat = stat
        self._limits = limits or []
        self._flows = flows or []

    def market_stat(self):
        return SimpleNamespace(**(self._stat or {}))

    def daily_price_limits(self, codes, *, trade_date):
        return self._limits

    def money_flow_daily(self, codes, *, batch_size=75):
        return self._flows


class _Limit:
    def __init__(self, code, **kw):
        self.full_code = code
        self.trade_date = kw.get("trade_date", DAY)
        self.pre_close = kw.get("pre_close", 10.0)
        self.limit_up_price = kw.get("limit_up_price", 11.0)
        self.limit_down_price = kw.get("limit_down_price", 9.0)
        self.limit_ratio_pct = kw.get("limit_ratio_pct", 10.0)
        self.limit_rule = kw.get("limit_rule", "main_10pct")
        self.limit_status = kw.get("limit_status", "normal")
        self.pre_close_source = kw.get("pre_close_source", "kline_unadjusted")


class _Flow:
    def __init__(self, code, **kw):
        self.full_code = code
        self.records = [SimpleNamespace(
            date=kw.get("date", DAY),
            total_amount=kw.get("total_amount", 1e9),
            main_net=kw.get("main_net", 1e7), main_ratio=kw.get("main_ratio", 1.0),
            main_buy_net=kw.get("main_buy_net", 2e7), main_buy_ratio=kw.get("main_buy_ratio", 2.0),
            main_super_large_net=1.0, main_large_net=2.0,
            main_medium_net=3.0, main_small_net=4.0,
            main_buy_super_large_net=5.0, main_buy_large_net=6.0,
            main_buy_medium_net=7.0, main_buy_small_net=8.0,
        )]


def test_market_stat_writes_one_row_per_day(tmp_path):
    client = _FakeClient(stat={
        "up_count": 3534, "down_count": 1866, "neutral_count": 176,
        "suspended_count": 7, "total_count": 5583,
        "limit_up_count": 92, "limit_down_count": 15,
        "total_amount": 1.64e12, "total_volume": 1.05e9, "total_market_cap": 1.01e14,
    })
    n = market_extra.sync_market_stat(client, tmp_path)
    assert n == 1
    df = pl.read_parquet(tmp_path / "market_stat" / f"date={TODAY}" / "part.parquet")
    assert df.height == 1
    assert df["up_count"][0] == 3534
    assert df["limit_up_count"][0] == 92
    assert set(df.columns) == set(contract.MARKET_STAT)


def test_market_stat_rerun_is_idempotent(tmp_path):
    client = _FakeClient(stat={"up_count": 1, "down_count": 2})
    market_extra.sync_market_stat(client, tmp_path)
    market_extra.sync_market_stat(client, tmp_path)
    df = pl.read_parquet(tmp_path / "market_stat" / f"date={TODAY}" / "part.parquet")
    assert df.height == 1  # 键是 date, 重跑覆盖不追加


def test_price_limit_maps_fields_and_symbol(tmp_path):
    client = _FakeClient(limits=[_Limit("sh600519"), _Limit("sz000001", limit_up_price=13.38)])
    n = market_extra.sync_price_limit(client, tmp_path, ["600519.SH", "000001.SZ"], DAY)
    assert n == 2
    df = pl.read_parquet(tmp_path / "price_limit" / f"date={DAY}" / "part.parquet")
    assert set(df["symbol"].to_list()) == {"600519.SH", "000001.SZ"}
    assert df.filter(pl.col("symbol") == "000001.SZ")["limit_up"][0] == 13.38
    assert set(df.columns) == set(contract.PRICE_LIMIT)


def test_price_limit_drops_shell_rows(tmp_path):
    """上游对早于 2023-08-16 的日期给 pre_close=None 但 limit_rule 照填的空壳行。

    必须丢弃: 留一行「有数据」的空壳, 比没有行更糟 —— 前端会画出空白列。
    """
    shell = _Limit("sh600519", pre_close=None, limit_up_price=None, limit_down_price=None,
                   limit_status="missing_pre_close", pre_close_source=None)
    real = _Limit("sz000001")
    client = _FakeClient(limits=[shell, real])
    n = market_extra.sync_price_limit(client, tmp_path, ["600519.SH", "000001.SZ"], DAY)
    assert n == 1
    df = pl.read_parquet(tmp_path / "price_limit" / f"date={DAY}" / "part.parquet")
    assert df["symbol"].to_list() == ["000001.SZ"]


def test_price_limit_all_shells_writes_nothing(tmp_path):
    """整天都是空壳 → 不建分区 (早于上游边界时就是这个结果)。"""
    shells = [_Limit(f"sh60051{i}", pre_close=None, limit_up_price=None)
              for i in range(3)]
    n = market_extra.sync_price_limit(_FakeClient(limits=shells), tmp_path, ["600519.SH"], DAY)
    assert n == 0
    assert not (tmp_path / "price_limit").exists()


def test_price_limit_skips_unknown_codes(tmp_path):
    """上游给了不认识的 full_code 就不写这一行, 不猜符号。"""
    client = _FakeClient(limits=[_Limit("sh600519"), _Limit("xx999999")])
    n = market_extra.sync_price_limit(client, tmp_path, ["600519.SH"], DAY)
    assert n == 1
    df = pl.read_parquet(tmp_path / "price_limit" / f"date={DAY}" / "part.parquet")
    assert df["symbol"].to_list() == ["600519.SH"]


def test_money_flow_maps_buckets(tmp_path):
    client = _FakeClient(flows=[_Flow("sh600519", main_net=206194309.14, main_ratio=4.682)])
    n = market_extra.sync_money_flow(client, tmp_path, ["600519.SH"], DAY)
    assert n == 1
    df = pl.read_parquet(tmp_path / "money_flow" / f"date={DAY}" / "part.parquet")
    row = df.row(0, named=True)
    assert row["main_net"] == 206194309.14
    assert row["main_ratio"] == 4.682
    # 上游 main_super_large_net → 契约 super_large_net (去掉 main_ 前缀)
    assert row["super_large_net"] == 1.0
    assert set(df.columns) == set(contract.MONEY_FLOW)


def test_market_stat_rejects_past_date(tmp_path):
    """上游无 trade_date, 传历史日会把今天的数据写成那天的 (静默错) —— 必须拒。"""
    with pytest.raises(ValueError, match="只能取当日"):
        market_extra.sync_market_stat(_FakeClient(stat={"up_count": 1}), tmp_path, DAY)


def test_money_flow_partitions_by_upstream_date(tmp_path):
    """上游 money_flow 只给「当下」, 分区必须跟随数据日期而不是入参 day。

    传 12-02 但上游返回 12-03 时, 落盘要走 date=2026-12-03 —— 否则分区名与
    date 列不一致, 以后按日期查询会错位。
    """
    other = date(2026, 12, 3)
    client = _FakeClient(flows=[_Flow("sh600519", date=other)])
    market_extra.sync_money_flow(client, tmp_path, ["600519.SH"], DAY)
    assert (tmp_path / "money_flow" / f"date={other}" / "part.parquet").exists()
    assert not (tmp_path / "money_flow" / f"date={DAY}").exists()


def test_empty_upstream_does_not_touch_disk(tmp_path):
    """上游空返回时保留已有分区 —— 一次失败不该把昨天的数据洗掉。"""
    client = _FakeClient(stat={"up_count": 1})
    market_extra.sync_market_stat(client, tmp_path)
    before = (tmp_path / "market_stat" / f"date={TODAY}" / "part.parquet").stat().st_mtime_ns

    assert market_extra.sync_price_limit(_FakeClient(), tmp_path, ["600519.SH"], DAY) == 0
    assert market_extra.sync_money_flow(_FakeClient(), tmp_path, ["600519.SH"], DAY) == 0
    assert not (tmp_path / "price_limit").exists()
    assert not (tmp_path / "money_flow").exists()
    assert (tmp_path / "market_stat" / f"date={TODAY}" / "part.parquet").stat().st_mtime_ns == before


def test_empty_symbol_list_is_noop(tmp_path):
    c = _FakeClient(limits=[_Limit("sh600519")])
    assert market_extra.sync_price_limit(c, tmp_path, [], DAY) == 0
    assert market_extra.sync_money_flow(c, tmp_path, [], DAY) == 0
    assert not (tmp_path / "price_limit").exists()


def test_contracts_are_registered():
    """三张新表必须在 SCHEMAS 与 KEYS 里同时存在 —— 一处漏了会在写入时炸。"""
    from ingest.store import KEYS
    for table in ("market_stat", "price_limit", "money_flow"):
        assert table in contract.SCHEMAS
        assert table in KEYS
