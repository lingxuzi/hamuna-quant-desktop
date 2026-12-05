"""financials 数据集补齐入口的三种「不可用」必须分开报。

曾经的 400「财务数据源不可用: 请先在 设置 → 数据源 中配置可用数据源」把
两种完全不同的状态混在一起：调度器根本没初始化（启动链没走到 / 非标准挂载）
与调度器在但没有生效数据源。前者去设置页改配置永远修不好。
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import pipeline as pipeline_api
from app.services import financial_sync


class _Scheduler:
    def __init__(self, result: dict) -> None:
        self._result = result
        self.calls = 0

    def trigger(self, table=None) -> dict:
        self.calls += 1
        return self._result


@pytest.fixture
def client(tmp_path, monkeypatch):
    app = FastAPI()
    app.include_router(pipeline_api.router)
    app.state.capabilities = SimpleNamespace()
    app.state.repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    # 有财务源可用是本测试的默认前提；单测里不碰真实 provider 解析
    monkeypatch.setattr(financial_sync, "_financial_available", lambda: True)
    return TestClient(app), app


def test_missing_scheduler_is_503_not_a_source_config_problem(client):
    c, _ = client
    r = c.post("/api/pipeline/dataset/financials/run")
    assert r.status_code == 503
    detail = r.json()["detail"]
    assert "重启" in detail
    assert "数据源" not in detail  # 不许把用户引向设置页


def test_no_financial_source_is_409_with_config_hint(client, monkeypatch):
    c, app = client
    monkeypatch.setattr(financial_sync, "_financial_available", lambda: False)
    app.state.financial_scheduler = _Scheduler({"started": True})
    r = c.post("/api/pipeline/dataset/financials/run")
    assert r.status_code == 409
    assert "数据源" in r.json()["detail"]


def test_scheduler_already_running_keeps_reason(client):
    c, app = client
    fs = _Scheduler({"started": False, "reason": "already running"})
    app.state.financial_scheduler = fs
    r = c.post("/api/pipeline/dataset/financials/run")
    assert r.status_code == 409
    assert r.json()["detail"] == "already running"


def test_started_returns_poll_path(client):
    c, app = client
    fs = _Scheduler({"started": True})
    app.state.financial_scheduler = fs
    r = c.post("/api/pipeline/dataset/financials/run")
    assert r.status_code == 200
    assert r.json() == {"started": True, "poll": "/api/financials/status"}
    assert fs.calls == 1
