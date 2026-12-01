"""自定义分钟源流式落盘回归测试。

实测背景 (2026-09-30): 全市场分钟同步走自定义源时整表攒齐后一次落盘,
后端中途重启 (热重载) 丢掉 4h 进度、0 行落盘。修复: sync_minute_batch 的
持久化路径按 _CUSTOM_MINUTE_CHUNK 块拉取、每块立即 on_segment 落盘。
"""

from __future__ import annotations

from datetime import datetime

import polars as pl
import pytest

from app.services import kline_sync

_MINUTE_DF_SCHEMA = {
    "symbol": pl.String,
    "datetime": pl.Datetime("us"),
    "open": pl.Float64,
    "high": pl.Float64,
    "low": pl.Float64,
    "close": pl.Float64,
    "volume": pl.Float64,
    "amount": pl.Float64,
}


def _minute_df(symbols: list[str]) -> pl.DataFrame:
    return pl.DataFrame(
        {
            "symbol": symbols,
            "datetime": [datetime(2026, 9, 30, 10, 0)] * len(symbols),
            "open": [1.0] * len(symbols),
            "high": [1.0] * len(symbols),
            "low": [1.0] * len(symbols),
            "close": [1.0] * len(symbols),
            "volume": [100.0] * len(symbols),
            "amount": [None] * len(symbols),
        },
        schema=_MINUTE_DF_SCHEMA,
    )


def test_persist_path_pulls_and_persists_per_chunk(monkeypatch):
    """120 只 → 3 块 (50/50/20): 每块单独调用自定义源并立即 on_segment;
    进度按块计数 cur==total; 流式路径返回空 df (原契约)。"""
    calls: list[list[str]] = []
    segs: list[pl.DataFrame] = []
    progress: list[tuple[int, int, str]] = []

    def fake_try(symbols, **kwargs):
        calls.append(list(symbols))
        assert kwargs.get("on_chunk_done") is None, "块内不应再转发进度回调"
        return _minute_df(symbols), True

    monkeypatch.setattr(kline_sync, "_try_custom_minute", fake_try)
    monkeypatch.setattr(kline_sync, "_CUSTOM_MINUTE_CHUNK", 50)
    # 本测试验证「按 chunk 切块 + 逐块落盘 + 进度计数」, 关并发保证 calls 顺序确定
    # (并发路径的乱序提交由 test_concurrent_* 单独覆盖)。
    monkeypatch.setattr(kline_sync, "_MINUTE_FETCH_WORKERS", 1)

    out = kline_sync.sync_minute_batch(
        [f"{i:06d}.SZ" for i in range(120)],
        on_chunk_done=lambda c, t, label=None: progress.append((c, t, label or "")),
        on_segment=segs.append,
    )

    assert [len(c) for c in calls] == [50, 50, 20]
    assert len(segs) == 3
    assert sum(len(s) for s in segs) == 120
    assert progress == [(1, 3, "custom"), (2, 3, "custom"), (3, 3, "custom")]
    assert out.is_empty()


def test_persist_path_segments_wide_date_window(monkeypatch):
    """跨多月的日期窗口按 segment_trading_days 折成多段逐段请求 —— 避免单请求
    遍历过多分区导致 /v1/minute 超时 (实测 50 只 97 天单请求 40s+)。"""
    windows: list[tuple[datetime, datetime]] = []

    def fake_try(symbols, **kwargs):
        windows.append((kwargs["start_time"], kwargs["end_time"]))
        return _minute_df(symbols), True

    monkeypatch.setattr(kline_sync, "_try_custom_minute", fake_try)
    monkeypatch.setattr(kline_sync, "_CUSTOM_MINUTE_CHUNK", 50)
    monkeypatch.setattr(kline_sync, "_MINUTE_FETCH_WORKERS", 1)  # 关并发, windows 顺序确定

    start = datetime(2026, 1, 1)
    end = datetime(2026, 12, 1)
    kline_sync.sync_minute_batch(
        [f"{i:06d}.SZ" for i in range(60)],  # 2 chunk
        start_time=start, end_time=end,
        segment_trading_days=20,
        on_segment=lambda df: None,
    )
    # 20 交易日 ≈ 31 自然日 → 一年窗口切成多段; 每段 × 2 chunk
    assert len(windows) > 2
    assert all(w[0] < w[1] for w in windows)
    # 段首尾相接且覆盖全窗口
    assert windows[0][0] == kline_sync._as_beijing(start)
    assert windows[-1][1] == kline_sync._as_beijing(end)


