"""数据完整性轮询 —— 每张表的最新分区是不是真的追上了它「本该有」的交易日。

调度器（``schedule.py``）只能保证任务被**派发**，保证不了产出：
  A. 循环被长任务堵住时 cron 会整场丢失（已加 120 分钟补跑宽限兜底）；
  B. 任务跑了但上游当时还没数据（返回 0 行）—— 当日日程不会再来第二次，
     中心就永久停在昨天，客户端怎么点同步都是 0 行。2026-12-08 就是这种：
     minute_history 被 financial 堵掉，kline_minute 停在 12-07。

这里按「表目录最新分区 vs 应到交易日」逐表比对，落后就重新派发所属任务。
冷却 20 分钟、每日 3 次上限 —— 上游发布有延迟，热循环重试只会白烧 CPU。
只补「整张表某天没落盘」的任务级缺口；单票缺口交给各 fetch 内部的 gap 填充。
"""

from __future__ import annotations

import json
import logging
import time
from datetime import date, datetime, timedelta
from pathlib import Path

from ingest import schedule
from ingest.clock import CN_TZ, cn_now
from ingest.store import write_json

logger = logging.getLogger("ingest.health")

# 表 → 产出它的任务。表落后就重跑任务 (任务本身幂等), 不必按表分别补。
TABLES: dict[str, str] = {
    "kline_daily": "daily_pipeline",
    "kline_index_daily": "daily_pipeline",
    "kline_etf_daily": "daily_pipeline",
    "kline_minute": "minute_history",
    "kline_etf_minute": "minute_history",
    "depth5": "depth_finalize",
}

_GAP_WINDOW_DAYS = 60        # 中间缺口只看最近 60 个交易日
_COOLDOWN_S = 20 * 60
_MAX_PER_DAY = 3
_FALLBACK_DAYS = 500

# 任务 → (上次派发时刻 monotonic, 日期, 当日次数)。只在调度循环线程里用。
_sent: dict[str, tuple[float, str, int]] = {}

def _trading_days(data_dir: Path) -> list[date]:
    """交易日日历 (近一年); 缺失/损坏退回「剔除周末」的保守规则。"""
    try:
        payload = json.loads((data_dir / "trading_calendar.json").read_text(encoding="utf-8"))
        days = sorted(date.fromisoformat(str(d)) for d in payload.get("days") or [])
        if days:
            return days
    except Exception as e:  # noqa: BLE001 — 没日历不该让检查器瘫痪
        logger.debug("交易日历不可用, 退回工作日规则: %s", e)
    today = cn_now().date()
    return [today - timedelta(days=i) for i in range(_FALLBACK_DAYS)
            if (today - timedelta(days=i)).weekday() < 5][::-1]

def _expected_latest(task: schedule.Task, now: datetime, days: list[date]) -> date | None:
    """该任务「此刻应该已经产出」的最新交易日: 触发时刻 + 宽限已过。"""
    assert task.at is not None, f"{task.name} 不是 cron 型, 无法推断应到日期"
    ready_after = schedule.CRON_GRACE
    for d in reversed(days):
        if datetime.combine(d, task.at, tzinfo=CN_TZ) + ready_after <= now:
            return d
    return None

def _partitions(data_dir: Path, table: str) -> set[date]:
    out: set[date] = set()
    for p in (data_dir / table).glob("date=*/part.parquet"):
        try:
            out.add(date.fromisoformat(p.parent.name[len("date="):]))
        except ValueError:
            continue  # 非日期目录 (如 .staging) 直接忽略
    return out

def _may_dispatch(task_name: str, now: datetime) -> bool:
    last_ts, last_day, count = _sent.get(task_name, (0.0, "", 0))
    if last_day != now.date().isoformat():
        return True
    return count < _MAX_PER_DAY and time.monotonic() - last_ts >= _COOLDOWN_S

def _mark_sent(task_name: str, now: datetime) -> None:
    last_ts, last_day, count = _sent.get(task_name, (0.0, "", 0))
    count = count + 1 if last_day == now.date().isoformat() else 1
    _sent[task_name] = (time.monotonic(), now.date().isoformat(), count)

def run_once(
    data_dir: Path,
    *,
    now: datetime | None = None,
    dispatch=None,
    disabled: frozenset[str] | set[str] = frozenset(),
) -> dict:
    """逐表比对并补派。返回报告 (同时落 ``data/.data_health.json`` 供运维查看)。"""
    now = now or cn_now()
    days = _trading_days(data_dir)
    report: dict[str, dict] = {}

    for table, task_name in TABLES.items():
        task = schedule.TASK_BY_NAME[task_name]
        expected = _expected_latest(task, now, days)
        have = _partitions(data_dir, table)
        latest = max(have) if have else None

        # 中间缺口只从「这张表自己最早的分区」算起: 表是某天才上线时 (depth5 从
        # 2026-11-16 才有), 它没义务回补上线之前的历史, 按固定窗口算会天天误报。
        start = min(have) if have else None
        window = [d for d in days[-_GAP_WINDOW_DAYS:]
                  if (expected is None or d <= expected) and (start is None or d >= start)]
        missing = [d for d in window if d not in have]
        behind = expected is not None and (latest is None or latest < expected)

        row: dict = {
            "task": task_name,
            "expected": expected.isoformat() if expected else None,
            "latest": latest.isoformat() if latest else None,
            "missing": len(missing),
            "action": "ok",
        }
        if behind or missing:
            row["action"] = _repair(task_name, now, dispatch, disabled)
        report[table] = row

    write_json({"checked_at": now.isoformat(timespec="seconds"), "tables": report},
               data_dir / ".data_health.json")
    return report

def _repair(task_name: str, now: datetime, dispatch, disabled) -> str:
    if task_name in disabled:
        return "skip(自动调度已关)"
    if not _may_dispatch(task_name, now):
        return "cool(等待冷却/当日上限)"
    if dispatch is None:
        return "skip(无派发通道)"
    try:
        ok, msg = dispatch(task_name)
    except Exception as e:  # noqa: BLE001 — 派发失败不该打断检查
        logger.warning("完整性补派 %s 失败: %s", task_name, e)
        return f"派发异常: {e}"
    if ok:
        _mark_sent(task_name, now)
        logger.warning("完整性检查: %s 落后, 已重新派发 (%s)", task_name, msg)
        return f"派发: {msg}"
    logger.info("完整性检查: %s 落后, 派发被拒 (%s)", task_name, msg)
    return f"派发被拒: {msg}"
