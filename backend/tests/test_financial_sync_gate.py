"""财务自动同步的开关门控 (financial_sync_enabled)。

_run_loop 每轮读取 preferences.financial_sync_enabled: 关闭时跳过 metrics 同步,
开启时执行。用假 sync_metrics 观测是否被调用, 不触网。
"""
from __future__ import annotations

import asyncio

from app.services import financial_sync, preferences


async def _run_one_round(monkeypatch, enabled: bool, *, calls: list[int]) -> None:
    """把 _run_loop 的首轮 sleep 中和, 跑一轮后取消。"""
    scheduler = financial_sync.FinancialScheduler()
    scheduler._running = True
    scheduler._data_dir = None  # sync_metrics 被替换, 不真正用它

    monkeypatch.setattr(preferences, "get_financial_sync_enabled", lambda: enabled)
    monkeypatch.setattr(financial_sync, "sync_metrics",
                        lambda *a, **k: calls.append(1) or 0)
    monkeypatch.setattr(scheduler, "_record_sync", lambda table: None)

    real_sleep = asyncio.sleep
    n = {"i": 0}

    async def _fast_sleep(_s):
        # 首轮 60s 等待立即返回且不影响 _running, 让 metrics 跑一次; 第二次 sleep
        # 把 _running 置 False, 让 7 天内层循环与 while 退出。
        n["i"] += 1
        if n["i"] >= 2:
            scheduler._running = False
        await real_sleep(0)

    monkeypatch.setattr(financial_sync.asyncio, "sleep", _fast_sleep)
    await scheduler._run_loop()


def test_gate_on_runs_metrics(monkeypatch):
    calls: list[int] = []
    asyncio.run(_run_one_round(monkeypatch, True, calls=calls))
    assert calls == [1]


def test_gate_off_skips_metrics(monkeypatch):
    calls: list[int] = []
    asyncio.run(_run_one_round(monkeypatch, False, calls=calls))
    assert calls == []
