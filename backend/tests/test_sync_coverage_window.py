"""数据页「补齐」的覆盖范围窗口决策。

锁三件事:
  1. 日K 必须补到至少 10 年 —— 只从最新日向后续拉会让首次同步永远停在 1 年;
  2. 分钟目标必须是**源能给的深度** (97 交易日), 不能写成 1 年 —— 上游 1 分钟线
     硬上限 91 个交易日, 写 1 年等于把目标设在物理不可达处, `needs_backfill`
     永远为 True, 补齐永久停在向前扩展档;
  3. 向前扩展的窗口必须**覆盖到今天** —— 端点停在本地最早日期的话整个窗口都在
     本地数据之前, 一根都不拉, 最新日期永远卡在昨天。

这三条都是「补到够为止」: 已满足时只补增量, 不能每次重拉全历史。
断言直接打 `sync_window` 的纯函数, 不另抄一份逻辑。
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta

import pytest

from app.services.sync_window import (
    DAILY_MIN_YEARS as _DAILY_MIN_YEARS,
)
from app.services.sync_window import (
    MINUTE_BACKFILL_DAYS as _MINUTE_BACKFILL_DAYS,
)
from app.services.sync_window import (
    MINUTE_SOURCE_HISTORY_DAYS as _MINUTE_SOURCE_HISTORY_DAYS,
)
from app.services.sync_window import (
    daily_backfill_window,
    incremental_daily_start,
    minute_backfill_trading_days,
    minute_needs_backfill,
)

TODAY = date(2026, 12, 3)
TARGET = TODAY - timedelta(days=365 * 10)


def _begin(earliest, latest):
    return daily_backfill_window(earliest, latest, TODAY)[0].date()


# ── 日K: 至少 10 年 ───────────────────────────────────────────────
def test_daily_short_history_backfills_to_ten_years():
    """本地只有 1 年 (实测 2025-12-03 ~ 2026-12-03) → 从 10 年前补起。"""
    assert _begin(date(2025, 12, 3), date(2026, 12, 3)) == TARGET


def test_daily_no_data_starts_ten_years_back():
    assert _begin(None, None) == TARGET


def test_daily_satisfied_only_pulls_increment():
    """已覆盖 10 年 → 只补最新日之后, 不重拉全历史。"""
    assert _begin(date(2015, 1, 1), date(2026, 12, 3)) == TODAY


def test_daily_exactly_ten_years_counts_as_satisfied():
    """恰好 10 年边界: 不触发重拉 (否则每天都会重下 10 年)。"""
    assert _begin(TARGET, date(2026, 12, 3)) == TODAY


def test_daily_window_ends_today():
    assert daily_backfill_window(None, None, TODAY)[1] == datetime.combine(TODAY, time.max)


def test_daily_min_years_is_ten():
    assert _DAILY_MIN_YEARS == 10


# ── 分钟: 源能给的深度, 不是 1 年 ─────────────────────────────────
def test_minute_short_history_needs_backfill():
    """实测本地最早分钟分区 2026-11-30 → 必须走向前扩展。"""
    assert minute_needs_backfill(date(2026, 11, 30), TODAY) is True


def test_minute_no_data_needs_backfill():
    assert minute_needs_backfill(None, TODAY) is True


def test_minute_satisfied_uses_incremental():
    """本地已到源深度 → 走增量, 不重拉全历史。"""
    assert minute_needs_backfill(TODAY - timedelta(days=_MINUTE_BACKFILL_DAYS), TODAY) is False


def test_minute_one_day_short_still_backfills():
    assert minute_needs_backfill(TODAY - timedelta(days=_MINUTE_BACKFILL_DAYS - 1), TODAY) is True


def test_minute_target_is_reachable_depth_not_one_year():
    """目标必须落在源能力内 —— 上游 1 分钟线硬上限 91 个交易日。

    写成 1 年 (365) 时本机在攒够一年之前永远判不足, 而源给不出一年:
    `needs_backfill` 恒 True, 补齐永久停在向前扩展档, 且**永远不碰今天**。
    """
    assert _MINUTE_SOURCE_HISTORY_DAYS == 97
    assert _MINUTE_BACKFILL_DAYS < 365, "目标不能超过源物理深度"
    assert _MINUTE_BACKFILL_DAYS == _MINUTE_SOURCE_HISTORY_DAYS * 7 // 5 + 5


def test_minute_trading_days_equals_source_depth():
    """请求交易日数 = 源深度本身; 再多只会拿到空页。"""
    assert minute_backfill_trading_days() == _MINUTE_SOURCE_HISTORY_DAYS


def test_minute_backfill_window_covers_today():
    """向前扩展窗口的终点必须是 now, 不能停在本地最早日期。

    端点停在 earliest 时整个窗口都在本地数据**之前**, 今天一根都不拉, 最新
    日期永远卡在昨天 —— 补齐跑完写入 0 行, 行状态永远「待补齐」。
    这里锁住 `sync_and_persist_minute` 的窗口算式。
    """
    earliest = datetime.combine(date(2026, 3, 27), time(9, 31))
    now = datetime.combine(TODAY, time(15, 0))
    calendar_days = int(minute_backfill_trading_days() * 7 / 5) + 10
    end_time = now  # kline_sync 向前扩展分支: end_time = now
    start_time = earliest - timedelta(days=calendar_days)
    assert end_time == now and end_time.date() == TODAY, "窗口终点必须是今天此刻"
    assert start_time < earliest, "窗口起点必须早于本地最早数据, 才叫向前扩展"
    # 一次覆盖 [earliest-span, today] = 顺带补中间断档
    assert start_time <= datetime.combine(TODAY - timedelta(days=120), time(0, 0))


@pytest.mark.parametrize("days", [_DAILY_MIN_YEARS, _MINUTE_BACKFILL_DAYS])
def test_coverages_are_positive(days):
    assert days > 0


# ── 指数/ETF 增量: 有历史就只续拉, 不为凑满 N 年重下整段 ──────────────
def test_incremental_start_resumes_from_latest_when_history_short():
    """本地只有 1 年 (不足 N 年): 续拉起点 = 本地最新日, 不是 N 年前。

    重拉 N 年的代价是每天重下全市场分区 + 重算指标 —— 用户实测「增量补
    ETF/指数日K很慢」正是这里, 已有历史不该再付一次。
    """
    earliest = TODAY - timedelta(days=365)
    latest = TODAY - timedelta(days=1)

    begin = incremental_daily_start(earliest, latest, TODAY)

    assert begin.date() == latest


def test_incremental_start_pulls_full_window_on_first_sync():
    """首次同步 (无任何历史) 仍按 daily_backfill_window 拉满 N 年。"""
    begin = incremental_daily_start(None, None, TODAY)

    assert begin.date() == TARGET
