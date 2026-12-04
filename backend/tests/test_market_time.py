"""market_time 的交易日语义测试。

锁两件事:
  1. `is_day_still_live` 的边界 —— prewarm 靠它决定「当天能不能纳入稳定快照」,
     判错就会在盘中反复撞世代, 或盘后白丢一天预热;
  2. 本地交易日历函数 (从 auction_benchmark / dragon_tiger 收口来的公共实现)。
"""
from __future__ import annotations

from datetime import date, datetime

import pytest

from app.market_time import (
    CN_TZ,
    is_day_still_live,
    local_trading_days,
    next_trading_day,
    previous_trading_day,
    resolve_trade_date,
)


def _dt(*args) -> datetime:
    return datetime(*args, tzinfo=CN_TZ)


# ── is_day_still_live: 今天是否还可能被实时刷新重写 ─────────────────
@pytest.mark.parametrize(
    "now, expected",
    [
        (_dt(2026, 12, 3, 9, 0), True),    # 盘前: 当天分区还没写, 之后会写
        (_dt(2026, 12, 3, 10, 30), True),  # 上午盘中
        (_dt(2026, 12, 3, 12, 0), True),   # 午休: 不竞价但下午还会重写
        (_dt(2026, 12, 3, 14, 30), True),  # 下午盘中
        (_dt(2026, 12, 3, 15, 0), False),  # 收盘: 盘后管道只跑一次, 当天定稿
        (_dt(2026, 12, 3, 18, 0), False),  # 盘后
    ],
)
def test_is_day_still_live_weekday_boundaries(now, expected):
    assert is_day_still_live(date(2026, 12, 3), now) is expected


def test_is_day_still_live_weekend_is_settled():
    """周末不刷新, 当天分区写一次就定稿 —— 无论几点都算稳定。"""
    assert is_day_still_live(date(2026, 12, 5), _dt(2026, 12, 5, 10, 0)) is False  # 周六盘中时刻


def test_is_day_still_live_past_and_future():
    now = _dt(2026, 12, 3, 10, 0)
    assert is_day_still_live(date(2026, 12, 2), now) is False  # 历史日永远定稿
    assert is_day_still_live(date(2026, 12, 4), now) is True   # 未来日不可能已定稿


# ── 本地交易日历 ────────────────────────────────────────────────
def _mk_calendar(root, days):
    for d in days:
        (root / "kline_daily" / f"date={d}").mkdir(parents=True)


def test_local_trading_days_sorted_and_filters_junk(tmp_path):
    _mk_calendar(tmp_path, ["2026-12-02", "2026-12-01", "2026-11-28"])
    # 非 date= 目录 / 坏日期 不该混进来
    (tmp_path / "kline_daily" / "staging").mkdir()
    (tmp_path / "kline_daily" / "date=not-a-date").mkdir()
    got = local_trading_days(tmp_path)
    assert [d.isoformat() for d in got] == ["2026-11-28", "2026-12-01", "2026-12-02"]


def test_local_trading_days_missing_root_is_empty(tmp_path):
    assert local_trading_days(tmp_path / "nope") == []


def test_previous_and_next_trading_day(tmp_path):
    _mk_calendar(tmp_path, ["2026-12-01", "2026-12-02", "2026-12-04"])
    assert previous_trading_day(tmp_path, date(2026, 12, 4)).isoformat() == "2026-12-02"
    assert next_trading_day(tmp_path, date(2026, 12, 2)).isoformat() == "2026-12-04"
    assert previous_trading_day(tmp_path, date(2026, 12, 1)) is None  # 无更早
    assert next_trading_day(tmp_path, date(2026, 12, 4)) is None      # 无更晚


def test_resolve_trade_date_falls_back_to_nearest_le(tmp_path):
    _mk_calendar(tmp_path, ["2026-12-01", "2026-12-02"])
    assert resolve_trade_date(tmp_path, date(2026, 12, 3)).isoformat() == "2026-12-02"
    assert resolve_trade_date(tmp_path, None) is None
    # 早于全部本地分区 → 原样返回, 由调用方试显式日期
    assert resolve_trade_date(tmp_path, date(2020, 1, 1)).isoformat() == "2020-01-01"
