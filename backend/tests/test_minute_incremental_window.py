"""分钟增量窗口起点回归测试。

实测背景 (2026-11-26, 客户端): 增量的 start_time 取全表 max(datetime)。
只要有一只票刷到今天, 全表 max 就顶到今天 → 其余 5 千只票停在 11-17 的历史
缺口永远补不上, minute_sync_days 偏好完全失效。实测客户端 5 个分区只有 1 只票。

修复: 起点 = min(请求标的中最落后的末根 K, 全表最新), 再与 now-calendar_days
取 max (停牌票不能把日常同步拖成多年回溯)。
"""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace

import pytest

from app.services import kline_sync
from app.services.kline_sync import CN_TZ


class _Repo:
    """按 SQL 形状返回固定结果的假 repo。"""

    def __init__(self, laggard: datetime | None, latest: datetime | None):
        self.laggard = laggard
        self.latest = latest
        self.sqls: list[str] = []

    def execute_one(self, sql, params=None):
        self.sqls.append(sql)
        if "GROUP BY symbol" in sql:
            return (self.laggard,) if self.laggard else (None,)
        if "max(datetime)" in sql:
            return (self.latest,) if self.latest else (None,)
        return (None,)


def test_incremental_start_uses_laggard_not_global_max():
    """一票刷到今天 + 其余停在 11-17 → 起点必须是 11-17, 不是全表 max。"""
    laggard = datetime(2026, 11, 17, 15, 0)
    latest = datetime(2026, 11, 26, 15, 0)
    repo = _Repo(laggard, latest)

    got = kline_sync._minute_incremental_start(repo, ["600519.SH", "000001.SZ"])

    assert got == laggard.replace(tzinfo=CN_TZ)
    assert any("GROUP BY symbol" in s for s in repo.sqls)


def test_incremental_start_scopes_query_to_requested_symbols():
    repo = _Repo(None, None)
    kline_sync._minute_incremental_start(repo, ["600519.SH", "000001.SZ"])
    sql = next(s for s in repo.sqls if "GROUP BY symbol" in s)
    assert "symbol IN (?,?)" in sql


def test_incremental_start_empty_symbols_returns_none():
    assert kline_sync._minute_incremental_start(_Repo(None, None), []) is None


def test_incremental_start_falls_back_to_global_max_on_query_error():
    class _Boom:
        def execute_one(self, sql, params=None):
            if "GROUP BY symbol" in sql:
                raise RuntimeError("boom")
            return (datetime(2026, 11, 26, 15, 0),)

    got = kline_sync._minute_incremental_start(_Boom(), ["600519.SH"])
    assert got == datetime(2026, 11, 26, 15, 0, tzinfo=CN_TZ)


def test_incremental_start_ignores_symbols_stale_beyond_floor():
    """末根 K 落在 floor 之前的标的 (停牌/退市) 不参与取 min —— 否则日常同步
    会被一只停牌票拖成多年回溯。窗口内一只都没有时退化为全表最新。"""
    class _Repo2:
        def __init__(self, scoped, global_max):
            self.scoped = scoped
            self.global_max = global_max
            self.params = None

        def execute_one(self, sql, params=None):
            self.params = params
            if "GROUP BY symbol" in sql:
                return (self.scoped,) if self.scoped else (None,)
            return (self.global_max,)

    floor = datetime(2026, 11, 14, 15, 0)
    recent = datetime(2026, 11, 17, 15, 0)
    stale = datetime(2023, 1, 5, 15, 0)

    # 场景 A: 窗口内还有别的票 → 只数窗口内的那只。
    assert kline_sync._minute_incremental_start(
        _Repo2(recent, stale), ["600519.SH"], floor=floor
    ) == recent.replace(tzinfo=CN_TZ)

    # 场景 B: 窗口内一只都没有 → 退化全表最新。
    assert kline_sync._minute_incremental_start(
        _Repo2(None, stale), ["600519.SH"], floor=floor
    ) == stale.replace(tzinfo=CN_TZ)


def test_incremental_start_passes_floor_as_naive_param():
    """floor 以北京墙钟 naive 值作为 HAVING 参数下发 —— 带时区会被 duckdb
    与 naive datetime 列比较时按 UTC 重解释, 窗口整体偏移 8 小时。"""
    class _Spy:
        def __init__(self):
            self.calls = []

        def execute_one(self, sql, params=None):
            self.calls.append(params)
            return (None,)

    spy = _Spy()
    kline_sync._minute_incremental_start(
        spy, ["600519.SH"], floor=datetime(2026, 11, 14, 15, 0, tzinfo=CN_TZ)
    )
    # 退化为全表最新时会再查一次 (无 params), 只看 scoped 查询那次
    floor_param = spy.calls[0][-1]
    assert floor_param.tzinfo is None
    assert floor_param == datetime(2026, 11, 14, 15, 0)


@pytest.mark.parametrize("days", [5, 30])
def test_sync_window_start_comes_from_laggard(monkeypatch, tmp_path, days):
    """sync_and_persist_minute 传给 batch 的 start_time = 落后那只票的末根 K。"""
    from app.data_providers.capabilities import Cap, CapabilityLimits, CapabilitySet

    laggard = datetime(2026, 11, 17, 15, 0, tzinfo=CN_TZ)

    monkeypatch.setattr(kline_sync, "_cleanup_null_datetime_minute", lambda repo: None)
    monkeypatch.setattr(kline_sync, "_migrate_symbol_to_date_partition", lambda repo: None)
    monkeypatch.setattr(kline_sync.preferences, "get_minute_sync_segment_days", lambda: 20)
    monkeypatch.setattr(
        kline_sync, "resolve_limit", lambda *a, **kw: SimpleNamespace(batch=100, rpm=30)
    )
    monkeypatch.setattr(kline_sync, "_selected_minute_provider_name", lambda: "center")
    monkeypatch.setattr(kline_sync, "_resolve_minute_provider", lambda name: (object(), None))
    monkeypatch.setattr(
        kline_sync, "_minute_incremental_start",
        lambda repo, symbols, asset_type="stock", floor=None: laggard,
    )
    monkeypatch.setattr(kline_sync.preferences, "data_source_stamp", lambda: ("stamp",))

    captured: dict = {}

    def fake_batch(symbols, **kwargs):
        captured.update(kwargs)
        return None

    monkeypatch.setattr(kline_sync, "sync_minute_batch", fake_batch)

    repo = SimpleNamespace(
        store=SimpleNamespace(data_dir=tmp_path),
        _write_lock=None,
        get_etf_symbol_set=lambda: set(),
        refresh_view=lambda *a, **kw: None,
    )

    kline_sync.sync_and_persist_minute(
        ["600519.SH"], repo,
        CapabilitySet({Cap.KLINE_MINUTE_BATCH: CapabilityLimits()}),
        days=days, asset_type="stock",
    )

    assert captured["start_time"] == laggard