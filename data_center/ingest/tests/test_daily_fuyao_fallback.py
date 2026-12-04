"""日K 扶摇兜底: eltdx 判坏/缺失的日子用扶摇补, 但只补缺口。

实测边界 (2026-12-03, 中心容器内实测):
  - 扶摇覆盖 A 股个股 + 沪深交易所指数; ETF (510300.SH) 与 880 板块指数
    一律 code=1002 ``Unknown thscode`` → 空列表, 不是异常。
  - 扶摇 volume 单位是**股**, 契约是手 → ÷100。
  - 单次窗口 >10 年报 code=1003 → 调用方按 3650 天切段。

兜底**只补缺口**: eltdx 已有的行一律保留, 不被扶摇覆盖 (两源数值有微小差异,
同一行一会儿来自 A 一会儿来自 B 会让复权与成交量口径抖动)。
"""

from __future__ import annotations

import calendar
from datetime import date, datetime, timedelta, timezone

import polars as pl

from ingest import contract
from ingest.client import ElTdxError
from ingest.fetchers import daily
from ingest.fuyao import FuyaoError

DAY = date(2026, 12, 3)
CN = timezone(timedelta(hours=8))


def _ms(d: date) -> int:
    return (calendar.timegm(d.timetuple()) - 28_800) * 1000


class _Bar:
    def __init__(self, d: date, o, h, l, c, lots=100.0) -> None:
        self.time = datetime(d.year, d.month, d.day, 15, 0, tzinfo=CN)
        self.open, self.high, self.low, self.close = o, h, l, c
        self.volume_lots, self.amount = lots, lots * 100


class _ElTdx:
    def __init__(self, bars=None, exc=None) -> None:
        self._bars, self._exc = bars, exc

    def kline(self, full_code, *, period_name, count):
        if self._exc:
            raise self._exc
        return self._bars


class _Fuyao:
    """扶摇替身: ``rows`` 是 {symbol: [(date, o, h, l, c, shares)]}。"""

    def __init__(self, rows: dict, exc: Exception | None = None) -> None:
        self.rows, self.exc = rows, exc
        self.calls: list[tuple[str, date, date]] = []

    def historical_daily(self, thscode, start, end):
        self.calls.append((thscode, start, end))
        if self.exc:
            raise self.exc
        out = []
        for d, o, h, l, c, shares in self.rows.get(thscode, []):
            if start <= d <= end:
                out.append({"date_ms": _ms(d), "open_price": o, "high_price": h,
                            "low_price": l, "close_price": c,
                            "volume": shares, "turnover": shares * c})
        return out


# ------------------------------------------------------------ 补缺口
def test_fills_only_the_missing_days():
    """eltdx 的坏行被丢掉后, 扶摇补回那天; eltdx 正常的行不被覆写。"""
    el = _ElTdx([
        _Bar(date(2026, 12, 1), 10.0, 11.0, 9.5, 10.5),
        _Bar(date(2026, 12, 2), 1.0, 90.0, 3.0, 89.0),      # 坏
        _Bar(DAY, 10.6, 11.2, 10.4, 11.0),
    ])
    fy = _Fuyao({"600000.SH": [
        (date(2026, 12, 1), 99.0, 99.0, 99.0, 99.0, 10000),  # eltdx 有 → 不采
        (date(2026, 12, 2), 10.4, 11.0, 10.2, 10.8, 123400),  # 缺口 → 采
        (DAY, 88.0, 88.0, 88.0, 88.0, 10000),                 # eltdx 有 → 不采
    ]})
    frame = daily._fetch_one(el, "600000.SH", 10, date(2026, 12, 1), DAY, fy=fy)
    assert frame.sort("date")["date"].to_list() == [
        date(2026, 12, 1), date(2026, 12, 2), DAY]
    back = frame.filter(pl.col("date") == date(2026, 12, 2))
    assert back["close"].to_list() == [10.8]           # 来自扶摇
    assert back["volume"].to_list() == [1234]          # 股 → 手
    kept = frame.filter(pl.col("date") == date(2026, 12, 1))
    assert kept["close"].to_list() == [10.5]           # 仍是 eltdx 的


