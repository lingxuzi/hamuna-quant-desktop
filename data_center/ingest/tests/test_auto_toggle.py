"""每任务自动调度开关: 持久化 / 调度跳过 / 状态回报 / HTTP 触发面。

关闭自动只停「按日程自动跑」, 手动按钮不受影响 —— 这是本特性的核心语义,
测试围绕它: 先证开关落盘 + 状态回读正确, 再证调度循环真的跳过被关的任务。
"""

from __future__ import annotations

import json
import urllib.request

import pytest

from ingest import autoctl
from ingest import main as ingest_main
from ingest.live import quotesrv


def test_autoctl_roundtrip(tmp_path):
    assert autoctl.load_disabled(tmp_path) == set(), "缺文件默认全启用"
    autoctl.save_disabled(tmp_path, {"financial", "premarket"})
    assert autoctl.load_disabled(tmp_path) == {"financial", "premarket"}
    # 损坏内容退化为全启用, 不抛
    (tmp_path / ".ingest_auto.json").write_text("{not json", encoding="utf-8")
    assert autoctl.load_disabled(tmp_path) == set()


def test_autostate_mtime_cache(tmp_path):
    st = autoctl.AutoState(tmp_path)
    assert st.disabled() == set()
    autoctl.save_disabled(tmp_path, {"daily_pipeline"})
    assert st.disabled() == {"daily_pipeline"}, "mtime 变了要重读"


def test_set_auto_persists_and_rejects_unscheduled(tmp_path):
    ok, msg = ingest_main.set_auto("daily_pipeline", False, tmp_path)
    assert ok, msg
    assert autoctl.load_disabled(tmp_path) == {"daily_pipeline"}
    ok, _ = ingest_main.set_auto("daily_pipeline", True, tmp_path)
    assert ok and autoctl.load_disabled(tmp_path) == set()

    # 无日程的任务名 (不存在于 schedule) 拒绝开关自动
    ok, msg = ingest_main.set_auto("no_such_task", False, tmp_path)
    assert not ok and "无自动调度" in msg


def test_job_status_reports_auto_state(tmp_path, monkeypatch):
    monkeypatch.setattr(ingest_main, "_jobs", {})
    monkeypatch.setattr(ingest_main, "_auto_state", autoctl.AutoState(tmp_path))
    autoctl.save_disabled(tmp_path, {"financial"})
    status = ingest_main.job_status()
    assert "daily_pipeline" in status["scheduled"]
    assert "minute_history" in status["scheduled"], "分钟历史已排 17:10 盘后重修, 应有自动开关"
    assert status["auto"]["financial"] is False
    assert status["auto"]["daily_pipeline"] is True


@pytest.mark.parametrize("disabled, expect_call", [(False, True), (True, False)])
def test_loop_respects_disabled(tmp_path, monkeypatch, disabled, expect_call):
    """调度循环: 被关自动的任务不运行; 未关的照常运行。"""
    calls: list[str] = []
    monkeypatch.setattr(ingest_main, "_STOP", False)
    monkeypatch.setattr(ingest_main, "needs_bootstrap", lambda d: False)
    monkeypatch.setattr(ingest_main.schedule, "due_tasks", lambda now: ["daily_pipeline"])
    monkeypatch.setattr(ingest_main, "run_task",
                        lambda name, c, d: calls.append(name))

    ticks = {"n": 0}

    def fake_sleep(_s):
        ticks["n"] += 1
        if ticks["n"] >= 3:
            ingest_main._STOP = True  # 跑 3 圈后收工

    monkeypatch.setattr(ingest_main.time, "sleep", fake_sleep)
    if disabled:
        autoctl.save_disabled(tmp_path, {"daily_pipeline"})

    ingest_main.loop(None, tmp_path)
    if expect_call:
        assert calls == ["daily_pipeline"], "未关自动应触发 (同分钟去重为 1 次)"
    else:
        assert calls == [], "关自动的任务不该被调度循环触发"


def test_minute_history_fires_at_1710_weekday():
    """分钟历史每日 17:10 (盘后) 触发; 未到点与周末不触发, 过了宽限也不再补。"""
    from datetime import datetime

    from ingest.clock import CN_TZ
    from ingest.schedule import due_tasks

    def at(y, m, d, hh, mm, ss=5):
        return datetime(y, m, d, hh, mm, ss, tzinfo=CN_TZ)

    # 2026-12-01 是周二 (工作日)
    assert "minute_history" in due_tasks(at(2026, 12, 1, 17, 10))
    assert "minute_history" not in due_tasks(at(2026, 12, 1, 17, 9))
    # 循环被长任务阻塞 (实测 financial 跑 85 分钟) 时补跑, 不整天丢失
    assert "minute_history" in due_tasks(at(2026, 12, 1, 17, 11))
    assert "minute_history" in due_tasks(at(2026, 12, 1, 18, 10))
    # 宽限外不再补: 半夜重启不该拉起盘后任务
    assert "minute_history" not in due_tasks(at(2026, 12, 1, 19, 10))
    assert "minute_history" not in due_tasks(at(2026, 12, 1, 21, 0))
    # 2026-12-05 是周六
    assert "minute_history" not in due_tasks(at(2026, 12, 5, 17, 10))

