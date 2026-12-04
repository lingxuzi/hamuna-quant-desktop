"""日K 数学不合法行必须在中心被丢弃 (#现场: 880006/880016 全库 5% 坏行)。

上游 eltdx 对极少数板块指数长期返回错位价 (open=0.01 high=436 low=1 close=426,
逐日随机跳变), 能通过停牌过滤, 一旦落盘就被分发给所有客户端, 客户端完整性
自检随即判「数据源仍异常」拒绝入库 —— 取数→判坏→再取数 的死循环。

判据只做数学不变量 (low <= open/close <= high, 且价格为正), **不设振幅阈值**:
一切以上游为准, 新股首日无涨跌幅限制、科创板 ±20%, 任何「涨太多」的推断都
可能误杀真实行情。客户端 ``data_integrity._daily_validation`` 同样没有振幅这条。
"""

from __future__ import annotations

from datetime import date

import polars as pl

from ingest import contract
from ingest.client import ElTdxError
from ingest.fetchers import daily
from ingest.normalize import invalid_price_mask


def _frame(rows: list[dict]) -> pl.DataFrame:
    return contract.conform(pl.DataFrame(rows), contract.DAILY)


def _row(day: str, o, h, l, c, v: int = 100) -> dict:
    return {"symbol": "880006.SH", "date": date.fromisoformat(day),
            "open": o, "high": h, "low": l, "close": c,
            "volume": v, "amount": float(v)}


# ------------------------------------------------------------ 判据本身
def test_flags_the_real_corrupt_rows():
    """实测坏值: low 高于 open (math 上不可能), 才判坏。"""
    df = _frame([
        _row("2026-11-27", 0.01, 436.0, 1.0, 426.0),   # low > open
        _row("2026-12-02", 1.0, 90.0, 3.0, 89.0),      # low > open
        _row("2026-12-03", 70.0, 79.0, 68.0, 78.0),    # 正常
    ])
    assert invalid_price_mask(df).to_list() == [True, True, False]


def test_accepts_normal_index_prices():
    """正常板块指数 (880001) 与个股都必须全部通过。"""
    df = _frame([
        _row("2026-12-03", 10170.09, 10246.611, 10170.09, 10201.66),
        _row("2026-12-03", 41.91, 42.09, 41.65, 41.96),
        _row("2026-12-03", 4.0, 4.5, 3.9, 4.2),
    ])
    assert not invalid_price_mask(df).any()


def test_absurd_range_is_upstream_business_not_ours():
    """振幅再离谱也放行 —— 一切以上游为准, 只有数学矛盾才判坏。

    新股首日无涨跌幅限制、科创板 ±20%; 任何阈值都可能误杀。客户端也不卡这条。
    """
    df = _frame([
        _row("2026-11-30", 0.01, 236.0, 0.01, 233.0),   # 振幅 23600, 但自洽
        _row("2026-12-03", 10.0, 60.0, 9.5, 55.0),
    ])
    assert not invalid_price_mask(df).any()


def test_flags_contradictory_extremes_without_tolerance():
    """不设容差 —— 与客户端 ``invalid_daily_rows`` 同口径。

    ``open=1171.75 high=1135.6`` (000001.SH 1992-06-16 实录) 是自相矛盾的坏记录,
    不是舍入残差; 中心放行它就等于让客户端拒绝整个分区。
    """
    df = _frame([_row("1992-06-16", 1171.75, 1135.6, 1164.24, 1166.7)])
    assert invalid_price_mask(df).to_list() == [True]


def test_rejects_nonpositive_prices():
    df = _frame([
        _row("2026-12-03", 0.0, 10.0, 0.0, 9.0),
        _row("2026-12-03", 5.0, 6.0, 4.0, 0.0),
    ])
    assert invalid_price_mask(df).to_list() == [True, True]


def test_high_below_close_is_invalid():
    df = _frame([_row("2026-12-03", 5.0, 6.0, 4.0, 7.0)])
    assert invalid_price_mask(df).to_list() == [True]


def test_empty_and_missing_columns_are_safe():
    assert invalid_price_mask(pl.DataFrame()).to_list() == []
    assert invalid_price_mask(pl.DataFrame({"symbol": ["x"]})).to_list() == []


# ------------------------------------------------------------ fetcher 接线
class _FakeBar:
    def __init__(self, day: str, o, h, l, c) -> None:
        from datetime import datetime

        self.time = datetime.fromisoformat(f"{day} 15:00:00+08:00")
        self.open, self.high, self.low, self.close = o, h, l, c
        self.volume_lots, self.amount = 100.0, 1000.0


class _FakeClient:
    def __init__(self, bars) -> None:
        self.bars = bars

    def kline(self, full_code, *, period_name, count):  # noqa: ARG002
        if isinstance(self.bars, Exception):
            raise self.bars
        return self.bars


def test_fetch_one_drops_corrupt_rows():
    """接线: 坏行在 fetcher 出口就被丢掉, 不让它走到 staging/分区。

    坏行占比 < 50% 时按行丢弃 —— 保留同一标的好日子的真实数据。
    """
    client = _FakeClient([
        _FakeBar("2026-11-30", 69.0, 74.0, 67.0, 72.0),
        _FakeBar("2026-12-01", 70.0, 73.0, 68.0, 72.0),
        _FakeBar("2026-12-02", 1.0, 90.0, 3.0, 89.0),   # 坏
        _FakeBar("2026-12-03", 71.0, 79.0, 68.0, 78.0),
    ])
    frame = daily._fetch_one(client, "880006.SH", 10, None, date(2026, 12, 3))
    assert frame.height == 3
    assert date(2026, 12, 2) not in frame["date"].to_list()


def test_fetch_one_drops_whole_symbol_when_mostly_corrupt():
    """坏行占多数 → 整只丢弃。挑剩下的几百个假点还是垃圾图, 不如报缺数据。"""
    client = _FakeClient([
        _FakeBar("2026-12-01", 0.01, 436.0, 1.0, 426.0),   # 坏
        _FakeBar("2026-12-02", 1.0, 90.0, 3.0, 89.0),      # 坏
        _FakeBar("2026-12-03", 3.0, 79.0, 0.01, 78.0),
    ])
    frame = daily._fetch_one(client, "880006.SH", 10, None, date(2026, 12, 3))
    assert frame.is_empty()


def test_fetch_one_keeps_all_good_rows():
    client = _FakeClient([
        _FakeBar("2026-12-02", 10154.6, 10250.7, 10121.9, 10202.3),
        _FakeBar("2026-12-03", 10170.0, 10246.6, 10170.0, 10201.6),
    ])
    frame = daily._fetch_one(client, "880001.SH", 10, None, date(2026, 12, 3))
    assert frame.height == 2


def test_fetch_one_still_raises_on_upstream_error():
    client = _FakeClient(ElTdxError("boom"))
    try:
        daily._fetch_one(client, "880006.SH", 10, None, date(2026, 12, 3))
    except ElTdxError as exc:
        assert "880006.SH" in str(exc)
    else:
        raise AssertionError("上游失败必须上浮, 不能被过滤静默吞掉")