def test_whole_symbol_dropped_then_rescued():
    """eltdx 整只坏 (>50%) → 全丢; 扶摇把整段补回来。"""
    el = _ElTdx([
        _Bar(date(2026, 12, 1), 0.01, 436.0, 1.0, 426.0),
        _Bar(date(2026, 12, 2), 1.0, 90.0, 3.0, 89.0),
        _Bar(DAY, 3.0, 79.0, 0.01, 78.0),
    ])
    fy = _Fuyao({"600000.SH": [
        (date(2026, 12, 1), 10.0, 10.5, 9.8, 10.2, 50000),
        (date(2026, 12, 2), 10.2, 10.6, 10.0, 10.4, 60000),
        (DAY, 10.4, 10.9, 10.3, 10.7, 70000),
    ]})
    frame = daily._fetch_one(el, "600000.SH", 10, date(2026, 12, 1), DAY, fy=fy)
    assert frame.height == 3
    assert frame.sort("date")["close"].to_list() == [10.2, 10.4, 10.7]


def test_no_coverage_returns_eltdx_only():
    """扶摇没有这只 (ETF/880 板块指数) → 空列表, 不伪造也不报错。"""
    el = _ElTdx([_Bar(DAY, 4.1, 4.2, 4.0, 4.15)])
    fy = _Fuyao({})  # 任何代码都返回空
    frame = daily._fetch_one(el, "510300.SH", 10, None, DAY, fy=fy)
    assert frame["close"].to_list() == [4.15]
    assert frame.columns == list(contract.DAILY)


def test_fuyao_failure_does_not_break_the_sync():
    """兜底失败 (配额/网络) 只记日志, 保留 eltdx 结果 —— 不能让兜底拖垮主链路。"""
    el = _ElTdx([
        _Bar(date(2026, 12, 1), 10.0, 11.0, 9.5, 10.5),
        _Bar(DAY, 1.0, 90.0, 3.0, 89.0),
    ])
    fy = _Fuyao({}, exc=FuyaoError("code=4001 配额用尽", code=4001))
    frame = daily._fetch_one(el, "600000.SH", 10, date(2026, 12, 1), DAY, fy=fy)
    assert frame["close"].to_list() == [10.5]


def test_fuyao_corrupt_rows_are_also_rejected():
    """兜底源同样可能给出自相矛盾的行, 要过同一套判据。"""
    el = _ElTdx([_Bar(date(2026, 12, 1), 10.0, 11.0, 9.5, 10.5)])
    fy = _Fuyao({"600000.SH": [
        (DAY, 1171.75, 1135.6, 1164.24, 1166.7, 10000),   # high < open, 坏
    ]})
    frame = daily._fetch_one(el, "600000.SH", 10, date(2026, 12, 1), DAY, fy=fy)
    assert frame["date"].to_list() == [date(2026, 12, 1)]


def test_eltdx_hard_failure_still_raises():
    """eltdx 取数失败是链路故障, 不能拿扶摇兜底掩盖。"""
    try:
        daily._fetch_one(_ElTdx(exc=ElTdxError("boom")), "600000.SH", 10, None, DAY,
                         fy=_Fuyao({}))
    except ElTdxError as exc:
        assert "600000.SH" in str(exc)
    else:
        raise AssertionError("eltdx 链路故障必须上浮")


def test_long_window_is_chunked():
    """扶摇单次窗口硬上限 10 年, 跨 20 年要切段, 且每段都遵守区间。"""
    fy = _Fuyao({"600000.SH": [
        (date(2005, 1, 4), 5.0, 5.5, 4.9, 5.4, 10000),
        (date(2026, 12, 3), 10.0, 10.5, 9.8, 10.2, 10000),
    ]})
    frame = daily._fuyao_rows(fy, "600000.SH", date(2005, 1, 1), DAY)
    assert frame.height == 2
    assert len(fy.calls) >= 2
    for _, start, end in fy.calls:
        assert (end - start).days <= daily._FUYAO_SPAN_DAYS


def test_non_stock_assets_never_use_the_fallback(tmp_path):
    """sync_daily 只给 stock 传扶摇; 指数/ETF 一律不碰。"""
    calls: list[str] = []

    def fake_fetch(client, symbol, count, start_d, end_d, fy=None):
        calls.append(f"{symbol}:{'fy' if fy is not None else 'no-fy'}")
        return pl.DataFrame(schema=contract.DAILY)

    original = daily._fetch_one
    daily._fetch_one = fake_fetch
    try:
        daily.sync_daily(_ElTdx(), tmp_path, {
            "stock": ["600000.SH"], "index": ["000001.SH"], "etf": ["510300.SH"],
        }, end=DAY, fy=_Fuyao({}))
    finally:
        daily._fetch_one = original
    assert sorted(calls) == ["000001.SH:no-fy", "510300.SH:no-fy", "600000.SH:fy"]
