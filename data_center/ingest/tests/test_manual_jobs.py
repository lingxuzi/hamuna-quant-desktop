"""管理员手动任务: 受理/互斥/状态/后台线程 + HTTP 触发面。

任务本身不真跑 (TASKS 被换成假实现), 只验证调度簿记 —— 手动任务的坑全在
「重复点按钮」和「后台线程里把状态写歪」, 不在取数。
"""

from __future__ import annotations

import json
import threading
import time
import urllib.request

import pytest

from ingest import main as ingest_main
from ingest.live import quotesrv


@pytest.fixture()
def fake_tasks(monkeypatch):
    """把 TASKS 换成一个可控的假任务, 返回它的调用闸。"""
    gate = threading.Event()
    started = threading.Event()
    calls: list[str] = []

    def fake(client, data_dir):
        calls.append("run")
        started.set()
        gate.wait(5)
        return {"rows": 3}

    monkeypatch.setitem(ingest_main.TASKS, "daily_pipeline", fake)
    monkeypatch.setattr(ingest_main, "_jobs", {})
    yield {"gate": gate, "started": started, "calls": calls}
    gate.set()
    # 等后台线程落地, 免得起下一个用例时还挂在锁上
    for _ in range(100):
        if all(j["state"] in ("succeeded", "failed") for j in ingest_main.job_status()["jobs"].values()):
            break
        time.sleep(0.02)


def test_start_job_runs_in_background_and_records_result(fake_tasks):
    ok, message = ingest_main.start_job("daily_pipeline", None, None)
    assert ok, message
    assert ingest_main.job_status()["jobs"]["daily_pipeline"]["state"] in (
        "queued", "starting", "running")

    assert fake_tasks["started"].wait(5), "后台线程没起来"
    fake_tasks["gate"].set()

    for _ in range(100):
        job = ingest_main.job_status()["jobs"]["daily_pipeline"]
        if job["state"] in ("succeeded", "failed"):
            break
        time.sleep(0.02)
    assert job["state"] == "succeeded"
    assert json.loads(job["message"]) == {"rows": 3}
    assert job["seconds"] is not None and job["finished_at"]


def test_same_task_is_mutually_exclusive(fake_tasks):
    assert ingest_main.start_job("daily_pipeline", None, None)[0]
    assert fake_tasks["started"].wait(5)
    ok, message = ingest_main.start_job("daily_pipeline", None, None)
    assert not ok and "正在运行" in message
    assert len(fake_tasks["calls"]) == 1


def test_failed_task_is_recorded_not_raised(monkeypatch):
    def boom(client, data_dir):
        raise RuntimeError("上游挂了")

    monkeypatch.setitem(ingest_main.TASKS, "financial", boom)
    monkeypatch.setattr(ingest_main, "_jobs", {})
    assert ingest_main.start_job("financial", None, None)[0]
    for _ in range(100):
        job = ingest_main.job_status()["jobs"]["financial"]
        if job["state"] in ("succeeded", "failed"):
            break
        time.sleep(0.02)
    assert job["state"] == "failed" and "上游挂了" in job["message"]


def test_unknown_or_intraday_task_rejected():
    ok, message = ingest_main.start_job("minute_intraday", None, None)
    assert not ok and "不支持手动触发" in message
    ok, message = ingest_main.start_job("no_such_task", None, None)
    assert not ok and "不支持手动触发" in message


def _drain_jobs(seconds: float = 5) -> None:
    """等后台线程落地再结束用例。

    不等的话 monkeypatch 先把 TASKS 还原, 线程才去取 TASKS[name] —— 拿到真任务
    配 data_dir=None, 在别的用例的 setup 里炸成 UnhandledThreadException。
    """
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if not any(j["state"] in ("queued", "starting", "running")
                   for j in ingest_main.job_status()["jobs"].values()):
            return
        time.sleep(0.02)