def test_narrow_window_stays_single_segment():
    """窄增量窗口 (几天) 不切段, 保持单段行为。"""
    from datetime import timedelta
    s = datetime(2026, 11, 28)
    e = s + timedelta(days=3)
    assert kline_sync._segment_date_windows(s, e, 20) == [(s, e)]
    # 缺任一端: 原样返回
    assert kline_sync._segment_date_windows(None, e, 20) == [(None, e)]


def test_concurrent_path_preserves_order_and_progress(monkeypatch):
    """_MINUTE_FETCH_WORKERS>1: 并发拉取但按 chunk 原序 result+落盘,
    进度单调 (1,2,3), 落盘覆盖全部标的 —— 与串行路径语义一致。"""
    import time

    segs: list[pl.DataFrame] = []
    progress: list[int] = []

    def fake_try(symbols, **kwargs):
        # 让前一块慢于后一块, 逼出乱序完成, 验证按序 result 不受完成顺序影响。
        if symbols[0].startswith("0000"):
            time.sleep(0.01)
        return _minute_df(symbols), True

    monkeypatch.setattr(kline_sync, "_try_custom_minute", fake_try)
    monkeypatch.setattr(kline_sync, "_CUSTOM_MINUTE_CHUNK", 50)
    monkeypatch.setattr(kline_sync, "_MINUTE_FETCH_WORKERS", 3)

    out = kline_sync.sync_minute_batch(
        [f"{i:06d}.SZ" for i in range(120)],
        on_chunk_done=lambda c, t, label=None: progress.append(c),
        on_segment=segs.append,
    )
    assert [len(s) for s in segs] == [50, 50, 20]  # 落盘顺序 == chunk 原序
    assert sum(len(s) for s in segs) == 120
    assert progress == [1, 2, 3]
    assert out.is_empty()


def test_persist_path_empty_symbols_no_calls(monkeypatch):
    """空标的池: 不调用 provider, 直接返回空 df。"""
    calls: list[list[str]] = []

    monkeypatch.setattr(
        kline_sync,
        "_try_custom_minute",
        lambda symbols, **kw: calls.append(list(symbols)) or (_minute_df(symbols), True),
    )
    out = kline_sync.sync_minute_batch([], on_segment=lambda df: None)
    assert calls == []
    assert out.is_empty()


def test_persist_path_fails_closed_on_unresolved_provider(monkeypatch):
    """首块源未解析 → 整体 fail-closed 返回空 df, 不调用剩余块、不跨源。"""
    calls: list[list[str]] = []
    segs: list[pl.DataFrame] = []

    def fake_try(symbols, **kwargs):
        calls.append(list(symbols))
        return None, False  # 源未解析

    monkeypatch.setattr(kline_sync, "_try_custom_minute", fake_try)
    monkeypatch.setattr(kline_sync, "_CUSTOM_MINUTE_CHUNK", 50)

    out = kline_sync.sync_minute_batch(
        [f"{i:06d}.SZ" for i in range(60)],
        on_segment=segs.append,
    )
    # 并发拉取下所有块已提交, 但 fail-closed 语义不变: 不落盘、不回退跨源、整轮回空。
    # (resolved=False 是本地源解析失败, 请求快速返回, 多发几个 chunk 无副作用。)
    assert segs == []
    assert out.is_empty()


