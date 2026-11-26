"""_refresh_enriched 不得在调用方已持重任务槽时再申请 exclusive (升级死锁)。

场景 (2026-11-26 实测, POST /api/watchlist/prepare 恒 "日K补齐失败"):
daily_bootstrap.ensure_history 外层持 slot("normal"), _ensure_history →
repo.get_daily_asset → get_enriched_latest → _refresh_enriched 再申请
slot("exclusive")。exclusive 的 weight == capacity (最大), 任何外层共享槽
都无法涵盖, limiter 直接 raise RuntimeError("cannot upgrade a held
heavy-job reservation"), 单只补齐被归入 "failed"。
"""
from __future__ import annotations

import polars as pl

from app.data_providers.repository import KlineRepository
from app.services.heavy_job_limiter import shared_heavy_job_limiter


def _repo_with_cold_cache() -> KlineRepository:
    repo = KlineRepository.__new__(KlineRepository)
    repo._enriched_cache = None
    repo._enriched_cache_date = None
    repo._enriched_warming = False
    return repo


def test_refresh_enriched_runs_inside_held_shared_slot():
    """外层已持共享槽时, 内层 _refresh_enriched 不再申请 exclusive。"""
    repo = _repo_with_cold_cache()
    built = pl.DataFrame({"symbol": ["600000.SH"], "date": [None]})
    repo._refresh_enriched_impl = lambda: setattr(repo, "_enriched_cache", built)  # type: ignore[method-assign]

    with shared_heavy_job_limiter.slot("normal", timeout=0):
        # 修复前: 这里抛 RuntimeError("cannot upgrade a held heavy-job reservation")
        assert repo._refresh_enriched() is False
    assert repo._enriched_cache is built


def test_refresh_enriched_still_uses_exclusive_when_not_held(monkeypatch):
    """未持槽路径语义不变: 仍走 exclusive 独占槽。"""
    repo = _repo_with_cold_cache()

    import app.services.heavy_job_limiter as lim_mod

    calls: list[str] = []

    class _SlotSpy:
        def __enter__(self):
            calls.append("exclusive")
            return shared_heavy_job_limiter

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(lim_mod.shared_heavy_job_limiter, "slot", lambda *a, **kw: _SlotSpy())
    monkeypatch.setattr(lim_mod.shared_heavy_job_limiter, "held_weight", lambda: 0)
    repo._refresh_enriched_impl = lambda: None  # type: ignore[method-assign]
    repo._refresh_enriched()
    assert calls == ["exclusive"]