def test_same_channel_queues_instead_of_running_concurrently(monkeypatch):
    """eltdx 通道容量 1: 第二个全市场任务排队, 不叠加内存峰值。

    两个任务共用同一个 eltdx 连接池, 同时跑只会在池上排队, 内存却翻倍 ——
    服务器 7.7G + swap 已满, 这是必须守住的约束。
    """
    gate = threading.Event()
    running: list[str] = []

    def slow(tag):
        def run(client, data_dir):
            running.append(tag)
            gate.wait(5)
            return {"tag": tag}
        return run

    monkeypatch.setattr(ingest_main, "_jobs", {})
    monkeypatch.setitem(ingest_main.TASKS, "daily_pipeline", slow("daily"))
    monkeypatch.setitem(ingest_main.TASKS, "instruments", slow("inst"))

    assert ingest_main.start_job("daily_pipeline", None, None)[0]
    for _ in range(200):
        if running:
            break
        time.sleep(0.01)
    assert running == ["daily"]

    ok, message = ingest_main.start_job("instruments", None, None)
    assert ok and "排队" in message, message
    time.sleep(0.1)
    assert running == ["daily"], "同通道的第二个任务不该立刻开跑"

    gate.set()
    for _ in range(200):
        if not any(j["state"] in ("queued", "starting", "running")
                   for j in ingest_main.job_status()["jobs"].values()):
            break
        time.sleep(0.02)
    assert running == ["daily", "inst"], "前一个结束后排队任务要接着跑"
    _drain_jobs()


def test_different_channels_run_in_parallel(monkeypatch):
    """fuyao 是 HTTP 源, 与 eltdx 任务分开排队。"""
    gate = threading.Event()
    started = threading.Event()

    def hold(client, data_dir):
        started.set()
        gate.wait(5)

    monkeypatch.setattr(ingest_main, "_jobs", {})
    monkeypatch.setitem(ingest_main.TASKS, "daily_pipeline", hold)
    monkeypatch.setitem(ingest_main.TASKS, "trading_calendar", hold)

    assert ingest_main.start_job("daily_pipeline", None, None)[0]
    ok, _ = ingest_main.start_job("trading_calendar", None, None)
    assert ok
    job = ingest_main.job_status()["jobs"]["trading_calendar"]
    assert job["state"] != "queued", "不同通道不该互相排队"
    gate.set()
    _drain_jobs()


def test_job_status_lists_allowed_tasks():
    status = ingest_main.job_status()
    assert "daily_pipeline" in status["allowed"]
    assert "minute_history" in status["allowed"]
    assert "minute_intraday" not in status["allowed"]


# ── HTTP 触发面 (Go serve 反向代理的目标) ────────────────────────────


@pytest.fixture()
def live_server(tmp_path):
    started = threading.Event()

    def start(name):
        started.set()
        return (name == "daily_pipeline"), ("" if name == "daily_pipeline" else "不支持")

    srv = quotesrv.serve(0, jobs={
        "status": lambda: {"allowed": ["daily_pipeline"], "jobs": {"daily_pipeline": {"state": "queued"}}},
        "start": start,
    })
    port = srv.server_address[1]
    yield f"http://127.0.0.1:{port}", started
    srv.shutdown()


def test_http_get_jobs(live_server):
    base, _ = live_server
    with urllib.request.urlopen(base + "/api/internal/jobs") as resp:
        body = json.loads(resp.read())
    assert body["allowed"] == ["daily_pipeline"]
    assert body["jobs"]["daily_pipeline"]["state"] == "queued"


def test_http_post_jobs_accepted_and_rejected(live_server):
    base, started = live_server
    req = urllib.request.Request(
        base + "/api/internal/jobs", data=json.dumps({"task": "daily_pipeline"}).encode(),
        headers={"Content-Type": "application/json"}, method="POST",
    )
    with urllib.request.urlopen(req) as resp:
        assert resp.status == 202
        assert json.loads(resp.read())["ok"] is True
    assert started.wait(5)

    bad = urllib.request.Request(
        base + "/api/internal/jobs", data=json.dumps({"task": "nope"}).encode(),
        headers={"Content-Type": "application/json"}, method="POST",
    )
    with pytest.raises(urllib.error.HTTPError) as ei:
        urllib.request.urlopen(bad)
    assert ei.value.code == 409


def test_http_post_unknown_path_404(live_server):
    base, _ = live_server
    req = urllib.request.Request(base + "/api/internal/other", data=b"{}", method="POST")
    with pytest.raises(urllib.error.HTTPError) as ei:
        urllib.request.urlopen(req)
    assert ei.value.code == 404
