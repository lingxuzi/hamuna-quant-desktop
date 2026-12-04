"""A股市场时间工具 — 固定北京时间 (UTC+8, 无夏令时)。

服务器/容器本地时区不可靠 (python:slim 镜像默认 UTC), 交易时段判断、
实时行情落盘日期等必须显式使用北京时间, 否则 Docker 部署时轮询窗口
与真实交易时段完全错开 (北京 9:15-15:05 = UTC 1:15-7:05)。
"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone
from datetime import time as dt_time
from pathlib import Path

CN_TZ = timezone(timedelta(hours=8))

# A 股交易时段 (北京时间): 上午 9:30-11:30 (120 分钟) + 下午 13:00-15:00 (120 分钟) = 240 分钟
_TRADING_TOTAL_MINUTES = 240
_MORNING_START = dt_time(9, 30)
_MORNING_END = dt_time(11, 30)
_AFTERNOON_START = dt_time(13, 0)
_AFTERNOON_END = dt_time(15, 0)


def cn_now() -> datetime:
    """当前北京时间 (带时区)。"""
    return datetime.now(CN_TZ)


def cn_today() -> date:
    """当前北京日期。"""
    return datetime.now(CN_TZ).date()


def in_continuous_session(now: datetime | None = None) -> bool:
    """A股连续竞价时段 (北京时间): 9:30-11:30 / 13:00-15:00, 仅工作日。"""
    now = now or cn_now()
    return now.weekday() < 5 and (
        _MORNING_START <= now.time() <= _MORNING_END
        or _AFTERNOON_START <= now.time() <= _AFTERNOON_END
    )


def is_day_still_live(day: date, now: datetime | None = None) -> bool:
    """`day` 这天的分区是否还可能被重写 (盘中实时刷新)。

    用于「读盘后校验世代」的读方: 当天分区在收盘前会被反复重写, 世代持续
    变化, 任何以当天为 end 的稳定快照都建不起来。判定按「今日是否交易日 + 是否
    已到收盘时间」而非是否处于连续竞价时段 —— 午休 (11:30-13:00) 不竞价, 但
    下午开盘当天分区照样会再变。

    周末/非交易日无实时刷新, 当天分区写一次就定稿; 已过 15:00 亦然 (盘后管道
    只跑一次)。这两种情况下当天可安全纳入快照。
    """
    now = now or cn_now()
    if day < now.date():
        return False
    if day > now.date():
        return True  # 未来日期不可能已定稿 (理论不可达, 保守处理)
    if now.weekday() >= 5:
        return False
    return now.time() < _AFTERNOON_END


def trading_minutes_elapsed_from_dt(dt: datetime) -> float:
    """根据北京时间 datetime 计算当日已交易分钟数。

    交易时段: 9:30-11:30 (0~120) + 13:00-15:00 (120~240)。
    - 开盘前 = 0; 午休(11:30-13:00) = 120(保持上午累计); 收盘后 = 240。
    - 非交易日(周末) = 240 (视作全天, 避免量比被折算成 0)。
    """
    if dt.weekday() >= 5:
        return float(_TRADING_TOTAL_MINUTES)
    t = dt.time()
    if t < _MORNING_START:
        return 0.0
    if t < _MORNING_END:
        return (dt.hour * 60 + dt.minute - 9 * 60 - 30) + dt.second / 60.0
    if t < _AFTERNOON_START:
        return 120.0  # 午休, 保持上午累计
    if t < _AFTERNOON_END:
        return 120.0 + (dt.hour * 60 + dt.minute - 13 * 60) + dt.second / 60.0
    return float(_TRADING_TOTAL_MINUTES)


def trading_minutes_elapsed() -> float:
    """当前已交易分钟数 (基于服务端北京时间)。

    量比折算的兜底: 当行情 timestamp 缺失时用服务端时间。
    优先使用 trading_minutes_elapsed_from_ts (行情真实时间, 更准)。
    """
    return trading_minutes_elapsed_from_dt(cn_now())


def trading_minutes_elapsed_from_ts(ts_ms: int | float | None) -> float:
    """从行情时间戳(毫秒)计算当日已交易分钟数。

    优先使用此函数: 行情 timestamp 是真实成交时间, 比服务端时间更准
    (服务端时间含网络/限流延迟)。

    Args:
        ts_ms: 毫秒级 Unix 时间戳 (数据源 quote.timestamp / kline.timestamp)

    Returns:
        已交易分钟数 (0~240)。timestamp 为 None/无效时返回 240 (视作全天,
        避免量比被折算成 0)。
    """
    if not ts_ms:
        return float(_TRADING_TOTAL_MINUTES)
    try:
        dt = datetime.fromtimestamp(int(ts_ms) / 1000.0, tz=CN_TZ)
    except (ValueError, TypeError, OSError):
        return float(_TRADING_TOTAL_MINUTES)
    return trading_minutes_elapsed_from_dt(dt)


# ── 本地交易日历 ────────────────────────────────────────────────
# 以本地 kline_daily 分区日期作为「已知交易日」集合。不需要连中心、不需要
# 额外日历表: 能落出日K分区的日期就是交易日。中心不可达时也照常工作。
# auction_benchmark / dragon_tiger 曾各自复制一份, 收口到这里。
_DATE_DIR_RE = re.compile(r"^date=(\d{4}-\d{2}-\d{2})$")


def local_trading_days(data_dir: Path) -> list[date]:
    """本地日K分区日期 = 已知交易日集合 (升序)。扫描失败返回空。"""
    root = Path(data_dir) / "kline_daily"
    out: list[date] = []
    try:
        for d in root.iterdir():
            m = _DATE_DIR_RE.match(d.name)
            if d.is_dir() and m:
                try:
                    out.append(date.fromisoformat(m.group(1)))
                except ValueError:
                    continue
    except OSError:
        return []
    return sorted(out)


def resolve_trade_date(data_dir: Path, target: date | None) -> date | None:
    """目标日 → ≤目标日的最近本地交易日。None 或本地无更早分区 → 原样返回。"""
    if target is None:
        return None
    days = local_trading_days(data_dir)
    if not days:
        return target
    candidates = [d for d in days if d <= target]
    return max(candidates) if candidates else target


def previous_trading_day(data_dir: Path, d: date) -> date | None:
    """本地交易日历中早于 d 的最近一天; 没有返回 None。"""
    earlier = [x for x in local_trading_days(data_dir) if x < d]
    return max(earlier) if earlier else None


def next_trading_day(data_dir: Path, d: date) -> date | None:
    """本地交易日历中晚于 d 的最近一天; 没有返回 None。"""
    later = [x for x in local_trading_days(data_dir) if x > d]
    return min(later) if later else None

