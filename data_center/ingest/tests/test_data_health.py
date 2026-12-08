"""完整性轮询: 落后判定 / 补派 / 冷却上限 / 开关 / 中间缺口 / 无日历兜底。"""

from __future__ import annotations

import json
from datetime import datetime

import pytest

from ingest import healthcheck
from ingest.clock import CN_TZ

# 2026-12-08 是周二; 20:00 时 daily_pipeline(15:35+120m) 与 minute_history(17:10+120m)
# 的宽限都已过, 所以「应到交易日」就是当天。
NOW = datetime(2026, 12, 8, 20, 0, tzinfo=CN_TZ)
DAYS = ["2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04",
        "2026-12-07", "2026-12-08"]

@pytest.fixture(autouse=True)
def _reset_sent():
    healthcheck._sent.clear()
    yield
    healthcheck._sent.clear()

def _calendar(data_dir, days=DAYS):
    (data_dir / "trading_calendar.json").write_text(
        json.dumps({"days": days}), encoding="utf-8")

def _part(data_dir, table, day):
    p = data_dir / table / f"date={day}"
    p.mkdir(parents=True, exist_ok=True)
    f = p / "part.parquet"
    f.write_bytes(b"x")
    return f

def _dispatch():
    calls: list[str] = []

    def fn(name):
        calls.append(name)
        return True, "已受理"

    return calls, fn

def test_behind_dispatches_owner_task(tmp_path):
    _calendar(tmp_path)
    for d in DAYS:
        _part(tmp_path, "kline_daily", d)
    # 12-08 只有空目录没有 part.parquet: 既测「落后一天」, 也测空目录不算数
    _part(tmp_path, "kline_daily", "2026-12-08").unlink()
    for t in ("kline_index_daily", "kline_etf_daily"):
        for d in DAYS:
            _part(tmp_path, t, d)

    calls, fn = _dispatch()
    report = healthcheck.run_once(tmp_path, now=NOW, dispatch=fn)

    assert report["kline_daily"]["latest"] == "2026-12-07"
    assert report["kline_daily"]["expected"] == "2026-12-08"
    assert report["kline_daily"]["action"].startswith("派发")
    assert report["kline_index_daily"]["action"] == "ok"
    assert calls.count("daily_pipeline") == 1, "同任务多张表只派一次"
    assert calls.count("minute_history") == 1, "第二张分钟表走冷却, 不重复派发"

def test_up_to_date_does_nothing(tmp_path):
    _calendar(tmp_path)
    for t in ("kline_daily", "kline_index_daily", "kline_etf_daily", "depth5"):
        for d in DAYS:
            _part(tmp_path, t, d)
    for d in DAYS[-1:]:
        for t in ("kline_minute", "kline_etf_minute"):
            for x in DAYS:  # 分钟只保证最近 60 天, 这里给全即可
                _part(tmp_path, t, x)

    calls, fn = _dispatch()
    report = healthcheck.run_once(tmp_path, now=NOW, dispatch=fn)

    assert calls == []
    assert all(r["action"] == "ok" for r in report.values())

def test_cooldown_blocks_repeat_dispatch(tmp_path):
    _calendar(tmp_path)
    calls, fn = _dispatch()

    healthcheck.run_once(tmp_path, now=NOW, dispatch=fn)
    healthcheck.run_once(tmp_path, now=NOW, dispatch=fn)

    # 第二次全部走冷却, 不再新增派发
    assert calls.count("daily_pipeline") == 1
    report = healthcheck.run_once(tmp_path, now=NOW, dispatch=fn)
    assert report["kline_daily"]["action"].startswith("cool")

def test_daily_cap(tmp_path, monkeypatch):
    _calendar(tmp_path)
    monkeypatch.setattr(healthcheck, "_COOLDOWN_S", 0)
    calls, fn = _dispatch()
    for _ in range(healthcheck._MAX_PER_DAY + 2):
        healthcheck.run_once(tmp_path, now=NOW, dispatch=fn)
    assert calls.count("daily_pipeline") == healthcheck._MAX_PER_DAY

def test_disabled_task_reported_not_dispatched(tmp_path):
    _calendar(tmp_path)
    calls, fn = _dispatch()
    report = healthcheck.run_once(tmp_path, now=NOW, dispatch=fn,
                                  disabled={"daily_pipeline"})
    assert calls == ["minute_history", "depth_finalize"]
    assert report["kline_daily"]["action"].startswith("skip")

def test_middle_gap_counts_as_missing(tmp_path):
    _calendar(tmp_path)
    for t in ("kline_daily", "kline_index_daily", "kline_etf_daily"):
        for d in DAYS:
            if d != "2026-12-03":
                _part(tmp_path, t, d)  # 只缺中间一天

    calls, fn = _dispatch()
    report = healthcheck.run_once(tmp_path, now=NOW, dispatch=fn)

    assert report["kline_daily"]["missing"] == 1, "12-03 没落盘"
    assert "daily_pipeline" in calls

def test_table_started_late_is_not_a_gap(tmp_path):
    """depth5 这类某天才上线的表: 上线前的日子不算缺口, 不该天天误报。"""
    _calendar(tmp_path)
    for t in ("kline_daily", "kline_index_daily", "kline_etf_daily"):
        for d in DAYS:
            _part(tmp_path, t, d)
    for t in ("kline_minute", "kline_etf_minute"):
        for d in DAYS:
            _part(tmp_path, t, d)
    for d in ("2026-12-07", "2026-12-08"):
        _part(tmp_path, "depth5", d)

    calls, fn = _dispatch()
    report = healthcheck.run_once(tmp_path, now=NOW, dispatch=fn)

    assert report["depth5"]["missing"] == 0
    assert report["depth5"]["action"] == "ok"
    assert calls == []

def test_without_calendar_falls_back_to_weekdays(tmp_path):
    _, fn = _dispatch()
    report = healthcheck.run_once(tmp_path, now=NOW, dispatch=fn)
    assert report["kline_daily"]["expected"] == "2026-12-08"

def test_report_persisted(tmp_path):
    _calendar(tmp_path)
    healthcheck.run_once(tmp_path, now=NOW, dispatch=lambda n: (True, "已受理"))
    payload = json.loads((tmp_path / ".data_health.json").read_text(encoding="utf-8"))
    assert payload["checked_at"].startswith("2026-12-08")
    assert set(payload["tables"]) == set(healthcheck.TABLES)
    assert payload["tables"]["kline_daily"]["latest"] is None

def test_data_health_scheduled_every_10_minutes():
    """检查器是 every_s=600 的 interval 任务: 只能每 10 分钟到期一次。"""
    from ingest.schedule import due_tasks

    t = datetime(2026, 12, 8, 20, 0, 0, tzinfo=CN_TZ)
    assert "data_health" in due_tasks(t)
    assert "data_health" not in due_tasks(t.replace(minute=3))
    assert "data_health" in due_tasks(t.replace(minute=10))
