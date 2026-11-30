"""北京时间口径 + 交易日。

★ 全系统唯一取「今天」的方式。禁止 ``datetime.now()`` / ``date.today()``:
容器默认 UTC, 8 小时偏移会把「今天」算成昨天或明天。

交易日判定为什么不在这里重算: 上游 eltdx 的 ``WorkdayService`` 依赖**日K**,
盘中日K不刷新时会误判休市 (backend ``trading_day.py`` 写明此风险, 原实现
用分钟K兜底)。所以 ingest **自己算一份**并落 ``data/trading_calendar.json``,
客户端只读结果 —— 单一判定者, 不下发「两套算法各说各话」。

本模块的判定: 周末直判休市; 工作日看当日指数分钟是否有数据 (有数据才是交易日)。
盘中指数分钟是实时推送的, 不会像日K那样滞后。
"""

from __future__ import annotations

from datetime import date, datetime, time as dtime, timedelta, timezone

CN_TZ = timezone(timedelta(hours=8))

# 开盘判定宽限: 9:30 开盘, 集合竞价数据 9:31 才出第一根分钟。
OPEN_T = dtime(9, 30)
OPEN_GRACE_T = dtime(9, 35)
CLOSE_T = dtime(15, 0)


def cn_now() -> datetime:
    """当前北京时间 (tz-aware)。"""
    return datetime.now(CN_TZ)


def cn_today() -> date:
    """当前北京日期。"""
    return cn_now().date()


def is_weekend(d: date) -> bool:
    return d.weekday() >= 5


def intraday_window(now: datetime | None = None) -> bool:
    """现在是否处于「盘中轮询」的时间窗 (含开盘前后宽限)。"""
    n = now or cn_now()
    if is_weekend(n.date()):
        return False
    t = n.time()
    return OPEN_T <= t <= CLOSE_T


def next_run(now: datetime, at: dtime) -> datetime:
    """今天的 ``at`` 已过则返回明天同一时刻 (只用于 cron 型任务)。"""
    today_at = datetime.combine(now.date(), at, tzinfo=CN_TZ)
    if today_at > now:
        return today_at
    return today_at + timedelta(days=1)


def seconds_until(target: datetime, now: datetime | None = None) -> float:
    return max(0.0, (target - (now or cn_now())).total_seconds())