def test_loop_runs_overdue_cron_once_per_day(monkeypatch, tmp_path):
    """补跑不能变成每分钟重跑: cron 按日去重, interval 仍按分钟去重。"""
    from datetime import datetime

    from ingest.clock import CN_TZ

    ran: list[str] = []
    clock = iter([
        datetime(2026, 12, 1, 17, 10, 5, tzinfo=CN_TZ),
        datetime(2026, 12, 1, 17, 10, 6, tzinfo=CN_TZ),
        datetime(2026, 12, 1, 17, 11, 6, tzinfo=CN_TZ),
        datetime(2026, 12, 1, 17, 12, 6, tzinfo=CN_TZ),
    ])
    ticks = {"n": 0}

    def fake_sleep(_s):
        ticks["n"] += 1
        if ticks["n"] >= 4:
            ingest_main._STOP = True

    monkeypatch.setattr(ingest_main, "_STOP", False)
    monkeypatch.setattr(ingest_main, "needs_bootstrap", lambda d: False)
    monkeypatch.setattr(ingest_main, "cn_now", lambda: next(clock))
    # 模拟「循环被长任务阻塞后补跑」: 每次轮询都报同一个到期 cron
    monkeypatch.setattr(ingest_main.schedule, "due_tasks",
                        lambda now: ["daily_pipeline", "premarket"])
    monkeypatch.setattr(ingest_main, "run_task", lambda n, c, d: ran.append(n))
    monkeypatch.setattr(ingest_main.time, "sleep", fake_sleep)

    ingest_main.loop(None, tmp_path)

    assert ran.count("daily_pipeline") == 1, "cron 一天只触发一次"
    assert ran.count("premarket") == 3, "interval 每过一个分钟键就要再跑"


def test_loop_dispatches_minute_history_async(tmp_path, monkeypatch):
    """minute_history 有日程但走后台通道 (start_job), 不阻塞单线程循环。"""
    ran: list[str] = []
    dispatched: list[str] = []
    monkeypatch.setattr(ingest_main, "_STOP", False)
    monkeypatch.setattr(ingest_main, "needs_bootstrap", lambda d: False)
    monkeypatch.setattr(ingest_main.schedule, "due_tasks", lambda now: ["minute_history"])
    monkeypatch.setattr(ingest_main, "run_task", lambda n, c, d: ran.append(n))
    monkeypatch.setattr(ingest_main, "start_job",
                        lambda n, c, d: (dispatched.append(n), (True, "已受理"))[1])

    ticks = {"n": 0}

    def fake_sleep(_s):
        ticks["n"] += 1
        if ticks["n"] >= 2:
            ingest_main._STOP = True

    monkeypatch.setattr(ingest_main.time, "sleep", fake_sleep)
    ingest_main.loop(None, tmp_path)
    assert ran == [], "长跑任务不该同步阻塞循环"
    assert dispatched == ["minute_history"], "应走后台通道派发"


@pytest.fixture()
def toggle_server(tmp_path):
    got: list[tuple[str, bool]] = []

    def toggle(name, enabled):
        got.append((name, enabled))
        return True, f"{name}={'开' if enabled else '关'}"

    srv = quotesrv.serve(0, jobs={
        "status": lambda: {"allowed": [], "scheduled": [], "auto": {}, "jobs": {}},
        "start": lambda name: (False, "noop"),
        "toggle": toggle,
    })
    port = srv.server_address[1]
    yield f"http://127.0.0.1:{port}", got
    srv.shutdown()


def test_http_toggle(toggle_server):
    base, got = toggle_server
    req = urllib.request.Request(
        base + "/api/internal/toggle",
        data=json.dumps({"task": "daily_pipeline", "enabled": False}).encode(),
        headers={"Content-Type": "application/json"}, method="POST",
    )
    with urllib.request.urlopen(req) as resp:
        assert resp.status == 202
        body = json.loads(resp.read())
    assert body["ok"] is True
    assert got == [("daily_pipeline", False)]
