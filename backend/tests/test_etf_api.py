"""ETF 历史补拉端点的接口契约测试。"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import etf as etf_api
from app.data_providers.capabilities import Cap, CapabilitySet


@pytest.fixture()
def client(tmp_path: Path, monkeypatch) -> TestClient:
    app = FastAPI()
    app.include_router(etf_api.router)
    app.state.data_dir = tmp_path
    app.state.repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    app.state.capabilities = CapabilitySet()
    monkeypatch.setattr(etf_api.job_store, "create", lambda *a, **k: ("job-1", True))
    return TestClient(app)


def _grant_batch() -> CapabilitySet:
    capset = CapabilitySet()
    capset.grant(Cap.KLINE_DAILY_BATCH)
    return capset


def test_sync_daily_requires_batch_cap(client: TestClient) -> None:
    resp = client.post("/api/etf/sync_daily", json={"days": 365, "batch_size": 200})
    assert resp.status_code == 403
    assert "batch" in resp.json()["detail"].lower()


def test_sync_daily_rejects_out_of_range_params(client: TestClient) -> None:
    client.app.state.capabilities = _grant_batch()
    assert client.post("/api/etf/sync_daily", json={"days": 5}).status_code == 422
    assert client.post("/api/etf/sync_daily", json={"days": 9999}).status_code == 422
    assert client.post("/api/etf/sync_daily", json={"batch_size": 1}).status_code == 422


def test_sync_daily_conflicts_when_job_running(client: TestClient, monkeypatch) -> None:
    client.app.state.capabilities = _grant_batch()
    monkeypatch.setattr(etf_api.job_store, "create", lambda *a, **k: ("job-existing", False))
    resp = client.post("/api/etf/sync_daily", json={"days": 365, "batch_size": 200})
    assert resp.status_code == 409
    assert "任务" in resp.json()["detail"]


def test_sync_history_chunks_symbols_and_reports_progress(monkeypatch) -> None:
    """按批切标的, 每批调一次同步, 行数与进度都要汇总。"""
    seen: list[list[str]] = []
    progress_calls: list[tuple[str, int]] = []

    def fake_sync(repo, capset, *, start_date, end_date, symbols_override, on_chunk_done=None):
        seen.append(list(symbols_override))
        if on_chunk_done:
            on_chunk_done(len(symbols_override), len(symbols_override))
        return len(symbols_override) * 10

    monkeypatch.setattr(etf_api.index_sync, "sync_and_persist_etf_daily", fake_sync)
    monkeypatch.setattr(etf_api, "_etf_symbols", lambda repo: [f"{i:06d}" for i in range(5)])

    result = etf_api._sync_etf_history(
        None,
        None,
        days=365,
        batch_size=2,
        progress=lambda stage, pct, msg, **kw: progress_calls.append((stage, pct)),
    )

    assert seen == [["000000", "000001"], ["000002", "000003"], ["000004"]]
    assert result["symbols"] == 5
    assert result["rows_written"] == 50
    assert result["start"] < result["end"]
    assert progress_calls[0][0] == "etf_sync"
    assert progress_calls[-1] == ("etf_sync", 100)


def test_sync_history_fails_without_symbol_list(monkeypatch) -> None:
    monkeypatch.setattr(etf_api, "_etf_symbols", lambda repo: [])
    with pytest.raises(ValueError, match="ETF"):
        etf_api._sync_etf_history(None, None, days=365, batch_size=200, progress=lambda *a, **k: None)


def test_sync_history_runs_once_when_bulk_files_apply(monkeypatch) -> None:
    """整分区路径按天下载的是全市场一块, 本地才按 symbol 过滤。

    按标的分批等于把同一批分区下载/落盘/重算 N 次 (实测全市场 ETF 回补
    2400 个分区 ≈ 3.5 分钟, 分 10 批就是 35 分钟)。整分区适用时必须一次跑完。
    """
    seen: list[list[str]] = []
    progress_calls: list[tuple[str, int]] = []

    def fake_sync(repo, capset, *, start_date, end_date, symbols_override, on_chunk_done=None):
        seen.append(list(symbols_override))
        if on_chunk_done:
            on_chunk_done(len(symbols_override), len(symbols_override))
        return len(symbols_override) * 10

    monkeypatch.setattr(etf_api.index_sync, "sync_and_persist_etf_daily", fake_sync)
    monkeypatch.setattr(etf_api.index_sync, "bulk_files_preferred", lambda *a, **k: True)
    monkeypatch.setattr(etf_api, "_etf_symbols", lambda repo: [f"{i:06d}" for i in range(5)])

    result = etf_api._sync_etf_history(
        None,
        None,
        days=365,
        batch_size=2,
        progress=lambda stage, pct, msg, **kw: progress_calls.append((stage, pct)),
    )

    assert seen == [["000000", "000001", "000002", "000003", "000004"]]
    assert result["rows_written"] == 50
    assert progress_calls[-1] == ("etf_sync", 100)


def test_sync_history_keeps_batches_when_bulk_files_not_applicable(monkeypatch) -> None:
    """整分区不适用 (流式窄读) 时保持按标的分批: 分批给进度回报和内存上限。"""
    seen: list[list[str]] = []

    def fake_sync(repo, capset, *, start_date, end_date, symbols_override, on_chunk_done=None):
        seen.append(list(symbols_override))
        return len(symbols_override) * 10

    monkeypatch.setattr(etf_api.index_sync, "sync_and_persist_etf_daily", fake_sync)
    monkeypatch.setattr(etf_api.index_sync, "bulk_files_preferred", lambda *a, **k: False)
    monkeypatch.setattr(etf_api, "_etf_symbols", lambda repo: [f"{i:06d}" for i in range(5)])

    etf_api._sync_etf_history(
        None, None, days=365, batch_size=2, progress=lambda *a, **k: None
    )

    assert seen == [["000000", "000001"], ["000002", "000003"], ["000004"]]


def test_sync_history_progress_never_goes_backwards(monkeypatch) -> None:
    """分批时百分比必须单调不减。

    base 按已处理标的数算, 不按批序号: 各批大小不等时按批序号算, 上一批的
    末尾 (100 * 已处理数) 会超过下一批的起点, 进度条往回跳。
    """
    pcts: list[int] = []

    def fake_sync(repo, capset, *, start_date, end_date, symbols_override, on_chunk_done=None):
        if on_chunk_done:
            on_chunk_done(len(symbols_override), len(symbols_override))
        return len(symbols_override)

    monkeypatch.setattr(etf_api.index_sync, "sync_and_persist_etf_daily", fake_sync)
    monkeypatch.setattr(etf_api.index_sync, "bulk_files_preferred", lambda *a, **k: False)
    monkeypatch.setattr(etf_api, "_etf_symbols", lambda repo: [f"{i:06d}" for i in range(5)])

    etf_api._sync_etf_history(
        None,
        None,
        days=365,
        batch_size=4,   # 两批大小不等: 4 + 1
        progress=lambda stage, pct, msg, **kw: pcts.append(pct),
    )

    assert pcts == sorted(pcts), f"进度回退了: {pcts}"
    assert pcts[-1] == 100
