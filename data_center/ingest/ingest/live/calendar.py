"""交易日判定 → ``data/trading_calendar.json``。

★ 为什么 ingest 自己算而不是读 eltdx 的 ``WorkdayService``:
它 ``refresh()`` 读的是上证指数**日K** (``bars.get("sh000001", period="day")``),
``today_is_workday()`` = ``today in _day_set``。盘中日K不刷新 → 交易日被判成
休市 → 客户端全市场轮询停摆。这是 backend ``trading_day.py`` docstring 里
写明的既有风险, 原实现用**分钟K**兜底。

本模块用同一兜底逻辑: 交易日的工作日, 上证指数当日分钟线上有数据 ⇔ 交易日。
指数分钟是实时推送的, 不会像日K那样滞后。

★ 客户端只读 ``is_trading_day`` 这个结果, 不自己重算 —— 「谁说了算」只有一处,
否则两边算法各说各话, 排查时无从归因。

  | 时间 | 判定 |
  | --- | --- |
  | 周末 | ``false`` |
  | 工作日 9:25 前 | ``null`` (未开盘, 无法判定; 客户端沿用上一轮/按周几保守处理) |
  | 工作日 9:35 后 | 当日上证分钟有数据 = ``true``, 无数据 = ``false`` |

9:25~9:35 之间返回 ``null``: 集合竞价刚出数据但可能还没推送全, 早于此判
``false`` 会在交易日误停全市场。
"""

from __future__ import annotations

import logging
from datetime import datetime, time as dtime
from pathlib import Path

from ingest import fuyao
from ingest.client import ElTdxClient, ElTdxError
from ingest.clock import CN_TZ, cn_now, cn_today, is_weekend
from ingest.normalize import symbol_to_eltdx
from ingest.store import write_json

logger = logging.getLogger(__name__)

PROBE_SYMBOL = "000001.SH"  # 上证指数
_OPEN_GRACE_T = dtime(9, 35)


def _index_minutes_today(client: ElTdxClient) -> bool:
    """上证指数最近 60 根 1m K 里有没有今天的。"""
    bars = client.kline(symbol_to_eltdx(PROBE_SYMBOL), period_name="1m", count=60)
    today = cn_today()
    for bar in bars:
        t = getattr(bar, "time", None)
        d = t.date() if hasattr(t, "date") else t
        if d == today:
            return True
    return False


def verdict(client: ElTdxClient | None = None) -> dict:
    """返回 ``{today, is_trading_day, next_open, as_of}``。

    ``is_trading_day`` 为 ``null`` 表示「暂不可判定」。客户端收到 null 应保留
    上一轮的判定, 不能当成 false。
    """
    now = cn_now()
    today = now.date()
    out: dict = {
        "today": today.isoformat(),
        "is_trading_day": None,
        "next_open": None,
        "as_of": now.strftime("%Y-%m-%d %H:%M:%S"),
    }

    if is_weekend(today):
        out["is_trading_day"] = False
        out["next_open"] = _next_weekday_open(now)
        return out

    if now.time() < _OPEN_GRACE_T:
        # 未开盘 / 刚开盘还没推送齐 → 不下判定
        return out

    if client is None:
        return out
    try:
        trading = _index_minutes_today(client)
    except ElTdxError as e:
        logger.warning("交易日探针失败, 本轮不判定: %s", e)
        return out

    out["is_trading_day"] = trading
    if trading:
        out["next_open"] = _next_weekday_open(now)
    return out


def _next_weekday_open(now: datetime) -> str:
    from datetime import timedelta

    d = now.date()
    t = now.time()
    # 今天还没到开盘就返回今天的开盘时刻
    if t < dtime(9, 30) and not is_weekend(d):
        return f"{d.isoformat()} 09:30"
    d += timedelta(days=1)
    while is_weekend(d):
        d += timedelta(days=1)
    return f"{d.isoformat()} 09:30"


# 整年日历 (客户端 ``data_integrity`` 要「任意历史日」的判定, 当日 is_trading_day
# 不够用)。扶摇日历很稀疏, 6 小时复取一次即可; 拿不到就沿用上次 (stale-while-error)。
_DAYS_CACHE: tuple[float, list[str]] = (0.0, [])
_DAYS_REFRESH_S = 6 * 3600.0


def trading_days() -> list[str]:
    """近一年交易日 ``["YYYY-MM-DD", ...]``; 未配扶摇 key / 取数失败 → []。"""
    import time as _time

    global _DAYS_CACHE
    fetched_at, cached = _DAYS_CACHE
    if cached and _time.monotonic() - fetched_at < _DAYS_REFRESH_S:
        return cached
    if not fuyao.configured():
        return cached
    try:
        with fuyao.FuyaoClient() as client:
            items = client._get("/api/a-share/calendar/trading-days", {}).get("item") or []
    except fuyao.FuyaoError as e:
        logger.warning("交易日历拉取失败, 沿用上次: %s", e)
        return cached
    days = []
    for it in items:
        raw = str(it.get("date") or "")
        if len(raw) == 8 and raw.isdigit():
            days.append(f"{raw[:4]}-{raw[4:6]}-{raw[6:]}")
    if days:
        _DAYS_CACHE = (_time.monotonic(), days)
    return days


def run_once(data_dir: Path, client: ElTdxClient) -> dict:
    payload = verdict(client)
    payload["days"] = trading_days()
    write_json(payload, data_dir / "trading_calendar.json")
    return payload