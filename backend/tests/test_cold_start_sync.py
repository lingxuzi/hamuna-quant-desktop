"""冷启动自动同步: 判据、门禁等待、触发接线 (不跑真实管道)。"""
from __future__ import annotations

import asyncio
from datetime import date
from types import SimpleNamespace

from app.services import cold_start_sync as cs


class _Caps:
    def __init__(self, daily: bool = True) -> None:
        self._daily = daily

    def has(self, _cap) -> bool:
        return self._daily


CAPS = _Caps()
CAPS_NO_DAILY = _Caps(daily=False)


def _repo(latest=None, exc: Exception | None = None):
    def _latest():
        if exc is not None:
            raise exc
        return latest

    return SimpleNamespace(latest_daily_date=_latest)


def test_is_cold_start_only_without_daily_partitions():
    assert cs.is_cold_start(_repo(None)) is True
    assert cs.is_cold_start(_repo(date(2026, 12, 1))) is False


def test_is_cold_start_swallows_probe_errors():
    """判据读不到时不触发同步, 也不该让启动链炸掉。"""
    assert cs.is_cold_start(_repo(exc=RuntimeError("duckdb down"))) is False


def _ready(*_a, **_k):
    async def _go():
        return True

    return _go()


def _not_ready(*_a, **_k):
    async def _go():
        return False

    return _go()


def test_run_triggers_pipeline_then_financials(monkeypatch):
    calls: list[str] = []

    async def fake_trigger(repo, capset, qs=None):
        calls.append("pipeline")
        return {"job_id": "j1", "reused": False}

    monkeypatch.setattr("app.api.pipeline.trigger_pipeline_job", fake_trigger)
    monkeypatch.setattr(cs, "_wait_mesh_ready", _ready)
    fs = SimpleNamespace(trigger=lambda table=None: calls.append(f"financial:{table}"))

    asyncio.run(cs.run(_repo(None), CAPS, None, fs))
    assert calls == ["pipeline", "financial:None"]


def test_run_noop_when_data_exists(monkeypatch):
    calls: list[str] = []

    async def fake_trigger(*_a, **_k):
        calls.append("pipeline")
        return {}

    monkeypatch.setattr("app.api.pipeline.trigger_pipeline_job", fake_trigger)
    monkeypatch.setattr(cs, "_wait_mesh_ready", _ready)

    asyncio.run(cs.run(_repo(date(2026, 12, 1)), CAPS))
    assert calls == []


def test_run_waits_for_mesh_and_gives_up_quietly(monkeypatch):
    calls: list[str] = []

    async def fake_trigger(*_a, **_k):
        calls.append("pipeline")
        return {}

    monkeypatch.setattr("app.api.pipeline.trigger_pipeline_job", fake_trigger)
    monkeypatch.setattr(cs, "_wait_mesh_ready", _not_ready)

    asyncio.run(cs.run(_repo(None), CAPS))
    assert calls == []


def test_pipeline_failure_skips_financials(monkeypatch):
    calls: list[str] = []

    async def boom(*_a, **_k):
        raise RuntimeError("center down")

    monkeypatch.setattr("app.api.pipeline.trigger_pipeline_job", boom)
    monkeypatch.setattr(cs, "_wait_mesh_ready", _ready)
    fs = SimpleNamespace(trigger=lambda table=None: calls.append("financial"))

    asyncio.run(cs.run(_repo(None), CAPS, None, fs))
    assert calls == []


def test_launch_respects_switch(monkeypatch):
    from app.config import settings

    app = SimpleNamespace(state=SimpleNamespace())
    monkeypatch.setattr(settings, "cold_start_auto_sync", False)
    cs.launch(app, _repo(None), CAPS)
    assert not hasattr(app.state, "cold_start_task")

    monkeypatch.setattr(settings, "cold_start_auto_sync", True)
    monkeypatch.setattr(cs, "_wait_mesh_ready", _not_ready)

    async def _main():
        cs.launch(app, _repo(None), CAPS)
        assert app.state.cold_start_task is not None
        await app.state.cold_start_task

    asyncio.run(_main())


def test_run_skips_without_daily_capability(monkeypatch):
    """没有日K数据源时不要建一个注定失败的 job。"""
    calls: list[str] = []

    async def fake_trigger(*_a, **_k):
        calls.append("pipeline")
        return {}

    monkeypatch.setattr("app.api.pipeline.trigger_pipeline_job", fake_trigger)
    monkeypatch.setattr(cs, "_wait_mesh_ready", _ready)

    asyncio.run(cs.run(_repo(None), CAPS_NO_DAILY))
    assert calls == []
