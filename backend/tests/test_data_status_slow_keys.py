"""慢统计的闸: 只让无写入方时刷新, 且 TTL 放宽到 _SLOW_TTL。

背景: /api/data/status 整批重算 ~1.6s, 大头是 8 张 glob 视图的 count(*)
(每张 2429 个分区, 每次重开全部 parquet footer)。同步期间刷新既是白读,
又和写入方抢 DuckDB 读锁。
"""
from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest

from app.api import data as data_api
from app.services.data_status_cache import DataStatusCache
from app.services.pipeline_jobs import job_store


@pytest.fixture()
def cache(monkeypatch):
    c = DataStatusCache({**data_api._TABLE_TTLS, "storage": data_api._SLOW_TTL})
    monkeypatch.setattr(data_api, "_status_cache", c)
    yield c
    thread = c._thread
    if thread is not None:
        thread.join(2)
        assert not thread.is_alive()


def _finish(c):
    t = c._thread
    if t is not None:
        t.join(2)
        assert not t.is_alive()


def test_invalidation_during_sync_does_not_trigger_recount(cache):
    """同步中的失效不触发重算 —— 这是「status 拖慢同步」的主因。"""
    calls = []
    data_api.invalidate_data_cache("daily")
    snap = cache.snapshot(
        {"daily": lambda: calls.append("daily") or {"rows": 1}},
        is_busy=lambda: True,
    )
    _finish(cache)
    assert calls == [], "busy 时不能启动统计"
    assert snap["stats_pending"] is True, "过期未刷也不能假装已就绪"
    assert cache._thread is None


def test_idle_request_after_sync_recounts_and_settles(cache):
    """同步结束后的第一个请求补算, 之后 stats_pending 归位。"""
    calls = []
    loaders = {"daily": lambda: calls.append("daily") or {"rows": 1}}
    data_api.invalidate_data_cache("daily")
    cache.snapshot(loaders, is_busy=lambda: True)
    assert calls == []

    cache.snapshot(loaders, is_busy=lambda: False)
    _finish(cache)
    assert calls == ["daily"]
    assert cache.snapshot(loaders, is_busy=lambda: False)["stats_pending"] is False
    assert cache.snapshot(loaders, is_busy=lambda: False)["daily"] == {"rows": 1}


def test_ttl_split():
    """慢键 TTL 放宽; 快键保持原值 —— 新鲜度主要靠写入后 invalidate。"""
    for key in data_api._SLOW_KEYS - {"storage"}:
        assert data_api._TABLE_TTLS[key] == data_api._SLOW_TTL, key
    assert data_api._TABLE_TTLS["instruments"] == 30.0
    assert data_api._TABLE_TTLS["minute"] == 120.0


def test_financial_syncing_counts_as_busy():
    req = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                indicators_ready=True,
                financial_scheduler=SimpleNamespace(is_syncing=True),
            )
        )
    )
    assert data_api._data_pipeline_busy(req) is True


def _minute_req(lock):
    return SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                indicators_ready=True,
                minute_refresh=SimpleNamespace(_round_lock=lock),
            )
        )
    )


def test_minute_round_in_progress_counts_as_busy():
    """正在写盘的那一轮 -> 统计让路。"""
    lock = threading.Lock()
    lock.acquire()
    try:
        assert data_api._data_pipeline_busy(_minute_req(lock)) is True
    finally:
        lock.release()


def test_minute_refresh_idle_counts_as_idle():
    """守护线程常驻但门控关闭 (休市/关闭开关) 时不写盘, 不能挡住统计。

    之前按线程存活判断: 线程 main.py 无条件 start, 于是 /status 永远 busy
    → stats_pending 恒 true, 所有统计停在 null。
    """
    assert data_api._data_pipeline_busy(_minute_req(threading.Lock())) is False


def test_idle_when_no_writer(monkeypatch):
    monkeypatch.setattr(job_store, "active_status", lambda: "succeeded")
    req = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                indicators_ready=True,
                financial_scheduler=SimpleNamespace(is_syncing=False),
                minute_refresh=SimpleNamespace(_round_lock=None),
            )
        )
    )
    assert data_api._data_pipeline_busy(req) is False
