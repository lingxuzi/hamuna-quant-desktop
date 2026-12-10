"""按策略保存最近一次回测结果 —— 切策略/刷新页面后拿回自己那份。

背景: 回测结果原本只活在浏览器内存里(lite 切策略直接清空, 完整版把上一份
结果配到新策略标题下), 换策略/刷新就没了。后端按 strategy_id 留一份最近结果。
"""
from __future__ import annotations

from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.backtest import router
from app.config import settings
from app.services import strategy_backtest_store as store


def _client() -> TestClient:
    app = FastAPI()
    app.include_router(router)
    return TestClient(app)


def test_save_and_load_roundtrip(tmp_path: Path) -> None:
    result = {"run_id": "abc", "stats": {"total_return": 0.12}, "equity_curve": [{"date": "2026-01-01", "value": 1.0}]}
    assert store.save_strategy_result(tmp_path, "ai_abc", result) is True

    payload = store.load_strategy_result(tmp_path, "ai_abc")
    assert payload is not None
    assert payload["strategy_id"] == "ai_abc"
    assert payload["result"]["run_id"] == "abc"
    assert payload["saved_at"]


def test_config_comes_from_the_result(tmp_path: Path) -> None:
    """结果自带 config (本次跑的参数), 少了它没法判断这份结果是不是当前配置跑的。"""
    store.save_strategy_result(tmp_path, "ai_x", {"run_id": "x", "config": {"params": {"a": 1}}})
    assert store.load_strategy_result(tmp_path, "ai_x")["config"] == {"params": {"a": 1}}


def test_latest_result_wins(tmp_path: Path) -> None:
    store.save_strategy_result(tmp_path, "ai_x", {"run_id": "1"})
    store.save_strategy_result(tmp_path, "ai_x", {"run_id": "2"})
    assert store.load_strategy_result(tmp_path, "ai_x")["result"]["run_id"] == "2"


def test_unsafe_strategy_id_is_rejected(tmp_path: Path) -> None:
    """策略 id 是用户可控的字符串: 不能让它拼出目录外的路径。"""
    assert store.save_strategy_result(tmp_path, "../../evil", {"run_id": "1"}) is False
    assert store.load_strategy_result(tmp_path, "../../evil") is None
    assert not (tmp_path.parent / "evil.json").exists()


def test_missing_or_corrupt_returns_none(tmp_path: Path) -> None:
    assert store.load_strategy_result(tmp_path, "ai_none") is None
    path = store.result_dir(tmp_path) / "ai_bad.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json", encoding="utf-8")
    assert store.load_strategy_result(tmp_path, "ai_bad") is None


def test_oversized_result_is_not_saved(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(store, "_MAX_RESULT_BYTES", 100)
    assert store.save_strategy_result(tmp_path, "ai_big", {"run_id": "x" * 500}) is False
    assert store.load_strategy_result(tmp_path, "ai_big") is None


def test_endpoint_returns_saved_result(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(settings, "data_dir", tmp_path, raising=False)
    store.save_strategy_result(tmp_path, "ai_abc", {"run_id": "abc"})

    resp = _client().get("/api/backtest/strategy/last", params={"strategy_id": "ai_abc"})
    assert resp.status_code == 200
    assert resp.json()["result"]["run_id"] == "abc"


def test_endpoint_404_when_never_run(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(settings, "data_dir", tmp_path, raising=False)
    resp = _client().get("/api/backtest/strategy/last", params={"strategy_id": "ai_none"})
    assert resp.status_code == 404


@pytest.mark.parametrize("strategy_id", ["", "a" * 65, "ai_bad/id", "..\\..\\evil"])
def test_endpoint_rejects_bad_ids(strategy_id: str) -> None:
    resp = _client().get("/api/backtest/strategy/last", params={"strategy_id": strategy_id})
    assert resp.status_code in (404, 422)


def test_strategy_run_saves_the_result(tmp_path: Path, monkeypatch) -> None:
    """回测跑完 → 按策略存一份 (端点接线, 不真跑回测)。"""
    from app.api import backtest as bt
    from app.backtest import worker as worker_mod

    monkeypatch.setattr(settings, "data_dir", tmp_path, raising=False)
    monkeypatch.setattr(
        worker_mod, "run_worker_task",
        lambda *a, **k: {"run_id": "r1", "config": {"params": {}}, "stats": {"total_return": 0.1}},
    )

    resp = _client().post("/api/backtest/strategy/run", json={"strategy_id": "ai_abc"})
    assert resp.status_code == 200, resp.text

    payload = store.load_strategy_result(tmp_path, "ai_abc")
    assert payload is not None, "回测跑完没有按策略存结果"
    assert payload["result"]["run_id"] == "r1"