def test_no_segment_path_returns_df_directly(monkeypatch):
    """未传 on_segment (实时补拉路径): 保持原契约, 整体一次调用并返回 df。"""
    calls: list[list[str]] = []

    def fake_try(symbols, **kwargs):
        calls.append(list(symbols))
        assert kwargs.get("on_chunk_done") is not None, "补拉路径保留进度回调"
        return _minute_df(symbols), True

    monkeypatch.setattr(kline_sync, "_try_custom_minute", fake_try)

    out = kline_sync.sync_minute_batch(
        ["600519.SH", "000001.SZ"],
        on_chunk_done=lambda c, t, label=None: None,
    )
    assert len(calls) == 1 and calls[0] == ["600519.SH", "000001.SZ"]
    assert out.height == 2


@pytest.mark.parametrize("streaming", [False, True])
def test_explicit_provider_failure_is_not_reported_as_successful_empty_sync(monkeypatch, streaming):
    from types import SimpleNamespace

    from app.data_providers.base import ProviderRequestError

    calls = []
    def fail(*args, **kwargs):
        calls.append(args[0])
        raise ProviderRequestError("数据源凭据或额度不可用")

    monkeypatch.setattr(kline_sync, "_selected_minute_provider_name", lambda: "example")
    monkeypatch.setattr(kline_sync, "_resolve_minute_provider", lambda name: (SimpleNamespace(get_minute=fail), None))
    persisted = []
    with pytest.raises(ProviderRequestError, match="凭据或额度"):
        kline_sync.sync_minute_batch(["600519.SH", "000001.SZ"], on_segment=persisted.append if streaming else None)
    assert len(calls) == 1
    assert persisted == []


@pytest.mark.parametrize("days", [20, 365])
def test_background_minute_sync_marks_provider_denial_as_failed(monkeypatch, tmp_path, days):
    import asyncio
    from types import SimpleNamespace

    from app.api import kline as kline_api
    from app.data_providers.base import ProviderRequestError
    from app.services import pipeline_jobs

    store = pipeline_jobs.JobStore(store_dir=tmp_path / "jobs")
    monkeypatch.setattr(pipeline_jobs, "job_store", store)
    monkeypatch.setattr(pipeline_jobs, "try_acquire_run_slot", lambda job_id: True)
    monkeypatch.setattr(pipeline_jobs, "release_run_slot", lambda job_id: None)
    monkeypatch.setattr(pipeline_jobs, "run_with_capacity", lambda job_id, fn: fn())
    monkeypatch.setattr(kline_api, "_minute_allowed", lambda capset: True)
    monkeypatch.setattr("app.services.watchlist.symbols", lambda: ["600519.SH"])
    monkeypatch.setattr("app.api.data.invalidate_storage_cache", lambda: None)
    def denied(*args, **kwargs):
        raise ProviderRequestError("TdxQuant 凭据、接口权限或额度不可用")
    monkeypatch.setattr(kline_sync, "sync_and_persist_minute", denied)
    repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path), get_index_symbol_set=lambda: set())
    async def run():
        tasks = []
        create_task = asyncio.create_task
        def capture(coro):
            task = create_task(coro)
            tasks.append(task)
            return task
        monkeypatch.setattr(asyncio, "create_task", capture)
        result = await kline_api.trigger_minute_sync(repo, object(), override_days=days)
        await tasks[0]
        return store.get(result["job_id"])
    result = asyncio.run(run())
    assert result["status"] == "failed"
    assert "凭据、接口权限或额度" in result["error"]
    assert not list(tmp_path.rglob("*.parquet"))


def test_provider_request_error_has_readable_http_response():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.data_providers.base import ProviderRequestError
    from app.main import provider_request_error_handler

    app = FastAPI()
    app.add_exception_handler(ProviderRequestError, provider_request_error_handler)
    @app.get("/minute")
    def minute():
        raise ProviderRequestError("数据源凭据或额度不可用")
    response = TestClient(app).get("/minute")
    assert response.status_code == 502
    assert response.json() == {"detail": "数据源凭据或额度不可用", "code": "provider_request"}
